"""Synthetic release-preflight tests; never touch a real portal."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

if sys.platform == 'linux':
    import fcntl
    import release_gate


@unittest.skipUnless(sys.platform == 'linux', 'Linux flock fixture required')
class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.lock_path = self.root / 'deploy.lock'
        self.lock_path.touch(mode=0o600)
        os.chmod(self.lock_path, 0o600)
        self.fd = os.open(self.lock_path, os.O_RDWR | os.O_NOFOLLOW)
        self.addCleanup(os.close, self.fd)
        self.commit = 'a' * 40
        self.inventory = 'b' * 64
        self.name = self.commit + '-12-1'
        self.sha = 'c' * 64
        outer = self
        class Host:
            state = outer.root
            def current(self): return outer.name
            def verify(self, name, sha):
                if (name, sha) != (outer.name, outer.sha): raise ValueError('unexpected')
                return outer.root / 'synthetic-release'
            def check_unit(self): pass
            def settled(self): pass
            def process(self, _name): return (123, 'synthetic-invocation', '/synthetic')
            def health(self): pass
        class Transaction:
            pending = outer.root / 'pending.json'
            market_hold = outer.root / 'hold'
            def receipt(self): return outer.name, outer.sha
        self.host, self.txn = Host(), Transaction()

    def check(self, inventory=None):
        return release_gate.verify(self.host, self.txn, inventory or (lambda _path: self.inventory),
                                   lock_fd=self.fd, expected_commit=self.commit, expected_inventory=self.inventory)

    def lock(self): fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_requires_a_real_held_lock(self):
        with self.assertRaises(ValueError): self.check()
        self.lock()
        self.assertEqual(self.check(), self.name)

    def test_replaced_lock_path_is_refused(self):
        self.lock()
        self.lock_path.unlink()
        self.lock_path.touch(mode=0o600)
        with self.assertRaises(ValueError): self.check()

    def test_unreviewed_inventory_or_pending_operation_is_refused(self):
        self.lock()
        with self.assertRaises(ValueError): self.check(lambda _: 'd' * 64)
        self.txn.pending.write_text('{}')
        with self.assertRaises(ValueError): self.check()
        self.txn.pending.unlink()
        self.txn.market_hold.symlink_to(self.root / 'absent')
        with self.assertRaises(ValueError): self.check()

    def test_invocation_or_receipt_change_during_check_is_refused(self):
        self.lock()
        process_calls = []
        def process(_name):
            process_calls.append(1)
            return (123, 'old' if len(process_calls) == 1 else 'new', '/synthetic')
        self.host.process = process
        with self.assertRaises(ValueError): self.check()
        self.host.process = lambda _name: (123, 'stable', '/synthetic')
        receipts = []
        def receipt():
            receipts.append(1)
            return (self.name, self.sha if len(receipts) == 1 else 'f' * 64)
        self.txn.receipt = receipt
        with self.assertRaises(ValueError): self.check()

    def test_inventory_change_during_check_is_refused(self):
        self.lock()
        inventories = iter((self.inventory, 'e' * 64))
        with self.assertRaises(ValueError): self.check(lambda _path: next(inventories))

    def test_health_failure_is_not_ignored(self):
        self.lock()
        def fail(): raise RuntimeError('synthetic health failure')
        self.host.health = fail
        with self.assertRaises(RuntimeError): self.check()


if __name__ == '__main__': unittest.main()
