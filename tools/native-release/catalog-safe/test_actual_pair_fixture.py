"""Exact controller byte-pair tests on a disposable synthetic filesystem."""
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import actual_pair_fixture as fixture


@unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0,
                     'requires disposable Linux root fixture')
class ExactControllerPairTests(unittest.TestCase):
    def setUp(self):
        self.flags = patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted',
                                            'CF_ACTUAL_PAIR_SYNTHETIC': '1'})
        self.flags.start(); self.addCleanup(self.flags.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix='cf-actual-pair-', dir='/tmp')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        for name in ('state', 'installed', 'old', 'new'):
            (self.root / name).mkdir(mode=0o700)
        self.put(self.root / '.synthetic-root', fixture.MARKER)
        self.put(self.root / 'closed', b'closed\n')
        self.put(self.root / 'state' / 'deploy.lock', b'')
        source = Path('/var/lib/cf-actual-pair-source')
        for index, name in enumerate(fixture.NAMES):
            old = (source / ('old-' + name)).read_bytes().replace(b'\n', b'\r\n')
            new = (source / ('new-' + name)).read_bytes()
            self.assertEqual(hashlib.sha256(old).hexdigest(), fixture.OLD_HASH[index])
            self.assertEqual(hashlib.sha256(new).hexdigest(), fixture.NEW_HASH[index])
            self.put(self.root / 'old' / name, old)
            self.put(self.root / 'new' / name, new)
            self.put(self.root / 'installed' / name, old)

    def put(self, path, data):
        path.write_bytes(data)
        os.chmod(path, 0o600)

    def check_interrupted(self, boundary):
        with self.assertRaises(RuntimeError): fixture.transition(str(self.root), fail_after=boundary)
        expected = ((fixture.NEW_HASH[0], fixture.OLD_HASH[1]) if boundary == 1 else fixture.NEW_HASH)
        self.assertEqual(fixture._state(self.root), expected)
        with self.assertRaises(RuntimeError): fixture.rollback(str(self.root), fail_after=1)
        intermediate = fixture.OLD_HASH if boundary == 1 else (fixture.NEW_HASH[0], fixture.OLD_HASH[1])
        self.assertEqual(fixture._state(self.root), intermediate)
        fixture.rollback(str(self.root))
        self.assertEqual(fixture._state(self.root), fixture.OLD_HASH)
        self.assertEqual((self.root / 'state' / 'rolled-back').read_bytes(), b'rolled-back\n')

    def test_restore_file_interrupted_and_recovered(self): self.check_interrupted(1)
    def test_cd_file_interrupted_and_recovered(self): self.check_interrupted(2)

    def test_success_cannot_be_misreported_as_interrupted(self):
        fixture.transition(str(self.root))
        self.assertEqual(fixture._state(self.root), fixture.NEW_HASH)
        with self.assertRaises(ValueError): fixture.rollback(str(self.root))

    def test_unrecognized_pair_and_open_marker_fail_before_writes(self):
        self.put(self.root / 'installed' / 'cd.py', (self.root / 'new' / 'cd.py').read_bytes())
        with self.assertRaises(ValueError): fixture.transition(str(self.root))
        self.assertFalse((self.root / 'state' / 'transition.json').exists())
        self.put(self.root / 'installed' / 'cd.py', (self.root / 'old' / 'cd.py').read_bytes())
        (self.root / 'closed').unlink()
        with self.assertRaises((OSError, ValueError)): fixture.transition(str(self.root))
        self.assertFalse((self.root / 'state' / 'transition.json').exists())


if __name__ == '__main__': unittest.main()
