#!/usr/bin/env python3
"""Exercise the gate with real fixture process identities and no QuickShell."""
import os
import runpy
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from watchdog_fixture import ROOT, WatchdogFixture
from gps_watchdog_lifecycle import exited, process_matches


GATE = """
import runpy, sys
from pathlib import Path
from gps_watchdog_lifecycle import Lifecycle, runtime_paths
gate = runpy.run_path(sys.argv[1])
base, scope = runtime_paths(require_session=False)
repo = Path(sys.argv[2])
sys.exit(gate["run"](repo, Lifecycle(base, scope, repo / "scripts/gps-watchdog"),
                     int(sys.argv[3]), Path(sys.argv[4]), timeout=0.25))
"""


class GateTests(WatchdogFixture):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.exe = Path(directory.name) / "fake-quickshell"
        subprocess.run(["cc", "-x", "c", "-", "-o", str(cls.exe)], check=True, text=True,
                       input="#include <unistd.h>\nint main(void) { sleep(30); return 0; }\n")

    def setUp(self):
        super().setUp()
        (self.repo / "island").mkdir()
        self.island = self.repo / "island/IslandProduction.qml"
        self.shell = self.repo / "shell.qml"

    def fake_shell(self, config):
        return self.launch([str(self.exe), "--path", str(config)])

    def gate(self, generation=None, **env):
        if generation is None:
            generation = self.lifecycle.read()["generation"]
        return self.launch([sys.executable, "-c", GATE,
                            str(ROOT / "scripts/gps-watchdog-gate.py"), str(self.repo),
                            str(generation), str(self.exe)],
                           PYTHONPATH=str(ROOT / "scripts"), **env)

    def test_exited_launcher_does_not_hide_persistent_instance(self):
        launcher = self.launch(["true"])
        self.result(launcher)
        self.assertFalse(process_matches(launcher.pid, self.exe, self.island))
        self.fake_shell(self.island)
        self.fake_shell(self.shell)
        self.result(self.gate())
        self.assertEqual(self.lifecycle.read()["mode"], "observe")

    def test_gate_rediscovers_delayed_island_on_next_scan(self):
        from unittest.mock import patch
        gate = runpy.run_path(str(ROOT / "scripts/gps-watchdog-gate.py"))["run"]
        find = gate.__globals__["find_process"]
        self.fake_shell(self.shell)
        first = True

        def discover(executable, config):
            nonlocal first
            pid = find(executable, config)
            if config == self.island and first:
                first = False
                self.assertIsNone(pid)
                self.fake_shell(self.island)
            return pid

        register = self.lifecycle._register

        def track_worker(*args):
            state, child = register(*args)
            self.children.append(child)
            return state, child

        with patch.dict(os.environ, self.env, clear=True), patch.dict(
                gate.__globals__, find_process=discover), patch.object(
                    self.lifecycle, "_register", side_effect=track_worker):
            self.assertEqual(gate(self.repo, self.lifecycle, 0, self.exe, timeout=2), 0)
        self.assertEqual(self.lifecycle.read()["phase"], "active")

    def test_missing_and_wrong_config_cannot_pass_gate(self):
        impostor = self.fake_shell(self.repo / "other/IslandProduction.qml")
        self.fake_shell(self.shell)
        self.assertFalse(process_matches(impostor.pid, self.exe, self.island))
        self.result(self.gate(), 1)
        self.assertEqual(self.lifecycle.read()["phase"], "idle")

    def test_ipc_clients_do_not_count_as_running_shells(self):
        for config in (self.island, self.shell):
            self.launch([str(self.exe), "ipc", "--path", str(config), "call"])
        self.result(self.gate(), 1)
        self.assertEqual(self.lifecycle.read()["phase"], "idle")

    def test_gate_and_manual_start_publish_one_worker(self):
        self.fake_shell(self.island)
        self.fake_shell(self.shell)
        with self.listen("activate") as barrier:
            gate = self.gate(GPS_FIXTURE_BARRIER="activate")
            with self.accept(barrier):
                self.command("start", "auto", expected=1)
                self.result(self.gate())
            self.result(gate)
        self.assertEqual(self.lifecycle.read()["mode"], "observe")

    def test_stop_fences_gate_before_child_creation(self):
        generation = self.lifecycle.read()["generation"]
        self.command("stop")
        self.fake_shell(self.island)
        self.fake_shell(self.shell)
        self.result(self.gate(generation))
        self.assertEqual(self.lifecycle.read()["phase"], "idle")

    def test_stop_cancels_gate_child_before_activation(self):
        self.fake_shell(self.island)
        self.fake_shell(self.shell)
        self.command("enable-auto")
        with self.listen("activate") as barrier:
            gate = self.gate(GPS_FIXTURE_BARRIER="activate")
            with self.accept(barrier) as (_, fd):
                old = self.lifecycle.read()
                self.assertEqual(old["mode"], "auto")
                self.command("stop")
            self.assertTrue(exited(fd, 3))
            self.result(gate, 1)
        self.assert_no_activation(old["token"])

    def test_observe_switch_fences_earlier_gate(self):
        generation = self.lifecycle.read()["generation"]
        self.command("enable-auto")
        self.command("disable-auto")
        self.fake_shell(self.island)
        self.fake_shell(self.shell)
        self.result(self.gate(generation))
        self.assertEqual(self.lifecycle.read()["phase"], "idle")
        self.result(self.gate())
        self.assertEqual(self.lifecycle.read()["mode"], "observe")


if __name__ == "__main__":
    unittest.main()
