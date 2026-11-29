"""Fixed guest application launch and responsiveness probe."""

import json
import os
from pathlib import Path
import socket
import sys

sys.path.insert(0, "/fixture")
from control import MAIN_PROFILE, Manager, RUNTIME, Slot, cgroup, compositor, endpoints, role_unit
from fixture import listen

PAYLOAD = ("two words", "$HOME", "$(: > /run/user/4242/argv-expanded);*")
UNIT = "gps-main-fixture-app.scope"
SOCKET = RUNTIME / "gps-main-fixture-app"


def launch():
    manager = Manager()
    assert MAIN_PROFILE
    with Slot() as slot:
        state = slot.load()
    assert state is not None and state["phase"] == "open" and state["main_permit"]
    assert state["ticket"] == os.environ["GPS_MAIN_TICKET"]
    owner = compositor(manager)
    assert owner == state["owner"] and endpoints(owner, state["sockets"]) == state["sockets"]
    native = manager.properties(role_unit(state["ticket"]), "ActiveState", "MainPID", "ControlGroup")
    assert native["ActiveState"] == "active" and native["ControlGroup"] == cgroup()
    assert Path(f'/proc/{native["MainPID"]}/exe').readlink() == Path("/usr/bin/quickshell")
    binary = "/usr/bin/systemd-run"
    os.execv(binary, [binary, "--user", "--scope", "--slice=app.slice", "--collect",
                     "--expand-environment=no", "--unit=" + UNIT, "--",
                     "/usr/bin/python3", "/fixture/main/app.py", "serve", *PAYLOAD])


def serve(argv):
    assert tuple(argv) == PAYLOAD, argv
    with listen(SOCKET) as server:
        print("GPS_FIXTURE_APP_READY", os.getpid(), cgroup(), repr(argv), flush=True)
        while True:
            connection, _ = server.accept()
            with connection:
                connection.settimeout(1)
                if connection.recv(16) == b"ping":
                    connection.sendall(json.dumps([os.getpid(), cgroup(), argv]).encode())


def probe():
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(1)
        peer.connect(str(SOCKET))
        peer.sendall(b"ping")
        peer.shutdown(socket.SHUT_WR)
        with peer.makefile() as stream:
            return json.load(stream)


if __name__ == "__main__":
    if sys.argv[1:] == ["launch"]:
        launch()
    elif len(sys.argv) >= 2 and sys.argv[1] == "serve":
        serve(sys.argv[2:])
    else:
        raise SystemExit("invalid fixture app action")
