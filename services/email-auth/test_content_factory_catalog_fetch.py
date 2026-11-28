import json
import subprocess
import unittest
from unittest.mock import patch

import content_factory_catalog_fetch as fetcher


class FakeProcess:
    def __init__(self, output=b'["gpt-test"]', code=0, hangs=False):
        self.output, self.returncode, self.hangs = output, code, hangs
        self.killed = False; self.calls = []
    def communicate(self, data=None, timeout=None):
        self.calls.append((data, timeout))
        if self.hangs and not self.killed:
            raise subprocess.TimeoutExpired('synthetic', timeout)
        return self.output, None
    def kill(self): self.killed = True
    def poll(self): return None if self.hangs and not self.killed else self.returncode


class FetchTests(unittest.TestCase):
    def run_fetch(self, process, key='synthetic-secret-value'):
        with patch.object(fetcher.sys, 'platform', 'linux'), patch.object(fetcher.subprocess, 'Popen', return_value=process) as popen:
            result = fetcher.fetch('openai', key)
            return result, popen.call_args

    def test_key_is_only_on_stdin_and_result_is_limited(self):
        process = FakeProcess()
        result, args = self.run_fetch(process)
        self.assertEqual(result, ['gpt-test'])
        self.assertNotIn('synthetic-secret-value', repr(args))
        self.assertNotIn('synthetic-secret-value', repr(process.calls[0][1:]))
        self.assertEqual(json.loads(process.calls[0][0])['key'], 'synthetic-secret-value')
        self.assertEqual(args.kwargs['stderr'], subprocess.DEVNULL)
        self.assertTrue(args.kwargs['close_fds'])
        self.assertEqual(args.kwargs['env'], {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})

    def test_timeout_kills_and_reaps_without_leaking_error(self):
        process = FakeProcess(hangs=True)
        with self.assertRaisesRegex(RuntimeError, '^Catalog unavailable$'):
            self.run_fetch(process)
        self.assertTrue(process.killed)
        self.assertEqual(len(process.calls), 2)

    def test_rejects_reflected_fragment_and_oversized_output(self):
        for data in (b'["model-thetic-s"]', b'x' * 524289, b'{bad', b'[]'):
            with self.subTest(), self.assertRaisesRegex(RuntimeError, '^Catalog unavailable$'):
                self.run_fetch(FakeProcess(output=data))


if __name__ == '__main__': unittest.main()
