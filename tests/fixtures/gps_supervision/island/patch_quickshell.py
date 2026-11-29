"""Apply the pinned QuickShell registration patch inside the RAM-only guest."""

import hashlib
import os
from pathlib import Path
import sys

ORIGINAL = "d48b179a21673274f42213ef7464c19698751c93ed10ebd9e92b7923b70333f1"
QT_DBUS = "988913acdda961131ab697ae03f21687af245d1c99a6484c8320b2e34fbff711"
SOURCE = Path("/usr/bin/quickshell")
BINARY = Path("/fixture/island/quickshell")
RETRY_OFFSET = 0x398D00
RETRY_PROLOGUE = bytes.fromhex("f3 0f 1e fa 48 83 ec 48")
RETRY_MESSAGE = b"Registration will be attempted again if the active service is unregistered."
CONFLICT_MESSAGE = b"Notification registration requires an explicit Island restart."


def patch(binary, qt_dbus):
    if hashlib.sha256(binary).hexdigest() != ORIGINAL or hashlib.sha256(qt_dbus).hexdigest() != QT_DBUS:
        raise ValueError("QuickShell or QtDBus build differs from the reviewed input")
    if binary[RETRY_OFFSET:RETRY_OFFSET + len(RETRY_PROLOGUE)] != RETRY_PROLOGUE:
        raise ValueError("QuickShell notification retry entry point differs")
    if binary.count(RETRY_MESSAGE + b"\0") != 1:
        raise ValueError("QuickShell notification retry diagnostic differs")
    output = bytearray(binary)
    # Preserve the indirect branch landing pad and return before the stack prologue.
    output[RETRY_OFFSET + 4] = 0xC3
    return output.replace(RETRY_MESSAGE + b"\0",
                          CONFLICT_MESSAGE.ljust(len(RETRY_MESSAGE), b"\0") + b"\0")


def main():
    flags = set(Path("/proc/cmdline").read_text().split())
    if (os.geteuid() != 0 or not {"gps_supervision_fixture=1", "gps_sddm_fixture=1"} <= flags
            or not Path("/etc/os-release").read_text().startswith("ID=gps-fixture\n")):
        sys.exit("QuickShell patch requires the disposable GPS SDDM guest")
    output = patch(SOURCE.read_bytes(), Path("/usr/lib/libQt6DBus.so.6").read_bytes())
    with BINARY.open("xb") as executable:
        executable.write(output)
    BINARY.chmod(0o755)
    print("GPS_ISLAND_PATCH", hashlib.sha256(output).hexdigest(), flush=True)


if __name__ == "__main__":
    main()
