"""Stage a real SDDM, PAM and logind stack in the existing RAM-only guest."""

import json
from pathlib import Path
import re
import secrets
import shutil
import subprocess

import run_graphical
from run_vm import HERE, write

SYSTEM = Path("/usr/lib/systemd/system")
SDDM = HERE / "sddm"

# Copy package code and assets only. Guest account records and PAM files are
# generated below. No host configuration or host runtime trees are staged.
EXECUTABLES = (
    "/usr/bin/sddm", "/usr/bin/sddm-greeter-qt6", "/usr/lib/sddm/sddm-helper",
    "/usr/bin/start-hyprland", "/usr/lib/Xorg", "/usr/bin/xauth", "/usr/bin/xkbcomp",
    "/usr/bin/loginctl", "/usr/bin/udevadm", "/usr/bin/setpriv", "/usr/bin/false",
    "/usr/lib/systemd/systemd-logind", "/usr/lib/systemd/systemd-user-runtime-dir",
    "/usr/lib/security/pam_unix.so", "/usr/lib/security/pam_systemd.so",
    "/usr/lib/security/pam_permit.so", "/usr/lib/security/pam_loginuid.so",
    "/usr/lib/security/pam_deny.so",
    "/usr/bin/unix_chkpwd",
)

CANDIDATE_SDDM = """[Desktop Entry]
Name=GPS direct Hyprland (UWSM)
Exec=/fixture/sddm/select-direct
TryExec=/fixture/sddm/select-direct
Type=Application
DesktopNames=Hyprland
"""

CANDIDATE_UWSM = """[Desktop Entry]
Name=Hyprland
Exec=/usr/bin/Hyprland
Type=Application
DesktopNames=Hyprland
"""

SDDM_CONF = """[General]
DisplayServer=x11
GreeterEnvironment=QT_QUICK_BACKEND=software,LIBGL_ALWAYS_SOFTWARE=1

[Theme]
Current=gps-fixture

[Autologin]
User=
Session=
Relogin=false

[Users]
RememberLastUser=false
RememberLastSession=false

[X11]
ServerPath=/usr/lib/Xorg
ServerArguments=-nolisten tcp
DisplayCommand=/usr/share/sddm/scripts/Xsetup
DisplayStopCommand=/usr/share/sddm/scripts/Xstop

[Wayland]
SessionDir=/usr/share/wayland-sessions
SessionCommand=/usr/share/sddm/scripts/wayland-session
"""

XORG_CONF = """Section "Device"
    Identifier "Guest Bochs DRM"
    Driver "modesetting"
    Option "AccelMethod" "none"
EndSection
"""

PAM_LOGIN = """#%PAM-1.0
auth required pam_unix.so
account required pam_unix.so
session optional pam_loginuid.so
session required pam_systemd.so
session required pam_unix.so
"""
PAM_GREETER = """#%PAM-1.0
auth required pam_permit.so
account required pam_permit.so
session required pam_systemd.so
"""


def stage_package_file(root, path):
    source = Path(path)
    dest = root / source.relative_to("/")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        shutil.copy2(source, dest)
    return dest


def package_version(name):
    database = Path("/var/lib/pacman/local")
    matches = []
    for record in database.glob(f"{name}-*/desc"):
        fields = record.read_text().splitlines()
        if fields[fields.index("%NAME%") + 1] == name:
            matches.append(fields[fields.index("%VERSION%") + 1])
    if len(matches) != 1 or not re.fullmatch(r"[A-Za-z0-9.+:_-]+", matches[0]):
        raise RuntimeError(f"Could not identify installed package {name}")
    return matches[0]


def stage_elf(root, path):
    dest = stage_package_file(root, path)
    with dest.open("rb") as contents:
        if contents.read(4) != b"\x7fELF":
            return
    libraries = subprocess.run(["ldd", path], check=True, text=True, capture_output=True).stdout
    if "not found" in libraries:
        raise RuntimeError(libraries)
    for library in re.findall(r"(?:=> |^\s*)(/[^ \n]+) \(", libraries, re.M):
        stage_package_file(root, library)


def stage_qt_and_xorg(root):
    for directory in ("/usr/lib/qt6/qml/QtQuick", "/usr/lib/qt6/qml/QtQml"):
        for path in Path(directory).rglob("*"):
            if path.is_file():
                stage_elf(root, path)
    stage_elf(root, "/usr/lib/qt6/plugins/platforms/libqxcb.so")
    for path in (
        "/usr/lib/xorg/modules/drivers/modesetting_drv.so",
        "/usr/lib/xorg/modules/input/libinput_drv.so",
        "/usr/lib/xorg/modules/libshadow.so",
        "/usr/lib/xorg/modules/libfbdevhw.so",
        "/usr/lib/xorg/modules/extensions/libglx.so",
    ):
        stage_elf(root, path)
    for name in ("10-quirks.conf", "40-libinput.conf"):
        stage_package_file(root, Path("/usr/share/X11/xorg.conf.d") / name)
    for directory in ("/usr/share/X11/xkb", "/usr/share/X11/locale"):
        dest = root / directory.lstrip("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if Path(directory).is_symlink():
            dest.symlink_to(Path(directory).readlink())
        else:
            shutil.copytree(directory, dest)
    (root / "var/lib/xkb").mkdir(parents=True)


def stage_logind(root, kernel):
    for name in (
        "systemd-logind.service", "user@.service", "user-runtime-dir@.service",
        "dbus.socket", "dbus-broker.service",
        "systemd-udevd.service", "systemd-udevd-kernel.socket", "systemd-udevd-varlink.socket",
    ):
        stage_package_file(root, SYSTEM / name)
    for name in ("exit.target", "shutdown.target", "systemd-exit.service"):
        stage_package_file(root, Path("/usr/lib/systemd/user") / name)
    (root / "usr/lib/systemd/system/dbus.service").symlink_to("dbus-broker.service")
    (root / "etc/systemd/system/probe-bus.service").unlink()
    for name in ("basic", "sysinit", "shutdown"):
        write(root, f"/etc/systemd/system/{name}.target", "[Unit]\nDefaultDependencies=no\n")
    write(root, "/etc/systemd/system/systemd-logind.service.d/fixture.conf",
          "[Unit]\nDefaultDependencies=no\nWants=\nWants=user.slice\n"
          "Requires=dbus.service probe-udev-trigger.service\n"
          "After=dbus.service probe-udev-trigger.service\n"
          "[Service]\nRestart=no\n")
    write(root, "/etc/systemd/system/systemd-udevd.service.d/fixture.conf",
          "[Unit]\nWants=\nRequires=systemd-udevd-kernel.socket systemd-udevd-varlink.socket\n"
          "After=systemd-udevd-kernel.socket systemd-udevd-varlink.socket\n"
          "[Service]\nRestart=no\n")
    write(root, "/etc/systemd/system/probe-udev-trigger.service",
          "[Unit]\nDefaultDependencies=no\nRequires=systemd-udevd.service\nAfter=systemd-udevd.service\n"
          "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
          "ExecStart=/usr/bin/udevadm trigger --action=add --settle\n")
    (root / "usr/lib/systemd/systemd-udevd").symlink_to("../../bin/udevadm")
    for name in ("50-udev-default.rules", "60-drm.rules", "60-input-id.rules", "70-uaccess.rules",
                 "71-seat.rules", "73-seat-late.rules"):
        stage_package_file(root, Path("/usr/lib/udev/rules.d") / name)
    for name in ("modules.alias", "modules.alias.bin", "modules.dep", "modules.dep.bin",
                 "modules.builtin", "modules.builtin.bin", "modules.builtin.alias.bin",
                 "modules.softdep", "modules.weakdep"):
        stage_package_file(root, kernel.parent / name)
    for name in ("org.freedesktop.login1.conf", "org.freedesktop.systemd1.conf"):
        stage_package_file(root, Path("/usr/share/dbus-1/system.d") / name)
    stage_package_file(root, "/usr/share/dbus-1/system-services/org.freedesktop.systemd1.service")
    (root / "etc/systemd/system/user@4242.service").unlink()
    write(root, "/etc/pam.d/systemd-user", PAM_GREETER)
    write(root, "/etc/pam.d/sddm", PAM_LOGIN)
    write(root, "/etc/pam.d/sddm-greeter", PAM_GREETER)
    write(root, "/etc/pam.d/other", "#%PAM-1.0\n" + "".join(
        f"{phase} required pam_deny.so\n" for phase in ("auth", "account", "session", "password")))
    write(root, "/var/lib/systemd/linger/fixture", "")
    write(root, "/etc/shells", "/bin/bash\n/usr/bin/bash\n")
    write(root, "/etc/nsswitch.conf", "passwd: files\ngroup: files\nshadow: files\n")
    write(root, "/etc/hostname", "gps-sddm-fixture\n")
    write(root, "/etc/systemd/logind.conf", "[Login]\nNAutoVTs=0\nReserveVT=0\n")


def stage(root, proof_only, kernel, *, graphical_regression=False):
    run_graphical.stage(root, proof_only, kernel)
    for path in EXECUTABLES:
        stage_elf(root, path)
    stage_qt_and_xorg(root)
    stage_logind(root, kernel)
    write(root, "/fixture/sddm/package-versions.json",
          json.dumps({name: package_version(name) for name in ("pam", "sddm", "xorg-server")}) + "\n")

    password = secrets.token_hex(16)
    encoded = subprocess.run(["openssl", "passwd", "-6", "-stdin"], input=password + "\n",
                             check=True, capture_output=True, text=True).stdout.strip()
    write(root, "/etc/shadow",
          f"root:!:20000:0:99999:7:::\nfixture:{encoded}:20000:0:99999:7:::\n"
          "dbus:!:20000:0:99999:7:::\nsddm:!:20000:0:99999:7:::\n", 0o600)
    with (root / "etc/passwd").open("a") as passwords:
        passwords.write("sddm:x:4243:4243:Fixture display manager:/var/lib/sddm:/bin/bash\n")
    with (root / "etc/group").open("a") as groups:
        groups.write("sddm:x:4243:\nvideo:x:986:\nrender:x:989:\ninput:x:994:\n"
                     "audio:x:995:\ntty:x:5:\nuucp:x:987:\nkmem:x:999:\n"
                     "lp:x:991:\ndisk:x:984:\noptical:x:990:\nstorage:x:988:\nkvm:x:992:\n"
                     "clock:x:4245:\nsgx:x:4246:\n")
    write(root, "/etc/sddm.conf", SDDM_CONF)
    # The stock SDDM Wayland session launcher sources this for either entry.
    # Slow TCG rendering has exhausted UWSM's native 30-second waitenv budget.
    write(root, "/etc/profile", "export UWSM_WAIT_VARNAMES_TIMEOUT=90\n")
    write(root, "/etc/X11/xorg.conf.d/10-fixture.conf", XORG_CONF)
    write(root, "/etc/systemd/system/sddm.service",
          "[Unit]\nDefaultDependencies=no\nRequires=systemd-logind.service\n"
          "After=systemd-logind.service\n[Service]\nExecStartPre=/usr/bin/rm -f /run/user/4242/probe-sddm\nExecStart=/usr/bin/sddm\n"
          "Restart=no\nRuntimeDirectory=sddm\n"
          "Environment=LIBGL_ALWAYS_SOFTWARE=1 GALLIUM_DRIVER=llvmpipe\n")
    if not proof_only:
        write(root, "/etc/systemd/system/sddm.path",
              "[Unit]\nDefaultDependencies=no\nRequires=user-runtime-dir@4242.service\n"
              "After=user-runtime-dir@4242.service\n[Path]\nPathExists=/run/user/4242/probe-sddm\n")
        (root / "etc/systemd/system/probe-seat.path").unlink()
        (root / "etc/systemd/system/probe-seat.service").unlink()

    test = root / "etc/systemd/system/gps-test.service"
    test.write_text(test.read_text().replace("Wants=probe-seat.path\n", "Wants=sddm.path\nAfter=sddm.path\n")
                    .replace("Requires=user@4242.service probe-bus.service", "Requires=user@4242.service systemd-logind.service dbus.service")
                    .replace("After=user@4242.service probe-bus.service", "After=user@4242.service systemd-logind.service dbus.service")
                    .replace("/fixture/graphical/accept.py", "/fixture/sddm/accept_sddm.py")
                    .replace("TimeoutStartSec=520", "TimeoutStartSec=900"))
    init = root / "init"
    init.write_text(init.read_text().replace("chmod 0666 /dev/dri/*\n",
                    "install -d -m 0755 -o 4243 -g 4243 /var/lib/sddm\n"
                    "install -d -m 0755 /var/log\n"
                    "install -d -m 0700 -o 4242 -g 4242 /fixture-home/.config /fixture-home/.config/hypr /fixture-home/.config/uwsm\n"))
    write(root, "/usr/share/sddm/scripts/Xsetup", "#!/bin/sh\nexit 0\n", 0o755)
    write(root, "/usr/share/sddm/scripts/Xstop", "#!/bin/sh\nexit 0\n", 0o755)
    stage_package_file(root, "/usr/share/sddm/scripts/wayland-session")
    write(root, "/usr/share/sddm/themes/gps-fixture/Main.qml", (SDDM / "Greeter.qml").read_text())
    write(root, "/usr/share/sddm/themes/gps-fixture/metadata.desktop",
          "[SddmGreeterTheme]\nName=GPS SDDM acceptance\nMainScript=Main.qml\n"
          "ConfigFile=theme.conf\nQtVersion=6\n")
    write(root, "/usr/share/sddm/themes/gps-fixture/theme.conf",
          f"[General]\nFixturePassword={password}\n")
    for path in (SDDM / "accept_sddm.py", SDDM / "hook.py", SDDM / "hyprland.lua"):
        if path.is_file():
            write(root, f"/fixture/sddm/{path.name}", path.read_text())
    if not proof_only:
        sessions = root / "usr/share/wayland-sessions"
        (sessions / "hyprland-second.desktop").unlink()
        for name in ("hyprland.desktop", "hyprland-uwsm.desktop"):
            (sessions / name).write_bytes((Path("/usr/share/wayland-sessions") / name).read_bytes())
        write(root, "/usr/share/wayland-sessions/gps-direct-uwsm.desktop", CANDIDATE_SDDM)
        write(root, "/fixture/share/wayland-sessions/hyprland.desktop", CANDIDATE_UWSM)
        write(root, "/fixture/sddm/select-direct",
              "#!/bin/sh\nexport XDG_DATA_DIRS=/fixture/share:/usr/local/share:/usr/share\n"
              "exec /usr/bin/uwsm start -F -e -D Hyprland hyprland.desktop\n", 0o755)
        write(root, "/fixture-home/.config/uwsm/env-hyprland",
              "export LIBGL_ALWAYS_SOFTWARE=1 GALLIUM_DRIVER=llvmpipe LIBSEAT_BACKEND=logind\n"
              "export HYPRLAND_NO_CRASHREPORTER=1\n")
        if (SDDM / "hyprland.lua").is_file():
            write(root, "/fixture-home/.config/hypr/hyprland.lua", (SDDM / "hyprland.lua").read_text())

    if graphical_regression:
        test.write_text(test.read_text().replace("/fixture/sddm/accept_sddm.py",
                                                "/fixture/sddm/accept_graphical.py"))
        write(root, "/fixture/sddm/accept_graphical.py", (SDDM / "accept_graphical.py").read_text())
        if not proof_only:
            config = root / "fixture-home/.config/hypr/hyprland.lua"
            config.write_text(config.read_text().replace("/fixture/sddm/hook.py", "/fixture/graphical/hook.py"))
            write(root, "/usr/share/wayland-sessions/hyprland-second.desktop",
                  CANDIDATE_UWSM.replace("Name=Hyprland", "Name=Hyprland second"))
