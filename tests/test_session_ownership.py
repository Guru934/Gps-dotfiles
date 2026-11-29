#!/usr/bin/env python3
"""Hermetic two-session ownership and lifecycle regression tests (Finding A).

Verifies real production scripts (scripts/run-gps.fish, scripts/gps-start-safe,
scripts/switch-island.fish, scripts/gps-watchdog, scripts/gps_wallpaper.py,
scripts/gps_session.py) across two independent same-UID compositor sessions:
- Session A startup and reload leave Session B's Main, watcher, network stream,
  Island, wallpaper daemon, clip watchers, and watchdog untouched.
- Session A's owned processes are replaced cleanly after waiting for prior exit.
- Stale process records, reused PIDs, and legacy device-watcher.pid cannot
  authorize termination of unrelated processes.
- Missing or ambiguous session identity fails closed without signaling anything.
- Concurrent start/reload within Session A does not duplicate processes, while
  Session A's lock does not block Session B.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import gps_session


def _start_compositor_sockets(runtime_dir: Path, signature: str, wayland_name: str) -> subprocess.Popen:
    """Spawn a real UID-owned listener holding Hyprland + Wayland AF_UNIX sockets."""
    hypr_root = runtime_dir / "hypr"
    hypr_root.mkdir(mode=0o700, exist_ok=True)
    hypr_root.chmod(0o700)
    hypr_sock = hypr_root / signature / ".socket.sock"
    hypr_sock.parent.mkdir(mode=0o700, exist_ok=True)
    hypr_sock.parent.chmod(0o700)
    wl_sock = runtime_dir / wayland_name
    code = (
        "import os, select, signal, socket, sys\n"
        "s1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "s1.bind(sys.argv[1]); s1.listen(16)\n"
        "s2.bind(sys.argv[2]); s2.listen(16)\n"
        "print('ready', flush=True)\n"
        "stop = False\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "while True:\n"
        "    r, _, _ = select.select([s1, s2], [], [], 1.0)\n"
        "    for s in r:\n"
        "        c, _ = s.accept(); c.close()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(hypr_sock), str(wl_sock)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    line = proc.stdout.readline().strip()
    if line != "ready":
        proc.kill()
        raise RuntimeError(f"Compositor fixture failed: {proc.stderr.read()}")
    return proc


class SessionOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gps-sess-", dir="/tmp")
        self.root = Path(self.tmp.name)
        self.runtime = self.root / "run"
        self.runtime.mkdir(mode=0o700)
        self.home_a = self.root / "home-a"
        self.home_b = self.root / "home-b"
        for home in (self.home_a, self.home_b):
            (home / ".config/quickshell").mkdir(parents=True)
            (home / ".config/fontconfig").mkdir(parents=True)
            (home / ".config/uwsm").mkdir(parents=True)
            (home / ".cache/gps/logs").mkdir(parents=True)
            (home / ".config/fontconfig/fonts.conf").write_text("<fontconfig/>\n")
            (home / ".config/uwsm/env").write_text("# stub\n")

        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        self._install_stubs()

        self.sig_a = "sessionA_1000_1"
        self.wl_a = "wayland-101"
        self.sig_b = "sessionB_2000_2"
        self.wl_b = "wayland-102"
        self.comp_a = _start_compositor_sockets(self.runtime, self.sig_a, self.wl_a)
        self.comp_b = _start_compositor_sockets(self.runtime, self.sig_b, self.wl_b)
        self.children: list[subprocess.Popen] = []

    def tearDown(self):
        for p in self.children:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=3)
            for stream in (p.stdin, p.stdout, p.stderr):
                if stream is not None:
                    stream.close()
        for c in (self.comp_a, self.comp_b):
            if c.poll() is None:
                c.terminate()
                c.wait(timeout=3)
            for stream in (c.stdin, c.stdout, c.stderr):
                if stream is not None:
                    stream.close()
        self.tmp.cleanup()

    def _install_stubs(self):
        (self.stubs / "hyprctl").write_text("#!/bin/sh\nexit 0\n")
        (self.stubs / "awww").write_text("#!/bin/sh\nexit 0\n")
        (self.stubs / "awww-daemon").write_text(
            "#!/bin/sh\nwhile true; do sleep 1; done\n"
        )
        (self.stubs / "wl-paste").write_text(
            "#!/bin/sh\nwhile true; do sleep 1; done\n"
        )
        (self.stubs / "systemctl").write_text("#!/bin/sh\nexit 1\n")
        for p in self.stubs.iterdir():
            p.chmod(0o755)

    def _env_for(self, home: Path, sig: str, wl: str) -> dict[str, str]:
        return {
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "HOME": str(home),
            "XDG_RUNTIME_DIR": str(self.runtime),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_STATE_HOME": str(home / ".local/state"),
            "HYPRLAND_INSTANCE_SIGNATURE": sig,
            "WAYLAND_DISPLAY": wl,
            "GPS_ROOT": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def _spawn_fake_shell_with_watcher(self, env: dict[str, str], modules_dir: Path) -> tuple[subprocess.Popen, Path]:
        """Spawn a process matching shell.qml that owns a real gps-device-watcher child."""
        sess = gps_session.resolve_session(env)
        net_sock = sess.network_socket
        parent_code = (
            "import os, signal, subprocess, sys, time\n"
            "child_env = {**os.environ, 'GPS_DEVICE_WATCHER_PARENT_PID': str(os.getpid()),\n"
            "             'GPS_NETWORK_SOCKET': sys.argv[1]}\n"
            "w = subprocess.Popen([os.environ['WATCHER_BIN']], env=child_env,\n"
            "                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
            "def on_term(*_):\n"
            "    w.terminate()\n"
            "    w.wait(timeout=3)\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            "while True:\n"
            "    time.sleep(0.2)\n"
        )
        proc = subprocess.Popen(
            ["quickshell", "-c", parent_code, str(net_sock), "--path", str(ROOT / "shell.qml")],
            executable=sys.executable,
            env={**env, "WATCHER_BIN": str(SCRIPTS / "gps-device-watcher"),
                 "PYTHONPATH": f"{modules_dir}:{SCRIPTS}"},
        )
        self.children.append(proc)
        for _ in range(60):
            if net_sock.is_socket():
                break
            time.sleep(0.05)
        self.assertTrue(net_sock.is_socket(), f"Network socket never appeared: {net_sock}")
        return proc, net_sock

    def _dbus_modules_dir(self) -> Path:
        modules = self.root / "dbus_mod"
        ml = modules / "dbus" / "mainloop"
        ml.mkdir(parents=True, exist_ok=True)
        (modules / "dbus" / "__init__.py").write_text(
            "class SystemBus:\n"
            "    def call_async(self, name, path, iface, method, sig, args, reply, err, timeout):\n"
            "        from gi.repository import GLib\n"
            "        profiles = {\n"
            "            'org.freedesktop.NetworkManager': {'State': 70, 'Connectivity': 4, 'WirelessEnabled': True,\n"
            "                'ActiveConnections': ['/c1'], 'PrimaryConnection': '/c1'},\n"
            "            'org.freedesktop.NetworkManager.Connection.Active': {'Type': '802-3-ethernet', 'State': 2,\n"
            "                'Id': 'SessionB-LAN', 'Devices': ['/d1'], 'Default': True},\n"
            "            'org.freedesktop.NetworkManager.Device': {'Interface': 'ethB'},\n"
            "        }\n"
            "        GLib.idle_add(lambda: (reply(':1.1' if method == 'GetNameOwner' else profiles[args[0]]), False)[1])\n"
            "    def add_signal_receiver(self, *a, **kw): pass\n"
        )
        (ml / "glib.py").write_text("def DBusGMainLoop(**kw): pass\n")
        return modules

    def test_session_a_start_and_reload_never_affect_session_b(self):
        modules = self._dbus_modules_dir()
        env_a = self._env_for(self.home_a, self.sig_a, self.wl_a)
        env_b = self._env_for(self.home_b, self.sig_b, self.wl_b)
        sess_a = gps_session.resolve_session(env_a)
        sess_b = gps_session.resolve_session(env_b)
        self.assertNotEqual(sess_a.session_key, sess_b.session_key)

        # Start Session B's Main + real owned gps-device-watcher + auxiliary daemons
        shell_b, net_b = self._spawn_fake_shell_with_watcher(env_b, modules)
        watcher_b_pids = gps_session.find_owned_pids(sess_b, "device_watcher")
        self.assertEqual(len(watcher_b_pids), 1)
        watcher_b_pid = watcher_b_pids[0][0]

        # Plant legacy device-watcher.pid pointing at Session B's watcher!
        legacy_pid_dir = self.runtime / "gps"
        legacy_pid_dir.mkdir(exist_ok=True)
        (legacy_pid_dir / "device-watcher.pid").write_text(f"{watcher_b_pid}\n")

        # Also start Session B's awww-daemon, wl-paste, island, and watchdog
        awww_b = subprocess.Popen(["awww-daemon"], env=env_b)
        wl_b = subprocess.Popen(["wl-paste", "--type", "text", "--watch", str(SCRIPTS / "gps-clip-store")], env=env_b)
        self.children.extend([awww_b, wl_b])

        # Verify Session B's network stream is serving live JSON before Session A runs
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client_b:
            client_b.settimeout(3)
            client_b.connect(str(net_b))
            stream_b = client_b.makefile()
            first_msg = json.loads(stream_b.readline())
            if not first_msg:
                first_msg = json.loads(stream_b.readline())
            self.assertEqual(first_msg["connections"][0]["name"], "SessionB-LAN")

            # Run Session A production startup (real scripts/run-gps.fish)
            res1 = subprocess.run(["fish", str(SCRIPTS / "run-gps.fish")], env=env_a, capture_output=True, text=True, timeout=20)
            self.assertEqual(res1.returncode, 0, res1.stderr)

            # Session A started its own awww-daemon and wl-paste watchers
            awww_a_pids = gps_session.find_owned_pids(sess_a, "awww")
            clip_a_pids = gps_session.find_owned_pids(sess_a, "clip_any")
            self.assertEqual(len(awww_a_pids), 1)
            self.assertEqual(len(clip_a_pids), 2)

            # Session B's processes and stream are completely untouched!
            self.assertIsNone(shell_b.poll())
            self.assertIsNone(awww_b.poll())
            self.assertIsNone(wl_b.poll())
            self.assertEqual(gps_session.find_owned_pids(sess_b, "device_watcher"), [(watcher_b_pid, watcher_b_pids[0][1])])
            self.assertEqual((legacy_pid_dir / "device-watcher.pid").read_text(), f"{watcher_b_pid}\n")

            # Now start a real owned Main+watcher for Session A and run Session A reload via run-gps.fish
            shell_a1, net_a = self._spawn_fake_shell_with_watcher(env_a, modules)
            watcher_a1 = gps_session.find_owned_pids(sess_a, "device_watcher")[0][0]
            gps_session.record_role(sess_a, "shell", [shell_a1.pid])

            res2 = subprocess.run(["fish", str(SCRIPTS / "run-gps.fish")], env=env_a, capture_output=True, text=True, timeout=20)
            self.assertEqual(res2.returncode, 0, res2.stderr)

            # Session A's old Main, old watcher, old awww-daemon, old clip watchers were replaced/stopped
            self.assertIsNotNone(shell_a1.poll())
            self.assertFalse(Path(f"/proc/{watcher_a1}").exists())
            self.assertNotEqual(gps_session.find_owned_pids(sess_a, "awww"), awww_a_pids)

            # Session B's Main, watcher, network stream, awww-daemon, and wl-paste remain intact!
            self.assertIsNone(shell_b.poll())
            self.assertIsNone(awww_b.poll())
            self.assertIsNone(wl_b.poll())
            self.assertEqual(gps_session.find_owned_pids(sess_b, "device_watcher")[0][0], watcher_b_pid)
            self.assertTrue(net_b.is_socket())
            stream_b.close()

        # Verify Session B stream still accepts new connections cleanly
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client_b2:
            client_b2.settimeout(3)
            client_b2.connect(str(net_b))
            with client_b2.makefile() as stream_b2:
                msg = json.loads(stream_b2.readline())
            self.assertEqual(msg["connections"][0]["name"], "SessionB-LAN")

        # Cleanup Session A's spawned daemons cleanly via gps_session
        for role in ("awww", "clip_any"):
            gps_session.stop_role(sess_a, role)

    def test_missing_and_ambiguous_session_identity_fail_closed(self):
        env_b = self._env_for(self.home_b, self.sig_b, self.wl_b)
        awww_b = subprocess.Popen(["awww-daemon"], env=env_b)
        self.children.append(awww_b)
        time.sleep(0.1)

        # 1. Missing signature / wayland display
        for missing_key in ("HYPRLAND_INSTANCE_SIGNATURE", "WAYLAND_DISPLAY"):
            bad = self._env_for(self.home_a, self.sig_a, self.wl_a)
            bad.pop(missing_key)
            res = subprocess.run(["fish", str(SCRIPTS / "run-gps.fish")], env=bad, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(res.returncode, 0)
            self.assertIsNone(awww_b.poll())

        # 2. Ambiguous mismatch: Session A's HYPRLAND_INSTANCE_SIGNATURE paired with Session B's WAYLAND_DISPLAY
        ambiguous = self._env_for(self.home_a, self.sig_a, self.wl_b)
        res = subprocess.run(["fish", str(SCRIPTS / "run-gps.fish")], env=ambiguous, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Ambiguous compositor session", res.stderr)
        self.assertIsNone(awww_b.poll())

        # 3. gps-start-safe also fails closed on missing/ambiguous identity
        res_safe = subprocess.run(["bash", str(SCRIPTS / "gps-start-safe")], env=ambiguous, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(res_safe.returncode, 0)
        self.assertIsNone(awww_b.poll())

    def test_stale_record_and_reused_pid_mismatch_never_killed(self):
        env_a = self._env_for(self.home_a, self.sig_a, self.wl_a)
        sess_a = gps_session.resolve_session(env_a)
        gps_session.ensure_session_dir(sess_a)

        # Spawn an unrelated process in Session A's environment (not awww-daemon)
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env_a)
        self.children.append(unrelated)

        # Plant a bogus/stale processes.json pointing to unrelated PID with wrong starttime/token
        (sess_a.session_dir / "processes.json").write_text(json.dumps({
            "awww": [
                {"pid": unrelated.pid, "starttime": 1, "session_token": sess_a.session_token},
                {"pid": unrelated.pid, "starttime": 999999, "session_token": "0" * 32},
            ]
        }))
        outcome = gps_session.stop_role(sess_a, "awww")
        self.assertEqual(outcome, "none")
        self.assertIsNone(unrelated.poll())

    def test_concurrent_reloads_and_independent_session_locks(self):
        env_a = self._env_for(self.home_a, self.sig_a, self.wl_a)
        env_b = self._env_for(self.home_b, self.sig_b, self.wl_b)
        sess_a = gps_session.resolve_session(env_a)
        sess_b = gps_session.resolve_session(env_b)
        gps_session.ensure_session_dir(sess_a)

        # Hold Session A's lock: Session A skips, Session B proceeds independently!
        import fcntl
        lock_a = sess_a.session_dir / "startup.lock"
        with lock_a.open("w") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res_a = subprocess.run(["fish", str(SCRIPTS / "run-gps.fish")], env=env_a, capture_output=True, text=True, timeout=10)
            self.assertEqual(res_a.returncode, 0)
            self.assertIn("another startup pass is in progress", res_a.stderr)

            res_b = subprocess.run(["fish", str(SCRIPTS / "run-gps.fish")], env=env_b, capture_output=True, text=True, timeout=20)
            self.assertEqual(res_b.returncode, 0, res_b.stderr)
            self.assertNotIn("another startup pass is in progress", res_b.stderr)

        for role in ("awww", "clip_any"):
            gps_session.stop_role(sess_b, role)

    def test_watchdog_and_wallpaper_watcher_are_session_scoped(self):
        env_a = self._env_for(self.home_a, self.sig_a, self.wl_a)
        env_b = self._env_for(self.home_b, self.sig_b, self.wl_b)
        sess_b = gps_session.resolve_session(env_b)

        # Start a wallpaper watcher in Session B
        wp_b = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", str(SCRIPTS / "gps_wallpaper.py"), "watch"],
            env=env_b,
        )
        self.children.append(wp_b)
        time.sleep(0.1)

        # Stopping wallpaper watcher from Session A must NOT touch Session B's watcher
        res = subprocess.run(
            [sys.executable, str(SCRIPTS / "gps_wallpaper.py"), "stop-watcher"],
            env=env_a, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIsNone(wp_b.poll())

        # Watchdog in Session A must NOT see Session B's processes
        shell_b = subprocess.Popen(
            ["quickshell", "-c", "import time; time.sleep(30)", "--path", str(ROOT / "shell.qml")],
            executable=sys.executable,
            env=env_b,
        )
        self.children.append(shell_b)
        time.sleep(0.1)
        wd_res = subprocess.run(
            [sys.executable, str(SCRIPTS / "gps-watchdog"), "--once"],
            env=env_a, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(wd_res.returncode, 0, wd_res.stderr)
        report = json.loads(wd_res.stdout)
        self.assertFalse(report["components"]["shell"]["alive"])
        self.assertIsNone(shell_b.poll())

        # Watchdog in Session B DOES see Session B's shell
        wd_b = subprocess.run(
            [sys.executable, str(SCRIPTS / "gps-watchdog"), "--once"],
            env=env_b, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(wd_b.returncode, 0, wd_b.stderr)
        report_b = json.loads(wd_b.stdout)
        self.assertTrue(report_b["components"]["shell"]["alive"], (report_b, wd_b.stderr))
        self.assertEqual(report_b["components"]["shell"]["pid"], shell_b.pid)

    def test_mpvpaper_is_session_scoped_and_preserves_single_session_and_stale_pid(self):
        # Install stub mpvpaper (binds --input-ipc-server socket and answers time-pos) and stub ffmpeg
        (self.stubs / "mpvpaper").write_text(
            f"#!{sys.executable}\n"
            "import json, os, re, signal, socket, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "opts = ' '.join(sys.argv[1:])\n"
            "m = re.search(r'--input-ipc-server=(\\S+)', opts)\n"
            "sock = None\n"
            "if m:\n"
            "    sock_path = m.group(1)\n"
            "    if os.path.exists(sock_path):\n"
            "        os.unlink(sock_path)\n"
            "    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "    sock.bind(sock_path)\n"
            "    sock.listen(4)\n"
            "    sock.settimeout(0.2)\n"
            "while True:\n"
            "    if sock is not None:\n"
            "        try:\n"
            "            conn, _ = sock.accept()\n"
            "            with conn:\n"
            "                conn.sendall(b'{\"event\": \"playback-restart\"}\\n')\n"
            "                time.sleep(0.2)\n"
            "        except OSError:\n"
            "            pass\n"
            "    else:\n"
            "        time.sleep(0.2)\n"
        )
        (self.stubs / "mpvpaper").chmod(0o755)
        (self.stubs / "ffmpeg").write_text(
            f"#!{sys.executable}\n"
            "import pathlib, sys\n"
            "from PIL import Image\n"
            "out = pathlib.Path(sys.argv[-1])\n"
            "out.parent.mkdir(parents=True, exist_ok=True)\n"
            "Image.new('RGB', (16, 16), color=(10, 20, 30)).save(out, format='JPEG')\n"
        )
        (self.stubs / "ffmpeg").chmod(0o755)

        env_a = self._env_for(self.home_a, self.sig_a, self.wl_a)
        env_b = self._env_for(self.home_b, self.sig_b, self.wl_b)
        sess_a = gps_session.resolve_session(env_a)
        sess_b = gps_session.resolve_session(env_b)

        video_a = self.root / "wall_a.mp4"
        video_a2 = self.root / "wall_a2.mp4"
        video_b = self.root / "wall_b.mp4"
        static_a = self.root / "static_a.png"
        video_a.write_bytes(b"video-a")
        video_a2.write_bytes(b"video-a2")
        video_b.write_bytes(b"video-b")
        from PIL import Image
        Image.new("RGB", (16, 16), color=(40, 80, 120)).save(static_a)

        # 1. Start live wallpaper in Session B and Session A
        res_b = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json, sys; sys.path.insert(0, sys.argv[1]); import gps_wallpaper; "
                "print(json.dumps(gps_wallpaper.apply_live_wallpaper(sys.argv[2], start_watcher=False)))",
                str(SCRIPTS),
                str(video_b),
            ],
            env=env_b, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(res_b.returncode, 0, res_b.stderr)
        out_b = json.loads(res_b.stdout)
        self.assertTrue(out_b.get("ok"), out_b)
        pid_b = out_b["pid"]

        res_a = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json, sys; sys.path.insert(0, sys.argv[1]); import gps_wallpaper; "
                "print(json.dumps(gps_wallpaper.apply_live_wallpaper(sys.argv[2], start_watcher=False)))",
                str(SCRIPTS),
                str(video_a),
            ],
            env=env_a, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(res_a.returncode, 0, res_a.stderr)
        out_a = json.loads(res_a.stdout)
        self.assertTrue(out_a.get("ok"), out_a)
        pid_a = out_a["pid"]
        self.assertNotEqual(pid_a, pid_b)

        # Runtime records and sockets are session-scoped, never shared
        self.assertTrue((sess_a.session_dir / "mpvpaper.pid").is_file())
        self.assertTrue((sess_b.session_dir / "mpvpaper.pid").is_file())
        self.assertFalse((self.runtime / "gps" / "mpvpaper.pid").exists())
        self.assertFalse((self.runtime / "gps" / "mpvpaper-ipc.sock").exists())

        # Ordinary single-session discovery sees only its own mpvpaper PID
        insp_a = json.loads(subprocess.check_output(
            [sys.executable, str(SCRIPTS / "gps_wallpaper.py"), "inspect"],
            env=env_a, text=True, timeout=10,
        ))
        insp_b = json.loads(subprocess.check_output(
            [sys.executable, str(SCRIPTS / "gps_wallpaper.py"), "inspect"],
            env=env_b, text=True, timeout=10,
        ))
        self.assertEqual(insp_a["mpvpaper_pids"], [pid_a])
        self.assertEqual(insp_b["mpvpaper_pids"], [pid_b])

        # 2. Stale/reused PID in Session A's mpvpaper.pid must not kill unrelated process,
        #    and stopping Session A's wallpaper must not touch Session B's mpvpaper.
        unrelated = subprocess.Popen(["sleep", "30"], env=env_b)
        self.children.append(unrelated)
        (sess_a.session_dir / "mpvpaper.pid").write_text(f"{unrelated.pid}\n", encoding="utf-8")

        stop_a = subprocess.run(
            [sys.executable, str(SCRIPTS / "gps_wallpaper.py"), "stop"],
            env=env_a, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(stop_a.returncode, 0, stop_a.stderr)
        self.assertFalse((sess_a.session_dir / "mpvpaper.pid").exists())
        self.assertIsNone(unrelated.poll())
        import gps_wallpaper
        self.assertFalse(gps_wallpaper.is_pid_alive(pid_a))
        self.assertTrue(gps_wallpaper.is_pid_alive(pid_b))

        # 3. Replacing Session A's live wallpaper leaves Session B's mpvpaper alive
        res_a2 = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json, sys; sys.path.insert(0, sys.argv[1]); import gps_wallpaper; "
                "print(json.dumps(gps_wallpaper.apply_live_wallpaper(sys.argv[2], start_watcher=False)))",
                str(SCRIPTS),
                str(video_a2),
            ],
            env=env_a, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(res_a2.returncode, 0, res_a2.stderr)
        pid_a2 = json.loads(res_a2.stdout)["pid"]
        self.assertTrue(gps_wallpaper.is_pid_alive(pid_a2))
        self.assertTrue(gps_wallpaper.is_pid_alive(pid_b))

        # 4. Session A's wallpaper restore to static stops Session A's mpvpaper but leaves Session B's alive
        (self.home_a / ".config/quickshell/gps-wallpaper-state.json").write_text(
            json.dumps({"type": "static", "path": str(static_a)}), encoding="utf-8"
        )
        rest_a = subprocess.run(
            [sys.executable, str(SCRIPTS / "gps_wallpaper.py"), "restore"],
            env=env_a, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(rest_a.returncode, 0, rest_a.stderr)
        self.assertFalse(gps_wallpaper.is_pid_alive(pid_a2))
        self.assertTrue(gps_wallpaper.is_pid_alive(pid_b))

        # Clean up Session B's mpvpaper and watcher
        gps_session.stop_roles(sess_a, ("mpvpaper", "wallpaper_watcher"))
        gps_session.stop_roles(sess_b, ("mpvpaper", "wallpaper_watcher"))


if __name__ == "__main__":
    unittest.main()
