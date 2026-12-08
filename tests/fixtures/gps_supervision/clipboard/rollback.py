"""Authenticated, resumable guest root-only rollback fence and drain verification."""

import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys

sys.path.insert(0, "/fixture")
from clipboard_control import BINARY, ROLLBACK_FENCE, STORE

READY_PATH = Path("/run/user/4242/clipboard-rollback-ready")
SLOT_OWNER = Path("/run/user/4242/gps-probe-slot/owner.json")
DRIVER_CGROUP = "/system.slice/gps-test.service"


def atomic_write(path, content, mode=0o644):
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.replace(tmp, path)


def peer_cgroup(pid):
    data = Path(f"/proc/{pid}/cgroup").read_text().strip()
    if not data.startswith("0::/") or "\n" in data or ".." in Path(data[3:]).parts:
        return None
    return data[3:]


def is_live_owner_cgroup(cg):
    if not SLOT_OWNER.is_file():
        return False
    try:
        state = json.loads(SLOT_OWNER.read_text())
        owner = state.get("owner") or {}
        if owner.get("group") != cg:
            return False
        res = subprocess.run(
            ["/usr/bin/python3", "-c",
             "import sys; from control import Manager, compositor; "
             "c = compositor(Manager()); raise SystemExit(0 if c and c.get('group') == sys.argv[1] else 1)",
             cg],
            cwd="/fixture", user=4242, group=4242, extra_groups=[], check=False, timeout=15,
            env={"PATH": "/usr/bin", "HOME": "/fixture-home", "XDG_RUNTIME_DIR": "/run/user/4242",
                 "PYTHONDONTWRITEBYTECODE": "1"},
        )
        return res.returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def authenticate_peer(sock):
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    pid, uid, _ = struct.unpack("3i", creds)
    if uid != 4242 or pid <= 1:
        return False, "invalid_peer_uid"
    try:
        cg = peer_cgroup(pid)
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return False, "peer_exited"
    if cg == DRIVER_CGROUP or (cg is not None and is_live_owner_cgroup(cg)):
        return True, cg
    return False, f"unauthorized_cgroup:{cg}"


def check_drained():
    verified = subprocess.run(
        ["/usr/bin/python3", "-c",
         "from control import Manager; raise SystemExit(0 if Manager().drained() else 1)"],
        cwd="/fixture", user=4242, group=4242, extra_groups=[], check=False, timeout=30,
        env={"PATH": "/usr/bin", "HOME": "/fixture-home", "XDG_RUNTIME_DIR": "/run/user/4242",
             "PYTHONDONTWRITEBYTECODE": "1"},
    )
    if verified.returncode != 0:
        return False, "manager_not_drained"
    for entry in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = entry.read_bytes().split(b"\0")[:-1]
        except (FileNotFoundError, PermissionError):
            continue
        if argv and (argv[0] == os.fsencode(BINARY) or os.fsencode(STORE) in argv):
            return False, "clipboard_process_active"
        if argv[:4] == [b"/usr/bin/wl-paste", b"--type", b"text", b"--watch"] and os.fsencode(STORE) in argv:
            return False, "legacy_watcher_active"
    return True, None


def send_reply(sock, payload):
    try:
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
    except OSError:
        pass


def rollback():
    flags = set(Path("/proc/cmdline").read_text().split())
    if (os.geteuid() != 0 or not {"gps_supervision_fixture=1", "gps_sddm_fixture=1"} <= flags
            or not Path("/etc/os-release").read_text().startswith("ID=gps-fixture\n")):
        raise SystemExit("Clipboard rollback requires the disposable GPS SDDM guest")

    sock = socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(5)
        ok_auth, auth_info = authenticate_peer(sock)
        if not ok_auth:
            send_reply(sock, {"ok": False, "error": "unauthorized", "detail": auth_info})
            raise SystemExit(f"Clipboard rollback refused: {auth_info}")

        # Idempotent atomic fence: safely retryable even if interrupted before drain completes.
        atomic_write(ROLLBACK_FENCE, "supervised clipboard-text disabled after rollback\n", 0o644)

        drained, reason = check_drained()
        if not drained:
            # Never leave a stale completion marker on incomplete rollback.
            try:
                READY_PATH.unlink(missing_ok=True)
            except OSError:
                pass
            send_reply(sock, {"ok": False, "disabled": True, "drained": False, "error": reason})
            raise SystemExit(f"Clipboard rollback incomplete: {reason}")

        atomic_write(READY_PATH, "disabled\n", 0o644)
        print("\nGPS_CLIPBOARD_GUEST_ROLLBACK", json.dumps({"disabled": True, "drained": True}), flush=True)
        send_reply(sock, {"ok": True, "disabled": True, "drained": True})
    finally:
        sock.close()


if __name__ == "__main__":
    rollback()
