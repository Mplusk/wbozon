import unittest
import sys
from pathlib import Path
from unittest.mock import patch

import admit_content_schedule as admission


class ControllerAdmissionTests(unittest.TestCase):
    def test_only_uninstalled_successor_is_replaced_and_retry_is_idempotent(self):
        installed = Path(__file__).with_name('cd.py').read_bytes().replace(b'\r\n', b'\n')
        line = b'    # Distinct source length invalidates timestamp bytecode caches.\n' + ("    '" + admission.APPROVED + "',\n").encode('ascii')
        old_line = ("    '" + admission.REPLACED + "',\n").encode('ascii')
        self.assertEqual(installed.count(line), 1)
        previous = installed.replace(line, old_line, 1)
        self.assertEqual(admission.digest(previous), admission.CONTROLLER_SHA)
        self.assertNotEqual(len(previous), len(installed))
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

    @unittest.skipUnless(sys.platform == 'linux', 'native Linux release controller')
    def test_real_guard_rejects_same_size_and_invalidates_existing_cache(self):
        import importlib.util
        import os
        import py_compile
        import tempfile
        guard_path = Path(__file__).with_name('catalog-safe') / 'controller_upgrade.py'
        spec = importlib.util.spec_from_file_location('reviewed_controller_guard', guard_path)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        after = Path(__file__).with_name('cd.py').read_bytes().replace(b'\r\n', b'\n')
        line = b'    # Distinct source length invalidates timestamp bytecode caches.\n' + ("    '" + admission.APPROVED + "',\n").encode('ascii')
        old_line = ("    '" + admission.REPLACED + "',\n").encode('ascii')
        before = after.replace(line, old_line, 1)
        same_size = before.replace(old_line, ("    '" + admission.APPROVED + "',\n").encode('ascii'), 1)
        self.assertEqual(guard.digest(before), admission.CONTROLLER_SHA)
        self.assertEqual(len(before), len(same_size))
        self.assertNotEqual(len(before), len(after))
        for mode in (py_compile.PycInvalidationMode.TIMESTAMP, py_compile.PycInvalidationMode.CHECKED_HASH):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                path = directory / 'cd.py'
                path.write_bytes(before); path.chmod(0o644)
                old_time = path.stat().st_mtime_ns
                py_compile.compile(str(path), doraise=True, invalidation_mode=mode)
                guard.verify_cache(directory, 'cd.py', os.geteuid())
                with self.assertRaises(ValueError):
                    guard._replace(directory, 'cd.py', admission.CONTROLLER_SHA, same_size, os.geteuid())
                self.assertEqual(path.read_bytes(), before)
                guard._replace(directory, 'cd.py', admission.CONTROLLER_SHA, after, os.geteuid())
                self.assertEqual(path.read_bytes(), after)
                # Simulate replacement in the same timestamp second.
                os.utime(path, ns=(old_time, old_time))
                loaded = importlib.util.spec_from_file_location('synthetic_controller_' + mode.name, path)
                module = importlib.util.module_from_spec(loaded)
                original_path = list(sys.path)
                with patch.object(sys, 'path', list(sys.path)):
                    loaded.loader.exec_module(module)
                self.assertEqual(sys.path, original_path)
                self.assertEqual(module.MARKET_REPORT_SUCCESSORS[-1], admission.APPROVED)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            path = directory / 'cd.py'
            path.write_bytes(before); path.chmod(0o644)
            py_compile.compile(str(path), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
            with self.assertRaises(ValueError): guard.verify_cache(directory, 'cd.py', os.geteuid())
            with self.assertRaises(ValueError):
                guard._replace(directory, 'cd.py', admission.CONTROLLER_SHA, after, os.geteuid())
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(list(directory.glob('.catalog-stage-*')))
