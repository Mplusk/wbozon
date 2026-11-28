"""Root-only synthetic tests; never exercise real production destinations."""
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

import production_installer as candidate
import release_gate
import controller_source_gate
import activation_file_gate


@unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0,
                     'requires disposable Linux root fixture')
class ProductionInstallerTests(unittest.TestCase):
    def setUp(self):
        self.flags = patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted',
                                            'CATALOG_INSTALLER_SYNTHETIC': '1'})
        self.flags.start(); self.addCleanup(self.flags.stop)
        self.temp = tempfile.TemporaryDirectory(prefix='cf-catalog-prod-test-', dir='/tmp')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); os.chmod(self.root, 0o700)
        marker = self.root / '.synthetic-catalog-root'
        marker.write_bytes(candidate._MARKER); os.chmod(marker, 0o600)
        for directory in ('var/lib/3dprinta-native-deployer', 'etc/systemd/system',
                          'run/systemd/system', 'usr/lib/systemd/system', 'usr/local/libexec',
                          'etc/3dprinta-portal', 'opt/3dprinta-portal'):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        self.state = self.root / 'var/lib/3dprinta-native-deployer'; os.chmod(self.state, 0o700)
        self.lock = self.state / 'deploy.lock'; self.lock.touch(mode=0o600); os.chmod(self.lock, 0o600)
        (self.root / 'lib').symlink_to('usr/lib')
        self.unrelated = self.root / 'etc/3dprinta-portal/existing'
        self.unrelated.write_bytes(b'unrelated synthetic data')

    def target(self, index):
        directory, name, _, _ = candidate._OUTPUTS[index]
        return self.root / directory / name

    def verify_artifacts(self, installer_sha256=None):
        if installer_sha256 is None:
            installer_sha256 = hashlib.sha256(Path(candidate.__file__).read_bytes().replace(b'\r\n', b'\n')).hexdigest()
        root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return activation_file_gate.verify(root_fd, owner=0, installer_sha256=installer_sha256)
        finally:
            os.close(root_fd)

    def test_fixed_artifacts_and_metadata_only_journal(self):
        candidate.install_fixture(str(self.root))
        self.assertIsNone(self.verify_artifacts())
        for index, (_, _, mode, _) in enumerate(candidate._OUTPUTS):
            info = self.target(index).lstat()
            self.assertTrue(stat.S_ISREG(info.st_mode))
            self.assertEqual((info.st_uid, info.st_nlink, stat.S_IMODE(info.st_mode)), (0, 1, mode))
        token = self.target(0).read_bytes()
        self.assertTrue(hashlib.sha256(token).hexdigest().encode() == self.target(1).read_bytes(), 'digest mismatch')
        records = (self.state / candidate._JOURNAL).read_bytes()
        self.assertFalse(token in records, 'journal contains the token')
        self.assertFalse(self.target(1).read_bytes() in records, 'journal contains the token digest')
        self.assertEqual([json.loads(line)['event'] for line in records.splitlines()], ['started', 'complete'])
        self.assertEqual(self.unrelated.read_bytes(), b'unrelated synthetic data')
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))

    def test_artifact_verification_refuses_unreviewed_installer(self):
        candidate.install_fixture(str(self.root))
        with self.assertRaises(ValueError): self.verify_artifacts('0' * 64)
        self.assertEqual(self.unrelated.read_bytes(), b'unrelated synthetic data')

    def test_artifact_verification_refuses_changed_digest(self):
        candidate.install_fixture(str(self.root))
        self.target(1).write_bytes(b'0' * 64)
        with self.assertRaises(ValueError): self.verify_artifacts()
        self.assertEqual(self.unrelated.read_bytes(), b'unrelated synthetic data')

    def test_artifact_verification_refuses_changed_template(self):
        candidate.install_fixture(str(self.root))
        self.target(4).write_bytes(b'altered synthetic timer\n')
        with self.assertRaises(ValueError): self.verify_artifacts()
        self.assertEqual(self.unrelated.read_bytes(), b'unrelated synthetic data')

    def test_artifact_verification_refuses_wrong_mode_or_symlink(self):
        candidate.install_fixture(str(self.root))
        os.chmod(self.target(0), 0o644)
        with self.assertRaises(ValueError): self.verify_artifacts()
        os.chmod(self.target(0), 0o600)
        self.target(4).unlink()
        self.target(4).symlink_to(self.target(3))
        with self.assertRaises(OSError): self.verify_artifacts()
        self.assertEqual(self.unrelated.read_bytes(), b'unrelated synthetic data')

    def test_pending_or_existing_target_aborts_without_journal(self):
        (self.state / 'pending.json').write_text('{}')
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        self.assertFalse((self.state / candidate._JOURNAL).exists())
        (self.state / 'pending.json').unlink()
        existing = self.target(3); existing.write_text('synthetic preexisting')
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        self.assertEqual(existing.read_text(), 'synthetic preexisting')
        self.assertFalse((self.state / candidate._JOURNAL).exists())

    def test_release_preflight_fails_before_writes_under_the_same_held_lock(self):
        called = []
        def refuse(lock_fd):
            release_gate.check_lock(lock_fd, self.lock)
            called.append(True)
            raise ValueError('synthetic release mismatch')
        with self.assertRaises(ValueError):
            candidate.install_fixture(str(self.root), release_preflight=refuse)
        self.assertEqual(called, [True])
        self.assertFalse((self.state / candidate._JOURNAL).exists())
        self.assertFalse(self.target(0).exists())
        self.assertEqual(self.unrelated.read_bytes(), b'unrelated synthetic data')

    def test_controller_source_mismatch_stops_before_writes(self):
        source = self.root / 'synthetic-controller'
        source.mkdir(mode=0o700)
        (source / 'cd.py').write_text('value = 1\n')
        os.chmod(source / 'cd.py', 0o600)
        def check(_lock_fd):
            controller_source_gate.read_sources(source, {'cd.py': 'a' * 64}, owner=0)
        with self.assertRaises(ValueError):
            candidate.install_fixture(str(self.root), release_preflight=check)
        self.assertFalse((self.state / candidate._JOURNAL).exists())
        self.assertFalse(self.target(0).exists())

    def test_market_hold_blocks_before_journal(self):
        hold = self.root / 'opt/3dprinta-portal/.market-cutover-pending'
        hold.write_text('synthetic hold')
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        self.assertFalse((self.state / candidate._JOURNAL).exists())
        self.assertEqual(hold.read_text(), 'synthetic hold')

    def test_vendor_or_enabled_timer_blocks_installation(self):
        vendor = self.root / 'usr/lib/systemd/system' / candidate._OUTPUTS[4][1]
        vendor.write_text('preexisting')
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        vendor.unlink()
        wants = self.root / 'etc/systemd/system/timers.target.wants'; wants.mkdir()
        (wants / candidate._OUTPUTS[4][1]).symlink_to('/missing')
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        self.assertFalse((self.state / candidate._JOURNAL).exists())

    def test_all_unit_search_paths_and_dropins_fail_closed(self):
        targets = (
            ('etc/systemd/system.control', candidate._UNIT_NAMES[0]),
            ('run/systemd/system.control', candidate._UNIT_NAMES[1]),
            ('run/systemd/transient', candidate._UNIT_NAMES[2]),
            ('etc/systemd/system.attached', candidate._UNIT_NAMES[0]),
            ('run/systemd/system.attached', candidate._UNIT_NAMES[1]),
            ('run/systemd/generator.early', candidate._UNIT_NAMES[3]),
            ('run/systemd/generator', candidate._UNIT_NAMES[0] + '.d'),
            ('run/systemd/generator.late', candidate._UNIT_NAMES[1] + '.d'),
            ('usr/local/lib/systemd/system', candidate._UNIT_NAMES[2] + '.d'),
            ('usr/lib/systemd/system', candidate._UNIT_NAMES[3] + '.d'),
            ('etc/systemd/system', '3dprinta-model-.service.d'),
            ('run/systemd/system', '3dprinta-.timer.d'),
            ('etc/systemd/system', 'service.d'),
            ('run/systemd/system', 'timer.d'),
        )
        for directory, name in targets:
            with self.subTest(directory=directory, name=name):
                folder = self.root / directory
                folder.mkdir(parents=True, exist_ok=True)
                conflict = folder / name
                conflict.symlink_to('/synthetic-missing-target')
                try:
                    with self.assertRaises((ValueError, OSError)):
                        candidate.install_fixture(str(self.root))
                    self.assertFalse((self.state / candidate._JOURNAL).exists())
                finally:
                    conflict.unlink()

    def test_legacy_enablement_in_generator_blocks(self):
        wants = self.root / 'run/systemd/generator/multi-user.target.wants'
        wants.mkdir(parents=True)
        (wants / candidate._UNIT_NAMES[2]).symlink_to('/synthetic-missing-target')
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        self.assertFalse((self.state / candidate._JOURNAL).exists())

    def test_alias_symlinks_to_new_or_legacy_unit_block_preflight(self):
        wants = self.root / 'etc/systemd/system/timers.target.wants'
        wants.mkdir(parents=True)
        link = wants / 'arbitrary-alias.timer'
        for target in ('../' + candidate._UNIT_NAMES[1],
                       '/usr/lib/systemd/system/' + candidate._UNIT_NAMES[3]):
            with self.subTest(target=target):
                link.symlink_to(target)
                with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
                self.assertFalse((self.state / candidate._JOURNAL).exists())
                link.unlink()

    def test_symlink_alias_chain_to_unit_and_loop_fail_closed(self):
        systemd = self.root / 'etc/systemd/system'
        wants = systemd / 'timers.target.wants'; wants.mkdir(parents=True)
        link = wants / 'other.timer'
        alias = systemd / 'renamed.timer'
        alias.symlink_to(candidate._UNIT_NAMES[1])
        link.symlink_to('../renamed.timer')
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        alias.unlink(); alias.symlink_to('renamed.timer')
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        self.assertFalse((self.state / candidate._JOURNAL).exists())

    def test_top_level_alias_chain_to_unit_blocks_preflight(self):
        systemd = self.root / 'etc/systemd/system'
        alias = systemd / 'renamed.timer'
        alias.symlink_to(candidate._UNIT_NAMES[1])
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        alias.unlink()
        alias.symlink_to('middle.timer')
        (systemd / 'middle.timer').symlink_to(candidate._UNIT_NAMES[3])
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        self.assertFalse((self.state / candidate._JOURNAL).exists())

    def test_interruption_leaves_journal_and_blocks_replay(self):
        publish = candidate._publish; calls = []
        def fail_second(*args):
            calls.append(1)
            if len(calls) == 2: raise OSError('synthetic interruption')
            return publish(*args)
        with patch.object(candidate, '_publish', side_effect=fail_second):
            with self.assertRaises(OSError): candidate.install_fixture(str(self.root))
        journal = (self.state / candidate._JOURNAL).read_bytes()
        self.assertEqual([json.loads(line)['event'] for line in journal.splitlines()], ['started'])
        self.assertTrue(self.target(0).exists()); self.assertFalse(self.target(1).exists())
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        with self.assertRaises(ValueError): self.verify_artifacts()
        token_identity = self.target(0).stat().st_ino
        candidate.install_fixture(str(self.root), resume=True)
        self.assertIsNone(self.verify_artifacts())
        self.assertEqual(token_identity, self.target(0).stat().st_ino)
        candidate.install_fixture(str(self.root), resume=True)
        self.assertEqual(token_identity, self.target(0).stat().st_ino)

    def test_busy_deploy_lock_never_creates_journal(self):
        import fcntl
        with self.lock.open('r+b') as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError): candidate.install_fixture(str(self.root))
        self.assertFalse((self.state / candidate._JOURNAL).exists())

    def test_lock_path_replacement_after_flock_is_refused(self):
        import fcntl
        real_flock = fcntl.flock
        def replaced(fd, operation):
            result = real_flock(fd, operation)
            self.lock.rename(self.state / 'old-lock')
            self.lock.touch(mode=0o600); os.chmod(self.lock, 0o600)
            return result
        with patch.object(fcntl, 'flock', side_effect=replaced):
            with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        self.assertFalse((self.state / candidate._JOURNAL).exists())

    def test_bad_flags_and_unmarked_or_non_tmp_roots_refused(self):
        for flag in ('GITHUB_ACTIONS', 'RUNNER_ENVIRONMENT', 'CATALOG_INSTALLER_SYNTHETIC'):
            with self.subTest(flag=flag), patch.dict(os.environ, {flag: ''}):
                with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        (self.root / '.synthetic-catalog-root').unlink()
        with self.assertRaises(OSError): candidate.install_fixture(str(self.root))
        with self.assertRaises(ValueError): candidate.install_fixture('/')

    def test_no_argument_cli_cannot_install(self):
        result = subprocess.run([sys.executable, '-I', '-B', str(Path(candidate.__file__).resolve())],
                                capture_output=True, timeout=10, check=False)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (2, b'', b''))

    def test_production_entry_requires_explicit_release_identity(self):
        with self.assertRaises(ValueError): candidate.install_production()
        with self.assertRaises(ValueError): candidate._production_preflight(-1)

    def test_activation_recovers_unknown_command_result_without_repeating(self):
        candidate.install_fixture(str(self.root))
        states = [('disabled', 'inactive', 'dead'), ('enabled', 'inactive', 'dead'),
                  ('enabled', 'active', 'waiting')]
        observed = 0
        commands = []
        fd = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        def change(action):
            nonlocal observed
            observed += 1
            commands.append(action)
            raise TimeoutError('unknown completion')
        def activate(release='synthetic-release'):
            candidate._activate(fd, release, self.verify_artifacts,
                                lambda *, reconcile: states[observed], change)
        with self.assertRaises(TimeoutError): activate()
        with self.assertRaises(ValueError): activate('other-release')
        with self.assertRaises(TimeoutError): activate()
        activate()
        activate()
        self.assertEqual(commands, ['enable', 'start'])
        observed = 0
        with self.assertRaises(ValueError): activate()
        self.assertEqual(commands, ['enable', 'start'])

    def test_pinned_helpers_load_and_wrong_pin_is_refused(self):
        for name in candidate._HELPER_PINS:
            self.assertIsNotNone(candidate._load_helper(name))
        with patch.dict(candidate._HELPER_PINS, {'release_gate.py': '0' * 64}):
            with self.assertRaises(ValueError): candidate._load_helper('release_gate.py')

    def test_production_preflight_connects_verified_building_blocks(self):
        calls = []
        cd = SimpleNamespace(CONFIG='/synthetic-config', Transaction=lambda host: ('txn', host),
                             market_inventory=lambda _: 'synthetic')
        host_module = SimpleNamespace(Host=lambda _config: 'synthetic-host')
        source = SimpleNamespace(PINS={'synthetic': 'pin'},
                                 read_sources=lambda directory, pins, owner: ('sources', owner),
                                 load_verified=lambda sources, order, directory: {'cd': cd, 'release_host': host_module})
        release = SimpleNamespace(verify=lambda *args, **kwargs: calls.append(('release', args, kwargs)))
        units = SimpleNamespace(absent=lambda *args: calls.append(('units', args)),
                                systemd_read=lambda *_args: None, systemd_jobs=lambda *_args: None)
        helpers = {'controller_source_gate.py': source, 'release_gate.py': release, 'systemd_gate.py': units}
        with patch.object(candidate, '_load_helper', side_effect=lambda name: helpers[name]), \
                patch.object(candidate, '_trusted_directory'):
            candidate._production_preflight(17, 'a' * 40)
        self.assertEqual([entry[0] for entry in calls], ['release', 'units'])
        self.assertEqual(calls[0][2]['lock_fd'], 17)
        self.assertEqual(calls[0][2]['expected_commit'], 'a' * 40)


if __name__ == '__main__': unittest.main()
