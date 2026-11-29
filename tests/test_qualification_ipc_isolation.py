#!/usr/bin/env python3
"""Focused contract tests for qualification-only IPC isolation (Finding C)."""

from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
SHELL_QML = (ROOT / "shell.qml").read_text(encoding="utf-8")
LEFT_RAIL_QML = (ROOT / "components" / "LeftRail.qml").read_text(encoding="utf-8")
TOOLS_TAB_QML = (ROOT / "components" / "dashboard" / "ToolsTab.qml").read_text(encoding="utf-8")


class QualificationIpcIsolationTests(unittest.TestCase):
    def test_qmllint_clean_for_ipc_gated_files(self):
        for rel in ("shell.qml", "components/LeftRail.qml", "components/dashboard/ToolsTab.qml"):
            res = subprocess.run(["qmllint", str(ROOT / rel)], capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, f"qmllint failed on {rel}:\n{res.stdout}\n{res.stderr}")

    def test_app_probe_ipc_gated_to_supervised_main(self):
        match = re.search(
            r'IpcHandler\s*\{[^}]*target:\s*"gps-main-app-probe".*?\}',
            LEFT_RAIL_QML,
            re.DOTALL,
        )
        self.assertIsNotNone(match, "gps-main-app-probe IpcHandler missing")
        self.assertIn("enabled: root.supervisedMain", match.group(0))

    def test_dashboard_fixture_method_gated_to_supervised_main(self):
        handlers = re.findall(
            r'IpcHandler\s*\{[^}]*target:\s*"dashboard".*?\n    \}',
            SHELL_QML,
            re.DOTALL,
        )
        self.assertEqual(len(handlers), 2, "Expected separate ordinary and supervised dashboard IpcHandlers")
        ordinary, supervised = handlers[0], handlers[1]
        self.assertIn("enabled: !root.supervisedMain", ordinary)
        self.assertNotIn("fixtureOpenTools", ordinary)
        for fn in ("toggle()", "open()", "close()"):
            self.assertIn(fn, ordinary)

        self.assertIn("enabled: root.supervisedMain", supervised)
        self.assertIn("function fixtureOpenTools()", supervised)
        for fn in ("toggle()", "open()", "close()"):
            self.assertIn(fn, supervised)

    def test_reload_probe_ipc_gated_via_loader(self):
        match = re.search(
            r'Loader\s*\{.*?target:\s*"gps-main-reload-probe".*?\n    \}',
            TOOLS_TAB_QML,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        self.assertIn("active: root.supervisedMain", match.group(0))

    def test_ordinary_layout_ipc_and_markers_do_not_require_qualification_probes(self):
        # Ordinary rail geometry inspection lives on production target "rail", not "gps-main-app-probe".
        rail_match = re.search(r'IpcHandler\s*\{\s*target:\s*"rail".*?\n    \}', LEFT_RAIL_QML, re.DOTALL)
        self.assertIsNotNone(rail_match)
        self.assertIn("function getCapsuleGeometry(): string", rail_match.group(0))
        self.assertIn("visible: root.supervisedMain", LEFT_RAIL_QML)


if __name__ == "__main__":
    unittest.main()
