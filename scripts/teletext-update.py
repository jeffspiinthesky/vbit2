#!/usr/bin/env python3
# Update the active service and any ancillary sub-services

import config
import json
import os
import re
import shutil
import subprocess
import time

# Output from git that means the clone itself is damaged (e.g. a write was
# interrupted), rather than a transient network problem.
GIT_DAMAGE_SIGNS = (
    "is empty",
    "corrupt",
    "cannot read existing object",
    "invalid index-pack",
    "unable to read",
    "bad object",
    ".lock': File exists",
    "would be overwritten",
)

STALE_LOCK_AGE = 10 * 60 # seconds; updates run every 5 minutes and never overlap
GC_INTERVAL = 24 * 60 * 60 # seconds between foreground housekeeping runs

KNOWN_SERVICES = os.path.join(os.path.dirname(os.path.realpath(__file__)), "known_services.json")

def git(path, *args):
    process = subprocess.run(["git", "-C", path, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return process.returncode, process.stdout.decode("utf8")

def findServiceUrl(name, services=None):
    # Service clones don't record their URL in config.json, so look it up in the
    # list of known services (searching groups and subservices).
    if services is None:
        try:
            with open(KNOWN_SERVICES) as knownFile:
                services = json.load(knownFile).get("services", [])
        except Exception as e:
            print("reading "+KNOWN_SERVICES+" failed: "+str(e))
            return None

    for service in services:
        if service.get("name") == name and service.get("url"):
            return service["url"]
        url = findServiceUrl(name, service.get("services", []) + service.get("subservices", []))
        if url:
            return url
    return None

def configureClone(path):
    # Every fetch otherwise starts `git maintenance run --auto --detach`, which
    # outlives this script: systemd then kills it mid-write when the service
    # exits, and it races the update for ref locks. Housekeeping is done in the
    # foreground by housekeepGitClone() instead.
    git(path, "config", "gc.auto", "0")
    git(path, "config", "maintenance.auto", "false")

def cloneService(service):
    url = findServiceUrl(service["name"])
    if not url:
        print("no URL known for service "+service["name"]+"; cannot clone it")
        return

    process = subprocess.run(["git", "clone", "--quiet", "--depth", "1", url, service["path"]], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if process.returncode:
        print("git clone failed with: "+process.stdout.decode("utf8"))
        return

    configureClone(service["path"])
    print("cloned "+url+" into "+service["path"])

def removeDamagedGitFiles(path):
    # Service clones are read-only mirrors of upstream, so it is safe to throw
    # away damaged objects and stale locks; the next fetch replaces them.
    gitdir = os.path.join(path, ".git")
    objectsdir = os.path.join(gitdir, "objects")
    now = time.time()

    for root, dirs, files in os.walk(gitdir):
        looseObjects = os.path.dirname(root) == objectsdir and re.fullmatch("[0-9a-f]{2}", os.path.basename(root))
        for name in files:
            file = os.path.join(root, name)
            try:
                stat = os.stat(file)
            except OSError:
                continue

            emptyObject = looseObjects and stat.st_size == 0
            staleLock = name.endswith(".lock") and now - stat.st_mtime > STALE_LOCK_AGE
            emptyFetchHead = root == gitdir and name == "FETCH_HEAD" and stat.st_size == 0

            if emptyObject or staleLock or emptyFetchHead:
                os.remove(file)
                print("removed damaged git file "+file)

def clearServiceDirectory(path):
    # Empty the directory rather than deleting it: it may be a mount point.
    if os.path.commonpath([os.path.abspath(config.SERVICESDIR)]) != os.path.commonpath([os.path.abspath(config.SERVICESDIR), os.path.abspath(path)]):
        print("not clearing "+path+": it is outside "+config.SERVICESDIR)
        return False

    for entry in os.listdir(path):
        entryPath = os.path.join(path, entry)
        if os.path.isdir(entryPath) and not os.path.islink(entryPath):
            shutil.rmtree(entryPath)
        else:
            os.remove(entryPath)
    return True

def fetchAndReset(path):
    # Fetch only the newest commit and move straight to it. Unlike `git pull`
    # there is no merge step that can be left half-applied, and history
    # doesn't accumulate.
    code, output = git(path, "fetch", "--quiet", "--depth", "1", "origin")
    if code:
        print("git fetch failed with: "+output)
        return False, output

    code, output = git(path, "reset", "--quiet", "--hard", "@{upstream}")
    if code:
        print("git reset failed with: "+output)
        return False, output

    return True, output

def housekeepGitClone(path):
    stamp = os.path.join(path, ".git", "last-housekeeping")
    try:
        if time.time() - os.stat(stamp).st_mtime < GC_INTERVAL:
            return
    except OSError:
        pass

    # Drop the history the shallow fetches leave behind. The reflogs would
    # otherwise keep every old commit alive.
    git(path, "reflog", "expire", "--expire=now", "--all")
    code, output = git(path, "gc", "--quiet", "--prune=now")
    if code:
        print("git gc failed with: "+output)
        return

    with open(stamp, "w"):
        pass

def updateGitService(service):
    path = service["path"]

    if not os.path.isdir(os.path.join(path, ".git")):
        # e.g. the services directory is on a RAM disk that a reboot emptied
        print("no git clone at "+path+"; cloning")
        os.makedirs(path, exist_ok=True)
        cloneService(service)
        return

    configureClone(path)

    ok, output = fetchAndReset(path)
    if not ok and any(sign in output for sign in GIT_DAMAGE_SIGNS):
        print("git clone at "+path+" looks damaged; repairing")
        removeDamagedGitFiles(path)
        ok, output = fetchAndReset(path)

        # Only start again from scratch if it is still damaged; after a network
        # error, keep the pages we have and retry next time.
        if not ok and any(sign in output for sign in GIT_DAMAGE_SIGNS) and clearServiceDirectory(path):
            print("repair failed; cloning "+path+" afresh")
            cloneService(service)
            return

    if ok:
        housekeepGitClone(path)

try:
    service = config.getSelectedService()
except Exception as e:
    print(e)
    quit()

def updateService(service):
    # update the service
    if service["type"] == "svn":
        process = subprocess.run(["svn", "up", service["path"]], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        if process.returncode:
            print("svn update failed with: "+process.stdout.decode("utf8"))

        process = subprocess.run(["svn", "cleanup", service["path"]], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if process.returncode:
            print("svn cleanup failed with: "+process.stdout.decode("utf8"))


    elif service["type"] == "git":
        updateGitService(service)

    subservices = service.get("subservices")
    if subservices:
        for subservice in subservices:
            updateService(subservice) # recurse into subservices

updateService(service)

