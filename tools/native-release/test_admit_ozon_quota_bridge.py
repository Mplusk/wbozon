import subprocess
import unittest
from pathlib import Path

import admit_ozon_quota_bridge as admission


class BridgeAdmissionTests(unittest.TestCase):
    def test_exact_controller_only_and_idempotence(self):
        root = Path(__file__).resolve().parents[2]
        old = subprocess.check_output(['git', '-C', str(root), 'show', admission.BASE + ':tools/native-release/cd.py'])
        expected = subprocess.check_output(['git', '-C', str(root), 'show',
            'deed2c38355dfff1f81ac703c387084661e31efe:tools/native-release/cd.py'])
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
