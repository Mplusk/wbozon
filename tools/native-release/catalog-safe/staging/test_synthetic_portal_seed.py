"""Synthetic, isolated seed failure tests; never inspect or modify real vaults."""
import json
import hashlib
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import synthetic_portal_seed as seed


@unittest.skipUnless(os.name == 'posix', 'requires POSIX ownership and private mode checks')
class SeedTests(unittest.TestCase):
    def setUp(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self.AESGCM = AESGCM
        self.temp = tempfile.TemporaryDirectory(prefix='synthetic-portal-seed-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault_path = self.root / 'vault.sqlite'
        self.marker = self.root / 'marker'
        self.patches = [patch.object(seed, 'VAULT', str(self.vault_path)),
                        patch.object(seed, 'MARKER', str(self.marker)),
                        patch.object(seed, '_environment'),
                        patch.object(seed, '_marker_digest', return_value=b'0' * 64),
                        patch.object(sys, 'argv', ['synthetic_portal_seed.py'])]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        fake = types.ModuleType('portal')
        key = b'k' * 32
        fake.secret_file = lambda _name, binary=False: key if binary else 'synthetic'
        class Vault:
            def __init__(self, path, secret):
                self.path, self.aead = path, AESGCM(secret)
                with sqlite3.connect(path) as db:
                    db.execute('CREATE TABLE IF NOT EXISTS vault(provider TEXT PRIMARY KEY, blob BLOB NOT NULL)')
            def save(self, slot, value):
                nonce = os.urandom(12)
                blob = nonce + self.aead.encrypt(nonce, json.dumps(value).encode(), slot.encode())
                with sqlite3.connect(self.path) as db:
                    db.execute('INSERT OR REPLACE INTO vault VALUES (?,?)', (slot, blob))
        fake.Vault = Vault
        self.fake_portal = fake
        modules = patch.dict(sys.modules, {'portal': fake})
        modules.start(); self.addCleanup(modules.stop)

    def test_unmarked_existing_vault_is_never_opened_or_modified(self):
        self.vault_path.write_bytes(b'unrelated synthetic vault')
        with self.assertRaises(FileExistsError): seed.seed()
        self.assertEqual(self.vault_path.read_bytes(), b'unrelated synthetic vault')
        self.assertFalse(self.marker.exists())

    def test_seed_then_restart_checks_synthetic_keys(self):
        seed.seed()
        before = self.vault_path.read_bytes()
        seed.seed()
        self.assertEqual(self.vault_path.read_bytes(), before)
        self.assertEqual(self.marker.stat().st_mode & 0o777, 0o600)

    def test_mismatched_marker_refuses_existing_vault(self):
        seed.seed()
        before = self.vault_path.read_bytes()
        self.marker.write_bytes(b'1' * 64)
        with self.assertRaises(RuntimeError): seed.seed()
        self.assertEqual(self.vault_path.read_bytes(), before)

    def test_partial_seed_is_never_silently_reinitialized(self):
        with patch.object(self.fake_portal, 'Vault', side_effect=RuntimeError('synthetic failure')):
            with self.assertRaises(RuntimeError): seed.seed()
        self.assertTrue(self.vault_path.exists())
        self.assertFalse(self.marker.exists())
        with self.assertRaises(FileExistsError): seed.seed()

    def test_existing_nonfixture_credential_is_rejected(self):
        seed.seed()
        vault = self.fake_portal.Vault(str(self.vault_path), b'k' * 32)
        vault.save('content_factory_catalog_openai', {'api_key': 'not-a-fixture-key'})
        with self.assertRaises(RuntimeError): seed.verify_existing()

    def test_session_is_fixture_guarded_short_lived_and_never_stores_token(self):
        seed.seed()
        auth = self.root / 'auth.sqlite'
        with sqlite3.connect(auth) as db:
            db.execute('CREATE TABLE sessions(hash TEXT PRIMARY KEY, expires REAL, csrf TEXT)')
        os.chmod(auth, 0o600)
        credential = self.root / 'fixture-session'
        credential.write_bytes(b'z' * 43); os.chmod(credential, 0o600)
        fake_login = types.SimpleNamespace(db='/var/lib/3dprinta-portal/auth.sqlite',
            digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
            clock=lambda: 1000, connect=lambda: sqlite3.connect(auth))
        original_lstat = os.lstat
        def lstat(path):
            return original_lstat(auth if path == fake_login.db else path)
        with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': str(self.root)}), \
                patch.object(seed.os, 'lstat', side_effect=lstat):
            seed.seed_session(fake_login)
        with sqlite3.connect(auth) as db:
            rows = db.execute('SELECT hash,expires,csrf FROM sessions').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], hashlib.sha256(b'z' * 43).hexdigest())
        self.assertEqual(rows[0][1], 1300)
        self.assertEqual(len(rows[0][2]), 32)
        self.assertNotIn(b'z' * 43, auth.read_bytes())

    def test_session_rejects_nonfixture_database(self):
        seed.seed()
        fake_login = types.SimpleNamespace(db=str(self.root / 'other.sqlite'))
        with self.assertRaises(RuntimeError): seed.seed_session(fake_login)
        self.assertFalse((self.root / 'other.sqlite').exists())


if __name__ == '__main__':
    unittest.main()
