"""Exercise the guest clipboard text-watcher controller and unit contract offline."""

from pathlib import Path
from unittest.mock import Mock

import clipboard_control
from clipboard_control import clipboard_unit, lifecycle
import control

HERE = Path(__file__).resolve().parent
TICKET = "2" * 32
STATE = {"phase": "open", "ticket": TICKET}
PATH = f"clipboard-text-{TICKET}.json"
INV_A = "a" * 32
INV_B = "b" * 32


def active_fixture():
    slot = Mock()
    slot.read_record.return_value = None
    manager = Mock(timing=None)
    manager.start_job.return_value = 101
    manager.jobs.return_value = {clipboard_unit(TICKET): "101"}
    manager.properties.return_value = {
        "ActiveState": "active",
        "SubState": "start-pre",
        "InvocationID": INV_A,
        "ControlGroup": "",
    }
    manager.component_drained.return_value = True
    return slot, manager


def persistent_fixture():
    slot, manager = active_fixture()
    records = {}
    slot.read_record.side_effect = records.get
    slot.save_record.side_effect = records.__setitem__
    return slot, manager, records


def test_clipboard_unit_non_blocking_for_main_and_foreground():
    clip_unit = (HERE / "clipboard/gps-clipboard-text@.service").read_text()
    session_unit = (HERE / "main/gps-session@.service").read_text()
    main_unit = (HERE / "main/gps-main@.service").read_text()

    for setting in (
        "Requisite=gps-session@%i.service",
        "PartOf=gps-session@%i.service",
        "After=gps-session@%i.service",
        "Type=exec",
        "Slice=session-gpsmain.slice",
        "Restart=no",
        "KillMode=control-group",
        "TimeoutStopSec=3s",
    ):
        assert setting + "\n" in clip_unit
    assert "BindsTo=" not in clip_unit
    assert "Requires=" not in clip_unit
    assert "Before=gps-main" not in clip_unit
    assert "Before=gps-session" not in clip_unit
    assert "gps-clipboard-text" not in session_unit
    assert "gps-clipboard-text" not in main_unit


def test_is_main_unit_recognizes_clipboard_text_when_profile_enabled(monkeypatch):
    monkeypatch.setattr(control, "CLIPBOARD_PROFILE", True)
    assert control.is_main_unit(f"gps-clipboard-text@{TICKET}.service")
    assert not control.is_main_unit("gps-clipboard-text@arbitrary.service")
    assert not control.is_main_unit(f"gps-clipboard-image@{TICKET}.service")


def test_stopped_reservation_cannot_be_submitted():
    slot, manager, records = persistent_fixture()
    reservation = lifecycle(slot, manager, STATE, "prepare-clipboard-text", None)
    assert reservation["result"] == "clipboard-text-prepared"
    permit = reservation["permit"]
    assert lifecycle(slot, manager, STATE, "stop-clipboard-text", None)["result"] == "clipboard-text-stopped"
    newer = lifecycle(slot, manager, STATE, "prepare-clipboard-text", None)
    assert newer["permit"] != permit
    assert lifecycle(slot, manager, STATE, "start-clipboard-text", permit)["result"] == "stale-clipboard-text"
    submitted = lifecycle(slot, manager, STATE, "start-clipboard-text", newer["permit"])
    assert submitted["result"] == "submitted"
    assert records[PATH]["job"] == 101 and records[PATH]["invocation"] == INV_A
    assert lifecycle(slot, manager, STATE, "start-clipboard-text", newer["permit"])["result"] == "stale-clipboard-text"
    assert manager.start_job.call_count == 1


def test_cancelled_or_failed_job_never_leaves_committed_reusable_permit():
    slot, manager, records = persistent_fixture()
    permit = lifecycle(slot, manager, STATE, "prepare-clipboard-text", None)["permit"]
    # Simulate job cancelled/failed before remaining active for invocation binding
    manager.jobs.return_value = {}
    manager.properties.side_effect = [
        {"ActiveState": "active"},  # session_unit check
        {"ActiveState": "failed", "SubState": "failed", "InvocationID": INV_A},
    ]
    res = lifecycle(slot, manager, STATE, "start-clipboard-text", permit)
    assert res["result"] == "stale-clipboard-text"
    assert records[PATH]["phase"] == "revoked" and records[PATH]["uncertain"] is True


def test_start_cannot_bring_up_inactive_session():
    slot, manager = active_fixture()
    manager.properties.return_value = {"ActiveState": "inactive"}
    assert lifecycle(slot, manager, STATE, "start-clipboard-text", None) == {"result": "stale"}
    slot.save_record.assert_not_called()
    manager.call.assert_not_called()
    manager.start_job.assert_not_called()


def test_stop_revokes_before_manager_stop_and_fence_blocks_after_rollback(monkeypatch, tmp_path):
    slot, manager, records = persistent_fixture()
    permit = lifecycle(slot, manager, STATE, "prepare-clipboard-text", None)["permit"]
    lifecycle(slot, manager, STATE, "start-clipboard-text", permit)

    def verify_stop(*args):
        assert records[PATH]["phase"] == "revoked" and records[PATH]["stop_in_flight"]
        assert args == ("--job-mode=replace-irreversibly", "stop", clipboard_unit(TICKET))

    manager.call.side_effect = verify_stop
    assert lifecycle(slot, manager, STATE, "stop-clipboard-text", None) == {"result": "clipboard-text-stopped"}
    assert records[PATH] is None

    fence = tmp_path / "disabled"
    fence.write_text("disabled\n")
    monkeypatch.setattr(clipboard_control, "ROLLBACK_FENCE", fence)
    assert lifecycle(slot, manager, STATE, "prepare-clipboard-text", None) == {"result": "disabled"}


def test_corrupt_clipboard_lease_does_not_block_session_stop(monkeypatch, tmp_path):
    owner = {"pid": 999, "group": "/user.slice/wm.service", "invocation": INV_A, "started": 1}
    state = {"phase": "open", "ticket": TICKET, "owner": owner, "sockets": ["s"]}
    saved = []

    class FakeSlot:
        def __init__(self, create=False):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def transaction(self):
            from contextlib import nullcontext
            return nullcontext()

        def load(self):
            return dict(state)

        def save(self, value):
            saved.append(value)

        def read_record(self, name):
            if name == PATH:
                return {"phase": "corrupt-phase", "permit": "bad"}
            return None

    fake_manager = Mock(timing=None)
    fake_manager.drained.return_value = True
    fake_manager.component_drained.return_value = True

    monkeypatch.setattr(control, "CLIPBOARD_PROFILE", True)
    monkeypatch.setattr(control, "ISLAND_PROFILE", False)
    monkeypatch.setattr(control, "cgroup", lambda pid="self": owner["group"])
    monkeypatch.setattr(control, "compositor", lambda m: owner)
    monkeypatch.setattr(control, "Manager", lambda *a: fake_manager)
    monkeypatch.setattr(control, "Slot", FakeSlot)

    res = control.handle("stop", TICKET, None)
    assert res["result"] == "unknown"
    assert "clipboard-bookkeeping" in res["detail"]
    assert saved[0]["phase"] == "closing"
    assert all(s["phase"] == "closing" for s in saved)
    fake_manager.call.assert_any_call("--job-mode=replace-irreversibly", "stop", control.session_unit(TICKET))
