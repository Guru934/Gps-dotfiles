#!/usr/bin/env python3
"""Opt-in, bounded startup event recorder; never a readiness oracle."""
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

EVENTS = frozenset(('startup_entry', 'notification_owner_validated',
    'compositor_ipc_ready', 'compositor_ipc_timeout', 'cleanup_complete',
    'wallpaper_restore_complete', 'theme_extraction_complete', 'island_launch',
    'island_process_validated', 'shell_launch', 'shell_process_validated',
    'watchdog_launched', 'watchdog_already_running', 'watchdog_skipped',
    'watchdog_gate_busy', 'watchdog_failed',
    'startup_complete'))
MAX_BYTES = 256 * 1024


def emit(event):
    if os.environ.get('GPS_STARTUP_TRACE') != '1' or event not in EVENTS:
        return
    cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
    directory = cache / 'gps'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid():
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(directory / 'startup-timing.jsonl', flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        def safe_id(value):
            return value if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value) else ''
        try:
            boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        except OSError:
            boot = ''
        record = {'event': event, 'monotonic_ns': time.monotonic_ns(),
                  'boot_id': safe_id(boot),
                  'session_id': safe_id(os.environ.get('XDG_SESSION_ID', '')),
                  'run_id': safe_id(os.environ.get('GPS_STARTUP_RUN_ID', ''))}
        line = (json.dumps(record, separators=(',', ':')) + '\n').encode()
        if os.fstat(fd).st_size + len(line) <= MAX_BYTES:
            os.write(fd, line)
    finally:
        os.close(fd)


if __name__ == '__main__':
    try:
        if len(sys.argv) == 2:
            emit(sys.argv[1])
    except Exception:
        pass  # Diagnostics must never prevent startup.
