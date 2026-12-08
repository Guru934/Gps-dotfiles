# GPS Desktop — Project Status

**Current Milestone:** Stable Desktop Checkpoint & Preservation Pause (2026-12-08)
**Status:** Paused & Preserved — Verified Stable Desktop on `main`
**Branch:** `main` (synced with `feat/pc-sprint-2`)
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
- **Integration completed.** `integration/phase3b4r1-adaptive-rail` (`957a697`) and `integration/phase3b4r1-adaptive-rail-r1` (`d5d50a2`) integrated the adaptive rail, Howdy removal, session ownership, and `mpvpaper` session scoping and were merged into `main`.

## Phase 3B.4R.1 Pre-Merge Correction (Post-`af5e97ac`)

- **mpvpaper session isolation (`scripts/gps_wallpaper.py`):**
  - Replaced UID-wide `/proc` `mpvpaper` scanning in `get_running_mpvpaper_pids()` and `os.kill()` termination in `stop_live_wallpaper()` with `gps_session.resolve_session()`, `gps_session.find_owned_pids(session, "mpvpaper")`, `gps_session.record_role(session, "mpvpaper", ...)`, and `gps_session.stop_role(session, "mpvpaper", ...)`.
  - Scoped `mpvpaper.pid`, `mpvpaper-ipc.sock`, `wallpaper-watcher.pid`, and `wallpaper-watcher.lock` to `session.session_dir` (`$XDG_RUNTIME_DIR/gps/sessions/<session_key>/`) via `get_session_runtime_dir()` when a verified compositor session exists, with fail-closed discovery/termination when no verified session is available.
  - Added `test_mpvpaper_is_session_scoped_and_preserves_single_session_and_stale_pid` in `tests/test_session_ownership.py` covering two-session isolation (stop, replace, and static restore in Session A leaving Session B's `mpvpaper` untouched), ordinary single-session discovery, and stale/reused PID safety.
- **Evidence inconsistency resolution:**
  1. **Process termination mechanism:** `scripts/gps_session.py` uses `os.pidfd_open(pid, 0)` (`_open_verified_pidfd`) after `/proc/<pid>` UID, `starttime`, `cmdline`/`exe`, and session environment verification, and delivers `SIGTERM`/`SIGKILL` via `signal.pidfd_send_signal(pidfd, ...)`, preventing PID-reuse races. With `stop_live_wallpaper()` migrated to `gps_session.stop_role()`, `mpvpaper` termination also uses `pidfd_send_signal`.
  2. **NetworkManager real-watcher private D-Bus regression:** `tests/test_network_status.py::NetworkRecoveryDBusTests::test_same_owner_multi_timeout_recovery_and_both_consumers_and_idle_silence` passed (`12/12` in `tests/test_network_status.py`), verifying recovery after multiple same-owner timeouts without post-recovery owner-change or property-change signals.
- **Test results and baseline failures:**
  - `tests/test_session_ownership.py`: `6/6` passed.
  - `tests/test_network_status.py`: `12/12` passed.
  - `tests/test_live_wallpaper.py`: `37/38` passed; `1` baseline failure reproduced (`test_23_battery_full_ac_connected_play_permitted`, where un-autospecced `patch("pathlib.Path.is_dir", side_effect=lambda p: ...)` in the pre-existing test raises `TypeError` caught by `is_ac_connected()`). The remaining three baseline failures from the full hermetic suite were not re-run per efficiency restrictions.
- **Acceptance evidence status:**
  - **Still applicable:** QuickShell guest build (`.snapshots/quickshell-build-r1/`), PAM/Howdy cleanup, adaptive rail layout, Island integration, and NetworkManager/session-ownership acceptance evidence from `af5e97ac` (`.snapshots/combined-main-island-r1-remediation/`, run `5a1095daeacb4fa78516e009db1a3ffd`).
  - **Superseded/invalidated:** Prior `mpvpaper`/live-wallpaper lifecycle sign-off on `af5e97ac` is superseded by the `scripts/gps_wallpaper.py` session-isolation correction and verified by the updated `tests/test_session_ownership.py` and `tests/test_live_wallpaper.py` runs.

---

## Sprint 1R.2 — Toolbox Detach & Headless Wallpaper Guard

- **Changes (`gps-toolbox`, `config/toolbox-actions.json`, `scripts/cycle-wall.fish`, `scripts/set_wallpaper.py`):**
  - Added optional `"detach": true` support in `execute_action()` (`gps-toolbox`) and enabled it on `open_terminal` so GUI terminal launches detach cleanly after a brief startup check (0.25s) rather than blocking until timeout (`exit 124`) while still reporting immediate display/executable failures.
  - Added explicit `WAYLAND_DISPLAY` guards in `scripts/cycle-wall.fish` and `scripts/set_wallpaper.py` (`ensure_awww_daemon()`) so headless invocations fail cleanly instead of spawning a crashing `awww-daemon`, and raised `wallpaper_next` / `wallpaper_prev` timeout to `8`s.
- **Targeted Test Evidence:**
  - `python3 -m unittest tests/test_toolbox_actions.py tests/test_toolbox_bridge_contract.py tests/test_set_wallpaper.py tests/test_toolbox_contract.py`: **42 tests passed, 0 failed**.

## Maya Sprint 2 branch

GPS Toolbox validates remote catalog authorization before the describe and
execution paths can authorize an action. Fixture catalog tests exercise
invalid permission types and destructive actions through both paths.


## Maya Sprint 2R qualification

GPS Toolbox enforces the Maya phone approval floor at launch for sensitive IDs,
medium risk, explicit level 2, and actions marked for confirmation. It rejects
malformed remote parameter schemas and applies the validated normalized value
to the launch arguments. The manual/UI confirmation contract is preserved.

The targeted toolbox and wallpaper run passed 44 tests. The full hermetic
runner passed all 99 Python and Node test files. The Sprint 2R worktree was
tested with inert fixtures. The configured desktop checkout was left at its
original revision for manual activation.

## Keep PC Awake candidate

The GPS battery-only idle-suspend helper checks a short-lived, exclusive
Bridge lease by trying a shared lock before suspend. The lock releases when
Bridge closes or dies. The secure runtime file carries no state. The helper
does not participate in manual suspend, lid handling, power, or screen locking.

The installed Hypridle configuration calls this helper by name. The running
Hypridle process did not have the helper on its PATH during preflight.
Production configuration and processes were left alone. Activation needs a
separate qualified session with the updated helper on Hypridle's PATH.

Targeted idle/lock tests passed 23 tests, using a fake suspend command and
temporary runtime directory. The full hermetic runner passed all 99 files.

### Hypridle PATH resolution fix & staged manual activation

- **Root cause:** `dots/hypr/hypridle.conf` invokes `gps-idle-suspend` by bare
  name, so `hypridle` resolves it via process `PATH`. Previously,
  `scripts/gps-idle` launched `hypridle` without prepending its own `scripts/`
  directory to `PATH`, and `scripts/installer.py` did not register
  `gps-idle-suspend` in `~/.local/bin` alongside `gps-idle` and `gps-lock`. On
  the live host, `~/.local/bin/gps-*` also still pointed to the un-activated
  production checkout and lacked `gps-idle-suspend`.
- **Candidate-only fix:**
  - `scripts/gps-idle` (`cmd_start`) now prepends `SCRIPT_DIR` (resolved via
    `realpath`) to `PATH` when spawning `hypridle`, exposing the sibling
    `gps-idle-suspend` (beside `gps-toolbox`) regardless of caller `PATH`.
  - `scripts/installer.py` (`InstallerManifest.get_entries`) now registers
    `bin_gps_idle_suspend` (`scripts/gps-idle-suspend` -> `~/.local/bin/gps-idle-suspend`)
    so direct `hypridle` sessions inheriting `~/.local/bin` also resolve to the
    sibling of `scripts/gps-toolbox`.
- **Separately authorized manual activation (in a qualified live session; do
  not run without explicit authorization):**
  1. Record rollback targets read-only:
     `ls -la ~/.local/bin/gps-* ~/.local/bin/pet-alert ~/.config/uwsm/env`
  2. Preview installer changes read-only:
     `cd <QUALIFIED_GPS_REPO> && ./install.sh --dry-run`
  3. Apply user symlinks (`~/.local/bin/gps-idle-suspend`, `gps-idle`, etc.) or,
     for a strictly scoped trial without repointing other dotfiles, point
     `~/.local/bin/gps-idle-suspend` -> `<QUALIFIED_GPS_REPO>/scripts/gps-idle-suspend`:
     `cd <QUALIFIED_GPS_REPO> && ./install.sh --apply`
  4. Restart only the managed `hypridle` instance so it picks up the updated
     `PATH` and config:
     `<QUALIFIED_GPS_REPO>/scripts/gps-idle stop && <QUALIFIED_GPS_REPO>/scripts/gps-idle start`
- **Safe read-only verification (no suspend, no lock, no reload):**
  - `command -v flock`
  - `readlink -f ~/.local/bin/gps-idle-suspend` (must equal `<QUALIFIED_GPS_REPO>/scripts/gps-idle-suspend`, sibling of configured `gps-toolbox`)
  - `<QUALIFIED_GPS_REPO>/scripts/gps-idle-suspend --awake-hook-version` (prints `maya-gps-idle-lease-v1`)
  - `<QUALIFIED_GPS_REPO>/scripts/gps-idle-suspend --check-only` (read-only power-state check)
  - `HYPRIDLE_PID=$(pgrep -u "$(id -u)" -x hypridle | head -n1)`
  - Inspect `/proc/$HYPRIDLE_PID/environ` `PATH` and confirm `PATH="<extracted>" command -v gps-idle-suspend | xargs readlink -f` equals `<QUALIFIED_GPS_REPO>/scripts/gps-idle-suspend`, and that the active `hypridle` config contains `on-timeout = gps-idle-suspend` (`hypridle -c <active_cfg> -v`).
- **Rollback:**
  - Re-apply from the previous checkout (`cd <PREVIOUS_GPS_REPO> && ./install.sh --apply`, or `./install.sh --uninstall` if not previously installed, or remove/repoint scoped `~/.local/bin/gps-idle-suspend` and `~/.local/bin/gps-idle`), then restart `gps-idle` (`~/.local/bin/gps-idle stop && ~/.local/bin/gps-idle start`).

---

## Development Pause & Preservation Inventory (2026-12-08)

GPS Desktop development is temporarily paused to explore other Hyprland dotfiles. All verified stable changes and pending/experimental work are preserved cleanly:

- **Verified Stable Desktop (`main`, synced with `feat/pc-sprint-2`):**
  - Includes Phase 3B.4R.1 qualification baseline + adaptive left rail + password PAM (`d5d50a2`), `maya-phone` assistant gating (`8a197fd`), Sprint 1R.2 toolbox detach & headless wallpaper guard (`0ac7c7c`), Maya Sprint 2R approval floor (`ad52c6c`), Keep PC Awake & Hypridle `PATH` resolution (`5228410`), and static performance audit (`docs/PERFORMANCE-AUDIT.md`).
  - Active live desktop checkout `/home/guru/Projects/my-rice` and `~/.local/bin/gps-*` symlinks remain intact and undisturbed.
- **Pending & Experimental Branches (preserved remotely, NOT merged into `main`):**
  - `feat/tapasya-progress-pill` (`05483d2`): Read-only Tapasya study progress pill & detail popup (`TapasyaStatus.qml`, `TapasyaPill.qml`, `TapasyaPopup.qml`, `LeftRail.qml`, `settings.qml`). Offline/isolated QML, Node logic, and Python tests passed; awaiting live desktop activation when resuming GPS Desktop work.
  - `wip/phase3b5r-clipboard-text` (`cb86961`): Unmerged Phase 3B.5R clipboard text/privacy/C-watcher candidate (`scripts/gps-clip-watch.c`, `gps-clipboard`, `gps-clip-privacy`, `gps-clip-store`) and supervision fixtures.
  - `wip/watchdog-phase2d-review` (`a5481af`): Phase 2D watchdog lifecycle review & startup timing probes (`docs/WATCHDOG-PHASE-2D.md` — marked `NOT READY — RECOMMEND SUPERVISION REDESIGN`).
