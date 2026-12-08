"""Opt-in timing storage is bounded, private and failure-isolated."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/gps-startup-timing.py'

class TimingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.env = dict(os.environ, HOME=str(self.base), XDG_CACHE_HOME=str(self.base/'cache'), PYTHONDONTWRITEBYTECODE='1')
        self.env.pop('GPS_STARTUP_TRACE', None)
        self.path = self.base/'cache/gps/startup-timing.jsonl'

    def emit(self, event, env=None):
        return subprocess.run(['python3', str(SCRIPT), event], env=env or self.env, capture_output=True)

    def test_disabled_by_default(self):
        self.assertEqual(self.emit('startup_entry').returncode, 0)
        self.assertFalse(self.path.exists())

    def test_opt_in_safe_schema_and_permissions(self):
        self.env.update(GPS_STARTUP_TRACE='1', GPS_STARTUP_RUN_ID='42', XDG_SESSION_ID='7')
        self.assertEqual(self.emit('startup_entry').returncode, 0)
        event = json.loads(self.path.read_text())
        self.assertEqual(event['event'], 'startup_entry')
        self.assertIsInstance(event['monotonic_ns'], int)
        self.assertEqual(event['run_id'], '42')
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('HOME', event)

    def test_size_cap_and_invalid_event(self):
        self.env['GPS_STARTUP_TRACE'] = '1'
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b'x' * (256*1024))
        self.emit('startup_entry')
        self.assertEqual(self.path.stat().st_size, 256*1024)
        self.emit('secret')
        self.assertEqual(self.path.stat().st_size, 256*1024)

    def test_symlink_refused_and_failure_is_silent(self):
        self.env['GPS_STARTUP_TRACE'] = '1'
        self.path.parent.mkdir(parents=True)
        target = self.base/'target'; target.write_text('unchanged')
        self.path.symlink_to(target)
        self.assertEqual(self.emit('startup_entry').returncode, 0)
        self.assertEqual(target.read_text(), 'unchanged')

if __name__ == '__main__': unittest.main()
