"""Run an unrelated same-UID Wayland clipboard helper outside gps.slice."""

import os
from pathlib import Path
import time

ENV_FILE = Path("/run/user/4242/gps-foreign-clip-display")


def main():
    deadline = time.monotonic() + 15
    display = ""
    while time.monotonic() < deadline:
        if ENV_FILE.is_file():
            display = ENV_FILE.read_text().strip()
            if display:
                break
        time.sleep(0.05)
    if not display:
        raise SystemExit("foreign clipboard display unset")
    env = {
        "PATH": "/usr/bin",
        "HOME": "/fixture-home",
        "XDG_RUNTIME_DIR": "/run/user/4242",
        "WAYLAND_DISPLAY": display,
    }
    os.execve("/usr/bin/wl-paste", ["/usr/bin/wl-paste", "--type", "text", "--watch", "/usr/bin/true"], env)


if __name__ == "__main__":
    main()
