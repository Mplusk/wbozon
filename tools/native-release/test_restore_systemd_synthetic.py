"""Optional destructive-to-fixture systemd test, only on disposable CI VMs."""
import os
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path

import release_host


@unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0
                     and os.environ.get('GITHUB_ACTIONS') == 'true'
                     and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
                     and os.environ.get('RUN_SYNTHETIC_SYSTEMD_TESTS') == '1',
                     'requires an explicitly enabled disposable GitHub-hosted Linux VM')
class SyntheticSystemdRestoreTests(unittest.TestCase):
    def test_stop_cancels_pending_restart_and_empties_portal_group(self):
        unit = 'cf-restore-test-' + uuid.uuid4().hex + '.service'
        root = Path(tempfile.mkdtemp(prefix='cf-restore-test-'))
        started = False
        safe_to_cleanup = False
        host = release_host.Host.__new__(release_host.Host)
        host.unit = unit
        try:
            marker, program = root / 'starts', root / 'fail.py'
            program.write_text('from pathlib import Path\np=Path(' + repr(str(marker)) + ')\n'
                               'with p.open("a") as f: f.write("x")\nraise SystemExit(1)\n')
            def systemctl(*args):
                return subprocess.run(['/usr/bin/systemctl', *args, unit], check=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout
            try:
                subprocess.run(['/usr/bin/systemd-run', '--quiet', '--unit=' + unit,
                                '--property=Type=exec', '--property=Restart=on-failure',
                                '--property=RestartSec=10s', '--property=KillMode=mixed',
                                '/usr/bin/python3', str(program)], check=True)
                started = True
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    state = systemctl('show', '--property=SubState', '--value').strip()
                    if marker.exists() and state in ('auto-restart', 'auto-restart-queued'):
                        break
                    time.sleep(.1)
                else:
                    self.fail('synthetic service did not enter pending auto-restart')
                host.stop()
                host.portal_quiescent()
                time.sleep(12)
                host.portal_quiescent()
                self.assertEqual(marker.read_text(), 'x', 'pending restart was not cancelled')
            finally:
                if started:
                    # Fail closed: keep program/state if systemd did not stop.
                    host.stop()
                    host.portal_quiescent()
                    subprocess.run(['/usr/bin/systemctl', 'reset-failed', unit], check=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    safe_to_cleanup = True
        finally:
            if safe_to_cleanup:
                # The unique directory only contains files created above.
                for name in ('starts', 'fail.py'):
                    (root / name).unlink(missing_ok=True)
                root.rmdir()


if __name__ == '__main__':
    unittest.main()
