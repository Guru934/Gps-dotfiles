#!/usr/bin/env python3
"""Deterministic lifecycle tests using production IPC and a fixture watchdog."""
import os
from pathlib import Path
import signal
import sys

from watchdog_fixture import ROOT, WatchdogFixture
from gps_watchdog_lifecycle import exited, process_stamp


class LifecycleTests(WatchdogFixture):
    def pending_then(self, *command):
        with self.listen("activate") as barrier:
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_BARRIER="activate")
            with self.accept(barrier) as (pid, fd):
                old = self.lifecycle.read()
                self.assertEqual((old["phase"], old["pid"]), ("pending", pid))
                self.command(*command)
            self.assertTrue(exited(fd, 3))
            self.result(start, 1)
            self.assert_no_activation(old["token"])

    def test_manual_auto_child_cannot_activate_after_successful_stop(self):
        self.pending_then("stop")
        self.assertEqual(self.lifecycle.read()["phase"], "idle")
        self.command("start", "observe")
        self.assertEqual(self.lifecycle.read()["mode"], "observe")

    def test_pending_auto_cannot_activate_after_observe_switch(self):
        self.pending_then("mode", "observe")
        self.assertEqual(self.lifecycle.read()["mode"], "observe")

    def test_observe_selection_survives_stale_alternate_config(self):
        self.command("mode", "observe")
        alternate = self.home / "old-config"
        flag = alternate / "quickshell/gps-watchdog-auto"
        flag.parent.mkdir(parents=True)
        flag.write_text("auto")
        self.command("start", XDG_CONFIG_HOME=str(alternate))
        self.assertEqual(self.lifecycle.read()["mode"], "observe")
        self.command("stop")

    def test_two_manual_starts(self):
        with self.listen("activate") as barrier:
            start = self.ipc_launch("start", "observe", GPS_FIXTURE_BARRIER="activate")
            with self.accept(barrier):
                self.assertIn("pending", self.command("start", "auto", expected=1))
            self.result(start)
        self.assertEqual(self.lifecycle.read()["mode"], "observe")

    def test_relative_direct_start_and_mode_transitions(self):
        relative = os.path.relpath(self.script)
        self.result(self.launch([sys.executable, relative, "--mode", "auto"]))
        for mode in ("observe", "auto"):
            old = self.lifecycle.read()
            self.command("mode", mode)
            self.assertIn("Running mode: " + mode, self.command("mode"))
            self.assertNotEqual(old["token"], self.lifecycle.read()["token"])
        self.command("stop")

    def test_parent_crash_during_registration(self):
        with self.listen("register") as barrier:
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_BARRIER="register")
            with self.accept(barrier):
                self.assertEqual(self.lifecycle.read()["phase"], "idle")
                start.kill()
                self.result(start, -signal.SIGKILL)
        self.command("stop")
        self.assertFalse((self.home / "activated").exists())

    def test_child_starts_after_parent_crash_before_binding(self):
        with self.listen("bind") as binding, self.listen("activate") as activation:
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_BARRIER="bind,activate")
            with self.accept(binding):
                old = self.lifecycle.read()
                self.assertNotIn("pid", old)
                with self.accept(activation) as (_, fd):
                    start.kill()
                    self.result(start, -signal.SIGKILL)
                    self.command("stop")
                self.assertTrue(exited(fd, 3))
        self.assert_no_activation(old["token"])

    def test_bound_child_cannot_activate_after_parent_exit_and_stop(self):
        with self.listen("activate") as barrier:
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_BARRIER="activate")
            with self.accept(barrier) as (_, fd):
                old = self.lifecycle.read()
                start.kill()
                self.result(start, -signal.SIGKILL)
                self.command("stop")
            self.assertTrue(exited(fd, 3))
            self.assert_no_activation(old["token"])

    def test_crash_before_active_publication(self):
        with self.listen("publish") as barrier:
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_BARRIER="publish")
            with self.accept(barrier) as (_, fd):
                old = self.lifecycle.read()
                self.assertEqual(old["phase"], "pending")
                signal.pidfd_send_signal(fd, signal.SIGKILL)
                self.assertTrue(exited(fd, 3))
            self.result(start, 1)
        self.assert_no_activation(old["token"])
        self.command("stop")

    def test_worker_cannot_activate_after_controller_publication_timeout(self):
        with self.listen("publish") as barrier:
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_BARRIER="publish",
                                    GPS_FIXTURE_SHORT_START="1")
            with self.accept(barrier) as (_, fd):
                old = self.lifecycle.read()
                self.result(start, 1)
            self.assertTrue(exited(fd, 3))
        self.assert_no_activation(old["token"])
        self.command("stop")

    def test_stalled_controller_cannot_commit_after_ready_worker_exits(self):
        with self.listen("commit") as barrier:
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_BARRIER="commit",
                                    GPS_FIXTURE_SHORT_START="1")
            with self.accept(barrier):
                old = self.lifecycle.read()
                self.assertEqual(old["phase"], "ready")
                with self.lifecycle.worker_handle(old) as fd:
                    self.assertTrue(exited(fd, 3))
            self.result(start, 1)
        self.assertEqual(self.lifecycle.read()["phase"], "idle")
        self.assert_no_activation(old["token"])

    def test_expired_authorization_cannot_activate_after_controller_dies(self):
        clock = self.home / "lifecycle-clock"
        clock.write_text("100")
        with (self.listen("confirm") as worker, self.listen("commit") as before_write,
              self.listen("controller-wrote") as after_write):
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_CLOCK="1",
                                    GPS_FIXTURE_BARRIER="confirm,commit,controller-wrote")
            with self.accept(worker) as (_, worker_fd):
                with self.accept(before_write):
                    request = self.lifecycle.read()
                    self.assertEqual(request["phase"], "ready")
                    next_clock = self.home / "next-clock"
                    next_clock.write_text(str(request["deadline"] + 1))
                    next_clock.replace(clock)
                with self.accept(after_write) as (pid, controller_fd):
                    self.assertEqual(pid, start.pid)
                    signal.pidfd_send_signal(controller_fd, signal.SIGKILL)
                    self.result(start, -signal.SIGKILL)
            self.assertTrue(exited(worker_fd, 1), "Expired auto worker became active")
            self.assert_no_activation(request["token"])

    def test_controller_death_before_offer_cannot_activate_worker(self):
        with self.listen("commit") as offer:
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_BARRIER="commit",
                                    GPS_FIXTURE_SHORT_START="1")
            with self.accept(offer) as (_, controller_fd):
                request = self.lifecycle.read()
                self.assertEqual(request["phase"], "ready")
                with self.lifecycle.worker_handle(request) as worker_fd:
                    self.assertIsNotNone(worker_fd)
                    signal.pidfd_send_signal(controller_fd, signal.SIGKILL)
                    self.result(start, -signal.SIGKILL)
                    self.assertTrue(exited(worker_fd, 3))
            self.assert_no_activation(request["token"])

    def test_worker_rechecks_deadline_under_lock_after_controller_death(self):
        clock = self.home / "lifecycle-clock"
        clock.write_text("100")
        with self.listen("acceptance-lock") as worker, self.listen("controller-wrote") as offer:
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_CLOCK="1",
                                    GPS_FIXTURE_BARRIER="acceptance-lock,controller-wrote")
            with self.accept(offer) as (_, controller_fd):
                with self.accept(worker) as (_, worker_fd):
                    request = self.lifecycle.read()
                    self.assertEqual(request["phase"], "offered")
                    next_clock = self.home / "next-clock"
                    next_clock.write_text(str(request["deadline"]))
                    next_clock.replace(clock)
                    signal.pidfd_send_signal(controller_fd, signal.SIGKILL)
                    self.result(start, -signal.SIGKILL)
                self.assertTrue(exited(worker_fd, 3))
            self.assert_no_activation(request["token"])

    def test_timely_offer_can_be_accepted_after_controller_death(self):
        clock = self.home / "lifecycle-clock"
        clock.write_text("100")
        with self.listen("confirm") as worker, self.listen("controller-wrote") as offer:
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_CLOCK="1",
                                    GPS_FIXTURE_BARRIER="confirm,controller-wrote")
            with self.accept(worker):
                with self.accept(offer) as (_, controller_fd):
                    request = self.lifecycle.read()
                    self.assertEqual(request["phase"], "offered")
                    signal.pidfd_send_signal(controller_fd, signal.SIGKILL)
                    self.result(start, -signal.SIGKILL)
            self.wait_phase("active")
            self.assertEqual(self.lifecycle.read()["token"], request["token"])
        self.command("stop")

    def test_worker_crash_on_either_side_of_acceptance_publication(self):
        for label, phase in (("before-worker-commit", "offered"), ("worker-committed", "active")):
            with self.subTest(label=label), self.listen(label) as publication:
                start = self.ipc_launch("start", "auto", GPS_FIXTURE_BARRIER=label)
                with self.accept(publication) as (_, fd):
                    request = self.lifecycle.read()
                    self.assertEqual(request["phase"], phase)
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    self.assertTrue(exited(fd, 3))
                self.result(start, 1)
                self.assert_no_activation(request["token"])
                self.command("stop")
                self.assertEqual(self.lifecycle.read()["phase"], "idle")

    def test_stop_revokes_a_published_offer_after_controller_death(self):
        with self.listen("confirm") as worker, self.listen("controller-wrote") as offer:
            start = self.ipc_launch("start", "auto", GPS_FIXTURE_BARRIER="confirm,controller-wrote")
            with self.accept(worker) as (_, fd):
                with self.accept(offer) as (_, controller_fd):
                    request = self.lifecycle.read()
                    self.assertEqual(request["phase"], "offered")
                    signal.pidfd_send_signal(controller_fd, signal.SIGKILL)
                    self.result(start, -signal.SIGKILL)
                self.command("stop")
            self.assertTrue(exited(fd, 3))
        self.assert_no_activation(request["token"])
        self.command("start", "observe")

    def test_unscoped_production_command_does_not_report_successful_stop(self):
        self.result(self.launch([sys.executable, str(ROOT / "scripts/gps-watchdog"), "--stop"]), 1)

    def test_stop_during_recovery_backoff(self):
        with self.listen("backoff") as barrier:
            self.command("start", "auto", GPS_FIXTURE_BARRIER="backoff", GPS_FIXTURE_RECOVER="1")
            with self.accept(barrier):
                stop = self.ipc_launch("stop")
                self.wait_phase("stopping")
            self.result(stop)
        self.assertFalse((self.home / "recoveries").exists())

    def wait_phase(self, phase):
        # Observe the state transition, with a deadline. The barrier keeps the
        # worker from proceeding regardless of how the scheduler interleaves.
        import time
        deadline = time.monotonic() + 3
        while self.lifecycle.read()["phase"] != phase:
            if time.monotonic() >= deadline:
                self.fail(f"Watchdog never entered {phase}")
            time.sleep(0.005)

    def test_stop_serializes_with_recovery_creation(self):
        with self.listen("recover") as barrier:
            self.command("start", "auto", GPS_FIXTURE_BARRIER="recover", GPS_FIXTURE_RECOVER="1")
            with self.accept(barrier):
                stop = self.ipc_launch("stop")
                with self.assertRaises(TimeoutError), self.lifecycle.locked(0):
                    pass
                self.assertIsNone(stop.poll())
            self.result(stop)
        self.assertEqual(len((self.home / "recoveries").read_text().splitlines()), 1)
        self.assertEqual(self.lifecycle.read()["phase"], "idle")

    def test_committed_recovery_is_a_component_and_releases_locks(self):
        with self.listen("recover") as barrier:
            self.command("start", "auto", GPS_FIXTURE_BARRIER="recover",
                         GPS_FIXTURE_RECOVER="1", GPS_FIXTURE_EXEC="1")
            with self.accept(barrier):
                stop = self.ipc_launch("stop")
            self.result(stop)
        pid = int((self.home / "recovery-pid").read_text())
        _, argv = process_stamp(pid)
        self.assertEqual(argv, ["/usr/bin/sleep", "30"])
        fd = os.pidfd_open(pid)
        self.handles.append(fd)
        self.assertFalse(exited(fd))
        with self.lifecycle.locked(0):
            self.assertEqual(self.lifecycle.read()["phase"], "idle")

    def test_crashed_active_record_replaced_by_new_instance(self):
        self.command("start", "auto")
        old = self.lifecycle.read()
        with self.lifecycle.worker_handle(old) as fd:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
            self.assertTrue(exited(fd, 3))
        self.command("start", "observe")
        current = self.lifecycle.read()
        self.assertEqual(current["mode"], "observe")
        self.assertNotEqual(current["token"], old["token"])
        self.assertIsNone(self.lifecycle.activate(old["token"]))
        self.assertEqual(self.lifecycle.read(), current)

    def test_reused_pid_never_signalled(self):
        other = self.launch([sys.executable, "-c", "import time; time.sleep(30)"])
        stamp, _ = process_stamp(other.pid)
        stamp[0] = "0"
        self.lifecycle.write(dict(generation=0, phase="active", pid=other.pid, stamp=stamp,
                                  token="obsolete", interval=3.0, mode="auto"))
        self.command("stop")
        self.assertIsNone(other.poll())

    def test_wrong_script_not_signalled_even_with_matching_stamp(self):
        other = self.launch([sys.executable, "-c", "import time; time.sleep(30)", str(self.script)])
        stamp, _ = process_stamp(other.pid)
        self.lifecycle.write(dict(generation=0, phase="active", pid=other.pid, stamp=stamp,
                                  token="obsolete", interval=3.0, mode="auto"))
        self.assertIn("conflicts", self.command("stop", expected=1))
        self.assertIsNone(other.poll())

    def test_wrong_executable_not_signalled(self):
        other = self.launch(["sleep", "30"])
        stamp, _ = process_stamp(other.pid)
        self.lifecycle.write(dict(generation=0, phase="active", pid=other.pid, stamp=stamp,
                                  token="obsolete", interval=3.0, mode="observe"))
        self.command("stop", expected=1)
        self.assertIsNone(other.poll())

    def test_failed_stop_and_switch_report_uncertain_state(self):
        env = dict(GPS_FIXTURE_BARRIER="ignore-stop", GPS_FIXTURE_IGNORE_STOP="1")
        with self.listen("ignore-stop") as barrier:
            self.command("start", "auto", **env)
            with self.accept(barrier):
                pass
        self.assertIn("unconfirmed", self.command("stop", expected=1, **env))
        self.assertIn("unconfirmed", self.command("mode", "observe", expected=1, **env))
        self.assertIn("Running mode: stopping", self.command("mode"))

    def test_conflicting_runtime_configuration_fails_closed(self):
        from unittest.mock import patch
        import stat
        from gps_watchdog_lifecycle import runtime_paths
        socket = self.runtime / "hypr/fixture-session/.socket.sock"
        socket.parent.mkdir(parents=True)
        socket.touch()
        lstat = Path.lstat

        def fixture_socket(path):
            value = lstat(path)
            if path == socket:
                return os.stat_result((stat.S_IFSOCK, *tuple(value)[1:]))
            return value

        with patch.dict(os.environ, self.env | {"HYPRLAND_INSTANCE_SIGNATURE": "fixture-session"}):
            with patch.object(Path, "lstat", fixture_socket), patch(
                    "gps_watchdog_lifecycle.session_anchor", return_value=self.home / "anchor"):
                base, scope = runtime_paths()
                self.assertEqual(base, self.base)
                second = self.home / "alternate"
                second.mkdir(mode=0o700)
                with patch.dict(os.environ, XDG_RUNTIME_DIR=str(second)):
                    # Both candidate directories appear to have a same-UID
                    # compositor socket. The pinned directory still wins.
                    socket = second / "hypr/fixture-session/.socket.sock"
                    socket.parent.mkdir(parents=True)
                    socket.touch()
                    from gps_watchdog_lifecycle import LifecycleError
                    with self.assertRaisesRegex(LifecycleError, "Conflicting runtime"):
                        runtime_paths()
        other = self.home / "other"
        other.mkdir(mode=0o700)
        self.command("stop", expected=1, XDG_RUNTIME_DIR=str(other),
                     HYPRLAND_INSTANCE_SIGNATURE="fixture-session")
        self.assertFalse((other / "gps").exists())



if __name__ == "__main__":
    import unittest
    unittest.main()
