"""Serialize GPS watchdog intent, activation, and recovery."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid


class LifecycleError(Exception):
    pass


def private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise LifecycleError(f"Unsafe watchdog runtime directory: {path}")
    return path


def session_anchor(uid):
    parent = Path("/tmp").lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or not parent.st_mode & stat.S_ISVTX:
        raise LifecycleError("Unsafe shared parent for GPS coordination")
    # Keep one location even if logind's runtime directory appears, changes,
    # or becomes inaccessible during the session.
    return Path(f"/tmp/gps-watchdog-{uid}")


def session_scope(signature, anchor):
    if signature in (".", "..") or "/" in signature:
        raise LifecycleError("Invalid Hyprland session signature")
    anchor.mkdir(mode=0o700, exist_ok=True)
    private_directory(anchor)
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    scope = anchor / ("watchdog-" + hashlib.sha256((boot + ":" + signature).encode()).hexdigest()[:24])
    scope.mkdir(mode=0o700, exist_ok=True)
    return private_directory(scope)


def graphical_scope():
    signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not signature:
        raise LifecycleError("HYPRLAND_INSTANCE_SIGNATURE is required to identify the GPS session")
    return session_scope(signature, session_anchor(os.getuid()))


def runtime_paths(*, require_session=True):
    uid = os.getuid()
    configured = os.environ.get("XDG_RUNTIME_DIR")
    standard = Path(f"/run/user/{uid}")
    signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    scope = graphical_scope() if signature or require_session else None
    if configured:
        root = Path(configured)
        if not root.is_absolute() or root.resolve(strict=True) != root:
            raise LifecycleError("XDG_RUNTIME_DIR must be absolute and contain no symlinks")
        root = private_directory(root)
    elif standard.exists():
        root = private_directory(standard)
    else:
        root = None

    # A second runtime directory for the same compositor must not create a
    # second authority. Modern Hyprland exposes its socket in this hierarchy.
    if signature:
        relative = Path("hypr") / signature / ".socket.sock"
        if root != standard and (standard / relative).is_socket():
            raise LifecycleError("XDG_RUNTIME_DIR conflicts with the compositor's standard runtime")
        socket = (root or Path(f"/tmp/gps-{uid}")) / relative
        info = socket.lstat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != uid or
                socket.resolve(strict=True) != socket):
            raise LifecycleError("Runtime directory does not own this Hyprland session")

    base = root / "gps" if root is not None else Path(f"/tmp/gps-{uid}")
    base.mkdir(mode=0o700, exist_ok=True)
    private_directory(base)
    if scope is None:
        scope = session_scope("non-graphical:" + os.environ.get("XDG_SESSION_ID", ""), base)
    if signature:
        # A compositor signature selects one lifecycle authority even if two
        # callers inherited different runtime directories. Pin the compositor
        # context separately from the coordination lock.
        binding = scope / "runtime"
        target = base.resolve()
        try:
            binding.symlink_to(target)
        except FileExistsError:
            if binding.readlink() != target:
                raise LifecycleError("Conflicting runtime directory for this watchdog session")
    return base, scope


def configured_mode(flag):
    try:
        if flag.is_file() and flag.read_text().strip().lower() in ("", "auto", "1", "true", "enabled"):
            return "auto"
    except (OSError, UnicodeError):
        pass
    return "observe"


def auto_flag():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "quickshell/gps-watchdog-auto"


def atomic_write(path, value):
    fd, name = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextlib.contextmanager
def lock_file(path, seconds):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                info.st_mode & 0o077 or info.st_nlink != 1):
            raise LifecycleError(f"Unsafe lock file: {path}")
        deadline = time.monotonic() + seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Lock busy: {path.name}")
                time.sleep(0.02)
        if not os.path.samestat(info, path.lstat()):
            raise LifecycleError(f"Lock file changed during acquisition: {path}")
        yield fd
    finally:
        os.close(fd)


def process_start(pid):
    fields = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
    return fields[19]


def process_stamp(pid):
    proc = Path("/proc") / str(pid)
    if proc.stat().st_uid != os.getuid():
        raise LifecycleError("Process has a different owner")
    start = process_start(pid)
    exe = (proc / "exe").stat()
    args = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    return [start, exe.st_dev, exe.st_ino], [os.fsdecode(arg) for arg in args]


def exited(fd, seconds=0):
    poller = select.poll()
    poller.register(fd, select.POLLIN)
    return bool(poller.poll(round(seconds * 1000)))


class Lifecycle:
    startup_timeout = 3.0
    stop_timeout = 3.0
    lock_timeout = 4.0

    def __init__(self, base, scope, script):
        self.base = Path(base)
        self.scope = Path(scope)
        self.script = Path(script).resolve()
        self.state_path = self.scope / "state.json"

    def locked(self, seconds=None):
        return lock_file(self.scope / "lifecycle.lock", self.lock_timeout if seconds is None else seconds)

    def startup_lock(self):
        return lock_file(self.scope / "startup.lock", 0)

    def read(self):
        try:
            return json.loads(self.state_path.read_text())
        except FileNotFoundError:
            return {"generation": 0, "phase": "idle"}
        except (ValueError, UnicodeError) as exc:
            raise LifecycleError("Unreadable watchdog state") from exc

    def write(self, state):
        atomic_write(self.state_path, json.dumps(state))

    def idle(self, state):
        idle = {"generation": state["generation"], "phase": "idle"}
        if "preference" in state:
            idle["preference"] = state["preference"]
        self.write(idle)

    def worker_args(self, token, interval):
        return [sys.executable, str(self.script), "--worker", token, "--interval", str(interval)]

    @contextlib.contextmanager
    def worker_handle(self, state):
        """Return a pinned, verified worker, None for a dead/reused PID."""
        fd = None
        try:
            try:
                fd = os.pidfd_open(state["pid"])
                if exited(fd):
                    yield None
                    return
                stamp, args = process_stamp(state["pid"])
            except (ProcessLookupError, FileNotFoundError):
                yield None
                return
            if stamp != state["stamp"]:
                yield None
                return
            interpreter = Path(sys.executable).stat()
            if stamp[1:] != [interpreter.st_dev, interpreter.st_ino]:
                raise LifecycleError("Watchdog record conflicts with process executable")
            signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
            if signature:
                marker = os.fsencode("HYPRLAND_INSTANCE_SIGNATURE=" + signature)
                environment = (Path("/proc") / str(state["pid"]) / "environ").read_bytes()
                if marker not in environment.split(b"\0"):
                    raise LifecycleError("Watchdog record conflicts with process session")
            if args[1:] != self.worker_args(state["token"], state["interval"])[1:]:
                raise LifecycleError("Watchdog record conflicts with process invocation")
            yield fd
        finally:
            if fd is not None:
                os.close(fd)

    def reconcile(self):
        state = self.read()
        if state["phase"] in ("active", "stopping"):
            with self.worker_handle(state) as fd:
                if fd is None:
                    self.idle(state)
                    return self.read()
        elif state["phase"] in ("pending", "ready", "offered") and time.monotonic() >= state["deadline"]:
            self.idle(state)
            return self.read()
        return state

    def _verify_legacy_stopped(self):
        # A pre-upgrade worker is outside this protocol. Never adopt or signal
        # it via its old numeric PID. Fail closed until that process has exited.
        legacy_lock = self.base / "watchdog-instance.lock"
        if legacy_lock.exists():
            with lock_file(legacy_lock, 0):
                pass
        try:
            pid = int((self.base / "watchdog.pid").read_text().strip())
            _, args = process_stamp(pid)
        except (FileNotFoundError, ProcessLookupError, ValueError):
            return
        if len(args) > 1 and Path(args[1]).name == "gps-watchdog":
            raise LifecycleError("Legacy watchdog still present")

    def _register(self, state, mode, interval):
        pending = {"generation": state["generation"], "phase": "pending",
                   "token": uuid.uuid4().hex, "mode": mode, "interval": interval,
                   "deadline": time.monotonic() + self.startup_timeout}
        if "preference" in state:
            pending["preference"] = state["preference"]
        self.write(pending)
        try:
            child = subprocess.Popen(self.worker_args(pending["token"], interval),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
            pending["pid"] = child.pid
            # Popen owns this unreaped child. Bind its birth time and the
            # expected interpreter now. The worker proves its actual exec
            # identity and exact argv before entering ready.
            interpreter = Path(sys.executable).stat()
            pending["stamp"] = [process_start(child.pid), interpreter.st_dev, interpreter.st_ino]
            self.write(pending)
        except (OSError, LifecycleError):
            # A child cannot publish without the second, PID-bound write.
            self.idle(pending)
            raise
        return pending, child

    def wait_start(self, pending, child):
        while True:
            state = self.read()
            if state.get("token") != pending["token"] or state["phase"] == "stopping":
                raise LifecycleError("Watchdog start was cancelled or superseded")
            if (state["phase"] in ("ready", "active") or child.poll() is not None or
                    time.monotonic() >= pending["deadline"]):
                with self.locked():
                    state = self.read()
                    if (state.get("token") != pending["token"] or
                            state["generation"] != pending["generation"] or state["phase"] == "stopping"):
                        raise LifecycleError("Watchdog start was cancelled or superseded")
                    if state["phase"] == "active":
                        with self.worker_handle(state) as fd:
                            if fd is not None and not exited(fd):
                                return state
                    if state["phase"] == "ready" and time.monotonic() < state["deadline"]:
                        with self.worker_handle(state) as fd:
                            if fd is not None:
                                # This write is only an offer. Its validity is
                                # checked by the worker under the same lock.
                                state["phase"] = "offered"
                                self.write(state)
                                continue
                    self.idle(state)
                    raise LifecycleError("Watchdog did not publish a live instance")
            time.sleep(0.02)

    def start(self, flag, mode=None, interval=3.0, generation=None, validate=None):
        if generation is None:
            generation = self.read()["generation"]
        with self.locked():
            state = self.reconcile()
            if state["generation"] != generation:
                raise LifecycleError("Watchdog start was cancelled or superseded")
            if state["phase"] != "idle":
                if validate is not None and state["phase"] in ("active", "pending", "ready", "offered"):
                    return None
                raise LifecycleError(f"Watchdog is {state['phase']}")
            self._verify_legacy_stopped()
            if validate is not None and not validate():
                raise LifecycleError("QuickShell processes disappeared before launch")
            pending, child = self._register(state, mode or state.get("preference") or configured_mode(flag), interval)
        return self.wait_start(pending, child)

    def activate(self, token):
        if not hasattr(signal, "pidfd_send_signal"):
            raise LifecycleError("Kernel-backed watchdog signaling is unavailable")
        with self.locked(self.startup_timeout):
            state = self.read()
            if (state["phase"] != "pending" or state["token"] != token or
                    state.get("pid") != os.getpid() or time.monotonic() >= state["deadline"]):
                return None
            with self.worker_handle(state) as fd:
                if fd is None:
                    return None
            state["phase"] = "ready"
            self.write(state)
        # Only the worker can accept the offer. It cannot grant authority to
        # another process, and stop cannot advance the fence during acceptance.
        while True:
            current = self.read()
            if current.get("token") != token or time.monotonic() >= state["deadline"]:
                return None
            if current["phase"] == "offered":
                try:
                    with self.locked(0):
                        offer = self.read()
                        if (offer["phase"] != "offered" or offer.get("token") != token or
                                offer["generation"] != state["generation"] or offer["pid"] != os.getpid()):
                            return None
                        # The deadline sample is the acceptance point. The lock
                        # protects it through publication, and this worker
                        # cannot monitor or recover until publication finishes.
                        if time.monotonic() >= offer["deadline"]:
                            return None
                        offer["phase"] = "active"
                        self.write(offer)
                        return offer
                except TimeoutError:
                    pass
            time.sleep(0.02)

    def _stop(self, state):
        if state["phase"] == "idle":
            self._verify_legacy_stopped()
        state["generation"] += 1
        if state["phase"] in ("active", "stopping"):
            state["phase"] = "stopping"
            self.write(state)
            with self.worker_handle(state) as fd:
                if fd is not None:
                    try:
                        signal.pidfd_send_signal(fd, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    if not exited(fd, self.stop_timeout):
                        raise LifecycleError("Watchdog stop timed out; exit is unconfirmed")
        self.idle(state)
        return self.read()

    def stop(self):
        with self.locked():
            return self._stop(self.reconcile())

    def switch(self, flag, mode):
        with self.locked():
            state = self.reconcile()
            replace = state["phase"] != "idle"
            state = self._stop(state)
            if mode == "auto":
                flag.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(flag, "auto\n")
            else:
                flag.unlink(missing_ok=True)
            state["preference"] = mode
            self.write(state)
            if not replace:
                return state
            pending, child = self._register(state, mode, 3.0)
        return self.wait_start(pending, child)

    def authorized(self, token):
        state = self.read()
        return state["phase"] == "active" and state["token"] == token

    def recover(self, token, validate, spawn):
        try:
            with self.locked(0), self.startup_lock():
                state = self.read()
                if (state["phase"] == "active" and state["token"] == token and
                        state["mode"] == "auto" and validate()):
                    return spawn()
        except TimeoutError:
            pass
        return None


def process_matches(pid, executable, config, proc=Path('/proc'), uid=None):
    """Validate owner, executable and exact -p/--path argument for a live PID."""
    uid = os.getuid() if uid is None else uid
    p = proc / str(pid)
    try:
        if p.stat().st_uid != uid or not os.path.samefile(p / 'exe', executable):
            return False
        args = (p / 'cmdline').read_bytes().split(b'\0')
        args = [os.fsdecode(x) for x in args if x]
        signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        if signature:
            marker = os.fsencode("HYPRLAND_INSTANCE_SIGNATURE=" + signature)
            if marker not in (p / 'environ').read_bytes().split(b'\0'):
                return False
        selected = None
        options = iter(args[1:])
        for arg in options:
            if arg in ("-p", "--path"):
                if selected is not None:
                    return False
                selected = next(options, "")
            elif arg.startswith("--path="):
                if selected is not None:
                    return False
                selected = arg.removeprefix("--path=")
            elif arg not in ("--no-duplicate", "--daemonize", "-d"):
                # A QuickShell IPC client can use the same binary and path.
                return False
        return bool(selected) and (p / "cwd" / selected).resolve() == config.resolve()
    except (OSError, ValueError, RuntimeError):
        pass
    return False


def find_process(executable, config, proc=Path('/proc')):
    try:
        for entry in proc.iterdir():
            if entry.name.isdecimal() and process_matches(entry.name, executable, config, proc):
                return int(entry.name)
    except OSError:
        pass
    return None


def startup_command(action, args):
    """Share the startup flock with recovery and keep it owned by the Fish process."""
    try:
        lifecycle = Lifecycle(Path(), graphical_scope(), __file__)
        with lifecycle.startup_lock() as fd:
            if action == "probe":
                return 0
            env = os.environ.copy()
            try:
                generation = lifecycle.read()["generation"]
            except (LifecycleError, OSError, KeyError) as exc:
                print(f"GPS startup: watchdog gate unavailable: {exc}", file=sys.stderr)
                generation = ""
            env["_GPS_STARTUP_GENERATION"] = str(generation)
            # Fish owns fd 9 until exit, including if the original launcher
            # dies. The source redirection closes it for commands in the body.
            if fd == 9:
                os.set_inheritable(fd, True)
            else:
                os.dup2(fd, 9, inheritable=True)
            os.execvpe("fish", ["fish", "--no-config", "-c",
                                'source "$argv[1]" $argv[2..] 9>&-', *args], env)
    except TimeoutError:
        if action == "probe":
            return 75
        print("GPS startup: another startup pass is in progress. Skipping duplicate.", file=sys.stderr)
        return 0
    except (LifecycleError, OSError) as exc:
        print(f"GPS startup: cannot establish a safe startup lock: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["probe"] and len(sys.argv) == 2:
        sys.exit(startup_command("probe", []))
    if sys.argv[1:2] != ["startup"] or len(sys.argv) < 3:
        sys.exit("Usage: gps_watchdog_lifecycle.py probe | startup SCRIPT [ARG ...]")
    sys.exit(startup_command(sys.argv[1], sys.argv[2:]))
