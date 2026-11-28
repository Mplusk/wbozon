"""Optional destructive-to-fixture systemd test, only on disposable CI VMs."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

import release_host
_backup_modules = str(Path(__file__).resolve().parents[1] / 'yandex-backup')
sys.path.insert(0, _backup_modules)
try:
    import restore_controller
finally:
    sys.path.remove(_backup_modules)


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
        # The installed predecessor exposes these same methods but has no
        # portal_quiescent method. Exercise the compatibility path using real
        # systemd and the predecessor's unmodified stop/props/settled behavior.
        class PreviousHost:
            stop = release_host.Host.stop
            props = release_host.Host.props
            settled = release_host.Host.settled
        previous = PreviousHost()
        previous.unit = unit
        unit_path = Path('/run/systemd/system') / unit
        description = 'synthetic-restore-fixture-' + unit
        try:
            marker, program = root / 'starts', root / 'fail.py'
            program.write_text('from pathlib import Path\np=Path(' + repr(str(marker)) + ')\n'
                               'with p.open("a") as f: f.write("x")\nraise SystemExit(1)\n')
            unit_text = ('[Unit]\nDescription=' + description + '\n[Service]\nType=exec\n'
                         'Restart=on-failure\nRestartSec=10s\nKillMode=mixed\n'
                         'ExecStart=/usr/bin/python3 ' + str(program) + '\n')
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = os.open(unit_path, flags, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream: stream.write(unit_text)
            subprocess.run(['/usr/bin/systemctl', 'daemon-reload'], check=True)
            def systemctl(*args):
                return subprocess.run(['/usr/bin/systemctl', *args, unit], check=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout
            try:
                if systemctl('show', '--property=Description', '--value').strip() != description:
                    raise RuntimeError('synthetic unit identity mismatch')
                started = True
                systemctl('start')
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    state = systemctl('show', '--property=SubState', '--value').strip()
                    if marker.exists() and state in ('auto-restart', 'auto-restart-queued'):
                        break
                    time.sleep(.1)
                else:
                    self.fail('synthetic service did not enter pending auto-restart')
                with self.assertRaises(release_host.ReleaseError):
                    restore_controller._portal_quiescent(previous)
                host.stop()
                host.portal_quiescent()
                restore_controller._portal_quiescent(previous)
                time.sleep(12)
                host.portal_quiescent()
                restore_controller._portal_quiescent(previous)
                self.assertEqual(marker.read_text(), 'x', 'pending restart was not cancelled')
            finally:
                if started:
                    # Fail closed: keep program/state if systemd did not stop.
                    if systemctl('show', '--property=Description', '--value').strip() != description:
                        raise RuntimeError('synthetic unit identity changed')
                    host.stop()
                    host.portal_quiescent()
                    info = unit_path.lstat()
                    if (not unit_path.is_file() or unit_path.is_symlink() or info.st_uid != 0
                            or info.st_nlink != 1 or unit_path.read_text(encoding='utf-8') != unit_text):
                        raise RuntimeError('synthetic unit file changed')
                    unit_path.unlink()
                    subprocess.run(['/usr/bin/systemctl', 'daemon-reload'], check=True)
                    safe_to_cleanup = True
        finally:
            if safe_to_cleanup:
                # The unique directory only contains files created above.
                for name in ('starts', 'fail.py'):
                    (root / name).unlink(missing_ok=True)
                root.rmdir()


if __name__ == '__main__':
    unittest.main()
