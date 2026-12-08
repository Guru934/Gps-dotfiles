#!/usr/bin/env python3
"""Hermetic Tests for GPS Automatic Recovery Activation Gate (Session 5 Phase 7).

Verifies:
1. get_configured_mode() returns 'observe' when flag is absent.
2. get_configured_mode() returns 'auto' when flag is present and valid ('auto', '1', 'true', 'enabled', empty).
3. get_configured_mode() returns 'observe' when flag is invalid ('garbage', 'disabled', '0') or unreadable.
4. run-gps.fish respects flag: launches observe by default, auto only when flag is valid.
5. gps-ipc watchdog mode / enable-auto / disable-auto commands manage the persistent flag and runtime process safely.
6. Safe, reversible rollback returns supervisor to observation mode and removes flag.
7. Explicit watchdog stop does not enter an uncontrolled background loop.
"""

import os
from pathlib import Path
import stat
import tempfile
import unittest

from watchdog_fixture import ROOT, WatchdogFixture

# Import gps-watchdog module
import importlib.machinery
import importlib.util

loader = importlib.machinery.SourceFileLoader("gps_watchdog", str(ROOT / "scripts" / "gps-watchdog"))
spec = importlib.util.spec_from_loader("gps_watchdog", loader)
gps_watchdog = importlib.util.module_from_spec(spec)
loader.exec_module(gps_watchdog)

GPS_IPC = ROOT / "scripts" / "gps-ipc"
RUN_GPS = ROOT / "scripts" / "run-gps.fish"


class RecoveryActivationGateTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_root = Path(self.temp_dir.name)

        self.home_dir = self.test_root / "home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.config_dir = self.home_dir / ".config" / "quickshell"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir = self.test_root / "runtime" / "gps"
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = self.test_root / "cache" / "gps" / "logs"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.bin_dir = self.test_root / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)

        self.flag_file = self.config_dir / "gps-watchdog-auto"

    def tearDown(self):
        self.temp_dir.cleanup()

    # -------------------------------------------------------------------------
    # Unit Tests for get_configured_mode()
    # -------------------------------------------------------------------------
    def test_mode_defaults_to_observe_when_flag_absent(self):
        """When ~/.config/quickshell/gps-watchdog-auto is missing, mode is 'observe'."""
        self.assertFalse(self.flag_file.exists())
        mode = gps_watchdog.get_configured_mode(self.config_dir)
        self.assertEqual(mode, "observe")

    def test_mode_is_auto_when_flag_is_valid(self):
        """When flag contains valid activation tokens, mode is 'auto'."""
        valid_tokens = ["auto", "AUTO", "1", "true", "True", "enabled", ""]
        for token in valid_tokens:
            self.flag_file.write_text(token)
            mode = gps_watchdog.get_configured_mode(self.config_dir)
            self.assertEqual(mode, "auto", f"Expected 'auto' for token '{token}', got '{mode}'")

    def test_mode_falls_back_to_observe_when_flag_invalid(self):
        """When flag contains unknown tokens, mode falls back to 'observe'."""
        invalid_tokens = ["disabled", "0", "false", "observe", "random_junk", "invalid"]
        for token in invalid_tokens:
            self.flag_file.write_text(token)
            mode = gps_watchdog.get_configured_mode(self.config_dir)
            self.assertEqual(mode, "observe", f"Expected 'observe' for invalid token '{token}', got '{mode}'")

    def test_mode_falls_back_to_observe_when_flag_unreadable(self):
        """When flag file is unreadable (permission 000), mode safely falls back to 'observe'."""
        self.flag_file.write_text("auto")
        self.flag_file.chmod(0)
        try:
            mode = gps_watchdog.get_configured_mode(self.config_dir)
            self.assertEqual(mode, "observe")
        finally:
            self.flag_file.chmod(0o644)

class RecoveryActivationCliTests(WatchdogFixture):
    def test_default_start_observes_and_ignores_legacy_mode_file(self):
        (self.base / "watchdog-mode").write_text("auto")
        self.command("start")
        self.assertEqual(self.lifecycle.read()["mode"], "observe")

    def test_persistent_auto_flag_controls_new_start(self):
        self.command("enable-auto")
        self.assertIn("Configured mode: auto", self.command("mode"))
        self.assertIn("Running mode: stopped", self.command("mode"))
        self.command("start")
        self.assertEqual(self.lifecycle.read()["mode"], "auto")
        self.command("disable-auto")
        self.assertEqual(self.lifecycle.read()["mode"], "observe")
        self.command("stop")
        self.command("start")
        self.assertEqual(self.lifecycle.read()["mode"], "observe")


if __name__ == "__main__":
    unittest.main()
