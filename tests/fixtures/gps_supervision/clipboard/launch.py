"""Consume one invocation-bound start permit, validate Wayland FD, then exec watcher."""

import json
import os
import socket
import stat
import struct
import sys
import time

sys.path.insert(0, "/fixture")
from clipboard_control import BINARY, ROLLBACK_FENCE, STORE, clipboard_unit, lease, token
from control import ENV, RUNTIME, Manager, Refused, Slot, compositor, fixture_only, verify_dispatch


def admitted(ticket, pid, invocation):
    state = verify_dispatch(ticket, clipboard_unit(ticket), pid=pid, invocation=invocation)
    with Slot() as slot:
        record = lease(slot, ticket)
    if (not record or record["phase"] != "committed"
            or record.get("invocation") != invocation):
        raise Refused("clipboard-text start permit is unavailable")
    return state, record


def main(action, ticket):
    fixture_only()
    if ROLLBACK_FENCE.exists():
        raise Refused("supervised clipboard-text disabled after rollback")
    if not token(ticket) or not token(os.environ.get("INVOCATION_ID")):
        raise Refused("invalid clipboard-text dispatch identity")
    invocation = os.environ["INVOCATION_ID"]

    if action == "pre":
        with Slot() as slot:
            record = lease(slot, ticket)
            permit = record["permit"] if record else None
            deadline = time.monotonic() + 3
            while (record and record["permit"] == permit and record["phase"] == "pending"
                   and time.monotonic() < deadline):
                time.sleep(0.02)
                record = lease(slot, ticket)
        if (not record or record["phase"] != "committed"
                or record.get("invocation") != invocation):
            raise Refused("no invocation-bound clipboard-text start permit")
        if record.get("gate") == "before-exec":
            from clipboard_barrier import hold
            hold("before-exec", permit, invocation)
            with Slot() as slot:
                after = lease(slot, ticket)
            if (ROLLBACK_FENCE.exists() or not after or after["permit"] != permit
                    or after["phase"] != "committed" or after.get("invocation") != invocation):
                raise Refused("clipboard-text start permit revoked before exec")
        return

    if action != "start":
        raise Refused("unknown clipboard-text dispatch")

    entered_ns = time.monotonic_ns()
    state = verify_dispatch(ticket, clipboard_unit(ticket))
    with Slot() as slot:
        record = lease(slot, ticket)
        if not record:
            raise Refused("no clipboard-text start permit")
        permit = record["permit"]
        deadline = time.monotonic() + 3
        while (record and record["permit"] == permit and record["phase"] == "pending"
               and time.monotonic() < deadline):
            time.sleep(0.02)
            record = lease(slot, ticket)
        if (not record or record["permit"] != permit or record["phase"] != "committed"
                or record.get("invocation") != invocation):
            raise Refused("clipboard-text start permit was revoked or bound to another invocation")
        with os.fdopen(slot._file(f"clipboard-text-used-{permit}", os.O_WRONLY | os.O_CREAT | os.O_EXCL), "w") as marker:
            marker.write(invocation)
        slot.save_record(f"clipboard-text-dispatch-{permit}.json", {"pid": os.getpid(), "invocation": invocation})

    if record.get("gate") == "before-connect":
        from clipboard_barrier import hold
        hold("before-connect", permit, invocation)
        if ROLLBACK_FENCE.exists() or admitted(ticket, os.getpid(), invocation) != (state, record):
            raise Refused("clipboard-text admission changed during startup")

    display = state["sockets"]
    sock_path = RUNTIME / display["display"]
    before = sock_path.lstat()
    if (not stat.S_ISSOCK(before.st_mode) or before.st_uid != 4242
            or [before.st_dev, before.st_ino] != display["identities"][0]):
        raise Refused("wayland socket identity mismatch before connect")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(2)
        sock.connect(str(sock_path))
        sock.settimeout(None)
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        peer_pid, peer_uid, _ = struct.unpack("3i", creds)
        after = sock_path.lstat()
        owner_now = compositor(Manager())
        if (peer_pid != state["owner"]["pid"] or peer_uid != 4242
                or owner_now != state["owner"]
                or not os.path.samestat(before, after)):
            raise Refused("wayland socket peer replaced during connect")
        if ROLLBACK_FENCE.exists() or admitted(ticket, os.getpid(), invocation) != (state, record):
            raise Refused("clipboard-text admission changed after connect")
        if record.get("gate") == "after-connect":
            from clipboard_barrier import hold
            hold("after-connect", permit, invocation)
        os.set_inheritable(sock.fileno(), True)
    except Exception:
        sock.close()
        raise

    env = {
        **ENV,
        "INVOCATION_ID": invocation,
        "GPS_ROOT": "/fixture/gps",
        "GPS_CLIPBOARD_TICKET": ticket,
        "GPS_SUPERVISED_CLIPBOARD_TEXT": "1",
        "GPS_CLIP_EVENT_LOG": str(RUNTIME / f"gps-clip-events-{ticket}.jsonl"),
        "LC_CTYPE": "C.UTF-8",
    }
    print("GPS_CLIPBOARD_TEXT_EXEC", json.dumps(dict(
        ticket=ticket, pid=os.getpid(), invocation=invocation,
        wayland_fd=sock.fileno(),
        entered_ns=entered_ns, exec_requested_ns=time.monotonic_ns())), flush=True)
    os.execve(BINARY, [str(BINARY), "--wayland-fd", str(sock.fileno()), "--store", str(STORE)], env)


def _record_refusal(ticket, error):
    if not token(ticket):
        return
    try:
        log_path = RUNTIME / f"gps-clip-events-{ticket}.jsonl"
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write("GPS_CLIP_LAUNCH_REFUSED " + json.dumps({
                "ticket": ticket,
                "invocation": os.environ.get("INVOCATION_ID", ""),
                "reason": str(error),
            }) + "\n")
    except OSError:
        pass


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (Refused, OSError, ValueError) as error:
        if len(sys.argv) >= 3:
            _record_refusal(sys.argv[2], error)
        sys.exit(f"Clipboard text-watcher launch refused: {error}")
