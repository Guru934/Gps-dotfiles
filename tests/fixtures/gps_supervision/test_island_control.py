"""Exercise the Island controller's error paths without a user manager."""

from unittest.mock import Mock

import pytest

from control import Refused
from island_control import island_unit, lifecycle

TICKET = "1" * 32
STATE = {"phase": "open", "ticket": TICKET}
PATH = f"island-{TICKET}.json"


def active_fixture():
    slot = Mock()
    slot.read_record.return_value = None
    manager = Mock(timing=None)
    manager.properties.return_value = {"ActiveState": "active"}
    manager.component_drained.return_value = True
    return slot, manager


def persistent_fixture():
    slot, manager = active_fixture()
    records = {}
    slot.read_record.side_effect = records.get
    slot.save_record.side_effect = records.__setitem__
    manager.properties.return_value = {"ActiveState": "active", "ControlGroup": ""}
    return slot, manager, records


def reserve(slot, manager):
    return lifecycle(slot, manager, STATE, "prepare-island", None)["permit"]


def test_failed_dispatch_remains_fenced():
    slot, manager, records = persistent_fixture()
    permit = reserve(slot, manager)
    manager.call.side_effect = Refused("start acknowledgement lost")

    with pytest.raises(Refused, match="start acknowledgement lost"):
        lifecycle(slot, manager, STATE, "start-island", permit)

    assert records[PATH]["phase"] == "pending"
    manager.call.side_effect = None
    outcome = lifecycle(slot, manager, STATE, "stop-island", None)
    assert outcome["result"] == "unknown"
    assert records[PATH]["phase"] == "revoked" and records[PATH]["uncertain"]
    assert lifecycle(slot, manager, STATE, "prepare-island", None)["result"] == "stop-island-first"


def test_stop_revokes_before_manager_can_stop_unit():
    slot, manager, records = persistent_fixture()
    permit = reserve(slot, manager)
    lifecycle(slot, manager, STATE, "start-island", permit)

    def stop(*args):
        assert records[PATH]["phase"] == "revoked" and records[PATH]["stop_in_flight"]
        assert args == ("--job-mode=replace-irreversibly", "stop", island_unit(TICKET))

    manager.call.side_effect = stop

    assert lifecycle(slot, manager, STATE, "stop-island", None) == {"result": "island-stopped"}
    assert records[PATH] is None


def test_stop_lost_ack_never_allows_same_ticket_reuse():
    slot, manager, records = persistent_fixture()
    permit = reserve(slot, manager)
    lifecycle(slot, manager, STATE, "start-island", permit)
    manager.call.side_effect = Refused("stop acknowledgement lost")

    with pytest.raises(Refused, match="stop acknowledgement lost"):
        lifecycle(slot, manager, STATE, "stop-island", None)

    assert records[PATH]["phase"] == "revoked" and records[PATH]["stop_in_flight"]
    manager.call.side_effect = None
    assert lifecycle(slot, manager, STATE, "stop-island", None)["result"] == "unknown"
    assert lifecycle(slot, manager, STATE, "prepare-island", None)["result"] == "stop-island-first"


def test_stop_waits_for_published_owner_connection(monkeypatch):
    import island_control

    slot, manager, records = persistent_fixture()
    permit = reserve(slot, manager)
    lifecycle(slot, manager, STATE, "start-island", permit)
    records[f"island-dispatch-{permit}.json"] = {"pid": 50, "invocation": "3" * 32}
    fence = Mock(return_value=False)
    monkeypatch.setattr(island_control, "wait_bus_disconnect", fence)

    assert lifecycle(slot, manager, STATE, "stop-island", None)["result"] == "unknown"
    fence.assert_called_once_with(50)
    assert records[PATH]["phase"] == "revoked" and not records[PATH]["stop_in_flight"]
    fence.return_value = True
    assert lifecycle(slot, manager, STATE, "stop-island", None)["result"] == "island-stopped"


def test_start_cannot_bring_up_inactive_session():
    slot, manager = active_fixture()
    manager.properties.return_value = {"ActiveState": "inactive"}

    assert lifecycle(slot, manager, STATE, "start-island", None) == {"result": "stale"}
    slot.save_record.assert_not_called()
    manager.call.assert_not_called()


def test_ipc_pins_pid_and_encodes_invocation_in_target(monkeypatch):
    from subprocess import CompletedProcess
    import island_control

    invocation = "2" * 32
    identity = {"pid": 50, "invocation": invocation, "cgroup": "/island", "started": 1024}
    monkeypatch.setattr(island_control, "native_identity", lambda *_: identity)
    run = Mock(return_value=CompletedProcess([], 0, "state: idle, pinned: false\n", ""))
    monkeypatch.setattr(island_control.subprocess, "run", run)
    state = {**STATE, "sockets": {"display": "wayland-1"}}

    with pytest.raises(Refused, match="invocation is unavailable"):
        island_control.ipc(Mock(), state, "pin", "3" * 32)
    run.assert_not_called()

    assert island_control.ipc(Mock(), state, "status", invocation) == "state: idle, pinned: false"
    assert run.call_args.args[0] == [
        island_control.BINARY, "ipc", "--pid", "50", "call", f"island_{invocation}", "status",
    ]
    assert run.call_args.kwargs["env"]["LC_CTYPE"] == "C.UTF-8"

    run.return_value = CompletedProcess([], 0, "No such IPC target in the active generation", "")
    with pytest.raises(Refused, match="no state"):
        island_control.ipc(Mock(), state, "status", invocation)
    with pytest.raises(Refused, match="rejected pin"):
        island_control.ipc(Mock(), state, "pin", invocation)


def test_stopped_reservation_cannot_be_submitted():
    slot, manager, _ = persistent_fixture()
    reservation = lifecycle(slot, manager, STATE, "prepare-island", None)
    assert reservation["result"] == "island-prepared"
    permit = reservation["permit"]
    assert lifecycle(slot, manager, STATE, "stop-island", None)["result"] == "island-stopped"
    newer = lifecycle(slot, manager, STATE, "prepare-island", None)
    assert newer["permit"] != permit
    assert lifecycle(slot, manager, STATE, "start-island", permit)["result"] == "stale-island"
    assert lifecycle(slot, manager, STATE, "start-island", newer["permit"])["result"] == "submitted"
    assert lifecycle(slot, manager, STATE, "start-island", newer["permit"])["result"] == "stale-island"
    assert manager.call.call_count == 2
