"""Owner-authorized clipboard text-watcher lifecycle for the disposable guest."""

import os
from pathlib import Path
import re
import subprocess
import time
import uuid

from control import ENV, Refused, cgroup, reply, session_unit

BINARY = Path("/fixture/clipboard/gps-clip-watch")
STORE = Path("/fixture/gps/scripts/gps-clip-store")
ROLLBACK_FENCE = Path("/fixture/clipboard/disabled")
NATIVE_FIELDS = ("ActiveState", "MainPID", "ControlGroup", "InvocationID")
ALLOWED_GATES = (None, "before-exec", "before-connect", "after-connect")


def token(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) is not None


def clipboard_unit(ticket):
    return f"gps-clipboard-text@{ticket}.service"


def lease(slot, ticket):
    record = slot.read_record(f"clipboard-text-{ticket}.json")
    if record is not None:
        if (not isinstance(record, dict)
                or record.get("phase") not in ("reserved", "pending", "committed", "revoked")
                or not token(record.get("permit"))):
            raise Refused("invalid clipboard-text permit")
        job = record.get("job")
        if job is not None and (type(job) is not int or job <= 0):
            raise Refused("invalid clipboard-text permit job")
        inv = record.get("invocation")
        if inv is not None and not token(inv):
            raise Refused("invalid clipboard-text permit invocation")
    return record


def revoke(slot, ticket):
    record = lease(slot, ticket)
    if record is not None:
        record = {
            **record,
            "phase": "revoked",
            "uncertain": (record["phase"] == "pending"
                          or record.get("stop_in_flight", False)
                          or record.get("uncertain", False)),
        }
        slot.save_record(f"clipboard-text-{ticket}.json", record)
    return record


def dispatch_record(slot, permit):
    record = slot.read_record(f"clipboard-text-dispatch-{permit}.json")
    if record is not None and (not isinstance(record, dict)
                               or type(record.get("pid")) is not int or record["pid"] <= 1
                               or not token(record.get("invocation"))):
        raise Refused("invalid clipboard-text dispatch record")
    return record


def mark(manager, event):
    if getattr(manager, "timing", None) is not None:
        manager.timing[event] = time.monotonic_ns()


def process_start(pid):
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])


def native_identity(manager, ticket):
    unit = clipboard_unit(ticket)
    native = manager.properties(unit, *NATIVE_FIELDS)
    invocation = native["InvocationID"]
    pid = int(native["MainPID"])
    if native["ActiveState"] != "active" or not pid or not token(invocation):
        return None
    proc = Path(f"/proc/{pid}")
    try:
        started = process_start(pid)
        cmdline = proc.joinpath("cmdline").read_bytes().split(b"\0")
        if (len(cmdline) != 6
                or cmdline[0] != os.fsencode(BINARY)
                or cmdline[1] != b"--wayland-fd"
                or not re.fullmatch(rb"[0-9]+", cmdline[2])
                or int(cmdline[2]) < 3
                or cmdline[3] != b"--store"
                or cmdline[4] != os.fsencode(STORE)
                or cmdline[5] != b""):
            return None
        if proc.joinpath("exe").readlink() != BINARY or cgroup(pid) != native["ControlGroup"]:
            return None
        env = proc.joinpath("environ").read_bytes().split(b"\0")
        if (f"INVOCATION_ID={invocation}".encode() not in env
                or f"GPS_CLIPBOARD_TICKET={ticket}".encode() not in env
                or b"GPS_SUPERVISED_CLIPBOARD_TEXT=1" not in env):
            return None
        if any(item.startswith((b"WAYLAND_DISPLAY=", b"WAYLAND_SOCKET=")) for item in env):
            return None
        if process_start(pid) != started or manager.properties(unit, *NATIVE_FIELDS) != native:
            return None
    except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
        return None
    return dict(pid=pid, invocation=invocation, cgroup=native["ControlGroup"], started=started)


def lifecycle(slot, manager, state, action, invocation):
    ticket = state["ticket"]
    if state["phase"] != "open" or manager.properties(session_unit(ticket), "ActiveState")["ActiveState"] != "active":
        return reply("stale")
    unit = clipboard_unit(ticket)
    record_path = f"clipboard-text-{ticket}.json"
    if action == "stop-clipboard-text":
        if invocation is not None:
            return reply("invalid")
        lease_err = None
        record = None
        try:
            record = revoke(slot, ticket)
        except (Refused, OSError, ValueError, KeyError, TypeError) as exc:
            lease_err = str(exc)
        mark(manager, "clipboard_revoked_ns")
        if record is None and lease_err is None:
            if manager.component_drained(unit, None):
                return reply("clipboard-text-stopped")
            record = {"permit": uuid.uuid4().hex, "phase": "revoked", "uncertain": False}
        group = manager.properties(unit, "ControlGroup")["ControlGroup"]
        if record is not None:
            slot.save_record(record_path, {**record, "stop_in_flight": True})
        manager.call("--job-mode=replace-irreversibly", "stop", unit)
        if record is not None:
            slot.save_record(record_path, {**record, "stop_in_flight": False})
        if not manager.component_drained(unit, group):
            return reply("unknown", detail="clipboard-text native drain unverified")
        mark(manager, "clipboard_native_drained_ns")
        if lease_err is not None:
            return reply("unknown", detail=f"clipboard-text lease error: {lease_err}")
        if record["uncertain"]:
            return reply("unknown", detail="previous clipboard-text job submission was not acknowledged")
        slot.save_record(record_path, None)
        mark(manager, "clipboard_stop_final_ns")
        return reply("clipboard-text-stopped")
    if ROLLBACK_FENCE.exists():
        return reply("disabled")
    record = lease(slot, ticket)
    if action == "prepare-clipboard-text":
        if record is not None or not manager.component_drained(unit, None):
            return reply("stop-clipboard-text-first")
        if invocation not in ALLOWED_GATES:
            return reply("invalid")
        permit = uuid.uuid4().hex
        slot.save_record(record_path, {
            "permit": permit,
            "phase": "reserved",
            "gate": invocation,
            "job": None,
            "invocation": None,
        })
        mark(manager, "clipboard_reserved_ns")
        return reply("clipboard-text-prepared", permit=permit)
    if action != "start-clipboard-text" or not record or record["phase"] != "reserved" or invocation != record["permit"]:
        return reply("stale-clipboard-text")

    pending = {**record, "phase": "pending", "job": None, "invocation": None}
    slot.save_record(record_path, pending)
    try:
        job_id = manager.start_job(unit)
    except (OSError, Refused, subprocess.SubprocessError) as exc:
        slot.save_record(record_path, {**pending, "phase": "revoked", "uncertain": True})
        return reply("unknown", detail=str(exc))
    mark(manager, "clipboard_start_acknowledged_ns")

    # Bind the permit strictly to the submitted native job and its InvocationID.
    props = manager.properties(unit, "ActiveState", "SubState", "InvocationID")
    native_inv = props.get("InvocationID")
    active_jobs = manager.jobs()
    bound_job_matches = active_jobs.get(unit) == str(job_id)
    if (not token(native_inv)
            or props.get("ActiveState") not in ("activating", "active")
            or (props.get("ActiveState") == "activating" and not bound_job_matches)):
        slot.save_record(record_path, {
            **pending,
            "phase": "revoked",
            "uncertain": True,
            "job": job_id,
            "invocation": native_inv if token(native_inv) else None,
        })
        return reply("stale-clipboard-text", detail="clipboard-text job did not remain active for invocation binding")

    slot.save_record(record_path, {
        **pending,
        "phase": "committed",
        "job": job_id,
        "invocation": native_inv,
    })
    mark(manager, "clipboard_committed_ns")
    return reply("submitted", job=job_id, invocation=native_inv)
