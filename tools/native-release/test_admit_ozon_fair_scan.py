import subprocess
import unittest
from pathlib import Path

import admit_ozon_fair_scan as admission


class FairScanAdmissionTests(unittest.TestCase):
    def test_exact_controller_only_and_idempotence(self):
        root = Path(__file__).resolve().parents[2]
        old = subprocess.check_output(['git', '-C', str(root), 'show',
            '3fa3ee48d87f1d289478237837560cc88755f7c0:tools/native-release/cd.py'])
        expected = Path(__file__).with_name('cd.py').read_bytes().replace(b'\r\n', b'\n')
        new = admission.candidate(old)
        self.assertEqual(new, expected)
        self.assertNotEqual(len(old), len(new))
        self.assertEqual(admission.candidate(new), new)
        with self.assertRaises(ValueError):
            admission.candidate(old + b'\n# unreviewed change\n')
        with self.assertRaises(ValueError):
            admission.candidate(new.replace(admission.APPROVED.encode(), b'0' * 64))


if __name__ == '__main__':
    unittest.main()
