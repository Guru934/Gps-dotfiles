"""Measure real Main inside the disposable SDDM guest."""

import atexit
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import traceback

sys.path[:0] = ["/fixture/graphical", "/fixture/sddm", "/fixture"]
from accept import APP, ENVELOPE, Manager, direct, eventually, fake_result, owner_request, state
from accept_sddm import (COMPOSITOR, PACKAGED, RUNTIME, drain_login, greeter,
                         kill_pinned, login, metadata)
from app import PAYLOAD, UNIT, probe
from control import ENV, ISLAND_PROFILE, cgroup, compositor, role_unit, session_unit

SESSION = "wayland-session@hyprland.desktop.target"
MAIN = Path("/fixture/gps")
TRIPWIRE = RUNTIME / "legacy-launch-attempted"
PID_FILES = (RUNTIME / "gps/device-watcher.pid",
             Path(f"/tmp/gps-{os.getuid()}/device-watcher.pid"))
PID_SENTINEL = "999999\n"
PROFILE = Path("/fixture/main/profile").read_text()
RUN_ID = Path("/fixture/main/run-id").read_text()
GUEST_CLOCK = "guest CLOCK_MONOTONIC"


def log(label, **facts):
    print(label, json.dumps(dict(run_id=RUN_ID, clock=GUEST_CLOCK, **facts)), flush=True)


def checked(*argv, timeout=10, **kwargs):
    result = subprocess.run(argv, capture_output=True, timeout=timeout, **kwargs)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, argv, result.stdout, result.stderr)
    return result.stdout


def runtime_check():
    from accept import prove_graphical_guest
    from dbus import SystemBus
    from gi.repository import GLib
    prove_graphical_guest()
    assert Path("/etc/os-release").read_text().startswith("ID=gps-fixture\n")
    assert RUNTIME.stat().st_uid == os.getuid()
    assert Path("/run/dbus/system_bus_socket").is_socket()
    SystemBus().list_names()
    print("GPS_SDDM_ISOLATION_OK", flush=True)
    qs = checked("/usr/bin/quickshell", "--version").decode().strip()
    help_text = checked("/usr/bin/quickshell", "--help").decode()
    assert all(flag in help_text for flag in ("--path", "--no-duplicate"))
    platform = Path("/usr/lib/qt6/plugins/platforms/libqwayland.so")
    qmltypes = Path("/usr/lib/qt6/qml/Quickshell/quickshell-core.qmltypes").read_text()
    assert 'name: "processId"\n            type: "int"' in qmltypes
    watcher = MAIN / "scripts/gps-device-watcher"
    assert watcher.stat().st_mode & 0o777 == 0o755
    assert platform.is_file()
    assert b"Connected to D-Bus successfully." in checked(str(watcher), "--dry-run", timeout=25)
    optional = {name: bool(Path("/usr/bin", name).exists()) for name in
                ("nmcli", "powerprofilesctl", "pipewire", "upowerd", "bluetoothctl",
                 "fish", "awatcher", "mpvpaper", "wl-paste", "polkitd")}
    log("GPS_MAIN_DEPENDENCIES", quickshell=qs, platform=str(platform), glib=GLib.MAJOR_VERSION,
        watcher=oct(watcher.stat().st_mode & 0o777), optional=optional)
    print("GPS_MAIN_DEPENDENCIES_OK", flush=True)


def display_env(hook):
    return {**os.environ, **{key: hook[key] for key in
            ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE")}}


def graph(manager):
    envelope = manager.properties(ENVELOPE, "ActiveState", "BindsTo", "Before", "PropagatesStopTo")
    session = manager.properties(SESSION, "ActiveState", "Requires", "After", "BindsTo")
    wm = manager.properties(COMPOSITOR, "ActiveState", "Wants", "BindsTo", "PropagatesStopTo")
    assert all(node["ActiveState"] == "active" for node in (envelope, session, wm))
    assert COMPOSITOR in envelope["BindsTo"].split() and COMPOSITOR in envelope["Before"].split()
    assert COMPOSITOR in session["Requires"].split() and COMPOSITOR in session["After"].split()
    assert ENVELOPE in wm["Wants"].split() and SESSION in wm["BindsTo"].split()
    log("GPS_MAIN_UWSM_GRAPH", envelope=envelope, session=session, wm=wm)


def facts(manager, ticket, *, timeout=12):
    unit = role_unit(ticket)
    vals = manager.properties(unit, "ActiveState", "MainPID", "ControlGroup", "Type",
                             "Restart", "KillMode", "BindsTo", "ExecMainStartTimestampMonotonic",
                             "TimeoutStopUSec", "InvocationID", "Result", "ActiveEnterTimestampMonotonic",
                             timeout=timeout)
    if vals["ActiveState"] != "active" or vals["MainPID"] == "0":
        return None
    pid = int(vals["MainPID"])
    config = b"/fixture/main/minimal.qml" if PROFILE == "minimal" else b"/fixture/gps/shell.qml"
    expected = [b"/usr/bin/quickshell", b"--no-duplicate", b"--path", config]
    if PROFILE == "inert":
        expected = [b"/usr/bin/sleep", b"infinity"]
    if str(Path(f"/proc/{pid}/exe").readlink()) != expected[0].decode():
        return None
    assert vals["Type"] == "exec" and vals["Restart"] == "no" and vals["KillMode"] == "control-group"
    assert vals["TimeoutStopUSec"] == "3s" and session_unit(ticket) in vals["BindsTo"].split()
    assert vals["ControlGroup"] == cgroup(pid)
    argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1]
    if argv != expected:
        # The executable and argv become observable at different points of exec.
        # Confirm readiness only after a complete, exact command line is visible.
        return None
    raw = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    assert all(p in raw for p in (b"QS_DISABLE_CRASH_HANDLER=1", b"QT_QPA_PLATFORM=wayland",
        b"GPS_ROOT=/fixture/gps", b"LC_CTYPE=C.UTF-8", b"QML_IMPORT_PATH=/fixture/gps",
        b"QML2_IMPORT_PATH=/fixture/gps", b"XDG_RUNTIME_DIR=/run/user/4242",
        b"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/4242/bus"))
    return vals


def identity(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return {"pid": int(pid), "ppid": int(fields[1]), "start": int(fields[19]), "cgroup": cgroup(pid)}


def watcher_of(main):
    pid = int(main["MainPID"])
    members = Path("/sys/fs/cgroup" + main["ControlGroup"], "cgroup.procs").read_text().split()
    owned = []
    for child in members:
        try:
            proc = Path("/proc", child)
            cmd = (proc / "cmdline").read_bytes().split(b"\0")
            if b"/fixture/gps/scripts/gps-device-watcher" not in cmd:
                continue
            watcher = identity(child)
            assert watcher["ppid"] == pid and watcher["cgroup"] == main["ControlGroup"]
            stdout = (proc / "fd/1").readlink()
            assert str(stdout).startswith("pipe:[")
            received = False
            for descriptor in Path(f"/proc/{pid}/fd").iterdir():
                try:
                    if descriptor.readlink() == stdout:
                        flags = Path(f"/proc/{pid}/fdinfo/{descriptor.name}").read_text()
                        mode = next(line.split()[1] for line in flags.splitlines()
                                    if line.startswith("flags:"))
                        received |= int(mode, 8) & os.O_ACCMODE == os.O_RDONLY
                except FileNotFoundError:
                    continue
            assert received, "Main does not hold the watcher's stdout read end"
            assert b"GPS_DEVICE_WATCHER_PARENT_PID=" + str(pid).encode() in (proc / "environ").read_bytes().split(b"\0")
            owned.append(watcher)
        except FileNotFoundError:
            continue
    assert len(owned) <= 1, owned
    return owned[0] if owned else None


def layer(env):
    data = json.loads(checked("hyprctl", "-j", "layers", env=env))
    for output, layers in data.items():
        for level in layers["levels"].values():
            for surface in level:
                if surface["namespace"] == "gps-rail" and surface["w"] > 12 and surface["h"] > 12:
                    return output, surface
    return None


def geometry(monitors, output, surface):
    assert len(monitors) == 1 and output == "Virtual-1", (monitors, output)
    monitor, = monitors
    assert monitor["name"] == output and monitor["scale"] == 1 and monitor["transform"] == 0
    x, y = surface["x"] - monitor["x"] + 9, surface["y"] - monitor["y"] + 9
    assert 4 <= x < monitor["width"] - 4 and 4 <= y < monitor["height"] - 4
    return dict(x=x, y=y, width=monitor["width"], height=monitor["height"], output=output)


def timed_request(action, expected, ticket=None, fault=None):
    issued = time.monotonic_ns()
    answer = owner_request(action, expected, ticket, fault)
    received = time.monotonic_ns()
    log("GPS_MAIN_CONTROLLER", ticket=answer.get("ticket", ticket), action=action,
        driver_issued_ns=issued, driver_received_ns=received, **answer["timing"])
    return answer


def socket_peer_info(path):
    import socket
    import struct
    if not path.exists():
        return {"exists": False}
    info = {"exists": True, "is_socket": path.is_socket()}
    try:
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(2)
            peer.connect(str(path))
            pid, uid, gid = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            info.update(connected=True, peer_pid=pid, peer_uid=uid, peer_gid=gid)
    except OSError as error:
        info.update(connected=False, error=str(error))
    return info


def safe_run(argv, *, env=None, timeout=10):
    try:
        res = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout)
        return {
            "returncode": res.returncode,
            "stdout": res.stdout,
            "stderr": res.stderr,
        }
    except (OSError, subprocess.SubprocessError) as error:
        return {"error": str(error)}


def proc_snapshot():
    rows = []
    for stat_path in Path("/proc").glob("[0-9]*/stat"):
        try:
            pid = int(stat_path.parent.name)
            raw = stat_path.read_text(errors="replace")
            lpar = raw.find("(")
            rpar = raw.rfind(")")
            comm = raw[lpar + 1:rpar]
            rest = raw[rpar + 2:].split()
            rows.append({
                "pid": pid,
                "comm": comm,
                "state": rest[0],
                "ppid": int(rest[1]),
                "utime_ticks": int(rest[11]),
                "stime_ticks": int(rest[12]),
                "rss_pages": int(rest[21]),
            })
        except (OSError, IndexError, ValueError):
            continue
    rows.sort(key=lambda r: r["utime_ticks"] + r["stime_ticks"], reverse=True)
    return rows[:20]


def capture_missing_rail_diagnostics(manager, ticket, hook, env, last_layer_check):
    unit = role_unit(ticket)
    fields = ("ActiveState", "SubState", "Result", "MainPID", "ControlPID", "InvocationID",
              "ControlGroup", "ExecMainStartTimestampMonotonic", "ExecMainCode",
              "ExecMainStatus", "NRestarts")
    try:
        main_props = manager.properties(unit, *fields)
    except Exception as error:
        main_props = {"error": str(error)}
    try:
        wm_props = manager.properties(COMPOSITOR, "ActiveState", "SubState", "MainPID",
                                      "InvocationID", "ControlGroup")
    except Exception as error:
        wm_props = {"error": str(error)}

    main_pid = int(main_props.get("MainPID") or 0) if isinstance(main_props, dict) and str(main_props.get("MainPID", "")).isdigit() else 0
    proc_env = {}
    if main_pid > 0 and Path(f"/proc/{main_pid}/environ").is_file():
        wanted = {"WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "DBUS_SESSION_BUS_ADDRESS",
                  "QT_QPA_PLATFORM", "QT_QUICK_BACKEND", "QML_IMPORT_PATH", "QML2_IMPORT_PATH",
                  "GPS_ROOT", "GPS_SUPERVISED_MAIN", "GPS_MAIN_TICKET", "INVOCATION_ID",
                  "LC_CTYPE", "QS_DISABLE_CRASH_HANDLER", "XDG_RUNTIME_DIR"}
        try:
            for item in Path(f"/proc/{main_pid}/environ").read_bytes().split(b"\0"):
                if b"=" in item:
                    key, val = item.decode(errors="replace").split("=", 1)
                    if key in wanted:
                        proc_env[key] = val
        except OSError as error:
            proc_env = {"error": str(error)}

    proc_info = {}
    if main_pid > 0:
        try:
            proc_info = {
                "exe": str(Path(f"/proc/{main_pid}/exe").readlink()),
                "cmdline": Path(f"/proc/{main_pid}/cmdline").read_bytes().decode(errors="replace").split("\0")[:-1],
                "cgroup": cgroup(main_pid),
                "stat": Path(f"/proc/{main_pid}/stat").read_text(errors="replace").strip(),
            }
        except OSError as error:
            proc_info = {"error": str(error)}

    endpoints = {
        "wayland_display": hook.get("WAYLAND_DISPLAY"),
        "hyprland_signature": hook.get("HYPRLAND_INSTANCE_SIGNATURE"),
        "wayland_socket": socket_peer_info(RUNTIME / hook["WAYLAND_DISPLAY"]),
        "hypr_socket": socket_peer_info(RUNTIME / "hypr" / hook["HYPRLAND_INSTANCE_SIGNATURE"] / ".socket.sock"),
        "runtime_wayland": sorted(p.name for p in RUNTIME.glob("wayland-*")),
        "runtime_hypr": sorted(str(p.relative_to(RUNTIME)) for p in (RUNTIME / "hypr").glob("*")) if (RUNTIME / "hypr").exists() else [],
    }

    hyprctl_obs = {}
    for query in ("layers", "monitors", "clients", "activeworkspace"):
        res = safe_run(["hyprctl", "-j", query], env=env, timeout=10)
        if res.get("returncode") == 0:
            try:
                hyprctl_obs[query] = json.loads(res["stdout"])
            except ValueError:
                hyprctl_obs[query] = {"raw": res["stdout"][-2000:]}
        else:
            hyprctl_obs[query] = {
                "returncode": res.get("returncode"),
                "stdout": (res.get("stdout") or "")[-1000:],
                "stderr": (res.get("stderr") or "")[-1000:],
                "error": res.get("error"),
            }

    hypr_log_path = RUNTIME / "hypr" / hook["HYPRLAND_INSTANCE_SIGNATURE"] / "hyprland.log"
    hypr_log_tail = hypr_log_path.read_text(errors="replace")[-4000:] if hypr_log_path.is_file() else None

    qs_logs = {}
    for qslog in sorted((RUNTIME / "quickshell/by-id").glob("*/log.qslog")) if (RUNTIME / "quickshell/by-id").exists() else []:
        try:
            qs_logs[str(qslog)] = qslog.read_text(errors="replace")[-3000:]
        except OSError as error:
            qs_logs[str(qslog)] = str(error)

    journal_res = safe_run(["journalctl", "--user", "-u", unit, "--no-pager", "-n", "100"], timeout=10)
    status_res = safe_run(["/usr/bin/systemctl", "--user", "status", "--no-pager", unit], env=ENV, timeout=10)
    meminfo = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith(("MemTotal:", "MemAvailable:", "SwapTotal:", "SwapFree:")):
            key, val = line.split(":", 1)
            meminfo[key] = val.strip()
    slice_stat = {}
    slice_dir = Path("/sys/fs/cgroup/user.slice/user-4242.slice/user@4242.service/session.slice/session-gpsmain.slice")
    for fname in ("cpu.stat", "memory.current"):
        if (slice_dir / fname).is_file():
            slice_stat[fname] = (slice_dir / fname).read_text().strip()

    log("GPS_MAIN_RAIL_UNVERIFIED",
        ticket=ticket,
        last_layer_check=last_layer_check,
        main_service=main_props,
        main_status=((status_res.get("stdout") or "")[-2500:] + (status_res.get("stderr") or "")[-500:]) or status_res.get("error"),
        main_proc=proc_info,
        main_env=proc_env,
        compositor_service=wm_props,
        endpoints=endpoints,
        hyprctl=hyprctl_obs,
        hyprland_log_tail=hypr_log_tail,
        qs_logs=qs_logs,
        main_journal_tail=((journal_res.get("stdout") or journal_res.get("stderr") or "")[-4000:]) or journal_res.get("error"),
        loadavg=Path("/proc/loadavg").read_text().strip(),
        meminfo=meminfo,
        slice_stat=slice_stat,
        proc_top=proc_snapshot())


def start(manager, ticket, hook, action="start", *, trial=None, continue_after_missing_rail=False):
    env = display_env(hook)
    monitors = json.loads(eventually(lambda left: checked("hyprctl", "-j", "monitors", env=env, timeout=min(10, left)),
                               15, budgeted=True))
    origin = time.monotonic_ns()
    log("GPS_MAIN_START_REQUEST", guest_monotonic_ns=origin, ticket=ticket, trial=trial, profile=PROFILE)
    timed_request(action, "submitted", ticket)
    main = None
    if PROFILE != "inert":
        last_layer_check = None

        def check_layer(remaining):
            nonlocal last_layer_check
            budget_end = time.monotonic() + remaining
            try:
                raw = checked("hyprctl", "-j", "layers", env=env, timeout=min(10, remaining))
            except subprocess.CalledProcessError as error:
                last_layer_check = {
                    "error": "CalledProcessError",
                    "returncode": error.returncode,
                    "stdout": error.stdout.decode(errors="replace")[-1000:] if error.stdout else "",
                    "stderr": error.stderr.decode(errors="replace")[-1000:] if error.stderr else "",
                }
                raise
            except subprocess.TimeoutExpired as error:
                last_layer_check = {"error": "TimeoutExpired", "timeout": error.timeout}
                return None
            data = json.loads(raw)
            found = []
            for output, layers in data.items():
                for level, items in layers["levels"].items():
                    for surface in items:
                        if surface["namespace"] == "gps-rail":
                            found.append((output, level, surface))
                            if surface["w"] > 12 and surface["h"] > 12:
                                left = budget_end - time.monotonic()
                                last_layer_check = {"error": "unverified-main-identity", "surface": surface}
                                if left <= 0:
                                    return None
                                native = facts(manager, ticket, timeout=min(12, left))
                                if not native or surface["pid"] != int(native["MainPID"]):
                                    return None
                                left = budget_end - time.monotonic()
                                if not trial:
                                    last_layer_check = {"error": "unverified-main-ipc", "surface": surface}
                                    if left <= 0:
                                        return None
                                    ipc = checked("/usr/bin/quickshell", "ipc", "--pid", native["MainPID"],
                                                  "show", env=env, timeout=min(10, left))
                                    if b"gps-main-app-probe" not in ipc:
                                        last_layer_check["ipc"] = ipc.decode(errors="replace")[-1000:]
                                        return None
                                return (output, surface), native, geometry(monitors, output, surface)
            last_layer_check = {
                "error": "no-usable-gps-rail",
                "gps_rail_surfaces": found,
                "outputs": list(data),
            }
            return None

        try:
            located, main, area = eventually(
                check_layer, 120 if ISLAND_PROFILE else 65, interval=0.25, budgeted=True)
        except AssertionError:
            capture_missing_rail_diagnostics(manager, ticket, hook, env, last_layer_check)
            if not continue_after_missing_rail:
                raise
        else:
            invocation = main["InvocationID"]
            marker = ("2cc9ed" if trial == "warm" else "e422d1") if trial else invocation[:6]
            log("GPS_MAIN_RAIL_LAYER", seen_ns=time.monotonic_ns(), surface=located, area=area,
                ticket=ticket, marker=marker, invocation=invocation)
    if main is None:
        main = eventually(lambda left: facts(manager, ticket, timeout=min(12, left)),
                          50, interval=0.25, budgeted=True)
    log("GPS_MAIN_NATIVE_START", ticket=ticket, trial=trial, profile=PROFILE,
        pid=int(main["MainPID"]), invocation=main["InvocationID"],
        native_exec_ns=int(main["ExecMainStartTimestampMonotonic"]) * 1000,
        unit_active_ns=int(main["ActiveEnterTimestampMonotonic"]) * 1000)
    if PROFILE != "acceptance":
        return main, None
    watcher = eventually(lambda: watcher_of(main), 10)
    log("GPS_MAIN_STARTED", main=main, watcher=watcher)
    assert all(path.read_text() == PID_SENTINEL for path in PID_FILES)
    return main, watcher


def launch_app(manager):
    input_started = time.monotonic_ns()
    log("GPS_MAIN_INPUT_REQUEST", request_ns=input_started)
    print("GPS_MAIN_LAUNCH_KEY", flush=True)
    app = eventually(probe, 55, interval=0.25)
    app_pid, group, argv = app
    unit = manager.properties(UNIT, "ActiveState", "ControlGroup")
    assert argv == list(PAYLOAD) and group.endswith(f"/app.slice/{UNIT}")
    assert cgroup(app_pid) == group == unit["ControlGroup"] and unit["ActiveState"] == "active"
    command = Path(f"/proc/{app_pid}/cmdline").read_bytes().split(b"\0")[:-1]
    assert command[-len(PAYLOAD):] == [item.encode() for item in PAYLOAD]
    assert not (RUNTIME / "argv-expanded").exists()
    log("GPS_MAIN_INPUT_AND_APP", input_request_ns=input_started,
        app_confirmed_ns=time.monotonic_ns(), app=app)
    return app


def reload_probe(main, hook):
    def ipc(target, method):
        return checked("/usr/bin/quickshell", "ipc", "--pid", main["MainPID"],
                       "call", target, method, env=display_env(hook)).decode().strip()

    ipc("dashboard", "fixtureOpenTools")
    feedback = eventually(lambda: ipc("gps-main-reload-probe", "verify"), 15)
    assert feedback == "Use the admitted session controller to restart Main.", feedback
    ipc("dashboard", "close")
    assert not TRIPWIRE.exists()
    log("GPS_MAIN_RELOAD", feedback=feedback, legacy_attempted=False)


def rail_network(main, hook):
    data = checked("/usr/bin/quickshell", "ipc", "--pid", main["MainPID"], "call",
                   "gps-main-app-probe", "railState", env=display_env(hook))
    return json.loads(data)


def island_network(island, hook):
    data = checked("/usr/bin/quickshell", "ipc", "--pid", str(island["pid"]), "call",
                   "island_" + island["invocation"], "fixtureNetwork", env=display_env(hook))
    return json.loads(data)


def expect_network(main, island, hook, icon):
    def matches():
        rail = rail_network(main, hook) if main else None
        control = island_network(island, hook) if island else None
        if any(view["icon"] != icon for view in (rail, control) if view is not None):
            return None
        if rail and control:
            assert rail["tooltip"] == control["tooltip"]
        return rail or control

    return eventually(matches, 25, interval=0.25)


def exercise_network(main, island, hook):
    control = RUNTIME / "gps-network-fixture-mode"

    def mode(value):
        pending = control.with_suffix(".new")
        pending.write_text(value)
        pending.replace(control)

    mode("ethernet")
    process = subprocess.Popen([sys.executable, "/fixture/main/network_fixture.py", str(control)])

    def cleanup():
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    atexit.register(cleanup)
    geometry = json.loads(checked(
        "/usr/bin/quickshell", "ipc", "--pid", main["MainPID"], "call",
        "rail", "getCapsuleGeometry", env=display_env(hook)))
    gaps = [geometry[name]["height"] for name in ("gap1", "gap2")]
    assert min(gaps) >= 0 and abs(gaps[0] - gaps[1]) <= 1, geometry
    for state, icon, glyph, description in (
        ("ethernet", "lan", "󰈀", "Guest Ethernet"),
        ("wifi", "wifi", "󰖩", "Guest Wi-Fi"),
        ("disconnected", "signal_wifi_off", "󰈂", "Network disconnected"),
        ("unavailable", "help_outline", "󰋗", "Network status unavailable"),
        ("ethernet", "lan", "󰈀", "Guest Ethernet"),
    ):
        mode(state)
        rail = expect_network(main, island, hook, icon)
        assert description in rail["tooltip"], rail
        assert rail["glyph"] == glyph and rail["clockVisible"] and rail["clockFits"] and rail["probeVisible"], rail
        log("GPS_RAIL_NETWORK", main_pid=int(main["MainPID"]), state=state, icon=icon,
            gaps=gaps, island_pid=island["pid"] if island else None, fixture=True)



def stopped(manager, ticket, main, watcher):
    assert manager.main_drained(ticket, main["ControlGroup"])
    if watcher is not None:
        assert not Path(f"/proc/{watcher['pid']}").exists()
    assert not Path(f"/proc/{main['MainPID']}").exists()


def main():
    runtime_check()
    if os.environ["GPS_TEST_PROOF_ONLY"] == "1":
        return
    island_checks = None
    units = ["gps-session@.service", "gps-main@.service", "gps-main-foreign-watcher.service"]
    if ISLAND_PROFILE:
        sys.path.insert(0, "/fixture/island")
        import accept_island as island_checks
        units.append("gps-island@.service")
    checked("/usr/bin/systemd-analyze", "--user", "--man=no", "--generators=no", "verify", *units)
    restart_only = bool(island_checks and Path("/fixture/island/restart-only").is_file())
    if island_checks and not restart_only:
        island_checks.legacy_guard()
        island_checks.private_bus_matrix()
        if Path("/fixture/island/notification-only").is_file():
            island_checks.verify_binary_rollback()
            print("GPS_ISLAND_NOTIFICATION_OK", flush=True)
            return
    print("GPS_MAIN_UNIT_VERIFY_OK", flush=True)
    manager = Manager()
    for path in PID_FILES:
        path.parent.mkdir(exist_ok=True)
        path.write_text(PID_SENTINEL)
    package_hashes = {name: (PACKAGED / name).read_bytes()
                      for name in ("hyprland.desktop", "hyprland-uwsm.desktop")}
    (RUNTIME / "probe-sddm").touch()
    eventually(greeter, 100)
    sid, hook, native, _ = login(manager, "a", display_timeout=180 if ISLAND_PROFILE or PROFILE != "acceptance" else 105)
    graph(manager)
    assert direct("prepare")["result"] == "wrong-owner"
    ticket = timed_request("auto-prepare", "prepared", None, hook["INVOCATION_ID"])["ticket"]
    if PROFILE != "acceptance":
        for trial, action in (("cold", "start"), ("warm", "start-main")):
            if trial == "warm" and PROFILE != "inert":
                (RUNTIME / "gps-main-profile-warm").touch()
            main, _ = start(manager, ticket, hook, action, trial=trial)
            # Keep the foreground instance alive long enough for the host to
            # sample asynchronously. This pause follows the measured boundary.
            if PROFILE != "inert":
                time.sleep(15)
            timed_request("stop-main", "main-stopped", ticket)
            stopped(manager, ticket, main, None)
        owner_request("fixture-logout", "logout-requested")
        drain_login(manager, sid)
        print("GPS_MAIN_PROFILE_OK", flush=True)
        return
    if restart_only:
        main, watcher = start(manager, ticket, hook)
        assert facts(manager, ticket) == main and not TRIPWIRE.exists()
        island = island_checks.start(manager, ticket)
        registration = island_checks.owned(manager, ticket, island)
        assert island["cgroup"] != main["ControlGroup"]
        from accept_launcher import after_logout, exercise as exercise_launcher
        island, registration, apps = exercise_launcher(manager, ticket, hook, main, island)
        start_ns = time.monotonic_ns()
        timed_request("stop-main", "main-stopped", ticket)
        stop_elapsed = (time.monotonic_ns() - start_ns) / 1e9
        stopped(manager, ticket, main, watcher)
        stop_native = manager.properties(role_unit(ticket), "ExecMainCode", "ExecMainStatus", "Result",
                                         "ActiveExitTimestampMonotonic", "InactiveEnterTimestampMonotonic")
        started_us = int(stop_native["ActiveExitTimestampMonotonic"])
        ended_us = int(stop_native["InactiveEnterTimestampMonotonic"])
        assert 0 < started_us <= ended_us
        native_elapsed = (ended_us - started_us) / 1e6
        stop_ok = native_elapsed <= 3 and stop_native["Result"] == "success"
        log("GPS_MAIN_STOP", controller_round_trip_s=stop_elapsed, native_stop_s=native_elapsed,
            native=stop_native, stop_budget_3s=stop_ok, main_pid=int(main["MainPID"]))
        main, watcher = start(manager, ticket, hook, "start-main")
        after = island_checks.owned(manager, ticket, island)
        assert after["unique"] == registration["unique"]
        log("GPS_ISLAND_MAIN_RESTART", ticket=ticket, island=island, main_pid=int(main["MainPID"]),
            bus_owner=after["unique"])
        app = launch_app(manager)
        assert facts(manager, ticket) == main and probe() == app and not TRIPWIRE.exists()
        owner_request("fixture-logout", "logout-requested")
        drain_login(manager, sid)
        stopped(manager, ticket, main, watcher)
        island_checks.after_session(manager, ticket, island, "GPS_ISLAND_ORDERLY_LOGOUT")
        after_logout(apps)
        assert stop_ok, "native stop budget or result gate failed"
        assert app, "restarted Main application scope unverified"
        print("GPS_ISLAND_SCENARIOS_OK", flush=True)
        print("GPS_MAIN_SCENARIOS_OK", flush=True)
        return
    manager.call("start", APP)
    independent = fake_result("app", "ping", "alive")
    manager.call("start", "gps-main-foreign-watcher.service")
    foreign_unit = manager.properties("gps-main-foreign-watcher.service", "MainPID", "ControlGroup")
    supervisor = int(foreign_unit["MainPID"])
    def foreign_child():
        children = Path(f"/proc/{supervisor}/task/{supervisor}/children").read_text().split()
        return next((int(pid) for pid in children if
                     b"/fixture/gps/scripts/gps-device-watcher" in
                     Path(f"/proc/{pid}/cmdline").read_bytes()), None)
    foreign_pid = eventually(foreign_child)
    foreign = identity(foreign_pid)
    assert foreign["ppid"] == supervisor and foreign["cgroup"] == foreign_unit["ControlGroup"]
    main, watcher = start(manager, ticket, hook)
    try:
        app = launch_app(manager)
    except (AssertionError, subprocess.SubprocessError) as error:
        log("GPS_MAIN_APP_UNVERIFIED", reason=str(error))
        app = None
    try:
        reload_probe(main, hook)
        reload_ok = True
    except (AssertionError, subprocess.SubprocessError) as error:
        log("GPS_MAIN_RELOAD_UNVERIFIED", reason=str(error))
        reload_ok = False
    assert facts(manager, ticket) == main and not TRIPWIRE.exists()
    teardown_only = bool(island_checks and Path("/fixture/island/teardown-only").is_file())
    if teardown_only:
        island = island_checks.start(manager, ticket)
        registration = island_checks.owned(manager, ticket, island)
        assert island["cgroup"] != main["ControlGroup"]
    elif island_checks:
        island, registration, scoped_apps = island_checks.exercise(manager, ticket, hook, main)
    verify_network = bool(island_checks and not teardown_only)
    if verify_network:
        exercise_network(main, island, hook)
    start_ns = time.monotonic_ns()
    timed_request("stop-main", "main-stopped", ticket)
    stop_elapsed = (time.monotonic_ns() - start_ns) / 1e9
    stopped(manager, ticket, main, watcher)
    if verify_network:
        expect_network(None, island, hook, "help_outline")
        log("GPS_RAIL_SNAPSHOT_CLEARED", reason="stop", island_pid=island["pid"])
    stop_native = manager.properties(role_unit(ticket), "ExecMainCode", "ExecMainStatus", "Result",
                                     "ActiveExitTimestampMonotonic", "InactiveEnterTimestampMonotonic")
    started_us = int(stop_native["ActiveExitTimestampMonotonic"])
    ended_us = int(stop_native["InactiveEnterTimestampMonotonic"])
    assert 0 < started_us <= ended_us
    native_elapsed = (ended_us - started_us) / 1e6
    stop_ok = native_elapsed <= 3 and stop_native["Result"] == "success"
    log("GPS_MAIN_STOP", controller_round_trip_s=stop_elapsed, native_stop_s=native_elapsed,
        native=stop_native, stop_budget_3s=stop_ok, main_pid=int(main["MainPID"]))
    assert metadata(manager) == native and (app is None or probe() == app) and identity(foreign_pid) == foreign
    assert fake_result("app", "ping", "alive") == independent
    manager.try_call("start", role_unit(ticket))
    eventually(lambda: state(manager, role_unit(ticket)) == "failed", 35, interval=0.25)
    main, watcher = start(manager, ticket, hook, "start-main", continue_after_missing_rail=teardown_only)
    if verify_network:
        expect_network(main, island, hook, "lan")
        log("GPS_RAIL_SNAPSHOT_RECOVERED", main_pid=int(main["MainPID"]), island_pid=island["pid"])
    if island_checks:
        after = island_checks.owned(manager, ticket, island)
        assert after["unique"] == registration["unique"]
        log("GPS_ISLAND_MAIN_RESTART", ticket=ticket, island=island, main_pid=int(main["MainPID"]),
            bus_owner=after["unique"])
    assert (app is None or probe() == app) and identity(foreign_pid) == foreign and not TRIPWIRE.exists()
    assert direct("stop-main", ticket)["result"] == "wrong-owner"

    pid = int(main["MainPID"])
    fd = os.pidfd_open(pid)
    try:
        assert facts(manager, ticket) == main
        signal.pidfd_send_signal(fd, signal.SIGSEGV)
    finally:
        os.close(fd)
    failed = eventually(lambda: state(manager, role_unit(ticket)) == "failed", 25)
    failure = manager.properties(role_unit(ticket), "Result", "ExecMainCode", "ExecMainStatus",
                                 "NRestarts", "MainPID", "InvocationID")
    assert failed and failure["Result"] in ("signal", "core-dump") and failure["ExecMainStatus"] == "11"
    assert failure["NRestarts"] == "0" and failure["InvocationID"] == main["InvocationID"]
    stopped(manager, ticket, main, watcher)
    if verify_network:
        expect_network(None, island, hook, "help_outline")
        log("GPS_RAIL_SNAPSHOT_CLEARED", reason="crash", island_pid=island["pid"])
    answer = direct("status")
    assert answer["ticket"] == ticket and answer["phase"] == "open"
    manager.try_call("start", role_unit(ticket))
    eventually(lambda: state(manager, role_unit(ticket)) == "failed", 35, interval=0.25)
    assert manager.main_drained(ticket, main["ControlGroup"])
    assert (app is None or probe() == app) and identity(foreign_pid) == foreign
    log("GPS_MAIN_CRASH", unit=failure, ticket=ticket, owner=answer)
    if island_checks:
        from accept_cancellation import ambiguous
        owner_request("stop-island", "island-stopped", ticket)
        ambiguous(manager, ticket, hook, "after-submit")
    owner_request("stop", "stopped", ticket)
    if island_checks:
        island_checks.stopped(manager, ticket, island)
        owner_request("start-island", "stale", ticket)
    assert direct("status")["ticket"] != ticket
    owner_request("start", "stale", ticket)
    owner_request("auto-prepare", "auto-suppressed", None, hook["INVOCATION_ID"])
    ticket = timed_request("prepare", "prepared")["ticket"]
    main, watcher = start(manager, ticket, hook)
    if island_checks:
        ambiguous(manager, ticket, hook, "after-stop")
        owner_request("stop", "stopped", ticket)
        ticket = timed_request("prepare", "prepared")["ticket"]
        main, watcher = start(manager, ticket, hook)
        island = island_checks.start(manager, ticket)
        island_checks.owned(manager, ticket, island)
    owner_request("fixture-logout", "logout-requested")
    drain_login(manager, sid)
    stopped(manager, ticket, main, watcher)
    if island_checks and not teardown_only:
        from accept_launcher import after_logout
        after_logout(scoped_apps)
    assert not manager.try_call("start", session_unit(ticket))
    log("GPS_MAIN_ORDERLY_LOGOUT", ticket=ticket, state=direct("status"))
    if island_checks:
        island_checks.after_session(manager, ticket, island, "GPS_ISLAND_ORDERLY_LOGOUT")

    old_invocation = hook["INVOCATION_ID"]
    sid, hook, native, child = login(manager, "a")
    last = ticket
    owner_request("auto-prepare", "stale", None, old_invocation)
    ticket = timed_request("prepare", "prepared")["ticket"]
    assert ticket != last
    main, watcher = start(manager, ticket, hook)
    if island_checks:
        owner_request("start-island", "stale", last)
        island = island_checks.start(manager, ticket)
        island_checks.owned(manager, ticket, island)
    kill_pinned(child["pid"], lambda: metadata(manager) == native
                and compositor(manager)["pid"] == child["pid"], "GPS_MAIN_COMPOSITOR_CRASH", native)
    drain_login(manager, sid)
    stopped(manager, ticket, main, watcher)
    assert direct("status")["phase"] == "revoked"
    assert not manager.try_call("start", session_unit(ticket))
    assert direct("start", ticket)["result"] == "wrong-owner"
    if island_checks:
        island_checks.after_session(manager, ticket, island, "GPS_ISLAND_COMPOSITOR_CRASH")

    sid, hook, native, _ = login(manager, "b")
    assert not manager.try_call("start", session_unit(ticket)) and manager.drained()
    rollback_status = direct("status")
    assert rollback_status == {"result": "unknown", "detail": "unknown compositor executable"}, rollback_status
    owner_request("fixture-logout", "logout-requested")
    drain_login(manager, sid)
    assert all((PACKAGED / name).read_bytes() == content for name, content in package_hashes.items())
    assert not TRIPWIRE.exists()
    log("GPS_MAIN_ROLLBACK", packaged=sorted(package_hashes), drained=manager.drained())
    assert stop_ok, "native stop budget or result gate failed"
    assert reload_ok, "live reload action unverified"
    assert app, "Main-launched application scope unverified"
    if island_checks:
        assert manager.component_drained(island_checks.island_unit(ticket), island["cgroup"])
        assert not island_checks.LEGACY_TRIPWIRE.exists()
        island_checks.verify_binary_rollback()
        log("GPS_ISLAND_ROLLBACK", packaged=sorted(package_hashes), drained=manager.drained())
        print("GPS_ISLAND_SCENARIOS_OK", flush=True)
    print("GPS_MAIN_SCENARIOS_OK", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise SystemExit(1) from None
    finally:
        print("GPS_GUEST_DONE", flush=True)
