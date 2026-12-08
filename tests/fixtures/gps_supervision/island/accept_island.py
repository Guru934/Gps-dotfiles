"""Exercise the real guest D-Bus object, scoped lifecycle and Island surfaces."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

from accept import direct, eventually, owner_request
from accept_main import checked, display_env, identity, layer, log
from control import ENV, RUNTIME, Refused, Slot
from island_control import (BINARY, BUS_ADDRESS, CONFIG, NAME, bus_daemon, ipc,
                            island_unit, name_owner, native_identity, notification_owner)

HERE = Path("/fixture/island")
NOTIFICATIONS = "/org/freedesktop/Notifications"
ALLOW_REPLACEMENT = 1
DO_NOT_QUEUE = 4
LEGACY_TRIPWIRE = RUNTIME / "legacy-island-launch-attempted"
LEGACY_ROUTES = ("switch-island.fish", "gps-start-safe", "gps-watchdog")


@contextmanager
def process(*argv, **kwargs):
    with subprocess.Popen(argv, **kwargs) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=3)


def still_unowned(daemon, seconds=1):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        owner = name_owner(daemon)
        assert owner is None, f"unexpected delayed notification registration: {owner}"
        time.sleep(0.06)


def notify(bus, destination, summary):
    server = dbus.Interface(bus.get_object(destination, NOTIFICATIONS, introspect=False), NAME)
    assert server.GetServerInformation(timeout=3)[0]
    return int(server.Notify("GPS guest", dbus.UInt32(0), "", summary, "Guest acceptance",
                             dbus.Array([], signature="s"),
                             dbus.Dictionary({}, signature="sv"), 1500, timeout=3))


def legacy_guard():
    assert not LEGACY_TRIPWIRE.exists()
    for name in LEGACY_ROUTES:
        launcher = Path("/fixture/gps/scripts") / name
        attempt = subprocess.run([launcher], capture_output=True, timeout=5)
        assert attempt.returncode == 97
    assert tuple(LEGACY_TRIPWIRE.read_text().splitlines()) == LEGACY_ROUTES
    LEGACY_TRIPWIRE.unlink()
    log("GPS_ISLAND_LEGACY_DENIED", routes=LEGACY_ROUTES)


def object_absent(bus, unique):
    peer = dbus.Interface(bus.get_object(unique, NOTIFICATIONS, introspect=False), NAME)
    try:
        peer.GetServerInformation(timeout=3)
    except dbus.DBusException as error:
        if error.get_dbus_name() in ("org.freedesktop.DBus.Error.UnknownObject",
                                    "org.freedesktop.DBus.Error.UnknownMethod"):
            return True
        raise
    return False


def private_bus_matrix(*, rollback=False):
    # The stock control and forced-loss probe both run offscreen on a second
    # guest-only bus. Neither can disturb the admitted session bus.
    with tempfile.TemporaryDirectory(dir=RUNTIME, prefix="island-dbus-") as temp:
        path = Path(temp)
        address = f"unix:path={path / 'bus'}"
        env = {**ENV, "DBUS_SESSION_BUS_ADDRESS": address, "QT_QPA_PLATFORM": "offscreen",
               "QT_QUICK_BACKEND": "software", "QS_DISABLE_CRASH_HANDLER": "1",
               "XDG_RUNTIME_DIR": str(path)}
        with process("/usr/bin/dbus-daemon", "--session", "--nofork", "--nopidfile",
                     "--address=" + address) as daemon_process:
            eventually(lambda: (path / "bus").is_socket() and daemon_process.poll() is None)
            observer, daemon = bus_daemon(address)
            incumbent, incumbent_daemon = bus_daemon(address)
            try:
                incumbent_id = str(incumbent.get_unique_name())
                assert int(incumbent_daemon.RequestName(NAME, dbus.UInt32(ALLOW_REPLACEMENT | DO_NOT_QUEUE))) == 1
                cases = ((BINARY, False),) if rollback else (("/usr/bin/quickshell", False), (BINARY, True))
                for executable, patched in cases:
                    output = path / ("patched.log" if patched else "stock.log")
                    with output.open("wb") as stdout, process(executable, "--path", HERE / "notification_probe.qml",
                            env=env, stdout=stdout, stderr=subprocess.STDOUT) as child:
                        eventually(lambda: "Could not register notification server at" in output.read_text())
                        assert name_owner(daemon) == incumbent_id
                        assert list(daemon.ListQueuedOwners(NAME)) == [incumbent_id]
                        assert int(incumbent_daemon.ReleaseName(NAME)) == 1
                        if patched:
                            still_unowned(daemon)
                            assert child.poll() is None
                        else:
                            observed = eventually(lambda: name_owner(daemon))
                            assert int(daemon.GetConnectionUnixProcessID(observed)) == child.pid
                    eventually(lambda: name_owner(daemon) is None)
                    if not patched and not rollback:
                        assert int(incumbent_daemon.RequestName(NAME, dbus.UInt32(ALLOW_REPLACEMENT | DO_NOT_QUEUE))) == 1
                if rollback:
                    log("GPS_ISLAND_PRIVATE_ROLLBACK", incumbent_retry=True, binary=str(BINARY))
                    return
                log("GPS_ISLAND_PRIVATE_CONFLICT", stock="acquired after incumbent exit",
                    patched="unowned after incumbent exit", queue="incumbent only")

                release = path / "release"
                output = path / "loss.log"
                with output.open("wb") as stdout, process(BINARY, "--path", HERE / "notification_probe.qml",
                        env={**env, "LD_PRELOAD": str(HERE / "release-probe.so"),
                             "GPS_ISLAND_TEST_RELEASE": str(release)},
                        stdout=stdout, stderr=subprocess.STDOUT) as child:
                    unique = eventually(lambda: name_owner(daemon))
                    assert int(daemon.GetConnectionUnixProcessID(unique)) == child.pid
                    assert notify(observer, unique, "forced-loss-probe") > 0
                    eventually(lambda: "GPS_ISLAND_PRIVATE_NOTIFY forced-loss-probe" in output.read_text())
                    release.touch()
                    result = release.with_suffix(".result")
                    eventually(lambda: result.is_file() and result.read_text() == "released\n")
                    if BINARY.with_suffix(".json").is_file():
                        assert eventually(lambda: object_absent(observer, unique), 12)
                    still_unowned(daemon)
                    assert child.poll() is None
                    log("GPS_ISLAND_PRIVATE_LOSS", pid=child.pid, unique=unique, released=True,
                        process_alive=True, late_owner=name_owner(daemon))

                if BINARY.with_suffix(".json").is_file():
                    gate = path / "claim-gate"
                    output = path / "incumbent-departs.log"
                    assert int(incumbent_daemon.RequestName(NAME, dbus.UInt32(5), timeout=3)) == 1
                    with output.open("wb") as stdout, process(BINARY, "--path", HERE / "notification_probe.qml",
                            env={**env, "LD_PRELOAD": str(HERE / "release-probe.so"),
                                 "GPS_ISLAND_TEST_REGISTRATION": str(gate),
                                 "GPS_ISLAND_TEST_REGISTRATION_STAGE": "before-registration"},
                            stdout=stdout, stderr=subprocess.STDOUT) as child:
                        marker = gate.with_suffix(".ready")
                        assert eventually(lambda: marker.is_file(), 30)
                        assert json.loads(marker.read_text())["pid"] == child.pid
                        assert name_owner(daemon) == incumbent_id
                        assert int(incumbent_daemon.ReleaseName(NAME, timeout=3)) == 1
                        assert name_owner(daemon) is None
                        with os.fdopen(os.open(gate, os.O_WRONLY | os.O_NONBLOCK), "wb") as release:
                            release.write(b"+")
                        unique = eventually(lambda: name_owner(daemon), 15)
                        assert int(daemon.GetConnectionUnixProcessID(unique)) == child.pid
                        assert list(daemon.ListQueuedOwners(NAME)) == [unique]
                        assert notify(observer, unique, "old-owner-loss-event") > 0
                        assert eventually(lambda: "GPS_ISLAND_PRIVATE_NOTIFY old-owner-loss-event" in output.read_text())
                        log("GPS_ISLAND_PRIVATE_RELEASE_BEFORE_CLAIM", incumbent=incumbent_id,
                            owner=unique, pid=child.pid, delivered=True)
            finally:
                incumbent.close()
                observer.close()


def verify_binary_rollback():
    if not BINARY.with_suffix(".json").is_file():
        return
    from install_quickshell import digest, ORIGINAL, SOURCE
    assert digest(BINARY) != ORIGINAL and digest(SOURCE) == ORIGINAL
    (RUNTIME / "island-rollback-request").touch(exist_ok=False)
    ready = RUNTIME / "island-rollback-ready"
    assert eventually(lambda: ready.is_file() and ready.read_text().strip() == ORIGINAL, 75)
    assert digest(BINARY) == digest(SOURCE) == ORIGINAL
    from island_control import ROLLBACK_FENCE
    assert ROLLBACK_FENCE.stat().st_uid == 0
    refused = subprocess.run(["/usr/bin/python3", str(HERE / "launch.py"), "pre", "a" * 32],
                             env=ENV, text=True, capture_output=True, timeout=12)
    assert refused.returncode and "disabled for QuickShell rollback" in refused.stderr
    private_bus_matrix(rollback=True)


def request(action, result, ticket, argument=None):
    if action == "start-island":
        argument = owner_request("prepare-island", "island-prepared", ticket, argument)["permit"]
    answer = owner_request(action, result, ticket, argument)
    if action == "start-island":
        answer["permit"] = argument
    log("GPS_ISLAND_CONTROLLER", action=action, result=result, ticket=ticket, **answer.get("timing", {}))
    return answer


def start(manager, ticket):
    request("start-island", "submitted", ticket)
    try:
        native = eventually(lambda: native_identity(manager, ticket), 105)
    except AssertionError as error:
        unit = island_unit(ticket)
        details = manager.properties(unit, "ActiveState", "SubState", "Result", "MainPID", "ControlPID")
        raise AssertionError(f"Island payload unavailable: {details}, native jobs={manager.jobs()}") from error
    props = manager.properties(island_unit(ticket), "Restart", "KillMode", "TimeoutStopUSec",
                               "BindsTo", "ExecMainStartTimestampMonotonic")
    assert props["Restart"] == "no" and props["KillMode"] == "control-group" and props["TimeoutStopUSec"] == "3s"
    assert props["BindsTo"] == f"gps-session@{ticket}.service"
    log("GPS_ISLAND_STARTED", ticket=ticket, native=native, properties=props,
        observed_ns=time.monotonic_ns())
    return native


def stopped(manager, ticket, island):
    assert manager.component_drained(island_unit(ticket), island["cgroup"])
    assert not Path(f'/proc/{island["pid"]}').exists()


def stop(manager, ticket, island):
    started_ns = time.monotonic_ns()
    request("stop-island", "island-stopped", ticket)
    stopped(manager, ticket, island)
    props = manager.properties(island_unit(ticket), "Result", "ActiveExitTimestampMonotonic",
                               "InactiveEnterTimestampMonotonic")
    native_elapsed = (int(props["InactiveEnterTimestampMonotonic"]) -
                      int(props["ActiveExitTimestampMonotonic"])) / 1e6
    assert props["Result"] == "success" and 0 <= native_elapsed <= 3
    log("GPS_ISLAND_STOP", ticket=ticket, native=island, native_stop_s=native_elapsed,
        controller_s=(time.monotonic_ns() - started_ns) / 1e9)


def owned(manager, ticket, island):
    def query():
        observed = notification_owner(manager, ticket, island["invocation"])
        return observed if observed["state"] == "owned" else None

    result = eventually(query, 90, interval=0.5)
    assert all(result[key] == value for key, value in island.items())
    log("GPS_ISLAND_DBUS_OWNER", ticket=ticket, **result)
    return result


def wait_for_ipc(manager, ticket, island):
    with Slot() as slot:
        state = slot.load()
    assert state and state["ticket"] == ticket
    last = None

    def status():
        nonlocal last
        try:
            return ipc(manager, state, "status", island["invocation"])
        except (Refused, subprocess.SubprocessError) as error:
            last = str(error)
            return None

    try:
        return eventually(status, 90, interval=0.5)
    except AssertionError:
        raise AssertionError(f"Island IPC never became ready: {last}") from None


def visual_layer(hook, island, budget):
    deadline = time.monotonic() + budget
    env = display_env(hook)
    try:
        layers = json.loads(checked("hyprctl", "-j", "layers", env=env, timeout=min(10, budget)))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    surfaces = [(output, item) for output, group in layers.items()
                for item in group["levels"]["2"] if item["namespace"] == "island"]
    if len(surfaces) != 1:
        return None
    output, window = surfaces[0]
    if window["pid"] != island["pid"] or window["w"] < 170 or window["h"] < 34:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    monitor, = json.loads(checked("hyprctl", "-j", "monitors", env=env, timeout=min(10, remaining)))
    assert output == monitor["name"] == "Virtual-1" and monitor["scale"] == 1
    left, top, right, _ = monitor["reserved"]
    center = window["x"] - monitor["x"] + window["w"] // 2
    centered = (monitor["width"] + left - right) // 2
    # Layer surfaces can be configured either in the full output or in the
    # work area reserved by the existing rail. Sample the reported geometry.
    assert min(abs(center - monitor["width"] // 2), abs(center - centered)) <= 2, (window, monitor)
    surface_y = window["y"] - monitor["y"]
    assert 0 <= surface_y <= top + 10, (window, monitor)
    return dict(output=output, surface=window, reserved=monitor["reserved"],
                width=monitor["width"], height=monitor["height"], x=center + 42, y=surface_y + 12)


def main_responsive(hook, main):
    started = time.monotonic_ns()
    env = display_env(hook)
    assert eventually(lambda: (surface := layer(env)) and surface[1]["pid"] == int(main["MainPID"]))
    response = checked("/usr/bin/quickshell", "ipc", "--pid", main["MainPID"], "show", env=env, timeout=20)
    assert b"target gps-main-app-probe" in response, response
    assert identity(main["MainPID"])["cgroup"] == main["ControlGroup"]
    log("GPS_ISLAND_MAIN_RESPONSIVE", main_pid=int(main["MainPID"]), observed_ns=time.monotonic_ns(),
        probe_elapsed_s=(time.monotonic_ns() - started) / 1e9)


def exercise(manager, ticket, hook, main):
    assert direct("start-island", ticket)["result"] == "wrong-owner"
    assert direct("stop-island", ticket)["result"] == "wrong-owner"
    if not (HERE / "lifecycle-only").is_file():
        from accept_cancellation import exercise as cancellation
        cancellation(manager, ticket, hook)
    bus, daemon = bus_daemon()
    incumbent, claimant = bus_daemon()
    try:
        assert name_owner(daemon) is None
        # The stopped guest exposes both historically callable entry paths.
        # Deliberately supply plausible configuration and invocation values.
        for config in (CONFIG, CONFIG.with_name("Island.qml")):
            unmanaged = subprocess.run(["/usr/bin/quickshell", "--no-duplicate", "--path", config],
                                       env={**display_env(hook), "GPS_ISLAND_TICKET": ticket,
                                            "INVOCATION_ID": "a" * 32, "QT_QUICK_BACKEND": "software",
                                            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={RUNTIME}/bus"},
                                       capture_output=True, timeout=25)
            assert unmanaged.returncode or b"GPS Island admission refused" in unmanaged.stdout + unmanaged.stderr
            assert name_owner(daemon) is None
        log("GPS_ISLAND_UNMANAGED_REFUSED", paths=["IslandProduction.qml", "Island.qml"])

        # Submit a real Island activation concurrently with a non-queueing
        # contender. Keep both connections alive while querying the queue.
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        barrier = Barrier(2)
        def activate():
            barrier.wait(timeout=5)
            return start(manager, ticket)
        with ThreadPoolExecutor(1) as pool:
            activation = pool.submit(activate)
            barrier.wait(timeout=5)
            reply = int(claimant.RequestName(NAME, dbus.UInt32(DO_NOT_QUEUE), timeout=5))
            racing = activation.result()
        wait_for_ipc(manager, ticket, racing)
        winner = name_owner(daemon)
        assert winner and list(daemon.ListQueuedOwners(NAME)) == [winner]
        if reply == 1:
            assert winner == incumbent.get_unique_name()
            stop(manager, ticket, racing)
            assert name_owner(daemon) == winner
            assert int(claimant.ReleaseName(NAME)) == 1
        else:
            assert reply == 3 and owned(manager, ticket, racing)["unique"] == winner
            stop(manager, ticket, racing)
            assert name_owner(daemon) is None
        still_unowned(daemon)
        log("GPS_ISLAND_DBUS_RACE", contender_reply=reply, winner=winner, island=racing)

        incumbent_id = str(incumbent.get_unique_name())
        assert int(claimant.RequestName(NAME, dbus.UInt32(ALLOW_REPLACEMENT | DO_NOT_QUEUE))) == 1
        conflicted = start(manager, ticket)
        wait_for_ipc(manager, ticket, conflicted)
        rejection = notification_owner(manager, ticket, conflicted["invocation"])
        assert rejection["state"] == "foreign-or-stale" and rejection["unique"] == incumbent_id
        status = request("island-ipc", "island-replied", ticket, [conflicted["invocation"], "notifyStatus"])
        assert json.loads(status["output"])["activeOwner"] is False
        assert str(name_owner(daemon)) == incumbent_id
        assert list(daemon.ListQueuedOwners(NAME)) == [incumbent_id]
        # Use the broker acknowledgement as the departure barrier. Closing
        # a local transport alone can leave the incumbent briefly listed.
        assert int(claimant.ReleaseName(NAME, timeout=3)) == 1
        incumbent.close()
        still_unowned(daemon, 2)
        log("GPS_ISLAND_DBUS_INCUMBENT", ticket=ticket, conflict=rejection, late_owner=name_owner(daemon))
        stop(manager, ticket, conflicted)
        log("GPS_ISLAND_VISUAL_BEFORE", ticket=ticket)
        time.sleep(2)

        island = start(manager, ticket)
        registration = owned(manager, ticket, island)
        wait_for_ipc(manager, ticket, island)
        status = request("island-ipc", "island-replied", ticket, [island["invocation"], "notifyStatus"])
        assert json.loads(status["output"])["activeOwner"] is True
        assert island["cgroup"] != main["ControlGroup"]
        assert int(daemon.RequestName(NAME, dbus.UInt32(2 | DO_NOT_QUEUE))) == 3
        assert list(daemon.ListQueuedOwners(NAME)) == [registration["unique"]]
        assert notification_owner(manager, ticket, conflicted["invocation"])["state"] == "foreign-or-stale"
        request("island-ipc", "island-replied", ticket, [island["invocation"], "pin"])
        answer = request("island-ipc", "island-replied", ticket, [island["invocation"], "status"])
        assert "pinned: true" in answer["output"], answer
        log("GPS_ISLAND_PINNED", ticket=ticket, pid=island["pid"], state=answer["output"])
        try:
            area = eventually(lambda left: visual_layer(hook, island, left), 75, interval=0.5, budgeted=True)
        except AssertionError as error:
            # Keep the failed visual gate in the host verdict, and collect
            # independent stop, crash, logout and rollback evidence.
            env = display_env(hook)
            diagnostic = {}
            for command in ("layers", "monitors", "activeworkspace"):
                try:
                    diagnostic[command] = json.loads(checked("hyprctl", "-j", command, env=env))
                except (subprocess.SubprocessError, ValueError) as diagnostic_error:
                    diagnostic[command] = str(diagnostic_error)
            log("GPS_ISLAND_VISUAL_FAILED", ticket=ticket, pid=island["pid"],
                error=str(error), **diagnostic)
        else:
            log("GPS_ISLAND_LAYER", ticket=ticket, pid=island["pid"], observed_ns=time.monotonic_ns(), **area)
            time.sleep(17)
        request("island-ipc", "island-replied", ticket, [island["invocation"], "unpin"])
        request("island-ipc", "stale-island", ticket, [conflicted["invocation"], "pin"])
        answer = request("island-ipc", "island-replied", ticket, [island["invocation"], "status"])
        assert "pinned: false" in answer["output"], answer
        summary = "GPS Island notification delivery " + island["invocation"]
        notification_id = notify(bus, NAME, summary)
        def delivered():
            answer = owner_request("island-ipc", "island-replied", ticket, [island["invocation"], "history"])
            return summary in answer["output"]
        assert eventually(delivered, 30)
        log("GPS_ISLAND_NOTIFICATION_DELIVERED", notification_id=notification_id, **registration)
        assert name_owner(daemon) == registration["unique"]

        fd = os.pidfd_open(island["pid"])
        try:
            assert native_identity(manager, ticket) == island
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        finally:
            os.close(fd)
        eventually(lambda: manager.component_drained(island_unit(ticket), island["cgroup"]), 15)
        props = manager.properties(island_unit(ticket), "Result", "ExecMainStatus", "NRestarts", "InvocationID")
        assert props == dict(Result="signal", ExecMainStatus="9", NRestarts="0",
                             InvocationID=island["invocation"])
        assert name_owner(daemon) is None
        assert manager.try_call("start", island_unit(ticket))
        eventually(lambda: manager.component_drained(island_unit(ticket), island["cgroup"]), 15)
        still_unowned(daemon)
        main_responsive(hook, main)
        log("GPS_ISLAND_CRASH", ticket=ticket, native=island, failure=props)

        # Revoke a newly submitted activation immediately. After systemd
        # confirms the stop, neither the wrapper nor a queued job may claim.
        request("stop-island", "island-stopped", ticket)
        observed = []
        monitor = dbus.bus.BusConnection(BUS_ADDRESS, mainloop=DBusGMainLoop())
        try:
            monitor.add_signal_receiver(lambda _, old, new: observed.append((str(old), str(new))),
                signal_name="NameOwnerChanged", dbus_interface="org.freedesktop.DBus",
                bus_name="org.freedesktop.DBus", path="/org/freedesktop/DBus", arg0=NAME)
            from island_barrier import path
            answer = request("start-island", "submitted", ticket, "hold-qml")
            marker = path("hold-qml", answer["permit"]).with_suffix(".ready")
            waiting = eventually(lambda: json.loads(marker.read_text())["invocation"] if marker.is_file() else None, 45)
            assert waiting == native_identity(manager, ticket)["invocation"]
            request("stop-island", "island-stopped", ticket)
            assert manager.component_drained(island_unit(ticket), None)
            still_unowned(daemon, 2)
            loop = GLib.MainContext.default()
            while loop.pending():
                loop.iteration(False)
            assert not observed, observed
        finally:
            monitor.close()
        log("GPS_ISLAND_STOP_DURING_START", ticket=ticket, invocation=waiting,
            late_owner=name_owner(daemon), transitions=observed)

        island = start(manager, ticket)
        registration = owned(manager, ticket, island)
        from accept_launcher import exercise as exercise_launcher
        fresh, registration_after_stop, apps = exercise_launcher(manager, ticket, hook, main, island)
        assert registration_after_stop["unique"] != registration["unique"]
        assert fresh["invocation"] != island["invocation"]
        return fresh, registration_after_stop, apps
    finally:
        if incumbent.get_is_connected():
            incumbent.close()
        bus.close()


def after_session(manager, ticket, island, gate):
    stopped(manager, ticket, island)
    assert direct("start-island", ticket)["result"] == "wrong-owner"
    bus, daemon = bus_daemon()
    try:
        assert name_owner(daemon) is None
        assert not manager.try_call("start", island_unit(ticket))
        assert name_owner(daemon) is None
    finally:
        bus.close()
    log(gate, ticket=ticket, native=island, release=True, drained=True)
