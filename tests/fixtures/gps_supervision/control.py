"""Fixture-only admission and stop fencing. systemd owns all process state."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import sys
import time
import uuid

RUNTIME = Path("/run/user/4242")
# Only the graphical initramfs has this root-owned module beside the controller.
if Path(__file__).with_name("uwsm_context.py").is_file():
    import uwsm_context
else:
    uwsm_context = None

MAIN_PROFILE = uwsm_context is not None and Path("/fixture/main/profile").is_file()
ISLAND_PROFILE = MAIN_PROFILE and Path("/fixture/island/launch.py").is_file()
CLIPBOARD_PROFILE = ISLAND_PROFILE and Path("/fixture/clipboard/launch.py").is_file()

COMPOSITOR = ("wayland-wm@hyprland.desktop.service" if uwsm_context
              else "gps-probe-compositor@a.service")
UNITS = ("gps-probe-session@*.service", "gps-probe-role@*.service")
ENV = {"PATH": "/usr/bin", "HOME": "/fixture-home", "XDG_RUNTIME_DIR": str(RUNTIME)}
RELAY_COMMAND_TIMEOUT = 50 if MAIN_PROFILE else 22


class Refused(Exception):
    """An explicit outcome, including unverifiable manager state."""


def fixture_only():
    if (os.geteuid() != 4242
            or "gps_supervision_fixture=1" not in Path("/proc/cmdline").read_text().split()):
        raise Refused("outside-fixture")
    for path, uid in ((Path("/run"), 0), (RUNTIME.parent, 0), (RUNTIME, 4242)):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
            raise Refused("unsafe-runtime")
    if stat.S_IMODE(RUNTIME.lstat().st_mode) != 0o700:
        raise Refused("unsafe-runtime")


def is_main_unit(unit):
    if CLIPBOARD_PROFILE:
        roles = "session|main|island|clipboard-text"
    elif ISLAND_PROFILE:
        roles = "session|main|island"
    else:
        roles = "session|main"
    return re.fullmatch(rf"gps-(?:{roles})@[0-9a-f]{{32}}\.service", unit) is not None


def session_unit(ticket):
    prefix = "gps-session" if MAIN_PROFILE else "gps-probe-session"
    return f"{prefix}@{ticket}.service"


def role_unit(ticket):
    prefix = "gps-main" if MAIN_PROFILE else "gps-probe-role"
    return f"{prefix}@{ticket}.service"


def cgroup(pid="self"):
    data = Path(f"/proc/{pid}/cgroup").read_text().strip()
    if not data.startswith("0::/") or "\n" in data or ".." in Path(data[3:]).parts:
        raise Refused("unknown")
    return data[3:]


def private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 4242 or stat.S_IMODE(info.st_mode) != 0o700:
        raise Refused("unsafe-runtime")


class Manager:
    def __init__(self, timing=None):
        fixture_only()
        self.timing = timing

    def _run(self, *argv, timeout=12):
        started = time.monotonic_ns() if self.timing is not None else None
        result = subprocess.run(
            ["/usr/bin/systemctl", "--user", "--no-pager", *argv],
            env=ENV, text=True, capture_output=True, timeout=timeout,
        )

        if self.timing is not None:
            command = next(arg for arg in argv if not arg.startswith("--"))
            self.timing["manager_calls"].append([command, started, time.monotonic_ns()])
        return result

    def call(self, *argv, timeout=12):
        result = self._run(*argv, timeout=timeout)
        if result.returncode:
            raise Refused(result.stderr.strip() or "manager command failed")
        return result.stdout

    def try_call(self, *argv):
        return self._run(*argv).returncode == 0

    def start_job(self, unit):
        import dbus
        started = time.monotonic_ns() if self.timing is not None else None
        bus = dbus.bus.BusConnection(f"unix:path={RUNTIME}/bus")
        try:
            systemd = bus.get_object("org.freedesktop.systemd1", "/org/freedesktop/systemd1", introspect=False)
            manager = dbus.Interface(systemd, "org.freedesktop.systemd1.Manager")
            job_path = str(manager.StartUnit(unit, "fail", timeout=12))
        except dbus.DBusException as exc:
            raise Refused(exc.get_dbus_message() or str(exc)) from exc
        finally:
            bus.close()
            if self.timing is not None:
                self.timing["manager_calls"].append(["start", started, time.monotonic_ns()])
        tail = job_path.rsplit("/", 1)[-1]
        if not tail.isdigit():
            raise Refused(f"unexpected systemd job path: {job_path}")
        return int(tail)

    def properties(self, unit, *fields, timeout=12):
        output = self.call("show", "--all", *(f"--property={key}" for key in fields),
                           "--", unit, timeout=timeout)
        values = dict(line.split("=", 1) for line in output.splitlines())
        if values.keys() != set(fields):
            raise Refused("unknown")
        return values

    def jobs(self):
        patterns = () if MAIN_PROFILE else UNITS
        lines = self.call("--plain", "--full", "--no-legend", "list-jobs", *patterns)
        jobs = {}
        for line in lines.splitlines():
            if not line.strip():
                continue
            fields = line.split()
            if len(fields) < 4 or not fields[0].isdigit():
                raise Refused("unknown job listing")
            if not MAIN_PROFILE or is_main_unit(fields[1]):
                jobs[fields[1]] = fields[0]
        return jobs

    def drained(self):
        patterns = () if MAIN_PROFILE else UNITS
        states = self.call("--plain", "--no-legend", "--state=active,activating,"
                           "deactivating,reloading,refreshing,maintenance", "list-units", *patterns)
        active = any(is_main_unit(line.split()[0]) for line in states.splitlines()
                     if line.strip()) if MAIN_PROFILE else bool(states.strip())
        if active or self.jobs():
            return False
        base = self.properties("-.slice", "ControlGroup")["ControlGroup"]
        if not base or Path(base).parts[:2] != ("/", "user.slice") or ".." in Path(base).parts:
            raise Refused("unknown")
        parent = Path("/sys/fs/cgroup") / base.lstrip("/")
        if not (parent / "cgroup.events").is_file():
            raise Refused("unknown")
        target = parent / ("session.slice/session-gpsmain.slice" if MAIN_PROFILE else "gpsprobe.slice")
        return not self.populated(target)

    @staticmethod
    def populated(target):
        try:
            flags = dict(line.split() for line in (target / "cgroup.events").read_text().splitlines())
        except FileNotFoundError:
            if target.exists():
                raise Refused("unknown")
            return False
        if flags.get("populated") not in ("0", "1"):
            raise Refused("unknown")
        return flags["populated"] == "1"

    def main_drained(self, ticket, group):
        return self.component_drained(role_unit(ticket), group)

    def component_drained(self, unit, group):
        props = self.properties(unit, "ActiveState", "MainPID", "ControlGroup")
        if (props["ActiveState"] not in ("inactive", "failed") or props["MainPID"] != "0"
                or unit in self.jobs()):
            return False
        base = self.properties("-.slice", "ControlGroup")["ControlGroup"]
        expected = f"{base}/session.slice/session-gpsmain.slice/{unit}"
        if not base.startswith("/user.slice/") or ".." in Path(base).parts:
            raise Refused("unknown cgroup root")
        if any(value and value != expected for value in (group, props["ControlGroup"])):
            raise Refused("unexpected component cgroup")
        return not self.populated(Path("/sys/fs/cgroup") / expected.lstrip("/"))

    def wait_drained(self):
        deadline = time.monotonic() + 8
        while not self.drained():
            if time.monotonic() >= deadline:
                raise Refused("unknown")


def compositor(manager):
    props = manager.properties(COMPOSITOR, "ActiveState", "MainPID", "InvocationID",
                               "ControlGroup")
    if uwsm_context and props["ActiveState"] == "deactivating":
        raise Refused("compositor-deactivating")
    if props["ActiveState"] in ("failed", "inactive", "deactivating"):
        return None
    pid = int(props["MainPID"])
    group = props["ControlGroup"]
    invocation = props["InvocationID"]
    if (props["ActiveState"] != "active" or pid <= 1 or not group
            or not re.fullmatch("[0-9a-f]{32}", invocation)):
        raise Refused("unknown")
    try:
        process = Path(f"/proc/{pid}")
        if process.stat().st_uid != 4242 or cgroup(pid) != group:
            raise Refused("unknown")
        if uwsm_context and not uwsm_context.is_compositor(process):
            raise Refused("unknown compositor executable")
        started = int((process / "stat").read_text().rsplit(")", 1)[1].split()[19])
    except FileNotFoundError:
        # A disappearing process while systemd still claims it is ambiguous.
        raise Refused("unknown") from None
    return {"pid": pid, "group": group, "invocation": invocation, "started": started}


def endpoints(owner, recorded=None):
    if uwsm_context:
        try:
            return uwsm_context.endpoints(RUNTIME, owner["pid"], recorded)
        except uwsm_context.EndpointError as exc:
            raise Refused(str(exc)) from None
    verified = []
    directory = RUNTIME / "probe-a"
    try:
        private_directory(directory)
    except FileNotFoundError:
        raise Refused("socket-missing") from None
    for name in ("wayland", "hypr"):
        path = directory / name
        try:
            before = path.lstat()
            if not stat.S_ISSOCK(before.st_mode) or before.st_uid != 4242:
                raise Refused("unknown")
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(1)
                client.connect(str(path))
                creds = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                pid, uid, _ = struct.unpack("3i", creds)
                after = path.lstat()
            if (pid, uid) != (owner["pid"], 4242) or not os.path.samestat(before, after):
                raise Refused("unknown")
        except (FileNotFoundError, ConnectionRefusedError):
            raise Refused("socket-missing") from None
        verified.append([before.st_dev, before.st_ino])
    return verified


class Slot:
    def __init__(self, *, create=False):
        self.create = create

    def __enter__(self):
        path = RUNTIME / "gps-probe-slot"
        if self.create:
            path.mkdir(mode=0o700, exist_ok=True)
        self.fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(self.fd)
        if info.st_uid != 4242 or stat.S_IMODE(info.st_mode) != 0o700:
            os.close(self.fd)
            raise Refused("unsafe-runtime")
        self.path = path
        return self

    def __exit__(self, *_):
        os.close(self.fd)

    def _file(self, name, flags):
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self.fd)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 4242
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            os.close(fd)
            raise Refused("unsafe-runtime")
        return fd

    @contextmanager
    def transaction(self):
        fd = self._file("control.lock", os.O_CREAT | os.O_RDWR)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("busy") from None
            entry = os.stat("control.lock", dir_fd=self.fd, follow_symlinks=False)
            if (not os.path.samestat(entry, os.fstat(fd))
                    or not os.path.samestat(self.path.lstat(), os.fstat(self.fd))):
                raise Refused("unsafe-runtime")
            yield
        finally:
            os.close(fd)

    def read_record(self, name):
        try:
            fd = self._file(name, os.O_RDONLY)
        except FileNotFoundError:
            return None
        with os.fdopen(fd) as source:
            return json.loads(source.read(8193))

    def load(self):
        state = self.read_record("owner.json")
        if state is not None and (state["phase"] not in ("idle", "open", "closing")
                                  or not re.fullmatch("[0-9a-f]{32}", state["ticket"])):
            raise Refused("unknown")
        return state

    def save(self, state):
        self.save_record("owner.json", state)

    def save_record(self, name, state):
        temp = uuid.uuid4().hex
        with os.fdopen(self._file(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "w") as output:
            json.dump(state, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        os.fsync(self.fd)


def verify_dispatch(ticket, unit, *, pid=None, invocation=None):
    """Validate one native invocation. Never acquire the control flock here."""
    manager = Manager()
    with Slot() as slot:
        state = slot.load()
        if state is None or state["phase"] != "open" or state["ticket"] != ticket:
            raise Refused("stale")
        native = manager.properties(unit, "MainPID", "ControlGroup", "InvocationID")
        pid = os.getpid() if pid is None else pid
        invocation = os.environ.get("INVOCATION_ID") if invocation is None else invocation
        if (native["MainPID"] != str(pid) or native["ControlGroup"] != cgroup(pid)
                or native["InvocationID"] != invocation):
            raise Refused("unmanaged-dispatch")
        owner = compositor(manager)
        if (owner is None or owner != state["owner"] or endpoints(owner, state["sockets"]) != state["sockets"]
                or compositor(manager) != owner or slot.load() != state):
            raise Refused("unavailable")
        return state


def reply(result, **details):
    return {"result": result, **details}


def interrupt(fault, stage):
    if fault == stage:
        os._exit(40)


def status(slot, manager):
    state = slot.load()
    if state is None:
        if not manager.drained():
            return reply("unknown")
        return reply("status", phase="idle", compositor="unowned")
    unit = session_unit(state["ticket"])
    native = manager.properties(unit, "ActiveState", "InvocationID")
    job = manager.jobs().get(unit)
    condition = "unowned" if state["owner"] is None else "terminated"
    try:
        owner = compositor(manager)
    except Refused as exc:
        if str(exc) != "compositor-deactivating":
            raise
        owner = None
        if state["owner"] is not None:
            condition = "deactivating"
    if owner is not None and owner == state["owner"]:
        try:
            condition = "live" if endpoints(owner, state["sockets"]) == state["sockets"] else "socket-replaced"
        except Refused as exc:
            condition = str(exc)
    phase = state["phase"]
    drained = manager.drained()
    if uwsm_context and state["owner"] is not None and condition == "terminated" and drained:
        phase = "revoked"
    elif phase == "open" and native["ActiveState"] == "inactive" and job is None:
        phase = "unknown"
    details = {}
    if MAIN_PROFILE:
        unit = role_unit(state["ticket"])
        details["main"] = manager.properties(unit, "ActiveState", "Result", "MainPID")
        details["main_job"] = manager.jobs().get(unit)
    if CLIPBOARD_PROFILE:
        from clipboard_control import clipboard_unit
        cunit = clipboard_unit(state["ticket"])
        details["clipboard_text"] = manager.properties(cunit, "ActiveState", "Result", "MainPID")
        details["clipboard_text_job"] = manager.jobs().get(cunit)
    return reply("status", phase=phase, ticket=state["ticket"], compositor=condition,
                 anchor=native, job=job, drained=drained, **details)


def handle(action, ticket, fault, timing=None):
    manager = Manager(timing) if timing is not None else Manager()
    if action == "status":
        try:
            with Slot() as slot:
                return status(slot, manager)
        except FileNotFoundError:
            return reply("status", phase="idle", compositor="unowned") if manager.drained() else reply("unknown")

    origin = cgroup()
    # An operator uses the guest driver unit only to drain a dead owner.
    operator = action == "stop" and origin == "/system.slice/gps-test.service"
    owner = compositor(manager)
    if not operator and (owner is None or owner["group"] != origin):
        return reply("wrong-owner")
    automatic = action == "auto-prepare"
    if automatic and owner["invocation"] != fault:
        return reply("stale")
    preparing = action == "prepare" or automatic
    with Slot(create=preparing) as slot:
        with slot.transaction():
            if compositor(manager) != owner:
                return reply("unknown")
            state = slot.load()
            # An automatic offer can only initialize a clean guest slot.
            # The rotated idle record after stop is a tombstone: a delayed
            # startup hook cannot treat it as another automatic opportunity.
            if automatic and state is not None:
                return reply("auto-suppressed")
            if action == "stop":
                if state is None or state["ticket"] != ticket:
                    return reply("stale")
                if (operator and state["owner"] == owner) or (not operator and state["owner"] != owner):
                    return reply("wrong-owner")
                slot.save({**state, "phase": "closing"})
                if ISLAND_PROFILE:
                    from island_control import notification_drained, revoke
                    island = revoke(slot, ticket)
                clipboard_error = None
                if CLIPBOARD_PROFILE:
                    from clipboard_control import clipboard_unit, revoke as revoke_clipboard
                    try:
                        revoke_clipboard(slot, ticket)
                    except (Refused, OSError, ValueError, KeyError, TypeError) as exc:
                        clipboard_error = str(exc)
                interrupt(fault, "before-stop")
                manager.call("--job-mode=replace-irreversibly", "stop", session_unit(ticket))
                if CLIPBOARD_PROFILE:
                    try:
                        if not manager.component_drained(clipboard_unit(ticket), None):
                            manager.call("--job-mode=replace-irreversibly", "stop", clipboard_unit(ticket))
                    except (Refused, OSError, subprocess.SubprocessError) as exc:
                        if clipboard_error is None:
                            clipboard_error = str(exc)
                interrupt(fault, "after-stop")
                if not manager.drained() or ISLAND_PROFILE and not notification_drained(slot, island):
                    return reply("unknown")
                if clipboard_error is not None:
                    return reply("unknown", detail=f"clipboard-bookkeeping: {clipboard_error}")
                slot.save({"phase": "idle", "ticket": uuid.uuid4().hex,
                           "owner": None, "sockets": None})
                return reply("stopped")
            if action == "restart":
                return reply("use-stop-then-prepare")
            try:
                sockets = endpoints(owner)
            except Refused as exc:
                if str(exc) == "socket-missing":
                    return reply("unavailable")
                raise
            if compositor(manager) != owner:
                return reply("unknown")
            if timing is not None:
                timing["owner_endpoints_validated_ns"] = time.monotonic_ns()
            if preparing:
                if state is not None and state["owner"] == owner and state["sockets"] == sockets:
                    return reply("busy") if state["phase"] == "closing" else reply("prepared", ticket=state["ticket"])
                if state is not None and state["phase"] != "idle" and state["owner"] == owner:
                    return reply("busy")
                if not manager.drained() or (automatic and compositor(manager) != owner):
                    return reply("unknown")
                if ISLAND_PROFILE and state is not None:
                    from island_control import lease, notification_drained
                    if not notification_drained(slot, lease(slot, state["ticket"])):
                        return reply("unknown")
                ticket = uuid.uuid4().hex
                slot.save({"phase": "idle", "ticket": ticket, "owner": owner, "sockets": sockets})
                if timing is not None:
                    timing["ticket_prepared_ns"] = time.monotonic_ns()
                return reply("prepared", ticket=ticket)
            if (state is None or state["ticket"] != ticket or state["phase"] == "closing"
                    or state["owner"] != owner or state["sockets"] != sockets):
                return reply("stale")
            if ISLAND_PROFILE and action in ("prepare-island", "start-island", "stop-island", "island-ipc"):
                from island_control import lifecycle
                return lifecycle(slot, manager, state, action, fault)
            if CLIPBOARD_PROFILE and action in ("prepare-clipboard-text", "start-clipboard-text", "stop-clipboard-text"):
                from clipboard_control import lifecycle as clipboard_lifecycle
                return clipboard_lifecycle(slot, manager, state, action, fault)
            if MAIN_PROFILE and action in ("stop-main", "start-main"):
                return main_lifecycle(slot, manager, state, action)
            if state["phase"] == "open":
                active = manager.properties(session_unit(ticket), "ActiveState")["ActiveState"]
                if active in ("active", "activating") or session_unit(ticket) in manager.jobs():
                    return reply("already")
                return reply("unknown")
            if not manager.drained():
                return reply("unknown")
            state = {**state, "phase": "open"}
            if MAIN_PROFILE:
                state.update(main_pending=uuid.uuid4().hex, main_permit=None)
            slot.save(state)
            interrupt(fault, "before-submit")
            if MAIN_PROFILE:
                submit_main(slot, manager, state, session_unit(ticket))
            else:
                manager.call("--no-block", "--job-mode=fail", "start", session_unit(ticket))
            interrupt(fault, "after-submit")
            return reply("submitted")


def submit_main(slot, manager, state, unit):
    timing = getattr(manager, "timing", None)
    if timing is not None:
        timing["permit_prepared_ns"] = time.monotonic_ns()
        timing["start_submit_ns"] = time.monotonic_ns()
    try:
        manager.call("--no-block", "--job-mode=fail", "start", unit)
    except (OSError, Refused, subprocess.SubprocessError):
        # Submission can fail after the manager accepted a job. Revocation
        # prevents an unclaimed, delayed job from dispatching this permit.
        slot.save({**state, "main_pending": None, "main_permit": None})
        raise
    if timing is not None:
        timing["start_accepted_observed_ns"] = time.monotonic_ns()
    slot.save({**state, "main_pending": None, "main_permit": state["main_pending"]})
    if timing is not None:
        timing["permit_committed_ns"] = time.monotonic_ns()


def main_lifecycle(slot, manager, state, action):
    ticket = state["ticket"]
    if state["phase"] != "open" or manager.properties(
            session_unit(ticket), "ActiveState")["ActiveState"] != "active":
        return reply("stale")
    unit = role_unit(ticket)
    if action == "stop-main":
        group = manager.properties(unit, "ControlGroup")["ControlGroup"]
        slot.save({**state, "main_pending": None, "main_permit": None})
        manager.call("--job-mode=replace-irreversibly", "stop", unit)
        return reply("main-stopped" if manager.main_drained(ticket, group) else "unknown")
    if (state.get("main_permit") is not None or state.get("main_pending") is not None
            or not manager.main_drained(ticket, None)):
        return reply("stop-main-first")
    state = {**state, "main_pending": uuid.uuid4().hex, "main_permit": None}
    slot.save(state)
    submit_main(slot, manager, state, unit)
    return reply("submitted")


def main():
    action, ticket, fault = json.loads(sys.argv[1])
    actions = ("auto-prepare", "prepare", "start", "stop", "restart", "status")
    if MAIN_PROFILE:
        actions += ("stop-main", "start-main")
    if ISLAND_PROFILE:
        from island_control import token
        actions += ("prepare-island", "start-island", "stop-island", "island-ipc")
        if action == "island-ipc" and (not isinstance(fault, list) or len(fault) != 2
                                      or not token(fault[0]) or not isinstance(fault[1], str)):
            return reply("invalid")
    if CLIPBOARD_PROFILE:
        actions += ("prepare-clipboard-text", "start-clipboard-text", "stop-clipboard-text")
    if action not in actions:
        return reply("invalid")
    if ticket is not None and (not isinstance(ticket, str)
                               or not re.fullmatch("[0-9a-f]{32}", ticket)):
        return reply("invalid")
    if action == "auto-prepare" and (ticket is not None or not isinstance(fault, str)
                                     or not re.fullmatch("[0-9a-f]{32}", fault)):
        return reply("invalid")
    try:
        if MAIN_PROFILE and action in ("prepare", "auto-prepare", "start", "start-main", "stop-main",
                                       "prepare-island", "start-island", "stop-island", "island-ipc",
                                       "prepare-clipboard-text", "start-clipboard-text", "stop-clipboard-text"):
            timing = {"controller_received_ns": time.monotonic_ns(), "manager_calls": []}
            result = handle(action, ticket, fault, timing)
            timing["controller_reply_ns"] = time.monotonic_ns()
            return {**result, "timing": timing}
        return handle(action, ticket, fault)
    except Refused as exc:
        if str(exc) in ("busy", "outside-fixture", "unsafe-runtime"):
            return reply(str(exc))
        return reply("unknown", detail=str(exc))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return reply("unknown", detail=str(exc))


if __name__ == "__main__":
    sys.modules["control"] = sys.modules[__name__]
    print(json.dumps(main()))
