import array
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
WRAPPER_SCRIPT = ROOT / "scripts/gps-clip-store"
CLIPBOARD_CLI = ROOT / "scripts/gps-clipboard"
WATCH_SOURCE = ROOT / "scripts/gps-clip-watch.c"
EXT_XML = "/usr/share/wayland-protocols/staging/ext-data-control/ext-data-control-v1.xml"
WLR_XML = "/usr/share/qt6/wayland/protocols/wlr-data-control/wlr-data-control-unstable-v1.xml"


def wl_pack_str(s):
    raw = s.encode("utf-8") + b"\x00"
    pad = (-len(raw)) % 4
    return struct.pack("<I", len(raw)) + raw + (b"\x00" * pad)


def wl_msg(obj_id, opcode, payload=b""):
    size = 8 + len(payload)
    return struct.pack("<II", obj_id, (size << 16) | opcode) + payload


def wl_unpack_str(buf, offset):
    (slen,) = struct.unpack_from("<I", buf, offset)
    s = buf[offset + 4 : offset + 4 + slen - 1].decode("utf-8", errors="replace")
    padded = (slen + 3) & ~3
    return s, offset + 4 + padded


class MiniWaylandDataControlServer:
    """Minimal in-process Wayland wire server implementing ext_data_control_v1 for offer tests."""

    def __init__(self, sock, *, advertise_data_control=True):
        self.sock = sock
        self.advertise_data_control = advertise_data_control
        self.next_server_id = 0xFF000000
        self.objects = {}  # id -> type
        self.dev_id = None
        self.receive_calls = []  # list of (offer_id, mime, fd)
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.device_ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def send_event(self, obj_id, opcode, payload=b""):
        with self.lock:
            self.sock.sendall(wl_msg(obj_id, opcode, payload))

    def send_offer_selection(self, mimes):
        assert self.device_ready.wait(timeout=5), "client did not bind ext_data_control_device_v1"
        offer_id = self.next_server_id
        self.next_server_id += 1
        with self.lock:
            self.objects[offer_id] = "offer"
            buf = bytearray()
            buf.extend(wl_msg(self.dev_id, 0, struct.pack("<I", offer_id)))  # data_offer
            for m in mimes:
                buf.extend(wl_msg(offer_id, 0, wl_pack_str(m)))  # offer(mime)
            buf.extend(wl_msg(self.dev_id, 1, struct.pack("<I", offer_id)))  # selection(offer)
            self.sock.sendall(bytes(buf))
        return offer_id

    def _run(self):
        buf = bytearray()
        fds = []
        self.sock.settimeout(0.1)
        try:
            while not self.stop_event.is_set():
                try:
                    data, ancdata, _, _ = self.sock.recvmsg(65536, socket.CMSG_SPACE(64))
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not data:
                    break
                buf.extend(data)
                for cmsg_level, cmsg_type, cmsg_data in ancdata:
                    if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
                        arr = array.array("i")
                        arr.frombytes(cmsg_data[: len(cmsg_data) - (len(cmsg_data) % arr.itemsize)])
                        fds.extend(arr)

                while len(buf) >= 8:
                    obj_id, word1 = struct.unpack_from("<II", buf, 0)
                    size = word1 >> 16
                    opcode = word1 & 0xFFFF
                    if size < 8 or len(buf) < size:
                        break
                    payload = bytes(buf[8:size])
                    del buf[:size]
                    self._dispatch(obj_id, opcode, payload, fds)
        except OSError:
            pass
        finally:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _dispatch(self, obj_id, opcode, payload, fds):
        if obj_id == 1:  # wl_display
            if opcode == 0:  # sync(callback_id)
                (cb_id,) = struct.unpack_from("<I", payload, 0)
                self.send_event(cb_id, 0, struct.pack("<I", 1))  # wl_callback.done
                self.send_event(1, 1, struct.pack("<I", cb_id))  # delete_id
            elif opcode == 1:  # get_registry(reg_id)
                (reg_id,) = struct.unpack_from("<I", payload, 0)
                self.objects[reg_id] = "registry"
                self.send_event(reg_id, 0, struct.pack("<I", 1) + wl_pack_str("wl_seat") + struct.pack("<I", 1))
                if self.advertise_data_control:
                    self.send_event(
                        reg_id, 0,
                        struct.pack("<I", 2) + wl_pack_str("ext_data_control_manager_v1") + struct.pack("<I", 1),
                    )
        elif self.objects.get(obj_id) == "registry" and opcode == 0:  # bind
            name, off = struct.unpack_from("<I", payload, 0)[0], 4
            iface, off = wl_unpack_str(payload, off)
            _, new_id = struct.unpack_from("<II", payload, off)
            self.objects[new_id] = iface
        elif self.objects.get(obj_id) == "ext_data_control_manager_v1" and opcode == 1:  # get_data_device
            new_id, _ = struct.unpack_from("<II", payload, 0)
            self.objects[new_id] = "device"
            self.dev_id = new_id
            self.device_ready.set()
        elif self.objects.get(obj_id) == "offer":
            if opcode == 0:  # receive(mime, fd)
                mime, _ = wl_unpack_str(payload, 0)
                fd = fds.pop(0)
                self.receive_calls.append((obj_id, mime, fd))
            elif opcode == 1:  # destroy
                self.send_event(1, 1, struct.pack("<I", obj_id))

    def close(self):
        self.stop_event.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(timeout=2)


class GpsClipStoreWrapperTests(unittest.TestCase):
    """Verifies offer consistency, privacy filters, pause/clear barriers, and limits."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.td.name)
        self.state_dir = self.temp_dir / ".local/state/gps"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = self.temp_dir / ".cache/gps"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.bin_dir = self.temp_dir / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)

        self.cliphist_log = self.temp_dir / "cliphist.log"
        self.cliphist_items = self.temp_dir / "cliphist_items.json"
        self.cliphist_items.write_text("[]", encoding="utf-8")
        self.mock_cliphist = self.bin_dir / "cliphist"
        self.mock_cliphist.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

log_file = Path("{self.cliphist_log}")
items_file = Path("{self.cliphist_items}")
args = sys.argv[1:]
cmd = next((a for a in args if a in ("store", "list", "decode", "wipe", "delete")), "list")

if cmd == "store":
    data = sys.stdin.buffer.read()
    with log_file.open("ab") as f:
        f.write(data + b"\\nSTORED\\n")
    items = json.loads(items_file.read_text(encoding="utf-8"))
    items.insert(0, {{"id": len(items) + 1, "text": data.decode("utf-8", errors="replace")}})
    items_file.write_text(json.dumps(items), encoding="utf-8")
    sys.exit(0)
elif cmd == "list":
    items = json.loads(items_file.read_text(encoding="utf-8"))
    for it in items:
        print(f"{{it['id']}}\\t{{it['text']}}")
    sys.exit(0)
elif cmd == "wipe":
    items_file.write_text("[]", encoding="utf-8")
    sys.exit(0)
sys.exit(0)
""",
            encoding="utf-8",
        )
        self.mock_cliphist.chmod(0o755)

        self.wl_paste_called = self.temp_dir / "wl_paste_called"
        self.mock_wl_paste = self.bin_dir / "wl-paste"
        self.mock_wl_paste.write_text(
            f"""#!/bin/sh
touch "{self.wl_paste_called}"
echo "text/plain"
exit 0
""",
            encoding="utf-8",
        )
        self.mock_wl_paste.chmod(0o755)

        self.env = os.environ.copy()
        self.env["CLIPBOARD_STATE"] = "data"
        self.env["HOME"] = str(self.temp_dir)
        self.env["XDG_STATE_HOME"] = str(self.temp_dir / ".local/state")
        self.env["XDG_CACHE_HOME"] = str(self.temp_dir / ".cache")
        self.env["XDG_RUNTIME_DIR"] = str(self.temp_dir / "run")
        Path(self.env["XDG_RUNTIME_DIR"]).mkdir(parents=True, exist_ok=True)
        self.env["PATH"] = f"{self.bin_dir}:{self.env.get('PATH', '')}"

    def tearDown(self):
        self.td.cleanup()

    def _meta_json(self, mimes=("text/plain", "UTF8_STRING"), selected="text/plain", state="data", seq=1):
        return json.dumps({
            "version": 1,
            "offer_seq": seq,
            "state": state,
            "selected_mime": selected,
            "offered_mimes": list(mimes),
        }).encode("utf-8")

    def _run_store(self, payload, *, meta_bytes=None, env_override=None):
        if meta_bytes is None:
            meta_bytes = self._meta_json()
        r_fd, w_fd = os.pipe()
        os.write(w_fd, meta_bytes)
        os.close(w_fd)
        env = {**self.env, **(env_override or {}), "GPS_CLIP_OFFER_META_FD": str(r_fd)}
        try:
            return subprocess.run(
                [str(WRAPPER_SCRIPT)],
                input=payload,
                env=env,
                pass_fds=(r_fd,),
                capture_output=True,
            )
        finally:
            os.close(r_fd)

    def _compile_watch(self):
        build_dir = self.temp_dir / "watch_build"
        build_dir.mkdir(exist_ok=True)
        ext_h = build_dir / "ext-data-control-v1-client-protocol.h"
        ext_c = build_dir / "ext-data-control-v1-protocol.c"
        wlr_h = build_dir / "wlr-data-control-unstable-v1-client-protocol.h"
        wlr_c = build_dir / "wlr-data-control-unstable-v1-protocol.c"
        subprocess.run(["wayland-scanner", "client-header", EXT_XML, str(ext_h)], check=True)
        subprocess.run(["wayland-scanner", "private-code", EXT_XML, str(ext_c)], check=True)
        subprocess.run(["wayland-scanner", "client-header", WLR_XML, str(wlr_h)], check=True)
        subprocess.run(["wayland-scanner", "private-code", WLR_XML, str(wlr_c)], check=True)
        bin_path = build_dir / "gps-clip-watch"
        subprocess.run(
            ["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{build_dir}",
             str(WATCH_SOURCE), str(ext_c), str(wlr_c), "-lwayland-client", "-o", str(bin_path)],
            check=True,
        )
        return bin_path

    def test_normal_entry_is_stored_without_calling_wl_paste(self):
        proc = self._run_store(b"Hello GPS Clipboard!")
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(self.cliphist_log.exists())
        self.assertIn("Hello GPS Clipboard!", self.cliphist_log.read_text(encoding="utf-8"))
        self.assertFalse(self.wl_paste_called.exists(), "gps-clip-store must never fall back to wl-paste")

    def test_missing_offer_meta_fails_closed_without_wl_paste_downgrade(self):
        proc = subprocess.run([str(WRAPPER_SCRIPT)], input=b"Unbound payload", env=self.env, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(self.cliphist_log.exists())
        self.assertFalse(self.wl_paste_called.exists())

    def test_malformed_and_mismatched_offer_meta_rejected(self):
        for bad_meta in (
            b"{bad json",
            b"{}",
            self._meta_json(mimes=[]),
            self._meta_json(mimes=["text/plain", "bad_mime_no_slash"], selected="text/plain"),
            self._meta_json(mimes=["text/plain"], selected="UTF8_STRING"),
            self._meta_json(state="sensitive"),
        ):
            proc = self._run_store(b"Ordinary bytes", meta_bytes=bad_meta)
            self.assertNotEqual(proc.returncode, 0, bad_meta)
            self.assertFalse(self.cliphist_log.exists())

    def test_paused_history_and_settings_and_fail_closed_invalid_settings(self):
        (self.state_dir / "clipboard_paused").touch()
        self.assertEqual(self._run_store(b"Paused flag").returncode, 0)
        self.assertFalse(self.cliphist_log.exists())
        (self.state_dir / "clipboard_paused").unlink()

        settings_file = self.state_dir / "clipboard_settings.json"
        settings_file.write_text('{"version": 1, "paused": true}', encoding="utf-8")
        self.assertEqual(self._run_store(b"Paused json").returncode, 0)
        self.assertFalse(self.cliphist_log.exists())

        # Invalid/corrupt settings must fail closed for both store and CLI
        settings_file.write_text("{corrupt", encoding="utf-8")
        self.assertNotEqual(self._run_store(b"Should fail closed").returncode, 0)
        self.assertFalse(self.cliphist_log.exists())
        cli_status = subprocess.run([str(CLIPBOARD_CLI), "status"], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(cli_status.returncode, 0)
        cli_pause = subprocess.run([str(CLIPBOARD_CLI), "pause", "on"], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(cli_pause.returncode, 0)

    def test_multi_mime_sensitive_and_content_based_secret_filtering(self):
        # Multi-MIME sensitive offer
        proc = self._run_store(
            b"SuperSecretMasterPassword123",
            meta_bytes=self._meta_json(mimes=["text/plain", "UTF8_STRING", "application/x-passwordManagerHint"]),
        )
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(self.cliphist_log.exists())

        # Recognizable secrets offered as ordinary text/plain
        for secret in (
            b"ghp_" + b"ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
            b"sk_" + b"live_ABCDEFGHIJKLMNOPQRSTUVWXYZ12",
            b"eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0",
            b"$2b$12$abcdefghijklmnopqrstuuABCDEFGHIJKLMNOPQRSTUVWXYZ01234",
            b"-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n-----END RSA PRIVATE KEY-----",
            b"prefix x-kde-passwordManagerHint suffix",
        ):
            res = self._run_store(secret)
            self.assertEqual(res.returncode, 0)
            self.assertFalse(self.cliphist_log.exists(), secret)

    def test_size_limits_preserved(self):
        self.assertEqual(self._run_store(b"A" * (1024 * 1024 + 10)).returncode, 0)
        self.assertFalse(self.cliphist_log.exists())
        self.assertEqual(self._run_store(b"B" * (1024 * 1024)).returncode, 0)
        self.assertTrue(self.cliphist_log.exists())
        self.assertEqual(len(self.cliphist_log.read_bytes()), 1024 * 1024 + len(b"\nSTORED\n"))

    def test_pause_barrier_blocks_in_flight_capture(self):
        """Hold capture before commit, acknowledge pause, resume capture, confirm DB unchanged."""
        r_meta, w_meta = os.pipe()
        os.write(w_meta, self._meta_json())
        os.close(w_meta)
        r_res, w_res = os.pipe()
        env = {**self.env, "GPS_CLIP_OFFER_META_FD": str(r_meta), "GPS_CLIP_RESULT_FD": str(w_res)}

        proc = subprocess.Popen(
            [str(WRAPPER_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            pass_fds=(r_meta, w_res),
        )
        os.close(r_meta)
        os.close(w_res)
        try:
            # Start sending bytes, keep stdin open so store blocks before acquiring lock
            proc.stdin.write(b"in-flight-")
            proc.stdin.flush()
            time.sleep(0.2)

            pause_res = subprocess.run([str(CLIPBOARD_CLI), "pause", "on"], env=self.env,
                                       capture_output=True, text=True, timeout=10)
            self.assertEqual(pause_res.returncode, 0, pause_res.stderr)
            self.assertEqual(json.loads(pause_res.stdout)["paused"], True)

            proc.stdin.write(b"after-pause")
            proc.stdin.close()
            proc.wait(timeout=10)
            res_out = os.read(r_res, 1024).decode()
            self.assertIn("outcome=rejected_paused", res_out)
            self.assertEqual(json.loads(self.cliphist_items.read_text()), [])
        finally:
            os.close(r_res)
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    def test_clear_truthful_on_wipe_failure_and_concurrent_capture(self):
        # 1. Failed wipe must report failure, never cleared: true
        self.mock_cliphist.write_text("#!/bin/sh\nif [ \"$1\" = \"wipe\" ]; then exit 1; fi\nexit 0\n", encoding="utf-8")
        self.mock_cliphist.chmod(0o755)
        fail_res = subprocess.run([str(CLIPBOARD_CLI), "clear"], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(fail_res.returncode, 0)
        self.assertIn('"cleared":false', fail_res.stderr)

        # Restore working cliphist and seed an item
        self.setUp_cliphist_restore()
        self.assertEqual(self._run_store(b"pre-existing").returncode, 0)
        self.assertEqual(len(json.loads(self.cliphist_items.read_text())), 1)

        # 2. Hold capture before commit, run clear, resume capture -> DB stays empty
        r_meta, w_meta = os.pipe()
        os.write(w_meta, self._meta_json())
        os.close(w_meta)
        r_res, w_res = os.pipe()
        env = {**self.env, "GPS_CLIP_OFFER_META_FD": str(r_meta), "GPS_CLIP_RESULT_FD": str(w_res)}
        proc = subprocess.Popen(
            [str(WRAPPER_SCRIPT)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, pass_fds=(r_meta, w_res),
        )
        os.close(r_meta)
        os.close(w_res)
        try:
            proc.stdin.write(b"stale-before-clear-")
            proc.stdin.flush()
            time.sleep(0.2)

            clr = subprocess.run([str(CLIPBOARD_CLI), "clear"], env=self.env,
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(clr.returncode, 0, clr.stderr)
            self.assertTrue(json.loads(clr.stdout)["cleared"])
            self.assertEqual(json.loads(self.cliphist_items.read_text()), [])

            proc.stdin.write(b"resumed-after-clear")
            proc.stdin.close()
            proc.wait(timeout=10)
            self.assertIn("outcome=rejected_cleared", os.read(r_res, 1024).decode())
            self.assertEqual(json.loads(self.cliphist_items.read_text()), [])
        finally:
            os.close(r_res)
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    def setUp_cliphist_restore(self):
        self.mock_cliphist.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
items_file = Path("{self.cliphist_items}")
args = sys.argv[1:]
cmd = next((a for a in args if a in ("store", "list", "wipe")), "list")
if cmd == "store":
    data = sys.stdin.buffer.read()
    items = json.loads(items_file.read_text(encoding="utf-8"))
    items.insert(0, {{"id": len(items) + 1, "text": data.decode("utf-8", errors="replace")}})
    items_file.write_text(json.dumps(items), encoding="utf-8")
elif cmd == "wipe":
    items_file.write_text("[]", encoding="utf-8")
""",
            encoding="utf-8",
        )
        self.mock_cliphist.chmod(0o755)

    def test_wayland_offer_consistency_and_replacement_during_capture(self):
        """Exercise compiled gps-clip-watch over a real Wayland socketpair against ext_data_control_v1."""
        watch_bin = self._compile_watch()

        # 1. Failed connection when compositor omits data_control_manager
        s_srv_bad, s_cli_bad = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        srv_bad = MiniWaylandDataControlServer(s_srv_bad, advertise_data_control=False)
        try:
            os.set_inheritable(s_cli_bad.fileno(), True)
            bad = subprocess.run(
                [str(watch_bin), "--wayland-fd", str(s_cli_bad.fileno()), "--store", str(WRAPPER_SCRIPT)],
                env=self.env, pass_fds=(s_cli_bad.fileno(),), capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(bad.returncode, 0)
        finally:
            s_cli_bad.close()
            srv_bad.close()

        # 2. Full Wayland offer consistency matrix
        s_srv, s_cli = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        srv = MiniWaylandDataControlServer(s_srv, advertise_data_control=True)
        os.set_inheritable(s_cli.fileno(), True)
        watch = subprocess.Popen(
            [str(watch_bin), "--wayland-fd", str(s_cli.fileno()), "--store", str(WRAPPER_SCRIPT)],
            env=self.env, pass_fds=(s_cli.fileno(),), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        s_cli.close()
        try:
            ready_line = watch.stdout.readline()
            self.assertIn("GPS_CLIP_WATCH_READY", ready_line)

            # 2a. Empty MIME metadata (0 offer events) -> rejected_missing_mime, never calls receive()
            srv.send_offer_selection([])
            ev1 = json.loads(watch.stdout.readline().removeprefix("GPS_CLIP_EVENT "))
            self.assertEqual(ev1["outcome"], "rejected_missing_mime")
            self.assertEqual(len(srv.receive_calls), 0)

            # 2b. Malformed MIME metadata -> rejected_malformed_mime, never calls receive()
            srv.send_offer_selection(["text/plain", "malformed_no_slash"])
            ev2 = json.loads(watch.stdout.readline().removeprefix("GPS_CLIP_EVENT "))
            self.assertEqual(ev2["outcome"], "rejected_malformed_mime")
            self.assertEqual(len(srv.receive_calls), 0)

            # 2c. Sensitive multi-MIME offer -> rejected_sensitive_mime, never calls receive()
            srv.send_offer_selection(["text/plain", "UTF8_STRING", "application/x-passwordManagerHint"])
            ev3 = json.loads(watch.stdout.readline().removeprefix("GPS_CLIP_EVENT "))
            self.assertEqual(ev3["outcome"], "rejected_sensitive_mime")
            self.assertEqual(len(srv.receive_calls), 0)

            # 2d. Offer replacement during capture:
            # Offer A (ordinary text/plain) starts receive() and pauses mid-pipe;
            # Offer B (sensitive multi-MIME) replaces selection while Offer A's pipe is open!
            offer_a = srv.send_offer_selection(["text/plain", "UTF8_STRING"])
            deadline = time.monotonic() + 5
            while len(srv.receive_calls) < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(srv.receive_calls), 1)
            rec_offer, rec_mime, rec_fd = srv.receive_calls[0]
            self.assertEqual(rec_offer, offer_a)
            self.assertEqual(rec_mime, "text/plain")
            os.write(rec_fd, b"offer-a-")

            # Replace selection with sensitive Offer B while Offer A's pipe is still open!
            srv.send_offer_selection(["text/plain", "x-kde-passwordManagerHint"])
            ev4 = json.loads(watch.stdout.readline().removeprefix("GPS_CLIP_EVENT "))
            self.assertEqual(ev4["outcome"], "rejected_sensitive_mime")
            self.assertEqual(len(srv.receive_calls), 1)  # Offer B never called receive()

            # Finish Offer A's pipe: Offer A must store with Offer A's MIME metadata!
            os.write(rec_fd, b"complete")
            os.close(rec_fd)
            ev5 = json.loads(watch.stdout.readline().removeprefix("GPS_CLIP_EVENT "))
            self.assertEqual(ev5["outcome"], "stored")
            self.assertTrue(ev5["stored"])

            items = json.loads(self.cliphist_items.read_text())
            self.assertEqual([it["text"] for it in items], ["offer-a-complete"])
            self.assertFalse(self.wl_paste_called.exists())
        finally:
            watch.terminate()
            try:
                watch.wait(timeout=3)
            except subprocess.TimeoutExpired:
                watch.kill()
                watch.wait()
            for pipe in (watch.stdout, watch.stderr):
                if pipe:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            srv.close()

        # 3. Hung source times out cleanly without persisting partial bytes
        s_srv_to, s_cli_to = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        srv_to = MiniWaylandDataControlServer(s_srv_to, advertise_data_control=True)
        os.set_inheritable(s_cli_to.fileno(), True)
        watch_to = subprocess.Popen(
            [str(watch_bin), "--wayland-fd", str(s_cli_to.fileno()), "--store", str(WRAPPER_SCRIPT),
             "--transfer-timeout-ms", "250"],
            env=self.env, pass_fds=(s_cli_to.fileno(),), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        s_cli_to.close()
        try:
            self.assertIn("GPS_CLIP_WATCH_READY", watch_to.stdout.readline())
            srv_to.send_offer_selection(["text/plain"])
            deadline = time.monotonic() + 5
            while len(srv_to.receive_calls) < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(srv_to.receive_calls), 1)
            _, _, hung_fd = srv_to.receive_calls[0]
            os.write(hung_fd, b"partial-before-hang")
            ev_to = json.loads(watch_to.stdout.readline().removeprefix("GPS_CLIP_EVENT "))
            self.assertEqual(ev_to["outcome"], "rejected_transfer_timeout")
            self.assertFalse(ev_to["stored"])
            os.close(hung_fd)
            self.assertEqual([it["text"] for it in json.loads(self.cliphist_items.read_text())], ["offer-a-complete"])
        finally:
            watch_to.terminate()
            try:
                watch_to.wait(timeout=3)
            except subprocess.TimeoutExpired:
                watch_to.kill()
                watch_to.wait()
            for pipe in (watch_to.stdout, watch_to.stderr):
                if pipe:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            srv_to.close()

    def test_missing_cliphist_graceful_exit(self):
        env_no_cliphist = self.env.copy()
        env_no_cliphist["PATH"] = "/usr/bin:/bin"
        self.mock_cliphist.chmod(0o644)
        proc = self._run_store(b"Some test text", env_override=env_no_cliphist)
        self.assertEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
