"""Exercise the shared network snapshot using NetworkManager and sysfs fixtures."""
import importlib.machinery
import importlib.util
from pathlib import Path
import tempfile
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


if __name__ == "__main__":
    unittest.main()
