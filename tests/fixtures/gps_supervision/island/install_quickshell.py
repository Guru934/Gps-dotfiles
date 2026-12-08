"""Install or restore only the private QuickShell executable in the disposable guest."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

from patch_quickshell import BINARY, ORIGINAL, QT_DBUS, SOURCE


def digest(file):
    with file.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def install(action):
    flags = set(Path("/proc/cmdline").read_text().split())
    if (os.geteuid() != 0 or not {"gps_supervision_fixture=1", "gps_sddm_fixture=1"} <= flags
            or not Path("/etc/os-release").read_text().startswith("ID=gps-fixture\n")):
        raise SystemExit("QuickShell installation requires the disposable GPS SDDM guest")
    if digest(SOURCE) != ORIGINAL or digest(Path("/usr/lib/libQt6DBus.so.6")) != QT_DBUS:
        raise SystemExit("Unexpected guest QuickShell or QtDBus input")
    manifest = json.loads(BINARY.with_suffix(".json").read_text())
    archive = BINARY.with_suffix(".tar")
    if action == "install":
        if BINARY.exists() or digest(archive) != manifest["package"]:
            raise SystemExit("QuickShell package or install destination differs")
        with tarfile.open(archive, "r:") as package:
            members = [member for member in package if member.name == "./usr/bin/quickshell"]
            if len(members) != 1 or not members[0].isfile() or members[0].mode != 0o755:
                raise SystemExit("Invalid QuickShell package executable")
            with package.extractfile(members[0]) as payload:
                contents = payload.read()
        expected = manifest["binary"]
    elif action == "rollback":
        if digest(BINARY) != manifest["binary"]:
            raise SystemExit("QuickShell restore requires the installed candidate")
        # Retire the managed launcher before checking the native job and
        # cgroup barrier. This guest never re-enables it after stock restore.
        with BINARY.with_suffix(".disabled").open("x") as fence:
            fence.write("supervised Island disabled after rollback\n")
        verified = subprocess.run(
            ["/usr/bin/python3", "-c",
             "from control import Manager; raise SystemExit(0 if Manager().drained() else 1)"],
            cwd="/fixture", user=4242, group=4242, extra_groups=[], check=False, timeout=30,
            env={"PATH": "/usr/bin", "HOME": "/fixture-home", "XDG_RUNTIME_DIR": "/run/user/4242",
                 "PYTHONDONTWRITEBYTECODE": "1"},
        )
        if verified.returncode != 0:
            raise SystemExit("Rollback requires a drained guest fixture")
        for entry in Path("/proc").glob("[0-9]*/exe"):
            try:
                if entry.readlink() == BINARY:
                    raise SystemExit("Stop the guest Island before QuickShell rollback")
            except (FileNotFoundError, PermissionError):
                continue
        contents = SOURCE.read_bytes()
        expected = ORIGINAL
    else:
        raise SystemExit("Unknown QuickShell install action")
    if hashlib.sha256(contents).hexdigest() != expected:
        raise SystemExit("Unexpected QuickShell executable identity")
    temporary = BINARY.with_suffix(".new")
    with temporary.open("xb") as output:
        output.write(contents)
        output.flush()
        os.fsync(output.fileno())
    temporary.chmod(0o755)
    temporary.replace(BINARY)
    assert digest(BINARY) == expected and digest(SOURCE) == ORIGINAL
    print("GPS_QUICKSHELL_GUEST_" + action.upper(), json.dumps({
        "package": manifest["package"], "binary": expected, "stock": ORIGINAL,
    }), flush=True)
    if action == "rollback":
        ready = Path("/run/user/4242/island-rollback-ready")
        with ready.open("x") as marker:
            marker.write(expected + "\n")


if __name__ == "__main__":
    install(sys.argv[1])
