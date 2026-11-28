"""Synthetic source pin tests; no privileged controller code is executed."""
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest

import controller_source_gate as gate


@unittest.skipUnless(sys.platform == 'linux', 'Linux O_NOFOLLOW fixture required')
class ControllerSourceGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        self.path = self.root / 'cd.py'
        self.raw = b'value = 1\n'
        self.path.write_bytes(self.raw)
        os.chmod(self.path, 0o600)
        self.pins = {'cd.py': hashlib.sha256(self.raw).hexdigest()}

    def read(self): return gate.read_sources(self.root, self.pins, owner=os.geteuid())

    def test_exact_and_crlf_normalized_source(self):
        self.assertEqual(self.read(), {'cd.py': self.raw})
        self.path.write_bytes(self.raw.replace(b'\n', b'\r\n'))
        self.assertEqual(self.read(), {'cd.py': self.raw})

    def test_changed_source_or_permissions_refused(self):
        self.path.write_bytes(b'value = 2\n')
        with self.assertRaises(ValueError): self.read()
        self.path.write_bytes(self.raw)
        os.chmod(self.path, 0o666)
        with self.assertRaises(ValueError): self.read()

    def test_symlink_and_multiple_links_refused(self):
        alias = self.root / 'alias.py'
        os.link(self.path, alias)
        with self.assertRaises(ValueError): self.read()
        alias.unlink()
        self.path.unlink()
        self.path.symlink_to(self.root / 'missing')
        with self.assertRaises(OSError): self.read()

    def test_invalid_name_digest_or_syntax_refused(self):
        with self.assertRaises(ValueError): gate.read_sources(self.root, {'../cd.py': 'a' * 64}, owner=os.geteuid())
        with self.assertRaises(ValueError): gate.read_sources(self.root, {'cd.py': 'bad'}, owner=os.geteuid())
        invalid = b'def invalid(:\n'
        self.path.write_bytes(invalid)
        self.pins['cd.py'] = hashlib.sha256(invalid).hexdigest()
        with self.assertRaises(SyntaxError): self.read()


if __name__ == '__main__': unittest.main()
