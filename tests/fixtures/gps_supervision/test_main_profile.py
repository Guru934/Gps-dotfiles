"""Guest Main unit and launch contract checks."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch
import unittest

import control
from graphical.hook import run_control
from run_sddm import observe_framebuffer, poll_framebuffer, summarize_main

HERE = Path(__file__).resolve().parent


class MainProfileTests(unittest.TestCase):
    def test_only_exact_ticketed_main_units_are_relevant(self):
        ticket = "a" * 32
        for prefix in ("gps-main", "gps-session"):
            self.assertTrue(control.is_main_unit(f"{prefix}@{ticket}.service"))
            self.assertFalse(control.is_main_unit(f"{prefix}@arbitrary.service"))
            self.assertFalse(control.is_main_unit(f"other-{prefix}@{ticket}.service"))

    def test_candidate_is_foreground_with_bounded_stop(self):
        unit = (HERE / "main/gps-main@.service").read_text()
        for setting in ("Type=exec", "Restart=no", "KillMode=control-group",
                        "TimeoutStopSec=3s", "BindsTo=gps-session@%i.service"):
            self.assertIn(setting + "\n", unit)
        self.assertNotIn("--daemonize", unit)

    def test_supervised_reload_guards_the_legacy_dispatch(self):
        qml = (HERE.parents[2] / "components/dashboard/ToolsTab.qml").read_text()
        body = qml.split("function reloadShell()", 1)[1].split("function lockScreen()", 1)[0]
        self.assertLess(body.index("if (root.supervisedMain)"), body.index("run-gps.fish"))
        self.assertLess(body.index("return"), body.index("run-gps.fish"))

    def test_reload_handler_runs_no_legacy_command_in_supervised_mode(self):
        qml = (HERE.parents[2] / "components/dashboard/ToolsTab.qml").read_text()
        handler = qml[qml.index("function reloadShell()"):qml.index("    Loader {", qml.index("function reloadShell()"))]
        script = """
const assert = require("node:assert/strict");
const calls = [];
const messages = [];
const root = {supervisedMain: true, say: message => messages.push(message), projectPath: "/gps"};
const Quickshell = {execDetached: argv => calls.push(argv)};
""" + handler + """
reloadShell();
assert.deepStrictEqual(calls, []);
assert.match(messages[0], /admitted session controller/);
root.supervisedMain = false;
reloadShell();
assert.deepStrictEqual(calls, [["/gps/scripts/run-gps.fish"]]);
"""
        subprocess.run(["node", "-e", script], check=True, timeout=5)

    def test_submission_exception_leaves_no_dispatchable_permit(self):
        records = []
        slot = type("SlotDouble", (), {"save": lambda self, state: records.append(state)})()

        class RefusingManager:
            def call(self, *_):
                self.assert_pending()
                raise control.Refused("StartUnit rejected")

            def assert_pending(self):
                if records:
                    raise AssertionError("Permit published before native acknowledgement")

        initial = {"ticket": "a" * 32, "main_pending": "b" * 32, "main_permit": None}
        with self.assertRaises(control.Refused):
            control.submit_main(slot, RefusingManager(), initial, "gps-session@example.service")
        self.assertEqual(records, [{**initial, "main_pending": None, "main_permit": None}])

    def test_qml_events_must_be_logged_by_the_verified_main_process(self):
        pids = (120, 142, 166, 185)
        lines = []
        for pid in pids:
            lines += [
                b"GPS_MAIN_STARTED " + json.dumps({"main": {"MainPID": str(pid)}}).encode(),
                b"GPS_MAIN_RAIL_LAYER " + json.dumps({"surface": ["Virtual-1", {"pid": pid}]}).encode(),
                f"[  12.500000] python3[{pid}]: QML GPS_MAIN_QML_LOADED {pid}".encode(),
            ]
        lines += [b'GPS_MAIN_STOP {"main_pid": 120}',
                  b"[  37.124321] python3[120]: QML GPS_MAIN_QML_DESTROYED 120"]
        visual = {"rails": dict.fromkeys(pids, True), "input": True}
        with redirect_stdout(io.StringIO()):
            self.assertTrue(summarize_main(lines, visual))
            lines[-1] = b"[  37.124321] python3[142]: QML GPS_MAIN_QML_DESTROYED 120"
            self.assertFalse(summarize_main(lines, visual))

    def test_observation_accepts_a_marker_that_misses_the_old_four_captures(self):
        frame = {"visible": True, "host_after_ns": 1_700_000_000}
        with (patch("run_sddm.time.monotonic", side_effect=[1, 1, 1.15, 1.15, 1.3, 1.3, 1.45, 1.45, 1.6]),
              patch("run_sddm.time.monotonic_ns", return_value=1_700_000_000),
              patch("run_sddm.time.sleep"),
              patch("run_sddm.observe_framebuffer", side_effect=[{"visible": False}] * 4 + [frame]) as capture):
            self.assertIs(poll_framebuffer(None, None, {}, "19ec54", 0, "run", 120, 2), frame)
            self.assertEqual(capture.call_count, 5)

    def test_observation_rejects_a_positive_frame_after_the_deadline(self):
        frame = {"visible": True, "host_after_ns": 2_000_000_001}
        with (patch("run_sddm.time.monotonic", side_effect=[1, 2, 2]),
              patch("run_sddm.time.monotonic_ns", return_value=2_000_000_001),
              patch("run_sddm.time.sleep"),
              redirect_stdout(io.StringIO()),
              patch("run_sddm.observe_framebuffer", return_value=frame)):
            self.assertIsNone(poll_framebuffer(None, None, {}, "19ec54", 0, "run", 120, 2))

    def test_green_elsewhere_is_not_the_expected_marker(self):
        # A competing draw at another position cannot satisfy the sampled 3×3 grid.
        width = height = 20
        green = bytes.fromhex("19ec54")
        magenta = bytes.fromhex("e422d1")
        row = green * 5 + magenta * 15
        ppm = b"P6\n20 20\n255\n" + row * height
        area = {"output": "Virtual-1", "width": width, "height": height, "x": 10, "y": 10}
        with tempfile.TemporaryDirectory() as tmp, patch("run_sddm.qmp_command"):
            frame = Path(tmp) / "frame.ppm"
            frame.write_bytes(ppm)
            result = observe_framebuffer(None, frame, area, "19ec54", 0, "run", 120)
        self.assertFalse(result["visible"])
        self.assertEqual(result["samples"], ["e422d1"] * 9)
        self.assertIsNone(result["crop_ppm_base64"])

    def test_controller_timeout_returns_explicit_result(self):
        error = subprocess.TimeoutExpired("control.py", control.RELAY_COMMAND_TIMEOUT)
        with patch("graphical.hook.subprocess.run", side_effect=error):
            self.assertEqual(run_control(["stop-main", "a" * 32, None]),
                             {"result": "controller-timeout"})
