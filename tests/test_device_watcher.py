#!/usr/bin/env python3
"""Hermetic tests for GPS Device Watcher (E2).

Verifies:
- Command line arguments: --help, --dry-run, --test-emit
- Event formatting and JSON structure
- Unit logic for DeviceWatcher callbacks (UDisks2, BlueZ, NetworkManager)
- Debounce and notification handling
"""

import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
WATCHER = ROOT / "scripts" / "gps-device-watcher"
sys.path.insert(0, str(ROOT / "scripts"))

# Start the real watcher with fixture D-Bus bindings. Record every numeric
# signal, including kill-0, without sending any of them.
WATCHER_RUNNER = """
import os
import runpy
import signal
import sys
import time

def record_signal(pid, signum, *args):
    with open(os.environ["SIGNAL_LOG"], "a") as log:
        print(pid, int(signum), file=log)

os.kill = record_signal
os.killpg = record_signal
signal.pidfd_send_signal = record_signal

def audit_process_lookup(event, args):
    if event in ("open", "os.listdir", "os.scandir"):
        path = args[0]
        if isinstance(path, (str, bytes)):
            path = os.fsdecode(path)
            if path == "/proc" or path.startswith("/proc/"):
                with open(os.environ["SIGNAL_LOG"], "a") as log:
                    print(f"unexpected process lookup: {path}", file=log)
                raise AssertionError(f"unexpected process lookup: {path}")

# Use real /proc entries for the red takeover reproduction. The separate
# process-lookup regression guards the complete startup/shutdown path.
if os.environ.get("WATCHER_FORBID_PROC"):
    sys.addaudithook(audit_process_lookup)
if os.environ.get("WATCHER_WAIT_FOR_REPARENTING"):
    print("waiting for owner exit", file=sys.stderr, flush=True)
    expected_parent = int(os.environ["GPS_DEVICE_WATCHER_PARENT_PID"])
    while os.getppid() == expected_parent:
        time.sleep(0.01)
runpy.run_path(sys.argv.pop(1), run_name="__main__")
"""

# Isolate D-Bus I/O while keeping the real GLib event loop and OS parent/child
# relationship. Check registrations before the fixture reports readiness.
DBUS_FIXTURE = """
import os
import sys
import time

class SystemBus:
    def __init__(self):
        if os.environ.get("WATCHER_BLOCK_CONNECT"):
            print("connecting", file=sys.stderr, flush=True)
            time.sleep(30)
        self.receivers = []

    def add_signal_receiver(self, handler, **match):
        self.receivers.append((handler, match))
        if len(self.receivers) == 4:
            from gi.repository import GLib
            def emit_fixture_events():
                callbacks = {(match["bus_name"], match["signal_name"]): handler
                             for handler, match in self.receivers}
                usb = "org.freedesktop.UDisks2"
                drive = "org.freedesktop.UDisks2.Drive"
                callbacks[usb, "InterfacesAdded"]("/fixture/drive", {
                    drive: {"ConnectionBus": "usb", "Model": "Fixture USB"},
                })
                callbacks[usb, "InterfacesRemoved"]("/fixture/drive", [drive])
                callbacks["org.bluez", "PropertiesChanged"](
                    "org.bluez.Device1", {"Connected": True, "Name": "Fixture Bluetooth"},
                    [], path="/fixture/bluetooth",
                )
                callbacks["org.freedesktop.NetworkManager", "PropertiesChanged"](
                    "org.freedesktop.NetworkManager.Connection.Active",
                    {"State": 2, "Type": "802-11-wireless", "Id": "Fixture Wi-Fi"},
                    [], path="/fixture/connection",
                )
                print("watcher ready", file=sys.stderr, flush=True)
                return False
            GLib.idle_add(emit_fixture_events)
"""

# Become a subreaper in the fixture only so the test can check the orphan's
# real exit status and reap it even when PID 1 in a test sandbox won't.
PARENT_EXIT_RUNNER = """
import ctypes
import os
import select
import subprocess
import sys

assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER
parent = subprocess.Popen(
    [sys.executable, "-c", sys.argv[1], *sys.argv[2:]],
    stdin=subprocess.PIPE,
)
try:
    assert select.select([sys.stdin.buffer], [], [], 6)[0], "no fixture release"
    assert sys.stdin.buffer.readline() == b"exit parent\\n"
finally:
    if not parent.stdin.closed:
        parent.stdin.close()
parent.wait(timeout=5)
assert parent.returncode == 0
print("reaped", os.waitstatus_to_exitcode(os.waitpid(-1, 0)[1]), flush=True)
"""

PARENT_FIXTURE = """
import os
import subprocess
import sys
subprocess.Popen(
    [sys.executable, "-c", sys.argv[1], sys.argv[2]],
    env={**os.environ, "GPS_DEVICE_WATCHER_PARENT_PID": str(os.getpid())},
)
sys.stdin.buffer.read()
"""

# Import DeviceWatcher directly from the watcher script
import importlib.machinery
import importlib.util

loader = importlib.machinery.SourceFileLoader(
    "gps_device_watcher", str(ROOT / "scripts" / "gps-device-watcher")
)
spec = importlib.util.spec_from_loader("gps_device_watcher", loader)
gps_device_watcher = importlib.util.module_from_spec(spec)
loader.exec_module(gps_device_watcher)


class DeviceWatcherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="gps-watcher-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        home = self.root / "home"
        runtime = self.root / "run"
        home.mkdir()
        runtime.mkdir(mode=0o700)
        self.pid_file = runtime / "gps" / "device-watcher.pid"
        self.pid_file.parent.mkdir()
        self.signal_log = self.root / "signals"
        modules = self.root / "modules"
        mainloop = modules / "dbus" / "mainloop"
        mainloop.mkdir(parents=True)
        (modules / "dbus" / "__init__.py").write_text(DBUS_FIXTURE)
        (mainloop / "glib.py").write_text("def DBusGMainLoop(**kwargs): pass\n")
        self.env = {
            "PATH": os.defpath,
            "HOME": str(home),
            "XDG_RUNTIME_DIR": str(runtime),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_STATE_HOME": str(home / ".local/state"),
            "XDG_DATA_HOME": str(home / ".local/share"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "SIGNAL_LOG": str(self.signal_log),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(modules),
        }

    def read_line(self, stream):
        self.assertTrue(select.select([stream], [], [], 5)[0], "fixture produced no output")
        line = stream.readline()
        self.assertTrue(line, "fixture closed stdout")
        return line.strip()

    def test_other_session_cannot_take_over_a_healthy_watcher(self):
        with subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()", "gps-device-watcher"],
            stdin=subprocess.PIPE, env={**self.env, "HYPRLAND_INSTANCE_SIGNATURE": "session-a"},
        ) as foreign:
            try:
                self.pid_file.write_text(f"{foreign.pid}\n")
                for _ in range(3):
                    self.run_owned_watcher(f"{foreign.pid}\n")
                    self.assertIsNone(foreign.poll())
            finally:
                foreign.stdin.close()

    def run_owned_watcher(self, expected_record, *args, **extra_env):
        with subprocess.Popen(
            [sys.executable, "-c", WATCHER_RUNNER, str(WATCHER), *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**self.env, "HYPRLAND_INSTANCE_SIGNATURE": "session-b", **extra_env},
        ) as watcher:
            try:
                self.assertEqual(self.read_line(watcher.stderr), "watcher ready")
                self.assert_legacy_record_untouched(expected_record)
            finally:
                watcher.terminate()
                output, errors = watcher.communicate(timeout=6)
        self.assertEqual(watcher.returncode, 0, errors)
        self.assert_legacy_record_untouched(expected_record)
        return output

    def assert_legacy_record_untouched(self, expected_record):
        signals = self.signal_log.read_text() if self.signal_log.exists() else ""
        self.assertEqual(signals, "", f"watcher attempted process lookup or signaling:\n{signals}")
        if expected_record is None:
            self.assertFalse(self.pid_file.exists())
        else:
            self.assertEqual(self.pid_file.read_text(), expected_record)

    def test_wrong_stale_and_malformed_pid_records_are_untouched(self):
        for record in (f"{os.getpid()}\n", "99999999\n", "not-a-pid\n", "-1\n"):
            with self.subTest(record=record):
                self.pid_file.write_text(record)
                self.run_owned_watcher(record, WATCHER_FORBID_PROC="1")

    def test_normal_subscription_output_is_json_lines(self):
        output = self.run_owned_watcher(None, WATCHER_FORBID_PROC="1")
        self.assertEqual([json.loads(line) for line in output.splitlines()], [
            {"type": "usb", "action": "connected", "name": "Fixture USB", "path": "/fixture/drive"},
            {"type": "usb", "action": "disconnected", "name": "Fixture USB", "path": "/fixture/drive"},
            {"type": "bluetooth", "action": "connected", "name": "Fixture Bluetooth",
             "path": "/fixture/bluetooth"},
            {"type": "wifi", "action": "connected", "name": "Fixture Wi-Fi"},
        ])

    def test_deprecated_pid_file_option_leaves_explicit_paths_alone(self):
        target = self.root / "target"
        target.write_text("legacy contents\n")
        link = self.root / "legacy.pid"
        link.symlink_to(target)
        missing = self.root / "missing.pid"
        for path in (link, missing):
            self.run_owned_watcher(None, "--pid-file", str(path), WATCHER_FORBID_PROC="1")
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), "legacy contents\n")
        self.assertFalse(missing.exists())

    def test_owner_exit_during_dbus_startup(self):
        self.assert_owner_exit("connecting", -signal.SIGTERM, WATCHER_BLOCK_CONNECT="1")

    def test_owner_exit_after_watcher_startup(self):
        self.assert_owner_exit("watcher ready", 0)

    def test_owner_exit_before_python_entry_point(self):
        self.assertEqual(self.assert_owner_exit(
            "waiting for owner exit", 0, WATCHER_WAIT_FOR_REPARENTING="1",
        ), "reaped 0\n")

    def assert_owner_exit(self, ready, exit_code, **extra_env):
        with subprocess.Popen(
            [sys.executable, "-c", PARENT_EXIT_RUNNER, PARENT_FIXTURE,
             WATCHER_RUNNER, str(WATCHER)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env={**self.env, **extra_env}, start_new_session=True,
        ) as fixture:
            try:
                self.assertEqual(self.read_line(fixture.stderr), ready)
                try:
                    output, errors = fixture.communicate("exit parent\n", timeout=5)
                except subprocess.TimeoutExpired:
                    self.fail("watcher did not exit when its fixture parent exited")
            finally:
                if fixture.poll() is None:
                    os.killpg(fixture.pid, signal.SIGKILL)
                    fixture.communicate(timeout=5)
        self.assertEqual(fixture.returncode, 0, errors)
        self.assertTrue(output.endswith(f"reaped {exit_code}\n"), (output, errors))
        return output

    def test_cli_test_emit(self):
        """--test-emit prints JSON line and exits 0."""
        cmd = [
            str(WATCHER),
            "--test-emit",
            json.dumps({"type": "usb", "action": "connected", "name": "Kingston USB"}),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, env=self.env, timeout=5)
        self.assertEqual(res.returncode, 0)
        data = json.loads(res.stdout.strip())
        self.assertEqual(data["type"], "usb")
        self.assertEqual(data["action"], "connected")
        self.assertEqual(data["name"], "Kingston USB")

    def test_cli_dry_run(self):
        """--dry-run attempts D-Bus connection and exits cleanly."""
        cmd = [str(WATCHER), "--dry-run"]
        res = subprocess.run(cmd, capture_output=True, text=True, env=self.env, timeout=5)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Connected to D-Bus", res.stdout)

    def test_missing_dbus_dependencies_fail_gracefully(self):
        env = {key: value for key, value in self.env.items() if key != "PYTHONPATH"}
        res = subprocess.run(
            [sys.executable, "-S", str(WATCHER)], capture_output=True,
            text=True, env=env, timeout=5,
        )
        self.assertEqual(res.returncode, 1)
        self.assertEqual(res.stdout, "")
        self.assertIn("Failed to connect to system D-Bus", res.stderr)
        self.assert_legacy_record_untouched(None)

    def test_udisks_drive_added_and_removed(self):
        """Watcher extracts USB drive names and emits connected/disconnected."""
        watcher = gps_device_watcher.DeviceWatcher()
        emitted = []
        self.capture_events(emitted)

        # 1. Drive added
        drive_path = "/org/freedesktop/UDisks2/drives/Samsung_Flash_Drive_123"
        interfaces = {
            "org.freedesktop.UDisks2.Drive": {
                "Vendor": "Samsung",
                "Model": "Flash Drive FIT",
                "ConnectionBus": "usb",
                "Removable": True,
            }
        }
        watcher.handle_udisks_added(drive_path, interfaces)
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0][0], "usb")
        self.assertEqual(emitted[0][1], "connected")
        self.assertEqual(emitted[0][2], "Samsung Flash Drive FIT")

        # 2. Drive removed
        watcher.handle_udisks_removed(drive_path, ["org.freedesktop.UDisks2.Drive"])
        self.assertEqual(len(emitted), 2)
        self.assertEqual(emitted[1][0], "usb")
        self.assertEqual(emitted[1][1], "disconnected")
        self.assertEqual(emitted[1][2], "Samsung Flash Drive FIT")

    def test_bluez_connected_changed(self):
        """Watcher emits bluetooth connected and disconnected on Connected property change."""
        watcher = gps_device_watcher.DeviceWatcher()
        emitted = []
        self.capture_events(emitted)

        dev_path = "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"

        # Connect
        watcher.handle_bluez_properties(
            "org.bluez.Device1",
            {"Connected": True, "Name": "MX Master 3S"},
            [],
            dev_path,
        )
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0][0], "bluetooth")
        self.assertEqual(emitted[0][1], "connected")
        self.assertEqual(emitted[0][2], "MX Master 3S")

        # Disconnect
        watcher.handle_bluez_properties(
            "org.bluez.Device1",
            {"Connected": False},
            [],
            dev_path,
        )
        self.assertEqual(len(emitted), 2)
        self.assertEqual(emitted[1][0], "bluetooth")
        self.assertEqual(emitted[1][1], "disconnected")
        self.assertEqual(emitted[1][2], "MX Master 3S")

    def test_networkmanager_wifi_connected(self):
        """Watcher detects wireless active connection state 2 (activated)."""
        watcher = gps_device_watcher.DeviceWatcher()
        emitted = []
        self.capture_events(emitted)

        conn_path = "/org/freedesktop/NetworkManager/ActiveConnection/5"

        # Connected
        watcher.handle_nm_properties(
            "org.freedesktop.NetworkManager.Connection.Active",
            {"State": 2, "Type": "802-11-wireless", "Id": "Office-5GHz"},
            [],
            conn_path,
        )
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0][0], "wifi")
        self.assertEqual(emitted[0][1], "connected")
        self.assertEqual(emitted[0][2], "Office-5GHz")

        # Disconnected
        watcher.handle_nm_properties(
            "org.freedesktop.NetworkManager.Connection.Active",
            {"State": 4, "Type": "802-11-wireless", "Id": "Office-5GHz"},
            [],
            conn_path,
        )
        self.assertEqual(len(emitted), 2)
        self.assertEqual(emitted[1][0], "wifi")
        self.assertEqual(emitted[1][1], "disconnected")
        self.assertEqual(emitted[1][2], "Office-5GHz")

    def capture_events(self, emitted):
        def capture(event_type, action, name, extra=None):
            emitted.append((event_type, action, name, extra))

        capture_patch = patch.object(gps_device_watcher, "emit_event", capture)
        capture_patch.start()
        self.addCleanup(capture_patch.stop)


if __name__ == "__main__":
    unittest.main()
