"""Synthetic checks for the restore-specific portal stop barrier."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import release_host


class PortalQuiescenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'cgroup.controllers').write_text('cpu memory')
        self.unit = 'fixture-portal.service'
        self.tree = self.root / 'system.slice' / self.unit
        self.tree.mkdir(parents=True)
        (self.tree / 'cgroup.procs').write_text('')
        self.host = release_host.Host.__new__(release_host.Host)
        self.host.unit = self.unit
        self.host.settled = lambda: None
        self.state = {'ActiveState': 'inactive', 'MainPID': '0', 'ControlGroup': '',
                      'InvocationID': 'fixture', 'SubState': 'dead'}
        self.host.props = lambda: dict(self.state)

    def run_check(self):
        real_path = Path
        def path(value):
            return self.root if value == '/sys/fs/cgroup' else real_path(value)
        with patch.object(release_host, 'Path', side_effect=path), \
                patch.object(release_host, 'unit_properties', return_value={'Slice': 'system.slice'}):
            self.host.portal_quiescent()

    def test_empty_tree_and_nested_empty_group(self):
        child = self.tree / 'child'
        child.mkdir()
        (child / 'cgroup.procs').write_text('')
        self.run_check()

    def test_nested_process_refused(self):
        child = self.tree / 'child'
        child.mkdir()
        (child / 'cgroup.procs').write_text('123')
        with self.assertRaises(release_host.ReleaseError): self.run_check()

    def test_inactive_properties_are_required(self):
        for field, value in (('ActiveState', 'failed'), ('MainPID', '12'),
                             ('ControlGroup', '/other.slice/fixture.service')):
            with self.subTest(field=field):
                original = self.state[field]
                self.state[field] = value
                with self.assertRaises(release_host.ReleaseError): self.run_check()
                self.state[field] = original

    def test_unreadable_or_absent_procs_is_not_empty(self):
        (self.tree / 'cgroup.procs').unlink()
        with self.assertRaises(release_host.ReleaseError): self.run_check()

    def test_missing_v2_refused(self):
        (self.root / 'cgroup.controllers').unlink()
        with self.assertRaises(release_host.ReleaseError): self.run_check()

    def test_concurrent_state_change_refused(self):
        states = iter((dict(self.state), {**self.state, 'ActiveState': 'active'}))
        self.host.props = lambda: next(states)
        with self.assertRaises(release_host.ReleaseError): self.run_check()


if __name__ == '__main__':
    unittest.main()
