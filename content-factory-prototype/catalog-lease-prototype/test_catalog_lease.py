import os
import sqlite3
import subprocess
import sys
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from catalog_lease import CatalogLease


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.directory=os.path.join(os.getcwd(),'synthetic-catalog-lease-'+uuid.uuid4().hex)
        os.mkdir(self.directory)
        self.addCleanup(self.cleanup_state)
        self.path=os.path.join(self.directory,'catalog.sqlite')
        self.store=CatalogLease.create(self.path)
        self.old='a'*64
        self.new='b'*64
        self.secret='synthetic-secret-only'
        self.store.set_version('openai',self.old)

    def cleanup_state(self):
        for suffix in ('','-journal','-wal','-shm'):
            try: os.unlink(os.path.join(self.directory,'catalog.sqlite'+suffix))
            except FileNotFoundError: pass
        os.rmdir(self.directory)

    def test_parallel_claim_is_single_winner(self):
        barrier=threading.Barrier(2)
        def claim(_):
            barrier.wait()
            return self.store.claim('openai',self.old,100,ttl=60)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims=list(pool.map(claim,range(2)))
        self.assertEqual(sum(lease is not None for lease in claims),1)

    def test_crash_expiry_and_stale_nonce_cannot_overwrite(self):
        old=self.store.claim('openai',self.old,100,ttl=60)
        self.assertIsNone(self.store.claim('openai',self.old,159,ttl=60))
        self.assertFalse(self.store.finish(old,160,['gpt-old'],secret=self.secret))
        new=self.store.claim('openai',self.old,160,ttl=60)
        self.assertNotEqual(old.nonce,new.nonce)
        self.assertFalse(self.store.finish(old,161,['gpt-old'],secret=self.secret))
        self.assertTrue(self.store.finish(new,161,['gpt-new'],secret=self.secret))
        self.assertEqual(self.store.snapshot('openai',self.old)['ids'],['gpt-new'])

    def test_rotation_blocks_old_commit_and_old_cache(self):
        lease=self.store.claim('openai',self.old,100)
        self.store.set_version('openai',self.new)
        self.assertFalse(self.store.finish(lease,101,['gpt-old'],secret=self.secret))
        self.assertIsNone(self.store.snapshot('openai',self.old))
        self.assertIsNone(self.store.claim('openai',self.old,102))
        current=self.store.claim('openai',self.new,102)
        self.assertTrue(self.store.finish(current,103,['gpt-new'],secret=self.secret))
        self.assertIsNone(self.store.snapshot('openai',self.old))
        self.assertEqual(self.store.snapshot('openai',self.new)['ids'],['gpt-new'])

    def test_fetch_is_outside_write_transaction_and_secrets_not_saved(self):
        lease=self.store.claim('openai',self.old,100)
        # Simulate the whole external fetch while proving no writer is held.
        with closing(sqlite3.connect(self.path,timeout=.2,isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE'); db.execute('ROLLBACK')
        with self.assertRaises(ValueError):
            self.store.finish(lease,101,['gpt-'+self.secret],secret=self.secret)
        self.assertTrue(self.store.finish(lease,102,['gpt-fixture'],secret=self.secret))
        for name in os.listdir(self.directory):
            with open(os.path.join(self.directory,name),'rb') as handle:
                self.assertNotIn(self.secret.encode(),handle.read())

    def test_clock_rollback_is_fail_closed(self):
        lease=self.store.claim('openai',self.old,100,ttl=60)
        self.assertIsNone(self.store.claim('openai',self.old,99,ttl=60))
        self.assertFalse(self.store.finish(lease,99,['gpt-fixture'],secret=self.secret))
        self.store.set_version('openai',self.old)
        self.assertTrue(self.store.finish(lease,101,['gpt-fixture'],secret=self.secret))

    def test_crash_during_transaction_rolls_back(self):
        script=("import os,sqlite3,sys; db=sqlite3.connect(sys.argv[1],isolation_level=None); "
                "db.execute('BEGIN IMMEDIATE'); db.execute(\"UPDATE versions SET version=? WHERE provider='openai'\",('b'*64,)); os._exit(0)")
        subprocess.run([sys.executable,'-B','-c',script,self.path],check=True,timeout=5)
        lease=self.store.claim('openai',self.old,100)
        self.assertIsNotNone(lease)
        self.assertTrue(self.store.finish(lease,101,['gpt-fixture'],secret=self.secret))

    def test_rotation_and_finish_race_does_not_expose_old_cache(self):
        lease=self.store.claim('openai',self.old,100)
        barrier=threading.Barrier(2)
        def rotate():
            barrier.wait(); self.store.set_version('openai',self.new)
        def finish():
            barrier.wait(); return self.store.finish(lease,101,['gpt-old'],secret=self.secret)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(rotate),pool.submit(finish)]
            for future in futures: future.result()
        self.assertIsNone(self.store.snapshot('openai',self.old))
        self.assertIsNone(self.store.snapshot('openai',self.new))

    def test_aba_never_reveals_cache_or_accepts_old_lease(self):
        first=self.store.claim('openai',self.old,100)
        self.assertTrue(self.store.finish(first,101,['gpt-first'],secret=self.secret))
        stale=self.store.claim('openai',self.old,102)
        self.assertEqual(self.store.set_version('openai',self.new),2)
        self.assertEqual(self.store.set_version('openai',self.old),3)
        self.assertIsNone(self.store.snapshot('openai',self.old))
        self.assertFalse(self.store.finish(stale,103,['gpt-stale'],secret=self.secret))
        fresh=self.store.claim('openai',self.old,104)
        self.assertEqual(fresh.generation,3)
        self.assertTrue(self.store.finish(fresh,105,['gpt-new'],secret=self.secret))
        self.assertEqual(self.store.snapshot('openai',self.old)['ids'],['gpt-new'])

    def test_removal_invalidates_cache_and_inflight_lease(self):
        first=self.store.claim('openai',self.old,100)
        self.assertTrue(self.store.finish(first,101,['gpt-first'],secret=self.secret))
        stale=self.store.claim('openai',self.old,102)
        self.assertEqual(self.store.set_version('openai',None),2)
        self.assertIsNone(self.store.claim('openai',self.old,103))
        self.assertIsNone(self.store.snapshot('openai',self.old))
        self.assertFalse(self.store.finish(stale,104,['gpt-stale'],secret=self.secret))
        self.assertEqual(self.store.set_version('openai',None),2)
        self.assertEqual(self.store.set_version('openai',self.old),3)
        self.assertIsNone(self.store.snapshot('openai',self.old))


if __name__ == '__main__': unittest.main()
