import unittest
import sys
from pathlib import Path
from unittest.mock import patch

import admit_content_schedule as admission


class ControllerAdmissionTests(unittest.TestCase):
    def test_only_uninstalled_successor_is_replaced_and_retry_is_idempotent(self):
        installed = Path(__file__).with_name('cd.py').read_bytes().replace(b'\r\n', b'\n')
        line = ("    '" + admission.APPROVED + "',\n").encode('ascii')
        old_line = ("    '" + admission.REPLACED + "',\n").encode('ascii')
        self.assertEqual(installed.count(line), 1)
        previous = installed.replace(line, old_line, 1)
        self.assertEqual(admission.digest(previous), admission.CONTROLLER_SHA)
        self.assertEqual(admission.candidate(previous), installed)
        self.assertEqual(admission.candidate(installed), installed)
        with self.assertRaises(ValueError): admission.candidate(previous + b'\n')
        with self.assertRaises(ValueError): admission.candidate(installed.replace(line, line * 2))
        with self.assertRaises(ValueError): admission.candidate(previous.replace(old_line, b''))

    @unittest.skipUnless(sys.platform == 'linux', 'native Linux release controller')
    def test_upgrade_and_rollback_admit_only_adjacent_inventories(self):
        import cd
        for before, after in ((admission.PREVIOUS, admission.APPROVED),
                              (admission.APPROVED, admission.PREVIOUS)):
            with self.subTest(before=before), patch.object(cd, 'market_inventory', side_effect=[before, after]):
                self.assertEqual(cd.market_transition('old', 'new'), 'preserve_blocked_finance')
        unrelated = '1' * 64
        with patch.object(cd, 'market_inventory', side_effect=[admission.APPROVED, unrelated]):
            with self.assertRaises(cd.ReleaseError): cd.market_transition('old', 'new')
