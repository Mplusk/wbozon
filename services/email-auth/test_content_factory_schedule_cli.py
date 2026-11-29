import gc
import os
import secrets
import tempfile
import unittest
from unittest.mock import patch

from portal import Vault
from content_factory_fence import Fence
import content_factory_live_schedule as schedule
import content_factory_schedule_cli as cli


class ScheduleCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Vault(os.path.join(self.tmp.name, 'vault.sqlite'), secrets.token_bytes(32))
        self.fence = Fence(os.path.join(self.tmp.name, 'fence.sqlite'), secrets.token_bytes(32))

    def tearDown(self):
        gc.collect()
        self.tmp.cleanup()

    def test_unknown_provision_is_never_sent_twice(self):
        calls = []
        def provision(ident, proposal):
            calls.append((ident, proposal))
            return 'unknown'
        with patch.object(schedule, 'published_workflow_schedule', return_value={'generation_time':'10:00','publication_time':'12:00'}), \
                patch.object(schedule, 'initialize_from_published_workflow', side_effect=lambda vault, _: schedule.compare_and_save(vault, 0, '10:00', '12:00')):
            self.assertEqual(cli.bootstrap(self.vault, self.fence, lambda: {}, provision), 'unknown')
            self.assertEqual(cli.bootstrap(self.vault, self.fence, lambda: {}, provision), 'reconciliation_required')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], cli.CREDENTIAL_ID)

    def test_failed_preflight_sends_nothing(self):
        with self.assertRaises(ValueError):
            cli.bootstrap(self.vault, self.fence, lambda: {}, lambda *args: self.fail('unexpected write'))
        self.assertIsNone(schedule.read(self.vault))
        self.assertIsNone(self.vault.read(schedule.CLAIM_TOKEN_SLOT))

if __name__ == '__main__':
    unittest.main()
