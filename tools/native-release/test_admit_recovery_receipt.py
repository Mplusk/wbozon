"""Constrain the root-owned controller upgrade to the reviewed change."""
from pathlib import Path
import subprocess
import unittest

import admit_recovery_receipt as admission


class ReceiptAdmissionTests(unittest.TestCase):
    def test_artifact_verifier_is_pinned_to_the_reviewed_source(self):
        artifact = Path(__file__).with_name('github_artifact.py').read_bytes().replace(b'\r\n', b'\n')
        self.assertEqual(admission.digest(artifact), admission.ARTIFACT_SHA)

    def test_only_reviewed_transformation_and_idempotent_retry_are_allowed(self):
        current = Path(__file__).with_name('cd.py').read_bytes().replace(b'\r\n', b'\n')
        self.assertEqual(current.count(admission.AFTER), 1)
        # The historical admission must stay verifiable as new reviewed
        # successor inventories are appended to the current controller.
        root = Path(__file__).resolve().parents[2]
        after = subprocess.check_output(['git', '-C', str(root), 'show',
            'e553c969c87a8a6cbb903f84f47b6fa1cedefe22:tools/native-release/cd.py'])
        self.assertEqual(after.count(admission.AFTER), 1)
        before = after.replace(admission.AFTER, admission.BEFORE, 1)
        self.assertEqual(admission.digest(before), admission.CONTROLLER_SHA)
        self.assertNotEqual(len(before), len(after))
        self.assertEqual(admission.candidate(before), after)
        self.assertEqual(admission.candidate(after), after)
        for altered in (before + b'\n', after + b'\n',
                        before.replace(admission.BEFORE, b'', 1),
                        after.replace(admission.AFTER, admission.AFTER * 2, 1)):
            with self.subTest(size=len(altered)), self.assertRaises(ValueError):
                admission.candidate(altered)


if __name__ == '__main__':
    unittest.main()
