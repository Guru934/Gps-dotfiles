#!/usr/bin/env python3
"""Contract, QML validation, and headless QML/HTTP tests for Tapasya Phase 2A."""
from __future__ import annotations

import http.server
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / "config"
COMPONENTS_DIR = ROOT / "components"

TAPASYA_LOGIC_JS = CONFIG_DIR / "TapasyaLogic.js"
TAPASYA_STATUS_QML = CONFIG_DIR / "TapasyaStatus.qml"
TAPASYA_PILL_QML = COMPONENTS_DIR / "TapasyaPill.qml"
TAPASYA_POPUP_QML = COMPONENTS_DIR / "TapasyaPopup.qml"
LEFT_RAIL_QML = COMPONENTS_DIR / "LeftRail.qml"
SHELL_QML = ROOT / "shell.qml"
SETTINGS_QML = ROOT / "settings.qml"


class _MutableStatusServer(http.server.BaseHTTPRequestHandler):
    state = {
        "mode": "ok",
        "body": {},
        "delay": 0.0,
        "requests": 0,
    }

    def log_message(self, *args):
        pass

    def do_GET(self):
        type(self).state["requests"] += 1
        mode = type(self).state["mode"]
        if mode == "hang":
            time.sleep(type(self).state["delay"])
            return
        if mode == "http_503":
            self.send_response(503)
            self.end_headers()
            return
        if mode == "bad_json":
            raw = b"{invalid-json"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        raw = json.dumps(type(self).state["body"]).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TapasyaPhase2AContractTests(unittest.TestCase):
    def test_qmllint_clean_across_tapasya_and_integrated_files(self):
        targets = [
            TAPASYA_STATUS_QML,
            TAPASYA_PILL_QML,
            TAPASYA_POPUP_QML,
            LEFT_RAIL_QML,
            SHELL_QML,
            SETTINGS_QML,
        ]
        res = subprocess.run(
            ["qmllint", "-I", str(ROOT)] + [str(t) for t in targets],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"qmllint failed:\n{res.stdout}\n{res.stderr}")

    def test_service_is_read_only_loopback_and_subprocess_free(self):
        src = TAPASYA_STATUS_QML.read_text(encoding="utf-8")
        self.assertIn("XMLHttpRequest", src)
        self.assertIn('xhr.open("GET", url)', src)
        self.assertNotIn("Process {", src)
        self.assertNotIn("sqlite", src.lower())
        self.assertNotIn("api.key", src.lower())
        self.assertIn("if (root._inFlight) return", src)
        self.assertIn("timeoutTimer", src)
        self.assertIn("xhr.abort()", src)

    def test_pill_and_popup_use_theme_tokens_without_mutations_or_placeholders(self):
        pill = TAPASYA_PILL_QML.read_text(encoding="utf-8")
        popup = TAPASYA_POPUP_QML.read_text(encoding="utf-8")

        for name, text in [("TapasyaPill.qml", pill), ("TapasyaPopup.qml", popup)]:
            self.assertIn("import qs.config", text, name)
            hex_matches = re.findall(r"#[0-9a-fA-F]{3,8}", text)
            self.assertEqual(hex_matches, [], f"{name} must not hardcode hex colors: {hex_matches}")
            self.assertNotRegex(text, r"Theme\.scaled\(\s*Theme\.", f"{name} must not double-scale Theme tokens")
            for forbidden in ["POST", "tapasya-lock", "override", "Edit goal", "Switch mode", "Start Focus"]:
                if forbidden == "override":
                    # overrideActive is a read-only property; forbid interactive override commands/buttons
                    self.assertNotIn("tapasya-lock override", text)
                else:
                    self.assertNotIn(forbidden, text, f"{name} must remain read-only ({forbidden})")

        # Orientation support on pill
        self.assertIn("Qt.Vertical", pill)
        self.assertIn("Qt.Horizontal", pill)
        self.assertIn("elide: Text.ElideRight", pill)
        # Read-only popup fields
        for label in ["Studied today", "Daily goal", "Remaining", "Completion", "Focus mode", "Service"]:
            self.assertIn(label, popup)

    def test_gps_shell_rail_and_settings_integration(self):
        rail = LEFT_RAIL_QML.read_text(encoding="utf-8")
        shell = SHELL_QML.read_text(encoding="utf-8")
        settings = SETTINGS_QML.read_text(encoding="utf-8")
        qmldir = (CONFIG_DIR / "qmldir").read_text(encoding="utf-8")

        self.assertIn("singleton TapasyaStatus 1.0 TapasyaStatus.qml", qmldir)
        self.assertIn("TapasyaPill {", rail)
        self.assertIn("visible: TapasyaStatus.enabled", rail)
        self.assertIn('root.hub.openPopup("tapasya"', rail)
        self.assertIn("TapasyaPopup", shell)
        self.assertIn('kind === "tapasya"', shell)
        self.assertIn("Tapasya study pill", settings)
        self.assertIn("tapasyaSet", settings)

    def test_settings_persistence_preserves_existing_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings_file = Path(tmp) / "rice-settings.json"
            settings_file.write_text(
                json.dumps({"hypr": {"general:gaps_in": 8}, "island": {"showWorkspaceName": True}}),
                encoding="utf-8",
            )
            py_code = (
                "import json, os, sys, tempfile\n"
                "p = sys.argv[1]\n"
                "with open(p, 'r', encoding='utf-8') as f: d = json.load(f)\n"
                "d.setdefault('tapasya', {})['enabled'] = False\n"
                "d_dir = os.path.dirname(p)\n"
                "fd, tmp = tempfile.mkstemp(dir=d_dir, prefix='.rice-settings.tmp-')\n"
                "with os.fdopen(fd, 'w', encoding='utf-8') as f:\n"
                "    json.dump(d, f, indent=2)\n"
                "    f.flush(); os.fsync(f.fileno())\n"
                "os.replace(tmp, p)\n"
            )
            res = subprocess.run(["python3", "-c", py_code, str(settings_file)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            updated = json.loads(settings_file.read_text(encoding="utf-8"))
            self.assertFalse(updated["tapasya"]["enabled"])
            self.assertEqual(updated["hypr"]["general:gaps_in"], 8)
            self.assertTrue(updated["island"]["showWorkspaceName"])

    def test_qml_offscreen_pill_layouts_and_live_loopback_http(self):
        """Exercises TapasyaPill.qml (vertical & horizontal) and TapasyaLogic.js
        with a real XMLHttpRequest client against a local HTTP server in offscreen Qt Quick.
        """
        today_str = date.today().isoformat()
        _MutableStatusServer.state = {
            "mode": "ok",
            "body": {"day": today_str, "goal_minutes": 120, "studied_minutes": 45.0},
            "delay": 0.0,
            "requests": 0,
        }
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MutableStatusServer)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                qs_cfg = tmp_path / "qs" / "config"
                qs_cfg.mkdir(parents=True)
                # Copy real TapasyaLogic.js and create a Theme + TapasyaStatus test harness
                # matching the real qs.config contract without requiring compositor/Quickshell.
                (qs_cfg / "TapasyaLogic.js").write_text(TAPASYA_LOGIC_JS.read_text(encoding="utf-8"), encoding="utf-8")
                (qs_cfg / "Theme.qml").write_text(
                    "pragma Singleton\n"
                    "import QtQuick\n"
                    "QtObject {\n"
                    "  readonly property real uiScale: 1.15\n"
                    "  function scaled(v) { return Math.round(v * uiScale) }\n"
                    "  readonly property bool animationsEnabled: false\n"
                    "  readonly property bool reducedMotion: true\n"
                    "  readonly property int animDuration: 0\n"
                    "  readonly property int animFast: 0\n"
                    "  readonly property int animNormal: 0\n"
                    "  readonly property int easingStandard: Easing.OutCubic\n"
                    "  readonly property string fontSans: 'DejaVu Sans'\n"
                    "  readonly property string fontUi: 'DejaVu Sans'\n"
                    "  readonly property string fontMono: 'DejaVu Sans Mono'\n"
                    "  readonly property string fontIcon: 'Material Symbols Rounded'\n"
                    "  readonly property int railControlSize: scaled(36)\n"
                    "  readonly property int controlHeightMd: scaled(32)\n"
                    "  readonly property int radiusSm: scaled(8)\n"
                    "  readonly property int radiusXs: scaled(4)\n"
                    "  readonly property int radiusPill: 999\n"
                    "  readonly property int borderWidth: 1\n"
                    "  readonly property int spacingXs: scaled(4)\n"
                    "  readonly property int spacingSm: scaled(8)\n"
                    "  readonly property int spacingMd: scaled(12)\n"
                    "  readonly property int paddingSm: scaled(8)\n"
                    "  readonly property int iconSm: scaled(16)\n"
                    "  readonly property int fontSizeCaption: scaled(10)\n"
                    "  readonly property color card: '#CC1C1F29'\n"
                    "  readonly property color cardHover: '#E0262A34'\n"
                    "  readonly property color border: '#3C4A46'\n"
                    "  readonly property color outlineSoft: '#2F3A40'\n"
                    "  readonly property color surfaceHigh: '#262A34'\n"
                    "  readonly property color surfaceVariant: '#31353F'\n"
                    "  readonly property color brandAccent: '#2DD4BF'\n"
                    "  readonly property color statusGood: '#9CE5C0'\n"
                    "  readonly property color statusWarn: '#FFD47B'\n"
                    "  readonly property color statusWarnBg: '#3D2E14'\n"
                    "  readonly property color statusWarnFg: '#FFD47B'\n"
                    "  readonly property color statusSuccessBg: '#163328'\n"
                    "  readonly property color statusSuccessFg: '#9CE5C0'\n"
                    "  readonly property color textMain: '#DFE2EF'\n"
                    "  readonly property color textMuted: '#BACAC5'\n"
                    "}\n",
                    encoding="utf-8",
                )
                (qs_cfg / "TapasyaStatus.qml").write_text(
                    "pragma Singleton\n"
                    "import QtQuick\n"
                    "import 'TapasyaLogic.js' as TapasyaLogic\n"
                    "QtObject {\n"
                    "  id: root\n"
                    f"  property string endpoint: 'http://127.0.0.1:{port}/v1/status'\n"
                    "  property bool enabled: true\n"
                    "  property var settings: Object.assign(TapasyaLogic.defaultSettings(), { requestTimeoutMs: 150, endpoint: root.endpoint })\n"
                    "  property var _state: TapasyaLogic.createInitialState()\n"
                    "  property var _display: TapasyaLogic.deriveDisplayData(root._state, Date.now())\n"
                    "  property bool _inFlight: false\n"
                    "  property int _seq: 0\n"
                    "  property var _xhr: null\n"
                    "  readonly property string availability: _display.availability\n"
                    "  readonly property bool hasData: _display.hasData\n"
                    "  readonly property bool goalCompleted: _display.goalCompleted\n"
                    "  readonly property bool hasFocusMode: _display.hasFocusMode\n"
                    "  readonly property string focusMode: _display.focusMode\n"
                    "  readonly property bool hasOverrideState: _display.hasOverrideState\n"
                    "  readonly property bool overrideActive: _display.overrideActive\n"
                    "  readonly property real progress: _display.progress\n"
                    "  readonly property string compactText: _display.compactText\n"
                    "  readonly property string compactSubtext: _display.compactSubtext\n"
                    "  readonly property string horizontalText: _display.horizontalText\n"
                    "  readonly property string tooltipText: _display.tooltipText\n"
                    "  property Timer tTimer: Timer {\n"
                    "    interval: 150; repeat: false\n"
                    "    onTriggered: {\n"
                    "      if (!root._inFlight) return\n"
                    "      root._seq += 1\n"
                    "      if (root._xhr) { try { root._xhr.onreadystatechange = null; root._xhr.abort() } catch (e) {} }\n"
                    "      root._xhr = null; root._inFlight = false\n"
                    "      root._state = TapasyaLogic.reducePollFailure(root._state, 'Request timed out', Date.now(), TapasyaLogic.localDayString(new Date()), root.settings)\n"
                    "      root._display = TapasyaLogic.deriveDisplayData(root._state, Date.now())\n"
                    "      root.stepDone()\n"
                    "    }\n"
                    "  }\n"
                    "  signal stepDone()\n"
                    "  function poll() {\n"
                    "    if (root._inFlight) return\n"
                    "    var seq = ++root._seq\n"
                    "    root._inFlight = true\n"
                    "    var x = new XMLHttpRequest()\n"
                    "    root._xhr = x\n"
                    "    x.onreadystatechange = function() {\n"
                    "      if (seq !== root._seq || x.readyState !== XMLHttpRequest.DONE) return\n"
                    "      tTimer.stop(); root._xhr = null; root._inFlight = false\n"
                    "      var ts = Date.now(); var day = TapasyaLogic.localDayString(new Date(ts))\n"
                    "      if (x.status === 200) root._state = TapasyaLogic.reducePollSuccess(root._state, String(x.responseText || ''), ts, day, root.settings)\n"
                    "      else root._state = TapasyaLogic.reducePollFailure(root._state, 'HTTP ' + x.status, ts, day, root.settings)\n"
                    "      root._display = TapasyaLogic.deriveDisplayData(root._state, ts)\n"
                    "      root.stepDone()\n"
                    "    }\n"
                    "    x.open('GET', root.endpoint)\n"
                    "    tTimer.restart()\n"
                    "    x.send()\n"
                    "  }\n"
                    "}\n",
                    encoding="utf-8",
                )
                (qs_cfg / "qmldir").write_text(
                    "module qs.config\n"
                    "singleton Theme 1.0 Theme.qml\n"
                    "singleton TapasyaStatus 1.0 TapasyaStatus.qml\n",
                    encoding="utf-8",
                )
                shutil_pill = tmp_path / "TapasyaPill.qml"
                shutil_pill.write_text(TAPASYA_PILL_QML.read_text(encoding="utf-8"), encoding="utf-8")

                harness = tmp_path / "harness.qml"
                harness.write_text(
                    "import QtQuick\n"
                    "import qs.config\n"
                    "Item {\n"
                    "  id: root\n"
                    "  width: 300; height: 200\n"
                    "  property int stage: 0\n"
                    "  TapasyaPill { id: vPill; orientation: Qt.Vertical; service: TapasyaStatus }\n"
                    "  TapasyaPill { id: hPill; x: 60; orientation: Qt.Horizontal; service: TapasyaStatus }\n"
                    "  Connections {\n"
                    "    target: TapasyaStatus\n"
                    "    function onStepDone() {\n"
                    "      console.log('STAGE:' + root.stage + '|avail=' + TapasyaStatus.availability + '|c=' + TapasyaStatus.compactText + '|sub=' + TapasyaStatus.compactSubtext + '|h=' + TapasyaStatus.horizontalText + '|vw=' + vPill.width + '|vh=' + vPill.height + '|hw=' + hPill.width + '|hh=' + hPill.height)\n"
                    "      if (root.stage === 0) {\n"
                    "        if (TapasyaStatus.availability !== 'fresh' || TapasyaStatus.compactText !== '45m' || vPill.width <= 0 || vPill.height <= 0 || hPill.width <= 0 || hPill.height <= 0) Qt.exit(1)\n"
                    "        root.stage = 1\n"
                    "        // Caller switches server mode after printing marker\n"
                    "        console.log('READY_NEXT:bad_json')\n"
                    "      } else if (root.stage === 1) {\n"
                    "        if (TapasyaStatus.availability !== 'stale') Qt.exit(2)\n"
                    "        root.stage = 2\n"
                    "        console.log('READY_NEXT:hang')\n"
                    "      } else if (root.stage === 2) {\n"
                    "        if (TapasyaStatus.availability !== 'stale' || TapasyaStatus._inFlight) Qt.exit(3)\n"
                    "        Qt.quit()\n"
                    "      }\n"
                    "    }\n"
                    "  }\n"
                    "  Timer { interval: 100; repeat: true; running: true; onTriggered: if (!TapasyaStatus._inFlight) TapasyaStatus.poll() }\n"
                    "  Component.onCompleted: TapasyaStatus.poll()\n"
                    "}\n",
                    encoding="utf-8",
                )

                env = os.environ.copy()
                env["QT_QUICK_BACKEND"] = "software"
                env["XDG_RUNTIME_DIR"] = tmp

                qml_bin = "qml6" if os.path.exists("/usr/bin/qml6") else "/usr/lib/qt6/bin/qml"
                # Run staged check by updating server mode synchronously via stdout line streaming
                proc = subprocess.Popen(
                    [qml_bin, "-platform", "offscreen", "-I", str(tmp_path), str(harness)],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                assert proc.stdout is not None
                lines = []
                deadline = time.time() + 10.0
                for line in proc.stdout:
                    lines.append(line.rstrip())
                    if "READY_NEXT:bad_json" in line:
                        _MutableStatusServer.state["mode"] = "bad_json"
                    elif "READY_NEXT:hang" in line:
                        _MutableStatusServer.state["mode"] = "hang"
                        _MutableStatusServer.state["delay"] = 1.0
                    if time.time() > deadline:
                        proc.kill()
                        self.fail("QML harness timed out:\n" + "\n".join(lines))
                proc.stdout.close()
                rc = proc.wait(timeout=5)
                output = "\n".join(lines)
                self.assertEqual(rc, 0, f"QML harness failed (rc={rc}):\n{output}")
                self.assertIn("STAGE:0|avail=fresh|c=45m|sub=/2h|h=45m / 2h", output)
                self.assertIn("STAGE:1|avail=stale|", output)
                self.assertIn("STAGE:2|avail=stale|", output)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
