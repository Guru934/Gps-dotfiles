"""Stage installed Hyprland and UWSM in the diskless fixture guest."""

import re
from pathlib import Path
import shutil
import subprocess
import sys

from run_vm import HERE, INIT, LIB, main, stage_guest, write

USER = Path("/usr/lib/systemd/user")
SYSTEM = Path("/usr/lib/systemd/system")
GRAPHICAL = HERE / "graphical"

PROGRAMS = (
    "/usr/bin/Hyprland", "/usr/bin/hyprctl", "/usr/bin/uwsm", "/usr/bin/seatd",
    "/usr/bin/dbus-broker-launch", "/usr/bin/dbus-broker", "/usr/bin/dbus-daemon",
    "/usr/bin/systemd-cat", "/usr/bin/systemd-notify", "/usr/bin/systemd-escape",
    "/usr/bin/busctl", "/usr/bin/journalctl", "/usr/bin/env", "/usr/bin/chmod",
    "/usr/bin/chown", "/usr/bin/kmod", "/usr/bin/sleep", "/usr/bin/rm",
    "/usr/bin/tr", "/usr/bin/cat", "/usr/bin/ls", "/usr/bin/pkgconf",
    "/usr/lib/systemd/systemd-journald", "/usr/lib/libEGL_mesa.so.0",
    "/usr/lib/dri/libdril_dri.so", "/usr/lib/gbm/dri_gbm.so", "/usr/lib/libwayland-client.so.0",
    f"{LIB}/site-packages/_dbus_bindings.cpython-{sys.version_info.major}{sys.version_info.minor}-x86_64-linux-gnu.so",
)
RUNTIME = "/run/user/4242"


def stage(root, proof_only, kernel):
    stage_guest(root, proof_only)
    (root / "usr/bin/insmod").symlink_to("kmod")
    (root / "usr/bin/hyprland").symlink_to("Hyprland")
    (root / "usr/bin/pkg-config").symlink_to("pkgconf")

    def copy(path):
        path = Path(path)
        dest = root / path.relative_to("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            if path.is_dir():
                shutil.copytree(path, dest, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(path, dest)

    for binary in PROGRAMS:
        copy(binary)
        if Path(binary).read_bytes()[:4] != b"\x7fELF":
            continue
        libraries = subprocess.run(["ldd", binary], check=True, capture_output=True, text=True).stdout
        if "not found" in libraries:
            raise RuntimeError(libraries)
        for library in re.findall(r"(?:=> |^\s*)(/[^ \n]+) \(", libraries, re.M):
            copy(library)

    for path in ("/usr/share/uwsm", "/usr/lib/uwsm", f"{LIB}/site-packages/dbus",
                 f"{LIB}/site-packages/xdg", "/usr/share/dbus-1/session.conf",
                 "/usr/share/dbus-1/system.conf", "/usr/share/glvnd/egl_vendor.d/50_mesa.json",
                 "/usr/share/xkeyboard-config-2", "/usr/share/fonts/TTF/DejaVuSans.ttf"):
        copy(path)
    for name in ("aquamarine", "hyprutils", "hyprgraphics", "hyprcursor", "hyprlang"):
        copy(f"/usr/lib/pkgconfig/{name}.pc")
    for name in ("swrast", "kms_swrast", "bochs"):
        (root / f"usr/lib/dri/{name}_dri.so").symlink_to("libdril_dri.so")
    for path in [*USER.glob("wayland-*"), *USER.glob("graphical-session*"),
                 *USER.glob("xdg-desktop-autostart*"), USER / "dbus.socket",
                 USER / "dbus-broker.service", *(USER / f"{x}.slice" for x in ("session", "app", "background")),
                 *SYSTEM.glob("systemd-journald*.socket"), SYSTEM / "systemd-journald.service"]:
        copy(path)
    (root / "usr/lib/systemd/user/dbus.service").symlink_to("dbus-broker.service")
    (root / "etc/systemd/user/default.target").write_text("[Unit]\nWants=dbus.socket\n")
    (root / "etc/group").write_text("root:x:0:\nfixture:x:4242:\ndbus:x:81:\nsystemd-journal:x:190:fixture\n")
    with (root / "etc/passwd").open("a") as users:
        users.write("dbus:x:81:81:D-Bus:/nonexistent:/bin/sh\n")
    write(root, "/etc/machine-id", "")
    write(root, "/etc/fonts/fonts.conf",
          '<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n'
          '<fontconfig><dir>/usr/share/fonts/TTF</dir><cachedir prefix="xdg">fontconfig</cachedir></fontconfig>\n')
    write(root, "/etc/systemd/journald.conf", "[Journal]\nStorage=volatile\nReadKMsg=no\nForwardToConsole=yes\nTTYPath=/dev/ttyS0\nMaxLevelConsole=debug\n")
    # Character devices and permissions are created inside the guest initramfs.
    # No host render node, display socket, or GPU acceleration is passed in.
    mods = []
    for name in ("bochs",):
        paths = list(kernel.parent.glob(f"kernel/**/{name}.ko*"))
        if len(paths) != 1:
            raise RuntimeError(f"Could not find one installed module for {name} beside {kernel}")
        module = paths[0]
        dest = f"/fixture/{name}.ko"
        if module.suffix == ".zst":
            with (root / dest[1:]).open("wb") as out:
                subprocess.run(["zstd", "-dc", module], stdout=out, check=True)
        elif module.suffix == ".ko":
            shutil.copy2(module, root / dest[1:])
        else:
            raise RuntimeError(f"Unsupported compression for {module}")
        mods.append(f"insmod {dest}")
    init = "\n".join(mods) + "\nchown 4242:4242 /fixture-home\nchmod 0700 /fixture-home\n"
    init += "chmod 0666 /dev/dri/*\n"
    write(root, "/init", INIT.replace("exec /usr", init + "exec /usr"), 0o755)

    def guest_service(name, start, **service):
        settings = "\n".join(f"{key}={value}" for key, value in service.items())
        write(root, f"/etc/systemd/system/{name}.service",
              f"[Unit]\nDefaultDependencies=no\n[Service]\nExecStart={start}\n{settings}\n")

    guest_service("probe-bus", "/usr/bin/dbus-daemon --system --nofork --nopidfile", Type="exec", RuntimeDirectory="dbus")
    user = root / "etc/systemd/system/user@4242.service"
    user.write_text(user.read_text().replace("Type=notify", "Type=notify\n"
                    "Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/4242/bus"))
    test = root / "etc/systemd/system/gps-test.service"
    test.write_text(test.read_text().replace("/fixture/scenarios.py", "/fixture/graphical/accept.py")
                    .replace("Requires=user@4242.service", "Requires=user@4242.service probe-bus.service systemd-journald.socket")
                    .replace("After=user@4242.service", "After=user@4242.service probe-bus.service")
                    .replace("ExecStart=", f"Environment=DBUS_SESSION_BUS_ADDRESS=unix:path={RUNTIME}/bus\nExecStart=")
                    .replace("TimeoutStartSec=325", "TimeoutStartSec=520"))
    for path in GRAPHICAL.iterdir():
        if path.is_file():
            write(root, f"/fixture/graphical/{path.name}", path.read_text())
    if proof_only:
        return
    write(root, "/fixture/uwsm_context.py", (GRAPHICAL / "uwsm_context.py").read_text())
    write(root, "/usr/share/wayland-sessions/hyprland.desktop",
          "[Desktop Entry]\nName=Hyprland\nExec=/usr/bin/Hyprland --config /fixture/graphical/hyprland.lua\n"
          "Type=Application\nDesktopNames=Hyprland\n")
    write(root, "/usr/share/wayland-sessions/hyprland-second.desktop",
          "[Desktop Entry]\nName=Hyprland second\nExec=/usr/bin/Hyprland --config /fixture/graphical/hyprland.lua\n"
          "Type=Application\nDesktopNames=Hyprland\n")
    guest_service("probe-seat", "/usr/bin/seatd -g fixture",
                  Environment="SEATD_VTBOUND=0", Type="simple")
    # Activation occurs only after proof, through a driver-created request file.
    write(root, "/etc/systemd/system/probe-seat.path",
          "[Unit]\nDefaultDependencies=no\n[Path]\nPathExists=/run/user/4242/probe-seat\n")
    test.write_text(test.read_text().replace("Requires=user@", "Wants=probe-seat.path\nRequires=user@"))
    write(root, "/etc/systemd/user/gps-probe-residual.service",
          "[Service]\nType=exec\nSlice=gpsprobe.slice\nExecStart=/usr/bin/sleep infinity\n")
    # Bind the carried-over inert units to the actual guest UWSM graph.
    anchor = root / "etc/systemd/user/gps-probe-session@.service"
    anchor.write_text(anchor.read_text().replace("gps-probe-envelope.target", "wayland-session-envelope@hyprland.desktop.target")
                      .replace("gps-probe-compositor@a.service", "wayland-wm@hyprland.desktop.service"))
    for pattern in ("gps-probe-compositor*", "gps-probe-envelope.target", "gps-probe-logout.target"):
        for path in anchor.parent.glob(pattern):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()


def proof_of_crash(output):
    _, marker, after = output.partition(b"GPS_CRASH_REQUEST ")
    service = b"wayland-wm@hyprland.desktop.service:"
    records = b"\n".join(line for line in after.splitlines() if service in line)
    if not marker or not all(text in records for text in (
            b"status=9/KILL", b"Failed with result 'signal'", b"Triggering OnFailure=")):
        print("Guest serial did not record all required compositor failure events", file=sys.stderr)
        return False
    print("GPS_CRASH_JOURNAL_OK status=9/KILL result=signal OnFailure=triggered")
    return True


if __name__ == "__main__":
    sys.exit(main(stage, graphical=True, final_check=proof_of_crash))
