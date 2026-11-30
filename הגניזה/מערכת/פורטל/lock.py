#!/usr/bin/env python3
"""Binds a delivered collection folder to the drive it was prepared on.

A deterrent against casual copying, not real protection: the code is readable
and anyone determined can remove the check. A copy dragged to another drive or
computer stops working; the drive it was prepared on keeps working on any Mac
or Windows machine, whatever letter or mount point it gets.

The drive is recognised by its GPT partition GUID. macOS reports it as
"Disk / Partition UUID"; Windows uses the same GUID in its volume path
(\\\\?\\Volume{...}\\) for basic GPT volumes. The exFAT volume UUID is kept too,
for macOS. Only salted hashes are stored, in <folder>/מערכת/.license.

  lock.py bind <collection folder>...     bind to the drive they are on
  lock.py check <collection folder>...    print ok / none / bad / unknown
  lock.py unbind <collection folder>...   remove the binding

Policy (hub.py): only "bad" refuses to run. A folder without a license (built
before this existed, or a development copy) runs, and so does one whose drive
cannot be identified, so a legitimate user is never locked out by an OS quirk.
Standard library only.
"""
import hashlib
import json
import os
import pathlib
import plistlib
import subprocess
import sys

SYSTEM = "מערכת"
LICENSE = ".license"
SALT = b"library-portal/drive-binding/v1:"


def _mount_point(path):
    p = os.path.abspath(path)
    while not os.path.ismount(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p


def drive_ids(path):
    """Identifiers of the volume holding <path>, lowercase; empty if unknown."""
    ids = set()
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["diskutil", "info", "-plist", _mount_point(path)],
                                 capture_output=True, timeout=15).stdout
            info = plistlib.loads(out)
            for k in ("DiskUUID", "VolumeUUID"):
                if info.get(k):
                    ids.add(info[k].lower())
        elif os.name == "nt":
            import ctypes
            k32 = ctypes.windll.kernel32
            root = ctypes.create_unicode_buffer(1024)
            if k32.GetVolumePathNameW(os.path.abspath(path), root, 1024):
                vol = ctypes.create_unicode_buffer(128)
                if k32.GetVolumeNameForVolumeMountPointW(root.value, vol, 128):
                    v = vol.value
                    if "{" in v and "}" in v:
                        ids.add(v[v.index("{") + 1:v.index("}")].lower())
    except (OSError, ValueError, subprocess.SubprocessError, plistlib.InvalidFileException):
        pass
    return ids


def _hash(i):
    return hashlib.sha256(SALT + i.encode()).hexdigest()


def _license(folder):
    return pathlib.Path(folder) / SYSTEM / LICENSE


def check(folder):
    """"ok", "none" (no license), "bad" (another drive) or "unknown"."""
    f = _license(folder)
    try:
        stored = set(json.loads(f.read_text(encoding="utf-8")).get("ids", []))
    except FileNotFoundError:
        return "none"
    except (OSError, ValueError):
        return "bad"         # a damaged license is treated as a copy
    ids = drive_ids(folder)
    if not ids:
        return "unknown"
    return "ok" if any(_hash(i) in stored for i in ids) else "bad"


def bind(folder):
    ids = drive_ids(folder)
    if not ids:
        raise SystemExit(f"cannot identify the drive of {folder}")
    f = _license(folder)
    f.write_text(json.dumps({"v": 1, "ids": sorted(_hash(i) for i in ids)}),
                 encoding="utf-8")
    if sys.platform == "darwin":
        subprocess.run(["chflags", "hidden", str(f)], check=False)
    return len(ids)


def main(argv):
    if len(argv) < 2 or argv[0] not in ("bind", "check", "unbind"):
        raise SystemExit(__doc__)
    for folder in argv[1:]:
        if not (pathlib.Path(folder) / SYSTEM / "project.json").is_file():
            raise SystemExit(f"not a collection folder: {folder}")
        if argv[0] == "bind":
            print(f"bound {folder} ({bind(folder)} ids)")
        elif argv[0] == "unbind":
            _license(folder).unlink(missing_ok=True)
            print(f"unbound {folder}")
        else:
            print(f"{check(folder)}  {folder}")


if __name__ == "__main__":
    main(sys.argv[1:])
