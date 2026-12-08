"""Boot the fixture on a disposable systemd user manager in a RAM-only VM."""

import argparse
import glob
import gzip
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
LIB = f"/usr/lib/python{sys.version_info.major}.{sys.version_info.minor}"
SYSTEMD = "/usr/lib/systemd/systemd"
TOOLS = [
    SYSTEMD, "/usr/lib/systemd/systemd-executor", "/usr/bin/bash", "/usr/bin/mount", "/usr/bin/install",
    "/usr/bin/systemctl", "/usr/bin/systemd-run", "/usr/bin/python3",
]

INIT = """#!/usr/bin/bash
set -eu
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
exec /usr/lib/systemd/systemd --unit=gps-test.target
"""

USER_MANAGER = """[Unit]
Description=Disposable guest user manager
DefaultDependencies=no

[Service]
User=fixture
Group=fixture
Type=notify
Delegate=yes
Slice=user-4242.slice
Environment=HOME=/fixture-home XDG_RUNTIME_DIR=/run/user/4242
ExecStartPre=+/usr/bin/install -d -m 0700 -o 4242 -g 4242 /run/user/4242
ExecStart=/usr/lib/systemd/systemd --user
"""

GUEST_TEST = """[Unit]
Description=GPS guest test driver
DefaultDependencies=no
Requires=user@4242.service
After=user@4242.service

[Service]
Type=oneshot
User=fixture
Group=fixture
Environment=HOME=/fixture-home XDG_RUNTIME_DIR=/run/user/4242 PYTHONDONTWRITEBYTECODE=1
Environment=GPS_TEST_HOST_BOOT={host_boot} GPS_TEST_PROOF_ONLY={proof}
ExecStart=/usr/bin/python3 -u /fixture/scenarios.py
StandardOutput=tty
StandardError=tty
TTYPath=/dev/ttyS0
TimeoutStartSec=325
"""


def write(root, path, value, mode=0o644):
    dest = root / path.lstrip("/")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(value)
    dest.chmod(mode)


def stage_guest(root, proof_only):
    for name in ("dev", "proc", "sys", "run", "tmp", "fixture-home", "usr"):
        (root / name).mkdir()
    root.joinpath("tmp").chmod(0o1777)
    root.joinpath("bin").symlink_to("usr/bin")
    root.joinpath("lib").symlink_to("usr/lib")
    root.joinpath("lib64").symlink_to("usr/lib")
    root.joinpath("usr/lib64").symlink_to("lib")
    (root / "usr/bin").mkdir()
    root.joinpath("usr/bin/sh").symlink_to("bash")
    shutil.copytree(LIB, root / LIB.lstrip("/"),
                    ignore=shutil.ignore_patterns("site-packages", "__pycache__", "_tkinter*"))

    def copy_binary(path):
        dest = root / path.lstrip("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(path, dest)

    library_inputs = [*TOOLS, *(path for path in glob.glob(f"{LIB}/lib-dynload/*.so")
                                if not Path(path).name.startswith("_tkinter"))]
    for executable in library_inputs:
        if executable in TOOLS:
            copy_binary(executable)
        line_output = subprocess.run(["ldd", executable], check=True, text=True,
                                     capture_output=True).stdout
        if "not found" in line_output:
            raise RuntimeError(line_output)
        for library in re.findall(r"(?:=> |^\s*)(/[^ \n]+) \(", line_output, re.M):
            copy_binary(library)

    write(root, "/init", INIT, 0o755)
    write(root, "/etc/os-release", "ID=gps-fixture\nPRETTY_NAME=GPS disposable fixture\n")
    write(root, "/etc/passwd",
          "root:x:0:0:root:/root:/bin/bash\nfixture:x:4242:4242:fixture:/fixture-home:/bin/bash\n")
    write(root, "/etc/group", "root:x:0:\nfixture:x:4242:\n")
    write(root, "/etc/nsswitch.conf", "passwd: files\ngroup: files\n")
    write(root, "/etc/systemd/system/user@4242.service", USER_MANAGER)
    write(root, "/etc/systemd/system/gps-test.service", GUEST_TEST.format(
        host_boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        proof=int(proof_only),
    ))
    write(root, "/etc/systemd/system/gps-test.target", """[Unit]
Description=GPS fixture boot
DefaultDependencies=no
Requires=gps-test.service
After=gps-test.service
""")
    write(root, "/etc/systemd/user/default.target", "[Unit]\nDescription=Fixture user default\n")
    for target in ("basic", "sysinit", "shutdown"):
        write(root, f"/etc/systemd/user/{target}.target", "[Unit]\nDefaultDependencies=no\n")
    for path in HERE.glob("*.py"):
        if path.name != Path(__file__).name:
            write(root, f"/fixture/{path.name}", path.read_text())
    if not proof_only:
        units = HERE / "units"
        for path in units.rglob("*"):
            if path.is_file():
                write(root, f"/etc/systemd/user/{path.relative_to(units)}", path.read_text())


def build_initramfs(root, image):
    with gzip.open(image, "wb", compresslevel=1) as compressed:
        entries = b"".join(f"./{path.relative_to(root)}".encode() + b"\0"
                           for path in sorted(root.rglob("*")))
        archive = subprocess.run(
            ["cpio", "--null", "-o", "-H", "newc", "--owner=0:0", "--quiet"],
            cwd=root, input=entries, capture_output=True, check=True,
        )
        compressed.write(archive.stdout)


def main(stage=stage_guest, *, graphical=False, final_check=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--proof-only", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="gps-supervision-vm-") as temp:
        root = Path(temp) / "root"
        root.mkdir()
        stage(root, args.proof_only, args.kernel) if graphical else stage(root, args.proof_only)
        image = Path(temp) / "guest.cpio.gz"
        build_initramfs(root, image)

        # This is the isolation boundary. The guest has no disks, mounted host
        # directories, devices forwarded from the host, or network interface.
        command = [
            "qemu-system-x86_64", "-nodefaults", "-no-user-config", "-nic", "none",
            "-machine", "q35,accel=tcg", "-cpu", "max",
            "-m", "2304" if graphical else "768", "-smp", "2",
            *(["-device", "bochs-display"] if graphical else []),
            "-display", "none", "-monitor", "none", "-serial", "stdio", "-no-reboot",
            "-kernel", str(args.kernel), "-initrd", str(image), "-append",
            "console=ttyS0 loglevel=4 panic=1 gps_supervision_fixture=1",
        ]
        print(f"RAM-only VM, no host shares or network, using {args.kernel}", flush=True)
        completed = bytearray()
        deadline = time.monotonic() + (540 if graphical else 345)
        with subprocess.Popen(command, env={"PATH": "/usr/bin"}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, bufsize=0) as vm:
            while select.select([vm.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                chunk = vm.stdout.read(4096)
                if not chunk:
                    break
                completed.extend(chunk)
                sys.stdout.buffer.write(chunk)
                sys.stdout.flush()
                if b"GPS_GUEST_DONE" in completed.splitlines() or time.monotonic() >= deadline:
                    break
            if vm.poll() is None:
                vm.kill()
        isolation = b"GPS_GRAPHICAL_ISOLATION_OK " if graphical else b"GPS_ISOLATION_OK "
        lines = completed.splitlines()
        if b"GPS_GUEST_DONE" not in lines or isolation not in completed:
            return 1
        if not args.proof_only:
            if (b"GPS_GRAPHICAL_OK" if graphical else b"GPS_SCENARIOS_OK") not in lines:
                return 1
            if final_check is not None and not final_check(completed):
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
