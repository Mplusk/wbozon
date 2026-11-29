import unittest
from pathlib import Path

import admit_model_selection as admission
import admit_content_schedule as schedule_admission


class ControllerAdmissionTests(unittest.TestCase):
    def test_exact_release_source_and_recovery(self):
        installed = Path(__file__).with_name('cd.py').read_bytes().replace(b'\r\n', b'\n')
        schedule_line = b'    # Distinct source length invalidates timestamp bytecode caches.\n' + ("    '" + schedule_admission.APPROVED + "',\n").encode('ascii')
        replaced_line = ("    '" + schedule_admission.REPLACED + "',\n").encode('ascii')
        self.assertEqual(installed.count(schedule_line), 1)
        prior_controller = installed.replace(schedule_line, replaced_line, 1)
        self.assertEqual(schedule_admission.candidate(prior_controller), installed)
        installed = prior_controller.replace(replaced_line, b'', 1)
        line = ("    '" + admission.APPROVED + "',\n").encode('ascii')
        self.assertEqual(installed.count(line), 1)
        previous = installed.replace(line, b'', 1)
        self.assertEqual(admission.digest(previous), admission.CONTROLLER_SHA)
        self.assertEqual(admission.candidate(previous), installed)
        self.assertEqual(admission.candidate(installed), installed)
        with self.assertRaises(ValueError):
            admission.candidate(previous + b'\n')
        with self.assertRaises(ValueError):
            admission.candidate(installed.replace(line, line * 2))
