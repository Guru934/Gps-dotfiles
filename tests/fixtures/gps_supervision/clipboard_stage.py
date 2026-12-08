"""Stage the guest-only supervised clipboard text watcher without touching Main or Island behavior."""

from pathlib import Path
import shutil
import subprocess
import tempfile

import island_stage
import main_stage
from run_vm import HERE, write
from sddm_stage import stage_elf

CLIPBOARD = HERE / "clipboard"
SOURCE = main_stage.SOURCE

STAGE_BINARIES = (
    "/usr/bin/wl-paste",
    "/usr/bin/wl-copy",
    "/usr/bin/cliphist",
    "/usr/bin/flock",
    "/usr/bin/dirname",
    "/usr/bin/grep",
    "/usr/bin/head",
    "/usr/bin/mkdir",
    "/usr/bin/mktemp",
    "/usr/bin/sed",
    "/usr/bin/wc",
    "/usr/bin/true",
    "/usr/bin/node",
)

STAGE_SCRIPTS = (
    "scripts/gps-clip-store",
    "scripts/gps-clip-privacy",
    "scripts/gps-clipboard",
)

EXT_DATA_CONTROL_XML = "/usr/share/wayland-protocols/staging/ext-data-control/ext-data-control-v1.xml"
WLR_DATA_CONTROL_XML = "/usr/share/qt6/wayland/protocols/wlr-data-control/wlr-data-control-unstable-v1.xml"


def compile_clipboard_watcher(root):
    stage_elf(root, "/usr/lib/libwayland-client.so.0")
    out_bin = root / "fixture/clipboard/gps-clip-watch"
    out_src = root / "fixture/clipboard/gps-clip-test-source"
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="gps-clip-watch-build-") as build_dir:
        bdir = Path(build_dir)
        ext_h = bdir / "ext-data-control-v1-client-protocol.h"
        ext_c = bdir / "ext-data-control-v1-protocol.c"
        wlr_h = bdir / "wlr-data-control-unstable-v1-client-protocol.h"
        wlr_c = bdir / "wlr-data-control-unstable-v1-protocol.c"
        subprocess.run(["wayland-scanner", "client-header", EXT_DATA_CONTROL_XML, str(ext_h)], check=True)
        subprocess.run(["wayland-scanner", "private-code", EXT_DATA_CONTROL_XML, str(ext_c)], check=True)
        subprocess.run(["wayland-scanner", "client-header", WLR_DATA_CONTROL_XML, str(wlr_h)], check=True)
        subprocess.run(["wayland-scanner", "private-code", WLR_DATA_CONTROL_XML, str(wlr_c)], check=True)
        for src_path, target in (
            (SOURCE / "scripts/gps-clip-watch.c", out_bin),
            (CLIPBOARD / "test_source.c", out_src),
        ):
            subprocess.run(
                [
                    "cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                    f"-I{bdir}",
                    str(src_path),
                    str(ext_c),
                    str(wlr_c),
                    "-lwayland-client",
                    "-o", str(target),
                ],
                check=True,
            )
            target.chmod(0o755)


def stage(root, proof_only, kernel, *, run_id, profile, quickshell_package,
          notification_only=False, lifecycle_only=False, teardown_only=False, restart_only=False):
    island_stage.stage(
        root, proof_only, kernel,
        run_id=run_id, profile=profile, quickshell_package=quickshell_package,
        notification_only=notification_only, lifecycle_only=lifecycle_only,
        teardown_only=teardown_only, restart_only=restart_only,
    )
    for program in STAGE_BINARIES:
        stage_elf(root, program)

    for rel in STAGE_SCRIPTS:
        src = SOURCE / rel
        dst = root / "fixture/gps" / rel
        shutil.copy2(src, dst)
        dst.chmod(0o755)

    compile_clipboard_watcher(root)

    for path in CLIPBOARD.glob("*.py"):
        write(root, f"/fixture/clipboard/{path.name}", path.read_text())
    write(root, "/fixture/clipboard_control.py", (HERE / "clipboard_control.py").read_text())
    write(root, "/fixture/clipboard/profile", "clipboard-text\n")

    if not proof_only:
        for unit in CLIPBOARD.glob("*.service"):
            write(root, f"/etc/systemd/user/{unit.name}", unit.read_text())
        write(root, "/etc/systemd/system/gps-clipboard-rollback.socket",
              "[Unit]\nDefaultDependencies=no\nRequires=user-runtime-dir@4242.service\n"
              "After=user-runtime-dir@4242.service\n"
              "[Socket]\nListenStream=/run/gps-clipboard-rollback.sock\n"
              "SocketMode=0666\nAccept=yes\n")
        write(root, "/etc/systemd/system/gps-clipboard-rollback@.service",
              "[Unit]\nDefaultDependencies=no\n"
              "[Service]\nType=simple\n"
              "ExecStart=/usr/bin/python3 /fixture/clipboard/rollback.py\n"
              "StandardInput=socket\n"
              "StandardOutput=tty\nStandardError=tty\nTTYPath=/dev/ttyS0\n")
        test = root / "etc/systemd/system/gps-test.service"
        test.write_text(
            test.read_text()
            .replace("Wants=gps-island-rollback.path\n",
                     "Wants=gps-island-rollback.path gps-clipboard-rollback.socket\n")
            .replace("After=gps-island-rollback.path\n",
                     "After=gps-island-rollback.path gps-clipboard-rollback.socket\n")
            .replace("TimeoutStartSec=2200", "TimeoutStartSec=2500")
        )
