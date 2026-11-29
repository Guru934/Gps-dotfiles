pragma Singleton

import QtQuick
import Quickshell
import Quickshell.Io

// The main shell's existing device watcher publishes one snapshot for both
// the rail and the independently running Island control center.
Singleton {
    id: root

    readonly property string runtimeDir: Quickshell.env("XDG_RUNTIME_DIR")
    readonly property string session: Quickshell.env("HYPRLAND_INSTANCE_SIGNATURE")
    readonly property string socketPath: runtimeDir && session
        ? runtimeDir + "/gps-net-" + Qt.md5(session) + ".sock" : ""
    property int retryMs: 250
    property var snapshot: ({})
    readonly property bool available: snapshot.available === true
    readonly property bool disconnected: snapshot.disconnected === true
    readonly property bool radioKnown: typeof snapshot.wifiEnabled === "boolean"
    readonly property bool wifiEnabled: snapshot.wifiEnabled === true
    readonly property var connections: available && Array.isArray(snapshot.connections) ? snapshot.connections : []
    readonly property var preferred: connections.length > 0 ? connections[0] : null
    readonly property var wifi: connections.find(link => link.type === "wifi") || null
    readonly property var wired: connections.filter(link => link.type === "ethernet" || link.type === "usb")
    readonly property string icon: preferred
        ? ({ wifi: "wifi", ethernet: "lan", usb: "usb" })[preferred.type]
        : (disconnected ? "signal_wifi_off" : "help_outline")
    readonly property string title: preferred
        ? typeName(preferred.type)
        : (disconnected ? "Network disconnected"
            : (available ? "Network transport unknown" : "Network status unavailable"))

    readonly property string tooltip: {
        if (!available) return title
        const lines = preferred ? [describe(preferred)] : [title]
        for (const link of connections.slice(1))
            lines.push("Also active · " + describe(link))
        const reachability = {
            none: "No internet access reported",
            portal: "Sign-in required",
            limited: "Limited internet access",
            full: "Internet access reported"
        }[snapshot.connectivity]
        if (reachability) lines.push(reachability)
        return lines.join("\n")
    }

    function typeName(type: string): string {
        return ({ wifi: "Wi-Fi", ethernet: "Ethernet", usb: "USB tethering" })[type] || "Network"
    }

    function describe(link): string {
        const name = typeName(link.type)
        const profile = link.name && link.name !== name ? " · " + link.name : ""
        const device = link.interface ? " (" + link.interface + ")" : ""
        return name + profile + device
    }

    Timer {
        interval: root.retryMs
        repeat: false
        id: retry
        onTriggered: connection.connected = true
    }

    Component.onCompleted: if (socketPath) retry.start()

    Socket {
        id: connection
        path: root.socketPath
        onConnectionStateChanged: {
            if (connected) {
                retry.stop()
                root.retryMs = 250
            } else {
                root.snapshot = ({})
                retry.restart()
            }
        }
        onError: {
            if (!connected && path) {
                root.snapshot = ({})
                root.retryMs = Math.min(root.retryMs * 2, 4000)
                retry.restart()
            }
        }
        parser: SplitParser {
            onRead: line => {
                if (!connection.connected) return
                try {
                    root.snapshot = JSON.parse(line) || {}
                } catch (e) {
                    root.snapshot = ({})
                }
            }
        }
    }
}
