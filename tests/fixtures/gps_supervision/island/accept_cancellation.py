"""Exercise cancellation on the admitted guest service with kernel and bus evidence."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
from threading import Barrier

import dbus

from accept import eventually, owner_request
from accept_main import log
from control import Slot, cgroup, fixture_only
from island_barrier import path
from island_control import BINARY, NAME, bus_daemon, island_unit, lease, name_owner, native_identity

PACKAGE = BINARY.with_suffix(".json")


def prepare(ticket, stage=None):
    return owner_request("prepare-island", "island-prepared", ticket, stage)["permit"]


def start(ticket, permit):
    return owner_request("start-island", "submitted", ticket, permit)


def wait_gate(stage, permit):
    ready = path(stage, permit).with_suffix(".ready")
    return eventually(lambda: json.loads(ready.read_text()) if ready.is_file() else None, 105)


def release_gate(stage, permit):
    with os.fdopen(os.open(path(stage, permit), os.O_WRONLY | os.O_NONBLOCK), "wb") as release:
        release.write(b"+")


def stop(ticket):
    assert owner_request("stop-island", "island-stopped", ticket)["result"] == "island-stopped"


def queue(daemon):
    try:
        return list(map(str, daemon.ListQueuedOwners(NAME, timeout=3)))
    except dbus.DBusException as error:
        if error.get_dbus_name() != "org.freedesktop.DBus.Error.NameHasNoOwner":
            raise
        return []


def final(manager, ticket, daemon, *, owner=None, pid=None, group=None, old_unique=None):
    unit = island_unit(ticket)
    assert unit not in manager.jobs()
    assert manager.component_drained(unit, group)
    assert name_owner(daemon) == owner
    assert queue(daemon) == ([owner] if owner else [])
    if pid:
        assert not Path(f"/proc/{pid}").exists()
        for name in daemon.ListNames(timeout=3):
            if str(name).startswith(":"):
                try:
                    assert int(daemon.GetConnectionUnixProcessID(name, timeout=3)) != pid
                except dbus.DBusException as error:
                    if error.get_dbus_name() != "org.freedesktop.DBus.Error.NameHasNoOwner":
                        raise
    if old_unique:
        assert old_unique not in daemon.ListNames(timeout=3)
    return manager.properties(unit, "ActiveState", "Result", "MainPID", "InvocationID", "ControlGroup")


def kill_verified(pid, verify):
    fixture_only()
    fd = os.pidfd_open(pid)
    try:
        assert verify()
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)


def pending_exec(manager, ticket, gate):
    unit = island_unit(ticket)
    native = manager.properties(unit, "MainPID", "ControlPID", "ControlGroup", "InvocationID", "SubState")
    listing = manager.call("--plain", "--full", "--no-legend", "list-jobs")
    matching = [line.split()[:4] for line in listing.splitlines() if unit in line.split()[1:2]]
    assert len(matching) == 1
    number, _, kind, state = matching[0]
    job = {"id": number, "type": kind, "state": state}
    assert number.isdigit() and kind == "start" and state == "running"
    assert native["SubState"] == "start-pre" and native["MainPID"] == "0"
    assert native["ControlPID"] == str(gate["pid"]) and native["InvocationID"] == gate["invocation"]
    assert cgroup(gate["pid"]) == native["ControlGroup"]
    assert manager.populated(Path("/sys/fs/cgroup") / native["ControlGroup"].lstrip("/"))
    return native, job


def proc_argv(pid):
    return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1]


def verify_controller(pid, ticket, hook, request):
    args = proc_argv(pid)
    with Slot() as slot:
        state = slot.load()
    return (state["ticket"] == ticket and state["owner"]["group"] == hook["group"]
            and cgroup(pid) == cgroup(hook["pid"]) == hook["group"]
            and len(args) == 3 and args[1] == b"/fixture/control.py"
            and json.loads(args[2]) == request)


def exercise(manager, ticket, hook):
    fixture_only()
    bus, daemon = bus_daemon()
    try:
        delayed = prepare(ticket)
        assert island_unit(ticket) not in manager.jobs()
        assert manager.component_drained(island_unit(ticket), None)
        stop(ticket)
        final(manager, ticket, daemon)
        newer = prepare(ticket, "before-exec")
        assert newer != delayed
        owner_request("start-island", "stale-island", ticket, delayed)
        simultaneous = Barrier(2)
        def submit():
            simultaneous.wait(timeout=5)
            return owner_request("start-island", ("submitted", "busy", "stale-island"), ticket, newer)["result"]
        with ThreadPoolExecutor(2) as pool:
            requests = [pool.submit(submit), pool.submit(submit)]
            results = sorted(request.result() for request in requests)
        assert results in (["busy", "submitted"], ["stale-island", "submitted"])
        gate = wait_gate("before-exec", newer)
        native, job = pending_exec(manager, ticket, gate)
        stop(ticket)
        result = final(manager, ticket, daemon, pid=gate["pid"], group=native["ControlGroup"])
        log("GPS_ISLAND_RACE", cases=["stop-before-submit", "old-permit", "concurrent-starts", "stop-before-exec"],
            concurrent=results, job=job, before=native, after=result)

        crashed = prepare(ticket, "before-exec")
        start(ticket, crashed)
        gate = wait_gate("before-exec", crashed)
        native, job = pending_exec(manager, ticket, gate)
        kill_verified(gate["pid"], lambda: pending_exec(manager, ticket, gate) == (native, job)
                      and proc_argv(gate["pid"])[1:] == [b"/fixture/island/launch.py", b"pre", ticket.encode()])
        eventually(lambda: manager.component_drained(island_unit(ticket), native["ControlGroup"]), 25)
        failed = final(manager, ticket, daemon, pid=gate["pid"], group=native["ControlGroup"])
        assert failed["Result"] == "signal", failed
        stop(ticket)
        log("GPS_ISLAND_RACE", cases=["service-terminated-before-job-completion"], job=job,
            before=native, after=failed)

        blocked = prepare(ticket, "hold-qml")
        start(ticket, blocked)
        gate = wait_gate("hold-qml", blocked)
        island = native_identity(manager, ticket)
        assert island and gate["invocation"] == island["invocation"]
        assert cgroup(gate["pid"]) == island["cgroup"]
        with ThreadPoolExecutor(1) as pool:
            interrupted = pool.submit(owner_request, "stop-island", "controller-exited", ticket, "before-stop")
            controller = wait_gate("before-stop", blocked)["pid"]
            with Slot() as slot:
                assert lease(slot, ticket)["phase"] == "revoked"
            assert native_identity(manager, ticket) == island
            kill_verified(controller, lambda: verify_controller(
                controller, ticket, hook, ["stop-island", ticket, "before-stop"]))
            assert interrupted.result()["code"] == -signal.SIGKILL
        owner_request("island-ipc", "stale-island", ticket, [island["invocation"], "pin"])
        stop(ticket)
        after = final(manager, ticket, daemon, pid=island["pid"], group=island["cgroup"])
        assert not Path(f'/proc/{gate["pid"]}').exists()
        log("GPS_ISLAND_RACE", cases=["blocked-startup", "interrupted-stop", "stop-retry"],
            payload=island, child=gate, after=after)

        if PACKAGE.exists():
            for stage in ("before-registration", "during-registration", "after-registration"):
                permit = prepare(ticket, stage)
                start(ticket, permit)
                gate = wait_gate(stage, permit)
                island = native_identity(manager, ticket)
                assert island and gate["pid"] == island["pid"]
                assert island_unit(ticket) not in manager.jobs()
                unique = None
                if stage == "before-registration":
                    assert name_owner(daemon) is None and not queue(daemon)
                else:
                    unique = eventually(lambda: name_owner(daemon), 10)
                    assert int(daemon.GetConnectionUnixProcessID(unique)) == island["pid"]
                    assert int(daemon.GetConnectionUnixUser(unique)) == os.getuid()
                    assert queue(daemon) == [unique]
                # The registration call still owns the synchronous startup
                # stack. The return to the QML generation has not run.
                stop(ticket)
                after = final(manager, ticket, daemon, pid=island["pid"], group=island["cgroup"],
                              old_unique=unique)
                log("GPS_ISLAND_RACE", cases=[stage], gate=gate, payload=island,
                    observed_owner=unique, after=after)

            permit = prepare(ticket, "before-registration")
            start(ticket, permit)
            gate = wait_gate("before-registration", permit)
            island = native_identity(manager, ticket)
            assert island and gate["pid"] == island["pid"] and name_owner(daemon) is None
            with ThreadPoolExecutor(1) as pool:
                stopping = pool.submit(owner_request, "stop-island", "island-stopped", ticket, "before-stop")
                wait_gate("before-stop", permit)
                with Slot() as slot:
                    assert lease(slot, ticket)["phase"] == "revoked"
                release_gate("before-registration", permit)
                unique = eventually(lambda: name_owner(daemon), 12)
                assert int(daemon.GetConnectionUnixProcessID(unique)) == island["pid"]
                assert not stopping.done()
                release_gate("before-stop", permit)
                stopping.result()
            after = final(manager, ticket, daemon, pid=island["pid"], group=island["cgroup"],
                          old_unique=unique)
            log("GPS_ISLAND_RACE", cases=["transient-acquisition-after-revocation-before-stop"],
                payload=island, transient_owner=unique, after=after)

            incumbent, claims = bus_daemon()
            try:
                unique = str(incumbent.get_unique_name())
                assert int(claims.RequestName(NAME, dbus.UInt32(5), timeout=3)) == 1
                permit = prepare(ticket, "after-registration")
                start(ticket, permit)
                gate = wait_gate("after-registration", permit)
                island = native_identity(manager, ticket)
                assert island and gate["pid"] == island["pid"]
                with ThreadPoolExecutor(1) as pool:
                    stopping = pool.submit(owner_request, "stop-island", "island-stopped", ticket, "before-stop")
                    wait_gate("before-stop", permit)
                    assert name_owner(daemon) == unique and queue(daemon) == [unique]
                    assert int(claims.ReleaseName(NAME, timeout=3)) == 1
                    assert name_owner(daemon) is None
                    release_gate("before-stop", permit)
                    stopping.result()
                after = final(manager, ticket, daemon, pid=island["pid"], group=island["cgroup"])
                log("GPS_ISLAND_RACE", cases=["incumbent-disappears-after-revocation"], old_owner=unique,
                    payload=island, after=after)
            finally:
                incumbent.close()
    finally:
        bus.close()


def ambiguous(manager, ticket, hook, stage):
    """Poison one ticket, drain it, and leave ticket rotation to the caller."""
    fixture_only()
    bus, daemon = bus_daemon()
    try:
        if stage == "after-submit":
            permit = prepare(ticket, stage)
            action, argument = "start-island", permit
        else:
            permit = prepare(ticket, "hold-qml")
            start(ticket, permit)
            wait_gate("hold-qml", permit)
            action, argument = "stop-island", stage
        with ThreadPoolExecutor(1) as pool:
            request = [action, ticket, argument]
            interrupted = pool.submit(owner_request, action, "controller-exited", ticket, argument)
            gate = wait_gate(stage, permit)
            with Slot() as slot:
                record = lease(slot, ticket)
                assert record["phase"] == ("pending" if stage == "after-submit" else "revoked")
                if stage == "after-stop":
                    assert record["stop_in_flight"]
            kill_verified(gate["pid"], lambda: verify_controller(gate["pid"], ticket, hook, request))
            assert interrupted.result()["code"] == -signal.SIGKILL
        answer = owner_request("stop-island", "unknown", ticket)
        assert "not acknowledged" in answer["detail"]
        after = final(manager, ticket, daemon)
        owner_request("prepare-island", "stop-island-first", ticket)
        owner_request("start-island", "stale-island", ticket, permit)
        log("GPS_ISLAND_RACE", cases=[stage, "ambiguous-manager-result"],
            stopped=answer, after=after)
    finally:
        bus.close()
