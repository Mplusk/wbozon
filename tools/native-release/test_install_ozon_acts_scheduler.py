from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

import install_ozon_acts_scheduler as installer


class SchedulerInstallerTests(unittest.TestCase):
    def test_units_match_reviewed_hashes(self):
        directory = Path(__file__).with_name('systemd')
        for name, expected in installer.UNITS.items():
            raw = (directory / name).read_bytes().replace(b'\r\n', b'\n')
            self.assertEqual(installer.digest(raw), expected)

    def test_environment_rejects_invalid_config(self):
        self.assertEqual(installer.environment({'host': 'example.test', 'port': 1234}),
                         b'OZON_ACTS_PORTAL_HOST=example.test\nOZON_ACTS_PORTAL_PORT=1234\n')
        for config in ({'host': 'example.test\nBAD=1', 'port': 1234},
                       {'host': 'example.test', 'port': True},
                       {'host': 'example.test', 'port': 0}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                installer.environment(config)

    @unittest.skipUnless(os.name == 'posix', 'atomic installation requires POSIX')
    def test_atomic_install_is_idempotent_and_refuses_conflicts(self):
        with TemporaryDirectory() as folder, patch.object(installer, 'read_root_file', side_effect=lambda p: p.read_bytes()):
            path = Path(folder) / 'unit'
            installer.install_once(path, b'approved')
            installer.install_once(path, b'approved')
            self.assertEqual(path.read_bytes(), b'approved')
            with self.assertRaises(ValueError):
                installer.install_once(path, b'other')
            self.assertEqual(path.read_bytes(), b'approved')


if __name__ == '__main__':
    unittest.main()
