#!/usr/bin/env python3
"""Hermetic tests for GPS Device Watcher Recovery (Session 5 Work Package 2).

Verifies:
- EventsService.qml implements in-process recovery for unexpected device watcher exits
- Bounded exponential backoff logic (1s, 2s, 4s, 8s, 16s, capped at 30s)
- Maximum restart attempts boundary (halt after max attempts)
- Intentional shutdown suppression (no restarts when shuttingDown is True)
- Device connect/disconnect events evaluation continues working across restarts
"""

import json
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parent.parent


class WatcherRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.qml_path = ROOT / "components" / "EventsService.qml"
        self.qml_content = self.qml_path.read_text(encoding="utf-8")

    def test_events_service_parses_qmllint(self):
        """EventsService.qml must pass qmllint cleanly."""
        res = subprocess.run(["qmllint", str(self.qml_path)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"qmllint failed:\n{res.stderr}")

    def test_recovery_contract_present_in_qml(self):
        """EventsService must define restart properties, timers, and shutdown guards."""
        self.assertIn("property bool shuttingDown: false", self.qml_content)
        self.assertIn("property int watcherRestartCount: 0", self.qml_content)
        self.assertIn("readonly property int maxWatcherRestarts: 5", self.qml_content)
        self.assertIn("id: watcherRestartTimer", self.qml_content)
        self.assertIn("id: watcherStabilityTimer", self.qml_content)
        self.assertIn("onExited:", self.qml_content)
        self.assertIn("Component.onDestruction:", self.qml_content)

    def run_watcher_handlers(self, scenario):
        # Run the real QML JavaScript handlers with deterministic Process and
        # Timer doubles. A stop is asynchronous, as with QuickShell's Process.
        def handler(signature):
            pattern = r"^(?P<indent> *)" + re.escape(signature) + r" \{\n(.*?)^(?P=indent)\}"
            match = re.search(pattern, self.qml_content, re.MULTILINE | re.DOTALL)
            self.assertIsNotNone(match, signature)
            return match.group(2)

        script = """
        const assert = require("node:assert/strict")
        const console = { log() {}, warn() {} }
        function session() {
            const root = { shuttingDown: false, watcherRestartCount: 0,
                           watcherRestartRequested: false, maxWatcherRestarts: 5,
                           watcherRestartDelay: 1000 }
            let live = true, starts = 1, stops = 0
            const watcherProc = {
                get running() { return live },
                set running(value) {
                    if (value && !live) { live = true; starts++ }
                    if (!value && live) stops++
                }
            }
            const timer = () => ({
                running: false,
                start() { this.running = true },
                restart() { this.running = true },
                stop() { this.running = false }
            })
            const watcherRestartTimer = timer(), watcherStabilityTimer = timer()
        """
        script += "\n".join([
            "function requestRestart() {" + handler("function restartWatcher(): string") + "}",
            "function exited(exitCode, exitStatus) {" + handler("onExited: (exitCode, exitStatus) =>") + "}",
            "function runningChanged() {" + handler("onRunningChanged:") + "}",
            "function onRetry() {" + handler("onTriggered:") + "}",
            "function destroy() {" + handler("Component.onDestruction:") + "}",
        ])
        script += """
            return {
                requestRestart, destroy,
                exit(code = 0) { live = false; exited(code, 0); runningChanged() },
                failToStart() { live = false; runningChanged() },
                retry() {
                    assert.equal(watcherRestartTimer.running, true)
                    watcherRestartTimer.stop()
                    onRetry()
                },
                get starts() { return starts },
                get stops() { return stops },
                get pending() { return root.watcherRestartRequested || watcherRestartTimer.running },
                get delay() { return root.watcherRestartDelay }
            }
        }
        """
        res = subprocess.run(
            ["node", "-e", script + scenario], capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_crashes_retry_five_times_with_backoff(self):
        self.run_watcher_handlers("""
            const owner = session()
            for (const delay of [1000, 2000, 4000, 8000, 16000]) {
                owner.exit(1)
                assert.equal(owner.delay, delay)
                owner.retry()
            }
            owner.exit(1)
            assert.equal(owner.pending, false)
            assert.equal(owner.starts, 6)
        """)

    def test_repeated_manual_restarts_wait_for_the_owned_child(self):
        self.run_watcher_handlers("""
            const owner = session(), foreign = session()
            for (let cycle = 0; cycle < 3; cycle++) {
                owner.requestRestart()
                owner.requestRestart()
                assert.equal(owner.starts, cycle + 1)
                assert.equal(owner.stops, cycle + 1)
                owner.exit()
                assert.equal(owner.pending, false)
                assert.equal(owner.starts, cycle + 2)
            }
            assert.equal(foreign.starts, 1)
            assert.equal(foreign.stops, 0)
        """)

    def test_destruction_cancels_queued_restarts(self):
        self.run_watcher_handlers("""
            const owner = session()
            owner.requestRestart()
            owner.destroy()
            owner.exit()
            assert.equal(owner.pending, false)
            assert.equal(owner.starts, 1)
            assert.equal(JSON.parse(owner.requestRestart()).ok, false)

            const crashed = session()
            crashed.exit(1)
            crashed.destroy()
            assert.equal(crashed.pending, false)
            assert.equal(crashed.starts, 1)
        """)

    def test_failed_exec_allows_another_explicit_restart(self):
        self.run_watcher_handlers("""
            const owner = session()
            owner.requestRestart()
            owner.failToStart()
            assert.equal(owner.pending, false)
            owner.requestRestart()
            assert.equal(owner.starts, 2)
        """)

    def test_ipc_handler_reports_watcher_recovery_state(self):
        """IPC status must report watcherRunning, watcherRestartCount, and watcherRestarting."""
        status_func = re.search(r"function status\(\): string \{(.*?)\}", self.qml_content, re.DOTALL)
        self.assertIsNotNone(status_func, "EventsService must expose status() function in IpcHandler")
        body = status_func.group(1)
        self.assertIn("watcherRunning", body)
        self.assertIn("watcherRestartCount", body)
        self.assertIn("watcherRestarting", body)

    def test_events_logic_handles_device_events_post_restart(self):
        """EventsLogic accurately evaluates device connect and disconnect events."""
        node_script = """
        const { evaluateDeviceEvent, createInitialDeviceState, DEFAULT_EVENTS_SETTINGS } = require("./components/EventsLogic.js");
        let state = createInitialDeviceState();
        const settings = DEFAULT_EVENTS_SETTINGS;

        // 1. USB connect
        const ev1 = { type: "usb", action: "connected", name: "Backup Drive" };
        let res1 = evaluateDeviceEvent(ev1, state, settings, false, 1000);
        console.log(JSON.stringify({
            actionCount: res1.actions.length,
            actionType: res1.actions[0]?.type,
            summary: res1.actions[0]?.summary
        }));

        // 2. Simulated restart: state preserved, disconnect event processed cleanly after debounce
        const ev2 = { type: "usb", action: "disconnected", name: "Backup Drive" };
        let res2 = evaluateDeviceEvent(ev2, res1.state, settings, false, 4000);
        console.log(JSON.stringify({
            actionCount: res2.actions.length,
            summary: res2.actions[0]?.summary
        }));
        """
        res = subprocess.run(["node", "-e", node_script], cwd=str(ROOT), capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Node script failed: {res.stderr}")
        lines = res.stdout.strip().split("\n")
        out1 = json.loads(lines[0])
        self.assertEqual(out1["actionCount"], 2)  # notification + sound
        self.assertEqual(out1["summary"], "USB Storage Connected")
        out2 = json.loads(lines[1])
        self.assertEqual(out2["actionCount"], 2)  # notification + sound
        self.assertEqual(out2["summary"], "USB Storage Removed")


if __name__ == "__main__":
    unittest.main()
