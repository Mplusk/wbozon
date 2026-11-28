import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('catalog_trigger', Path(__file__).with_name('trigger.py'))
trigger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trigger)


class FakeConnection:
    calls = []
    status = 204
    def __init__(self, host, port, *, timeout):
        self.calls.append(('connect', host, port, timeout))
    def request(self, method, path, *, body, headers):
        self.calls.append(('request', method, path, body, headers))
    def getresponse(self):
        return type('Response', (), {'status': self.status})()
    def close(self):
        self.calls.append(('close',))


class TriggerTests(unittest.TestCase):
    def setUp(self):
        FakeConnection.calls = []
        FakeConnection.status = 204

    def test_fixed_loopback_and_header_authentication(self):
        token = 'a' * 43
        self.assertTrue(trigger.trigger(token, connection_factory=FakeConnection))
        self.assertEqual(FakeConnection.calls[0], ('connect', '127.0.0.1', 18731, 27))
        _, method, path, body, headers = FakeConnection.calls[1]
        self.assertEqual((method, path, body), ('POST', trigger._PATH, b''))
        self.assertEqual(headers['Authorization'], 'Bearer ' + token)
        self.assertNotIn(token, path)
        self.assertEqual(FakeConnection.calls[-1], ('close',))

    def test_non_204_is_failure_and_connection_closed(self):
        FakeConnection.status = 503
        self.assertFalse(trigger.trigger('a' * 43, connection_factory=FakeConnection))
        self.assertEqual(FakeConnection.calls[-1], ('close',))

    @unittest.skipUnless(hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'O_CLOEXEC'), 'POSIX credential semantics')
    def test_read_token_requires_exact_regular_file(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory, 'cf-catalog-token')
            path.write_bytes(b'a' * 43)
            self.assertEqual(trigger.read_token(directory), 'a' * 43)
            path.write_bytes(b'a' * 44)
            with self.assertRaises(ValueError):
                trigger.read_token(directory)
            path.unlink()
            path.symlink_to(Path(directory, 'missing'))
            with self.assertRaises(OSError):
                trigger.read_token(directory)


if __name__ == '__main__':
    unittest.main()
