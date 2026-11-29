"""Keep an unrelated watcher alive under its own parent and scope."""

import os
import subprocess

if __name__ == "__main__":
    child = subprocess.Popen(["/fixture/gps/scripts/gps-device-watcher"],
                             env={**os.environ, "GPS_DEVICE_WATCHER_PARENT_PID": str(os.getpid())})
    raise SystemExit(child.wait())
