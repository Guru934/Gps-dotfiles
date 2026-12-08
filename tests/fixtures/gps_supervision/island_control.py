"""Owner-authorized Island lifecycle, IPC and D-Bus identity for the guest."""

import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

from control import ENV, RUNTIME, Refused, cgroup, reply, session_unit

BINARY = Path("/fixture/island/quickshell")
ROLLBACK_FENCE = BINARY.with_suffix(".disabled")
CONFIG = Path("/fixture/gps/island/IslandProduction.qml")
NAME = "org.freedesktop.Notifications"
BUS_ADDRESS = f"unix:path={RUNTIME}/bus"
NATIVE_FIELDS = ("ActiveState", "MainPID", "ControlGroup", "InvocationID")
READ_ACTIONS = {"status", "history", "focusState", "notifyStatus"}
OWNER_ACTIONS = READ_ACTIONS | {"pin", "unpin"}


def token(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) is not None


def island_unit(ticket):
    return f"gps-island@{ticket}.service"


def lease(slot, ticket):
    record = slot.read_record(f"island-{ticket}.json")
    if record is not None and (record["phase"] not in ("reserved", "pending", "committed", "revoked")
                               or not token(record["permit"])):
        raise Refused("invalid Island permit")
    return record


def revoke(slot, ticket):
    record = lease(slot, ticket)
    if record is not None:
        # A controller can die between sending StartUnit and hearing back.
        # Keep the fence even across a successful native drain in that case.
        record = {**record, "phase": "revoked",
                  "uncertain": (record["phase"] == "pending" or record.get("stop_in_flight", False)
                                or record.get("uncertain", False))}
        slot.save_record(f"island-{ticket}.json", record)
    return record


def dispatch_record(slot, permit):
    record = slot.read_record(f"island-dispatch-{permit}.json")
    if record is not None and (type(record["pid"]) is not int or record["pid"] <= 1
                               or not token(record["invocation"])):
        raise Refused("invalid Island dispatch record")
    return record


def notification_drained(slot, record):
    # The foreground launcher publishes before exec. After native drain, no
    # process from this permit can publish late or open another connection.
    dispatch = dispatch_record(slot, record["permit"]) if record else None
    if dispatch is None:
        return True
    return wait_bus_disconnect(dispatch["pid"])


def mark(manager, event):
    if manager.timing is not None:
        manager.timing[event] = time.monotonic_ns()


def lifecycle(slot, manager, state, action, invocation):
    ticket = state["ticket"]
    if state["phase"] != "open" or manager.properties(session_unit(ticket), "ActiveState")["ActiveState"] != "active":
        return reply("stale")
    unit = island_unit(ticket)
    record_path = f"island-{ticket}.json"
    if action == "island-ipc":
        expected, method = invocation
        if method not in OWNER_ACTIONS:
            return reply("invalid")
        record = lease(slot, ticket)
        dispatch = dispatch_record(slot, record["permit"]) if record and record["phase"] == "committed" else None
        if dispatch is None or dispatch["invocation"] != expected:
            return reply("stale-island")
        try:
            return reply("island-replied", output=ipc(manager, state, method, expected))
        except Refused as error:
            return reply("stale-island", detail=str(error))
    if action == "stop-island":
        if invocation not in (None, "before-stop", "after-stop"):
            return reply("invalid")
        record = revoke(slot, ticket)
        mark(manager, "island_revoked_ns")
        if record is None:
            if manager.component_drained(unit, None):
                return reply("island-stopped")
            record = {"permit": uuid.uuid4().hex, "phase": "revoked", "uncertain": False}
        if invocation == "before-stop":
            from island_barrier import hold
            hold("before-stop", record["permit"])
        group = manager.properties(unit, "ControlGroup")["ControlGroup"]
        slot.save_record(record_path, {**record, "stop_in_flight": True})
        manager.call("--job-mode=replace-irreversibly", "stop", unit)
        if invocation == "after-stop":
            from island_barrier import hold
            hold("after-stop", record["permit"])
        slot.save_record(record_path, {**record, "stop_in_flight": False})
        if not manager.component_drained(unit, group):
            return reply("unknown", detail="Island native drain unverified")
        mark(manager, "island_native_drained_ns")
        if not notification_drained(slot, record):
            return reply("unknown", detail="Island bus disconnect unverified")
        mark(manager, "island_bus_drained_ns")
        if record["uncertain"]:
            return reply("unknown", detail="previous Island job submission was not acknowledged")
        slot.save_record(record_path, None)
        mark(manager, "island_stop_final_ns")
        return reply("island-stopped")
    record = lease(slot, ticket)
    if action == "prepare-island":
        if record is not None or not manager.component_drained(unit, None):
            return reply("stop-island-first")
        if invocation not in (None, "hold-qml", "before-exec", "after-submit",
                              "before-registration", "during-registration", "after-registration"):
            return reply("invalid")
        permit = uuid.uuid4().hex
        slot.save_record(record_path, {"permit": permit, "phase": "reserved", "gate": invocation})
        mark(manager, "island_reserved_ns")
        return reply("island-prepared", permit=permit)
    if action != "start-island" or not record or record["phase"] != "reserved" or invocation != record["permit"]:
        return reply("stale-island")
    slot.save_record(record_path, {**record, "phase": "pending"})
    manager.call("--no-block", "--job-mode=fail", "start", unit)
    mark(manager, "island_start_acknowledged_ns")
    if record["gate"] == "after-submit":
        from island_barrier import hold
        hold("after-submit", record["permit"])
    slot.save_record(record_path, {**record, "phase": "committed"})
    mark(manager, "island_committed_ns")
    return reply("submitted")


def process_start(pid):
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])


def native_identity(manager, ticket):
    unit = island_unit(ticket)
    native = manager.properties(unit, *NATIVE_FIELDS)
    invocation = native["InvocationID"]
    pid = int(native["MainPID"])
    if native["ActiveState"] != "active" or not pid or not token(invocation):
        return None
    proc = Path(f"/proc/{pid}")
    try:
        started = process_start(pid)
        argv = [os.fsencode(BINARY), b"--no-duplicate", b"--path", os.fsencode(CONFIG), b""]
        if (proc.joinpath("exe").readlink() != BINARY or proc.joinpath("cmdline").read_bytes().split(b"\0") != argv
                or cgroup(pid) != native["ControlGroup"]):
            return None
        env = proc.joinpath("environ").read_bytes().split(b"\0")
        if (f"INVOCATION_ID={invocation}".encode() not in env
                or f"GPS_ISLAND_TICKET={ticket}".encode() not in env):
            return None
        if process_start(pid) != started or manager.properties(unit, *NATIVE_FIELDS) != native:
            return None
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    return dict(pid=pid, invocation=invocation, cgroup=native["ControlGroup"], started=started)


def bus_daemon(address=BUS_ADDRESS):
    import dbus
    bus = dbus.bus.BusConnection(address)
    daemon = dbus.Interface(bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                          introspect=False), "org.freedesktop.DBus")
    return bus, daemon


def name_owner(daemon):
    import dbus
    try:
        return str(daemon.GetNameOwner(NAME, timeout=2))
    except dbus.DBusException as error:
        if error.get_dbus_name() != "org.freedesktop.DBus.Error.NameHasNoOwner":
            raise
        return None


def wait_bus_disconnect(pid):
    import dbus
    bus = None
    try:
        bus, daemon = bus_daemon()
        deadline = time.monotonic() + 4
        while True:
            matches = []
            for name in daemon.ListNames(timeout=2):
                if not name.startswith(":"):
                    continue
                try:
                    if int(daemon.GetConnectionUnixProcessID(name, timeout=2)) == pid:
                        matches.append(name)
                except dbus.DBusException as error:
                    if error.get_dbus_name() != "org.freedesktop.DBus.Error.NameHasNoOwner":
                        raise
            if not matches:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
    except dbus.DBusException as error:
        raise Refused(f"could not verify Island D-Bus disconnect: {error}") from error
    finally:
        if bus is not None:
            bus.close()


def notification_owner(manager, ticket, expected=None):
    import dbus
    bus, daemon = bus_daemon()
    try:
        unique = name_owner(daemon)
        if unique is None:
            return {"state": "unowned"}
        try:
            pid = int(daemon.GetConnectionUnixProcessID(unique, timeout=2))
            uid = int(daemon.GetConnectionUnixUser(unique, timeout=2))
        except dbus.DBusException as error:
            if error.get_dbus_name() != "org.freedesktop.DBus.Error.NameHasNoOwner":
                raise
            return {"state": "changed"}
        identity = native_identity(manager, ticket)
        if name_owner(daemon) != unique:
            return {"state": "changed"}
        observed = dict(unique=unique, pid=pid, uid=uid)
        if (not identity or identity["pid"] != pid or uid != os.getuid()
                or expected is not None and identity["invocation"] != expected):
            return {"state": "foreign-or-stale", **observed}
        return {"state": "owned", **identity, **observed, "observed_ns": time.monotonic_ns()}
    finally:
        bus.close()


def ipc(manager, state, method, invocation=None, arguments=()):
    ticket = state["ticket"]
    identity = native_identity(manager, ticket)
    if identity is None or invocation is not None and invocation != identity["invocation"]:
        raise Refused("Island invocation is unavailable")
    # The QML target itself includes the native invocation. A recycled PID
    # cannot dispatch a delayed request to a different Island invocation.
    env = {**ENV, "WAYLAND_DISPLAY": state["sockets"]["display"], "LC_CTYPE": "C.UTF-8"}
    process = subprocess.run([BINARY, "ipc", "--pid", str(identity["pid"]),
                              "call", f'island_{identity["invocation"]}', method, *arguments],
                             env=env, capture_output=True, text=True, timeout=20)
    output = process.stdout.strip()
    if process.returncode:
        raise Refused(f"Island IPC unavailable ({process.returncode}): {process.stderr.strip() or output}")
    if native_identity(manager, ticket) != identity:
        raise Refused("Island invocation changed during IPC")
    # QuickShell 0.3.2's client returns zero after a successful connection
    # even when the command itself returns an error. Check the payload too.
    if method in {"pin", "unpin"}:
        if output:
            raise Refused(f"Island IPC rejected {method}: {output}")
    elif method == "status":
        if not output.startswith("state: "):
            raise Refused(f"Island IPC returned no state: {output}")
    else:
        try:
            data = json.loads(output)
        except ValueError as error:
            raise Refused(f"Island IPC returned invalid {method} data: {output}") from error
        if not isinstance(data, dict):
            raise Refused(f"Island IPC returned invalid {method} data")
        if method == "notifyStatus":
            data["activeOwner"] = notification_owner(manager, ticket, identity["invocation"])["state"] == "owned"
            return json.dumps(data)
    return output
