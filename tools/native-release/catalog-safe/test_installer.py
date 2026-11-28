"""Isolated synthetic installer tests; no system services or real keys."""
import hashlib
import importlib.util
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import installer


@unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0,
                     'requires disposable Linux root fixture')
class InstallerTests(unittest.TestCase):
    def setUp(self):
        flags = {'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted', 'CATALOG_INSTALLER_SYNTHETIC': '1'}
        self.flags = patch.dict(os.environ, flags)
        self.flags.start(); self.addCleanup(self.flags.stop)
        self.temp = tempfile.TemporaryDirectory(prefix='cf-catalog-install-test-', dir='/tmp')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        os.chmod(self.root, 0o700)
        marker = self.root / '.synthetic-catalog-root'
        marker.write_bytes(installer._MARKER); os.chmod(marker, 0o600)
        for name in ('etc/3dprinta-model-catalog', 'usr/local/libexec', 'etc/systemd/system'):
            (self.root / name).mkdir(parents=True, exist_ok=True, mode=0o755)

    def path(self, index):
        directory, name, _, _ = installer._TARGETS[index]
        return self.root / directory / name

    def test_install_creates_only_fixed_files_with_expected_modes(self):
        installer.install_fixture(str(self.root))
        for index, (_, _, mode, _) in enumerate(installer._TARGETS):
            info = self.path(index).lstat()
            self.assertTrue(stat.S_ISREG(info.st_mode))
            self.assertEqual((info.st_uid, info.st_nlink, stat.S_IMODE(info.st_mode)), (0, 1, mode))
        self.assertEqual(hashlib.sha256(self.path(0).read_bytes()).hexdigest().encode(), self.path(1).read_bytes())
        with self.assertRaises(ValueError): installer.install_fixture(str(self.root))

    def test_existing_or_partial_file_blocks_before_any_write(self):
        self.path(3).write_text('existing')
        with self.assertRaises(ValueError): installer.install_fixture(str(self.root))
        self.assertEqual(self.path(3).read_text(), 'existing')
        self.assertFalse(self.path(0).exists())

    def test_installed_digest_authenticates_without_exposing_token(self):
        installer.install_fixture(str(self.root))
        source = Path(__file__).resolve().parents[3] / 'services/email-auth/content_factory_catalog_endpoint.py'
        spec = importlib.util.spec_from_file_location('fixture_endpoint', source)
        endpoint = importlib.util.module_from_spec(spec); spec.loader.exec_module(endpoint)
        token = self.path(0).read_text(encoding='ascii')
        environ = {'REQUEST_METHOD':'POST', 'PATH_INFO':endpoint.PATH, 'QUERY_STRING':'',
                   'CONTENT_LENGTH':'0', 'HTTP_HOST':'3dprinta.shop', 'HTTP_AUTHORIZATION':'Bearer ' + token}
        with patch.object(endpoint, '_HASH_PATH', str(self.path(1))), \
                patch.object(endpoint, '_PARENTS', (str(self.root), str(self.root / 'etc'), str(self.path(1).parent))):
            self.assertTrue(endpoint.authenticate(environ))
            os.chmod(self.path(1), 0o666)
            self.assertFalse(endpoint.authenticate(environ))

    @unittest.skipUnless(shutil.which('setpriv'), 'setpriv required for distinct-UID check')
    def test_other_uid_can_read_digest_but_not_token(self):
        installer.install_fixture(str(self.root))
        # Synthetic directory only: allow traversal so a different UID can
        # validate the intended 0644 digest and 0600 secret permissions.
        os.chmod(self.root, 0o755)
        command = ('from pathlib import Path\n'
                   'digest=Path(' + repr(str(self.path(1))) + ')\n'
                   'token=Path(' + repr(str(self.path(0))) + ')\n'
                   'assert len(digest.read_bytes()) == 64\n'
                   'try:\n token.read_bytes()\nexcept PermissionError:\n pass\n'
                   'else:\n raise SystemExit(1)\n')
        result = subprocess.run([shutil.which('setpriv'), '--reuid=65534', '--regid=65534', '--clear-groups',
                                 sys.executable, '-I', '-B', '-c', command], capture_output=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b'', b''))

    def test_interrupted_publish_is_not_silently_retried(self):
        publish = installer._publish
        calls = []
        def interrupted(*args):
            calls.append(1)
            if len(calls) == 2: raise OSError('synthetic interruption')
            return publish(*args)
        with patch.object(installer, '_publish', side_effect=interrupted):
            with self.assertRaises(OSError): installer.install_fixture(str(self.root))
        self.assertTrue(self.path(0).exists())
        self.assertFalse(self.path(1).exists())
        with self.assertRaises(ValueError): installer.install_fixture(str(self.root))

    def test_link_failure_leaves_staged_evidence_and_blocks_retry(self):
        with patch.object(installer.os, 'link', side_effect=OSError('synthetic link error')):
            with self.assertRaises(OSError): installer.install_fixture(str(self.root))
        self.assertFalse(self.path(0).exists())
        self.assertTrue(any(p.name.startswith(installer._STAGE) for p in self.path(0).parent.iterdir()))
        with self.assertRaises(ValueError): installer.install_fixture(str(self.root))

    def test_two_installers_cannot_create_a_mismatched_pair(self):
        command = [sys.executable, '-I', '-B', str(Path(installer.__file__).resolve()), str(self.root)]
        children = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        for child in children:
            stdout, stderr = child.communicate(timeout=10)
            self.assertEqual((stdout, stderr), (b'', b''))
        self.assertEqual(sorted(child.returncode for child in children), [0, 1])
        self.assertEqual(hashlib.sha256(self.path(0).read_bytes()).hexdigest().encode(), self.path(1).read_bytes())

    def test_symlinked_directory_or_marker_are_rejected(self):
        marker = self.root / '.synthetic-catalog-root'
        marker.unlink(); marker.symlink_to('/dev/null')
        with self.assertRaises(OSError): installer.install_fixture(str(self.root))
        marker.unlink(); marker.write_bytes(installer._MARKER); os.chmod(marker, 0o600)
        target = self.root / 'etc/3dprinta-model-catalog'
        target.rmdir(); target.symlink_to('/etc')
        with self.assertRaises(OSError): installer.install_fixture(str(self.root))

    def test_unreviewed_templates_or_foreign_root_are_refused(self):
        with patch.dict(installer._TEMPLATES, {'trigger.py': '0' * 64}):
            with self.assertRaises(ValueError): installer.install_fixture(str(self.root))
        self.assertFalse(self.path(0).exists())
        with self.assertRaises(ValueError): installer.install_fixture('/')

    def test_each_disposable_runner_flag_is_required(self):
        for name in ('GITHUB_ACTIONS', 'RUNNER_ENVIRONMENT', 'CATALOG_INSTALLER_SYNTHETIC'):
            with self.subTest(flag=name), patch.dict(os.environ, {name: ''}):
                with self.assertRaises(ValueError): installer.install_fixture(str(self.root))
        self.assertFalse(self.path(0).exists())

    def test_altered_tmpdir_does_not_change_allowed_parent(self):
        with patch.dict(os.environ, {'TMPDIR': str(self.root)}):
            installer.install_fixture(str(self.root))
        self.assertTrue(self.path(0).is_file())

    def test_cli_is_silent_and_does_not_print_token(self):
        result = subprocess.run([sys.executable, '-I', '-B', str(Path(installer.__file__).resolve()), str(self.root)],
                                capture_output=True, check=False, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertEqual((result.stdout, result.stderr), (b'', b''))
        repeat = subprocess.run([sys.executable, '-I', '-B', str(Path(installer.__file__).resolve()), str(self.root)],
                                capture_output=True, check=False, timeout=10)
        self.assertNotEqual(repeat.returncode, 0)
        self.assertEqual((repeat.stdout, repeat.stderr), (b'', b''))


if __name__ == '__main__': unittest.main()
