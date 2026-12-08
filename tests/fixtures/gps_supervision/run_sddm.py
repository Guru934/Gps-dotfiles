"""Run the genuine display-manager acceptance in a diskless QEMU guest."""

import argparse
import base64
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import tempfile
import time
import uuid

from run_vm import build_initramfs


ISOLATED = b"GPS_SDDM_ISOLATION_OK"
DONE = b"GPS_GUEST_DONE"
COMPLETE = b"GPS_SDDM_OK"
FRAME_TIMEOUT = 15.0
INPUT_FRAME_TIMEOUT = 35.0
FRAME_INTERVAL = 0.15
QML_EVENT = re.compile(rb"^\[\s*([0-9.]+)\] \S+\[([0-9]+)\]: .*GPS_MAIN_(QML_LOADED|QML_DESTROYED|UI_ACK|WINDOW_SWAP) ([0-9]+)\s*$")
KEY_REQUEST = re.compile(rb"^GPS_SDDM_KEY ([abx])\r?$")


def qmp_command(vm, message, *, deadline=None):
    limit = min(time.monotonic() + 10, deadline) if deadline is not None else time.monotonic() + 10
    request_id = getattr(vm, "qmp_request_id", 0) + 1
    vm.qmp_request_id = request_id
    vm.stdin.write(json.dumps({**message, "id": request_id}).encode() + b"\n")
    vm.stdin.flush()
    while line := qmp_line(vm, limit):
        result = json.loads(line)
        if result.get("id") != request_id:
            continue
        if "error" in result:
            raise RuntimeError(result)
        if "return" in result:
            return result["return"]
    raise RuntimeError("Guest QMP socket closed")



def qmp_line(vm, deadline=None):
    limit = min(time.monotonic() + 10, deadline) if deadline is not None else time.monotonic() + 10
    buffered = getattr(vm, "qmp_buffer", b"")
    while True:
        timeout = limit - time.monotonic()
        if timeout <= 0:
            raise TimeoutError("Guest QMP observation deadline expired")
        if b"\n" in buffered:
            line, vm.qmp_buffer = buffered.split(b"\n", 1)
            return line
        if not select.select([vm.stdout], [], [], timeout)[0]:
            raise TimeoutError("Guest keyboard monitor did not respond before deadline")
        part = os.read(vm.stdout.fileno(), 65536)
        if not part:
            return b""
        buffered += part
        vm.qmp_buffer = buffered



def send_key(vm, key):
    if key not in ("a", "b", "x", "f8"):
        raise ValueError("Unexpected guest key")
    qmp_command(vm, {"execute": "send-key", "arguments": {
        "keys": [{"type": "qcode", "data": key}], "hold-time": 130,
    }})
    print(f"QMP_GUEST_KEY {key}", flush=True)


def observe_framebuffer(vm, capture_file, area, expected, origin, run_id, pid, *, deadline=None):
    """Sample only the verified marker coordinates on the single guest output."""
    before = time.monotonic_ns()
    qmp_command(vm, {"execute": "screendump", "arguments": {"filename": str(capture_file)}},
                deadline=deadline)
    magic, size, maximum, pixels = capture_file.read_bytes().split(b"\n", 3)
    if magic != b"P6" or maximum != b"255":
        raise RuntimeError("Unexpected guest screendump encoding")
    width, height = map(int, size.split())
    if (width, height) != (area["width"], area["height"]) or len(pixels) != width * height * 3:
        raise RuntimeError("Framebuffer does not match the verified output")
    x, y = area["x"], area["y"]
    samples = []
    if 2 <= x < width - 2 and 2 <= y < height - 2:
        for dy in (-2, 0, 2):
            for dx in (-2, 0, 2):
                offset = ((y + dy) * width + x + dx) * 3
                samples.append(pixels[offset:offset + 3].hex())
    visible = samples == [expected] * 9
    crop = None
    if visible:
        raw = b"".join(pixels[((y + dy) * width + x + dx) * 3:
                              ((y + dy) * width + x + dx) * 3 + 3]
                       for dy in range(-4, 5) for dx in range(-4, 5))
        crop = base64.b64encode(b"P6\n9 9\n255\n" + raw).decode()
    after = time.monotonic_ns()
    event = dict(run_id=run_id, clock="host CLOCK_MONOTONIC", pid=pid,
                 host_before_ns=before, host_after_ns=after, host_origin_ns=origin,
                 elapsed_s=(after - origin) / 1e9, capture_span_s=(after - before) / 1e9,
                 output=area["output"], width=width, height=height, x=x, y=y,
                 samples=samples, expected=expected, crop_ppm_base64=crop, visible=visible)
    if visible and (deadline is None or after <= int(deadline * 1e9)):
        print("GPS_MAIN_QEMU_FRAMEBUFFER", json.dumps(event), flush=True)
    return event


def island_crop(vm, capture_file, *, deadline=None):
    qmp_command(vm, {"execute": "screendump", "arguments": {"filename": str(capture_file)}},
                deadline=deadline)
    magic, size, maximum, pixels = capture_file.read_bytes().split(b"\n", 3)
    width, height = map(int, size.split())
    assert magic == b"P6" and maximum == b"255" and len(pixels) == width * height * 3
    return dict(width=width, height=height, pixels=pixels)


def sample_island(frame, area, *, left=-7, top=-7, width=15, height=15):
    frame_width, frame_height, pixels = frame["width"], frame["height"], frame["pixels"]
    assert (frame_width, frame_height) == (area["width"], area["height"])
    x, y = area["x"] + left, area["y"] + top
    assert 0 <= x <= frame_width - width and 0 <= y <= frame_height - height
    return b"".join(pixels[((y + row) * frame_width + x) * 3:((y + row) * frame_width + x + width) * 3]
                    for row in range(height))


def encode_island_crop(pixels, width=15, height=15):
    return base64.b64encode(f"P6\n{width} {height}\n255\n".encode() + pixels).decode()


def poll_framebuffer(vm, capture_file, area, expected, origin, run_id, pid, deadline,
                     failure_capture_dir=None):
    last = None
    attempts = 0
    while time.monotonic() < deadline:
        try:
            last = observe_framebuffer(vm, capture_file, area, expected, origin, run_id, pid,
                                       deadline=deadline)
        except TimeoutError as error:
            print("GPS_MAIN_QMP_TIMEOUT", str(error), flush=True)
            break
        attempts += 1
        if last["visible"] and time.monotonic_ns() <= int(deadline * 1e9):
            return last
        time.sleep(min(FRAME_INTERVAL, max(0, deadline - time.monotonic())))
    saved_path = None
    if failure_capture_dir is not None and capture_file is not None and capture_file.is_file():
        failure_capture_dir.mkdir(parents=True, exist_ok=True)
        out_ppm = failure_capture_dir / f"deadline-{run_id or 'run'}-{pid}-{expected}.ppm"
        out_ppm.write_bytes(capture_file.read_bytes())
        saved_path = str(out_ppm)
    print("GPS_MAIN_FRAME_DEADLINE", json.dumps(dict(
        run_id=run_id, clock="host CLOCK_MONOTONIC", pid=pid, expected=expected,
        attempts=attempts, saved_path=saved_path, last_capture=last)), flush=True)
    return None


def summarize_main(lines, visual, *, expected_starts=4):
    def payloads(marker):
        return [json.loads(line.removeprefix(marker)) for line in lines if line.startswith(marker)]
    def qml_events(event):
        return {int(sender): float(timestamp) for line in lines
                if (match := QML_EVENT.fullmatch(line))
                for timestamp, sender, kind, reported in [match.groups()]
                if kind == event and sender == reported}

    started = {int(item["main"]["MainPID"]) for item in payloads(b"GPS_MAIN_STARTED ")}
    stopped = {item["main_pid"] for item in payloads(b"GPS_MAIN_STOP ")}
    loaded = qml_events(b"QML_LOADED")
    destroyed = qml_events(b"QML_DESTROYED")
    rails = [item["surface"][1]["pid"] for item in payloads(b"GPS_MAIN_RAIL_LAYER ")]
    observed = {pid for pid, frame in visual["rails"].items() if frame}
    input_image = bool(visual["input"])

    evidence_ready = (len(started) == expected_starts and len(rails) == expected_starts and set(rails) == started
                      and started <= loaded.keys() and started <= observed
                      and len(stopped) == 1 and stopped <= destroyed.keys() and input_image)
    print("GPS_MAIN_HOST_EVIDENCE", json.dumps(
        dict(main_pids=sorted(started), loaded=loaded, destroyed=destroyed, explicit_stops=sorted(stopped),
             visible_rails=sorted(observed), input_image=input_image, complete=evidence_ready)), flush=True)
    return evidence_ready


def read_guest(vm, serial, keyboard, deadline, main_profile=False, capture_file=None, run_id=None,
               failure_capture_dir=None):
    lines = []
    visual = {"rails": {}, "input": False}
    island_before = None
    island_origin = None
    launch_origin = None
    input_origin = None
    area = None
    marker = None
    incarnations = set()
    pid = None
    input_deadline = None
    rest = b""
    isolated = False
    greeter = False
    pending = deque()
    waiting_for_rejection = False
    while (remaining := deadline - time.monotonic()) > 0 and select.select([serial], [], [], remaining)[0]:
        chunk = serial.read(8192)
        if not chunk:
            break
        *batch, rest = (rest + chunk).split(b"\n")
        for line in batch:
            if time.monotonic() >= deadline:
                return lines, visual
            sys.stdout.buffer.write(line + b"\n")
            sys.stdout.flush()
            lines.append(line.rstrip(b"\r"))
            if line.rstrip(b"\r") == ISOLATED:
                isolated = True
            if b"GPS_GREETER_READY" in line or b"GPS_LOGIN_REJECTED" in line:
                greeter = True
            if b"GPS_LOGIN_REJECTED" in line:
                waiting_for_rejection = False
            frame_prefix = b"GPS_MAIN_RAIL_LAYER "
            if isolated and keyboard and main_profile:
                if line.startswith(b"GPS_ISLAND_VISUAL_BEFORE "):
                    island_before = island_crop(vm, capture_file, deadline=deadline)
                    island_origin = time.monotonic_ns()
                elif line.startswith(b"GPS_ISLAND_LAYER "):
                    mapping = json.loads(line.removeprefix(b"GPS_ISLAND_LAYER "))
                    assert island_before is not None and mapping["output"] == "Virtual-1"
                    before = sample_island(island_before, mapping)
                    fill = bytes.fromhex("35f4af")
                    def count_fill(crop):
                        return sum(crop[i:i+3] == fill for i in range(0, len(crop), 3))

                    limit = min(deadline, time.monotonic() + FRAME_TIMEOUT)
                    visible = False
                    after = context = b""
                    observed = capture_started = None
                    while (capture_started := time.monotonic_ns()) < int(limit * 1e9):
                        try:
                            after_frame = island_crop(vm, capture_file, deadline=limit)
                        except TimeoutError as error:
                            print("GPS_ISLAND_QMP_TIMEOUT", str(error), flush=True)
                            break
                        after = sample_island(after_frame, mapping)
                        context = sample_island(after_frame, mapping, left=-180, top=-15, width=276, height=86)
                        observed = time.monotonic_ns()
                        visible = (observed <= int(limit * 1e9)
                                   and count_fill(before) < 15 and count_fill(after) >= 100)
                        if visible:
                            break
                        time.sleep(min(FRAME_INTERVAL, max(0, limit - time.monotonic())))
                    visual["island"] = visible
                    print("GPS_ISLAND_FRAMEBUFFER", json.dumps(dict(
                        run_id=run_id, pid=mapping["pid"], clock="host CLOCK_MONOTONIC",
                        observed_ns=observed, capture_started_ns=capture_started,
                        deadline_ns=int(limit * 1e9), preactivation_sample_ns=island_origin,
                        output=mapping["output"], x=mapping["x"], y=mapping["y"],
                        fill=fill.hex(), before_fill=count_fill(before), after_fill=count_fill(after),
                        before_ppm=encode_island_crop(before), after_ppm=encode_island_crop(after),
                        context_ppm=encode_island_crop(context, 276, 86), visible=visible)), flush=True)
                elif line.startswith(b"GPS_MAIN_RAIL_UNVERIFIED "):
                    if capture_file is not None:
                        try:
                            before_cap = time.monotonic_ns()
                            qmp_command(vm, {"execute": "screendump", "arguments": {"filename": str(capture_file)}})
                            after_cap = time.monotonic_ns()
                            raw_ppm = capture_file.read_bytes()
                            magic, size, maximum, pixels = raw_ppm.split(b"\n", 3)
                            w, h = map(int, size.split())
                            saved_path = None
                            if failure_capture_dir is not None:
                                failure_capture_dir.mkdir(parents=True, exist_ok=True)
                                out_ppm = failure_capture_dir / f"failure-{run_id or 'run'}-{int(after_cap)}.ppm"
                                out_ppm.write_bytes(raw_ppm)
                                saved_path = str(out_ppm)
                            non_black = sum(1 for i in range(0, len(pixels), 3) if pixels[i:i+3] != b"\x00\x00\x00")
                            cap_meta = dict(
                                run_id=run_id, clock="host CLOCK_MONOTONIC",
                                capture_span_s=(after_cap - before_cap) / 1e9,
                                width=w, height=h, magic=magic.decode(errors="replace"),
                                maximum=maximum.decode(errors="replace"),
                                sha256=hashlib.sha256(raw_ppm).hexdigest(),
                                non_black_pixels=non_black, total_pixels=w * h,
                                saved_path=saved_path,
                            )
                            print("GPS_MAIN_FAILURE_CAPTURE", json.dumps(cap_meta), flush=True)
                        except Exception as cap_error:
                            print("GPS_MAIN_FAILURE_CAPTURE_ERROR", str(cap_error), flush=True)
                elif line.startswith(b"GPS_MAIN_START_REQUEST "):
                    launch_origin = time.monotonic_ns()
                elif line.startswith(frame_prefix):
                    mapping_received = time.monotonic_ns()
                    mapping = json.loads(line.removeprefix(frame_prefix))
                    area = mapping["area"]
                    pid = mapping["surface"][1]["pid"]
                    marker = mapping["marker"]
                    invocation = mapping["invocation"]
                    if marker == "19ec54" or any(pid == seen_pid or invocation == seen_invocation
                                            or marker == seen_marker
                                            for seen_pid, seen_invocation, seen_marker in incarnations):
                        raise RuntimeError("Main layer mapping repeats a PID, invocation, or visual marker")
                    incarnations.add((pid, invocation, marker))
                    if launch_origin is None or area["output"] != "Virtual-1":
                        raise RuntimeError("Missing guest launch timestamp or unexpected output")
                    frame = poll_framebuffer(vm, capture_file, area, mapping["marker"], launch_origin,
                                             run_id, pid, min(deadline, time.monotonic() + FRAME_TIMEOUT),
                                             failure_capture_dir)
                    visual["rails"][pid] = frame
                    if frame:
                        print("GPS_MAIN_HOST_RAIL_TIMING", json.dumps(dict(
                            run_id=run_id, clock="host CLOCK_MONOTONIC", pid=pid,
                            start_received_ns=launch_origin, mapping_received_ns=mapping_received,
                            positive_ns=frame["host_after_ns"],
                            target_2s=frame["elapsed_s"] <= 2.0)), flush=True)
                elif match := QML_EVENT.fullmatch(line):
                    timestamp, sender, kind, reported = match.groups()
                    if sender != reported:
                        continue
                    guest_event = dict(run_id=run_id, clock="guest CLOCK_MONOTONIC (journald console)",
                                       pid=int(sender), event=kind.decode(), timestamp_s=float(timestamp))
                    print("GPS_MAIN_QML_EVENT", json.dumps(guest_event), flush=True)
                    if kind == b"UI_ACK":
                        if input_deadline is None or int(sender) != pid:
                            raise RuntimeError("Unexpected rail acknowledgment")
                        acknowledged = time.monotonic_ns()
                        print("GPS_MAIN_HOST_UI_ACK", json.dumps(dict(
                            run_id=run_id, clock="host CLOCK_MONOTONIC", pid=pid,
                            input_issued_ns=input_origin, ack_received_ns=acknowledged,
                            input_to_ack_received_s=(acknowledged - input_origin) / 1e9)), flush=True)
                        visual["input"] = poll_framebuffer(vm, capture_file, area, "19ec54", input_origin,
                                                           run_id, pid, min(deadline, input_deadline),
                                                           failure_capture_dir)
                        input_deadline = None
            if line.rstrip(b"\r") == b"GPS_MAIN_LAUNCH_KEY":
                if not isolated or not keyboard or not main_profile or greeter or input_origin is not None:
                    raise RuntimeError("Unexpected guest launch key request")
                # Recheck the same marker before issuing the only F8 of this run.
                if pid is None or not visual["rails"].get(pid) or not observe_framebuffer(
                        vm, capture_file, area, marker, launch_origin, run_id, pid, deadline=deadline)["visible"]:
                    raise RuntimeError("Fresh pre-input marker missing")
                input_origin = time.monotonic_ns()
                input_deadline = input_origin / 1e9 + INPUT_FRAME_TIMEOUT
                print("GPS_MAIN_HOST_INPUT", json.dumps(dict(
                    run_id=run_id, clock="host CLOCK_MONOTONIC", pid=pid,
                    input_issued_ns=input_origin)), flush=True)
                send_key(vm, "f8")
            if match := KEY_REQUEST.fullmatch(line):
                if not isolated or not keyboard or len(pending) == 2:
                    raise RuntimeError("Guest input request before isolation or while another request is pending")
                pending.append(match[1].decode())
            if isolated and greeter and pending and not waiting_for_rejection:
                key = pending.popleft()
                send_key(vm, key)
                waiting_for_rejection = key == "x"
                greeter = False
        complete = DONE in lines and (COMPLETE not in lines or not pending and not waiting_for_rejection)
        if complete or time.monotonic() >= deadline:
            break
    return lines, visual


def main(*, main_profile=False, island_profile=False, clipboard_profile=False):
    if not __debug__:
        raise RuntimeError("Run acceptance with assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--run-id", type=lambda value: uuid.UUID(hex=value).hex)
    parser.add_argument("--proof-only", action="store_true")
    parser.add_argument("--failure-capture-dir", type=Path,
                        help="optional host directory to preserve QMP failure screendump PPMs")
    if main_profile:
        parser.add_argument("--profile", choices=("inert", "minimal", "real"),
                            help="measure a first start and a warm restart, without lifecycle scenarios")
    else:
        parser.add_argument("--graphical-regression", action="store_true",
                            help="run Phase 3A.3 scenarios with the SDDM/logind seat")
    if island_profile:
        payload = parser.add_mutually_exclusive_group(required=True)
        payload.add_argument("--quickshell-package", type=Path)
        payload.add_argument("--legacy-elf-baseline", action="store_true")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--lifecycle-only", action="store_true",
                          help="rerun graphical lifecycle and rollback without the early cancellation matrix")
        mode.add_argument("--teardown-only", action="store_true",
                          help="recheck Main restart, failed job acknowledgements, logout and rollback")
        mode.add_argument("--restart-only", action="store_true",
                          help="run focused SDDM login, Main+Island startup, Main stop/restart, and F8 input check")
        mode.add_argument("--notification-only", action="store_true",
                            help="verify private-bus install and rollback without a graphical login")
    args = parser.parse_args()
    if clipboard_profile:
        from clipboard_stage import stage
    elif island_profile:
        if (args.notification_only or args.lifecycle_only or args.teardown_only or args.restart_only) and (args.proof_only or args.legacy_elf_baseline):
            parser.error("The selected acceptance mode requires the rebuilt package")
        if args.profile:
            parser.error("Main startup profiles are separate from Island acceptance")
        from island_stage import stage
    elif main_profile:
        from main_stage import stage
    else:
        from sddm_stage import stage

    with tempfile.TemporaryDirectory(prefix="gps-b1-") as temp:
        workspace = Path(temp)
        run_id = args.run_id or (uuid.uuid4().hex if main_profile else None)
        image = workspace / "guest.cpio.gz"
        with tempfile.TemporaryDirectory(prefix="staging-", dir=workspace) as staging:
            root = Path(staging)
            if main_profile:
                options = ({"quickshell_package": args.quickshell_package,
                            "notification_only": args.notification_only, "lifecycle_only": args.lifecycle_only,
                            "teardown_only": args.teardown_only, "restart_only": args.restart_only}
                           if island_profile else {})
                stage(root, args.proof_only, args.kernel, run_id=run_id, profile=args.profile, **options)
            else:
                stage(root, args.proof_only, args.kernel, graphical_regression=args.graphical_regression)
            build_initramfs(root, image)
        serial_read, serial_write = os.pipe()
        command = [
            "/usr/bin/qemu-system-x86_64", "-nodefaults", "-no-user-config", "-nic", "none",
            "-machine", "q35,accel=tcg", "-cpu", "max", "-m", "3072", "-smp", "2",
            "-device", "bochs-display", "-display", "none", "-monitor", "none",
            *([] if args.proof_only else ["-qmp", "stdio"]),
            "-serial", f"file:/proc/self/fd/{serial_write}", "-no-reboot", "-kernel", os.fspath(args.kernel),
            "-initrd", os.fspath(image), "-append",
            "console=ttyS0 loglevel=4 panic=1 gps_supervision_fixture=1 gps_sddm_fixture=1",
        ]
        with image.open("rb") as data:
            image_hash = hashlib.file_digest(data, "sha256").hexdigest()
        print("GPS_VM_CONFIGURATION", json.dumps(dict(run_id=run_id, qemu=command,
                                                        initramfs_sha256=image_hash)), flush=True)
        print("RAM-only QEMU, no disks, shares, passthrough, host display or network", flush=True)
        timeout = 210 if args.proof_only else 2650 if clipboard_profile else 2350 if island_profile else 1100
        deadline = time.monotonic() + timeout
        with os.fdopen(serial_read, "rb", buffering=0) as serial:
            try:
                vm = subprocess.Popen(command, env={"PATH": "/usr/bin"}, stdout=subprocess.PIPE,
                                      stdin=subprocess.DEVNULL if args.proof_only else subprocess.PIPE,
                                      pass_fds=(serial_write,), bufsize=0)
            finally:
                os.close(serial_write)
            with vm:
                try:
                    if not args.proof_only:
                        assert "QMP" in json.loads(qmp_line(vm))
                        qmp_command(vm, {"execute": "qmp_capabilities"})
                    lines, visual = read_guest(vm, serial, not args.proof_only, deadline, main_profile,
                                       workspace / "guest-frame.ppm", run_id, args.failure_capture_dir)
                finally:
                    if vm.poll() is None:
                        vm.kill()
        if DONE not in lines or ISOLATED not in lines:
            return 1
        if main_profile:
            if island_profile and args.notification_only:
                return int(b"GPS_ISLAND_NOTIFICATION_OK" not in lines)
            if args.proof_only:
                return int(b"GPS_MAIN_DEPENDENCIES_OK" not in lines)
            if args.profile:
                expected_images = 0 if args.profile == "inert" else 2
                return int(b"GPS_MAIN_PROFILE_OK" not in lines or len(visual["rails"]) != expected_images
                           or not all(visual["rails"].values()))
            expected_starts = 2 if (island_profile and args.restart_only) else (5 if island_profile else 4)
            evidence_ready = summarize_main(lines, visual, expected_starts=expected_starts)
            if time.monotonic() > deadline or b"GPS_MAIN_SCENARIOS_OK" not in lines or not evidence_ready:
                return 1
            print("GPS_MAIN_OK", flush=True)
            if island_profile:
                if b"GPS_ISLAND_SCENARIOS_OK" not in lines or not (args.teardown_only or args.restart_only or visual.get("island")):
                    return 1
                if not args.teardown_only:
                    scope_proof = any(line.startswith(b"GPS_ISLAND_APP_SCOPES ") for line in lines)
                    logout_proof = any(line.startswith(b"GPS_ISLAND_APP_SCOPES_LOGOUT ") for line in lines)
                    refusal = any(line.endswith(
                        b"Island scoped launch refused: D-Bus activation is unsupported in supervised mode: "
                        b"gps-scope-unsupported.desktop") for line in lines)
                    print("GPS_ISLAND_HOST_SCOPE_EVIDENCE", json.dumps(dict(
                        run_id=run_id, scope=scope_proof, logout=logout_proof, unsupported_refused=refusal)),
                        flush=True)
                    if not (scope_proof and logout_proof and refusal):
                        return 1
                if args.legacy_elf_baseline:
                    marker = "GPS_ISLAND_LEGACY_BASELINE_OK"
                elif args.teardown_only:
                    marker = "GPS_ISLAND_TEARDOWN_OK"
                elif args.restart_only:
                    marker = "GPS_ISLAND_RESTART_OK"
                elif args.lifecycle_only:
                    marker = "GPS_ISLAND_LIFECYCLE_OK"
                else:
                    marker = "GPS_ISLAND_OK"
                print(marker, flush=True)
                if clipboard_profile:
                    if (b"GPS_CLIPBOARD_SCENARIOS_OK" not in lines
                            or not any(b"GPS_CLIPBOARD_GUEST_ROLLBACK " in line for line in lines)):
                        return 1
                    print("GPS_CLIPBOARD_OK", flush=True)
            return 0
        if args.proof_only:
            return int(any(b"GPS_GREETER_READY" in line for line in lines))
        if args.graphical_regression:
            from run_graphical import proof_of_crash
            return int(b"GPS_GRAPHICAL_OK" not in lines or not proof_of_crash(b"\n".join(lines)))
        if COMPLETE not in lines:
            return 1
        crash_at = next(i for i, line in enumerate(lines) if line.startswith(b"GPS_DIRECT_CRASH "))
        crash_end = next(i for i in range(crash_at + 1, len(lines))
                         if lines[i].startswith(b"PASS direct compositor crash"))
        native = b"\n".join(line for line in lines[crash_at:crash_end]
                            if b"wayland-wm@hyprland.desktop.service:" in line)
        assert all(word in native for word in (b"status=9/KILL", b"Failed with result 'signal'",
                                               b"Triggering OnFailure=")), native
        assert sum(b"GPS_LOGIN_REJECTED" in line for line in lines) == 2
        assert sum(b"pam_unix(sddm:auth): authentication failure" in line for line in lines) == 2
    print("GPS_SDDM_JOURNAL_OK direct compositor failure and greeter password rejection verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
