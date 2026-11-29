import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import admit_content_accounts as admission
from test_admit_profile_schedules import accounts_controller


def first_accounts_controller():
    installed = accounts_controller()
    line = b'    # The first accounts package was rejected before deployment.\n' + ("    '" + admission.APPROVED + "',\n").encode('ascii')
    if installed.count(line) != 1:
        raise AssertionError('Missing reviewed account inventory')
    predecessor = installed.replace(line, ("    '" + admission.REPLACED + "',\n").encode('ascii'), 1)
    if admission.digest(predecessor) != admission.CONTROLLER_SHA:
        raise AssertionError('Unexpected first accounts controller')
    return predecessor


def schedule_controller():
    """Reconstruct the exact pinned predecessor for the earlier admission tests."""
    predecessor = first_accounts_controller().replace(("    '" + admission.REPLACED + "',\n").encode('ascii'), b'', 1)
    if admission.digest(predecessor) != 'f41d753b3053990e707ad4ab51fa3446f9ca8804aa66f2c71cde65713e112959':
        raise AssertionError('Unexpected schedule controller')
    return predecessor


class AccountsAdmissionTests(unittest.TestCase):
    def test_only_the_uninstalled_successor_is_replaced(self):
        previous = first_accounts_controller()
        expected = accounts_controller()
        self.assertNotEqual(len(previous), len(expected))
        self.assertEqual(admission.candidate(previous), expected)
        self.assertEqual(admission.candidate(expected), expected)
        for unexpected in (expected + b'\n', previous + b'# changed\n', schedule_controller(), b''):
            with self.assertRaises(ValueError):
                admission.candidate(unexpected)

    @unittest.skipUnless(sys.platform == 'linux', 'native Linux release controller')
    def test_rollback_and_unrelated_inventories(self):
        import cd
        for before, after in ((admission.PREVIOUS, admission.APPROVED),
                              (admission.APPROVED, admission.PREVIOUS),
                              (admission.APPROVED, admission.APPROVED)):
            with patch.object(cd, 'market_inventory', side_effect=[before, after]):
                self.assertEqual(cd.market_transition('old', 'new'), 'preserve_blocked_finance')
        self.assertNotIn(admission.REPLACED, cd.MARKET_REPORT_SUCCESSORS)
        earlier = cd.MARKET_REPORT_SUCCESSORS[cd.MARKET_REPORT_SUCCESSORS.index(admission.PREVIOUS)-1]
        for unrelated in ('1' * 64, earlier, admission.REPLACED):
            with patch.object(cd, 'market_inventory', side_effect=[admission.APPROVED, unrelated]):
                with self.assertRaises(cd.ReleaseError):
                    cd.market_transition('old', 'new')
