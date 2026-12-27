import email.utils
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import sqlite3
from contextlib import closing

import finance_gate
import market_cooldown
import ozon_account_quota


class Response:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def close(self):
        pass


class AccountQuotaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = str(Path(self.tmp.name, "finance"))
        self.first = {"client_id": "100", "api_key": "sample-alpha"}
        self.second = {"client_id": "200", "api_key": "sample-beta"}
        ozon_account_quota.Quota(self.directory, self.first, activate=True)

    def test_retry_after_seconds_http_date_and_invalid_values(self):
        now = 1700000000
        target = email.utils.formatdate(now + 90, usegmt=True)
        server = email.utils.formatdate(now - 5, usegmt=True)
        self.assertEqual(ozon_account_quota.retry_delay({"Retry-After": "30"}, now), 30)
        self.assertEqual(ozon_account_quota.retry_delay({"Retry-After": target}, now), 90)
        self.assertEqual(ozon_account_quota.retry_delay({"Retry-After": target, "Date": server}, now), 95)
        self.assertEqual(ozon_account_quota.retry_delay({"Retry-After": "3000000000"}, now), 3000000000)
        for value in ("0", "invalid", "", None):
            headers = {} if value is None else {"Retry-After": value}
            self.assertEqual(ozon_account_quota.retry_delay(headers, now), 60)

    def test_activation_is_sticky_for_a_compatible_rollback(self):
        with TemporaryDirectory() as folder:
            directory = str(Path(folder, "finance"))
            bridge = ozon_account_quota.Quota(directory, self.first, activate=False)
            self.assertFalse(bridge.enabled)
            candidate = ozon_account_quota.Quota(directory, self.first, activate=True)
            self.assertTrue(candidate.enabled)
            rolled_back = ozon_account_quota.Quota(directory, self.first, activate=False)
            self.assertTrue(rolled_back.enabled)
            marker = Path(directory).parent / ".ozon-account-quota-v1"
            marker.write_text("altered")
            with self.assertRaises(finance_gate.GateError):
                ozon_account_quota.Quota(directory, self.first, activate=False)

    def test_bridge_does_not_activate_the_new_scope_on_its_own(self):
        with TemporaryDirectory() as folder:
            directory = str(Path(folder, "finance"))
            first = urllib.request.Request("https://api-seller.ozon.ru/v1/supply-order/act/summary/get")
            other = urllib.request.Request("https://api-seller.ozon.ru/v1/seller/info")
            def rejected():
                raise urllib.error.HTTPError(first.full_url, 429, "limited", {"Retry-After": "30"}, None)
            with self.assertRaises(urllib.error.HTTPError):
                market_cooldown.request(directory, "ozon", self.first, first, rejected, read_recovery=True)
            self.assertFalse((Path(folder) / ".ozon-account-quota-v1").exists())
            with market_cooldown.request(directory, "ozon", self.first, other, lambda: Response(), read_recovery=True):
                pass

    def test_bridge_after_activation_preserves_cooldown_for_other_methods(self):
        with TemporaryDirectory() as folder:
            directory = str(Path(folder, "finance"))
            candidate = ozon_account_quota.Quota(directory, self.first, activate=True)
            candidate.record_429({"Retry-After": "30"})
            request = urllib.request.Request("https://api-seller.ozon.ru/v1/seller/info")
            network_calls = []
            with self.assertRaises(finance_gate.GateError):
                market_cooldown.request(directory, "ozon", self.first, request,
                                        lambda: network_calls.append(True), read_recovery=True)
            self.assertEqual(network_calls, [])
            self.assertGreaterEqual(ozon_account_quota.Quota(directory, self.first, activate=False).check(), 29)

    def test_atomic_last_slot_and_account_isolation(self):
        barrier = threading.Barrier(12)
        quota = ozon_account_quota.Quota(self.directory, self.first)
        def reserve(_):
            barrier.wait()
            return quota.reserve()
        with patch.dict("os.environ", {"MCP_OZON_ACCOUNT_INTERVAL": "30", "MCP_OZON_ACCOUNT_BURST": "1"}):
            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(reserve, range(12)))
            other = ozon_account_quota.Quota(self.directory, self.second)
            self.assertEqual(results.count(0), 1)
            self.assertEqual(other.reserve(), 0)
            self.assertTrue(all(v is not None and v >= 1 for v in results if v != 0))

    def test_interrupted_activation_can_be_retried(self):
        with TemporaryDirectory() as folder:
            directory = str(Path(folder, "finance"))
            with patch("ozon_account_quota.os.replace", side_effect=OSError("simulated interruption")):
                with self.assertRaises(finance_gate.GateError):
                    ozon_account_quota.Quota(directory, self.first, activate=True)
            self.assertFalse((Path(folder) / ".ozon-account-quota-v1").exists())
            self.assertTrue(ozon_account_quota.Quota(directory, self.first, activate=True).enabled)

    def test_longer_existing_cooldown_never_shortens(self):
        quota = ozon_account_quota.Quota(self.directory, self.first)
        quota.record_429({"Retry-After": "90"})
        quota.record_429({"Retry-After": "2"})
        self.assertGreaterEqual(quota.check(), 89)

    def test_invalid_config_is_rejected(self):
        quota = ozon_account_quota.Quota(self.directory, self.first)
        for value in ("nan", "-1", "0", "10000", "no"):
            with self.subTest(value=value), patch.dict("os.environ", {"MCP_OZON_ACCOUNT_INTERVAL": value}):
                with self.assertRaises(ValueError):
                    quota.reserve()

    def test_rate_limit_blocks_other_methods_without_an_extra_http_request(self):
        calls = []
        first = urllib.request.Request("https://api-seller.ozon.ru/v1/supply-order/act/summary/get")
        second = urllib.request.Request("https://api-seller.ozon.ru/v1/seller/info")
        def rejected():
            calls.append("sent")
            raise urllib.error.HTTPError(first.full_url, 429, "limited", {"Retry-After": "30"}, None)
        with self.assertRaises(urllib.error.HTTPError):
            market_cooldown.request(self.directory, "ozon", self.first, first, rejected, read_recovery=True)
        with self.assertRaises(market_cooldown.MethodLimited) as local:
            market_cooldown.request(self.directory, "ozon", self.first, second,
                                    lambda: calls.append("sent"), read_recovery=True)
        self.assertEqual(local.exception.reason, "cooldown")
        self.assertGreaterEqual(local.exception.retry_after_seconds, 29)
        self.assertEqual(calls, ["sent"])
        with market_cooldown.request(self.directory, "ozon", self.second, second,
                                     lambda: Response(), read_recovery=True):
            pass

    def test_account_semaphore_is_held_until_body_is_closed(self):
        req = urllib.request.Request("https://api-seller.ozon.ru/v1/seller/info")
        with market_cooldown.request(self.directory, "ozon", self.first, req,
                                     lambda: Response(), read_recovery=True):
            with self.assertRaises(market_cooldown.MethodLimited):
                market_cooldown.request(self.directory, "ozon", self.first, req,
                                        lambda: self.fail("second HTTP request was sent"), read_recovery=True)

    def test_large_retry_after_is_not_shortened(self):
        req = urllib.request.Request("https://api-seller.ozon.ru/v1/seller/info")
        def rejected():
            raise urllib.error.HTTPError(req.full_url, 429, "limited", {"Retry-After": "3000000000"}, None)
        with self.assertRaises(urllib.error.HTTPError):
            market_cooldown.request(self.directory, "ozon", self.first, req, rejected, read_recovery=True)
        self.assertGreaterEqual(ozon_account_quota.Quota(self.directory, self.first).check(), 2999999999)

    def test_provider_cooldown_survives_rollback_of_the_reports_database(self):
        first = urllib.request.Request("https://api-seller.ozon.ru/v1/supply-order/act/summary/get")
        other = urllib.request.Request("https://api-seller.ozon.ru/v1/seller/info")
        target = email.utils.formatdate(time.time() + 90, usegmt=True)
        def rejected():
            raise urllib.error.HTTPError(first.full_url, 429, "limited", {"Retry-After": target}, None)
        with self.assertRaises(urllib.error.HTTPError):
            market_cooldown.request(self.directory, "ozon", self.first, first, rejected, read_recovery=True)
        quota = ozon_account_quota.Quota(self.directory, self.first)
        with closing(sqlite3.connect(quota.path)) as db, db:
            db.execute("DELETE FROM ozon_account_quota")
        with self.assertRaises(market_cooldown.MethodLimited) as result:
            market_cooldown.request(self.directory, "ozon", self.first, other,
                                    lambda: self.fail("HTTP must stay blocked"), read_recovery=True)
        self.assertGreaterEqual(result.exception.retry_after_seconds, 88)

    def test_401_stops_the_key_until_it_is_rotated(self):
        first = urllib.request.Request("https://api-seller.ozon.ru/v1/supply-order/act/summary/get")
        other = urllib.request.Request("https://api-seller.ozon.ru/v1/seller/info")
        calls = []
        def rejected():
            calls.append("sent")
            raise urllib.error.HTTPError(first.full_url, 401, "denied", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            market_cooldown.request(self.directory, "ozon", self.first, first, rejected, read_recovery=True)
        with self.assertRaises(market_cooldown.AuthorizationRequired):
            market_cooldown.request(self.directory, "ozon", self.first, other,
                                    lambda: calls.append("unexpected"), read_recovery=True)
        self.assertEqual(calls, ["sent"])
        rotated = dict(self.first, api_key="synthetic-replacement")
        with market_cooldown.request(self.directory, "ozon", rotated, other, lambda: Response(), read_recovery=True):
            pass

    def test_403_does_not_block_unrelated_methods(self):
        first = urllib.request.Request("https://api-seller.ozon.ru/v1/question/list")
        other = urllib.request.Request("https://api-seller.ozon.ru/v1/seller/info")
        def rejected():
            raise urllib.error.HTTPError(first.full_url, 403, "denied", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            market_cooldown.request(self.directory, "ozon", self.first, first, rejected, read_recovery=True)
        with market_cooldown.request(self.directory, "ozon", self.first, other, lambda: Response(), read_recovery=True):
            pass

    def test_local_quota_does_not_become_an_upstream_429(self):
        req = urllib.request.Request("https://api-seller.ozon.ru/v1/seller/info")
        def local_limit():
            raise urllib.error.HTTPError("", 429, "local", {"Retry-After": "7"}, None)
        with self.assertRaises(market_cooldown.MethodLimited) as error:
            market_cooldown.request(self.directory, "ozon", self.first, req,
                                    lambda: self.fail("No network request is allowed"),
                                    before_send=local_limit, read_recovery=True)
        self.assertEqual((error.exception.reason, error.exception.retry_after_seconds), ("cooldown", 7))
        quota = ozon_account_quota.Quota(self.directory, self.first)
        with closing(sqlite3.connect(quota.path)) as db:
            rows = db.execute("SELECT outcome FROM ozon_account_metrics").fetchall()
        self.assertNotIn(("provider_429",), rows)


if __name__ == "__main__":
    unittest.main()
