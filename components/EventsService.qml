import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Services.UPower
import qs.config
import "EventsLogic.js" as EventsLogic

Scope {
    id: root

    property var hub: null
    readonly property string home: Quickshell.env("HOME")
    readonly property string repoRoot: Quickshell.env("GPS_ROOT") || ""
    readonly property string storePath: home + "/.config/quickshell/rice-settings.json"
    readonly property string dndPath: home + "/.local/state/gps/dnd.json"
    readonly property string watcherScript: repoRoot ? (repoRoot + "/scripts/gps-device-watcher") : "gps-device-watcher"

    property var eventsSettings: EventsLogic.DEFAULT_EVENTS_SETTINGS
    property var powerState: EventsLogic.createInitialPowerState()
    property var deviceState: EventsLogic.createInitialDeviceState()
    property bool dndActive: false

    // Device watcher lifecycle and bounded backoff recovery
    property bool shuttingDown: false
    property bool watcherRestartRequested: false
    property int watcherRestartCount: 0
    readonly property int maxWatcherRestarts: 5
    property int watcherRestartDelay: 1000

    Timer {
        id: watcherRestartTimer
        interval: root.watcherRestartDelay
        repeat: false
        onTriggered: {
            if (root.shuttingDown) return
            if (!watcherProc.running) {
                console.log("[EventsService] Restarting device watcher (attempt " + (root.watcherRestartCount + 1) + "/" + root.maxWatcherRestarts + ")...")
                root.watcherRestartCount++
                watcherProc.running = true
            }
        }
    }

    Timer {
        id: watcherStabilityTimer
        interval: 60000 // Reset count after 60s of stable execution
        repeat: false
        onTriggered: {
            root.watcherRestartCount = 0
            root.watcherRestartDelay = 1000
        }
    }

    // UPower telemetry bindings
    readonly property var batDevice: UPower.displayDevice
    readonly property bool batPresent: batDevice !== null && batDevice.isPresent
    readonly property int batPercentage: {
        if (!batPresent) return -1
        return EventsLogic.normalizePercentage(batDevice.percentage)
    }
    readonly property bool onBattery: UPower.onBattery
    readonly property int devState: batDevice !== null ? batDevice.state : 0

    // Settings loader
    FileView {
        id: settingsWatcher
        path: root.storePath
        watchChanges: true
        onFileChanged: reload()
        onLoaded: root.loadSettings()
    }

    FileView {
        id: dndWatcher
        path: root.dndPath
        watchChanges: true
        onFileChanged: reload()
        onLoaded: root.loadDnd()
    }

    // Lightweight D-Bus device watcher owned by the shell
    Process {
        id: watcherProc
        command: [root.watcherScript]
        environment: ({
            "GPS_DEVICE_WATCHER_PARENT_PID": String(Quickshell.processId),
            "GPS_NETWORK_SOCKET": NetworkStatus.socketPath
        })
        running: true
        onStarted: watcherStabilityTimer.restart()
        onRunningChanged: {
            // A failed exec reports runningChanged without emitting exited.
            if (!watcherProc.running)
                root.watcherRestartRequested = false
        }
        stdout: SplitParser {
            onRead: line => {
                const clean = (line || "").trim()
                if (!clean) return
                try {
                    const ev = JSON.parse(clean)
                    root.handleDeviceEvent(ev)
                } catch (e) {}
            }
        }
        onExited: (exitCode, exitStatus) => {
            watcherStabilityTimer.stop()
            if (root.shuttingDown) {
                console.log("[EventsService] Device watcher stopped cleanly during intentional shutdown.")
                return
            }
            if (root.watcherRestartRequested) {
                root.watcherRestartRequested = false
                watcherProc.running = true
                return
            }

            if (root.watcherRestartCount >= root.maxWatcherRestarts) {
                console.warn("[EventsService] Device watcher exceeded maximum restart attempts (" + root.maxWatcherRestarts + "). Auto-recovery halted.")
                return
            }

            // Bounded exponential backoff: 1s, 2s, 4s, 8s, 16s, capped at 30s
            const delay = Math.min(30000, 1000 * Math.pow(2, root.watcherRestartCount))
            root.watcherRestartDelay = delay
            console.log("[EventsService] Device watcher exited (code=" + exitCode + ", status=" + exitStatus + "). Scheduling restart in " + delay + "ms (attempt " + (root.watcherRestartCount + 1) + "/" + root.maxWatcherRestarts + ")")
            watcherRestartTimer.restart()
        }
    }

    Component.onCompleted: {
        root.loadSettings()
        root.loadDnd()
        root.checkPower()
    }

    Component.onDestruction: {
        root.shuttingDown = true
        watcherRestartTimer.stop()
        watcherStabilityTimer.stop()
        watcherProc.running = false
    }

    onBatPercentageChanged: root.checkPower()
    onOnBatteryChanged: root.checkPower()
    onDevStateChanged: root.checkPower()

    function checkPower() {
        if (!root.batPresent) return
        const current = {
            percentage: root.batPercentage,
            onBattery: root.onBattery,
            state: root.devState,
            isPresent: true
        }
        const res = EventsLogic.evaluatePower(current, root.powerState, root.eventsSettings, root.dndActive)
        root.powerState = res.state
        root.executeActions(res.actions)
    }

    function handleDeviceEvent(ev) {
        if (!ev || typeof ev !== "object") return
        const res = EventsLogic.evaluateDeviceEvent(ev, root.deviceState, root.eventsSettings, root.dndActive)
        root.deviceState = res.state
        root.executeActions(res.actions)
    }

    function executeActions(actions) {
        if (!actions || !actions.length) return
        for (let i = 0; i < actions.length; i++) {
            const act = actions[i]
            if (act.type === "notification") {
                Quickshell.execDetached([
                    "notify-send",
                    "-a", act.app || "System",
                    "-u", act.urgency || "normal",
                    "-i", act.icon || "dialog-information",
                    act.summary || "",
                    act.body || ""
                ])
            } else if (act.type === "sound") {
                Quickshell.execDetached(["gps-sound", "play", act.event])
            } else if (act.type === "system") {
                if (act.action === "suspend") {
                    Quickshell.execDetached(["systemctl", "suspend"])
                }
            }
        }
    }

    function loadSettings() {
        try {
            const text = settingsWatcher.text()
            if (!text || !text.trim()) return
            const data = JSON.parse(text)
            if (data && typeof data === "object") {
                const merged = Object.assign({}, EventsLogic.DEFAULT_EVENTS_SETTINGS)
                if (data.events && typeof data.events === "object") {
                    for (const k in data.events) {
                        if (data.events[k] !== undefined) merged[k] = data.events[k]
                    }
                }
                root.eventsSettings = merged
            }
        } catch (e) {}
    }

    function loadDnd() {
        try {
            const text = dndWatcher.text()
            if (!text || !text.trim()) return
            const data = JSON.parse(text)
            if (data && typeof data === "object") {
                root.dndActive = data.mode === "dnd" || data.mode === "snooze" || !!(data.schedule && data.schedule.enabled)
            }
        } catch (e) {}
    }

    function updateSetting(key, val) {
        const next = Object.assign({}, root.eventsSettings)
        next[key] = val
        root.eventsSettings = next

        const pyCode = "import json, os, sys, tempfile\n"
            + "p, k, v = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            + "d = {}\n"
            + "if os.path.isfile(p):\n"
            + "    try:\n"
            + "        with open(p, 'r', encoding='utf-8') as f: d = json.load(f)\n"
            + "    except Exception: pass\n"
            + "if not isinstance(d, dict): d = {}\n"
            + "ev = d.setdefault('events', {})\n"
            + "try: val = json.loads(v)\n"
            + "except Exception: val = v\n"
            + "ev[k] = val\n"
            + "d_dir = os.path.dirname(p)\n"
            + "os.makedirs(d_dir, exist_ok=True)\n"
            + "fd, tmp = tempfile.mkstemp(dir=d_dir, prefix='.rice-settings.tmp-')\n"
            + "with os.fdopen(fd, 'w', encoding='utf-8') as f:\n"
            + "    json.dump(d, f, indent=2)\n"
            + "    f.flush(); os.fsync(f.fileno())\n"
            + "os.replace(tmp, p)\n"

        Quickshell.execDetached(["python3", "-c", pyCode, root.storePath, key, JSON.stringify(val)])
    }

    IpcHandler {
        target: "events"

        function status(): string {
            return JSON.stringify({
                powerState: root.powerState,
                deviceState: root.deviceState,
                settings: root.eventsSettings,
                dndActive: root.dndActive,
                batPresent: root.batPresent,
                batPercentage: root.batPercentage,
                onBattery: root.onBattery,
                devState: root.devState,
                watcherRunning: watcherProc.running,
                watcherRestartCount: root.watcherRestartCount,
                watcherRestarting: root.watcherRestartRequested || watcherRestartTimer.running
            })
        }

        function restartWatcher(): string {
            if (root.shuttingDown)
                return JSON.stringify({ ok: false, error: "shutting down" })

            if (!root.watcherRestartRequested) {
                watcherRestartTimer.stop()
                root.watcherRestartCount = 0
                if (watcherProc.running) {
                    // Wait for this Process's exit before launching its replacement.
                    root.watcherRestartRequested = true
                    watcherProc.running = false
                } else {
                    watcherProc.running = true
                }
            }
            return JSON.stringify({ ok: true, action: "restarting" })
        }

        function testPower(pct: real, state: int, onBat: bool): string {
            const current = {
                percentage: pct,
                onBattery: onBat,
                state: state,
                isPresent: true
            }
            const res = EventsLogic.evaluatePower(current, root.powerState, root.eventsSettings, root.dndActive)
            root.powerState = res.state
            root.executeActions(res.actions)
            return JSON.stringify({ actions: res.actions, state: res.state })
        }

        function testDevice(type: string, action: string, name: string): string {
            const ev = {
                type: type,
                action: action,
                name: name
            }
            const res = EventsLogic.evaluateDeviceEvent(ev, root.deviceState, root.eventsSettings, root.dndActive)
            root.deviceState = res.state
            root.executeActions(res.actions)
            return JSON.stringify({ actions: res.actions, state: res.state })
        }

        function testEvent(event: string): string {
            Quickshell.execDetached(["gps-sound", "play", event, "--force"])
            return JSON.stringify({ ok: true, event: event })
        }

        function setThreshold(kind: string, val: int) {
            root.updateSetting(kind, val)
        }

        function setCriticalAction(action: string) {
            root.updateSetting("criticalAction", action)
        }
    }
}
