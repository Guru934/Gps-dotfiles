"""Route fixture requests through an actual Hyprland startup-hook child."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time

sys.path.insert(0, "/fixture")
from control import RELAY_COMMAND_TIMEOUT, RUNTIME, cgroup, fixture_only


def run_control(action):
    try:
        result = subprocess.run([sys.executable, "/fixture/control.py", json.dumps(action)],
                                text=True, capture_output=True, timeout=RELAY_COMMAND_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"result": "controller-timeout"}
    if result.returncode:
        return {"result": "controller-exited", "code": result.returncode,
                "stderr": result.stderr.strip()}
    return json.loads(result.stdout)


def handle(peer, dispatch):
    with peer, peer.makefile("rb") as stream:
        peer.settimeout(RELAY_COMMAND_TIMEOUT + 2)
        pid, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid() or cgroup(pid) != "/system.slice/gps-test.service":
            return
        request = json.loads(stream.readline(4096))
        received = time.monotonic_ns()
        reply = dispatch(request)
        if "timing" in reply:
            reply["timing"]["owner_request_received_ns"] = received
        peer.sendall(json.dumps(reply).encode() + b"\n")


def process_chain():
    ancestors = []
    pid = os.getpid()
    while pid > 1 and len(ancestors) < 12:
        process = Path(f"/proc/{pid}")
        try:
            fields = (process / "stat").read_text().rsplit(")", 1)[1].split()
            try:
                executable = str((process / "exe").readlink())
            except PermissionError:
                # PAM may mark the stock manager non-dumpable. The driver
                # separately verifies the compositor executable and lifetime.
                executable = None
            ancestors.append({"pid": pid, "exe": executable, "parent": int(fields[1]),
                              "started": int(fields[19])})
        except FileNotFoundError:
            break
        pid = int(fields[1])
    return ancestors


def main(*, prepare=True, dispatch=run_control):
    fixture_only()
    values = {key: os.environ.get(key) for key in (
        "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "INVOCATION_ID",
        "XDG_SESSION_ID", "XDG_SEAT", "XDG_VTNR")}
    values.update(pid=os.getpid(), group=cgroup(), ancestors=process_chain())
    # Make the initial admission from the startup callback itself. Later
    # requests use this fixture-only relay to exercise the same kernel origin.
    if prepare:
        values["prepare"] = run_control(["prepare", None, None])
    with socket.socket(socket.AF_UNIX) as relay, ThreadPoolExecutor(4) as workers:
        relay.bind(str(RUNTIME / "hypr-hook-control"))
        relay.listen()
        temporary = RUNTIME / "hook.tmp"
        temporary.write_text(json.dumps(values))
        temporary.replace(RUNTIME / "hook.json")
        while True:
            peer, _ = relay.accept()
            workers.submit(handle, peer, dispatch)


if __name__ == "__main__":
    main()
