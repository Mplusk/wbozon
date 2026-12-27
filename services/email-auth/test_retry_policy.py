import io
import time
import unittest
import urllib.error
from unittest.mock import Mock, patch

import market_transport
import retry_policy


class Response(io.BytesIO):
    status = 200
    def __enter__(self):
        return self
    def __exit__(self, *_):
        self.close()


class RetryTests(unittest.TestCase):
    def test_delays_increase_with_jitter_and_honour_provider(self):
        values = [retry_policy.next_delay(i, random_value=0.5) for i in range(3)]
        self.assertEqual(values, [2, 3, 5])
        self.assertIsNone(retry_policy.next_delay(3))
        self.assertEqual(retry_policy.next_delay(0, 90, random_value=1), 90)
        self.assertLess(retry_policy.next_delay(0, random_value=0), retry_policy.next_delay(0, random_value=1))

    def wire(self, responses):
        obj = market_transport.Wire.__new__(market_transport.Wire)
        obj.provider = "ozon"
        obj.creds = {"client_id":"10","api_key":"synthetic"}
        obj.scope = "test"
        obj.deadline = time.monotonic() + 30
        obj.token = None
        obj.gate_dir = "test"
        obj.fetch_times = []
        obj.opener = Mock()
        obj.opener.open.side_effect = responses
        obj.wait = Mock(return_value=True)
        obj._admit = Mock()
        obj._existing_job = Mock(return_value=None)
        obj._submission_locks = Mock(return_value=[])
        obj._reserve_submission = Mock()
        return obj

    @staticmethod
    def provider(_directory, _provider, _creds, _request, send, **kwargs):
        if kwargs.get("before_send"):
            kwargs["before_send"]()
        return send()

    def test_read_503_retries_then_succeeds_with_bounded_delay(self):
        err = urllib.error.HTTPError("",503,"offline",{},None)
        wire = self.wire([err, Response(b'{"ok":true}')])
        with patch("market_transport.market_cooldown.request",side_effect=self.provider), \
                patch("retry_policy.random.random",return_value=0):
            result = wire("POST","https://api-seller.ozon.ru/v1/seller/info",body={})
        self.assertEqual(result,{"ok":True})
        self.assertEqual(wire.opener.open.call_count,2)
        wire.wait.assert_called_once_with(1)

    def test_read_408_retries_then_succeeds_with_bounded_delay(self):
        error = urllib.error.HTTPError("", 408, "timeout", {}, None)
        wire = self.wire([error, Response(b'{"ok":true}')])
        with patch("market_transport.market_cooldown.request", side_effect=self.provider), \
                patch("retry_policy.random.random", return_value=0):
            result = wire("POST", "https://api-seller.ozon.ru/v1/seller/info", body={})
        self.assertEqual(result, {"ok": True})
        self.assertEqual(wire.opener.open.call_count, 2)
        wire.wait.assert_called_once_with(1)

    def test_permissions_long_retry_and_create_are_not_retried(self):
        for status, headers, job in ((403,{},False),(503,{"Retry-After":"100"},False),
                                     (408,{"Retry-After":"100"},False),(503,{},True),(408,{},True)):
            with self.subTest(status=status,job=job):
                wire=self.wire([urllib.error.HTTPError("",status,"refused",headers,None)])
                with patch("market_transport.market_cooldown.request",side_effect=self.provider):
                    with self.assertRaises(urllib.error.HTTPError):
                        wire("POST","https://api-seller.ozon.ru/v1/seller/info",body={},job=job)
                self.assertEqual(wire.opener.open.call_count,1)
                wire.wait.assert_not_called()

    def test_ambiguous_timeout_is_not_retried(self):
        wire=self.wire([TimeoutError("uncertain")])
        with patch("market_transport.market_cooldown.request",side_effect=self.provider):
            with self.assertRaises(TimeoutError):
                wire("POST","https://api-seller.ozon.ru/v1/seller/info",body={})
        self.assertEqual(wire.opener.open.call_count,1)
        wire.wait.assert_not_called()

    def test_background_scheduler_has_only_one_transport_attempt(self):
        wire=self.wire([urllib.error.HTTPError("",503,"offline",{},None)])
        with retry_policy.scheduled_dispatch(), patch("market_transport.market_cooldown.request",side_effect=self.provider):
            with self.assertRaises(urllib.error.HTTPError):
                wire("POST","https://api-seller.ozon.ru/v1/seller/info",body={})
        self.assertEqual(wire.opener.open.call_count,1)
        wire.wait.assert_not_called()

    def test_shared_read_policy_honours_retry_after_without_shortening(self):
        error=urllib.error.HTTPError("",429,"limited",{"Retry-After":"2"},None)
        error.retry_after_seconds=2
        request=Mock(side_effect=[error,"ok"])
        with patch("retry_policy.time.sleep") as sleep, patch("retry_policy.random.random",return_value=0.5):
            result=retry_policy.read_request(request,time.monotonic()+30)
        self.assertEqual(result,"ok")
        self.assertEqual(request.call_count,2)
        self.assertGreaterEqual(sleep.call_args.args[0],2)

    def test_shared_read_policy_retries_408_only_for_a_confirmed_read(self):
        error = urllib.error.HTTPError("", 408, "timeout", {}, None)
        request = Mock(side_effect=[error, "ok"])
        with patch("retry_policy.time.sleep") as sleep, patch("retry_policy.random.random", return_value=0):
            self.assertEqual(retry_policy.read_request(request, time.monotonic() + 30), "ok")
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(1)
