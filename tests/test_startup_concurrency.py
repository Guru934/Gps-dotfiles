#!/usr/bin/env python3
"""Exercise production startup locks with isolated Fish and recovery processes."""
import os
from pathlib import Path
import select
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent


class RuntimeLockTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="gps-lock-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.scripts = self.root / "scripts"
        self.scripts.mkdir()
        system_runtime = self.root / "run-user"
        system_runtime.mkdir()
        self.standard = system_runtime / str(os.getuid())
        self.standard.mkdir(mode=0o700)
        self.alternate = self.root / "alternate"
        self.alternate.mkdir(mode=0o700)
        self.shared = self.root / "shared"
        self.shared.mkdir()
        self.shared.chmod(0o1700)
        self.env = {"HOME": str(self.root), "PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1",
                    "LC_ALL": "C",
                    "HYPRLAND_INSTANCE_SIGNATURE": "fixture-session", "PYTHONPATH": str(self.scripts)}
        path = self.standard / "hypr/fixture-session/.socket.sock"
        path.parent.mkdir(parents=True)
        # The resolver checks the socket inode without connecting.
        os.mknod(path, stat.S_IFSOCK | 0o600)
        for name in ("gps_watchdog_lifecycle.py", "gps-watchdog"):
            source = (ROOT / "scripts" / name).read_text()
            # Relocate the system roots. The sandbox maps host root to the
            # overflow UID, so the fixture parent trusts its own test UID.
            source = source.replace("/run/user", str(system_runtime))
            source = source.replace('"/tmp', f'"{self.shared}')
            source = source.replace("parent.st_uid != 0", "parent.st_uid != os.getuid()")
            (self.scripts / name).write_text(source)
        source = (ROOT / "scripts/run-gps.fish").read_text().split(
            "if not set -q GPS_STARTUP_RUN_ID", 1)[0]
        self.startup = self.scripts / "run-gps.fish"
        self.startup.write_text(source + '''echo fish-entered
stat -L -c '%d:%i' /proc/$fish_pid/fd/9
sh -c 'test ! -e /proc/$$/fd/9'; or exit 4
printf "%s\\n" "$watchdog_generation"
read -l release
''')
        self.safe = self.scripts / "gps-start-safe"
        self.safe.write_bytes((ROOT / "scripts/gps-start-safe").read_bytes())

    def launch(self, command, runtime, **env):
        env = dict(self.env, **env)
        if runtime is not None:
            env["XDG_RUNTIME_DIR"] = str(runtime)
        proc = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.cleanup_process, proc)
        return proc

    @staticmethod
    def cleanup_process(proc):
        try:
            if proc.poll() is None:
                proc.communicate(input="release\n", timeout=5)
            else:
                proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5)

    def fish(self, runtime, **env):
        return self.launch(["fish", "--no-config", str(self.startup)], runtime, **env)

    def recovery(self, hold=False, runtime=None):
        code = """
from pathlib import Path
import sys
from gps_watchdog_lifecycle import Lifecycle, runtime_paths
base, scope = runtime_paths()
lifecycle = Lifecycle(base, scope, Path(sys.argv[1]))
with lifecycle.locked():
    lifecycle.write(dict(generation=37, phase="active", token="fixture", mode="auto"))
def spawn():
    print("recovery-entered", flush=True)
    if sys.argv[2] == "hold":
        input()
    return True
result = lifecycle.recover("fixture", lambda: True, spawn)
info = (scope / "startup.lock").stat()
print(f"{info.st_dev}:{info.st_ino}")
print(result)
"""
        return self.launch([sys.executable, "-c", code, str(self.scripts / "gps-watchdog"),
                            "hold" if hold else "return"], self.standard if runtime is None else runtime)

    def entered(self, process, marker):
        self.assertTrue(select.select([process.stdout], [], [], 5)[0], marker)
        self.assertEqual(process.stdout.readline().strip(), marker)

    def test_conflicting_runtime_serializes_fish_and_python_recovery(self):
        fish = self.fish(self.alternate)
        self.entered(fish, "fish-entered")
        identity = fish.stdout.readline().strip()
        self.assertEqual(fish.stdout.readline().strip(), "0")
        recovery = self.recovery()
        output, errors = recovery.communicate(timeout=5)
        self.assertEqual(recovery.returncode, 0, errors)
        self.assertEqual(output.splitlines(), [identity, "None"])
        fish.communicate(input="release\n", timeout=5)
        self.assertEqual(fish.returncode, 0)
        self.assertIn("recovery-entered", self.recovery().communicate(timeout=5)[0])
        next_fish = self.fish(self.alternate)
        self.entered(next_fish, "fish-entered")
        self.assertEqual(next_fish.stdout.readline().strip(), identity)
        self.assertEqual(next_fish.stdout.readline().strip(), "37")

    def test_runtime_variants_cannot_enter_while_recovery_holds_lock(self):
        recovery = self.recovery(hold=True)
        self.entered(recovery, "recovery-entered")
        symlink = self.root / "symlink"
        symlink.symlink_to(self.standard, target_is_directory=True)
        inaccessible = self.root / "inaccessible"
        inaccessible.mkdir(mode=0o000)
        for runtime in (None, self.root / "absent", "relative", inaccessible, symlink):
            with self.subTest(runtime=runtime):
                duplicate = self.fish(runtime)
                output, errors = duplicate.communicate(timeout=5)
                self.assertEqual(duplicate.returncode, 0, errors)
                self.assertFalse(output)
                self.assertIn("another startup pass is in progress", errors)
        guarded = self.launch(["bash", str(self.safe)], self.alternate)
        self.assertIn("GPS startup already in progress", guarded.communicate(timeout=5)[1])
        self.assertEqual(guarded.returncode, 0)

    def test_standard_runtime_disappearance_does_not_switch_startup_lock(self):
        fish = self.fish(self.standard)
        self.entered(fish, "fish-entered")
        self.alternate.rmdir()
        self.standard.rename(self.alternate)
        recovery = self.recovery(runtime=self.alternate)
        output, errors = recovery.communicate(timeout=5)
        self.assertEqual(recovery.returncode, 0, errors)
        self.assertEqual(output.splitlines()[-1], "None")

    def test_startup_does_not_need_watchdog_state_or_compositor_socket(self):
        holder = self.fish(None)
        self.entered(holder, "fish-entered")
        self.standard.rename(self.root / "disabled")
        lock = next(self.shared.glob("gps-watchdog-*/watchdog-*/startup.lock"))
        lock.with_name("state.json").write_text("broken")
        holder.kill()
        holder.communicate(timeout=5)
        next_fish = self.fish(None)
        self.entered(next_fish, "fish-entered")
        self.assertTrue(next_fish.stdout.readline().strip())
        self.assertEqual(next_fish.stdout.readline().strip(), "")
        _, errors = next_fish.communicate(input="release\n", timeout=5)
        self.assertEqual(next_fish.returncode, 0, errors)
        self.assertIn("watchdog gate unavailable", errors)

    def test_other_compositor_uses_a_different_lock(self):
        first = self.fish(self.standard)
        self.entered(first, "fish-entered")
        second = self.fish(self.standard, HYPRLAND_INSTANCE_SIGNATURE="other-session")
        self.entered(second, "fish-entered")
        self.assertNotEqual(first.stdout.readline(), second.stdout.readline())

    def test_unsafe_coordination_file_is_refused_by_both_paths(self):
        holder = self.fish(None)
        self.entered(holder, "fish-entered")
        holder.communicate(input="release\n", timeout=5)
        lock = next(self.shared.glob("gps-watchdog-*/watchdog-*/startup.lock"))
        lock.unlink()
        target = self.root / "unrelated"
        target.touch()
        lock.symlink_to(target)
        startup = self.fish(self.standard)
        stdout, stderr = startup.communicate(timeout=5)
        self.assertEqual(startup.returncode, 1, stderr)
        self.assertEqual(stdout, "")
        self.assertIn("cannot establish a safe startup lock", stderr)
        recovery = self.recovery()
        stdout, stderr = recovery.communicate(timeout=5)
        self.assertNotEqual(recovery.returncode, 0)
        self.assertEqual(stdout, "")
        self.assertIn("symbolic links", stderr)
        self.assertTrue(lock.is_symlink())


if __name__ == "__main__":
    unittest.main()
