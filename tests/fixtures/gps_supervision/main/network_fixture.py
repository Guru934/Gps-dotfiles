"""Guest-only NetworkManager API fixture, with no network device or host bus."""

import sys
from pathlib import Path

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

NM = "org.freedesktop.NetworkManager"
PROPERTIES = "org.freedesktop.DBus.Properties"
ROOT = "/org/freedesktop/NetworkManager"
ACTIVE = ROOT + "/ActiveConnection/1"
DEVICE = ROOT + "/Devices/1"


class Object(dbus.service.Object):
    def __init__(self, bus, path, interface, properties):
        super().__init__(bus, path)
        self.interface = interface
        self.properties = properties

    @dbus.service.method(PROPERTIES, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        return self.properties if interface == self.interface else {}

    @dbus.service.method(PROPERTIES, in_signature="ss", out_signature="v")
    def Get(self, interface, name):
        return self.GetAll(interface)[name]

    @dbus.service.signal(PROPERTIES, signature="sa{sv}as")
    def PropertiesChanged(self, interface, changed, invalidated):
        pass


def main():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    control = Path(sys.argv[1])
    manager = Object(bus, ROOT, NM, {})
    active = Object(bus, ACTIVE, NM + ".Connection.Active", {})
    device = Object(bus, DEVICE, NM + ".Device", {})
    mode = None
    owned = False

    def update():
        nonlocal mode, owned
        next_mode = control.read_text().strip()
        if next_mode == mode:
            return GLib.SOURCE_CONTINUE
        mode = next_mode
        if mode == "unavailable":
            if owned:
                bus.release_name(NM)
                owned = False
            return GLib.SOURCE_CONTINUE
        connected = mode != "disconnected"
        wireless = mode == "wifi"
        manager.properties = {
            "ActiveConnections": dbus.Array([ACTIVE] if connected else [], signature="o"),
            "PrimaryConnection": dbus.ObjectPath(ACTIVE if connected else "/"),
            "State": dbus.UInt32(70 if connected else 20),
            "Connectivity": dbus.UInt32(4 if connected else 1),
            "WirelessEnabled": True,
        }
        active.properties = {
            "Type": "802-11-wireless" if wireless else "802-3-ethernet",
            "Id": "Guest Wi-Fi" if wireless else "Guest Ethernet",
            "Devices": dbus.Array([DEVICE], signature="o"),
            "State": dbus.UInt32(2), "Default": True, "Default6": False,
        }
        device.properties = {"Interface": "fixture-radio" if wireless else "fixture-lan"}
        if owned:
            manager.PropertiesChanged(NM, manager.properties, [])
        else:
            assert bus.request_name(NM, dbus.bus.NAME_FLAG_DO_NOT_QUEUE) == dbus.bus.REQUEST_NAME_REPLY_PRIMARY_OWNER
            owned = True
        return GLib.SOURCE_CONTINUE

    update()
    print("GPS_NETWORK_FIXTURE_READY", flush=True)
    GLib.timeout_add(150, update)
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
