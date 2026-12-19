"""Exercise heartbeat replacement without importing the resident installation."""
import errno
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


class SupervisorHeartbeatTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        script = Path(__file__).resolve().parents[2] / 'scripts' / 'opspilot.py'
        with patch.dict(os.environ, OPSPILOT_HOME=home), patch.object(sys, 'path', list(sys.path)):
            module = runpy.run_path(str(script))
        self.write = module['write_state']
        self.read = module['state']
        self.package = module['package']
        self.path = Path(home) / 'status.json'
        self.write(status='degraded')

    def test_reader_contention_keeps_previous_heartbeat_until_publish(self):
        replace = os.replace
        attempts = []

        def publish(source, target):
            attempts.append(source)
            if len(attempts) == 1:
                error = PermissionError('in use')
                error.winerror = 5
                raise error
            self.assertEqual(json.loads(self.path.read_bytes())['status'], 'degraded')
            replace(source, target)

        with patch.object(os, 'replace', publish), patch.object(time, 'sleep') as pause:
            self.write(status='ready')
        pause.assert_called_once()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(json.loads(self.path.read_bytes())['status'], 'ready')
        self.assertFalse(self.path.with_suffix('.new').exists())

    def test_permanent_denial_propagates_after_bounded_wait(self):
        error = PermissionError('locked')
        error.winerror = 32
        with patch.object(os, 'replace', side_effect=error), patch.object(time, 'sleep') as pause:
            with self.assertRaises(PermissionError):
                self.write(status='ready')
        self.assertGreater(pause.call_count, 0)
        self.assertLess(sum(c.args[0] for c in pause.call_args_list), 1)
        self.assertEqual(json.loads(self.path.read_bytes())['status'], 'degraded')

    def test_unrelated_io_error_propagates_immediately(self):
        with patch.object(os, 'replace', side_effect=OSError('disk error')), patch.object(time, 'sleep') as pause:
            with self.assertRaisesRegex(OSError, 'disk error'):
                self.write(status='ready')
        pause.assert_not_called()

    def test_transient_read_failure_does_not_report_an_empty_installation(self):
        error = PermissionError('in use')
        error.winerror = 32
        with patch.object(Path, 'read_bytes', side_effect=[error, self.path.read_bytes()]), patch.object(time, 'sleep') as pause:
            self.assertEqual(self.read()['status'], 'degraded')
        pause.assert_called_once()

    def test_unreadable_status_cannot_be_interpreted_as_stopped(self):
        with patch.object(Path, 'read_bytes', side_effect=PermissionError('no access')):
            with self.assertRaises(PermissionError):
                self.read()

    def test_packaged_relay_loads_its_own_state_helper_without_the_checkout(self):
        home = self.path.parent
        self.write(status='stopped')
        binary = home / 'test-receiver'
        binary.touch()
        # This test needs only the relay and its sibling file, not a UI build.
        with patch('shutil.copytree'):
            self.package(binary)
        release = home / 'releases' / json.loads((home/'release.json').read_bytes())['active']
        subprocess.run([sys.executable, '-I', '-c',
                        "import sys; sys.path.insert(0,'.'); from sopilot_relay import save; "
                        "from pathlib import Path; save(Path('relay.json'), dict(state='ready'))"],
                       cwd=release, check=True, timeout=15)
        self.assertEqual(json.loads((release/'relay.json').read_bytes()), {'state': 'ready'})

    @unittest.skipUnless(os.name == 'nt', 'Windows CRT error mapping')
    def test_windows_read_can_report_eacces_without_winerror(self):
        error = PermissionError(errno.EACCES, 'file busy')
        with patch.object(Path, 'read_bytes', side_effect=[error, self.path.read_bytes()]), patch.object(time, 'sleep') as pause:
            self.assertEqual(self.read()['status'], 'degraded')
        pause.assert_called_once()

    @unittest.skipUnless(os.name == 'nt', 'Windows file-sharing semantics')
    def test_windows_status_reader_releases_file_on_retry(self):
        with self.path.open('rb') as reader, patch.object(time, 'sleep', side_effect=lambda _: reader.close()):
            self.write(status='ready')
        self.assertEqual(json.loads(self.path.read_bytes())['status'], 'ready')
