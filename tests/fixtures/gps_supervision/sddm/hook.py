"""Run controls inside the real SDDM-launched compositor cgroup."""

import subprocess
import sys

sys.path.insert(0, "/fixture/graphical")
from hook import main, run_control


def dispatch(request):
    if request == ["fixture-logout", None, None]:
        actor = subprocess.Popen(["/usr/bin/uwsm", "stop"], stdin=subprocess.DEVNULL)
        return {"result": "logout-requested", "caller": actor.pid}
    return run_control(request)


main(prepare=False, dispatch=dispatch)
