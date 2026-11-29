"""Deterministic checks against the guest and host observation loops."""

import io
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent / "graphical"))
import accept
import run_sddm


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def monotonic_ns(self):
        return int(self.now * 1e9)

    def sleep(self, seconds):
        self.now += seconds


@pytest.mark.parametrize("durations, succeeds", [
    ([129], False),
    ([40], True),
    ([-119, 2], False),
    ([-12, 3], True),
    ([-12, 112], False),
])
def test_guest_probe_completion(monkeypatch, durations, succeeds):
    clock = Clock()
    monkeypatch.setattr(accept, "time", clock)
    calls = iter(durations)

    def probe():
        duration = next(calls)
        clock.sleep(abs(duration))
        if duration < 0:
            raise subprocess.CalledProcessError(6, ["hyprctl", "-j", "layers"])
        return "current layer"

    if succeeds:
        assert accept.eventually(probe, 120) == "current layer"
    else:
        with pytest.raises(AssertionError, match="Timed out"):
            accept.eventually(probe, 120)


@pytest.mark.parametrize("completion, succeeds", [(15.1, False), (3, True)])
def test_host_island_capture_completion(monkeypatch, completion, succeeds):
    clock = Clock()
    serial = io.BytesIO(
        b'GPS_SDDM_ISOLATION_OK\nGPS_ISLAND_VISUAL_BEFORE {}\n'
        b'GPS_ISLAND_LAYER {"output":"Virtual-1","pid":10,"x":10,"y":10}\nGPS_GUEST_DONE\n'
    )

    frames = iter((False, True))

    def capture(*args, deadline=None):
        current = next(frames)
        if current:
            clock.now = completion
        return current

    monkeypatch.setattr(run_sddm, "time", clock)
    monkeypatch.setattr(run_sddm, "select", SimpleNamespace(select=lambda *args: ([serial], [], [])))
    monkeypatch.setattr(run_sddm, "island_crop", capture)
    monkeypatch.setattr(run_sddm, "sample_island",
                        lambda frame, *args, **kwargs: bytes.fromhex("35f4af") * 100 if frame else b"")
    assert run_sddm.read_guest(None, serial, True, 30, True)[1]["island"] is succeeds


def test_qmp_ignores_timed_out_request_reply(monkeypatch):
    clock = Clock()
    vm = SimpleNamespace(stdin=io.BytesIO(), qmp_request_id=1)
    replies = iter([b'{"return":"old","id":1}', b'{"return":"new","id":2}'])
    monkeypatch.setattr(run_sddm, "time", clock)
    monkeypatch.setattr(run_sddm, "qmp_line", lambda *_: next(replies))
    assert run_sddm.qmp_command(vm, {"execute": "screendump"}, deadline=15) == "new"


def test_main_frame_completed_after_probe_budget(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(run_sddm, "time", clock)

    def late_probe(*args, **kwargs):
        clock.now = 15.1
        return {"visible": True, "host_after_ns": 14_900_000_000}

    monkeypatch.setattr(run_sddm, "observe_framebuffer", late_probe)
    assert run_sddm.poll_framebuffer(None, None, {}, "abcdef", 0, "run", 10, 15) is None
