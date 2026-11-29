#!/usr/bin/env python3
"""Regression tests for GPS password-based locking without Howdy."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
HYPRLOCK_CONF = ROOT / "dots" / "hypr" / "hyprlock.conf"
LOCK_INFO = ROOT / "scripts" / "lock-info.sh"
LOCK_EXTRA = ROOT / "scripts" / "lock-extra.sh"
SETUP_LOCKSCREEN = ROOT / "scripts" / "setup-lockscreen.sh"


class HyprlockPasswordConfigTests(unittest.TestCase):
    """Verifies that hyprlock.conf correctly references the PAM service and honest labeling."""

    def test_hyprlock_conf_specifies_auth_pam_module(self):
        self.assertTrue(HYPRLOCK_CONF.is_file(), f"Missing {HYPRLOCK_CONF}")
        content = HYPRLOCK_CONF.read_text(encoding="utf-8")
        # Ensure supported auth block syntax
        self.assertRegex(
            content,
            r"auth\s*\{[^}]*pam:enabled\s*=\s*true",
            "hyprlock.conf must specify pam:enabled = true in auth block",
        )
        self.assertRegex(
            content,
            r"auth\s*\{[^}]*pam:module\s*=\s*hyprlock",
            "hyprlock.conf must specify pam:module = hyprlock in auth block",
        )
        # Ensure deprecated/unsupported general:pam_module is absent
        self.assertNotRegex(
            content,
            r"general\s*\{[^}]*pam_module",
            "hyprlock.conf must not use invalid general:pam_module in Hyprlock 0.9.7",
        )

    def test_hyprlock_conf_keeps_password_input_without_biometric_status(self):
        content = HYPRLOCK_CONF.read_text(encoding="utf-8")
        self.assertIn("input-field {", content)
        self.assertIn("$PAMFAIL", content)
        self.assertNotIn("howdy", content.lower())

    def test_hyprlock_conf_lock_root_and_script_references(self):
        content = HYPRLOCK_CONF.read_text(encoding="utf-8")
        self.assertIn("source = ~/.config/hypr/lock-root.conf", content)
        self.assertIn("$info = $GPS_ROOT/scripts/lock-info.sh", content)
        self.assertIn("$extra = $GPS_ROOT/scripts/lock-extra.sh", content)


class LockScriptsTests(unittest.TestCase):
    """Verifies lock-info.sh and lock-extra.sh execution without relying on GPS_ROOT in environment."""

    def setUp(self):
        self.clean_env = os.environ.copy()
        self.clean_env.pop("GPS_ROOT", None)

    def test_lock_script_executables_exist_and_executable(self):
        self.assertTrue(LOCK_INFO.is_file(), f"Missing {LOCK_INFO}")
        self.assertTrue(os.access(LOCK_INFO, os.X_OK), f"{LOCK_INFO} is not executable")
        self.assertTrue(LOCK_EXTRA.is_file(), f"Missing {LOCK_EXTRA}")
        self.assertTrue(os.access(LOCK_EXTRA, os.X_OK), f"{LOCK_EXTRA} is not executable")

    def test_auth_reports_pam_password_without_biometric_status(self):
        res = subprocess.run(
            [str(LOCK_INFO), "auth"],
            env=self.clean_env,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        self.assertRegex(res.stdout, r"^.+ // PAM password\n$")
        self.assertEqual(res.stderr, "")

    def test_lock_info_executes_safely_without_gps_root(self):
        for subcmd in ["user", "host", "bat"]:
            res = subprocess.run(
                [str(LOCK_INFO), subcmd],
                env=self.clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5,
            )
            self.assertEqual(res.returncode, 0, f"Command {subcmd} failed: {res.stderr}")

    def test_lock_extra_executes_safely_without_gps_root(self):
        for subcmd in ["greeting", "media-state", "volume", "profile"]:
            res = subprocess.run(
                [str(LOCK_EXTRA), subcmd],
                env=self.clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5,
            )
            self.assertEqual(res.returncode, 0, f"lock-extra.sh {subcmd} failed: {res.stderr}")


class SetupLockscreenSelfTests(unittest.TestCase):
    """Verifies that setup-lockscreen.sh passes its hermetic self-test suite."""

    def test_setup_lockscreen_self_test(self):
        res = subprocess.run(
            [str(SETUP_LOCKSCREEN), "--self-test"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, f"Self-test failed:\n{res.stdout}\n{res.stderr}")
        self.assertIn("0 failed", res.stdout)

        self.assertIn("all four PAM sections include the system login policy", res.stdout)
        self.assertIn("login fallback stack verifies", res.stdout)
        self.assertIn("legacy stack backed up and replaced without Howdy", res.stdout)
        self.assertIn("unexpected auth module rejected before write", res.stdout)


class IslandAuthenticationTests(unittest.TestCase):
    def test_island_has_no_biometric_startup_probe(self):
        island = ROOT / "island"
        self.assertNotIn('"FaceLock"', (island / "Island.qml").read_text(encoding="utf-8"))
        self.assertFalse((island / "states" / "FaceLock.qml").exists())


if __name__ == "__main__":
    unittest.main()
