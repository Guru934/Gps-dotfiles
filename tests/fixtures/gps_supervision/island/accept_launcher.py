"""Verify actual Island launcher applications across native component restart."""

import json
from pathlib import Path
import socket
import struct

from accept import eventually
from accept_main import facts, identity, log
from control import RUNTIME, Slot
from island_control import ipc, native_identity

PAYLOAD = ["two words", "${HOME}", "$(: > /run/user/4242/island-argv-expanded);*"]


def responsive(name):
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(2)
        peer.connect(str(RUNTIME / f"island-app-{name}"))
        pid, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        assert uid == 4242
        peer.sendall(b"ping")
        assert peer.recv(16) == b"pong"
    argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode().split("\0")[:-1]
    cwd = Path(f"/proc/{pid}/cwd").readlink()
    return {**identity(pid), "argv": argv, "cwd": str(cwd)}


def exercise(manager, ticket, hook, main, island):
    from accept_island import main_responsive, owned, start, stop, wait_for_ipc

    wait_for_ipc(manager, ticket, island)
    with Slot() as slot:
        state = slot.load()

    def activate(entry, *, action="", args=(), unscoped=False):
        data = dict(id=f"gps-scope-{entry}", action=action, args=args, unscoped=unscoped)
        def query(probe):
            reply = ipc(manager, state, "fixtureLauncher", island["invocation"], (json.dumps(probe),))
            return json.loads(reply)["ok"]

        assert eventually(lambda: query({"open": True}), 15)
        assert query(data), data

    activate("unscoped", unscoped=True)
    negative = eventually(lambda: responsive("unscoped"), 30)
    assert negative["cgroup"] == island["cgroup"], negative
    activate("unsupported")
    activate("scoped", args=PAYLOAD)
    activate("scoped", action="Verify", args=PAYLOAD)
    apps = {}
    for role in ("normal", "action"):
        app = eventually(lambda: responsive(role), 40)
        assert app["argv"] == ["/usr/bin/python3", "/fixture/island/launcher_payload.py", role, *PAYLOAD], app
        assert app["cwd"] == "/fixture/home-app", app
        unit = app["cgroup"].rsplit("/", 1)[-1]
        assert unit.endswith(".scope") and "/app-graphical.slice/" in app["cgroup"], app
        assert not app["cgroup"].startswith(island["cgroup"] + "/") and app["cgroup"] != island["cgroup"]
        assert manager.properties(unit, "ActiveState", "ControlGroup") == {
            "ActiveState": "active", "ControlGroup": app["cgroup"],
        }
        apps[role] = app
    assert not (RUNTIME / "island-app-unsupported").exists()
    stop(manager, ticket, island)
    assert not Path(f'/proc/{negative["pid"]}').exists(), negative
    assert all(responsive(role) == app for role, app in apps.items())
    assert facts(manager, ticket) == main
    main_responsive(hook, main)
    fresh = start(manager, ticket)
    registration = owned(manager, ticket, fresh)
    assert native_identity(manager, ticket) == fresh and fresh["invocation"] != island["invocation"]
    assert all(responsive(role) == app for role, app in apps.items())
    assert facts(manager, ticket) == main
    assert not (RUNTIME / "island-app-unsupported").exists()
    assert not (RUNTIME / "island-argv-expanded").exists()
    log("GPS_ISLAND_APP_SCOPES", ticket=ticket, old=island, fresh=fresh, apps=apps,
        unscoped=negative, unsupported_payload_absent=True, survived_stop_and_restart=True,
        main_pid=main["MainPID"])
    return fresh, registration, apps


def after_logout(apps):
    for name, app in apps.items():
        try:
            current = identity(app["pid"])
        except FileNotFoundError:
            continue
        assert current["start"] != app["start"], (name, current)
    log("GPS_ISLAND_APP_SCOPES_LOGOUT", exited=sorted(apps))
