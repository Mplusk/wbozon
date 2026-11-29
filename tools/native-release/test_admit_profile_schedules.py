import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import admit_profile_schedules as admission


def accounts_controller():
    installed = Path(__file__).with_name('cd.py').read_bytes().replace(b'\r\n', b'\n')
    addition = ("    '" + admission.APPROVED + "',\n").encode('ascii')
    if installed.count(addition) != 1:
        raise AssertionError('Expected reviewed profile schedules inventory')
    previous = installed.replace(addition, b'', 1)
    if admission.digest(previous) != admission.CONTROLLER_SHA:
        raise AssertionError('Unexpected accounts controller')
    return previous


class AdmissionTests(unittest.TestCase):
    def test_admit_adjacent_successor(self):
        old = accounts_controller()
        new = Path(__file__).with_name('cd.py').read_bytes().replace(b'\r\n', b'\n')
        self.assertEqual(admission.candidate(old), new)
        self.assertEqual(admission.candidate(new), new)
        self.assertNotEqual(len(old), len(new))
        with self.assertRaises(ValueError):
            admission.candidate(old + b'\n')

    @unittest.skipUnless(sys.platform == 'linux', 'native release controller')
    def test_rollback(self):
        import cd
        for src, dst in [(admission.PREVIOUS,admission.APPROVED), (admission.APPROVED,admission.PREVIOUS)]:
            with patch.object(cd, 'market_inventory', side_effect=[src,dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        with patch.object(cd, 'market_inventory', side_effect=[cd.MARKET_REPORT_SUCCESSORS[-3], admission.APPROVED]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
