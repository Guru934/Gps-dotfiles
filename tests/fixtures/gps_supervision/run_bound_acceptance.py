"""Run the diskless Island acceptance with before and after source manifests."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASELINE = "05865fce206361849fc793b7c33f0051ea0a037d"


def digest(path):
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def snapshot():
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if head != BASELINE:
        raise RuntimeError(f"Unexpected qualification baseline: {head}")
    names = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT)
    paths = {ROOT / os.fsdecode(name) for name in names.split(b"\0") if name}
    paths.add(ROOT / "scripts/gps-island-app")
    for directory in ("components", "config", "pet", "assets", "island", "tests/fixtures/gps_supervision"):
        for path in (ROOT / directory).rglob("*"):
            if "__pycache__" not in path.parts and (path.is_symlink() or path.is_file()):
                paths.add(path)
    files = {}
    for path in sorted(paths):
        original = str(path.relative_to(ROOT))
        mode = stat.S_IMODE(path.lstat().st_mode)
        details = {"mode": f"{mode:04o}"}
        if path.is_symlink():
            details["symlink"] = os.readlink(path)
            details["sha256"] = hashlib.sha256(os.fsencode(details["symlink"])).hexdigest()
            target = path.resolve(strict=True)
            if not target.is_relative_to(ROOT):
                raise RuntimeError(f"Source link leaves the qualification worktree: {original}")
            if target.is_file():
                details["target_sha256"] = digest(target)
                details["target_mode"] = f"{stat.S_IMODE(target.stat().st_mode):04o}"
        else:
            details["sha256"] = digest(path)
        files[original] = details
    return files


def manifest(run_id, command, package, kernel):
    with tarfile.open(package, "r:") as archive, archive.extractfile("./usr/bin/quickshell") as binary:
        binary_sha = hashlib.file_digest(binary, "sha256").hexdigest()
    recipe = HERE / "island/build"
    sidecar = json.loads(package.with_suffix(".json").read_text())
    expected = {
        "package": digest(package), "binary": binary_sha,
        "patch": digest(recipe / "notification-registration.patch"),
        "toolchain": (recipe / "toolchain.sha256").read_text().split()[0],
        "revision": "9b0f339b19057f4731bf3b48293307d7ef241671",
    }
    if sidecar != expected:
        raise RuntimeError("QuickShell artifact or build identity differs")
    clipboard_tools = {}
    for name, path_str, ver_cmd in (
        ("wl-paste", "/usr/bin/wl-paste", ["/usr/bin/wl-paste", "--version"]),
        ("wl-copy", "/usr/bin/wl-copy", ["/usr/bin/wl-copy", "--version"]),
        ("cliphist", "/usr/bin/cliphist", ["/usr/bin/cliphist", "version"]),
        ("node", "/usr/bin/node", ["/usr/bin/node", "--version"]),
    ):
        tool_path = Path(path_str)
        ver_res = subprocess.run(ver_cmd, check=False, text=True, capture_output=True)
        ver_out = (ver_res.stdout or ver_res.stderr or "").splitlines()
        clipboard_tools[name] = {
            "path": path_str,
            "sha256": digest(tool_path),
            "version": ver_out[0].strip() if ver_out else "",
        }
    return dict(
        baseline=BASELINE, run_id=run_id, sources=snapshot(), command=command,
        runner_sha256=digest(HERE / "run_sddm.py"), quickshell=expected,
        kernel_sha256=digest(kernel), python=sys.version,
        host_kernel=os.uname().release,
        packages=subprocess.check_output(
            ["pacman", "-Q", "uwsm", "hyprland", "systemd", "qt6-base", "sddm",
             "wl-clipboard", "cliphist", "nodejs"],
            text=True).splitlines(),
        clipboard_tools=clipboard_tools,
        qemu=subprocess.check_output(["/usr/bin/qemu-system-x86_64", "--version"],
                                     text=True).splitlines()[0],
        environment={"PATH": "/usr/bin", "LC_ALL": "C.UTF-8"},
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--quickshell-package", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--restart-only", action="store_true")
    mode.add_argument("--notification-only", action="store_true")
    parser.add_argument("--clipboard", action="store_true")
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT / ".snapshots"):
        parser.error("use an output directory under the ignored .snapshots directory")
    output.mkdir()
    run_id = uuid.uuid4().hex
    kernel, package = args.kernel.resolve(), args.quickshell_package.resolve()
    runner = HERE / ("run_clipboard.py" if args.clipboard else "run_island.py")
    command = [sys.executable, "-B", str(runner), "--kernel", str(kernel),
               "--quickshell-package", str(package), "--run-id", run_id,
               "--failure-capture-dir", str(output / "failures")]
    if args.restart_only:
        command.append("--restart-only")
    if args.notification_only:
        command.append("--notification-only")
    before = manifest(run_id, command, package, kernel)
    (output / "before.json").write_text(json.dumps(before, indent=2) + "\n")
    with (output / "acceptance.log").open("xb") as log:
        result = subprocess.run(command, cwd=ROOT, env=before["environment"],
                                stdout=log, stderr=subprocess.STDOUT)
    after = manifest(run_id, command, package, kernel)
    (output / "after.json").write_text(json.dumps(after, indent=2) + "\n")
    differences = find_differences(before, after)
    (output / "result.json").write_text(json.dumps(
        {"run_id": run_id, "exit_code": result.returncode, "manifest_differences": differences,
         "acceptance_sha256": digest(output / "acceptance.log")}, indent=2) + "\n")
    return result.returncode or int(bool(differences))


def find_differences(before, after):
    fields = [key for key in before if key != "sources" and before[key] != after[key]]
    paths = before["sources"].keys() | after["sources"].keys()
    fields.extend(path for path in sorted(paths)
                  if before["sources"].get(path) != after["sources"].get(path))
    return fields


if __name__ == "__main__":
    sys.exit(main())
