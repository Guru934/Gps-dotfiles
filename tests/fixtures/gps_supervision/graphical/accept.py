"""Isolated guest acceptance driver."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import socket
import stat
import struct
import subprocess
import sys
import time

sys.path.insert(0, "/fixture")
from scenarios import prove_isolation
from control import (COMPOSITOR, RELAY_COMMAND_TIMEOUT, Manager, Slot, cgroup, compositor,
                     role_unit, session_unit)
from test_scenarios import event, pass_case, result as fake_result

RUNTIME = Path("/run/user/4242")
BUS = RUNTIME / "bus"
ENVELOPE = "wayland-session-envelope@hyprland.desktop.target"
APP = "gps-probe-app.service"


def run(*argv):
    result = subprocess.run(argv, check=True, text=True, capture_output=True, timeout=20)
    return result.stdout.strip()


def eventually(fn, seconds=15, *, interval=0.05, budgeted=False):
    deadline = time.monotonic() + seconds
    last_error = None
    while (started := time.monotonic()) < deadline:
        answer = None
        try:
            answer = fn(deadline - started) if budgeted else fn()
        except (FileNotFoundError, ConnectionRefusedError, subprocess.SubprocessError) as error:
            last_error = error
        completed = time.monotonic()
        if answer and completed <= deadline:
            return answer
        if completed >= deadline:
            break
        time.sleep(min(interval, deadline - completed))
    detail = f"; last error: {last_error}" if last_error is not None else ""
    raise AssertionError(f"Timed out waiting for {fn!r}{detail}") from last_error


def prove_graphical_guest():
    prove_isolation()
    mounts = Path("/proc/self/mountinfo").read_text()
    assert not any(fs in mounts for fs in (" - 9p ", " - virtiofs ", " - nfs ", " - fuse."))
    assert not list(Path("/sys/class/block").iterdir())
    assert not list(RUNTIME.glob("wayland-*"))
    assert not Path("/dev/kvm").exists() and not Path("/dev/vhost-vsock").exists()

    def socket_peer(path):
        with socket.socket(socket.AF_UNIX) as peer:
            peer.connect(str(path))
            return struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[:2]

    for path, who in ((BUS, 4242), (Path("/run/dbus/system_bus_socket"), 0)):
        pid, uid = eventually(lambda: socket_peer(path))
        assert uid == who, (path, pid, uid)
        print(f"BUS {path} accepting-socket pid={pid} uid={uid}")
    from dbus import DBusException, SessionBus, SystemBus
    for bus, uid in ((SessionBus(), 4242), (SystemBus(), 0)):
        bus_id = bus.call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                   "org.freedesktop.DBus", "GetId", "", ())
        assert len(bus_id) == 32 and bus.get_unix_user(bus.get_unique_name()) == 4242
        print(f"DBUS id={bus_id} socket_owner={uid}")
    manager_pid, manager_uid = socket_peer(RUNTIME / "systemd/private")
    def bus_owner_pid():
        try:
            return SessionBus().call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                               "org.freedesktop.DBus", "GetConnectionUnixProcessID",
                                               "s", ("org.freedesktop.systemd1",))
        except DBusException as exc:
            if exc.get_dbus_name() != "org.freedesktop.DBus.Error.NameHasNoOwner":
                raise
            return None

    bus_pid = eventually(bus_owner_pid)
    assert manager_uid == 4242 and bus_pid == manager_pid
    print(f"DBUS manager_pid={bus_pid} matches private systemd socket")
    assert stat.S_ISCHR(Path("/dev/dri/card0").stat().st_mode)
    assert "bochs" in os.readlink("/sys/class/drm/card0/device/driver")
    print("GPS_GRAPHICAL_ISOLATION_OK block_devices=0 no_host_shares loopback_only guest_bochs_display")


def direct(action, ticket=None, *, env=None):
    return json.loads(subprocess.run(
        [sys.executable, "/fixture/control.py", json.dumps([action, ticket, None])],
        env=env, check=True, capture_output=True, text=True, timeout=20,
    ).stdout)


def owner_request(action, expected, ticket=None, fault=None):
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(RELAY_COMMAND_TIMEOUT + 3)
        peer.connect(str(RUNTIME / "hypr-hook-control"))
        peer.sendall(json.dumps([action, ticket, fault]).encode() + b"\n")
        with peer.makefile("rb") as stream:
            answer = json.loads(stream.readline())
    allowed = (expected,) if isinstance(expected, str) else expected
    assert answer["result"] in allowed, (action, expected, answer)
    return answer


def state(manager, unit):
    return manager.properties(unit, "ActiveState")["ActiveState"]


def launcher_env():
    login = {key: os.environ[key] for key in ("PATH", "HOME", "XDG_RUNTIME_DIR",
                                             "DBUS_SESSION_BUS_ADDRESS", "USER", "LOGNAME")
             if key in os.environ}
    return {**login, "XDG_SEAT": "seat0", "XDG_SESSION_ID": "gps-guest-tty",
            "XDG_VTNR": "1", "LIBSEAT_BACKEND": "seatd",
            "LIBGL_ALWAYS_SOFTWARE": "1", "GALLIUM_DRIVER": "llvmpipe",
            "HYPRLAND_NO_CRASHREPORTER": "1", "HYPRLAND_NO_SD_NOTIFY": "1",
            "HYPRLAND_NO_SD_TARGET": "1", "HYPRLAND_NO_SD_VARS": "1"}


def wait_hook(manager, display_pid):
    def record():
        return json.loads((RUNTIME / "hook.json").read_text())

    try:
        return eventually(record, 45)
    except AssertionError:
        # The virtual DRM backend can be active and export its socket without
        # delivering a first render event. Ask the same verified compositor to
        # render an emulated in-guest headless output. No hook command is injected.
        from uwsm_context import endpoints
        pid = display_pid()
        assert pid is not None
        names = dict(line.split("=", 1) for line in manager.call("show-environment").splitlines())
        selected = {"display": names["WAYLAND_DISPLAY"], "signature": names["HYPRLAND_INSTANCE_SIGNATURE"]}
        sockets = endpoints(RUNTIME, pid, selected)
        assert display_pid() == pid and endpoints(RUNTIME, pid, selected) == sockets
        result = subprocess.run(
            ["/usr/bin/hyprctl", "output", "create", "headless", "gps-fixture"],
            env={**os.environ, "WAYLAND_DISPLAY": selected["display"],
                 "HYPRLAND_INSTANCE_SIGNATURE": selected["signature"]},
            capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 0 and result.stdout.strip().lower() == "ok", result
        print("GUEST_VIRTUAL_OUTPUT", pid, selected, "headless requested for first render")
        return eventually(record, 65)


def launch(manager):
    for name in ("hook.json", "hypr-hook-control"):
        (RUNTIME / name).unlink(missing_ok=True)
    with (RUNTIME / "uwsm-launch.log").open("a") as log:
        process = subprocess.Popen(["/usr/bin/uwsm", "start", "-g", "-1", "hyprland.desktop"],
                                   env=launcher_env(), stdout=log, stderr=subprocess.STDOUT)
    def native_pid():
        owner = compositor(manager)
        return owner and owner["pid"]

    hook = wait_hook(manager, native_pid)
    owner, env = verify_launch(manager, hook)
    return process, hook, owner, env


def verify_launch(manager, hook):
    assert hook["prepare"]["result"] == "prepared", hook
    native = compositor(manager)
    assert hook["group"] == native["group"] and cgroup(hook["pid"]) == native["group"]
    assert hook["INVOCATION_ID"] == native["invocation"]
    compositor_ancestors = [entry for entry in hook["ancestors"] if entry["pid"] == native["pid"]]
    assert len(compositor_ancestors) == 1 and compositor_ancestors[0]["started"] == native["started"]
    assert state(manager, ENVELOPE) == "active"
    assert manager.properties(COMPOSITOR, "Restart") == {"Restart": "no"}
    env = {**os.environ, **{key: hook[key] for key in (
        "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "INVOCATION_ID")}}
    assert cgroup(hook["pid"]) == cgroup(native["pid"])
    ipc_env = subprocess.run(["hyprctl", "-j", "monitors"], env=env, check=True,
                             capture_output=True, text=True, timeout=10)
    monitors = json.loads(ipc_env.stdout)
    assert any(monitor["width"] > 0 and monitor["height"] > 0 for monitor in monitors), monitors
    with wayland_connection(hook) as peer:
        sync_wayland(peer)
    with Slot() as slot:
        stored = slot.load()
    assert stored["owner"] == native and stored["ticket"] == hook["prepare"]["ticket"]
    print("OWNER", json.dumps(native), "HOOK", json.dumps(hook), "SOCKETS", json.dumps(stored["sockets"]))
    print("MONITORS", json.dumps([(m["name"], m["width"], m["height"]) for m in monitors]))
    print("GRAPH", manager.properties(COMPOSITOR, "Id", "After", "Wants", "OnFailure", "OnSuccess",
                                      "FragmentPath", "DropInPaths"),
          manager.properties(ENVELOPE, "Id", "BindsTo", "PropagatesStopTo", "Conflicts", "ActiveState"))
    return native, env


@contextmanager
def wayland_connection(hook):
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(5)
        peer.connect(str(RUNTIME / hook["WAYLAND_DISPLAY"]))
        # Buffered stream preserves frames when multiple events share one read.
        with peer.makefile("rb") as stream:
            yield peer, stream


def sync_wayland(connection):
    peer, stream = connection
    # wl_display.sync(new wl_callback id=2); wait for done and delete_id.
    peer.sendall(struct.pack("=III", 1, 12 << 16, 2))
    done = False
    while True:
        sender, header = struct.unpack("=II", stream.read(8))
        payload = stream.read((header >> 16) - 8)
        if sender == 2 and header & 0xFFFF == 0:
            done = True
        if sender == 1 and header & 0xFFFF == 1 and struct.unpack("=I", payload)[0] == 2:
            assert done
            return


@contextmanager
def absent(path):
    backup = path.with_name(path.name + ".fixture-copy")
    os.link(path, backup)
    path.unlink()
    try:
        yield
    finally:
        if path.exists():
            path.unlink()
        backup.rename(path)


def start_ready(manager, listener, ticket, app):
    owner_request("start", "submitted", ticket)
    with event(listener, "admitting", ticket)[0] as hold:
        assert manager.properties(role_unit(ticket), "MainPID") == {"MainPID": "0"}
        owner_request("start", "already", ticket)
        hold.sendall(b"go\n")
    peer, role = event(listener, "spawned", ticket)
    with peer:
        group = cgroup(role["pid"])
        assert group.endswith("/gpsprobe.slice/" + role_unit(ticket))
        assert cgroup(role["child"]) == group
        assert cgroup(app["pid"]) != group
        assert state(manager, role_unit(ticket)) == "activating"
        peer.sendall(b"go\n")
    with event(listener, "ready", ticket)[0]:
        pass
    eventually(lambda: state(manager, role_unit(ticket)) == "active")
    assert manager.properties(role_unit(ticket), "InvocationID")["InvocationID"] == role["invocation"]
    print("ROLE", json.dumps(role), "cgroup=" + group, "app_cgroup=" + cgroup(app["pid"]))
    return role


def drained_role(manager, ticket, role):
    assert manager.drained()
    assert not Path(f"/proc/{role['pid']}").exists()
    assert not Path(f"/proc/{role['child']}").exists()
    assert (RUNTIME / f"exit-{ticket}").read_text().splitlines() == ["child-TERM", "role-TERM"]


def gone(manager, process, ticket, role, app):
    code = process.wait(timeout=25)
    eventually(lambda: state(manager, COMPOSITOR) in ("inactive", "failed")
               and state(manager, ENVELOPE) == "inactive"
               and state(manager, "graphical-session.target") == "inactive"
               and state(manager, "wayland-session-shutdown.target") == "inactive"
               and manager.drained(), 25)
    drained_role(manager, ticket, role)
    status = direct("status")
    assert status["phase"] == "revoked" and status["compositor"] == "terminated", status
    assert status["ticket"] == ticket and status["drained"]
    assert direct("start", ticket)["result"] == "wrong-owner"
    assert not manager.try_call("start", session_unit(ticket))
    assert state(manager, COMPOSITOR) in ("inactive", "failed") and state(manager, ENVELOPE) == "inactive"
    assert manager.drained() and fake_result("app", "ping", "alive") == app
    variables = {line.partition("=")[0] for line in manager.call("show-environment").splitlines()}
    assert not variables & {"WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "GPS_TEST_HOST_BOOT"}
    print("TEARDOWN", status, "uwsm_launcher_rc", code)


def acceptance(launch_session=launch):
    print(run("/usr/bin/Hyprland", "--version"))
    print("UWSM", run("/usr/bin/uwsm", "--version"))
    if launch_session is launch:
        (RUNTIME / "probe-seat").touch()
        eventually(lambda: Path("/run/seatd.sock").is_socket())
    manager = Manager()
    process, hook, owner, env = launch_session(manager)
    pass_case("real Hyprland Wayland roundtrip, IPC monitor, UWSM graph and startup-hook admission")
    ticket = hook["prepare"]["ticket"]
    assert owner_request("prepare", "prepared")["ticket"] == ticket
    for action in ("prepare", "start", "stop", "restart"):
        assert direct(action, ticket, env=env)["result"] == "wrong-owner"
    manager.call("start", APP)
    app = fake_result("app", "ping", "alive")
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(RUNTIME / "probe-test-events"))
        listener.listen()
        listener.settimeout(25)
        role = start_ready(manager, listener, ticket, app)
        assert owner_request("prepare", "prepared")["ticket"] == ticket
        assert owner_request("start", "already", ticket)
        second = subprocess.run(["uwsm", "start", "-g", "-1", "hyprland-second.desktop"],
                                env=launcher_env(), capture_output=True, text=True, timeout=30)
        assert second.returncode != 0 and "already active" in second.stderr + second.stdout, second
        print("SECOND UWSM", second.returncode, (second.stdout + second.stderr).strip())
        assert compositor(manager) == owner and state(manager, role_unit(ticket)) == "active"
        pass_case("copied environment denied; UWSM itself refuses second managed session")

        ipc = RUNTIME / "hypr" / hook["HYPRLAND_INSTANCE_SIGNATURE"] / ".socket.sock"
        with absent(ipc):
            assert owner_request("status", "status")["compositor"] == "socket-missing"
            owner_request("start", "unavailable", ticket)
            assert compositor(manager) == owner
        display = RUNTIME / hook["WAYLAND_DISPLAY"]
        with wayland_connection(hook) as kept:
            sync_wayland(kept)
            with absent(display):
                sync_wayland(kept)
                assert owner_request("status", "status")["compositor"] == "socket-missing"
                owner_request("start", "unavailable", ticket)
                with socket.socket(socket.AF_UNIX) as rogue:
                    rogue.bind(str(display))
                    rogue.listen()
                    owner_request("start", "unknown", ticket)
                display.unlink()
                owner_request("stop", "stopped", ticket)
        drained_role(manager, ticket, role)
        assert compositor(manager) == owner and fake_result("app", "ping", "alive") == app
        pass_case("IPC and Wayland unlink, open Wayland roundtrip, wrong peer and owner stop")

        old = ticket
        ticket = owner_request("prepare", "prepared")["ticket"]
        assert old != ticket
        owner_request("start", "stale", old)
        assert not manager.try_call("start", session_unit(old))
        owner_request("start", "submitted", ticket)
        with event(listener, "admitting", ticket)[0] as peer:
            peer.sendall(b"go\n")
        peer, role = event(listener, "spawned", ticket)
        with peer:
            assert state(manager, role_unit(ticket)) == "activating"
            owner_request("stop", "stopped", ticket)
        drained_role(manager, ticket, role)
        owner_request("start", "stale", ticket)
        pass_case("explicit stop during pre-ready native job drains role and fences the request")

        ticket = owner_request("prepare", "prepared")["ticket"]
        owner_request("start", "controller-exited", ticket, "before-submit")
        assert owner_request("status", "status")["phase"] == "unknown"
        manager.call("start", "gps-probe-residual.service")
        try:
            owner_request("stop", "unknown", ticket)
            owner_request("start", "stale", ticket)
        finally:
            manager.call("stop", "gps-probe-residual.service")
        owner_request("stop", "stopped", ticket)
        pass_case("controller exit before submission and residual cgroup keep the stop fence")

        ticket = owner_request("prepare", "prepared")["ticket"]
        role = start_ready(manager, listener, ticket, app)
        assert compositor(manager) == owner and fake_result("app", "ping", "alive") == app
        manager.call("daemon-reexec")
        assert compositor(manager) == owner
        assert manager.properties(role_unit(ticket), "ActiveState", "MainPID", "InvocationID") == {
            "ActiveState": "active", "MainPID": str(role["pid"]), "InvocationID": role["invocation"],
        }
        assert cgroup(role["pid"]) == cgroup(role["child"])
        assert owner_request("start", "already", ticket) and fake_result("app", "ping", "alive") == app
        pass_case("role restart preserves owner and independent app; user manager reexec preserves invocation")

        (RUNTIME / f"hold-stop-{ticket}").touch()
        with ThreadPoolExecutor(1) as executor:
            stopping = executor.submit(run, "uwsm", "stop")
            with event(listener, "terminating", ticket)[0] as peer:
                # The service is demonstrably stopping; success cannot be
                # inferred until the role and entire slice drain.
                assert not manager.drained()
                print("LOGOUT_ROLE_STOP", "uwsm_returned=", stopping.done(), direct("status"))
                peer.sendall(b"go\n")
            print("UWSM STOP", stopping.result())
        gone(manager, process, ticket, role, app)
        pass_case("supported UWSM stop drains exact envelope, revokes owner and rejects late native start")

        process, hook, new_owner, _ = launch_session(manager)
        assert new_owner["invocation"] != owner["invocation"]
        old = ticket
        ticket = hook["prepare"]["ticket"]
        assert ticket != old
        owner_request("start", "stale", old)
        owner_request("start", "submitted", ticket)
        with event(listener, "admitting", ticket)[0] as peer:
            peer.sendall(b"go\n")
        pending, role = event(listener, "spawned", ticket)
        with pending:
            # Open the pidfd before rechecking the exact systemd invocation.
            pinned = os.pidfd_open(new_owner["pid"])
            try:
                assert compositor(manager) == new_owner
                assert state(manager, role_unit(ticket)) == "activating"
                print("GPS_CRASH_REQUEST", new_owner, flush=True)
                signal.pidfd_send_signal(pinned, signal.SIGKILL)
            finally:
                os.close(pinned)
            gone(manager, process, ticket, role, app)
        # The spawned event intentionally held READY=1 during the crash.
        pass_case("pidfd crash of verified compositor cancels pre-ready native role and drains")

        process, hook, after_crash, _ = launch_session(manager)
        assert after_crash["invocation"] not in (owner["invocation"], new_owner["invocation"])
        assert hook["prepare"]["ticket"] != ticket and manager.drained()
        owner_request("start", "stale", ticket)
        print("UWSM FINAL STOP", run("uwsm", "stop"))
        process.wait(timeout=25)
        eventually(lambda: state(manager, ENVELOPE) == "inactive" and manager.drained(), 25)
        assert fake_result("app", "ping", "alive") == app
        pass_case("fresh UWSM invocation after crash cleanup requires fresh ticket")


if __name__ == "__main__":
    try:
        prove_graphical_guest()
        if os.environ["GPS_TEST_PROOF_ONLY"] != "1":
            acceptance()
            print("GPS_GRAPHICAL_OK")
    except Exception:
        import traceback
        traceback.print_exc()
        for path in [RUNTIME / "uwsm-launch.log", *RUNTIME.glob("hypr/*/hyprland.log")]:
            if path.is_file():
                print(path, path.read_text()[-9000:])
        subprocess.run(["journalctl", "-b", "--no-pager", "-n", "150"], timeout=5)
    finally:
        print("GPS_GUEST_DONE")
