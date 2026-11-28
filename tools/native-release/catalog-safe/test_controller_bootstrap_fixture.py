"""Disposable GitHub-hosted Linux root fixture only."""
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if sys.platform == 'linux':
    import controller_bootstrap_fixture as candidate

@unittest.skipUnless(sys.platform == 'linux' and getattr(os, 'geteuid', lambda: -1)() == 0, 'requires disposable Linux root fixture')
class BootstrapFixtureTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted',
                                          'CATALOG_BOOTSTRAP_SYNTHETIC': '1'})
        self.env.start(); self.addCleanup(self.env.stop)
        self.temp = tempfile.TemporaryDirectory(prefix='cf-bootstrap-test-', dir='/tmp')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.write(self.root / '.synthetic-controller-root', candidate.MARKER)
        for name in ('state', 'installed', 'approved-stage'):
            (self.root / name).mkdir(mode=0o700)
        self.write(self.root / 'state/deploy.lock', b'')
        for name, old, new in zip(candidate.NAMES, candidate.OLD, candidate.NEW):
            self.write(self.root / 'installed' / name, old)
            self.write(self.root / 'approved-stage' / name, new)

    def write(self, path, data):
        path.write_bytes(data); path.chmod(0o600)

    def test_success_and_replay_refused(self):
        candidate.install_fixture(str(self.root))
        self.assertEqual([(self.root / 'installed' / n).read_bytes() for n in candidate.NAMES], list(candidate.NEW))
        self.assertIn(b'complete', (self.root / 'state' / candidate.JOURNAL).read_bytes())
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))

    def test_invalid_predecessor_source_and_pending_refused(self):
        for path in (self.root / 'installed' / candidate.NAMES[0], self.root / 'approved-stage' / candidate.NAMES[1]):
            original = path.read_bytes(); self.write(path, b'wrong')
            with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
            self.write(path, original)
        for name in ('pending.json', 'market_hold', 'restore.pending', 'catalog-installer.journal'):
            path = self.root / 'state' / name; self.write(path, b'pending')
            with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
            path.unlink()
        self.assertFalse((self.root / 'state' / candidate.JOURNAL).exists())

    def test_interruption_cannot_replay_or_claim_complete(self):
        with self.assertRaises(RuntimeError): candidate.install_fixture(str(self.root), fail_after=1)
        journal = (self.root / 'state' / candidate.JOURNAL).read_bytes()
        self.assertIn(b'intent', journal); self.assertNotIn(b'complete', journal)
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))

    def test_untrusted_source_and_guard_fail_closed(self):
        source = self.root / 'approved-stage' / candidate.NAMES[0]
        source.chmod(0o644)
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        source.chmod(0o600)
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'false'}):
            with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))
        self.assertFalse((self.root / 'state' / candidate.JOURNAL).exists())
        candidate.install_fixture(str(self.root))
        self.assertEqual([(self.root / 'installed' / name).read_bytes() for name in candidate.NAMES],
                         list(candidate.NEW))

    def check_rollback(self, after):
        with self.assertRaises(RuntimeError): candidate.install_fixture(str(self.root), fail_after=after)
        candidate.rollback_fixture(str(self.root))
        self.assertEqual([(self.root / 'installed' / name).read_bytes() for name in candidate.NAMES],
                         list(candidate.OLD))
        self.assertEqual(sorted(p.name for p in (self.root / 'installed').iterdir()), sorted(candidate.NAMES))
        self.assertIn(b'rolled_back', (self.root / 'state' / candidate.JOURNAL).read_bytes())
        with self.assertRaises(ValueError): candidate.rollback_fixture(str(self.root))
        with self.assertRaises(ValueError): candidate.install_fixture(str(self.root))

    def test_rollback_after_first_replace(self): self.check_rollback(1)
    def test_rollback_after_second_replace(self): self.check_rollback(2)
    def test_rollback_after_third_replace(self): self.check_rollback(3)

    def test_interrupted_rollback_can_finish(self):
        with self.assertRaises(RuntimeError): candidate.install_fixture(str(self.root), fail_after=3)
        with self.assertRaises(RuntimeError): candidate.rollback_fixture(str(self.root), fail_after=1)
        candidate.rollback_fixture(str(self.root))
        self.assertEqual([(self.root / 'installed' / name).read_bytes() for name in candidate.NAMES],
                         list(candidate.OLD))

    def test_unknown_file_or_journal_prevents_rollback(self):
        with self.assertRaises(RuntimeError): candidate.install_fixture(str(self.root), fail_after=2)
        path = self.root / 'installed' / candidate.NAMES[2]
        self.write(path, b'unexpected')
        with self.assertRaises(ValueError): candidate.rollback_fixture(str(self.root))
        self.assertEqual((self.root / 'installed' / candidate.NAMES[0]).read_bytes(), candidate.NEW[0])
        self.write(path, candidate.OLD[2])
        self.write(self.root / 'state' / candidate.JOURNAL, b'partial')
        with self.assertRaises(ValueError): candidate.rollback_fixture(str(self.root))
        self.assertEqual((self.root / 'installed' / candidate.NAMES[0]).read_bytes(), candidate.NEW[0])

