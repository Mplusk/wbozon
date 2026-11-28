import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import controller_upgrade as upgrade


class ControllerUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.installed = self.base / 'installed'
        self.stage = self.base / 'stage'
        self.installed.mkdir()
        self.stage.mkdir()
        self.old = (b'old_restore = True\n', b'old_cd = True\n')
        self.new = (b'new_restore_controller = True\n', b'new_cd_controller = True\n')
        for name, old, new in zip(upgrade.NAMES, self.old, self.new):
            (self.installed / name).write_bytes(old)
            (self.installed / name).chmod(0o644)
            (self.stage / name).write_bytes(new)
            (self.stage / name).chmod(0o600)
        patches = patch.multiple(upgrade, OLD=tuple(map(upgrade.digest, self.old)),
                                  NEW=tuple(map(upgrade.digest, self.new)))
        patches.start()
        self.addCleanup(patches.stop)

    def run_upgrade(self, drain=lambda: None):
        upgrade.transition(self.installed, self.stage, validate=lambda: None, drain=drain)

    def read_pair(self):
        return tuple((self.installed / name).read_bytes() for name in upgrade.NAMES)

    def test_broker_drain_and_resume(self):
        def busy():
            self.assertEqual(self.read_pair(), (self.new[0], self.old[1]))
            raise TimeoutError()
        with self.assertRaises(TimeoutError):
            self.run_upgrade(busy)
        self.run_upgrade()
        self.assertEqual(self.read_pair(), self.new)
        self.run_upgrade(drain=self.fail)

    def interrupted(self, name):
        original = upgrade._replace
        def terminate_after(*args):
            original(*args)
            if args[1] == name:
                os._exit(75)
        pid = os.fork()
        if not pid:
            try:
                with patch.object(upgrade, '_replace', terminate_after):
                    self.run_upgrade()
            finally:
                os._exit(5)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 75)
        self.assertEqual(self.read_pair(), self.new if name == upgrade.NAMES[1] else (self.new[0], self.old[1]))
        self.run_upgrade()
        self.assertEqual(self.read_pair(), self.new)

    def test_process_loss_after_restore_rename(self):
        self.interrupted(upgrade.NAMES[0])

    def test_process_loss_after_cd_rename(self):
        self.interrupted(upgrade.NAMES[1])

    def test_recovery_rejects_unknown_file(self):
        (self.installed / upgrade.NAMES[1]).write_text('unknown')
        with self.assertRaises(ValueError):
            self.run_upgrade()
        self.assertEqual(self.read_pair()[0], self.old[0])

    def test_revalidation_failure_holds_back_catalog(self):
        calls = iter((True, False))
        def validate():
            if not next(calls):
                raise ValueError('synthetic release changed')
        with self.assertRaises(ValueError):
            upgrade.transition(self.installed, self.stage, validate=validate, drain=lambda: None)
        self.assertEqual(self.read_pair(), (self.new[0], self.old[1]))

    def test_proc_matches_broker_and_descendant_only(self):
        groups = ('0::/system.slice/wbozon-restore@7-aa.service\n',
                  '0::/system.slice/wbozon-restore@8-bb.service/workers\n',
                  '0::/system.slice/unrelated.service\n')
        proc = self.base / 'proc'
        proc.mkdir()
        for number, membership in enumerate(groups, start=1):
            path = proc / str(number)
            path.mkdir()
            (path / 'cgroup').write_text(membership)
        self.assertEqual(upgrade.broker_processes(proc), {'1', '2'})
        with self.assertRaises(ValueError):
            upgrade.drain_brokers(proc, timeout=0)


if __name__ == '__main__':
    unittest.main()
