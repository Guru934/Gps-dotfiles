"""Guest verification entry point. Refuses to submit any job before isolation."""

import os
from pathlib import Path
import socket
import struct
import subprocess


def prove_isolation():
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    assert os.geteuid() == 4242
    assert "gps_supervision_fixture=1" in Path("/proc/cmdline").read_text().split()
    host_boot = os.environ["GPS_TEST_HOST_BOOT"]
    assert boot != host_boot
    assert Path("/proc/1/comm").read_text().strip() == "systemd"
    runtime = Path("/run/user/4242")
    assert runtime.stat().st_uid == 4242
    assert runtime.stat().st_mode & 0o777 == 0o700
    assert list(runtime.parent.iterdir()) == [runtime]
    assert not Path("/home").exists()
    assert list(Path("/sys/class/net").iterdir()) == [Path("/sys/class/net/lo")]
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(5)
        connection.connect(str(runtime / "systemd/private"))
        pid, uid, _ = struct.unpack("3i", connection.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    manager_group = Path(f"/proc/{pid}/cgroup").read_text().strip()
    assert uid == 4242 and Path(f"/proc/{pid}/comm").read_text().strip() == "systemd"
    assert "/user@4242.service/" in manager_group
    result = subprocess.run(
        ["systemctl", "--user", "show", "--property=Version", "--value"],
        env={"PATH": "/usr/bin", "HOME": "/fixture-home", "XDG_RUNTIME_DIR": str(runtime)},
        check=True, capture_output=True, text=True, timeout=10,
    )
    assert result.stdout.startswith("262"), result.stdout
    print(f"GPS_ISOLATION_OK guest_boot={boot} host_boot={host_boot} uid=4242 "
          f"manager={result.stdout.strip()} manager_pid={pid} manager_cgroup={manager_group}")


if __name__ == "__main__":
    try:
        prove_isolation()
        if os.environ.get("GPS_TEST_PROOF_ONLY") != "1":
            from test_scenarios import run

            run()
            print("GPS_SCENARIOS_OK")
    except Exception:
        import traceback

        traceback.print_exc()
    finally:
        print("GPS_GUEST_DONE")
