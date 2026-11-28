import os
import sqlite3
import threading
import unittest
import uuid
from contextlib import closing
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from content_factory_catalog_atomic import AtomicCatalog


class FakeVault:
    def __init__(self, path):
        self.path = path
        self.aead = AESGCM.generate_key(bit_length=256)
        self.aead = AESGCM(self.aead)
        with closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE vault(provider TEXT PRIMARY KEY, blob BLOB NOT NULL)'); db.commit()

    def save(self, provider, key):
        import json
        nonce = os.urandom(12)
        blob = nonce + self.aead.encrypt(nonce, json.dumps({'api_key': key}).encode(), provider.encode())
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('INSERT OR REPLACE INTO vault VALUES (?,?)', (provider, blob)); db.commit()


class AtomicTests(unittest.TestCase):
    def setUp(self):
        self.directory = os.path.join(os.getcwd(), 'atomic-catalog-test-' + uuid.uuid4().hex)
        os.mkdir(self.directory)
        self.addCleanup(self.cleanup)
        self.path = os.path.join(self.directory, 'vault.sqlite')
        self.vault = FakeVault(self.path)
        self.slot = 'content_factory_catalog_openai'
        self.key = 'synthetic-secret-value'
        self.vault.save(self.slot, self.key)
        self.active = 'a' * 32
        self.now = 1000
        self.service = self.make_service('a' * 32)

    def cleanup(self):
        for suffix in ('', '-wal', '-shm', '-journal'):
            try: os.unlink(self.path + suffix)
            except FileNotFoundError: pass
        os.rmdir(self.directory)

    def make_service(self, epoch):
        return AtomicCatalog(self.vault, epoch, lambda e: e == self.active, clock=lambda: self.now,
                             path_verifier=lambda vault: self.directory)

    def test_success_encrypted_storage_and_daily_limit(self):
        claim = self.service.claim('openai', '2026-11-28')
        self.assertNotIn(self.key, repr(claim))
        self.assertTrue(self.service.finish(claim, ['gpt-test']))
        self.assertEqual(self.service.read('openai')['ids'], ['gpt-test'])
        self.assertIsNone(self.service.claim('openai', '2026-11-28'))
        self.assertIsNone(self.service.claim('openai', '2026-11-27'))
        with open(self.path, 'rb') as f: self.assertNotIn(self.key.encode(), f.read())

    def test_key_rotation_aba_rejects_old_claim_and_cache(self):
        claim = self.service.claim('openai', '2026-11-28')
        self.vault.save(self.slot, 'synthetic-other-key')
        self.vault.save(self.slot, self.key)
        self.assertFalse(self.service.finish(claim, ['gpt-test']))
        self.assertIsNone(self.service.read('openai'))

    def test_epoch_change_invalidates_old_claim_and_snapshot(self):
        claim = self.service.claim('openai', '2026-11-28')
        self.active = 'b' * 32
        with self.assertRaises(RuntimeError): self.service.finish(claim, ['gpt-test'])
        fresh = self.make_service('b' * 32)
        self.assertIsNone(fresh.read('openai'))
        self.assertIsNone(fresh.claim('openai', '2026-11-28'))
        self.now += 3600
        self.assertIsNotNone(fresh.claim('openai', '2026-11-28'))

    def test_restore_snapshot_after_restart_does_not_revive_cache(self):
        claim = self.service.claim('openai', '2026-11-28')
        self.assertTrue(self.service.finish(claim, ['gpt-test']))
        with open(self.path, 'rb') as f: old_vault = f.read()
        self.vault.save(self.slot, 'synthetic-other-key')
        with open(self.path, 'wb') as f: f.write(old_vault)
        self.active = 'b' * 32
        self.assertIsNone(self.make_service('b' * 32).read('openai'))
        with self.assertRaises(RuntimeError): self.service.read('openai')

    def test_restart_allows_cooldown_limited_recovery_after_success(self):
        first = self.service.claim('openai', '2026-11-28')
        self.assertTrue(self.service.finish(first, ['gpt-first']))
        for epoch, model in (('b' * 32, 'gpt-second'), ('c' * 32, 'gpt-third')):
            self.active = epoch
            fresh = self.make_service(epoch)
            self.assertIsNone(fresh.read('openai'))
            self.assertIsNone(fresh.attempt('openai'))
            self.assertIsNone(fresh.claim('openai', '2026-11-28'))
            self.now += 3600
            claim = fresh.claim('openai', '2026-11-28')
            self.assertIsNotNone(claim)
            self.assertTrue(fresh.finish(claim, [model]))
        self.active = 'd' * 32
        fresh = self.make_service(self.active)
        self.now += 3600
        self.assertIsNone(fresh.claim('openai', '2026-11-28'))
        self.assertIsNone(fresh.read('openai'))

    def test_restart_preserves_last_failure_status(self):
        first = self.service.claim('openai', '2026-11-28')
        self.assertTrue(self.service.fail(first))
        self.active = 'b' * 32
        fresh = self.make_service(self.active)
        self.assertEqual(fresh.attempt('openai'), {'attempted_at': first.started, 'outcome': 'unavailable'})
        self.assertIsNone(fresh.claim('openai', '2026-11-28'))
        self.now += 3600
        self.assertIsNotNone(fresh.claim('openai', '2026-11-28'))

    def test_restored_snapshot_preserves_exhausted_quota_after_restart(self):
        for _ in range(3):
            claim = self.service.claim('openai', '2026-11-28')
            self.assertTrue(self.service.fail(claim))
            self.now += 3600
        with open(self.path, 'rb') as f: old_vault = f.read()
        self.vault.save(self.slot, 'synthetic-other-key')
        with open(self.path, 'wb') as f: f.write(old_vault)
        self.active = 'b' * 32
        fresh = self.make_service(self.active)
        self.assertIsNone(fresh.claim('openai', '2026-11-28'))
        self.assertEqual(fresh.attempt('openai')['outcome'], 'unavailable')

    def test_timeout_and_clock_rollback_reject_late_finish(self):
        claim = self.service.claim('openai', '2026-11-28')
        self.now = 999
        self.assertFalse(self.service.finish(claim, ['gpt-test']))
        self.now = 1025
        self.assertFalse(self.service.finish(claim, ['gpt-test']))

    def test_rejects_embedded_key_fragment_without_exposing_it(self):
        claim = self.service.claim('openai', '2026-11-28')
        for item in ('model-' + self.key[3:11], 'model-SK-secret', 'model-AIzasecret'):
            with self.subTest(), self.assertRaises(ValueError):
                self.service.finish(claim, [item])
        self.assertIsNone(self.service.read('openai'))

    def test_parallel_claim_and_no_database_lock_during_fetch(self):
        barrier = threading.Barrier(2); claims = []
        def run():
            barrier.wait(); claims.append(self.make_service('a' * 32).claim('openai', '2026-11-28'))
        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(sum(claim is not None for claim in claims), 1)
        # Claim has returned: a normal vault update can commit before finish.
        self.vault.save(self.slot, 'synthetic-rotated-key')
        self.assertFalse(self.service.finish(next(c for c in claims if c), ['gpt-test']))

    def test_invocation_change_before_commit_rolls_back(self):
        calls = []
        def check(epoch):
            calls.append(epoch); return len(calls) == 1
        service = AtomicCatalog(self.vault, self.active, check, clock=lambda: self.now,
                                path_verifier=lambda vault: self.directory)
        with self.assertRaises(RuntimeError): service.claim('openai', '2026-11-28')
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM vault WHERE provider LIKE 'content_factory_catalog_atomic_%'").fetchone()[0], 0)

    def test_vault_verification_failure_after_open_fails_closed(self):
        calls = []
        def verify(vault):
            calls.append(vault.path)
            if len(calls) == 2: raise ValueError('Synthetic path change')
        service = AtomicCatalog(self.vault, self.active, lambda e: True, clock=lambda: self.now,
                                path_verifier=verify)
        with self.assertRaises(ValueError): service.claim('openai', '2026-11-28')
        self.assertEqual(len(calls), 2)
        # Failed open must close the SQLite connection and leave no DB lock.
        self.vault.save(self.slot, 'synthetic-another-key')

    def test_three_retries_with_cooldown_and_safe_status(self):
        claims = []
        for count in range(3):
            claim = self.service.claim('openai', '2026-11-28')
            self.assertIsNotNone(claim); claims.append(claim)
            self.assertEqual(self.service.attempt('openai')['outcome'], 'unavailable')
            self.assertTrue(self.service.fail(claim))
            self.assertEqual(self.service.attempt('openai'), {'attempted_at': self.now, 'outcome': 'unavailable'})
            self.assertIsNone(self.service.claim('openai', '2026-11-28'))
            self.now += 3600
        self.assertIsNone(self.service.claim('openai', '2026-11-28'))
        self.assertFalse(self.service.fail(claims[0]))

    def test_expired_lease_recovered_only_after_cooldown(self):
        first = self.service.claim('openai', '2026-11-28')
        self.now += 26
        self.assertIsNone(self.service.claim('openai', '2026-11-28'))
        self.now += 3574
        second = self.service.claim('openai', '2026-11-28')
        self.assertIsNotNone(second)
        self.assertFalse(self.service.finish(first, ['gpt-test']))
        self.assertTrue(self.service.finish(second, ['gpt-test']))
        self.assertEqual(self.service.attempt('openai')['outcome'], 'refreshed')
        self.now += 3600
        self.assertIsNone(self.service.claim('openai', '2026-11-28'))

    def test_no_key_no_attempt_or_write(self):
        self.assertIsNone(self.service.claim('gemini', '2026-11-28'))
        self.assertIsNone(self.service.attempt('gemini'))

    def test_rotation_does_not_bypass_provider_quota_or_cooldown(self):
        for index in range(3):
            claim = self.service.claim('openai', '2026-11-28')
            self.assertIsNotNone(claim)
            self.assertTrue(self.service.fail(claim))
            self.vault.save(self.slot, 'synthetic-rotated-key-' + str(index))
            self.assertIsNone(self.service.attempt('openai'))
            self.assertIsNone(self.service.claim('openai', '2026-11-28'))
            self.now += 3600
        self.assertIsNone(self.service.claim('openai', '2026-11-28'))


if __name__ == '__main__': unittest.main()
