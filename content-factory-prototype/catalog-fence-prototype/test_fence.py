import os
import sqlite3
import subprocess
import sys
import unittest
import uuid
from contextlib import closing

from fence import SyntheticFence


class FenceTests(unittest.TestCase):
    def setUp(self):
        self.root=os.path.join(os.getcwd(),'synthetic-fence-'+uuid.uuid4().hex)
        os.mkdir(self.root)
        self.addCleanup(self.cleanup_state)
        self.store=SyntheticFence.create(self.root)
        initial=self.store.current()
        self.assertTrue(self.store.rotate(initial))
        self.original=self.store.current()

    def cleanup_state(self):
        for base in ('vault.sqlite','state.sqlite','fence.lock','vault-save.sqlite','state-save.sqlite'):
            for suffix in ('','-journal','-wal','-shm'):
                try: os.unlink(os.path.join(self.root,base+suffix))
                except FileNotFoundError: pass
        os.rmdir(self.root)

    def _seed_cache(self):
        claim=self.store.claim(self.original,100)
        self.assertTrue(self.store.finish(claim,101,'gpt-synthetic'))
        self.assertEqual(self.store.snapshot(),'gpt-synthetic')

    def _crash_rotate(self,hook):
        script=("import os,sys; from fence import SyntheticFence; s=SyntheticFence(sys.argv[1]); "
                "expected=(sys.argv[2],int(sys.argv[3])); "
                "s.rotate(expected,"+hook+"=lambda:os._exit(73))")
        result=subprocess.run([sys.executable,'-B','-c',script,self.root,self.original[0],str(self.original[1])],
                              cwd=os.path.dirname(os.path.abspath(__file__)),timeout=5)
        self.assertEqual(result.returncode,73,'crash hook was not reached')
        # Verify the durable intermediate state before any _sync/reconciliation.
        with closing(sqlite3.connect(self.store.state)) as db:
            self.assertEqual(db.execute('SELECT version,generation,dirty FROM current WHERE id=1').fetchone(),
                             (None,self.original[1]+1,1))
            self.assertEqual(db.execute('SELECT count(*) FROM leases').fetchone()[0],0)

    def test_stale_writer_and_revoke(self):
        self._seed_cache()
        lease=self.store.claim(self.original,102)
        self.assertTrue(self.store.rotate(self.original,remove=True))
        removed=self.store.current()
        self.assertIsNone(removed[0])
        self.assertGreater(removed[1],self.original[1])
        self.assertIsNone(self.store.snapshot())
        self.assertFalse(self.store.finish(lease,103,'gpt-stale'))
        self.assertFalse(self.store.rotate(self.original))
        self.assertEqual(self.store.current(),removed)
        self.assertTrue(self.store.rotate(removed))
        self.assertIsNone(self.store.snapshot())

    def test_crash_after_invalidation_keeps_cache_hidden(self):
        self._seed_cache()
        self._crash_rotate('after_invalidate')
        current=self.store.current()
        self.assertEqual(current[0],self.original[0])
        self.assertGreater(current[1],self.original[1])
        self.assertIsNone(self.store.snapshot())
        self.assertFalse(self.store.rotate(self.original))

    def test_crash_after_vault_commit_then_synthetic_restore_aba(self):
        self._seed_cache()
        with closing(sqlite3.connect(self.store.vault)) as db:
            before=db.execute("SELECT blob FROM fake_vault WHERE slot='catalog'").fetchone()[0]
        self._crash_rotate('after_vault_commit')
        # Emulate *only* byte rollback after crash. Real restore coordination
        # and replacing database files are intentionally NOT proved here.
        with closing(sqlite3.connect(self.store.vault)) as db:
            db.execute("UPDATE fake_vault SET blob=? WHERE slot='catalog'",(before,)); db.commit()
        current=self.store.current()
        self.assertEqual(current[0],self.original[0])
        self.assertGreater(current[1],self.original[1])
        self.assertIsNone(self.store.snapshot())
        self.assertFalse(self.store.rotate(self.original))

    def test_two_process_claims_one_winner_and_fence_released(self):
        script=("import sys; from fence import SyntheticFence; input(); "
                "s=SyntheticFence(sys.argv[1]); l=s.claim((sys.argv[2],int(sys.argv[3])),100); print('won' if l else 'lost')")
        children=[subprocess.Popen([sys.executable,'-B','-c',script,self.root,self.original[0],str(self.original[1])],
                                   cwd=os.path.dirname(os.path.abspath(__file__)),
                                   stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(2)]
        try:
            for process in children: process.stdin.write('\n'); process.stdin.flush(); process.stdin.close()
            output=[]
            for process in children:
                process.wait(timeout=5)
                self.assertEqual(process.returncode,0)
                output.append(process.stdout.read().strip())
            self.assertEqual(sorted(output),['lost','won'])
            # Claim has ended its transaction and released the lock; provider
            # network activity would happen in this gap, outside the fence.
            with self.store._locked(): pass
        finally:
            for process in children:
                if process.poll() is None: process.kill(); process.wait()
                process.stdout.close(); process.stderr.close()

    def test_expired_lease_never_saves(self):
        lease=self.store.claim(self.original,100,ttl=60)
        self.assertFalse(self.store.finish(lease,160,'gpt-stale'))
        newer=self.store.claim(self.original,160,ttl=60)
        self.assertFalse(self.store.finish(lease,161,'gpt-stale'))
        self.assertTrue(self.store.finish(newer,161,'gpt-new'))

    @unittest.expectedFailure
    def test_known_blocker_uncooperative_vault_aba_is_not_fenced(self):
        lease=self.store.claim(self.original,100)
        with closing(sqlite3.connect(self.store.vault)) as db:
            old=db.execute("SELECT blob FROM fake_vault WHERE slot='catalog'").fetchone()[0]
            db.execute("UPDATE fake_vault SET blob=? WHERE slot='catalog'",(b'synthetic-unfenced-B',)); db.commit()
            db.execute("UPDATE fake_vault SET blob=? WHERE slot='catalog'",(old,)); db.commit()
        # Safety would reject this. It currently succeeds because B was invisible.
        self.assertFalse(self.store.finish(lease,101,'gpt-stale'))

    def _save_and_restore_both_databases(self):
        self._seed_cache()
        lease=self.store.claim(self.original,102)
        for path in (self.store.vault,self.store.state):
            saved=path.replace('.sqlite','-save.sqlite')
            with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(saved)) as destination:
                source.backup(destination)
        self.assertTrue(self.store.rotate(self.original))
        self.assertIsNone(self.store.snapshot())
        for path in (self.store.vault,self.store.state):
            saved=path.replace('.sqlite','-save.sqlite')
            with closing(sqlite3.connect(saved)) as source, closing(sqlite3.connect(path)) as destination:
                source.backup(destination)
        return lease

    @unittest.expectedFailure
    def test_known_blocker_rollback_both_databases_replays_old_cache(self):
        self._save_and_restore_both_databases()
        # Both versions and generation were rolled back, so lineage is lost.
        self.assertIsNone(self.store.snapshot())

    @unittest.expectedFailure
    def test_known_blocker_rollback_both_databases_accepts_old_cas(self):
        self._save_and_restore_both_databases()
        # An epoch outside restored state or mandatory invalidation is needed.
        self.assertFalse(self.store.rotate(self.original))


if __name__=='__main__': unittest.main()
