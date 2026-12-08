"""Consume one controller-issued start permit, then exec the real Main in place."""

import json
import os
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, "/fixture")
from control import ENV, MAIN_PROFILE, RUNTIME, Refused, Slot, role_unit, session_unit, verify_dispatch

ROOT = "/fixture/gps"
MAIN = Path("/fixture/main")


def stop_path():
    invocation = os.environ["INVOCATION_ID"]
    if not re.fullmatch(r"[0-9a-f]{32}", invocation):
        raise Refused("invalid native invocation")
    return RUNTIME / f"gps-main-stop-{invocation}"


def run(action, ticket):
    entered_ns = time.monotonic_ns()
    if not MAIN_PROFILE or not re.fullmatch(r"[0-9a-f]{32}", ticket):
        raise Refused("outside Main fixture")
    if action == "admit":
        verify_dispatch(ticket, session_unit(ticket))
        return
    if action != "main":
        raise Refused("unknown action")
    state = verify_dispatch(ticket, role_unit(ticket))
    permit = state.get("main_permit") or state.get("main_pending")
    if not isinstance(permit, str) or not re.fullmatch(r"[0-9a-f]{32}", permit):
        raise Refused("no Main start permit")
    with Slot() as slot:
        deadline = time.monotonic() + 2
        while True:
            state = slot.load()
            if state is None or state["ticket"] != ticket or state["phase"] != "open":
                raise Refused("Main start was revoked")
            if state.get("main_permit") == permit:
                break
            if state.get("main_pending") != permit or time.monotonic() >= deadline:
                raise Refused("Main start was not submitted")
            time.sleep(0.02)
        # A direct manager start cannot replay a permit already used, even
        # after the QuickShell process has crashed.
        fd = slot._file(f"main-{permit}", os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        os.close(fd)
    if verify_dispatch(ticket, role_unit(ticket)) != state:
        raise Refused("Main start permit was revoked")
    validated_ns = time.monotonic_ns()
    marker = stop_path()
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    display = state["sockets"]
    env = {
        **ENV,
        "PATH": "/fixture/main/bin:/usr/bin",
        "WAYLAND_DISPLAY": display["display"],
        "HYPRLAND_INSTANCE_SIGNATURE": display["signature"],
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={RUNTIME}/bus",
        "GPS_ROOT": ROOT, "GPS_SUPERVISED_MAIN": "1", "GPS_MAIN_TICKET": ticket,
        "GPS_MAIN_STOP_PATH": str(marker),
        "QML_IMPORT_PATH": ROOT, "QML2_IMPORT_PATH": ROOT,
        "QT_QPA_PLATFORM": "wayland", "QT_QUICK_BACKEND": "software",
        "LC_CTYPE": "C.UTF-8", "QS_DISABLE_CRASH_HANDLER": "1",
    }
    profile = (MAIN / "profile").read_text()
    run_id = (MAIN / "run-id").read_text()
    if profile in ("minimal", "real") and (RUNTIME / "gps-main-profile-warm").is_file():
        env["GPS_MAIN_PROFILE_WARM"] = "1"
    if profile == "acceptance":
        env["GPS_MAIN_MARKER"] = os.environ["INVOCATION_ID"][:6]
    binary = "/usr/bin/quickshell"
    config = str(MAIN / "minimal.qml") if profile == "minimal" else f"{ROOT}/shell.qml"
    argv = [binary, "--no-duplicate", "--path", config]
    if profile == "inert":
        binary = "/usr/bin/sleep"
        argv = [binary, "infinity"]
    # One record for the wrapper, after permit validation and just before exec.
    print("GPS_MAIN_PAYLOAD_EXEC", json.dumps(dict(
        run_id=run_id, clock="guest CLOCK_MONOTONIC", ticket=ticket, pid=os.getpid(),
        invocation=os.environ["INVOCATION_ID"], wrapper_entered_ns=entered_ns,
        dispatch_validated_ns=validated_ns, payload_exec_requested_ns=time.monotonic_ns())), flush=True)
    os.execve(binary, argv, env)


if __name__ == "__main__":
    try:
        run(*sys.argv[1:])
    except (Refused, OSError) as error:
        sys.exit(f"Main launch refused: {error}")
