"""Inert compositor and foreground role for the disposable guest."""

import json
import os
import selectors
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading

from control import (ENV, RUNTIME, Refused, cgroup, fixture_only, private_directory,
                     role_unit, session_unit, verify_dispatch)


def notify_ready():
    address = os.environ["NOTIFY_SOCKET"]
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.connect(address)
        sock.sendall(b"READY=1")


def encode(value):
    return json.dumps(value).encode() + b"\n"


def listen(path):
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            raise Refused("unsafe-fixture-endpoint")
        path.unlink()
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    server.listen()
    return server


def compositor(name):
    root = RUNTIME / f"probe-{name}"
    root.mkdir(mode=0o700, exist_ok=True)
    private_directory(root)
    with selectors.DefaultSelector() as ready:
        def add_listener(endpoint):
            server = listen(root / endpoint)
            ready.register(server, selectors.EVENT_READ, endpoint)

        def control(connection):
            with connection:
                pid, uid, _ = struct.unpack("3i", connection.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.geteuid() or cgroup(pid) != "/system.slice/gps-test.service":
                    connection.sendall(encode({"result": "wrong-driver"}))
                    return
                action, ticket, fault = json.loads(connection.makefile("rb").readline())
                if action == "ping":
                    answer = {"result": "alive", "pid": os.getpid(),
                              "invocation": os.environ["INVOCATION_ID"]}
                elif action == "unlink":
                    (root / "wayland").unlink()
                    answer = {"result": "unlinked"}
                elif action == "restore":
                    # The original listener can remain alive with no name.
                    add_listener("wayland")
                    answer = {"result": "restored"}
                elif action == "exit":
                    connection.sendall(encode({"result": "exiting"}))
                    os._exit(23)
                else:
                    result = subprocess.run(
                        [sys.executable, "/fixture/control.py",
                         json.dumps([action, ticket, fault])],
                        env={**ENV, "HYPRLAND_INSTANCE_SIGNATURE": "probe-a",
                             "WAYLAND_DISPLAY": "probe-a/wayland"},
                        capture_output=True, text=True, timeout=22,
                    )
                    answer = (json.loads(result.stdout) if result.returncode == 0 else
                              {"result": "controller-exited", "code": result.returncode})
                connection.sendall(encode(answer))

        for endpoint in ("wayland", "hypr", "control"):
            add_listener(endpoint)
        notify_ready()
        while True:
            for key, _ in ready.select():
                if key.data == "connection":
                    if data := key.fileobj.recv(4096):
                        key.fileobj.sendall(data)
                    else:
                        ready.unregister(key.fileobj)
                        key.fileobj.close()
                else:
                    client, _ = key.fileobj.accept()
                    if key.data == "control":
                        threading.Thread(target=control, args=(client,), daemon=True).start()
                    else:
                        ready.register(client, selectors.EVENT_READ, "connection")


def event(kind, ticket, **values):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(28)
        sock.connect(str(RUNTIME / "probe-test-events"))
        sock.sendall(encode({"event": kind, "ticket": ticket, **values}))
        if kind != "ready" and sock.makefile("rb").readline() != b"go\n":
            raise Refused("fixture barrier rejected activation")


def exit_log(ticket, name):
    with (RUNTIME / f"exit-{ticket}").open("a") as log:
        log.write(f"{name}-TERM\n")


def child(ticket):
    def stop(*_):
        exit_log(ticket, "child")
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    print("child-ready", flush=True)
    while True:
        signal.pause()


def role(ticket):
    verify_dispatch(ticket, role_unit(ticket))
    process = subprocess.Popen([sys.executable, __file__, "child", ticket],
                               stdout=subprocess.PIPE, text=True)

    def stop(*_):
        # Only the manager signals the child. Waiting here also guarantees
        # that the child termination is recorded and reaped before role exit.
        process.wait(timeout=2)
        exit_log(ticket, "role")
        if (RUNTIME / f"hold-stop-{ticket}").exists():
            event("terminating", ticket)
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    if process.stdout.readline() != "child-ready\n":
        raise Refused("child did not initialize")
    event("spawned", ticket, pid=os.getpid(), child=process.pid,
          invocation=os.environ["INVOCATION_ID"])
    verify_dispatch(ticket, role_unit(ticket))
    notify_ready()
    event("ready", ticket)
    while True:
        signal.pause()


def main():
    fixture_only()
    mode, identifier = sys.argv[1:]
    if mode == "admit":
        verify_dispatch(identifier, session_unit(identifier))
        event("admitting", identifier)
        verify_dispatch(identifier, session_unit(identifier))
    elif mode == "role":
        role(identifier)
    elif mode == "child":
        child(identifier)
    elif mode == "compositor":
        compositor(identifier)


if __name__ == "__main__":
    try:
        main()
    except (Refused, OSError, subprocess.SubprocessError) as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
