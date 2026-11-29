#!/usr/bin/env python3
"""Automated tests for GPS session and process lifecycle (P5.2).

Verifies:
- scripts/run-gps.fish implements graceful process termination with SIGKILL fallback.
- Both master shell and Island Quickshell instances use `--no-duplicate`.
- Startup script does not use hardcoded repository paths in pgrep queries.
- Startup logging captures diagnostics and error tails on launch failure.
- switch-island.fish gracefully stops exact target instances.
"""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
RUN_GPS = (ROOT / "scripts" / "run-gps.fish").read_text()
SWITCH_ISLAND = (ROOT / "scripts" / "switch-island.fish").read_text()
SESSION_CTL = (ROOT / "scripts" / "gps_session.py").read_text()


class SessionLifecycleTests(unittest.TestCase):
    """Lifecycle safety and contract tests for GPS startup scripts."""

    def test_run_gps_creates_config_dir(self):
        """Ensures ~/.config/quickshell directory is created before logging."""
        self.assertIn('mkdir -p "$HOME/.config/quickshell"', RUN_GPS)

    def test_run_gps_graceful_stop_pattern(self):
        """Ensures session-scoped graceful SIGTERM with timeout before SIGKILL fallback."""
        self.assertIn("stop-roles shell", RUN_GPS)
        self.assertIn("pidfd_send_signal", SESSION_CTL)
        self.assertIn("signal.SIGTERM", SESSION_CTL)
        self.assertIn("signal.SIGKILL", SESSION_CTL)

    def test_run_gps_no_duplicate_flag_on_both_instances(self):
        """Both Island and Master QuickShell instances must enforce --no-duplicate."""
        self.assertIn('set -l gps_path "$REPO_DIR/island/IslandProduction.qml"', RUN_GPS)
        self.assertIn('/usr/bin/quickshell --no-duplicate -p "$gps_path"', RUN_GPS)

        shell_launch = re.search(r"/usr/bin/quickshell[^\n]*shell\.qml", RUN_GPS)
        self.assertIsNotNone(shell_launch, "shell.qml launch command missing")
        self.assertIn("--no-duplicate", shell_launch.group(0))

    def test_run_gps_no_uid_wide_pgrep_or_legacy_pid_takeover(self):
        """Process checks must be session-scoped via gps_session.py, never UID-wide pgrep or legacy PID files."""
        self.assertNotIn("my-rice/she", RUN_GPS)
        self.assertNotIn("my-rice/island", RUN_GPS)
        self.assertIsNone(re.search(r"^[^#\n]*\bpgrep\b", RUN_GPS, re.M))
        self.assertNotIn("device-watcher.pid", RUN_GPS)
        self.assertIn("gps_session.py", RUN_GPS)
        self.assertIn("shell.qml", SESSION_CTL)
        self.assertIn("IslandProduction.qml", SESSION_CTL)

    def test_run_gps_diagnostic_logging_on_failure(self):
        """Ensures startup failure dumps recent log lines to startup.log."""
        self.assertIn("qs-gps.log", RUN_GPS)
        self.assertIn("tail -n 3", RUN_GPS)

    def test_run_gps_writes_runtime_logs_to_user_cache(self):
        """Startup logs must be writable by the user and avoid shared /tmp files."""
        self.assertIn('set -l gps_log_dir "$gps_cache_root/gps/logs"', RUN_GPS)
        self.assertIn('set -l gps_shell_log "$gps_log_dir/qs-gps.log"', RUN_GPS)
        for name in ("qs-gps", "awww-daemon", "cliphist-text", "cliphist-image", "awatcher"):
            self.assertNotIn(f"/tmp/{name}.log", RUN_GPS)

    def test_switch_island_exact_stop_and_no_duplicate(self):
        """switch-island.fish must use session-scoped stop and --no-duplicate."""
        self.assertIsNone(re.search(r"^[^#\n]*\bpgrep\b", SWITCH_ISLAND, re.M))
        self.assertIn("gps_session.py", SWITCH_ISLAND)
        self.assertIn("tide_island", SWITCH_ISLAND)
        self.assertIn("--no-duplicate", SWITCH_ISLAND)

    def test_run_gps_polkit_autostart_and_deduplication(self):
        """run-gps.fish starts polkit agent once per session with deduplication guard."""
        self.assertIn("polkit_pat", RUN_GPS)
        self.assertIn("hyprpolkitagent", RUN_GPS)
        self.assertIn("polkit-kde-authentication-agent-1", RUN_GPS)
        self.assertIn("find polkit", RUN_GPS)
        self.assertIn("not duplicating", RUN_GPS)

    def test_run_gps_watchdog_autostart_and_deduplication(self):
        """run-gps.fish starts watchdog in observe mode per session without global watchdog.pid."""
        self.assertNotIn("watchdog.pid", RUN_GPS)
        self.assertIn("find watchdog", RUN_GPS)
        self.assertIn("gps-watchdog", RUN_GPS)
        self.assertIn("--mode observe", RUN_GPS)
        self.assertIn("not duplicating", RUN_GPS)
        self.assertIn("disown", RUN_GPS)


if __name__ == "__main__":
    unittest.main()
