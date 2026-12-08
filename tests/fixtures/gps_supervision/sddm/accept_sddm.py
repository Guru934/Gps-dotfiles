"""Acceptance driver for a real SDDM PAM login using guest-only credentials."""

import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys

sys.path[:0] = ["/fixture/graphical", "/fixture"]

from accept import (APP, COMPOSITOR, ENVELOPE, RUNTIME, Manager, cgroup, compositor,
                    direct, drained_role, eventually, event, fake_result, owner_request,
                    pass_case, prove_graphical_guest, role_unit, run, session_unit,
                    start_ready, state, sync_wayland, wait_hook, wayland_connection)

PACKAGED = Path("/usr/share/wayland-sessions")
HOOK_FILES = ("hypr-hook-control", "hook.json")
LOGIND = "org.freedesktop.login1"


def sessions():
    from dbus import Interface, SystemBus
    bus = SystemBus()
    manager = Interface(bus.get_object(LOGIND, "/org/freedesktop/login1"), LOGIND + ".Manager")
    for identifier, uid, user, seat, base in manager.ListSessions():
        if uid != 4242 and user != "sddm":
            continue
        props = Interface(bus.get_object(LOGIND, base), "org.freedesktop.DBus.Properties")
        try:
            values = props.GetAll(LOGIND + ".Session")
        except Exception as exc:
            if getattr(exc, "get_dbus_name", lambda: "")() in (
                    LOGIND + ".NoSuchSession", "org.freedesktop.DBus.Error.UnknownObject"):
                continue
            raise
        yield str(identifier), str(user), values


def greeter():
    return next(((sid, int(p["Leader"])) for sid, user, p in sessions()
                 if user == "sddm" and p["Class"] == "greeter" and p["Active"]), None)


def login_session():
    return next(((sid, props) for sid, user, props in sessions()
                 if user == "fixture" and props["Type"] == "wayland"
                 and props["Service"] == "sddm" and props["Active"]), None)


def show_login(hook, manager):
    sid, props = eventually(login_session, 40)
    assert sid == hook["XDG_SESSION_ID"], (sid, hook)
    assert str(props["Seat"][0]) == hook["XDG_SEAT"] == "seat0"
    assert str(props["VTNr"]) == hook["XDG_VTNR"] and int(props["VTNr"]) > 0
    assert props["Class"] == "user" and int(props["User"][0]) == 4242
    assert props["Scope"] == f"session-{sid}.scope"
    leader = int(props["Leader"])
    login_group = cgroup(leader)
    assert login_group.endswith("/" + str(props["Scope"]))
    bindings = manager.call("--plain", "--all", "--no-legend", "--full",
                            "list-units", "wayland-session-bindpid@*.service")
    observed = []
    for line in bindings.splitlines():
        unit, load, active, _ = line.split(None, 3)
        if load == "loaded" and active == "active":
            pid = int(unit.partition("@")[2].split(".")[0])
            group = cgroup(pid)
            if group == login_group:
                observed.append((unit, pid, group))
    assert len(observed) == 1, (bindings, login_group, observed)
    fields = ("Type", "Class", "Service", "Desktop", "Scope", "Leader", "VTNr", "State", "Active")
    print("LOGIND", sid, "seat0", {k: str(props[k]) for k in fields}, "scope", login_group,
          "uwsm_bind", observed)
    return sid


def metadata(manager):
    return manager.properties(COMPOSITOR, "ActiveState", "MainPID", "InvocationID",
                              "ControlGroup", "ExecStart", "DropInPaths", "Restart")


def process(pid):
    root = Path(f"/proc/{pid}")
    return {
        "pid": pid, "exe": str((root / "exe").readlink()), "group": cgroup(pid),
        "started": int((root / "stat").read_text().rsplit(")", 1)[1].split()[19]),
    }


def descendants_of_wrapper(native):
    pid = int(native["MainPID"])
    children = set()
    for task in Path(f"/proc/{pid}/task").iterdir():
        try:
            children.update(int(n) for n in (task / "children").read_text().split())
        except FileNotFoundError:
            continue
    results = []
    for child in children:
        try:
            facts = process(child)
            if facts["exe"] == "/usr/bin/Hyprland" and facts["group"] == native["ControlGroup"]:
                results.append(facts)
        except FileNotFoundError:
            continue
    return results


def display_probe(pid, hook):
    from uwsm_context import endpoints
    env = {**os.environ, **{k: hook[k] for k in (
        "HYPRLAND_INSTANCE_SIGNATURE", "WAYLAND_DISPLAY")}}
    sockets = endpoints(RUNTIME, pid, {"signature": hook["HYPRLAND_INSTANCE_SIGNATURE"],
                                       "display": hook["WAYLAND_DISPLAY"]})
    probe = subprocess.run(["hyprctl", "-j", "monitors"], env=env, timeout=10,
                           check=True, capture_output=True, text=True)
    monitors = json.loads(probe.stdout)
    assert any(m["width"] > 0 and m["height"] > 0 for m in monitors), monitors
    with wayland_connection(hook) as peer:
        sync_wayland(peer)
    return sockets, [(m["name"], m["width"], m["height"]) for m in monitors]


def request_key(key):
    print(f"GPS_SDDM_KEY {key}", flush=True)


def login(manager, key, *, display_timeout=105):
    assert state(manager, COMPOSITOR) in ("inactive", "failed") and manager.drained()
    assert eventually(greeter, 45)
    for name in HOOK_FILES:
        (RUNTIME / name).unlink(missing_ok=True)
    request_key(key)
    def display_pid():
        native = metadata(manager)
        if native["ActiveState"] != "active":
            return None
        if key == "a":
            owner = compositor(manager)
            return owner and owner["pid"]
        assert process(int(native["MainPID"]))["exe"] == "/usr/bin/start-hyprland"
        children = descendants_of_wrapper(native)
        return children[0]["pid"] if len(children) == 1 else None

    eventually(display_pid, display_timeout)
    hook = wait_hook(manager, display_pid)
    sid = show_login(hook, manager)
    native = metadata(manager)
    assert native["ActiveState"] == "active" and native["Restart"] == "no", native
    assert state(manager, ENVELOPE) == "active"
    assert hook["INVOCATION_ID"] == native["InvocationID"]
    record = process(int(native["MainPID"]))
    assert hook["group"] == native["ControlGroup"] == cgroup(hook["pid"]) == record["group"]
    if key == "a":
        assert record["exe"] == "/usr/bin/Hyprland"
        assert "/usr/bin/Hyprland" in native["ExecStart"] and "start-hyprland" not in native["ExecStart"]
        owner = compositor(manager)
        assert owner["invocation"] == hook["INVOCATION_ID"] and owner["started"] == record["started"]
        child = record
    else:
        assert record["exe"] == "/usr/bin/start-hyprland" and "/usr/bin/start-hyprland" in native["ExecStart"]
        children = descendants_of_wrapper(native)
        assert len(children) == 1, children
        child = children[0]
    assert any(a["pid"] == child["pid"] and a["started"] == child["started"]
               for a in hook["ancestors"]), hook
    last_probe = None

    def probe_ready():
        nonlocal last_probe
        assert process(child["pid"]) == child, "compositor changed during display probe"
        try:
            return display_probe(child["pid"], hook)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            last_probe = {"error": str(error), "stdout": error.stdout, "stderr": error.stderr}
            return None

    try:
        sockets, monitors = eventually(probe_ready, display_timeout, interval=0.3)
    except AssertionError as error:
        raise AssertionError(f"Admitted compositor IPC unavailable: {last_probe!r}") from error
    print("SESSION", key, sid, "WM", COMPOSITOR, native, "ENVELOPE", ENVELOPE,
          manager.properties(ENVELOPE, "ActiveState", "BindsTo", "PropagatesStopTo"))
    print("MAIN", record, "DISPLAY", child, "HOOK", hook, "SOCKETS", sockets, "MONITORS", monitors)
    return sid, hook, native, child


def drain_login(manager, sid, *, timeout=120):
    def done():
        return (not any(current == sid for current, _, _ in sessions())
                and state(manager, COMPOSITOR) in ("inactive", "failed")
                and state(manager, ENVELOPE) == "inactive"
                and state(manager, "wayland-session-shutdown.target") == "inactive"
                and manager.drained() and greeter())
    try:
        result = eventually(done, timeout)
    except AssertionError:
        hook_log = RUNTIME / "sddm-hook.log"
        if hook_log.is_file():
            print("GPS_LOGOUT_HOOK_DIAGNOSTICS", hook_log.read_text(errors="replace")[-4000:], flush=True)
        raise
    environment = manager.call("show-environment")
    assert "/fixture/share" not in environment and "HYPRLAND_INSTANCE_SIGNATURE=" not in environment
    print("GREETER_RETURN", result, "closed_login", sid,
          "native_envelope", state(manager, ENVELOPE), "gps_drained", manager.drained())
    return result


def fenced_after_login(manager, ticket, prior_invocation):
    answer = direct("status")
    assert answer["phase"] == "revoked" and answer["drained"], answer
    assert direct("start", ticket)["result"] == "wrong-owner"
    assert not manager.try_call("start", session_unit(ticket))
    assert manager.drained() and state(manager, ENVELOPE) == "inactive"
    print("REVOKED", prior_invocation, answer)


def kill_pinned(pid, verify, label, facts):
    fd = os.pidfd_open(pid)
    try:
        assert verify(), facts
        print(label, facts, flush=True)
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)


def wrapper_peers(pid, wrapper_pid):
    # A wrapper can hand a listening Wayland fd to a replacement child.
    # SO_PEERCRED describes the listener; it need not identify the child.
    sockets = sorted((RUNTIME / "hypr").glob("*/.socket.sock"))
    sockets += sorted(path for path in RUNTIME.glob("wayland-*") if path.is_socket())
    peers = {}
    for path in sockets:
        try:
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(0.5)
                connection.connect(str(path))
                peer, uid, _ = struct.unpack("3i", connection.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid == os.getuid() and peer in (pid, wrapper_pid):
                peers[str(path.relative_to(RUNTIME))] = peer
        except OSError:
            continue
    return peers


def acceptance():
    manager = Manager()
    package_entries = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in
                       (PACKAGED / "hyprland.desktop", PACKAGED / "hyprland-uwsm.desktop")}
    print("PACKAGED_ENTRIES", package_entries)
    versions = Path("/fixture/sddm/package-versions.json")
    if versions.is_file():
        print(versions.read_text().strip())
    for command in (("loginctl", "--version"), ("uwsm", "--version"), ("Hyprland", "--version")):
        print(run(*command))

    (RUNTIME / "probe-sddm").touch()
    eventually(greeter, 100)
    request_key("x")
    # The first good key stays pending until the greeter reports loginFailed.
    manager.call("start", APP)
    app = fake_result("app", "ping", "alive")
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(RUNTIME / "probe-test-events"))
        listener.listen()
        listener.settimeout(30)

        sid, hook, native, child = login(manager, "a")
        invocation = native["InvocationID"]
        ticket = owner_request("prepare", "prepared")["ticket"]
        assert owner_request("prepare", "prepared")["ticket"] == ticket
        forged = {**os.environ, **{k: hook[k] for k in (
            "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "INVOCATION_ID", "XDG_SESSION_ID")}}
        for action in ("prepare", "start", "stop", "restart"):
            assert direct(action, ticket, env=forged)["result"] == "wrong-owner"
        role = start_ready(manager, listener, ticket, app)
        pass_case("real SDDM PAM/logind direct login, startup-hook attribution and same-UID rejection")

        owner_request("stop", "stopped", ticket)
        drained_role(manager, ticket, role)
        owner_request("auto-prepare", "auto-suppressed", None, invocation)
        owner_request("start", "stale", ticket)
        assert not manager.try_call("start", session_unit(ticket))
        assert state(manager, COMPOSITOR) == "active" and metadata(manager) == native
        assert manager.drained() and fake_result("app", "ping", "alive") == app
        ticket = owner_request("prepare", "prepared")["ticket"]
        role = start_ready(manager, listener, ticket, app)
        assert fake_result("app", "ping", "alive") == app
        pass_case("component-only drain, delayed pre-prepare refusal and deliberate new role")
        owner_request("fixture-logout", "logout-requested")
        drain_login(manager, sid)
        drained_role(manager, ticket, role)
        fenced_after_login(manager, ticket, invocation)
        pass_case("native UWSM orderly logout closes logind and returns to SDDM")

        old_ticket, old_invocation = ticket, invocation
        sid, _, native, child = login(manager, "a")
        invocation = native["InvocationID"]
        assert invocation != old_invocation
        owner_request("auto-prepare", "stale", None, old_invocation)
        owner_request("auto-prepare", "auto-suppressed", None, invocation)
        ticket = owner_request("prepare", "prepared")["ticket"]
        current = direct("status")
        owner_request("auto-prepare", "stale", None, old_invocation)
        owner_request("start", "stale", old_ticket)
        assert direct("status") == current
        assert not manager.try_call("start", session_unit(old_ticket))
        role = start_ready(manager, listener, ticket, app)
        kill_pinned(child["pid"], lambda: metadata(manager) == native and process(child["pid"]) == child,
                    "GPS_DIRECT_CRASH", child)
        drain_login(manager, sid)
        drained_role(manager, ticket, role)
        fenced_after_login(manager, ticket, invocation)
        pass_case("direct compositor crash drains active GPS and returns to SDDM")

        crash_ticket, crash_invocation = ticket, invocation
        sid, _, native, _ = login(manager, "a")
        invocation = native["InvocationID"]
        assert invocation not in (old_invocation, crash_invocation)
        owner_request("auto-prepare", "stale", None, crash_invocation)
        ticket = owner_request("prepare", "prepared")["ticket"]
        owner_request("start", "stale", crash_ticket)
        owner_request("start", "submitted", ticket)
        pending, _ = event(listener, "admitting", ticket)
        with pending:
            assert manager.properties(role_unit(ticket), "MainPID")["MainPID"] == "0"
            assert role_unit(ticket) in manager.jobs()
            owner_request("fixture-logout", "logout-requested")
            drain_login(manager, sid)
        fenced_after_login(manager, ticket, invocation)
        pass_case("fresh login after crash rejects late old admission and cancels a pending role")

        sid, _, wrapped, child = login(manager, "b")
        assert wrapped["InvocationID"] != invocation and manager.drained()
        assert len({old_invocation, crash_invocation, invocation, wrapped["InvocationID"]}) == 4
        answer = owner_request("prepare", "unknown")
        assert "executable" in answer["detail"], answer
        owner_request("start", "unknown", ticket)
        assert not manager.try_call("start", session_unit(ticket))
        assert {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in
                (PACKAGED / "hyprland.desktop", PACKAGED / "hyprland-uwsm.desktop")} == package_entries
        owner_request("fixture-logout", "logout-requested")
        drain_login(manager, sid)
        pass_case("packaged SDDM rollback login and orderly logout leave package files intact")

        sid, _, wrapped, child = login(manager, "b")
        kill_pinned(child["pid"], lambda: metadata(manager) == wrapped
                    and state(manager, ENVELOPE) == "active"
                    and child in descendants_of_wrapper(wrapped),
                    "GPS_WRAPPER_CHILD_CRASH", child)
        def replacement_identity():
            for new in descendants_of_wrapper(wrapped):
                if new["pid"] == child["pid"]:
                    continue
                try:
                    raw = Path(f"/proc/{new['pid']}/environ").read_bytes()
                except FileNotFoundError:
                    continue
                assert ("INVOCATION_ID=" + wrapped["InvocationID"]).encode() in raw.split(b"\0")
                return new
            return None

        replacement = eventually(replacement_identity, 25)
        assert replacement["started"] != child["started"]
        # Record the child before RPCs: a safe-mode child can fail quickly on
        # emulated DRM. The prior packaged login proved functional rollback.
        print("WRAPPER_REPLACEMENT", child, replacement, "invocation", wrapped["InvocationID"],
              "envelope", ENVELOPE, flush=True)
        current = metadata(manager)
        if current == wrapped and state(manager, ENVELOPE) == "active":
            peers = wrapper_peers(replacement["pid"], int(wrapped["MainPID"]))
            print("WRAPPER_ENVELOPE_ACTIVE", state(manager, ENVELOPE), "socket_peers", peers)
        assert direct("start", ticket)["result"] in ("wrong-owner", "unknown")
        assert not manager.try_call("start", session_unit(ticket)) and manager.drained()
        if state(manager, COMPOSITOR) in ("active", "activating"):
            print("WRAPPER_LOGOUT", run("uwsm", "stop"))
        drain_login(manager, sid)
        pass_case("wrapper child respawn preserves invocation and cannot inherit GPS admission")

        sid, _, after_wrapper, _ = login(manager, "a")
        assert after_wrapper["InvocationID"] != wrapped["InvocationID"]
        assert manager.drained()
        fresh = owner_request("prepare", "prepared")["ticket"]
        assert fresh != ticket
        owner_request("auto-prepare", "stale", None, invocation)
        owner_request("fixture-logout", "logout-requested")
        drain_login(manager, sid)
        request_key("x")
        pass_case("candidate remains selectable after rollback, with a fresh admission only")


if __name__ == "__main__":
    try:
        if not __debug__:
            raise RuntimeError("Run acceptance with assertions enabled")
        assert "gps_sddm_fixture=1" in Path("/proc/cmdline").read_text().split()
        prove_graphical_guest()
        assert not Path("/run/sddm").exists() and not any(user == "sddm" for _, user, _ in sessions())
        assert run("systemctl", "show", "--property=ActiveState", "--value", "sddm.service") == "inactive"
        for path in Path("/proc").glob("[0-9]*/comm"):
            try:
                comm = path.read_text().strip()
            except FileNotFoundError:
                continue
            assert comm not in ("sddm", "sddm-greeter", "sddm-greeter-qt")
        print("GPS_SDDM_ISOLATION_OK", flush=True)
        if os.environ["GPS_TEST_PROOF_ONLY"] != "1":
            acceptance()
            print("GPS_SDDM_OK", flush=True)
    except Exception:
        import traceback
        traceback.print_exc()
        paths = [*Path("/fixture-home/.local/share/sddm").glob("*.log"),
                 *RUNTIME.glob("hypr/*/hyprland.log"), RUNTIME / "sddm-hook.log"]
        for path in sorted(p for p in paths if p.is_file()):
            print(path, path.read_text()[-12000:])
    finally:
        print("GPS_GUEST_DONE")
