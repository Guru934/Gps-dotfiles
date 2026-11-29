"""Add only the real Main runtime to the qualified SDDM initramfs."""

from pathlib import Path
import shutil
import subprocess

from run_vm import HERE, LIB, write
import sddm_stage

SOURCE = HERE.parents[2]
MAIN = HERE / "main"


def stage(root, proof_only, kernel, *, run_id, profile):
    sddm_stage.stage(root, proof_only, kernel)
    if profile:
        write(root, "/etc/profile", "export UWSM_WAIT_VARNAMES_TIMEOUT=180\n")
    for program in ("/usr/bin/quickshell", "/usr/bin/sleep", "/usr/bin/systemd-analyze",
                    "/usr/lib/qt6/plugins/platforms/libqwayland.so"):
        sddm_stage.stage_elf(root, program)
    for directory in (
        "/usr/lib/qt6/qml/Quickshell", "/usr/lib/qt6/qml/Qt/labs/folderlistmodel",
        "/usr/lib/qt6/qml/Qt5Compat", "/usr/lib/qt6/qml/QtMultimedia",
        "/usr/lib/qt6/plugins/wayland-shell-integration",
        "/usr/lib/qt6/plugins/wayland-graphics-integration-client",
        "/usr/lib/qt6/plugins/wayland-decoration-client",
        f"{LIB}/site-packages/gi",
    ):
        for path in Path(directory).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                sddm_stage.stage_elf(root, path)
    glib_bindings = list(Path(f"{LIB}/site-packages").glob("_dbus_glib_bindings.cpython-*.so"))
    if len(glib_bindings) != 1:
        raise RuntimeError("Expected one installed dbus-python GLib extension")
    sddm_stage.stage_elf(root, glib_bindings[0])
    for name in ("GLib", "GLibUnix", "GObject", "Gio", "GModule"):
        sddm_stage.stage_package_file(root, f"/usr/lib/girepository-1.0/{name}-2.0.typelib")
    shutil.copytree("/usr/lib/locale/C.utf8", root / "usr/lib/locale/C.utf8")
    # Render the actual rail glyphs with the guest's existing fontconfig path.
    sddm_stage.stage_package_file(root, "/usr/share/fonts/TTF/JetBrainsMonoNerdFont-Regular.ttf")
    gps = root / "fixture/gps"
    gps.mkdir()
    shutil.copy2(SOURCE / "shell.qml", gps)
    for name in ("components", "config", "pet", "assets"):
        shutil.copytree(SOURCE / name, gps / name,
                        ignore=shutil.ignore_patterns("README*", "__pycache__", "*.pyc"))
    (gps / "scripts").mkdir()
    shutil.copy2(SOURCE / "scripts/gps-device-watcher", gps / "scripts")
    # A guest-only tripwire detects any accidental invocation even if the
    # original launcher is absent. No other GPS scripts are staged.
    write(root, "/fixture/gps/scripts/run-gps.fish",
          "#!/bin/sh\n: > /run/user/4242/legacy-launch-attempted\nexit 97\n", 0o755)
    # The copied QML occasionally invokes systemctl by name for guest-irrelevant
    # power actions. Lifecycle and scope helpers use an exact absolute binary.
    write(root, "/fixture/main/bin/systemctl", "#!/bin/sh\nexit 96\n", 0o755)
    write(root, "/etc/dbus-1/system.d/gps-network-fixture.conf", """<busconfig>
  <policy user="fixture">
    <allow own="org.freedesktop.NetworkManager"/>
    <allow send_destination="org.freedesktop.NetworkManager"/>
  </policy>
</busconfig>
""")
    for source in MAIN.glob("*.py"):
        write(root, f"/fixture/main/{source.name}", source.read_text())
    write(root, "/fixture/main/profile", profile or "acceptance")
    write(root, "/fixture/main/run-id", run_id)
    write(root, "/fixture/main/minimal.qml", (MAIN / "minimal.qml").read_text())
    test = root / "etc/systemd/system/gps-test.service"
    test.write_text(test.read_text().replace("/fixture/sddm/accept_sddm.py",
                                            "/fixture/main/accept_main.py"))
    if not proof_only:
        stop_helper = root / "fixture/main/stop-helper"
        subprocess.run(["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-o",
                        stop_helper, MAIN / "stop.c"], check=True)
        config_file = root / "fixture-home/.config/hypr/hyprland.lua"
        with config_file.open("a") as config:
            if profile is None:
                # The Bochs framebuffer retained the old marker after a Qt
                # swap with partial damage. Repaint the affected monitor in
                # the visual fixture. Startup profiles keep normal damage.
                config.write("\nhl.config({ debug = { damage_tracking = 1 } })\n")
            config.write(
                '\nhl.bind("F8", hl.dsp.exec_cmd("/usr/bin/quickshell ipc --path '
                '/fixture/gps/shell.qml call gps-main-app-probe launch"))\n')
        units = root / "etc/systemd/user"
        for name in ("gps-probe-session@.service", "gps-probe-role@.service"):
            (units / name).unlink()
        for source in MAIN.glob("*.service"):
            write(root, f"/etc/systemd/user/{source.name}", source.read_text())
