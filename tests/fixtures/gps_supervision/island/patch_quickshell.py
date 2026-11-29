"""Apply the pinned QuickShell registration patch inside the RAM-only guest."""

import hashlib
import os
from pathlib import Path
import sys

ORIGINAL = "3492ebc608458465ce48411a56a23d6dce3f969abbed0470384c1509f6765969"
QT_DBUS = "5642887aa744ecdc8c05422c7dfd1549c61698bd4a82042f6572c980014319ad"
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
