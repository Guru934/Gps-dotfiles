"""Exercise the shared network snapshot using NetworkManager and sysfs fixtures."""
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("watcher", str(ROOT / "scripts/gps-device-watcher"))
spec = importlib.util.spec_from_loader(loader.name, loader)
watcher = importlib.util.module_from_spec(spec)
loader.exec_module(watcher)


class NetworkStatusTests(unittest.TestCase):
    def setUp(self):
        self.nm = {"State": 70, "Connectivity": 4, "WirelessEnabled": True,
                   "ActiveConnections": ["/wifi", "/wired"], "PrimaryConnection": "/wired"}
        self.active = {
            "/wifi": {"Type": "802-11-wireless", "State": 2, "Id": "Home:5G",
                      "Devices": ["/radio"], "Default6": True},
            "/wired": {"Type": "802-3-ethernet", "State": 2, "Id": "Work LAN",
                       "Devices": ["/nic"], "Default": True},
        }
        self.devices = {"/radio": {"Interface": "radio42"},
                        "/nic": {"Interface": "lan42", "Driver": "rndis_host"}}

    def read(self, path, interface):
        if interface.endswith(".Active"):
            return self.active[path]
        if interface.endswith(".Device"):
            return self.devices[path]
        return self.nm

    def snapshot(self, sysfs=Path("/nonexistent")):
        return watcher.read_network_state(self.read, sysfs)

    def test_wifi_only(self):
        self.nm.update(ActiveConnections=["/wifi"], PrimaryConnection="/wifi")
        state = self.snapshot()
        self.assertEqual(state["connections"], [
            {"type": "wifi", "name": "Home:5G", "interface": "radio42"}
        ])
        self.assertEqual(state["connectivity"], "full")

    def test_ethernet_only_with_ambiguous_driver(self):
        self.nm["ActiveConnections"] = ["/wired"]
        self.assertEqual(self.snapshot()["connections"], [
            {"type": "ethernet", "name": "Work LAN", "interface": "lan42"}
        ])

    def test_preferred_connection_changes_with_default_route(self):
        self.assertEqual([c["type"] for c in self.snapshot()["connections"]], ["ethernet", "wifi"])
        self.nm["PrimaryConnection"] = "/wifi"
        self.assertEqual([c["type"] for c in self.snapshot()["connections"]], ["wifi", "ethernet"])
        self.nm["PrimaryConnection"] = "/vpn"
        self.assertEqual(self.snapshot()["connections"][0]["type"], "ethernet")
        self.active["/wifi"]["Default"] = True
        self.active["/wired"]["Default"] = False
        self.assertEqual(self.snapshot()["connections"][0]["type"], "wifi")

    def test_disconnected_and_temporarily_unknown(self):
        self.nm.update(State=20, ActiveConnections=[], Connectivity=1)
        self.assertTrue(self.snapshot()["available"])
        self.assertTrue(self.snapshot()["disconnected"])
        self.assertEqual(self.snapshot()["connections"], [])
        self.nm.update(State=40, Connectivity=0)
        self.assertFalse(self.snapshot()["available"])

    def test_an_active_transport_outside_scope_is_unknown(self):
        self.nm.update(ActiveConnections=["/vpn"], PrimaryConnection="/vpn")
        self.active["/vpn"] = {"Type": "vpn", "State": 2}
        state = self.snapshot()
        self.assertTrue(state["available"])
        self.assertFalse(state["disconnected"])
        self.assertEqual(state["connections"], [])

    def test_route_changes_schedule_refreshes(self):
        refreshes = []
        listener = watcher.DeviceWatcher(refresh_network=lambda: refreshes.append(True))
        listener.handle_nm_properties(watcher.NM_ACTIVE, {"Default": True}, [], "/wired")
        listener.handle_nm_properties(watcher.NM, {}, ["PrimaryConnection"], watcher.NM_PATH)
        listener.handle_nm_properties(watcher.NM_DEVICE, {"Ignored": True}, [], "/radio")
        self.assertEqual(refreshes, [True, True])

    def test_only_android_gadget_ethernet_is_usb_tethering(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            interface = root / "usb/1-2/1-2:1.0"
            interface.mkdir(parents=True)
            (interface / "subsystem").symlink_to("/sys/bus/usb")
            net = root / "net/lan42"
            net.mkdir(parents=True)
            (net / "device").symlink_to(interface)
            companion = interface.with_name("1-2:1.1")
            companion.mkdir()
            for key, value in zip(("Class", "SubClass", "Protocol"), ("ff", "42", "01")):
                (companion / f"bInterface{key}").write_text(value + "\n")

            self.assertEqual(self.snapshot(root / "net")["connections"][0]["type"], "usb")
            (companion / "bInterfaceProtocol").write_text("02\n")
            self.assertEqual(self.snapshot(root / "net")["connections"][0]["type"], "ethernet")


class NetworkPublisherTests(unittest.TestCase):
    def test_exclusive_socket_and_replacement(self):
        import socket
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "network.sock"
            first = watcher.NetworkPublisher(path)
            try:
                with self.assertRaises(OSError):
                    watcher.NetworkPublisher(path)
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(1)
                    client.connect(str(path))
                    first.accept()
                    self.assertEqual(client.recv(4096), b"{}\n")
                    first.publish({"available": True})
                    self.assertIn(b'"available": true', client.recv(4096))
                    first.close()
                    self.assertEqual(client.recv(4096), b"")
                    second = watcher.NetworkPublisher(path)
                    try:
                        first.close()
                        self.assertTrue(path.is_socket())
                    finally:
                        second.close()
            finally:
                first.close()

    def test_publisher_requires_matching_designated_parent(self):
        import os
        from unittest.mock import patch
        path = "/run/user/1234/gps-net-4cf9d4f0069fc18fb3fcc0a50dceb852.sock"
        with patch.dict(os.environ, {"GPS_NETWORK_SOCKET": path, "XDG_RUNTIME_DIR": "/run/user/1234",
                                    "HYPRLAND_INSTANCE_SIGNATURE": "fixture"}, clear=True):
            self.assertIsNone(watcher.publisher_path(24))
            os.environ["GPS_DEVICE_WATCHER_PARENT_PID"] = "25"
            self.assertIsNone(watcher.publisher_path(24))
            os.environ["GPS_DEVICE_WATCHER_PARENT_PID"] = "24"
            self.assertEqual(watcher.publisher_path(24), Path(path))
            os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = "foreign"
            self.assertIsNone(watcher.publisher_path(24))


class NetworkRecoveryDBusTests(unittest.TestCase):
    """End-to-end Finding B regression tests with real watcher and private D-Bus."""

    def _start_private_dbus(self, root: Path):
        bus_sock = root / "sysbus"
        address = f"unix:path={bus_sock}"
        daemon = subprocess.Popen(
            ["/usr/bin/dbus-daemon", "--session", "--nofork", "--nopidfile", f"--address={address}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (daemon.terminate(), daemon.wait(timeout=5)) if daemon.poll() is None else None)
        for _ in range(50):
            if bus_sock.is_socket():
                return address
            time.sleep(0.05)
        self.fail("Private dbus-daemon failed to start")

    def _spawn_real_watcher(self, root: Path, address: str, session: str):
        digest = hashlib.md5(session.encode(), usedforsecurity=False).hexdigest()
        sock_path = root / f"gps-net-{digest}.sock"
        parent_code = (
            "import os, signal, subprocess, sys, time\n"
            "p = subprocess.Popen([sys.argv[1]], env={**os.environ, 'GPS_DEVICE_WATCHER_PARENT_PID': str(os.getpid())},\n"
            "                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "signal.signal(signal.SIGTERM, lambda *_: p.terminate())\n"
            "while p.poll() is None:\n"
            "    time.sleep(0.05)\n"
            "sys.exit(p.returncode or 0)\n"
        )
        env = {
            "PATH": os.defpath,
            "HOME": str(root),
            "XDG_RUNTIME_DIR": str(root),
            "HYPRLAND_INSTANCE_SIGNATURE": session,
            "GPS_NETWORK_SOCKET": str(sock_path),
            "DBUS_SYSTEM_BUS_ADDRESS": address,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.Popen(
            [sys.executable, "-c", parent_code, str(ROOT / "scripts/gps-device-watcher")],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (proc.terminate(), proc.wait(timeout=5)) if proc.poll() is None else None)
        for _ in range(60):
            if sock_path.is_socket():
                return proc, sock_path
            time.sleep(0.05)
        self.fail("Watcher socket did not appear")

    @staticmethod
    def _read_snapshot_until(stream, predicate, timeout: float = 8.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            line = stream.readline()
            if not line:
                break
            last = json.loads(line)
            if predicate(last):
                return last
        raise AssertionError(f"Timed out waiting for snapshot predicate; last={last!r}")

    def test_same_owner_multi_timeout_recovery_and_both_consumers_and_idle_silence(self):
        import dbus
        import dbus.mainloop.glib
        import dbus.service
        from gi.repository import GLib

        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        with tempfile.TemporaryDirectory(prefix="gps-nm-b-", dir="/tmp") as tmp:
            root = Path(tmp)
            address = self._start_private_dbus(root)

            # Run the NM service in its own isolated subprocess so it doesn't share GLib loop state.
            nm_script = root / "nm_fixture.py"
            nm_script.write_text(
                "import json, pathlib, sys, time\n"
                "import dbus, dbus.mainloop.glib, dbus.service\n"
                "from gi.repository import GLib\n"
                "dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)\n"
                "conn = dbus.bus.BusConnection(sys.argv[1])\n"
                "name = dbus.service.BusName('org.freedesktop.NetworkManager', conn)\n"
                "mode_file = pathlib.Path(sys.argv[2])\n"
                "stats_file = pathlib.Path(sys.argv[3])\n"
                "calls = {'count': 0}\n"
                "class NM(dbus.service.Object):\n"
                "    @dbus.service.signal('org.freedesktop.DBus.Properties', signature='sa{sv}as')\n"
                "    def PropertiesChanged(self, iface, changed, invalidated):\n"
                "        pass\n"
                "    @dbus.service.method('org.freedesktop.NetworkManager.Fixture', in_signature='', out_signature='')\n"
                "    def TriggerStallRefresh(self):\n"
                "        mode_file.write_text('stall')\n"
                "        self.PropertiesChanged('org.freedesktop.NetworkManager', dbus.Dictionary({}, signature='sv'), dbus.Array(['ActiveConnections'], signature='s'))\n"
                "    @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s', out_signature='a{sv}', async_callbacks=('ok', 'err'))\n"
                "    def GetAll(self, iface, ok, err):\n"
                "        calls['count'] += 1\n"
                "        stats_file.write_text(json.dumps({'calls': calls['count'], 'owner': str(conn.get_unique_name())}))\n"
                "        mode = mode_file.read_text().strip()\n"
                "        if mode == 'stall':\n"
                "            # Drop reply beyond 0.35s deadline without emitting any signal or changing owner.\n"
                "            return\n"
                "        ok(dbus.Dictionary({\n"
                "            'State': dbus.UInt32(70), 'Connectivity': dbus.UInt32(4),\n"
                "            'WirelessEnabled': dbus.Boolean(True),\n"
                "            'ActiveConnections': dbus.Array([dbus.ObjectPath('/nm/ac1')], signature='o'),\n"
                "            'PrimaryConnection': dbus.ObjectPath('/nm/ac1'),\n"
                "        }, signature='sv'))\n"
                "class Sub(dbus.service.Object):\n"
                "    def __init__(self, path, props):\n"
                "        super().__init__(conn, path)\n"
                "        self.props = props\n"
                "    @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s', out_signature='a{sv}')\n"
                "    def GetAll(self, iface):\n"
                "        return dbus.Dictionary(self.props, signature='sv')\n"
                "nm = NM(conn, '/org/freedesktop/NetworkManager')\n"
                "ac = Sub('/nm/ac1', {'Type': '802-3-ethernet', 'State': dbus.UInt32(2), 'Id': 'Bounded Recovery LAN',\n"
                "    'Devices': dbus.Array([dbus.ObjectPath('/nm/dev1')], signature='o'), 'Default': dbus.Boolean(True)})\n"
                "dv = Sub('/nm/dev1', {'Interface': 'eth0'})\n"
                "print(conn.get_unique_name(), flush=True)\n"
                "GLib.MainLoop().run()\n"
            )
            mode_file = root / "nm.mode"
            stats_file = root / "nm.stats"
            mode_file.write_text("ok")
            nm_proc = subprocess.Popen(
                [sys.executable, str(nm_script), address, str(mode_file), str(stats_file)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            self.addCleanup(lambda: (nm_proc.terminate(), nm_proc.wait(timeout=5), nm_proc.stdout.close(), nm_proc.stderr.close()) if nm_proc.poll() is None else (nm_proc.stdout.close(), nm_proc.stderr.close()))
            owner_before = nm_proc.stdout.readline().strip()
            self.assertTrue(owner_before.startswith(":"))

            watcher_proc, sock_path = self._spawn_real_watcher(root, address, "finding-b-1")
            with (
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c_main,
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c_island,
            ):
                c_main.settimeout(8)
                c_island.settimeout(8)
                c_main.connect(str(sock_path))
                c_island.connect(str(sock_path))
                with c_main.makefile() as s_main, c_island.makefile() as s_island:
                    # 1. Both consumers observe initial valid state
                    for stream in (s_main, s_island):
                        init_state = self._read_snapshot_until(
                            stream, lambda d: d.get("available") is True and len(d.get("connections", [])) == 1
                        )
                        self.assertEqual(init_state["connections"][0]["name"], "Bounded Recovery LAN")

                    # 2. Stall NM across multiple timeout & retry cycles (>= 3 failed calls), keeping same owner
                    calls_at_healthy = json.loads(stats_file.read_text())["calls"]
                    conn = dbus.bus.BusConnection(address)
                    try:
                        fixture_iface = dbus.Interface(
                            conn.get_object("org.freedesktop.NetworkManager", "/org/freedesktop/NetworkManager", introspect=False),
                            "org.freedesktop.NetworkManager.Fixture",
                        )
                        fixture_iface.TriggerStallRefresh()
                    finally:
                        conn.close()

                    for stream in (s_main, s_island):
                        unavail = self._read_snapshot_until(stream, lambda d: d == {}, timeout=5.0)
                        self.assertEqual(unavail, {})

                    # Wait until at least 3 stalled GetAll attempts have occurred (multiple timeout+retry cycles!)
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline:
                        stats = json.loads(stats_file.read_text())
                        if stats["calls"] >= calls_at_healthy + 3:
                            break
                        time.sleep(0.1)
                    stats = json.loads(stats_file.read_text())
                    self.assertGreaterEqual(stats["calls"], calls_at_healthy + 3)
                    self.assertEqual(stats["owner"], owner_before)

                    # 3. Resume answering with unchanged properties and NO signals at all
                    t_resume = time.monotonic()
                    mode_file.write_text("ok")

                    for stream in (s_main, s_island):
                        recovered = self._read_snapshot_until(
                            stream, lambda d: d.get("available") is True and len(d.get("connections", [])) == 1,
                            timeout=6.0,
                        )
                        self.assertEqual(recovered["connections"][0]["name"], "Bounded Recovery LAN")
                    recovery_elapsed = time.monotonic() - t_resume
                    self.assertLess(recovery_elapsed, 4.8)

                    # 4. Verify zero continuous polling once healthy
                    calls_post_recovery = json.loads(stats_file.read_text())["calls"]
                    time.sleep(1.5)
                    calls_after_idle = json.loads(stats_file.read_text())["calls"]
                    self.assertEqual(calls_after_idle, calls_post_recovery)

    def test_shutdown_during_retry_backoff_is_prompt(self):
        with tempfile.TemporaryDirectory(prefix="gps-nm-shut-", dir="/tmp") as tmp:
            root = Path(tmp)
            address = self._start_private_dbus(root)
            nm_script = root / "nm_stall.py"
            nm_script.write_text(
                "import sys, dbus, dbus.mainloop.glib, dbus.service\n"
                "from gi.repository import GLib\n"
                "dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)\n"
                "conn = dbus.bus.BusConnection(sys.argv[1])\n"
                "name = dbus.service.BusName('org.freedesktop.NetworkManager', conn)\n"
                "class NM(dbus.service.Object):\n"
                "    @dbus.service.signal('org.freedesktop.DBus.Properties', signature='sa{sv}as')\n"
                "    def PropertiesChanged(self, iface, changed, invalidated):\n"
                "        pass\n"
                "    @dbus.service.method('org.freedesktop.NetworkManager.Fixture', in_signature='', out_signature='')\n"
                "    def TriggerStallRefresh(self):\n"
                "        mode_file.write_text('stall')\n"
                "        self.PropertiesChanged('org.freedesktop.NetworkManager', dbus.Dictionary({}, signature='sv'), dbus.Array(['ActiveConnections'], signature='s'))\n"
                "    @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s', out_signature='a{sv}', async_callbacks=('ok', 'err'))\n"
                "    def GetAll(self, iface, ok, err): return\n"
                "nm = NM(conn, '/org/freedesktop/NetworkManager')\n"
                "print('ready', flush=True)\n"
                "GLib.MainLoop().run()\n"
            )
            nm_proc = subprocess.Popen([sys.executable, str(nm_script), address], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(lambda: (nm_proc.terminate(), nm_proc.wait(timeout=5), nm_proc.stdout.close(), nm_proc.stderr.close()) if nm_proc.poll() is None else (nm_proc.stdout.close(), nm_proc.stderr.close()))
            self.assertEqual(nm_proc.stdout.readline().strip(), "ready")

            watcher_proc, sock_path = self._spawn_real_watcher(root, address, "finding-b-shut")
            # Wait ~1.5s so watcher is in multi-second retry backoff (1s/2s/4s)
            time.sleep(1.5)
            t0 = time.monotonic()
            watcher_proc.terminate()
            watcher_proc.wait(timeout=2.0)
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertEqual(watcher_proc.returncode, 0)
            self.assertFalse(sock_path.exists())

    def test_owner_replacement_cancels_pending_retries_and_rejects_obsolete_callbacks(self):
        with tempfile.TemporaryDirectory(prefix="gps-nm-gen-", dir="/tmp") as tmp:
            root = Path(tmp)
            address = self._start_private_dbus(root)
            published = []

            class FakeGLib:
                SOURCE_REMOVE = False
                def __init__(self):
                    self.next_id = 1
                    self.sources = {}
                def timeout_add(self, delay, fn, *args):
                    sid = self.next_id
                    self.next_id += 1
                    self.sources[sid] = (delay, fn, args)
                    return sid
                def source_remove(self, sid):
                    self.sources.pop(sid, None)

            class FakeBus:
                def __init__(self):
                    self.owner = ":1.1"
                    self.calls = []
                def call_async(self, dest, path, iface, method, sig, args, reply, fail, timeout):
                    self.calls.append((dest, method, args, reply, fail))

            glib = FakeGLib()
            bus = FakeBus()
            mon = watcher.NetworkMonitor(bus, glib, published.append)

            # 1. Queue refresh -> trigger refresh -> stall GetNameOwner or GetAll from :1.1
            mon.queue()
            self.assertEqual(len(glib.sources), 1)
            _, fn, _ = glib.sources.pop(next(iter(glib.sources)))
            fn()
            # Reply GetNameOwner with :1.1
            _, _, _, reply_owner1, _ = bus.calls.pop(0)
            reply_owner1(":1.1")
            # Now GetAll for :1.1 is outstanding
            dest, _, _, late_reply_1, late_fail_1 = bus.calls.pop(0)
            self.assertEqual(dest, ":1.1")

            # 2. Owner changes from :1.1 to :1.2 while :1.1 request is still outstanding!
            mon.owner_changed(watcher.NM, ":1.1", ":1.2")
            self.assertEqual(published[-1], {})
            # Late success and late error from obsolete generation/serial MUST be rejected!
            late_reply_1({"State": 70, "Connectivity": 4, "WirelessEnabled": True,
                          "ActiveConnections": [], "PrimaryConnection": "/"})
            late_fail_1(Exception("stale error"))
            self.assertEqual(published[-1], {})
            self.assertEqual(len(glib.sources), 1)  # Only the new owner's coalesce timer

            # 3. Close during pending retry/coalesce cancels source and ignores future signals
            mon.close()
            self.assertEqual(glib.sources, {})
            mon.queue()
            self.assertEqual(glib.sources, {})


if __name__ == "__main__":
    unittest.main()
