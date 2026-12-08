"""Exercise the guest supervised clipboard text watcher across real Wayland and lifecycle events."""

import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import tempfile
import time
import uuid

from accept import direct, eventually, owner_request, state
from accept_main import checked, identity, log
from clipboard_control import BINARY, ROLLBACK_FENCE, STORE, clipboard_unit, lease, native_identity
from control import ENV, RUNTIME, Slot

HERE = Path("/fixture/clipboard")
TEST_SOURCE = HERE / "gps-clip-test-source"
FOREIGN_UNIT = "gps-clipboard-foreign-watcher.service"
FOREIGN_ENV_FILE = RUNTIME / "gps-foreign-clip-display"
PRIVACY_SCRIPT = Path("/fixture/gps/scripts/gps-clip-privacy")
CLIPBOARD_CLI = Path("/fixture/gps/scripts/gps-clipboard")
CLIPHIST_DB = Path("/fixture-home/.cache/cliphist/db")
ROLLBACK_SOCK = Path("/run/gps-clipboard-rollback.sock")

_SECRET_MARKERS = []


def clip_env(hook):
    return {**ENV, "WAYLAND_DISPLAY": hook["WAYLAND_DISPLAY"], "LC_CTYPE": "C.UTF-8"}


def new_marker(tag):
    value = f"gps-3b5r-{tag}-{uuid.uuid4().hex[:8]}".encode()
    _SECRET_MARKERS.append(value)
    return value


_active_copy_proc = None


def _has_wayland_socket(pid):
    try:
        for fd in Path(f"/proc/{pid}/fd").iterdir():
            if not fd.name.isdigit() or int(fd.name) < 3:
                continue
            try:
                if str(fd.readlink()).startswith("socket:["):
                    return True
            except FileNotFoundError:
                continue
    except FileNotFoundError:
        return False
    return False


def _reap_copy_proc(proc=None):
    global _active_copy_proc
    target = _active_copy_proc if proc is None else proc
    if target is not None:
        if target.poll() is None:
            target.terminate()
            try:
                target.wait(timeout=3)
            except subprocess.TimeoutExpired:
                target.kill()
                target.wait(timeout=3)
        if proc is None:
            _active_copy_proc = None


def _swap_active_copy_proc(new_proc, *, reap_prev=True):
    global _active_copy_proc
    prev = _active_copy_proc
    _active_copy_proc = new_proc
    if prev is not None and reap_prev:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if prev.poll() is not None or _has_wayland_socket(new_proc.pid):
                break
            time.sleep(0.05)
        _reap_copy_proc(prev)
    return prev


def copy_text(hook, payload, *, mime_type="text/plain", sensitive=False):
    """Copy payload strictly via stdin (never in process argv)."""
    cmd = ["/usr/bin/wl-copy", "--foreground", "--type", mime_type]
    if sensitive:
        cmd.append("--sensitive")
    new_proc = subprocess.Popen(
        cmd,
        env=clip_env(hook),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    new_proc.stdin.write(payload)
    new_proc.stdin.close()
    _swap_active_copy_proc(new_proc)


def copy_multi_mime(hook, payload, mimes, *, hold_ready=None, hold_fifo=None, reap_prev=True):
    """Publish a multi-MIME Wayland data_control offer via stdin (never in argv)."""
    cmd = [str(TEST_SOURCE)]
    for m in mimes:
        cmd.extend(["--mime", m])
    if hold_ready and hold_fifo:
        cmd.extend(["--hold-ready", str(hold_ready), "--hold-fifo", str(hold_fifo)])
    new_proc = subprocess.Popen(
        cmd,
        env=clip_env(hook),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    new_proc.stdin.write(payload)
    new_proc.stdin.close()
    _swap_active_copy_proc(new_proc, reap_prev=reap_prev)
    return new_proc


def clear_clipboard(hook):
    _reap_copy_proc()
    subprocess.run(
        ["/usr/bin/wl-copy", "--clear"],
        env=clip_env(hook),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=30,
    )


def cliphist_entries():
    if not CLIPHIST_DB.is_file():
        return []
    out = subprocess.check_output(["/usr/bin/cliphist", "list"], env=ENV, timeout=30)
    entries = []
    for line in out.splitlines():
        if b"\t" not in line:
            continue
        item_id, preview = line.split(b"\t", 1)
        entries.append((int(item_id), preview))
    return entries


def cliphist_decode(item_id):
    return subprocess.check_output(["/usr/bin/cliphist", "decode", str(item_id)], env=ENV, timeout=30)


def count_matching_entries(payload):
    matches = []
    for item_id, _ in cliphist_entries():
        if cliphist_decode(item_id) == payload:
            matches.append(item_id)
    return matches


def event_log_path(ticket):
    return RUNTIME / f"gps-clip-events-{ticket}.jsonl"


def watcher_events(ticket, invocation=None):
    path = event_log_path(ticket)
    if not path.is_file():
        return []
    events = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("GPS_CLIP_EVENT "):
            try:
                ev = json.loads(line.removeprefix("GPS_CLIP_EVENT "))
            except ValueError:
                continue
            if invocation is None or ev.get("invocation") == invocation:
                events.append(ev)
    return events


def wait_watch_ready(ticket, invocation, timeout=20):
    def check():
        path = event_log_path(ticket)
        if not path.is_file():
            return None
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("GPS_CLIP_WATCH_READY "):
                try:
                    ev = json.loads(line.removeprefix("GPS_CLIP_WATCH_READY "))
                except ValueError:
                    continue
                if ev.get("invocation") == invocation:
                    return ev
        return None

    return eventually(check, timeout, interval=0.1)


def latest_event_seq(ticket, invocation):
    evs = watcher_events(ticket, invocation)
    return max((ev["offer_seq"] for ev in evs), default=0)


def wait_clip_event(ticket, invocation, min_seq, expected_outcomes, *, timeout=30):
    allowed = {expected_outcomes} if isinstance(expected_outcomes, str) else set(expected_outcomes)

    def check():
        for ev in watcher_events(ticket, invocation):
            if ev.get("offer_seq", 0) > min_seq and ev.get("outcome") in allowed:
                return ev
        return None

    return eventually(check, timeout, interval=0.1)


def verify_gps_clipboard_cli(expected_count):
    out = subprocess.check_output([str(CLIPBOARD_CLI), "list"], env=ENV, text=True, timeout=30)
    data = json.loads(out)
    assert data.get("ok") is True and data.get("paused") is False
    assert data.get("count") == len(data.get("items", [])) == expected_count
    status = json.loads(subprocess.check_output([str(CLIPBOARD_CLI), "status"], env=ENV, text=True, timeout=30))
    assert status.get("ok") is True and status.get("paused") is False
    return data["count"]


def unit_graph_check(manager):
    sample = "0" * 32
    session_name = f"gps-session@{sample}.service"
    main_name = f"gps-main@{sample}.service"
    clip_name = f"gps-clipboard-text@{sample}.service"
    session_props = manager.properties(session_name, "Wants", "Requires", "After", "Before")
    main_props = manager.properties(main_name, "Wants", "Requires", "Requisite", "BindsTo", "After", "Before")
    clip_props = manager.properties(clip_name, "Requisite", "PartOf", "BindsTo", "Requires", "After", "Before",
                                    "Slice", "Restart", "KillMode", "Type", "TimeoutStopUSec")
    for field in ("Wants", "Requires", "After", "Before"):
        assert "gps-clipboard-text" not in session_props[field], (field, session_props)
    for field in ("Wants", "Requires", "Requisite", "BindsTo", "After", "Before"):
        assert "gps-clipboard-text" not in main_props[field], (field, main_props)
    assert "gps-main" not in clip_props["Before"] and "gps-session" not in clip_props["Before"], clip_props
    assert session_name in clip_props["Requisite"].split(), clip_props
    assert session_name in clip_props["PartOf"].split(), clip_props
    assert session_name in clip_props["After"].split(), clip_props
    assert not clip_props["BindsTo"].strip(), clip_props
    assert "gps-session" not in clip_props["Requires"] and "gps-main" not in clip_props["Requires"], clip_props
    assert clip_props["Slice"] == "session-gpsmain.slice"
    assert clip_props["Restart"] == "no" and clip_props["KillMode"] == "control-group"
    assert clip_props["Type"] == "exec" and clip_props["TimeoutStopUSec"] == "3s"
    log("GPS_CLIPBOARD_UNIT_GRAPH_OK", non_blocking_for_main=True, slice=clip_props["Slice"],
        part_of=clip_props["PartOf"], restart=clip_props["Restart"], kill_mode=clip_props["KillMode"])


def wait_wayland_socket(pid):
    eventually(lambda: _has_wayland_socket(pid), 20, interval=0.05)


def start(manager, ticket):
    permit = owner_request("prepare-clipboard-text", "clipboard-text-prepared", ticket)["permit"]
    owner_request("start-clipboard-text", "submitted", ticket, permit)
    native = eventually(lambda: native_identity(manager, ticket), 60)
    wait_wayland_socket(native["pid"])
    ready = wait_watch_ready(ticket, native["invocation"])
    unit = clipboard_unit(ticket)
    props = manager.properties(unit, "Restart", "KillMode", "TimeoutStopUSec", "PartOf", "BindsTo", "Slice", "Type")
    assert props["Restart"] == "no" and props["KillMode"] == "control-group"
    assert props["TimeoutStopUSec"] == "3s" and props["Type"] == "exec"
    assert props["Slice"] == "session-gpsmain.slice"
    assert f"gps-session@{ticket}.service" in props["PartOf"].split()
    assert not props["BindsTo"].strip()
    log("GPS_CLIPBOARD_TEXT_STARTED", ticket=ticket, permit=permit,
        pid=native["pid"], invocation=native["invocation"], cgroup=native["cgroup"],
        protocol=ready.get("protocol"))
    return {**native, "permit": permit}


def stop(manager, ticket, watcher):
    owner_request("stop-clipboard-text", "clipboard-text-stopped", ticket)
    unit = clipboard_unit(ticket)
    assert manager.component_drained(unit, watcher["cgroup"] if watcher else None)
    if watcher is not None:
        assert not Path(f'/proc/{watcher["pid"]}').exists()
    log("GPS_CLIPBOARD_TEXT_STOPPED", ticket=ticket, drained=True)


def assert_watcher_unchanged(manager, ticket, watcher, phase):
    current = native_identity(manager, ticket)
    assert current is not None, f"clipboard watcher disappeared during {phase}"
    for key in ("pid", "invocation", "cgroup", "started"):
        assert current[key] == watcher[key], (phase, key, current, watcher)


def no_gps_clipboard_procs():
    for entry in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = entry.read_bytes().split(b"\0")[:-1]
        except (FileNotFoundError, PermissionError):
            continue
        if argv and argv[0] == os.fsencode(BINARY):
            return False
        if os.fsencode(STORE) in argv:
            return False
    return True


def count_gps_clipboard_procs():
    count = 0
    for entry in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = entry.read_bytes().split(b"\0")[:-1]
        except (FileNotFoundError, PermissionError):
            continue
        if argv and argv[0] == os.fsencode(BINARY):
            count += 1
    return count


def start_foreign_clipboard(manager, hook):
    FOREIGN_ENV_FILE.write_text(hook["WAYLAND_DISPLAY"] + "\n")
    manager.call("start", FOREIGN_UNIT)

    def ready():
        props = manager.properties(FOREIGN_UNIT, "ActiveState", "MainPID", "ControlGroup")
        pid = int(props["MainPID"])
        if props["ActiveState"] != "active" or pid <= 1:
            return None
        try:
            if Path(f"/proc/{pid}/exe").readlink() != Path("/usr/bin/wl-paste"):
                return None
            return identity(pid)
        except FileNotFoundError:
            return None

    foreign_clip = eventually(ready, 15)
    assert "/app.slice/" in foreign_clip["cgroup"]
    assert "session-gpsmain.slice" not in foreign_clip["cgroup"]
    log("GPS_CLIPBOARD_FOREIGN_STARTED", pid=foreign_clip["pid"], cgroup=foreign_clip["cgroup"])
    return foreign_clip


def wait_clip_gate(stage_name, permit):
    ready = RUNTIME / f"clipboard-test-{stage_name}-{permit}.ready"
    return eventually(lambda: json.loads(ready.read_text()) if ready.is_file() else None, 20)


def release_clip_gate(stage_name, permit):
    fifo = RUNTIME / f"clipboard-test-{stage_name}-{permit}"
    with os.fdopen(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK), "wb") as release:
        release.write(b"+")


def exercise_launch_and_socket_races(manager, ticket, hook):
    unit = clipboard_unit(ticket)

    # 1. Direct start against inactive session anchor must NOT pull anchor or Main into activation.
    inactive_ticket = "b" * 32
    sess_inactive = f"gps-session@{inactive_ticket}.service"
    main_inactive = f"gps-main@{inactive_ticket}.service"
    assert not manager.try_call("start", clipboard_unit(inactive_ticket))
    sess_after = manager.properties(sess_inactive, "ActiveState", "InvocationID", "ExecMainStartTimestampMonotonic")
    main_after = manager.properties(main_inactive, "ActiveState", "InvocationID", "ExecMainStartTimestampMonotonic")
    assert sess_after["ActiveState"] == "inactive" and sess_after["InvocationID"] == "" and sess_after["ExecMainStartTimestampMonotonic"] == "0", sess_after
    assert main_after["ActiveState"] == "inactive" and main_after["InvocationID"] == "" and main_after["ExecMainStartTimestampMonotonic"] == "0", main_after

    # 2. Cancellation before exec prevents permit reuse and direct start after cancellation.
    c_permit = owner_request("prepare-clipboard-text", "clipboard-text-prepared", ticket, "before-exec")["permit"]
    owner_request("start-clipboard-text", "submitted", ticket, c_permit)
    gate = wait_clip_gate("before-exec", c_permit)
    pre_props = manager.properties(unit, "ActiveState", "SubState", "ControlPID")
    assert pre_props["ActiveState"] == "activating" and pre_props["SubState"] == "start-pre"
    assert pre_props["ControlPID"] == str(gate["pid"])
    owner_request("stop-clipboard-text", "clipboard-text-stopped", ticket)
    assert manager.component_drained(unit, None)
    assert not Path(f"/proc/{gate['pid']}").exists()
    owner_request("start-clipboard-text", "stale-clipboard-text", ticket, c_permit)
    assert not manager.try_call("start", unit)
    assert manager.component_drained(unit, None)

    # 3. Socket replacement between validation and connect is detected and refused before exec.
    s_permit = owner_request("prepare-clipboard-text", "clipboard-text-prepared", ticket, "before-connect")["permit"]
    owner_request("start-clipboard-text", "submitted", ticket, s_permit)
    gate_conn = wait_clip_gate("before-connect", s_permit)
    real_sock = RUNTIME / hook["WAYLAND_DISPLAY"]
    backup_sock = RUNTIME / (hook["WAYLAND_DISPLAY"] + ".gps-backup")
    rogue = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    real_sock.rename(backup_sock)
    try:
        rogue.bind(str(real_sock))
        rogue.listen(4)
        rogue.settimeout(0.05)
        release_clip_gate("before-connect", s_permit)

        def check_failed():
            try:
                conn, _ = rogue.accept()
                # verify_dispatch() probes SO_PEERCRED before refusing; never send Wayland bytes.
                conn.close()
            except TimeoutError:
                pass
            return state(manager, unit) == "failed"

        assert eventually(check_failed, 20, interval=0.05)
    finally:
        rogue.close()
        try:
            real_sock.unlink(missing_ok=True)
        except OSError:
            pass
        backup_sock.rename(real_sock)

    assert state(manager, unit) == "failed"
    assert manager.component_drained(unit, None)
    assert no_gps_clipboard_procs()
    ev_log = event_log_path(ticket).read_text(encoding="utf-8") if event_log_path(ticket).is_file() else ""
    refusals = [
        json.loads(line.removeprefix("GPS_CLIP_LAUNCH_REFUSED "))
        for line in ev_log.splitlines()
        if line.startswith("GPS_CLIP_LAUNCH_REFUSED ")
    ]
    assert any(r.get("invocation") == gate_conn["invocation"] for r in refusals), refusals
    assert gate_conn["invocation"] not in [
        json.loads(line.removeprefix("GPS_CLIP_WATCH_READY ")).get("invocation")
        for line in ev_log.splitlines()
        if line.startswith("GPS_CLIP_WATCH_READY ")
    ]
    # Consumed/failed permit cannot be replayed directly either.
    assert not manager.try_call("start", unit)
    eventually(lambda: state(manager, unit) == "failed", 15, interval=0.25)
    assert manager.component_drained(unit, None)
    owner_request("stop-clipboard-text", "clipboard-text-stopped", ticket)
    log("GPS_CLIPBOARD_RACES_OK", ticket=ticket, inactive_anchor_untouched=True,
        pre_exec_cancelled=True, socket_swap_refused=True)


def exercise_initial(manager, ticket, hook, main, island):
    # Competing same-UID caller cannot control watcher before or after admission.
    assert direct("prepare-clipboard-text", ticket)["result"] == "wrong-owner"
    assert direct("start-clipboard-text", ticket)["result"] == "wrong-owner"
    assert direct("stop-clipboard-text", ticket)["result"] == "wrong-owner"

    # Stale permit cannot activate after stop-clipboard-text.
    stale_permit = owner_request("prepare-clipboard-text", "clipboard-text-prepared", ticket)["permit"]
    owner_request("stop-clipboard-text", "clipboard-text-stopped", ticket)
    owner_request("start-clipboard-text", "stale-clipboard-text", ticket, stale_permit)

    # Direct manager start without a permit must be refused.
    assert not manager.try_call("start", clipboard_unit(ticket))
    assert manager.component_drained(clipboard_unit(ticket), None)

    exercise_launch_and_socket_races(manager, ticket, hook)

    foreign_clip = start_foreign_clipboard(manager, hook)
    watcher = start(manager, ticket)
    inv = watcher["invocation"]
    assert watcher["cgroup"] != main["ControlGroup"]
    assert watcher["cgroup"] != island["cgroup"]
    assert count_gps_clipboard_procs() == 1

    # 1. Wayland copy via stdin reaches cliphist storage path with event ack.
    seq = latest_event_seq(ticket, inv)
    p1 = new_marker("ord-1")
    copy_text(hook, p1)
    ev1 = wait_clip_event(ticket, inv, seq, "stored")
    seq = ev1["offer_seq"]
    entries1 = cliphist_entries()
    assert len(entries1) == 1
    id1 = entries1[0][0]
    assert cliphist_decode(id1) == p1

    # 2. Deduplication check: replay must produce a fresh event ack and a newer top ID.
    p2 = new_marker("ord-2")
    copy_text(hook, p2)
    ev2 = wait_clip_event(ticket, inv, seq, "stored")
    seq = ev2["offer_seq"]
    entries2 = cliphist_entries()
    assert len(entries2) == 2
    id2 = entries2[0][0]
    assert id2 > id1 and cliphist_decode(id2) == p2

    copy_text(hook, p1)
    ev3 = wait_clip_event(ticket, inv, seq, "stored")
    seq = ev3["offer_seq"]
    entries3 = cliphist_entries()
    assert len(entries3) == 2
    id1_re = entries3[0][0]
    assert id1_re > id2 and cliphist_decode(id1_re) == p1
    assert cliphist_decode(entries3[1][0]) == p2
    assert len(count_matching_entries(p1)) == 1
    assert len(count_matching_entries(p2)) == 1
    cli_count = verify_gps_clipboard_cli(2)

    # 3. Privacy & offer-consistency tests (with explicit event acks and DB checks).
    clear_clipboard(hook)
    seq = wait_clip_event(ticket, inv, seq, "selection_cleared")["offer_seq"]

    # 3a. wl-copy --sensitive (text/plain + x-kde-passwordManagerHint)
    sens_1 = new_marker("sens-flag")
    copy_text(hook, sens_1, mime_type="text/plain", sensitive=True)
    seq = wait_clip_event(ticket, inv, seq, "rejected_sensitive_mime")["offer_seq"]
    assert cliphist_entries() == entries3 and len(count_matching_entries(sens_1)) == 0

    # 3b. Multi-MIME sensitive offer (text/plain, UTF8_STRING, application/x-passwordManagerHint)
    sens_2 = new_marker("sens-multi")
    copy_multi_mime(hook, sens_2, ["text/plain", "UTF8_STRING", "application/x-passwordManagerHint"])
    seq = wait_clip_event(ticket, inv, seq, "rejected_sensitive_mime")["offer_seq"]
    assert cliphist_entries() == entries3 and len(count_matching_entries(sens_2)) == 0

    # 3c. Malformed MIME offer (text/plain + malformed token without slash)
    mal_payload = new_marker("malformed-mime")
    copy_multi_mime(hook, mal_payload, ["text/plain", "malformed_no_slash"])
    seq = wait_clip_event(ticket, inv, seq, "rejected_malformed_mime")["offer_seq"]
    assert cliphist_entries() == entries3 and len(count_matching_entries(mal_payload)) == 0

    # 3d. Content-based secret filtering on ordinary text/plain offer
    tok_payload = ("ghp_" + "A1b2C3d4E5f6G7h8I9j0K1L2").encode()
    _SECRET_MARKERS.append(tok_payload)
    copy_text(hook, tok_payload, mime_type="text/plain")
    seq = wait_clip_event(ticket, inv, seq, "rejected_sensitive_payload")["offer_seq"]
    assert cliphist_entries() == entries3 and len(count_matching_entries(tok_payload)) == 0

    # 3e. Offer replacement during capture: Offer A holds pipe open while Offer B (sensitive) arrives.
    seq_before_race = seq
    hold_ready = RUNTIME / f"clip-hold-{uuid.uuid4().hex[:8]}.ready"
    hold_fifo = RUNTIME / f"clip-hold-{uuid.uuid4().hex[:8]}.fifo"
    race_a = new_marker("race-offer-a")
    race_b = new_marker("race-offer-b-sens")
    proc_a = copy_multi_mime(hook, race_a, ["text/plain"], hold_ready=hold_ready, hold_fifo=hold_fifo)
    eventually(lambda: hold_ready.is_file(), 15, interval=0.05)
    copy_multi_mime(hook, race_b, ["text/plain", "application/x-passwordManagerHint"], reap_prev=False)
    ev_b = wait_clip_event(ticket, inv, seq_before_race, "rejected_sensitive_mime")
    with os.fdopen(os.open(hold_fifo, os.O_WRONLY | os.O_NONBLOCK), "wb") as rel:
        rel.write(b"+")
    ev_a = wait_clip_event(ticket, inv, seq_before_race, "stored")
    assert ev_a["offer_seq"] < ev_b["offer_seq"], (ev_a, ev_b)
    seq = max(ev_a["offer_seq"], ev_b["offer_seq"])
    _reap_copy_proc(proc_a)
    hold_ready.unlink(missing_ok=True)
    hold_fifo.unlink(missing_ok=True)
    entries4 = cliphist_entries()
    assert len(entries4) == 3 and cliphist_decode(entries4[0][0]) == race_a
    assert len(count_matching_entries(race_b)) == 0

    # 4. Pause barrier & truthful clear in guest (including in-flight Wayland hold).
    hold_p_ready = RUNTIME / f"clip-pause-hold-{uuid.uuid4().hex[:8]}.ready"
    hold_p_fifo = RUNTIME / f"clip-pause-hold-{uuid.uuid4().hex[:8]}.fifo"
    in_flight_paused = new_marker("inflight-paused")
    proc_pause_hold = copy_multi_mime(
        hook, in_flight_paused, ["text/plain"], hold_ready=hold_p_ready, hold_fifo=hold_p_fifo,
    )
    eventually(lambda: hold_p_ready.is_file(), 15, interval=0.05)
    pause_on = json.loads(subprocess.check_output([str(CLIPBOARD_CLI), "pause", "on"], env=ENV, text=True, timeout=15))
    assert pause_on.get("ok") is True and pause_on.get("paused") is True
    with os.fdopen(os.open(hold_p_fifo, os.O_WRONLY | os.O_NONBLOCK), "wb") as rel:
        rel.write(b"+")
    seq = wait_clip_event(ticket, inv, seq, "rejected_paused")["offer_seq"]
    _reap_copy_proc(proc_pause_hold)
    hold_p_ready.unlink(missing_ok=True)
    hold_p_fifo.unlink(missing_ok=True)
    assert cliphist_entries() == entries4 and len(count_matching_entries(in_flight_paused)) == 0

    p_paused = new_marker("paused")
    copy_text(hook, p_paused)
    seq = wait_clip_event(ticket, inv, seq, "rejected_paused")["offer_seq"]
    assert cliphist_entries() == entries4 and len(count_matching_entries(p_paused)) == 0

    pause_off = json.loads(subprocess.check_output([str(CLIPBOARD_CLI), "pause", "off"], env=ENV, text=True, timeout=15))
    assert pause_off.get("ok") is True and pause_off.get("paused") is False
    p_resumed = new_marker("resumed")
    copy_text(hook, p_resumed)
    seq = wait_clip_event(ticket, inv, seq, "stored")["offer_seq"]
    entries5 = cliphist_entries()
    assert len(entries5) == 4 and cliphist_decode(entries5[0][0]) == p_resumed

    clear_res = json.loads(subprocess.check_output([str(CLIPBOARD_CLI), "clear"], env=ENV, text=True, timeout=15))
    assert clear_res.get("ok") is True and clear_res.get("cleared") is True
    assert cliphist_entries() == []

    p_post_clear = new_marker("post-clear")
    copy_text(hook, p_post_clear)
    seq = wait_clip_event(ticket, inv, seq, "stored")["offer_seq"]
    assert len(cliphist_entries()) == 1 and cliphist_decode(cliphist_entries()[0][0]) == p_post_clear

    sens_check = subprocess.run(
        [str(PRIVACY_SCRIPT), "check-watch"],
        env={**clip_env(hook), "CLIPBOARD_STATE": "sensitive"},
        capture_output=True,
        timeout=30,
    )
    assert sens_check.returncode == 1

    # 5. Competing same-UID caller (even with copied display env) cannot control admitted watcher.
    copied_env = {**ENV, "WAYLAND_DISPLAY": hook["WAYLAND_DISPLAY"],
                  "HYPRLAND_INSTANCE_SIGNATURE": hook["HYPRLAND_INSTANCE_SIGNATURE"]}
    assert direct("stop-clipboard-text", ticket, env=copied_env)["result"] == "wrong-owner"
    assert direct("prepare-clipboard-text", ticket, env=copied_env)["result"] == "wrong-owner"
    assert direct("start-clipboard-text", ticket, env=copied_env)["result"] == "wrong-owner"
    assert_watcher_unchanged(manager, ticket, watcher, "competing-caller")
    log("GPS_CLIPBOARD_INITIAL_OK", ticket=ticket, item_ids=[id1, id2, id1_re],
        cli_count=cli_count, last_seq=seq, privacy_filtered=True,
        offer_race_verified=True, pause_clear_verified=True, competing_denied=True)
    return {"watcher": watcher, "foreign_clip": foreign_clip, "seq": seq}


def verify_survives_main_restart(manager, ticket, hook, clip_state, phase):
    assert_watcher_unchanged(manager, ticket, clip_state["watcher"], phase)
    if phase == "after-start-main":
        inv = clip_state["watcher"]["invocation"]
        p3 = new_marker("main-restart")
        copy_text(hook, p3)
        ev = wait_clip_event(ticket, inv, clip_state["seq"], "stored")
        clip_state["seq"] = ev["offer_seq"]
        entries = cliphist_entries()
        assert cliphist_decode(entries[0][0]) == p3
        log("GPS_CLIPBOARD_MAIN_RESTART_SURVIVED", ticket=ticket,
            pid=clip_state["watcher"]["pid"], item_id=entries[0][0], offer_seq=ev["offer_seq"])


def exercise_post_main(manager, ticket, hook, main, island, clip_state, foreign_device_pid, foreign_device, app_probe, app):
    from accept_island import owned as island_owned, start as island_start, stop as island_stop
    from accept_main import facts as main_facts

    watcher = clip_state["watcher"]
    foreign_clip = clip_state["foreign_clip"]
    inv = watcher["invocation"]

    # 4. Island stop + restart does not terminate clipboard watcher.
    island_stop(manager, ticket, island)
    assert_watcher_unchanged(manager, ticket, watcher, "after-island-stop")
    island = island_start(manager, ticket)
    island_owned(manager, ticket, island)
    assert_watcher_unchanged(manager, ticket, watcher, "after-island-restart")
    p4 = new_marker("island-restart")
    copy_text(hook, p4)
    ev4 = wait_clip_event(ticket, inv, clip_state["seq"], "stored")
    clip_state["seq"] = ev4["offer_seq"]
    entries4 = cliphist_entries()
    assert cliphist_decode(entries4[0][0]) == p4
    log("GPS_CLIPBOARD_ISLAND_RESTART_SURVIVED", ticket=ticket, pid=watcher["pid"],
        item_id=entries4[0][0], offer_seq=ev4["offer_seq"])

    # 5. Helper stop affects only its own processes.
    stop(manager, ticket, watcher)
    assert identity(foreign_clip["pid"]) == foreign_clip
    assert main_facts(manager, ticket) == main
    assert island_owned(manager, ticket, island)["pid"] == island["pid"]
    assert identity(foreign_device_pid) == foreign_device
    assert app is None or app_probe() == app

    # 9. Stale starts cannot activate after successful stop.
    owner_request("start-clipboard-text", "stale-clipboard-text", ticket, watcher["permit"])
    assert not manager.try_call("start", clipboard_unit(ticket))
    assert manager.component_drained(clipboard_unit(ticket), watcher["cgroup"])

    # Restart explicitly, then 6. inject helper crash (SIGKILL) and verify Main + Island stay up.
    watcher2 = start(manager, ticket)
    assert watcher2["invocation"] != watcher["invocation"] and watcher2["pid"] != watcher["pid"]
    fd = os.pidfd_open(watcher2["pid"])
    try:
        assert native_identity(manager, ticket)["pid"] == watcher2["pid"]
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)
    unit = clipboard_unit(ticket)
    assert eventually(lambda: state(manager, unit) == "failed", 15)
    assert manager.component_drained(unit, watcher2["cgroup"])
    failure = manager.properties(unit, "Result", "ExecMainStatus", "NRestarts", "InvocationID")
    assert failure == dict(Result="signal", ExecMainStatus="9", NRestarts="0",
                           InvocationID=watcher2["invocation"]), failure
    # Direct systemd start cannot replay consumed permit after crash.
    manager.try_call("start", unit)
    eventually(lambda: state(manager, unit) == "failed", 20, interval=0.25)
    assert manager.component_drained(unit, watcher2["cgroup"])
    assert main_facts(manager, ticket) == main
    assert island_owned(manager, ticket, island)["pid"] == island["pid"]
    assert identity(foreign_clip["pid"]) == foreign_clip
    log("GPS_CLIPBOARD_CRASH_ISOLATED", ticket=ticket, failure=failure,
        main_pid=int(main["MainPID"]), island_pid=island["pid"])

    # 7. Explicit helper restart restores operation.
    stop(manager, ticket, None)
    watcher3 = start(manager, ticket)
    inv3 = watcher3["invocation"]
    p5 = new_marker("explicit-restart")
    copy_text(hook, p5)
    ev5 = wait_clip_event(ticket, inv3, 0, "stored")
    entries5 = cliphist_entries()
    assert cliphist_decode(entries5[0][0]) == p5
    assert count_gps_clipboard_procs() == 1
    clear_clipboard(hook)
    wait_clip_event(ticket, inv3, ev5["offer_seq"], "selection_cleared")
    log("GPS_CLIPBOARD_EXPLICIT_RESTART_OK", ticket=ticket, pid=watcher3["pid"],
        invocation=watcher3["invocation"], item_id=entries5[0][0], offer_seq=ev5["offer_seq"])
    return island, {**clip_state, "watcher": watcher3, "seq": ev5["offer_seq"] + 1}


def exercise_corrupt_lease_stop(manager, ticket):
    """Verify a corrupt clipboard lease does not block authorized GPS session teardown."""
    with Slot() as slot:
        slot_dir = slot.path
    lease_file = slot_dir / f"clipboard-text-{ticket}.json"
    tmp = slot_dir / f"corrupt-{uuid.uuid4().hex}.tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write("{corrupt-lease-json")
    os.replace(tmp, lease_file)

    res = owner_request("stop", "unknown", ticket)
    assert "clipboard-bookkeeping" in res.get("detail", ""), res
    assert manager.drained()
    assert no_gps_clipboard_procs()
    assert direct("status")["phase"] == "closing"
    # Repair the corrupt lease and verify stop completes cleanly afterward.
    lease_file.unlink(missing_ok=True)
    owner_request("stop", "stopped", ticket)
    log("GPS_CLIPBOARD_CORRUPT_LEASE_TEARDOWN_OK", ticket=ticket, drained=True)


def after_session(manager, ticket, watcher, gate):
    unit = clipboard_unit(ticket)
    assert manager.component_drained(unit, watcher["cgroup"] if watcher else None)
    if watcher is not None:
        assert not Path(f'/proc/{watcher["pid"]}').exists()
    assert no_gps_clipboard_procs()
    assert direct("start-clipboard-text", ticket)["result"] == "wrong-owner"
    assert not manager.try_call("start", unit)
    assert no_gps_clipboard_procs()
    log(gate, ticket=ticket, drained=True, procs_absent=True)


def request_rollback_socket():
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(35)
        peer.connect(str(ROLLBACK_SOCK))
        peer.sendall(b'{"action":"rollback"}\n')
        data = b""
        while b"\n" not in data:
            chunk = peer.recv(4096)
            if not chunk:
                break
            data += chunk
        return json.loads(data.decode("utf-8").strip())


def exercise_early_rollback(manager, ticket):
    """Test unauthorized rollback rejection, active-watcher rollback refusal, and valid-owner fencing."""
    ready = RUNTIME / "clipboard-rollback-ready"

    # 1. Unauthorized same-UID caller in user@4242.service/app.slice must be rejected.
    unauth = subprocess.run(
        ["/usr/bin/systemd-run", "--user", "--wait", "--collect", "--quiet",
         "--property=Slice=app.slice",
         "/usr/bin/python3", "-c",
         "import json, socket; s = socket.socket(socket.AF_UNIX); "
         "s.connect('/run/gps-clipboard-rollback.sock'); s.sendall(b'{}'); "
         "print(s.recv(4096).decode().strip())"],
        env=ENV, capture_output=True, text=True, timeout=20,
    )
    assert unauth.returncode == 0, unauth
    unauth_reply = json.loads(unauth.stdout.strip())
    assert unauth_reply.get("ok") is False and unauth_reply.get("error") == "unauthorized", unauth_reply
    assert not ROLLBACK_FENCE.exists()

    # 2. Authorized driver requesting rollback while watcher is STILL ACTIVE must fail drain & not report ready.
    early = request_rollback_socket()
    assert early.get("ok") is False and early.get("drained") is False and early.get("disabled") is True, early
    assert not ready.exists()
    assert ROLLBACK_FENCE.is_file() and ROLLBACK_FENCE.stat().st_uid == 0

    # 3. Valid live compositor owner is now fenced by ROLLBACK_FENCE.
    owner_request("prepare-clipboard-text", "disabled", ticket)
    log("GPS_CLIPBOARD_EARLY_ROLLBACK_REFUSED", ticket=ticket, unauthorized_rejected=True, valid_owner_fenced=True)


def verify_no_secret_leaks(ticket):
    for p in RUNTIME.glob("gps-clip-events-*.jsonl"):
        blob = p.read_bytes()
        for marker in _SECRET_MARKERS:
            assert marker not in blob, "synthetic clipboard marker leaked to clipboard event log"


def verify_rollback(manager, ticket):
    # Retry rollback after earlier active-watcher attempt (ROLLBACK_FENCE already exists -> resumable).
    assert no_gps_clipboard_procs() and manager.drained()
    res = request_rollback_socket()
    assert res == {"ok": True, "disabled": True, "drained": True}, res
    ready = RUNTIME / "clipboard-rollback-ready"
    assert ready.is_file() and ready.read_text().strip() == "disabled"
    assert ROLLBACK_FENCE.stat().st_uid == 0
    # Idempotent second retry also succeeds cleanly.
    res2 = request_rollback_socket()
    assert res2 == {"ok": True, "disabled": True, "drained": True}, res2
    refused = subprocess.run(
        ["/usr/bin/python3", str(HERE / "launch.py"), "pre", "a" * 32],
        env=ENV, text=True, capture_output=True, timeout=12,
    )
    assert refused.returncode and "disabled after rollback" in refused.stderr, refused
    assert direct("prepare-clipboard-text", ticket)["result"] == "wrong-owner"
    assert no_gps_clipboard_procs() and manager.drained()
    verify_no_secret_leaks(ticket)
    log("GPS_CLIPBOARD_ROLLBACK", ticket=ticket, disabled=True, drained=True, procs_absent=True,
        resumable_verified=True, zero_secret_leaks=True)
