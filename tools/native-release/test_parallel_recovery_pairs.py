import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import check_v2_rollback as recovery


class ParallelRecoveryPairTests(unittest.TestCase):
    def test_every_pair_runs_every_check_in_a_separate_directory(self):
        pairs=[('first','old-a','new-a',False),('second','old-b','new-b',True)]
        seen=[]
        barrier=threading.Barrier(2)
        lock=threading.Lock()

        def check(kind):
            def run(python,source,target,root,**kwargs):
                if kind=='state':
                    barrier.wait(timeout=10)
                with lock:
                    seen.append((kind,source,target,root,kwargs))
            return run

        with tempfile.TemporaryDirectory() as work, \
                patch.object(recovery,'check_state',side_effect=check('state')), \
                patch.object(recovery,'check_finance',side_effect=check('finance')), \
                patch.object(recovery,'check_cooldowns',side_effect=check('cooldowns')), \
                patch.object(recovery,'check_category_wire',side_effect=check('category')):
            recovery.check_pairs('python',pairs,Path(work))
            self.assertEqual(len(seen),8)
            for index,(_,source,target,previous_is_v2) in enumerate(pairs):
                entries=[item for item in seen if item[1:3]==(source,target)]
                self.assertEqual({item[0] for item in entries},{'state','finance','cooldowns','category'})
                self.assertEqual({item[3] for item in entries},{Path(work)/('pair-'+str(index))})
                self.assertEqual(next(item[4]['previous_is_v2'] for item in entries if item[0]=='state'),previous_is_v2)

    def test_a_failed_check_fails_the_whole_release_check(self):
        with tempfile.TemporaryDirectory() as work, \
                patch.object(recovery,'check_state'), \
                patch.object(recovery,'check_finance',side_effect=AssertionError('fixture failed')):
            with self.assertRaisesRegex(AssertionError,'fixture failed'):
                recovery.check_pairs('python',[('first','old','new',True)],Path(work))


if __name__ == '__main__':
    unittest.main()
