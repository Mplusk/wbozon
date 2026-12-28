import email.utils
import io
from email.message import Message
import base64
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
import market_transport
import ozon_account_quota
import ozon_act_runtime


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

    def test_http_408_is_recorded_as_transient(self):
        quota = ozon_account_quota.Quota(self.directory, self.first, activate=True)
        quota.observe('https://api-seller.ozon.ru/v1/seller/info', 'permanent_error', status=408)
        with closing(sqlite3.connect(quota.path)) as db:
            row = db.execute('SELECT outcome,http_status FROM ozon_request_events').fetchone()
        self.assertEqual(row, ('transport_error', 408))

    def test_ozon_trace_id_is_recorded_without_credentials(self):
        request = urllib.request.Request('https://api-seller.ozon.ru/v1/supply-order/act/summary/get')
        headers = Message()
        headers['Retry-After'] = '1'
        headers['x-o3-trace-id'] = 'synthetic-trace-abc'
        def rejected():
            raise urllib.error.HTTPError(request.full_url, 429, 'limited', headers, None)
        with self.assertRaises(urllib.error.HTTPError):
            market_cooldown.request(self.directory, 'ozon', self.first, request, rejected, read_recovery=True)
        quota = ozon_account_quota.Quota(self.directory, self.first)
        with closing(sqlite3.connect(quota.path)) as db:
            row = db.execute('SELECT outcome,correlation_id FROM ozon_request_events').fetchone()
        self.assertEqual(row, ('provider_429', 'synthetic-trace-abc'))
        self.assertNotIn(self.first['api_key'], str(row))

    def test_activation_is_sticky_for_a_compatible_rollback(self):
        bridge = ozon_account_quota.Quota(self.directory, self.first, activate=False)
        self.assertFalse(bridge.enabled)
        candidate = ozon_account_quota.Quota(self.directory, self.first, activate=True)
        self.assertTrue(candidate.enabled)
        rolled_back = ozon_account_quota.Quota(self.directory, self.first, activate=False)
        self.assertTrue(rolled_back.enabled)
        marker = Path(self.directory).parent / ".ozon-account-quota-v1"
        marker.write_text("altered")
        with self.assertRaises(finance_gate.GateError):
            ozon_account_quota.Quota(self.directory, self.first, activate=False)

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

    def test_429_slows_the_account_and_five_successes_gradually_restore_it(self):
        class Clock:
            now, tick = 1700000000.0, 100.0
            @classmethod
            def time(cls): return cls.now
            @classmethod
            def monotonic(cls): return cls.tick
        env = {'MCP_OZON_ACCOUNT_INTERVAL': '1', 'MCP_OZON_ACCOUNT_BURST': '10',
               'MCP_OZON_ACCOUNT_BACKOFF_MAX': '16'}
        with patch.dict('os.environ', env), patch.object(ozon_account_quota, 'time', Clock), \
                patch.object(finance_gate, '_boot_identity', return_value='a' * 64):
            quota = ozon_account_quota.Quota(self.directory, self.first)
            other = ozon_account_quota.Quota(self.directory, self.second)
            self.assertEqual(quota.record_429({'Retry-After': '1'}), 2)
            self.assertEqual(quota.effective_interval(), 2)
            self.assertEqual(other.effective_interval(), 1)
            Clock.now += 1
            Clock.tick += 1
            self.assertGreater(quota.reserve(), 0)
            Clock.now += 1.1
            Clock.tick += 1.1
            self.assertEqual(quota.reserve(), 0)
            for _ in range(4):
                quota.observe('https://api-seller.ozon.ru/v1/seller/info', 'success', status=200)
            self.assertEqual(quota.effective_interval(), 2)
            quota.observe('https://api-seller.ozon.ru/v1/seller/info', 'transport_error')
            quota.observe('https://api-seller.ozon.ru/v1/seller/info', 'success', status=200)
            self.assertEqual(quota.effective_interval(), 2)
            for _ in range(4):
                quota.observe('https://api-seller.ozon.ru/v1/seller/info', 'success', status=200)
            self.assertEqual(quota.effective_interval(), 1)

    def test_adaptive_interval_includes_recent_429s_from_an_older_release(self):
        env = {'MCP_OZON_ACCOUNT_INTERVAL': '1', 'MCP_OZON_ACCOUNT_BACKOFF_MAX': '16'}
        with patch.dict('os.environ', env):
            quota = ozon_account_quota.Quota(self.directory, self.first)
            for _ in range(4):
                quota.observe('https://api-seller.ozon.ru/v1/seller/info', 'provider_429', status=429)
            self.assertGreaterEqual(quota.record_429({'Retry-After': '1'}), 16)
            self.assertEqual(quota.effective_interval(), 16)

    def test_act_methods_share_pause_without_starving_other_reads(self):
        now = [1700000000.]
        sent = []
        summary, product = [urllib.request.Request('https://api-seller.ozon.ru' + p)
                            for p in ozon_account_quota.ACT_METHODS]
        info = urllib.request.Request('https://api-seller.ozon.ru/v1/seller/info')
        rotated = dict(self.first, api_key='replacement')
        def request(req, *, reject=False, creds=None):
            def send():
                sent.append(req.full_url)
                headers = Message()
                headers['ratelimit-remaining'] = '0' if reject else '1'
                if reject:
                    headers['Retry-After'] = '1'
                    raise urllib.error.HTTPError(req.full_url, 429, 'limited', headers, None)
                result = Response()
                result.status, result.headers = 200, headers
                return result
            with market_cooldown.request(self.directory, 'ozon', creds or self.first,
                                         req, send, read_recovery=True):
                pass
        with patch.object(time, 'time', side_effect=lambda:now[0]), \
             patch.object(time, 'monotonic', side_effect=lambda:now[0]), \
             patch.object(finance_gate, '_boot_identity', return_value='a' * 64), \
             patch('ozon_act_policy.random.random', return_value=1):
            with self.assertRaises(urllib.error.HTTPError) as rejected:
                request(summary, reject=True)
            self.assertEqual(rejected.exception.retry_after_seconds, 60)
            rejected.exception.close()
            now[0] += 2
            request(info)
            request(product, creds=self.second)
            with self.assertRaises(market_cooldown.MethodLimited) as local:
                request(product, creds=rotated)
            self.assertEqual(local.exception.retry_after_seconds, 58)
            self.assertEqual(len(sent), 3)
            quota = ozon_account_quota.Quota(self.directory, rotated)
            state = quota.act_status()
            self.assertEqual(state['consecutive_429'], 1)
            self.assertTrue(state['ratelimit_remaining_zero'])
            self.assertEqual(state['provider_retry_after_seconds'], 1)
            self.assertEqual(state['group_wait_seconds'], 58)
            now[0] += 58
            with self.assertRaises(urllib.error.HTTPError) as second:
                request(product, reject=True)
            self.assertEqual(second.exception.retry_after_seconds, 120)
            second.exception.close()
            quota.observe(summary.full_url, 'fresh_cache', source='fresh_cache', network_attempt=False)
            self.assertEqual(quota.act_status()['consecutive_429'], 2)
            now[0] += 121
            request(summary)
            self.assertEqual(quota.act_status()['consecutive_429'], 0)
            self.assertEqual(quota.check(acts=True), 0)

    def test_act_group_backfills_only_network_rejections_since_last_success(self):
        quota = ozon_account_quota.Quota(self.directory, self.first)
        method = ozon_account_quota.ACT_METHODS[0]
        url = 'https://api-seller.ozon.ru' + method
        for outcome in ('provider_429', 'success', 'provider_429', 'local_limiter', 'provider_429'):
            quota.observe(url, outcome, network_attempt=outcome != 'local_limiter')
        quota.observe('https://api-seller.ozon.ru/v3/product/list', 'success')
        with patch('ozon_act_policy.random.random', return_value=1):
            self.assertEqual(quota.record_429({'Retry-After': '2'}, act_method=method), 240)
        self.assertEqual(quota.act_status()['consecutive_429'], 3)
        self.assertGreaterEqual(quota.record_429({'Retry-After': '7200'}, act_method=method), 7200)
        self.assertGreaterEqual(quota.check(acts=True), 7199)

    def test_zero_remaining_on_success_and_invalid_settings(self):
        quota = ozon_account_quota.Quota(self.directory, self.first)
        quota.act_success(ozon_account_quota.ACT_METHODS[1], {'ratelimit-remaining': '0'})
        self.assertGreaterEqual(quota.check(acts=True), 59)
        self.assertEqual(quota.check(), 0)
        self.assertEqual(quota.act_status()['last_http_status'], 200)
        self.assertIsNone(ozon_account_quota.remaining_empty({'Ratelimit-Remaining': 'unknown'}))
        with patch.dict('os.environ', {'MCP_OZON_ACT_THROTTLE_BASE': '600', 'MCP_OZON_ACT_THROTTLE_MAX': '59'}):
            with self.assertRaises(ValueError):
                quota.act_success(ozon_account_quota.ACT_METHODS[0], {})

    def test_successful_final_slot_also_paces_legacy_wire_after_rollback(self):
        wire = market_transport.Wire('ozon', self.first, self.directory, time.monotonic() + 30)
        response = io.BytesIO(b'{"supplies_acts":[]}')
        response.status, response.headers = 200, {'Ratelimit-Remaining': '0'}
        root = 'https://api-seller.ozon.ru'
        summary, product = ozon_account_quota.ACT_METHODS
        with patch.object(wire.opener, 'open', return_value=response) as opener:
            wire('POST', root + summary, body={'order_id': 123})
            with wire.db() as db:
                # Simulate the previous service, unaware of the new table.
                db.execute("DELETE FROM ozon_act_throttle")
            with self.assertRaises(market_cooldown.MethodLimited) as blocked:
                wire('POST', root + product, body={'supply_id': 345})
            self.assertGreaterEqual(blocked.exception.retry_after_seconds, 59)
            self.assertEqual(opener.call_count, 1)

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
        with patch.dict('os.environ', {'MCP_OZON_EVENT_RETENTION_DAYS': '0'}):
            with self.assertRaises(ValueError):
                ozon_account_quota.Quota(self.directory, self.first)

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

    def test_audit_distinguishes_provider_limit_from_local_wait_without_secrets(self):
        url = "https://api-seller.ozon.ru/v1/supply-order/act/summary/get"
        req = urllib.request.Request(url, data=b'{"order_id":"42"}', method='POST')
        task, key = 'mcpact_' + 'a' * 32, base64.b64encode(b'k' * 32).decode('ascii')
        def rejected():
            raise urllib.error.HTTPError(url, 429, 'limited',
                {'Retry-After': '30', 'X-Request-Id': 'trace-123'}, None)
        with ozon_act_runtime.worker(task, key):
            with self.assertRaises(urllib.error.HTTPError):
                market_cooldown.request(self.directory, 'ozon', self.first, req, rejected, read_recovery=True)
            with self.assertRaises(market_cooldown.MethodLimited):
                market_cooldown.request(self.directory, 'ozon', self.first, req,
                    lambda: self.fail('Local wait must not call the network'), read_recovery=True)
        quota = ozon_account_quota.Quota(self.directory, self.first)
        with closing(sqlite3.connect(quota.path)) as db:
            rows = db.execute('SELECT outcome,http_status,correlation_id,task,order_id,source,network_attempt,attempt '
                              'FROM ozon_request_events ORDER BY rowid').fetchall()
        self.assertEqual(rows[0], ('provider_429', 429, 'trace-123', task, '42', 'ozon', 1, 1))
        self.assertEqual(rows[1], ('local_limiter', None, None, task, '42', 'local_limiter', 0, None))
        self.assertNotIn(self.first['api_key'].encode(), Path(quota.path).read_bytes())

    def test_success_and_cache_events_are_recorded_once(self):
        url = 'https://api-seller.ozon.ru/v1/supply-order/act/summary/get'
        req = urllib.request.Request(url, data=b'{"order_id":"42"}', method='POST')
        response = Response()
        response.status, response.headers = 200, {'X-Request-Id': 'synthetic-trace'}
        lease = market_cooldown.request(self.directory, 'ozon', self.first, req,
                                       lambda: response, read_recovery=True)
        lease.close()
        lease.close()
        wire = market_transport.Wire('ozon', self.first, self.directory, time.monotonic() + 30)
        cache_key = wire._key('POST', url, None, {'order_id': 42})
        wire.store(cache_key, b'{"supplies_acts":[]}', 300)
        self.assertEqual(wire('POST', url, body={'order_id': 42}), {'supplies_acts': []})
        quota = ozon_account_quota.Quota(self.directory, self.first)
        with closing(sqlite3.connect(quota.path)) as db:
            rows = db.execute('SELECT outcome,http_status,source,network_attempt FROM ozon_request_events '
                              'ORDER BY rowid').fetchall()
        self.assertEqual(rows, [('success', 200, 'ozon', 1), ('fresh_cache', None, 'fresh_cache', 0)])

    def test_audit_drops_secret_identifiers_and_prunes_old_events(self):
        quota = ozon_account_quota.Quota(self.directory, self.first)
        url = 'https://api-seller.ozon.ru/v1/supply-order/act/product/get'
        with patch('ozon_account_quota.time.time', return_value=1000):
            quota.observe(url, 'provider_429', status=429, retry_after=30,
                          correlation_id=self.first['api_key'], order_id=self.first['api_key'])
        with closing(sqlite3.connect(quota.path)) as db:
            row = db.execute('SELECT correlation_id,order_id FROM ozon_request_events').fetchone()
        self.assertEqual(row, (None, None))
        self.assertNotIn(self.first['api_key'].encode(), Path(quota.path).read_bytes())
        with patch.dict('os.environ', {'MCP_OZON_EVENT_RETENTION_DAYS': '1'}), \
             patch('ozon_account_quota.time.time', return_value=1000 + 86401):
            later = ozon_account_quota.Quota(self.directory, self.first)
            later.observe(url, 'success', status=200)
        with closing(sqlite3.connect(quota.path)) as db:
            self.assertEqual(db.execute('SELECT outcome FROM ozon_request_events').fetchall(), [('success',)])


if __name__ == "__main__":
    unittest.main()
