"""Stage the disposable Island profile without changing the Main profile."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import textwrap

import main_stage
from run_vm import HERE, write
from sddm_stage import stage_elf

ISLAND = HERE / "island"


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise RuntimeError(f"Island fixture expects one occurrence of {old!r}")
    return text.replace(old, new, 1)


def stage(root, proof_only, kernel, *, run_id, profile, quickshell_package,
          notification_only=False, lifecycle_only=False, teardown_only=False, restart_only=False):
    main_stage.stage(root, proof_only, kernel, run_id=run_id, profile=profile)
    source = main_stage.SOURCE / "island"
    guest = root / "fixture/gps/island"
    shutil.copytree(source, guest, symlinks=True, ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"))
    assert "Island {}" in (guest / "IslandProduction.qml").read_text()
    qml = (guest / "Island.qml").read_text()
    qml = replace_once(qml, 'target: "island"', 'target: "island_" + Quickshell.env("INVOCATION_ID")')
    qml = replace_once(qml, "                activeOwner: true,\n", "")
    # Drive the live Launcher component and its normal activation handler.
    qml = replace_once(qml, "        function launcher(state: string): string {", """
        function fixtureNetwork(): string {
            return JSON.stringify({icon: NetworkStatus.icon, tooltip: NetworkStatus.tooltip})
        }
        function fixtureLauncher(request: string): string {
            const probe = JSON.parse(request)
            root.setLauncher(true)
            const launcher = root.registry["launcher"]
            const visible = !!launcher && root.launcherOpen && launcher.active && win.visible
            if (probe.open) return JSON.stringify({ok: visible})
            if (!visible) return JSON.stringify({ok: false})
            const entry = launcher.findAppById(probe.id)
            if (!entry) return JSON.stringify({ok: false})
            if (probe.unscoped) {
                entry.execute()
                root.setLauncher(false)
                return JSON.stringify({ok: true})
            }
            return JSON.stringify({
                ok: launcher.activate({kind: "app", entry: entry}, probe.action, probe.args)
            })
        }
        function launcher(state: string): string {""")
    qml = replace_once(qml,
        "root.currentReason, !root.isResting, root.isPinned)",
        "root.currentReason, !root.isResting, root.isPinned) + "
        '" | panel: " + win.visible + " " + win.width + "x" + win.height + '
        '" pill: " + pill.width + "x" + pill.height')
    # These optional dependencies have no real guest data. Disable their
    # process bindings at the source instead of starting exit/retry loops.
    for name in ("privacyFeed", "alertFeed", "clipFeed", "clipImgFeed"):
        qml = replace_once(qml, f"id: {name}\n        running: true", f"id: {name}\n        running: false")
    qml = replace_once(qml, "property bool followWallpaper: true", "property bool followWallpaper: false")
    qml = replace_once(qml, "property bool showTemp: true", "property bool showTemp: false")
    qml = replace_once(qml, "property bool lyricsEnabled: true", "property bool lyricsEnabled: false")
    qml = replace_once(qml, "property bool glow: true", "property bool glow: false")
    qml = replace_once(qml, "            id: pill\n", """            id: pill
            Rectangle {
                // Guest scanout evidence, drawn inside the real pinned pill.
                visible: root.isPinned
                x: Math.floor(parent.width / 2) + 34
                y: 4
                width: 16
                height: 16
                color: "#35f4af"
                z: 100
            }
""")
    imports, _, body = qml.partition("\nScope {")
    if not body:
        raise RuntimeError("Island payload Scope is missing")
    gate = (ISLAND / "Island.qml.in").read_text()
    (guest / "Island.qml").write_text(imports + "\n" + replace_once(
        gate, "@ISLAND_PAYLOAD@", textwrap.indent("Scope {" + body, " " * 12).rstrip()))

    focus = root / "fixture/gps/components/dashboard/FocusCard.qml"
    focus.write_text(replace_once(focus.read_text(),
        '["quickshell", "ipc", "--any-display", "-p", root.islandPath, "call", "island", "focusState"]',
        '["/fixture/gps/scripts/gps-ipc", "island", "focusState"]'))
    if notification_only:
        write(root, "/fixture/island/notification-only", "")
    if lifecycle_only:
        write(root, "/fixture/island/lifecycle-only", "")
    if teardown_only:
        write(root, "/fixture/island/teardown-only", "")
    if restart_only:
        write(root, "/fixture/island/restart-only", "")
    shutil.copy2(main_stage.SOURCE / "scripts/gps-island-app", guest.parent / "scripts")
    stage_elf(root, "/usr/lib/systemd/user/app-graphical.slice")
    for name, extra in (
        ("scoped", "Exec=/usr/bin/python3 /fixture/island/launcher_payload.py normal %F\n"
                   "Actions=Verify;\n\n[Desktop Action Verify]\nName=Verify\n"
                   "Exec=/usr/bin/python3 /fixture/island/launcher_payload.py action %F\n"),
        ("unscoped", "Exec=/usr/bin/python3 /fixture/island/launcher_payload.py unscoped\n"),
        ("unsupported", "DBusActivatable=true\n"
                        "Exec=/usr/bin/python3 /fixture/island/launcher_payload.py unsupported\n"),
    ):
        write(root, f"/usr/share/applications/gps-scope-{name}.desktop",
              f"[Desktop Entry]\nType=Application\nName=GPS Scope {name}\nPath=/fixture/home-app\n" + extra)
    (root / "fixture/home-app").mkdir()
    stage_elf(root, "/usr/bin/fc-list")
    stage_elf(root, "/usr/lib/qt6/plugins/platforms/libqoffscreen.so")
    for path in ISLAND.glob("*.py"):
        write(root, f"/fixture/island/{path.name}", path.read_text())
    for path in ISLAND.glob("*.qml"):
        write(root, f"/fixture/island/{path.name}", path.read_text())
    write(root, "/fixture/island_control.py", (HERE / "island_control.py").read_text())
    write(root, "/fixture/gps/scripts/gps-ipc", (ISLAND / "gps-ipc").read_text(), 0o755)
    for name in ("switch-island.fish", "gps-start-safe", "gps-watchdog"):
        write(root, f"/fixture/gps/scripts/{name}",
              f"#!/bin/sh\nprintf '%s\\n' '{name}' >> /run/user/4242/legacy-island-launch-attempted\nexit 97\n",
              0o755)

    action = "patch_quickshell.py" if quickshell_package is None else "install_quickshell.py install"
    install_unit = "/etc/systemd/system/gps-island-install.service"
    write(root, install_unit,
          "[Unit]\nDefaultDependencies=no\n"
          "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
          f"ExecStart=/usr/bin/python3 /fixture/island/{action}\n"
          "StandardOutput=tty\nStandardError=tty\nTTYPath=/dev/ttyS0\n")
    if quickshell_package is not None:
        package = root / "fixture/island/quickshell.tar"
        shutil.copyfile(quickshell_package, package)
        with package.open("rb") as data:
            package_hash = hashlib.file_digest(data, "sha256").hexdigest()
        with tarfile.open(package, "r:") as archive, archive.extractfile("./usr/bin/quickshell") as binary:
            binary_hash = hashlib.file_digest(binary, "sha256").hexdigest()
        manifest = json.loads(quickshell_package.with_suffix(".json").read_text())
        expected_patch = (ISLAND / "build/notification-registration.sha256").read_text().split()[0]
        if (manifest["package"] != package_hash or manifest["binary"] != binary_hash
                or manifest["revision"] != "9b0f339b19057f4731bf3b48293307d7ef241671"
                or manifest["patch"] != expected_patch):
            raise RuntimeError("QuickShell package does not match its recorded build")
        write(root, "/fixture/island/quickshell.json", json.dumps(manifest))
        write(root, "/etc/systemd/system/gps-island-rollback.path",
              "[Unit]\nDefaultDependencies=no\nRequires=user-runtime-dir@4242.service\n"
              "After=user-runtime-dir@4242.service\n"
              "[Path]\nPathExists=/run/user/4242/island-rollback-request\n")
        write(root, "/etc/systemd/system/gps-island-rollback.service",
              "[Unit]\nDefaultDependencies=no\nAfter=gps-island-install.service\n"
              "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
              "ExecStart=/usr/bin/python3 /fixture/island/install_quickshell.py rollback\n"
              "StandardOutput=tty\nStandardError=tty\nTTYPath=/dev/ttyS0\n")
    test = root / "etc/systemd/system/gps-test.service"
    wants = ("Wants=gps-island-rollback.path\nAfter=gps-island-rollback.path\n"
             if quickshell_package is not None else "")
    test.write_text(test.read_text().replace("[Unit]\n",
                    "[Unit]\nRequires=gps-island-install.service\nAfter=gps-island-install.service\n" + wants)
                    .replace("TimeoutStartSec=900", "TimeoutStartSec=2200"))
    if not proof_only:
        flags = subprocess.check_output(["pkg-config", "--cflags", "--libs", "Qt6Core", "Qt6DBus", "dbus-1"],
                                        text=True).split()
        subprocess.run(["c++", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                        str(ISLAND / "release_probe.cpp"), *flags,
                        "-o", str(root / "fixture/island/release-probe.so")], check=True)
        unit = ISLAND / "gps-island@.service"
        write(root, f"/etc/systemd/user/{unit.name}", unit.read_text())
