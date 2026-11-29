"""Build QuickShell in a disposable, offline VM using read-only host inputs."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from record_package import digest, record

HERE = Path(__file__).resolve().parent
REVISION = "9b0f339b19057f4731bf3b48293307d7ef241671"
KERNEL = "9b87d03d1107d1e6c8336194d460796228beee482cce1e3f2a9dd99d172553af"
PKG_DB = Path("/var/lib/pacman/local")
SEEDS = """
bash coreutils tar patch gcc binutils glibc linux-api-headers cmake ninja
pkgconf qt6-base qt6-declarative qt6-svg qt6-wayland qt6-shadertools
wayland wayland-protocols vulkan-headers spirv-tools cli11 cpptrace polkit
libpipewire libxcb libdrm mesa jemalloc util-linux
""".split()
INIT = """#!/usr/bin/bash
set -euo pipefail
test -c /dev/null
mount -i -t proc proc /proc
mount -i -t sysfs sysfs /sys
mkdir -p /tmp
chmod 1777 /tmp
export PATH=/usr/bin HOME=/root
if /usr/bin/bash /build/build.sh /build; then
    echo GPS_QUICKSHELL_BUILD_OK
else
    echo GPS_QUICKSHELL_BUILD_FAILED
fi
sync
echo o > /proc/sysrq-trigger
"""


def read_fields(file):
    return {key: value.strip().splitlines() for key, value in
            re.findall(r"%([A-Z0-9]+)%\n([^%]*)", file.read_text())}


def dependency_name(value):
    return re.split(r"[<=>]", value, maxsplit=1)[0]


def packages():
    metadata = {}
    providers = {}
    for desc in sorted(PKG_DB.glob("*/desc")):
        data = read_fields(desc)
        name, = data["NAME"]
        metadata[name] = desc.parent, data
        for provides in data.get("PROVIDES", ()):
            providers.setdefault(dependency_name(provides), name)
    selected = {}
    remaining = SEEDS[:]
    while remaining:
        name = dependency_name(remaining.pop())
        name = name if name in metadata else providers[name]
        if name not in selected:
            directory, data = metadata[name]
            selected[name] = directory
            remaining.extend(data.get("DEPENDS", ()))
    return dict(sorted(selected.items()))


def populate(root):
    hashes = {}
    for directory in packages().values():
        for relative in read_fields(directory / "files").get("FILES", ()):
            if relative.endswith("/") or not relative.startswith((
                "usr/bin/", "usr/lib/", "usr/include/", "usr/share/cmake", "usr/share/pkgconfig/",
                "usr/share/wayland", "usr/share/qt6/",
            )):
                continue
            if relative == "usr/lib/dbus-daemon-launch-helper":
                continue
            source = Path("/") / relative
            destination = root / relative
            if destination.exists() or destination.is_symlink():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                destination.symlink_to(source.readlink())
                hashes[relative] = {"target": os.readlink(source)}
            else:
                shutil.copy2(source, destination)
                mode = stat.S_IMODE(destination.stat().st_mode) & 0o777
                destination.chmod(mode)
                with destination.open("rb") as content:
                    hashes[relative] = {"mode": f"{mode:04o}", "sha256": hashlib.file_digest(content, "sha256").hexdigest()}
    return hashes


def check_toolchain(manifest):
    actual = digest(manifest)
    if actual != (HERE / "toolchain.sha256").read_text().split()[0]:
        raise RuntimeError(f"Staged toolchain differs from qualified inputs: {actual}")


def restore_toolchain(snapshot, root, manifest):
    original = snapshot / "toolchain.json"
    check_toolchain(original)
    data = json.loads(original.read_text())
    for relative, expected in data["files"].items():
        source = snapshot / "root" / relative
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if "target" in expected:
            if os.readlink(source) != expected["target"]:
                raise RuntimeError(f"Toolchain symlink differs: {relative}")
            destination.symlink_to(expected["target"])
        else:
            if source.is_symlink():
                raise RuntimeError(f"Unexpected toolchain symlink: {relative}")
            shutil.copy2(source, destination)
            actual = digest(destination)
            mode = f"{stat.S_IMODE(destination.stat().st_mode):04o}"
            if actual != expected["sha256"] or mode != expected["mode"]:
                raise RuntimeError(f"Toolchain file differs: {relative}")
    shutil.copyfile(original, manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", type=Path, required=True)
    parser.add_argument("--source-git", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--toolchain-snapshot", type=Path,
                        help="restore the pinned toolchain from a previous build's root/usr and toolchain.json")
    args = parser.parse_args()
    if digest(args.kernel) != KERNEL:
        raise RuntimeError("Kernel differs from the qualified guest build input")
    output = args.output.resolve()
    output.mkdir()
    root = output / "root"
    root.mkdir()
    toolchain = output / "toolchain.json"
    if args.toolchain_snapshot:
        restore_toolchain(args.toolchain_snapshot, root, toolchain)
    else:
        hashes = populate(root)
        toolchain.write_text(json.dumps({
            "packages": [directory.name for directory in packages().values()],
            "files": hashes,
        }, indent=2) + "\n")
        check_toolchain(toolchain)
    for alias, target in (("lib64", "usr/lib"), ("lib", "usr/lib"), ("bin", "usr/bin")):
        (root / alias).symlink_to(target)
    for name in ("dev", "proc", "sys", "etc", "root", "build"):
        (root / name).mkdir(exist_ok=True)
    (root / "etc/os-release").write_text("ID=gps-quickshell-build-fixture\n")
    (root / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/bash\n")
    (root / "etc/group").write_text("root:x:0:\n")
    init = root / "build-init"
    init.write_text(INIT)
    init.chmod(0o755)
    for file in ("build.sh", "notification-registration.patch", "notification-registration.sha256"):
        shutil.copy2(HERE / file, root / "build" / file)
    with (root / "build/quickshell-source.tar").open("wb") as archive:
        subprocess.run(["git", "-C", args.source_git, "archive", "--format=tar", REVISION],
                       stdout=archive, check=True)
    disk = output / "build.ext4"
    subprocess.run(["mkfs.ext4", "-q", "-F", "-d", root, disk, "6G"], check=True)
    command = [
        "qemu-system-x86_64", "-nodefaults", "-no-user-config", "-nic", "none",
        "-machine", "q35,accel=tcg", "-cpu", "max", "-m", "4608", "-smp", "5",
        "-display", "none", "-monitor", "none", "-serial", "stdio", "-no-reboot",
        "-kernel", str(args.kernel), "-drive", f"file={disk},if=none,format=raw,id=build",
        "-device", "virtio-blk-pci,drive=build", "-append",
        "console=ttyS0 loglevel=4 root=/dev/vda rw init=/build-init panic=1",
    ]
    log = output / "build.log"
    with log.open("wb") as serial:
        subprocess.run(command, stdout=serial, stderr=subprocess.STDOUT, timeout=7200, check=True)
    if b"GPS_QUICKSHELL_BUILD_OK" not in log.read_bytes():
        raise RuntimeError(f"guest build failed; see {log}")
    for guest_file in ("quickshell-gps-guest.tar", "build/CMakeCache.txt"):
        destination = output / Path(guest_file).name
        subprocess.run(["debugfs", "-R", f"dump /build/{guest_file} {destination}", disk],
                       check=True)
        if not destination.is_file():
            raise RuntimeError(f"missing guest output: {guest_file}")
    record(output / "quickshell-gps-guest.tar", log, toolchain)


if __name__ == "__main__":
    main()
