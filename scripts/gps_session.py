#!/usr/bin/env python3
"""Compositor-session validation and process ownership helpers for GPS.

Provides kernel-verified session identity via SO_PEERCRED on both the Hyprland
IPC socket and the Wayland display socket, plus PID-reuse-safe process lookup
and termination via pidfd and /proc/<pid>/{stat,cmdline,environ}.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
import struct
import sys
import time
from typing import Callable, Iterable, Optional

SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class SessionIdentityError(RuntimeError):
    """Raised when compositor session identity is missing, malformed, or ambiguous."""


@dataclass(frozen=True)
class SessionIdentity:
    uid: int
    runtime_dir: Path
    signature: str
    wayland_display: str
    compositor_pid: int
    compositor_start: int
    session_key: str
    session_token: str
    session_dir: Path
    network_socket: Path


def _is_safe_component(value: str) -> bool:
    return bool(value) and value not in (".", "..") and SAFE_COMPONENT_RE.fullmatch(value) is not None


def _read_proc_stat_fields(pid: int) -> tuple[int, int]:
    """Return (ppid, starttime_ticks) from /proc/<pid>/stat."""
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="strict")
    after_comm = raw.rsplit(")", 1)[1].split()
    return int(after_comm[1]), int(after_comm[19])


def _read_proc_cmdline(pid: int) -> list[str]:
    data = Path(f"/proc/{pid}/cmdline").read_bytes()
    parts = data.split(b"\0")
    if parts and parts[-1] == b"":
        parts = parts[:-1]
    return [os.fsdecode(part) for part in parts]


def _read_proc_environ(pid: int) -> dict[str, str]:
    data = Path(f"/proc/{pid}/environ").read_bytes()
    env: dict[str, str] = {}
    for entry in data.split(b"\0"):
        if b"=" not in entry:
            continue
        k, v = entry.split(b"=", 1)
        env[os.fsdecode(k)] = os.fsdecode(v)
    return env


def _read_proc_exe(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return ""


def _socket_peer_pid(sock_path: Path, uid: int) -> int:
    before = sock_path.lstat()
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISSOCK(before.st_mode) or before.st_uid != uid:
        raise SessionIdentityError(f"Unsafe or non-socket endpoint: {sock_path}")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(1.0)
        client.connect(str(sock_path))
        creds = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        peer_pid, peer_uid, _ = struct.unpack("3i", creds)
        after = sock_path.lstat()
    if not os.path.samestat(before, after):
        raise SessionIdentityError(f"Endpoint replaced during validation: {sock_path}")
    if peer_uid != uid or peer_pid <= 1:
        raise SessionIdentityError(f"Unexpected endpoint peer uid={peer_uid} pid={peer_pid} on {sock_path}")
    return peer_pid


def _validate_private_dir(path: Path, uid: int, label: str) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise SessionIdentityError(f"Missing {label}: {path}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise SessionIdentityError(f"Unsafe {label} (not a real directory): {path}")
    if info.st_uid != uid or (info.st_mode & 0o022) != 0:
        raise SessionIdentityError(f"Unsafe permissions or ownership on {label}: {path}")


def resolve_session(env: Optional[dict[str, str]] = None, wait_seconds: float = 0.0) -> SessionIdentity:
    """Validate and return the authoritative compositor session identity."""
    source = os.environ if env is None else env
    uid = os.getuid()

    runtime_raw = source.get("XDG_RUNTIME_DIR", "")
    if not runtime_raw or not os.path.isabs(runtime_raw):
        raise SessionIdentityError("XDG_RUNTIME_DIR is missing or not absolute")
    runtime_dir = Path(runtime_raw)
    _validate_private_dir(runtime_dir, uid, "XDG_RUNTIME_DIR")

    sig = source.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    wayland = source.get("WAYLAND_DISPLAY", "")
    if not _is_safe_component(sig):
        raise SessionIdentityError("HYPRLAND_INSTANCE_SIGNATURE is missing or malformed")
    if not _is_safe_component(wayland):
        raise SessionIdentityError("WAYLAND_DISPLAY is missing or malformed")

    hypr_dir = runtime_dir / "hypr"
    instance_dir = hypr_dir / sig
    hypr_sock = instance_dir / ".socket.sock"
    wl_sock = runtime_dir / wayland

    # Only wait for transient socket bind if the instance directory already exists.
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        _validate_private_dir(hypr_dir, uid, "hypr runtime dir")
        _validate_private_dir(instance_dir, uid, "Hyprland instance dir")
        try:
            hypr_pid = _socket_peer_pid(hypr_sock, uid)
            wl_pid = _socket_peer_pid(wl_sock, uid)
            break
        except (FileNotFoundError, ConnectionRefusedError, TimeoutError) as exc:
            if time.monotonic() >= deadline:
                raise SessionIdentityError(f"Compositor sockets unavailable: {exc}") from exc
            time.sleep(0.05)

    if hypr_pid != wl_pid:
        raise SessionIdentityError(
            f"Ambiguous compositor session: {hypr_sock} pid={hypr_pid} != {wl_sock} pid={wl_pid}"
        )

    try:
        proc_dir = Path(f"/proc/{hypr_pid}")
        if proc_dir.stat().st_uid != uid:
            raise SessionIdentityError(f"Compositor pid={hypr_pid} UID mismatch")
        _, comp_start = _read_proc_stat_fields(hypr_pid)
    except (FileNotFoundError, ProcessLookupError, ValueError, OSError) as exc:
        raise SessionIdentityError(f"Cannot verify compositor process {hypr_pid}: {exc}") from exc

    # Re-verify sockets belong to the same pid after reading /proc.
    if _socket_peer_pid(hypr_sock, uid) != hypr_pid or _socket_peer_pid(wl_sock, uid) != hypr_pid:
        raise SessionIdentityError("Compositor identity changed during validation")

    session_key = hashlib.sha256(f"{sig}\0{wayland}".encode()).hexdigest()[:24]
    session_token = hashlib.sha256(
        f"{uid}\0{runtime_dir}\0{sig}\0{wayland}\0{hypr_pid}\0{comp_start}".encode()
    ).hexdigest()[:32]
    session_dir = runtime_dir / "gps" / "sessions" / session_key
    net_digest = hashlib.md5(sig.encode(), usedforsecurity=False).hexdigest()
    network_socket = runtime_dir / f"gps-net-{net_digest}.sock"

    return SessionIdentity(
        uid=uid,
        runtime_dir=runtime_dir,
        signature=sig,
        wayland_display=wayland,
        compositor_pid=hypr_pid,
        compositor_start=comp_start,
        session_key=session_key,
        session_token=session_token,
        session_dir=session_dir,
        network_socket=network_socket,
    )


def ensure_session_dir(session: SessionIdentity) -> Path:
    gps_root = session.runtime_dir / "gps"
    gps_root.mkdir(mode=0o700, exist_ok=True)
    if not gps_root.is_symlink() and gps_root.lstat().st_uid == session.uid:
        gps_root.chmod(0o700)
    _validate_private_dir(gps_root, session.uid, "gps runtime dir")
    sessions_root = gps_root / "sessions"
    sessions_root.mkdir(mode=0o700, exist_ok=True)
    if not sessions_root.is_symlink() and sessions_root.lstat().st_uid == session.uid:
        sessions_root.chmod(0o700)
    _validate_private_dir(sessions_root, session.uid, "gps sessions dir")
    session.session_dir.mkdir(mode=0o700, exist_ok=True)
    if not session.session_dir.is_symlink() and session.session_dir.lstat().st_uid == session.uid:
        session.session_dir.chmod(0o700)
    _validate_private_dir(session.session_dir, session.uid, "session dir")
    return session.session_dir


def _basename(arg: str) -> str:
    return Path(arg).name if arg else ""


def _has_prog(argv: list[str], exe: str, name: str) -> bool:
    if exe and _basename(exe) == name:
        return True
    return any(_basename(a) == name for a in argv[:2])


def _role_matcher(role: str) -> Callable[[list[str], str], bool]:
    if role == "shell":
        return lambda argv, exe: (
            _has_prog(argv, exe, "quickshell")
            and any(_basename(a) == "shell.qml" or a.endswith("/shell.qml") for a in argv[1:])
        )
    if role == "island":
        return lambda argv, exe: (
            _has_prog(argv, exe, "quickshell")
            and any("IslandProduction.qml" in a for a in argv[1:])
        )
    if role == "tide_island":
        return lambda argv, exe: (
            _has_prog(argv, exe, "quickshell")
            and any("tide-island" in a for a in argv[1:])
        )
    if role == "awww":
        return lambda argv, exe: _has_prog(argv, exe, "awww-daemon")
    if role == "mpvpaper":
        return lambda argv, exe: _has_prog(argv, exe, "mpvpaper")
    if role == "clip_text":
        return lambda argv, exe: (
            _has_prog(argv, exe, "wl-paste")
            and "--type" in argv
            and "text" in argv
            and any("gps-clip-store" in a for a in argv)
        )
    if role == "clip_image":
        return lambda argv, exe: (
            _has_prog(argv, exe, "wl-paste")
            and "--type" in argv
            and "image" in argv
            and any("gps-clip-store" in a for a in argv)
        )
    if role == "clip_any":
        return lambda argv, exe: (
            _has_prog(argv, exe, "wl-paste")
            and (
                any("gps-clip-store" in a for a in argv)
                or ("cliphist" in " ".join(argv) and "store" in argv)
            )
        )
    if role == "polkit":
        agents = {
            "hyprpolkitagent",
            "polkit-kde-authentication-agent-1",
            "polkit-gnome-authentication-agent-1",
            "polkit-mate-authentication-agent-1",
            "pantheon-polkit-agent",
            "lxpolkit",
        }
        custom_pat = os.environ.get("POLKIT_AGENT_PATTERN", "").strip()
        custom_bin = os.environ.get("POLKIT_AGENT_BIN", "").strip()
        if custom_bin:
            agents.add(_basename(custom_bin))
        def _match_polkit(argv: list[str], exe: str) -> bool:
            if not argv:
                return False
            base0 = _basename(argv[0])
            if base0 in {"fish", "bash", "sh", "dash", "zsh"}:
                return False
            if base0 in agents or _basename(exe) in agents:
                return True
            if custom_pat and re.search(custom_pat, " ".join(argv)):
                return True
            return False
        return _match_polkit
    if role == "awatcher":
        return lambda argv, exe: _has_prog(argv, exe, "awatcher")
    if role == "wallpaper_watcher":
        return lambda argv, exe: (
            bool(argv and "python" in _basename(argv[0]))
            and any(_basename(a) in {"gps_wallpaper.py", "gps-wallpaper"} for a in argv[1:])
            and "watch" in argv[1:]
        )
    if role == "watchdog":
        return lambda argv, exe: (
            bool(argv and "python" in _basename(argv[0]))
            and any(_basename(a) == "gps-watchdog" for a in argv[1:])
        )
    if role == "device_watcher":
        return lambda argv, exe: (
            _has_prog(argv, exe, "gps-device-watcher")
            or (
                len(argv) >= 2
                and "python" in _basename(argv[0])
                and argv[1] != "-c"
                and any(_basename(a) == "gps-device-watcher" for a in argv[1:3])
            )
        )
    raise ValueError(f"Unknown GPS role: {role}")


def _verify_proc_belongs_to_session(
    session: SessionIdentity,
    pid: int,
    matcher: Callable[[list[str], str], bool],
    expected_start: Optional[int] = None,
) -> Optional[int]:
    """Return starttime if pid belongs to session and matches role, else None."""
    if pid <= 1 or pid == os.getpid():
        return None
    proc_dir = Path(f"/proc/{pid}")
    try:
        if proc_dir.stat().st_uid != session.uid:
            return None
        _, starttime = _read_proc_stat_fields(pid)
        if expected_start is not None and starttime != expected_start:
            return None
        if starttime < session.compositor_start:
            return None
        argv = _read_proc_cmdline(pid)
        exe = _read_proc_exe(pid)
        if not matcher(argv, exe):
            return None
        env = _read_proc_environ(pid)
    except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError, OSError):
        return None

    if env.get("HYPRLAND_INSTANCE_SIGNATURE") != session.signature:
        return None
    if env.get("WAYLAND_DISPLAY") != session.wayland_display:
        return None
    token = env.get("GPS_SESSION_TOKEN")
    if token is not None and token != session.session_token:
        return None
    return starttime


def _self_pids() -> set[int]:
    """Exclude only this process and the direct launcher script invoking it."""
    excluded = {os.getpid()}
    ppid = os.getppid()
    if ppid > 1:
        try:
            argv = _read_proc_cmdline(ppid)
            if any(_basename(a) in {"run-gps.fish", "switch-island.fish", "gps-start-safe", "gps-watchdog"} for a in argv):
                excluded.add(ppid)
        except OSError:
            pass
    return excluded


def _load_records(session: SessionIdentity) -> dict[str, list[dict]]:
    path = session.session_dir / "processes.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}
    except OSError:
        return {}
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != session.uid:
            return {}
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_records(session: SessionIdentity, records: dict[str, list[dict]]) -> None:
    ensure_session_dir(session)
    path = session.session_dir / "processes.json"
    tmp = session.session_dir / f".processes.json.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(records, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def find_owned_pids_multi(session: SessionIdentity, roles: Iterable[str]) -> dict[str, list[tuple[int, int]]]:
    """Return {role: [(pid, starttime), ...]} using a single /proc scan across roles."""
    role_list = list(dict.fromkeys(roles))
    matchers = {role: _role_matcher(role) for role in role_list}
    exclude = _self_pids()
    found: dict[str, dict[int, int]] = {role: {} for role in role_list}

    records = _load_records(session)
    for role in role_list:
        matcher = matchers[role]
        for entry in records.get(role, []):
            if not isinstance(entry, dict):
                continue
            if entry.get("session_token") != session.session_token:
                continue
            pid = entry.get("pid")
            expected_start = entry.get("starttime")
            if not isinstance(pid, int) or not isinstance(expected_start, int) or pid in exclude:
                continue
            verified_start = _verify_proc_belongs_to_session(session, pid, matcher, expected_start=expected_start)
            if verified_start is not None:
                found[role][pid] = verified_start

    try:
        entries = os.listdir("/proc")
    except OSError:
        entries = []
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid in exclude:
            continue
        proc_dir = Path(f"/proc/{pid}")
        try:
            if proc_dir.stat().st_uid != session.uid:
                continue
            _, starttime = _read_proc_stat_fields(pid)
            if starttime < session.compositor_start:
                continue
            argv = _read_proc_cmdline(pid)
            exe = _read_proc_exe(pid)
            matched_roles = [role for role in role_list if pid not in found[role] and matchers[role](argv, exe)]
            if not matched_roles:
                continue
            env = _read_proc_environ(pid)
        except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError, OSError):
            continue
        if env.get("HYPRLAND_INSTANCE_SIGNATURE") != session.signature:
            continue
        if env.get("WAYLAND_DISPLAY") != session.wayland_display:
            continue
        token = env.get("GPS_SESSION_TOKEN")
        if token is not None and token != session.session_token:
            continue
        for role in matched_roles:
            found[role][pid] = starttime

    return {role: sorted(found[role].items()) for role in role_list}


def find_owned_pids(session: SessionIdentity, role: str) -> list[tuple[int, int]]:
    """Return sorted [(pid, starttime), ...] for live processes of role owned by session."""
    return find_owned_pids_multi(session, [role])[role]


def wait_role(session: SessionIdentity, role: str, timeout: float = 1.5) -> list[tuple[int, int]]:
    """Wait up to timeout seconds for at least one session-owned process of role."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        found = find_owned_pids(session, role)
        if found or time.monotonic() >= deadline:
            return found
        time.sleep(0.05)


def record_role(session: SessionIdentity, role: str, pids: Optional[Iterable[int]] = None) -> list[tuple[int, int]]:
    """Record verified owned processes for role inside the session state."""
    matcher = _role_matcher(role)
    verified: list[tuple[int, int]] = []
    if pids is None:
        verified = find_owned_pids(session, role)
    else:
        for pid in pids:
            start = _verify_proc_belongs_to_session(session, pid, matcher)
            if start is not None:
                verified.append((pid, start))
    records = _load_records(session)
    records[role] = [
        {"pid": pid, "starttime": start, "session_token": session.session_token}
        for pid, start in verified
    ]
    _save_records(session, records)
    return verified


def _owned_watchers_for_shell(session: SessionIdentity, shell_pid: int) -> list[tuple[int, int]]:
    """Find gps-device-watcher children strictly owned by shell_pid in this session."""
    matcher = _role_matcher("device_watcher")
    watchers: list[tuple[int, int]] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return watchers
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            ppid, starttime = _read_proc_stat_fields(pid)
            if ppid != shell_pid:
                continue
            env = _read_proc_environ(pid)
        except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError, OSError):
            continue
        if env.get("GPS_DEVICE_WATCHER_PARENT_PID") != str(shell_pid):
            continue
        if _verify_proc_belongs_to_session(session, pid, matcher, expected_start=starttime) is not None:
            watchers.append((pid, starttime))
    return watchers


def _open_verified_pidfd(
    session: SessionIdentity, pid: int, expected_start: int, matcher: Callable[[list[str], str], bool]
) -> Optional[int]:
    try:
        pidfd = os.pidfd_open(pid, 0)
    except OSError:
        return None
    if _verify_proc_belongs_to_session(session, pid, matcher, expected_start=expected_start) is None:
        os.close(pidfd)
        return None
    return pidfd


def _wait_pidfds(pidfds: list[tuple[int, int]], timeout: float) -> list[tuple[int, int]]:
    """Wait until pidfds exit or timeout expires. Returns list of still-alive (pid, pidfd)."""
    if not pidfds:
        return []
    poller = select.poll()
    by_fd = {fd: pid for pid, fd in pidfds}
    for fd in by_fd:
        poller.register(fd, select.POLLIN)
    deadline = time.monotonic() + max(0.0, timeout)
    remaining = dict(by_fd)
    while remaining:
        left_ms = int(max(0.0, (deadline - time.monotonic()) * 1000))
        events = poller.poll(left_ms)
        if not events:
            break
        for fd, _ in events:
            if fd in remaining:
                poller.unregister(fd)
                remaining.pop(fd)
                os.close(fd)
    return [(pid, fd) for fd, pid in remaining.items()]


def _wait_network_lock_free(session: SessionIdentity, timeout: float = 1.0) -> None:
    lock_path = session.network_socket.with_suffix(".lock")
    if not lock_path.exists():
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return
        except OSError:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return
        except BlockingIOError:
            time.sleep(0.05)
        finally:
            os.close(fd)


def stop_roles(session: SessionIdentity, roles: Iterable[str], timeout: float = 1.5) -> dict[str, str]:
    """Stop all processes for each requested role belonging to session in a single pass."""
    role_list = list(dict.fromkeys(roles))
    targets_by_role = find_owned_pids_multi(session, role_list)

    owned_watchers: list[tuple[int, int]] = []
    if "shell" in targets_by_role:
        watcher_matcher = _role_matcher("device_watcher")
        for shell_pid, _ in targets_by_role["shell"]:
            for w_pid, w_start in _owned_watchers_for_shell(session, shell_pid):
                w_fd = _open_verified_pidfd(session, w_pid, w_start, watcher_matcher)
                if w_fd is not None:
                    owned_watchers.append((w_pid, w_fd))

    active_by_role: dict[str, list[tuple[int, int]]] = {role: [] for role in role_list}
    all_active: list[tuple[str, int, int]] = []
    for role in role_list:
        matcher = _role_matcher(role)
        for pid, starttime in targets_by_role[role]:
            pidfd = _open_verified_pidfd(session, pid, starttime, matcher)
            if pidfd is None:
                continue
            try:
                signal.pidfd_send_signal(pidfd, signal.SIGTERM)
                active_by_role[role].append((pid, pidfd))
                all_active.append((role, pid, pidfd))
            except ProcessLookupError:
                os.close(pidfd)

    results = {role: "none" for role in role_list}
    if all_active:
        still_alive = _wait_pidfds([(pid, pidfd) for _, pid, pidfd in all_active], timeout)
        alive_set = {pid for pid, _ in still_alive}
        for role in role_list:
            role_pids = {pid for pid, _ in active_by_role[role]}
            if role_pids:
                results[role] = "killed" if (role_pids & alive_set) else "graceful"
        if still_alive:
            for _, pidfd in still_alive:
                try:
                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            for _, pidfd in _wait_pidfds(still_alive, 1.0):
                os.close(pidfd)

    if owned_watchers:
        # Parent exit (and EventsService Component.onDestruction + PDEATHSIG) stops the watcher.
        lingering = _wait_pidfds(owned_watchers, 1.5)
        if lingering:
            for _, pidfd in lingering:
                try:
                    signal.pidfd_send_signal(pidfd, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            lingering = _wait_pidfds(lingering, 1.0)
            for _, pidfd in lingering:
                try:
                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            for _, pidfd in _wait_pidfds(lingering, 0.5):
                os.close(pidfd)

    if "shell" in role_list:
        _wait_network_lock_free(session, timeout=1.0)

    records = _load_records(session)
    changed = False
    for role in role_list:
        if role in records:
            records.pop(role, None)
            changed = True
    if changed:
        _save_records(session, records)

    return results


def stop_role(session: SessionIdentity, role: str, timeout: float = 1.5) -> str:
    """Stop all processes for role belonging to session, waiting for exit."""
    return stop_roles(session, [role], timeout=timeout)[role]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="GPS session ownership controller")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate", help="Validate compositor session and print metadata")
    p_val.add_argument("--wait", type=float, default=0.0)
    p_val.add_argument("--fish-env", action="store_true")

    p_find = sub.add_parser("find", help="Find owned PIDs for a role")
    p_find.add_argument("role")

    p_wait = sub.add_parser("wait-role", help="Wait for owned PIDs of a role")
    p_wait.add_argument("role")
    p_wait.add_argument("--timeout", type=float, default=1.5)

    p_stop = sub.add_parser("stop", help="Stop owned processes for a role")
    p_stop.add_argument("role")
    p_stop.add_argument("--timeout", type=float, default=1.5)

    p_stop_roles = sub.add_parser("stop-roles", help="Stop owned processes for multiple roles in one pass")
    p_stop_roles.add_argument("roles", nargs="+")
    p_stop_roles.add_argument("--timeout", type=float, default=1.5)

    p_rec = sub.add_parser("record", help="Record owned PIDs for a role")
    p_rec.add_argument("role")
    p_rec.add_argument("pids", nargs="*", type=int)

    args = parser.parse_args(argv)
    wait = getattr(args, "wait", 0.0)
    try:
        session = resolve_session(wait_seconds=wait)
    except SessionIdentityError as exc:
        print(f"GPS session validation failed: {exc}", file=sys.stderr)
        return 2

    if args.cmd == "validate":
        ensure_session_dir(session)
        if args.fish_env:
            lock_path = session.session_dir / "startup.lock"
            print(f"GPS_SESSION_DIR={session.session_dir}")
            print(f"GPS_STARTUP_LOCK={lock_path}")
            print(f"GPS_SESSION_TOKEN={session.session_token}")
            print(f"GPS_COMPOSITOR_PID={session.compositor_pid}")
            print(f"GPS_COMPOSITOR_START={session.compositor_start}")
            print(f"GPS_SESSION_KEY={session.session_key}")
        else:
            print(json.dumps({
                "session_dir": str(session.session_dir),
                "session_key": session.session_key,
                "session_token": session.session_token,
                "compositor_pid": session.compositor_pid,
                "compositor_start": session.compositor_start,
                "network_socket": str(session.network_socket),
            }))
        return 0

    if args.cmd == "find":
        for pid, _ in find_owned_pids(session, args.role):
            print(pid)
        return 0

    if args.cmd == "wait-role":
        for pid, _ in wait_role(session, args.role, timeout=args.timeout):
            print(pid)
        return 0

    if args.cmd == "stop":
        status = stop_role(session, args.role, timeout=args.timeout)
        print(status)
        return 0

    if args.cmd == "stop-roles":
        statuses = stop_roles(session, args.roles, timeout=args.timeout)
        for role, status in statuses.items():
            print(f"{role}:{status}")
        return 0

    if args.cmd == "record":
        pids = args.pids if args.pids else None
        recorded = record_role(session, args.role, pids=pids)
        for pid, _ in recorded:
            print(pid)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
