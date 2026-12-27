import subprocess
import unittest
from pathlib import Path

import admit_ozon_quota_active as admission


class ActivationAdmissionTests(unittest.TestCase):
    def test_exact_controller_only_and_idempotence(self):
        root = Path(__file__).resolve().parents[2]
        old = subprocess.check_output(['git', '-C', str(root), 'show',
            'a816f59a0fc62ffb7aa0ec2bb0bb7597510756ad:tools/native-release/cd.py'])
        expected = subprocess.check_output(['git', '-C', str(root), 'show',
            '23050e4fba70b94f6b53984f8bcb4394319d514d:tools/native-release/cd.py'])
        current = Path(__file__).with_name('cd.py').read_bytes().replace(b'\r\n', b'\n')
        self.assertIn(admission.APPROVED.encode(), current)
        new = admission.candidate(old)
        self.assertEqual(new, expected)
        self.assertEqual(admission.candidate(new), new)
        with self.assertRaises(ValueError):
            admission.candidate(old + b'\n# unreviewed change\n')
        with self.assertRaises(ValueError):
            admission.candidate(new.replace(admission.APPROVED.encode(), b'0' * 64))


if __name__ == '__main__':
    unittest.main()
