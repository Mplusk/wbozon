import os
import stat
import unittest
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import content_factory_catalog_invocation as invocation


class InvocationTests(unittest.TestCase):
    def setUp(self):
        self.epoch = 'a' * 32
        self.directory = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
        self.link = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=0)
        self.cgroup = '0::/system.slice/3dprinta-portal.service\n'

    def verify(self, *, target=None, cgroup=None, link=None, directory=None, env=None):
        def lstat(path):
            return (link or self.link) if path == invocation._LINK else (directory or self.directory)
        with patch.dict(os.environ, {'INVOCATION_ID': self.epoch if env is None else env}), \
             patch.object(invocation.os, 'lstat', side_effect=lstat), \
             patch.object(invocation.os, 'readlink', return_value=self.epoch if target is None else target), \
             patch('builtins.open', return_value=StringIO(self.cgroup if cgroup is None else cgroup)):
            return invocation.current()

    def test_accepts_only_root_owned_matching_portal_invocation(self):
        self.assertEqual(self.verify(), self.epoch)
        self.assertIsNone(self.verify(target='b' * 32))
        self.assertIsNone(self.verify(env='not-an-invocation'))
        self.assertIsNone(self.verify(cgroup='0::/system.slice/other.service\n'))
        self.assertIsNone(self.verify(link=SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=1000)))
        self.assertIsNone(self.verify(directory=SimpleNamespace(st_mode=stat.S_IFDIR | 0o777, st_uid=0)))

    def test_rejects_change_during_inspection(self):
        def lstat(path): return self.link if path == invocation._LINK else self.directory
        with patch.dict(os.environ, {'INVOCATION_ID': self.epoch}), \
             patch.object(invocation.os, 'lstat', side_effect=lstat), \
             patch.object(invocation.os, 'readlink', side_effect=[self.epoch, 'b' * 32]), \
             patch('builtins.open', return_value=StringIO(self.cgroup)):
            self.assertIsNone(invocation.current())


if __name__ == '__main__':
    unittest.main()
