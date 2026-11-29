"""Acceptance cases run by the fixture VM after its isolation check."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import time

from control import ENV, RUNTIME, Manager, Slot, cgroup, role_unit, session_unit


def receive(connection):
    return json.loads(connection.makefile("rb").readline())


def request(who, action, ticket=None, fault=None):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(25)
        connection.connect(str(RUNTIME / f"probe-{who}" / "control"))
        connection.sendall(json.dumps([action, ticket, fault]).encode() + b"\n")
        return receive(connection)


def result(who, action, expected, ticket=None, fault=None):
    reply = request(who, action, ticket, fault)
    assert reply["result"] == expected, (who, action, expected, reply)
    return reply


def event(listener, expected, ticket):
    connection, _ = listener.accept()
    try:
        connection.settimeout(25)
        data = receive(connection)
        assert (data["event"], data["ticket"]) == (expected, ticket), data
        return connection, data
    except BaseException:
        connection.close()
        raise


def pass_case(name):
    print("PASS", name, flush=True)


def wait_for(predicate):
    deadline = time.monotonic() + 6
    while not predicate():
        assert time.monotonic() < deadline, "fixture did not reach the expected state"


def run():
    manager = Manager()
    manager.call("start", "gps-probe-envelope.target", "gps-probe-compositor@b.service",
                 "gps-probe-app.service")
    app = result("app", "ping", "alive")
    comp_b = result("b", "ping", "alive")
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(RUNTIME / "probe-test-events"))
        listener.listen()
        listener.settimeout(25)
        ticket = result("a", "prepare", "prepared")["ticket"]

        race = threading.Barrier(2, timeout=5)

        def contend(who):
            race.wait()
            return request(who, "start", ticket)

        with ThreadPoolExecutor(2) as executor:
            winner = executor.submit(contend, "a")
            loser = executor.submit(contend, "b")
            assert winner.result()["result"] == "submitted"
            assert loser.result()["result"] == "wrong-owner"
        with event(listener, "admitting", ticket)[0]:
            assert manager.properties(role_unit(ticket), "MainPID")["MainPID"] == "0"
            assert role_unit(ticket) in manager.jobs()
            result("a", "start", "already", ticket)
            result("b", "stop", "wrong-owner", ticket)
            result("b", "restart", "wrong-owner", ticket)
            result("a", "stop", "stopped", ticket)
        assert manager.drained()
        pass_case("simultaneous same-UID callers, idempotence, queued start cancellation")

        old = ticket
        ticket = result("a", "prepare", "prepared")["ticket"]
        assert ticket != old
        result("a", "start", "stale", old)
        result("b", "start", "wrong-owner", old)
        # Model a previously transmitted RPC arriving after the fence, in the
        # real manager. The old generation's service guard must reject it.
        assert not manager.try_call("start", session_unit(old))
        assert manager.drained()
        pass_case("stale controller request and delayed native job after successful stop")

        result("a", "start", "submitted", ticket)
        with event(listener, "admitting", ticket)[0] as peer:
            peer.sendall(b"go\n")
        peer, process = event(listener, "spawned", ticket)
        with peer:
            owned = cgroup(process["pid"])
            assert cgroup(process["child"]) == owned
            assert owned.endswith("/gpsprobe.slice/" + role_unit(ticket))
            assert cgroup(app["pid"]) != owned and cgroup(comp_b["pid"]) != owned
            assert manager.properties(role_unit(ticket), "ActiveState")["ActiveState"] == "activating"
            # A late native job cannot borrow a different generation's open
            # handoff, even while the new role is being dispatched.
            assert not manager.try_call("start", session_unit(old))
            assert not manager.drained()
            result("a", "stop", "stopped", ticket)
        assert not Path(f"/proc/{process['pid']}").exists()
        assert not Path(f"/proc/{process['child']}").exists()
        assert (RUNTIME / f"exit-{ticket}").read_text().splitlines() == ["child-TERM", "role-TERM"]
        assert result("app", "ping", "alive") == app
        assert result("b", "ping", "alive") == comp_b
        pass_case("stop before ready, real cgroup child cleanup, independent app and compositor survive")

        ticket = result("a", "prepare", "prepared")["ticket"]
        result("a", "start", "submitted", ticket)
        with event(listener, "admitting", ticket)[0] as peer:
            peer.sendall(b"go\n")
        peer, process = event(listener, "spawned", ticket)
        with peer:
            peer.sendall(b"go\n")
        with event(listener, "ready", ticket)[0]:
            pass
        wait_for(lambda: manager.properties(role_unit(ticket), "ActiveState")["ActiveState"] == "active")
        assert manager.properties(role_unit(ticket), "ActiveState", "InvocationID") == {
            "ActiveState": "active", "InvocationID": process["invocation"],
        }
        (RUNTIME / f"hold-stop-{ticket}").touch()
        with ThreadPoolExecutor(1) as executor:
            stopping = executor.submit(result, "a", "stop", "stopped", ticket)
            with event(listener, "terminating", ticket)[0] as peer:
                result("a", "start", "busy", ticket)
                result("b", "start", "wrong-owner", ticket)
                peer.sendall(b"go\n")
            stopping.result()
        result("a", "start", "stale", ticket)
        assert manager.drained()
        pass_case("fresh start, native readiness, start during stop, stop after ready")

        for fault in ("before-submit", "after-submit"):
            ticket = result("a", "prepare", "prepared")["ticket"]
            result("a", "start", "controller-exited", ticket, fault)
            if fault == "after-submit":
                with event(listener, "admitting", ticket)[0]:
                    result("a", "stop", "stopped", ticket)
            else:
                result("a", "start", "unknown", ticket)
                assert result("a", "status", "status")["phase"] == "unknown"
                result("a", "stop", "stopped", ticket)
        pass_case("controller exit before and after native admission submission")

        for fault in ("before-stop", "after-stop"):
            ticket = result("a", "prepare", "prepared")["ticket"]
            result("a", "start", "submitted", ticket)
            with event(listener, "admitting", ticket)[0]:
                result("a", "stop", "controller-exited", ticket, fault)
                result("a", "start", "stale", ticket)
                result("a", "stop", "stopped", ticket)
        pass_case("controller exits on both sides of stop; fence survives until confirmed drain")

        ticket = result("a", "prepare", "prepared")["ticket"]
        result("a", "start", "submitted", ticket)
        with event(listener, "admitting", ticket)[0] as peer:
            peer.sendall(b"fail\n")
        manager.wait_drained()
        assert manager.properties(session_unit(ticket), "ActiveState")["ActiveState"] == "failed"
        result("a", "stop", "stopped", ticket)
        pass_case("failed native admission job blocks the dependent role")

        ticket = result("a", "prepare", "prepared")["ticket"]
        result("a", "start", "submitted", ticket)
        with event(listener, "admitting", ticket)[0]:
            with socket.socket(socket.AF_UNIX) as held:
                held.connect(str(RUNTIME / "probe-a" / "wayland"))
                result("a", "unlink", "unlinked")
                held.sendall(b"existing connection")
                assert held.recv(64) == b"existing connection"
                assert result("a", "status", "status")["compositor"] == "socket-missing"
                result("a", "start", "unavailable", ticket)
                result("a", "stop", "stopped", ticket)
        assert manager.drained()
        pass_case("socket disappears while compositor and accepted connection stay alive")

        result("a", "restore", "restored")
        ticket = result("a", "prepare", "prepared")["ticket"]
        result("a", "start", "submitted", ticket)
        with event(listener, "admitting", ticket)[0] as peer:
            peer.sendall(b"go\n")
        with event(listener, "spawned", ticket)[0] as peer:
            result("a", "unlink", "unlinked")
            peer.sendall(b"go\n")
        wait_for(lambda: manager.properties(role_unit(ticket), "ActiveState")["ActiveState"] == "failed")
        result("a", "stop", "stopped", ticket)
        assert manager.drained()
        pass_case("socket loss after spawn prevents readiness even before explicit stop")

        result("a", "restore", "restored")
        ticket = result("a", "prepare", "prepared")["ticket"]
        result("a", "start", "submitted", ticket)
        with event(listener, "admitting", ticket)[0] as peer:
            peer.sendall(b"go\n")
        with event(listener, "spawned", ticket)[0]:
            result("a", "exit", "exiting")
            manager.wait_drained()
        assert result("b", "status", "status")["compositor"] == "terminated"
        result("b", "prepare", "wrong-owner")
        manager.call("start", "gps-probe-envelope.target")
        new = result("a", "prepare", "prepared")["ticket"]
        assert new != ticket
        result("a", "start", "stale", ticket)
        assert result("b", "ping", "alive") == comp_b
        assert result("app", "ping", "alive") == app
        pass_case("real compositor death drains native envelope; fresh invocation requires new admission")

        with Slot() as slot, slot.transaction():
            state = slot.load()
            slot.save({**state, "owner": {**state["owner"], "invocation": "0" * 32}})
        result("a", "start", "stale", new)
        with Slot() as slot, slot.transaction():
            slot.save({**state, "owner": {**state["owner"], "started": 0}})
        result("a", "start", "stale", new)
        with Slot() as slot, slot.transaction():
            slot.save(state)
        assert manager.drained()
        pass_case("wrong compositor InvocationID and stale process start time cannot authorize start")

        result("a", "unlink", "unlinked")
        with socket.socket(socket.AF_UNIX) as rogue:
            path = RUNTIME / "probe-a" / "wayland"
            rogue.bind(str(path))
            rogue.listen()
            result("a", "start", "unknown", new)
            assert manager.drained()
        path.unlink()
        result("a", "restore", "restored")
        ticket = result("a", "prepare", "prepared")["ticket"]
        assert ticket != new
        result("a", "start", "stale", new)
        pass_case("same UID and forged socket path cannot substitute a kernel peer")

        result("a", "start", "submitted", ticket)
        with event(listener, "admitting", ticket)[0]:
            private = RUNTIME / "systemd/private"
            offline = private.with_name("private.offline")
            private.rename(offline)
            try:
                result("a", "stop", "unknown", ticket)
            finally:
                offline.rename(private)
            result("a", "stop", "stopped", ticket)
        pass_case("private manager transport loss returns unknown; explicit stop then drains")

        ticket = result("a", "prepare", "prepared")["ticket"]
        result("a", "start", "submitted", ticket)
        with event(listener, "admitting", ticket)[0]:
            subprocess.run(
                ["/usr/bin/systemd-run", "--user", "--unit=gps-probe-obstacle.service",
                 "--slice=gpsprobe.slice", "/usr/bin/python3", "/fixture/fixture.py", "child", ticket],
                env=ENV, check=True, timeout=8,
            )
            try:
                result("a", "stop", "unknown", ticket)
                result("a", "start", "stale", ticket)
            finally:
                manager.call("stop", "gps-probe-obstacle.service")
            result("a", "stop", "stopped", ticket)
        assert manager.drained()
        pass_case("native stop does not report success while a residual child populates the GPS slice")

        path = RUNTIME / "gps-probe-slot"
        path.chmod(0o755)
        try:
            result("a", "prepare", "unsafe-runtime")
        finally:
            path.chmod(0o700)
        assert manager.drained()
        pass_case("unsafe runtime permissions deny admission before submission")
