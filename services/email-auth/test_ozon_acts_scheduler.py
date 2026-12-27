import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import ozon_acts_scheduler


class FakeResponse:
    status = 200
    def read(self, _limit):
        return b'{"status":"idle"}'


class FakeConnection:
    def __init__(self, host, port, timeout):
        self.address = host, port, timeout
        self.requested = None
    def request(self, method, path, body, headers):
        self.requested = method, path, json.loads(body), headers
    def getresponse(self):
        return FakeResponse()
    def close(self):
        pass


class SchedulerTests(unittest.TestCase):
    def test_sends_only_the_local_authenticated_tick(self):
        with TemporaryDirectory() as folder:
            (Path(folder) / "bridge-token").write_text("a" * 43)
            env = {"CREDENTIALS_DIRECTORY": folder, "OZON_ACTS_PORTAL_HOST": "example.test",
                   "OZON_ACTS_PORTAL_PORT": "12345"}
            with patch.dict("os.environ", env, clear=True), patch("ozon_acts_scheduler.http.client.HTTPConnection",
                                                                   side_effect=FakeConnection) as factory:
                ozon_acts_scheduler.main()
            self.assertEqual(factory.call_args.args, ("127.0.0.1", 12345))
            self.assertEqual(factory.call_args.kwargs, {"timeout": 8})

    def test_rejects_missing_credentials_and_invalid_destination(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(ValueError, "credential"):
                ozon_acts_scheduler.main()
        with TemporaryDirectory() as folder:
            (Path(folder) / "bridge-token").write_text("a" * 43)
            env = {"CREDENTIALS_DIRECTORY": folder, "OZON_ACTS_PORTAL_HOST": "host:80",
                   "OZON_ACTS_PORTAL_PORT": "12345"}
            with patch.dict("os.environ", env, clear=True):
                with self.assertRaisesRegex(ValueError, "configuration"):
                    ozon_acts_scheduler.main()


if __name__ == "__main__":
    unittest.main()
