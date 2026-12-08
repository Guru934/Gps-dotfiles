#!/usr/bin/env python3
"""Characterize open Phase 2D defects with fixture processes and runtime paths."""
import contextlib
import os
from pathlib import Path
import runpy
import signal
import stat
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_startup_concurrency import RuntimeLockTests
from test_watchdog_gate_regression import GateTests
from watchdog_fixture import ROOT
import gps_watchdog_lifecycle as lifecycle_module
from gps_watchdog_lifecycle import exited


class StartupProbes(RuntimeLockTests):
    def session(self, signature):
        socket = self.standard / "hypr" / signature / ".socket.sock"
        socket.parent.mkdir(parents=True)
        os.mknod(socket, stat.S_IFSOCK | 0o600)
        return socket

    def probe_other_session_recovery_enters_while_fish_holds_startup(self):
        self.session("other-session")
        holder = self.fish(self.standard)
        self.entered(holder, "fish-entered")
        identity = holder.stdout.readline().strip()
        code = """
from pathlib import Path
from gps_watchdog_lifecycle import Lifecycle, runtime_paths
base, scope = runtime_paths()
lifecycle = Lifecycle(base, scope, Path('gps-watchdog'))
with lifecycle.locked():
    lifecycle.write(dict(generation=0, phase='active', token='fixture', mode='auto'))
lifecycle.recover('fixture', lambda: True, lambda: print('recovery-entered'))
info = (scope / 'startup.lock').stat()
print(f'{info.st_dev}:{info.st_ino}')
"""
        recovery = self.launch([sys.executable, "-c", code], self.standard,
                               HYPRLAND_INSTANCE_SIGNATURE="other-session")
        output, errors = recovery.communicate(timeout=5)
        self.assertEqual(recovery.returncode, 0, errors)
        entered, recovery_identity = output.splitlines()
        self.assertEqual(entered, "recovery-entered")
        self.assertNotEqual(recovery_identity, identity)
        self.assertIsNone(holder.poll())

    def probe_cleanup_selects_another_sessions_shell(self):
        self.session("other-session")
        other = self.launch(["bash", "-c", 'exec -a "$0" /usr/bin/sleep 30',
                             "quickshell --path /fixture/shell.qml"], self.standard,
                            HYPRLAND_INSTANCE_SIGNATURE="other-session")
        source = (ROOT / "scripts/run-gps.fish").read_text()
        stop = source.split("function stop_pattern", 1)[1].split("\nend\n", 1)[0]
        prefix = self.startup.read_text().split("echo fish-entered", 1)[0]
        cleanup = next(line for line in source.splitlines() if line.startswith("stop_pattern "))
        # Bound candidate enumeration to our single fixture PID. Intercept the
        # requested signals so the fixture and all unrelated processes survive.
        self.startup.write_text(prefix + """
function pgrep
    set -q probe_signalled; and return 1
    string match -rq -- "$argv[-1]" "$PROBE_CMD"; or return 1
    echo "$PROBE_PID"
end
function kill
    echo "signal $argv"
    set -g probe_signalled 1
end
function log
end
function stop_pattern""" + stop + "\nend\n" + cleanup + "\n")
        try:
            fish = self.fish(self.standard, PROBE_CMD="quickshell --path /fixture/shell.qml",
                             PROBE_PID=str(other.pid))
            out, err = fish.communicate(timeout=5)
            self.assertEqual(fish.returncode, 0, err)
            self.assertEqual(out.strip(), f"signal -TERM {other.pid}")
            self.assertIsNone(other.poll())
        finally:
            other.terminate()

    def probe_shell_child_replaces_another_sessions_device_watcher(self):
        other = self.launch([sys.executable, "-c", "import time; time.sleep(30)",
                             "gps-device-watcher"], self.standard,
                            HYPRLAND_INSTANCE_SIGNATURE="other-session")
        watcher = runpy.run_path(str(ROOT / "scripts/gps-device-watcher"))
        acquire = watcher["acquire_or_replace_pid_file"]
        signals = []
        real_kill = os.kill

        def record(pid, signum):
            self.assertEqual(pid, other.pid)
            if signum == 0:
                real_kill(pid, signum)
            else:
                signals.append(signum)

        try:
            with patch.dict(os.environ, self.env | {"XDG_RUNTIME_DIR": str(self.standard)},
                            clear=True):
                pid_file = watcher["get_default_pid_file"]()
                pid_file.write_text(str(other.pid))
                with patch.dict(acquire.__globals__, time=SimpleNamespace(sleep=lambda _: None)), \
                        patch.object(os, "kill", side_effect=record):
                    acquire(pid_file)
            self.assertEqual(signals, [signal.SIGTERM, signal.SIGKILL])
            self.assertIsNone(other.poll())
            self.assertEqual(pid_file.read_text().strip(), str(os.getpid()))
        finally:
            other.terminate()

    def probe_owned_0755_child_blocks_watchdog_only(self):
        child = self.standard / "gps"
        child.mkdir(mode=0o700)
        code = "from gps_watchdog_lifecycle import runtime_paths; print(runtime_paths())"
        control = self.launch([sys.executable, "-c", code], self.standard)
        _, err = control.communicate(timeout=5)
        self.assertEqual(control.returncode, 0, err)
        child.chmod(0o755)
        watchdog = self.launch([sys.executable, "-c", code], self.standard)
        _, err = watchdog.communicate(timeout=5)
        self.assertEqual(watchdog.returncode, 1)
        self.assertIn("Unsafe watchdog runtime directory", err)
        fish = self.fish(self.standard)
        self.entered(fish, "fish-entered")
        self.assertEqual(stat.S_IMODE(child.stat().st_mode), 0o755)

    def probe_concurrent_runtime_initialization_uses_one_scope(self):
        code = "from gps_watchdog_lifecycle import runtime_paths; print(runtime_paths())"
        callers = [self.launch([sys.executable, "-c", code], self.standard) for _ in range(6)]
        scopes = set()
        for caller in callers:
            out, err = caller.communicate(timeout=5)
            self.assertEqual(caller.returncode, 0, err)
            scopes.add(out)
        self.assertEqual(len(scopes), 1)
        scope, = self.shared.glob("gps-watchdog-*/watchdog-*")
        self.assertEqual(stat.S_IMODE(scope.stat().st_mode), 0o700)

    def probe_untrusted_runtime_ancestor_is_accepted(self):
        shared = self.root / "world-writable"
        shared.mkdir()
        shared.chmod(0o777)
        runtime = shared / "private"
        runtime.mkdir(mode=0o700)
        socket = runtime / "hypr/fixture-session/.socket.sock"
        socket.parent.mkdir(parents=True)
        os.mknod(socket, stat.S_IFSOCK | 0o600)
        (self.standard / "hypr/fixture-session/.socket.sock").unlink()
        code = "from gps_watchdog_lifecycle import runtime_paths; print(runtime_paths())"
        caller = self.launch([sys.executable, "-c", code], runtime)
        out, err = caller.communicate(timeout=5)
        self.assertEqual(caller.returncode, 0, err)
        self.assertIn(str(runtime / "gps"), out)

    def probe_invalid_runtime_paths_and_missing_signature(self):
        code = "from gps_watchdog_lifecycle import runtime_paths; print(runtime_paths())"
        symlink = self.root / "link"
        symlink.symlink_to(self.standard, target_is_directory=True)
        inaccessible = self.root / "inaccessible"
        inaccessible.mkdir(mode=0)
        with contextlib.ExitStack() as stack:
            stack.callback(inaccessible.chmod, 0o700)
            for root in (symlink, inaccessible):
                caller = self.launch([sys.executable, "-c", code], root)
                out, err = caller.communicate(timeout=5)
                self.assertEqual((caller.returncode, out), (1, ""), err)
        caller = self.fish(self.standard, HYPRLAND_INSTANCE_SIGNATURE="")
        out, err = caller.communicate(timeout=5)
        self.assertEqual((caller.returncode, out), (1, ""), err)
        self.assertIn("HYPRLAND_INSTANCE_SIGNATURE is required", err)

    def probe_wrong_runtime_owner_is_refused(self):
        real_lstat = Path.lstat

        def different_owner(path, **kwargs):
            info = real_lstat(path, **kwargs)
            if path == self.standard:
                parts = list(info)
                parts[4] = os.getuid() + 1
                return os.stat_result(parts)
            return info

        with patch.object(Path, "lstat", different_owner):
            with self.assertRaisesRegex(lifecycle_module.LifecycleError, "Unsafe watchdog runtime"):
                lifecycle_module.private_directory(self.standard)

    def probe_status_and_stop_fail_after_socket_disappears(self):
        def command(action):
            process = self.launch([sys.executable, str(self.scripts / "gps-watchdog"), action],
                                  self.standard)
            out, err = process.communicate(timeout=5)
            return process.returncode, out, err

        self.assertEqual(command("--stop")[0], 0)
        socket = self.standard / "hypr/fixture-session/.socket.sock"
        socket.unlink()
        for action in ("--status", "--stop"):
            status, out, err = command(action)
            self.assertEqual((status, out), (1, ""))
            self.assertIn(".socket.sock", err)

    def probe_island_switch_runs_while_fish_holds_startup(self):
        holder = self.fish(self.standard)
        self.entered(holder, "fish-entered")
        logdir = self.root / ".config/quickshell"
        logdir.mkdir(parents=True)
        source = (ROOT / "scripts/switch-island.fish").read_text()
        stub = self.root / "fake-quickshell"
        stub.write_text('#!/bin/sh\ntouch "$HOME/island-launched"\n')
        stub.chmod(0o700)
        launcher = "nohup /usr/bin/quickshell"
        self.assertEqual(source.count(launcher), 1)
        source = source.replace(launcher, f'nohup "{stub}"')
        switch = self.scripts / "switch-island.fish"
        switch.write_text("""
function pgrep
    string match -q '*IslandProduction.qml*' -- "$argv[-1]"; or return 1
    test -f "$HOME/island-launched"
end
""" + source)
        worker = self.launch(["fish", "--no-config", str(switch), "gps"], self.standard)
        out, err = worker.communicate(timeout=5)
        self.assertEqual(worker.returncode, 0, err)
        self.assertIn("GPS island is running", out)
        self.assertIsNone(holder.poll())

    def probe_replacing_held_lock_allows_a_second_startup(self):
        first = self.fish(self.standard)
        self.entered(first, "fish-entered")
        identity = first.stdout.readline().strip()
        lock = next(self.shared.glob("gps-watchdog-*/watchdog-*/startup.lock"))
        lock.rename(lock.with_suffix(".fixture-old"))
        second = self.fish(self.standard)
        self.entered(second, "fish-entered")
        self.assertNotEqual(second.stdout.readline().strip(), identity)
        self.assertIsNone(first.poll())


class GateProbes(GateTests):
    def probe_crash_after_disabling_flag_leaves_auto_authorized(self):
        self.command("enable-auto")
        flag = Path(self.env["XDG_CONFIG_HOME"]) / "quickshell/gps-watchdog-auto"
        original = self.lifecycle.read()
        hook = """
original_unlink = Path.unlink
def unlink(self, *args, **kwargs):
    original_unlink(self, *args, **kwargs)
    if os.environ.get("GPS_PROBE_CRASH_AFTER_UNLINK") == "1" and self == auto_flag():
        os.kill(os.getpid(), signal.SIGKILL)
Path.unlink = unlink
"""
        marker = 'if __name__ == "__main__":'
        self.script.write_text(self.script.read_text().replace(marker, hook + "\n" + marker))
        self.command("disable-auto", expected=-signal.SIGKILL, GPS_PROBE_CRASH_AFTER_UNLINK="1")
        self.assertFalse(flag.exists())
        interrupted = self.lifecycle.read()
        self.assertEqual(interrupted["generation"], original["generation"] + 1)
        self.assertEqual(interrupted["preference"], "auto")
        self.fake_shell(self.island)
        self.fake_shell(self.shell)
        self.result(self.gate())
        current = self.lifecycle.read()
        self.assertEqual((current["phase"], current["mode"]), ("active", "auto"))

    def probe_abandoned_pending_is_mistaken_for_a_live_launch(self):
        self.fake_shell(self.island)
        self.fake_shell(self.shell)
        with self.listen("activate") as barrier:
            controller = self.gate(GPS_FIXTURE_BARRIER="activate")
            with self.accept(barrier) as (_, fd):
                pending = self.lifecycle.read()
                self.assertEqual(pending["phase"], "pending")
                controller.kill()
                self.result(controller, -signal.SIGKILL)
                signal.pidfd_send_signal(fd, signal.SIGKILL)
                self.assertTrue(exited(fd, 3))
        gate = runpy.run_path(str(ROOT / "scripts/gps-watchdog-gate.py"))["run"]
        clock = SimpleNamespace(monotonic=lambda: pending["deadline"] - 0.1)
        with patch.dict(os.environ, self.env, clear=True), patch.object(
                lifecycle_module, "time", clock):
            self.assertEqual(gate(self.repo, self.lifecycle, pending["generation"], self.exe), 0)
            self.assertEqual(self.lifecycle.read(), pending)
            clock.monotonic = lambda: pending["deadline"]
            self.assertEqual(self.lifecycle.reconcile()["phase"], "idle")
        self.assert_no_activation(pending["token"])


if __name__ == "__main__":
    suite = unittest.TestSuite(
        cls(name)
        for cls in (StartupProbes, GateProbes)
        for name in dir(cls)
        if name.startswith("probe_")
    )
    sys.exit(0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1)
