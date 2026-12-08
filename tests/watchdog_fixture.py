"""Run production watchdog coordination against test-owned processes only."""
import contextlib
import os
from pathlib import Path
import shutil
import signal
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from gps_watchdog_lifecycle import Lifecycle, LifecycleError, process_stamp, runtime_paths

# Inject only environmental adapters into a temporary copy. The production
# CLI, state machine, locks, process records, and pidfd signaling still run.
HOOKS = r'''
import select
import gps_watchdog_lifecycle as lifecycle_module

clock_file = Path.home() / "lifecycle-clock"
if os.environ.get("GPS_FIXTURE_CLOCK") == "1":
    class FixtureClock:
        sleep = staticmethod(time.sleep)
        monotonic = staticmethod(lambda: float(clock_file.read_text()))

    lifecycle_module.time = FixtureClock()

def barrier(label):
    if label not in os.environ.get("GPS_FIXTURE_BARRIER", "").split(","):
        return
    fd = os.open(Path.home() / (label + ".release"), os.O_RDWR | os.O_NONBLOCK)
    try:
        with (Path.home() / label).open("w") as ready:
            ready.write(str(os.getpid()))
        if not select.select([fd], [], [], 8)[0]:
            raise TimeoutError("Fixture barrier timed out: " + label)
        os.read(fd, 1)
    finally:
        os.close(fd)

original_runtime_paths = runtime_paths
def runtime_paths(**kwargs):
    return original_runtime_paths(require_session=False, **kwargs)

original_activate = Lifecycle.activate
def activate(self, token):
    barrier("activate")
    return original_activate(self, token)
Lifecycle.activate = activate

original_write = Lifecycle.write
original_read = Lifecycle.read
original_locked = Lifecycle.locked
before_confirmation = False

def locked(self, seconds=None):
    if seconds == 0:
        barrier("acceptance-lock")
    return original_locked(self, seconds)
Lifecycle.locked = locked

def read(self):
    global before_confirmation
    if before_confirmation:
        before_confirmation = False
        barrier("confirm")
    return original_read(self)
Lifecycle.read = read

def write(self, state):
    global before_confirmation
    if state["phase"] == "pending":
        barrier("bind" if "pid" in state else "register")
    if state["phase"] == "ready":
        barrier("publish")
    if state["phase"] == "offered":
        barrier("commit")
    if state["phase"] == "active":
        barrier("before-worker-commit")
    original_write(self, state)
    if state["phase"] == "ready":
        before_confirmation = True
    if state["phase"] == "offered":
        barrier("controller-wrote")
    if state["phase"] == "active":
        barrier("worker-committed")
Lifecycle.write = write

original_sleep = GpsWatchdog.interruptible_sleep
def sleep(self, seconds):
    if seconds == 2:
        barrier("backoff")
    original_sleep(self, seconds)
GpsWatchdog.interruptible_sleep = sleep

def run_fixture(self, interval):
    if os.environ.get("GPS_FIXTURE_IGNORE_STOP") == "1":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        barrier("ignore-stop")
        while True:
            time.sleep(0.1)
    with (Path.home() / "activated").open("a") as f:
        print(self.token, self.mode, file=f)
    return original_run(self, interval)

def spawn_fixture(self, command):
    barrier("recover")
    if os.environ.get("GPS_FIXTURE_EXEC") == "1":
        if not original_spawn(self, ["/usr/bin/sleep", "30"]):
            return False
        (Path.home() / "recovery-pid").write_text(str(self.children[-1]))
    with (Path.home() / "recoveries").open("a") as f:
        print(command[-1], file=f)
    return True

original_spawn = GpsWatchdog._default_spawn
original_run = GpsWatchdog.run
GpsWatchdog.run = run_fixture
GpsWatchdog._default_check_session = lambda self: True
GpsWatchdog._default_find_pid = lambda self, pattern: (None if os.environ.get("GPS_FIXTURE_RECOVER") else 1)
GpsWatchdog._default_spawn = spawn_fixture
GpsWatchdog._default_notify = lambda *args: None
if os.environ.get("GPS_FIXTURE_SHORT_START") == "1":
    Lifecycle.startup_timeout = 0.35
    Lifecycle.lock_timeout = 0.25
if os.environ.get("GPS_FIXTURE_IGNORE_STOP") == "1":
    Lifecycle.stop_timeout = 0.25
'''

class WatchdogFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gps-wd-")
        self.home = Path(self.temp.name)
        self.runtime = self.home / "run"
        self.runtime.mkdir(mode=0o700)
        self.repo = self.home / "repo"
        scripts = self.repo / "scripts"
        scripts.mkdir(parents=True)
        self.script = scripts / "gps-watchdog"
        self.ipc = ROOT / "scripts/gps-ipc"
        source = (ROOT / "scripts/gps-watchdog").read_text()
        self.script.write_text(source.replace('if __name__ == "__main__":', HOOKS + '\nif __name__ == "__main__":'))
        shutil.copyfile(ROOT / "scripts/gps_watchdog_lifecycle.py", scripts / "gps_watchdog_lifecycle.py")
        self.env = {k: v for k, v in os.environ.items() if k not in (
            "HYPRLAND_INSTANCE_SIGNATURE", "XDG_SESSION_ID", "GPS_STARTUP_TRACE", "WAYLAND_DISPLAY",
            "DISPLAY", "PYTHONPATH")}
        self.env.update(HOME=str(self.home), XDG_RUNTIME_DIR=str(self.runtime),
                        XDG_CONFIG_HOME=str(self.home / "config"), XDG_CACHE_HOME=str(self.home / "cache"),
                        GPS_ROOT=str(self.repo), PYTHONDONTWRITEBYTECODE="1")
        with patch.dict(os.environ, self.env, clear=True):
            self.base, self.scope = runtime_paths(require_session=False)
        self.lifecycle = Lifecycle(self.base, self.scope, self.script)
        self.children = []
        self.handles = []
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.cleanup_processes)

    def cleanup_processes(self):
        # Pin only fixture workers identified by their accepted barrier or
        # scoped state file. Controllers and binaries are Popen-owned.
        state = self.lifecycle.read()
        if state["phase"] in ("active", "stopping"):
            with contextlib.suppress(LifecycleError), self.lifecycle.worker_handle(state) as fd:
                if fd is not None:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
        for fd in self.handles:
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            os.close(fd)
        for proc in self.children:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)

    def launch(self, command, **env):
        proc = subprocess.Popen(command, env=dict(self.env, **env), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.children.append(proc)
        return proc

    def ipc_launch(self, *args, **env):
        return self.launch(["bash", str(self.ipc), "watchdog", *args], **env)

    def result(self, proc, expected=0):
        stdout, stderr = proc.communicate(timeout=8)
        if expected is not None:
            self.assertEqual(proc.returncode, expected, stdout + stderr)
        return stdout + stderr

    def command(self, *args, expected=0, **env):
        return self.result(self.ipc_launch(*args, **env), expected)

    @contextlib.contextmanager
    def listen(self, name):
        ready, release = self.home / name, self.home / (name + ".release")
        os.mkfifo(ready)
        os.mkfifo(release)
        read_fd = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
        try:
            yield read_fd, release
        finally:
            os.close(read_fd)
            ready.unlink()
            release.unlink()

    @contextlib.contextmanager
    def accept(self, server):
        read_fd, release = server
        self.assertTrue(select.select([read_fd], [], [], 5)[0], f"Missing barrier: {release.name}")
        pid = int(os.read(read_fd, 32))
        _, args = process_stamp(pid)
        self.assertIn(str(self.script), args)
        fd = os.pidfd_open(pid)
        self.handles.append(fd)
        try:
            yield pid, fd
        finally:
            with contextlib.suppress(OSError):
                out = os.open(release, os.O_WRONLY | os.O_NONBLOCK)
                try:
                    os.write(out, b"x")
                finally:
                    os.close(out)

    def assert_no_activation(self, token):
        activations = self.home / "activated"
        if activations.exists():
            self.assertNotIn(token, activations.read_text())
