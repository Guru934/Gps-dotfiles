"""Exec the foreground payload and verify its admission before QML creates Island."""

import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, "/fixture")
from control import ENV, RUNTIME, Refused, Slot, fixture_only, verify_dispatch
from island_control import BINARY, CONFIG, ROLLBACK_FENCE, island_unit, lease, token


def admitted(ticket, pid, invocation):
    state = verify_dispatch(ticket, island_unit(ticket), pid=pid, invocation=invocation)
    with Slot() as slot:
        record = lease(slot, ticket)
    if not record or record["phase"] != "committed":
        raise Refused("Island start permit is unavailable")
    return state, record


def main(action, ticket, parent=None):
    fixture_only()
    if ROLLBACK_FENCE.exists():
        raise Refused("supervised Island disabled for QuickShell rollback")
    if not token(ticket) or not token(os.environ.get("INVOCATION_ID")):
        raise Refused("invalid Island dispatch identity")
    invocation = os.environ["INVOCATION_ID"]
    if action == "qml":
        pid = int(parent)
        # QuickShell launches the verifier as its direct child.
        if pid != os.getppid() or Path(f"/proc/{pid}/exe").readlink() != BINARY:
            raise Refused("unmanaged Island QML")
        _, record = admitted(ticket, pid, invocation)
        permit = record["permit"]
        with Slot() as slot, os.fdopen(slot._file(f"island-used-{permit}", os.O_RDONLY)) as marker:
            if marker.read() != invocation:
                raise Refused("Island start permit belongs to another invocation")
        if record["gate"] == "hold-qml":
            from island_barrier import hold
            hold("hold-qml", permit, invocation)
            if admitted(ticket, pid, invocation)[1] != record:
                raise Refused("Island admission changed during QML startup")
        return
    if action == "pre":
        with Slot() as slot:
            record = lease(slot, ticket)
        if record and record["phase"] in ("pending", "committed") and record["gate"] == "before-exec":
            from island_barrier import hold
            hold("before-exec", record["permit"], invocation)
        return
    if action != "start":
        raise Refused("unknown Island dispatch")
    entered_ns = time.monotonic_ns()
    state = verify_dispatch(ticket, island_unit(ticket))
    with Slot() as slot:
        record = lease(slot, ticket)
        if not record:
            raise Refused("no Island start permit")
        permit = record["permit"]
        deadline = time.monotonic() + 3
        while (record and record["permit"] == permit and record["phase"] == "pending"
               and time.monotonic() < deadline):
            time.sleep(0.02)
            record = lease(slot, ticket)
        if not record or record["permit"] != permit or record["phase"] != "committed":
            raise Refused("Island start was revoked")
        with os.fdopen(slot._file(f"island-used-{permit}", os.O_WRONLY | os.O_CREAT | os.O_EXCL), "w") as marker:
            marker.write(invocation)
        slot.save_record(f"island-dispatch-{permit}.json", {"pid": os.getpid(), "invocation": invocation})
    if ROLLBACK_FENCE.exists() or admitted(ticket, os.getpid(), invocation) != (state, record):
        raise Refused("Island admission changed during startup")
    display = state["sockets"]
    env = {
        **ENV, "INVOCATION_ID": invocation, "GPS_ISLAND_TICKET": ticket,
        "GPS_SUPERVISED_ISLAND": "1", "GPS_ROOT": "/fixture/gps", "GPS_DEBUG": "1",
        "WAYLAND_DISPLAY": display["display"], "HYPRLAND_INSTANCE_SIGNATURE": display["signature"],
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={RUNTIME}/bus",
        "QML_IMPORT_PATH": "/fixture/gps", "QML2_IMPORT_PATH": "/fixture/gps",
        "QT_QPA_PLATFORM": "wayland", "QT_QUICK_BACKEND": "software",
        "LC_CTYPE": "C.UTF-8", "QS_DISABLE_CRASH_HANDLER": "1",
    }
    if record["gate"] in ("before-registration", "during-registration", "after-registration"):
        from island_barrier import path
        env.update(LD_PRELOAD="/fixture/island/release-probe.so",
                   GPS_ISLAND_TEST_REGISTRATION=str(path(record["gate"], permit)),
                   GPS_ISLAND_TEST_REGISTRATION_STAGE=record["gate"])
    print("GPS_ISLAND_PAYLOAD_EXEC", json.dumps(dict(
        ticket=ticket, pid=os.getpid(), invocation=invocation, entered_ns=entered_ns,
        exec_requested_ns=time.monotonic_ns())), flush=True)
    os.execve(BINARY, [str(BINARY), "--no-duplicate", "--path", str(CONFIG)], env)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (Refused, OSError, ValueError) as error:
        sys.exit(f"Island launch refused: {error}")
