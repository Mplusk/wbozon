"""Keep the last distinct release across a same-version recovery."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from cd import Transaction


class ReceiptRecoveryTests(unittest.TestCase):
    def test_completed_forward_rollback_and_same_release_keep_correct_predecessor(self):
        cases = (
            # Forward deployment makes the old release the rollback target.
            ("old", "new", "new", "older", "old"),
            # Reverting a failed deployment keeps the earlier rollback target.
            ("old", "new", "old", "older", "older"),
            # Both successful and interrupted same-release operations use this path.
            ("old", "old", "old", "older", "older"),
        )
        for old, new, serving, previous, expected in cases:
            with self.subTest(old=old, new=new, serving=serving), TemporaryDirectory() as folder:
                state = Path(folder)
                host = Mock(state=state)
                transaction = Transaction(host)
                transaction.pending.write_text("pending")
                transaction.permit.write_text("permit")
                journal = {"txn": "test", "mark": 7, "old": old, "new": new, "previous": previous}

                transaction.complete(journal, serving, "manifest")

                receipt = json.loads(transaction.active.read_text())
                self.assertEqual(receipt, {"release": serving, "manifest": "manifest",
                                           "txn": "test", "previous": expected})
                host.barrier.assert_called_once_with("test", 7, False)
                host.health.assert_called_once_with()
                self.assertFalse(transaction.pending.exists())
                self.assertFalse(transaction.permit.exists())

    def test_schema_error_does_not_replace_receipt_or_open_traffic(self):
        with TemporaryDirectory() as folder:
            state = Path(folder)
            host = Mock(state=state)
            host.check_schema.side_effect = ValueError("schema mismatch")
            transaction = Transaction(host)
            transaction.active.write_text('{"previous":"older"}')
            transaction.pending.write_text("pending")
            journal = {"txn": "test", "mark": 7, "old": "old", "new": "old",
                       "previous": "older", "schemas": {"auth": 1}}

            with self.assertRaisesRegex(ValueError, "schema mismatch"):
                transaction.complete(journal, "old", "manifest")

            self.assertEqual(json.loads(transaction.active.read_text()), {"previous": "older"})
            host.barrier.assert_called_once_with("test", 7, True)
            host.health.assert_not_called()
            self.assertTrue(transaction.pending.exists())


if __name__ == "__main__":
    unittest.main()
