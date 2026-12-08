"""Record the exact installable artifact of a completed fixture build."""

import argparse
import hashlib
import json
from pathlib import Path
import tarfile

HERE = Path(__file__).resolve().parent
REVISION = "9b0f339b19057f4731bf3b48293307d7ef241671"


def digest(file):
    with file.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def record(package, build_log, toolchain=None):
    output = build_log.read_text(errors="replace")
    if toolchain is not None:
        expected = (HERE / "toolchain.sha256").read_text().split()[0]
        if digest(toolchain) != expected or "GPS_QUICKSHELL_BUILD_OK" not in output:
            raise RuntimeError("Guest build or toolchain verification failed")
    with tarfile.open(package, "r:") as archive, archive.extractfile("./usr/bin/quickshell") as executable:
        binary = hashlib.file_digest(executable, "sha256").hexdigest()
    package_hash = digest(package)
    if (f"{binary}  installed/usr/bin/quickshell" not in output
            or f"{package_hash}  quickshell-gps-guest.tar" not in output
            or f"revision {REVISION}" not in output):
        raise RuntimeError("Package identity differs from build output")
    manifest = {
        "revision": REVISION,
        "patch": digest(HERE / "notification-registration.patch"),
        "toolchain": digest(toolchain) if toolchain else None,
        "package": package_hash,
        "binary": binary,
    }
    package.with_suffix(".json").write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("build_log", type=Path)
    parser.add_argument("--toolchain", type=Path)
    args = parser.parse_args()
    record(args.package, args.build_log, args.toolchain)
