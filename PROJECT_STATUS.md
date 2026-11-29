# GPS Desktop — Project Status

**Current Milestone:** PK1 — GPS Packaging, Installation & Recovery (K4 Documentation)
**Status:** Completed
**Branch:** `feature/pk1-packaging`
**Hardware Baseline:** NVIDIA RTX 4050 Laptop GPU (6GB VRAM), 16GB RAM, 1920×1200 Display @ 1.5x scale (1280×800 logical)

## Phase Progress
- [x] **P4 — GPS Unified Visual Design System**: Completed.
  - Design tokens, reusable primitives, surface migration, Hyprland rules, and visual audit fully verified.
- [x] **P5.1 — Architecture & Reliability Audit**: Completed.
  - Complete runtime mapped (main Quickshell instance, island instance, IPC routers, persistence files, and background daemons).
  - Failure modes identified and prioritized (non-atomic writes, ungraceful SIGKILL, missing `--no-duplicate`, IPC method desynchronization).
  - Detailed report documented in `docs/reliability-audit-p5.md`.
- [x] **P5.2 — Session and Process Lifecycle**: Completed.
  - Implemented graceful process termination (`SIGTERM` -> 1.5s timeout -> `SIGKILL` fallback) in `scripts/run-gps.fish` and `scripts/switch-island.fish`.
  - Added `--no-duplicate` to master shell and Island production instances to prevent accidental duplicate instances.
  - Replaced hardcoded repository path strings in `pgrep` queries with dynamic user-scoped process patterns.
  - Added structured diagnostic logging with failure log tail capture.
  - Automated regression suite added in `tests/test_session_lifecycle.py` (6 tests passing).
- [x] **P5.3 — IPC Reliability**: Completed.
  - Re-architected `scripts/gps-ipc` with 3-second execution timeout guard (`GPS_IPC_TIMEOUT`) and structured error diagnostics (exit code 3 for dead instances, 124 for timeout).
  - Added direct first-class CLI routing for `pet` and `rail` subsystems.
  - Implemented `history(): string` and `focusToggle()` on `Island.qml`, enabling notification history querying.
  - Replaced hardcoded `tide-island` IPC paths in `NotifCenter.qml` with dynamic `gps-ipc` invocations.
  - Added `gps-ipc check [shell|island|settings|all]` and `gps-ipc status` diagnostic commands.
  - Added comprehensive failure, timeout, and routing test suite in `tests/test_gps_ipc_reliability.py` (10 tests passing).
- [x] **P5.4 — Settings and Persistence**: Completed.
  - Migrated `settings.qml` `writeFile` to atomic write pattern (`.tmp` file in same directory + `mv -f`).
  - Rewrote `AIChat.qml` model preference persister with atomic Python replacement that preserves existing `hypr`, `monitors`, and `island` sections.
  - Updated `Launcher.qml` usage frequency writer and `scripts/toolkit.sh` with safe directory creation and atomic replacement.
  - Added validation for non-array object shapes and corrupt JSON fallbacks in `settings.qml`.
  - Added automated persistence tests in `tests/test_settings_persistence.py` (5 tests passing).
- [x] **P5.5 — Graceful Dependency Handling**: Completed.
  - Verified and hardened fallback behavior across Audio (PipeWire), Network (NetworkManager), Bluetooth (BlueZ), Battery (UPower), Notifications, Wallpapers, Media playback, Downloads (yt-dlp, ffmpeg), and Pet companion.
  - Ensured UI elements surface actionable banners rather than silent hangs or blank dialogs.
  - Added automated dependency handling tests in `tests/test_dependency_handling.py` (9 tests passing).
- [x] **P5.6 — Integrated Reliability Verification**: Completed.
  - Live session verification in running Hyprland 0.57 environment: graceful recovery, panel toggling soak test, clean layer surfaces, and zero duplicate instances.
  - Full test suite passing: 340 Python tests, 74 Node assertions, qmllint with 0 errors, luac with 0 errors, shell/fish syntax clean, git diff --check clean.
  - Guru account and session security untouched. Unrelated worktree modifications preserved.
- [x] **PK1 — GPS Packaging, Installation & Recovery**: Completed.
  - [x] **K1 — Location-Independent Architecture**: Dynamic repo path resolution, relative configs, zero hardcoded user paths in runtime.
  - [x] **K2 — Declarative Package Manifests**: `required.txt`, `optional.txt`, `aur.txt`, and read-only `gps-deps` CLI.
  - [x] **K3 — Safe Idempotent Installer & Recovery**: Advisory per-user lock, durable transaction journal, pre-apply backup with SHA-256 verification, atomic symlinks, template preservation, signal rollback, and restartable uninstaller.
  - [x] **K4 — Packaging Documentation**: Authoritative installation and recovery manual (`docs/installation.md`), expanded dependency reference (`packages/README.md`), navigable root README (`README.md`), troubleshooting matrix, and clean-account trial procedures.
  - Full packaging test suite passing: 73 packaging tests (location independence, dependency checker, installer), 664 tests total.
- [x] **GPS Bridge — Voice Assistant Integration**: Completed.
  - Branch: `feature/gps-bridge` (on top of `feature/toolbox-integration`).
  - Added `scripts/gps-toolbox describe --json` and `status --json` RPC endpoints.
  - Hardened action execution with `--source assistant`, `--confirmed`, `--tainted`, and parameter regex schemas.
  - Added session taint defense-in-depth and blocked reason logging in `history.jsonl`.
  - Added `gps-doctor` health check for repository resolution, whitelist validity, and describe/status readiness.
  - Hermetic tests in `tests/test_toolbox_bridge_contract.py` and `tests/test_gps_doctor.py` (96/96 tests passing).

## GPS Left Rail and Password-Based Locking

Acceptance recorded on 2026-11-29.

- **Left rail accepted.** The owner accepted the adaptive network indicator, redesigned center clock, and balanced middle section in the live preview. At 1920×1200 and GPS UI scale 1.15, the gaps above and below the middle section measured 98 px and 97 px.
- **Repository cleanup verified.** Commit `c87addf` removed the Island and lockscreen Howdy probes. The Hyprlock setup uses the distribution login policy, with `login` as a fallback when `system-local-login` is absent. The prior hermetic suite passed 97/97 and the lockscreen helper passed 29/29 self-checks. Isolated Linux-PAM checks rejected the wrong fixture password and accepted the correct password and account.
- **System cleanup verified.** The administrator removed the `auth sufficient /usr/lib/security/pam_howdy.so` rule from `/etc/pam.d/hyprlock` and the `auth sufficient pam_howdy.so` rule from both `/etc/pam.d/sddm` and `/etc/pam.d/sudo`. The cleanup script verified all three files. A subsequent read-only check matched all three expected checksums and confirmed that the active Howdy rules were gone. The timestamped backups are in `/etc/pam.d/.gps-howdy-backup-20261129T064350Z-yoLXLQ` on the verified host.
- **Live password checks passed.** The owner confirmed that `sudo` prompted for a password and returned UID `0`, and that Hyprlock unlocked with the account password. The administrator recovery TTY was closed after testing.
- **Live SDDM login pending.** The SDDM PAM file passed the read-only configuration check. Verify password login through SDDM at the next normal startup.
- **Integration pending.** Commit `501ecfb` preserves the accepted rail on `feature/adaptive-rail`, after the repository Howdy cleanup. Startup qualification worktrees have local changes that overlap `scripts/gps-device-watcher`, `shell.qml`, and `components/LeftRail.qml`. Reconcile those changes in a separate integration worktree and verify watcher ownership, network state, and startup behavior before merging the combined feature.
