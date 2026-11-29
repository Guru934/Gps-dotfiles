"""Drive the original graphical contract suite from real SDDM/logind sessions."""

import os
import sys
import traceback

sys.path[:0] = ["/fixture/graphical", "/fixture"]
from accept import RUNTIME, acceptance, eventually, prove_graphical_guest, verify_launch
from accept_sddm import drain_login, greeter, login


class Login:
    def __init__(self, manager, sid):
        self.manager = manager
        self.sid = sid

    def wait(self, timeout):
        # SDDM owns the launcher. The guest checks actual session removal and
        # greeter return rather than reading the launcher's wait status.
        drain_login(self.manager, self.sid, timeout=max(timeout, 65))
        return "closed by SDDM"


def launch_session(manager):
    sid, hook, _, _ = login(manager, "a")
    owner, env = verify_launch(manager, hook)
    return Login(manager, sid), hook, owner, env


def main():
    prove_graphical_guest()
    print("GPS_SDDM_ISOLATION_OK", flush=True)
    if os.environ["GPS_TEST_PROOF_ONLY"] != "1":
        (RUNTIME / "probe-sddm").touch()
        eventually(greeter, 100)
        acceptance(launch_session)
        print("GPS_GRAPHICAL_OK", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise SystemExit(1) from None
    finally:
        print("GPS_GUEST_DONE", flush=True)
