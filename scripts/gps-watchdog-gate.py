#!/usr/bin/env python3
"""Bounded, detached process-identity gate for the GPS watchdog.

Process identity is not an IPC or rendering readiness check.
"""
import os
from pathlib import Path
import subprocess
import sys
import time

from gps_watchdog_lifecycle import Lifecycle, LifecycleError, auto_flag, find_process, runtime_paths


def log(message):
    try:
        path = Path.home() / '.config/quickshell/startup.log'
        with path.open('a', encoding='utf-8') as f:
            f.write(time.strftime('[%Y-%m-%d %H:%M:%S] ') + message + '\n')
    except OSError:
        pass


def timing(root, event):
    if os.environ.get('GPS_STARTUP_TRACE') == '1':
        try:
            subprocess.run([sys.executable, str(root / 'scripts/gps-startup-timing.py'), event],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=1, check=False)
        except (OSError, subprocess.SubprocessError):
            pass


def run(root, lifecycle, generation, executable=Path("/usr/bin/quickshell"), timeout=5.0):
    root = Path(root)
    configs = {"island": root / "island/IslandProduction.qml", "shell": root / "shell.qml"}
    seen = set()

    def ready():
        return all(find_process(executable, config) for config in configs.values())

    deadline = time.monotonic() + timeout
    try:
        while True:
            if lifecycle.read()["generation"] != generation:
                timing(root, "watchdog_skipped")
                log("GPS watchdog startup cancelled by a later lifecycle request")
                return 0
            present = {name for name, config in configs.items() if find_process(executable, config)}
            for name in sorted(present - seen):
                timing(root, f"{name}_process_validated")
            seen.update(present)
            if present == configs.keys():
                break
            if time.monotonic() >= deadline:
                timing(root, "watchdog_skipped")
                log("WARN: skipping watchdog startup; Island or main shell process not found")
                return 1
            time.sleep(0.1)
        state = lifecycle.start(auto_flag(), generation=generation, validate=ready)
        if state is None:
            timing(root, "watchdog_already_running")
            log("GPS watchdog already active or pending - not duplicating")
        else:
            timing(root, "watchdog_launched")
            log(f"GPS watchdog launched in {state['mode']} mode")
        return 0
    except (LifecycleError, OSError) as exc:
        timing(root, "watchdog_failed")
        log(f"WARN: watchdog startup gate failed: {exc}")
        return 1


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--find-process":
            pid = find_process(Path("/usr/bin/quickshell"), Path(sys.argv[2]))
            if pid is not None:
                print(pid)
            sys.exit(0 if pid is not None else 1)
        repo = Path(sys.argv[1]).resolve()
        base, scope = runtime_paths()
        sys.exit(run(repo, Lifecycle(base, scope, repo / "scripts/gps-watchdog"), int(sys.argv[2])))
    except (LifecycleError, OSError, ValueError) as exc:
        log(f"WARN: watchdog startup gate unavailable: {exc}")
        sys.exit(1)
