from datetime import date
from contextlib import closing
import base64
import io
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
import urllib.error

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import finance_gate
import market_transport
import ozon_act_jobs
import ozon_act_runtime
import ozon_account_quota
import seller_ozon_views
import seller_views


class DurableAcceptanceJobs(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = str(Path(self.tmp.name, "finance"))
        self.credentials = {"client_id": "123", "api_key": "synthetic-key"}
        self.cipher = AESGCM(b"v" * 32)
        self.store = ozon_act_jobs.Store(self.directory, self.credentials, self.cipher)
        self.owner = "a" * 64
        self.query = {"date_from": "2026-12-01", "date_to": "2026-12-27", "mode": "details"}

    def test_deduplication_local_poll_and_owner_isolation(self):
        first = self.store.request(self.query, self.owner)
        second = self.store.request(self.query, self.owner)
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(first["status"], "pending")
        self.assertFalse(first["background_retry"])
        self.assertEqual(self.store.request({"task_id": first["task_id"]}, self.owner)["task_id"], first["task_id"])
        with self.assertRaises(ozon_act_jobs.InvalidTask):
            self.store.request({"task_id": first["task_id"]}, "b" * 64)
        with self.assertRaises(ozon_act_jobs.InvalidTask):
            self.store.request({"task_id": first["task_id"], "date_from": "2026-12-02",
                                "date_to": "2026-12-27"}, self.owner)
        other = ozon_act_jobs.Store(self.directory, {"client_id": "456", "api_key": "another"}, self.cipher)
        with self.assertRaises(ozon_act_jobs.InvalidTask):
            other.request({"task_id": first["task_id"]}, self.owner)

    def test_lease_recovery_rejects_late_old_worker(self):
        with patch("ozon_act_jobs.time.time") as clock, patch("ozon_act_jobs.time.monotonic") as monotonic:
            clock.return_value = 1000
            monotonic.return_value = 1000
            task = self.store.request(self.query, self.owner)["task_id"]
            first = self.store.claim()
            self.assertEqual(first[0], task)
            self.assertIsNone(self.store.claim())
            clock.return_value = 1000 + ozon_act_jobs.LEASE_SECONDS + 1
            monotonic.return_value = 1000 + ozon_act_jobs.LEASE_SECONDS + 1
            restarted = ozon_act_jobs.Store(self.directory, self.credentials, self.cipher)
            second = restarted.claim()
            result = {"items": [], "source_complete": True, "read_only": True}
            self.assertFalse(self.store.finish(task, first[1], first[2], result, "completed", clock.return_value))
            self.assertTrue(restarted.finish(task, second[1], second[2], result, "completed", clock.return_value))
            self.assertTrue(restarted.request({"task_id": task}, self.owner)["complete"])

    def test_retry_after_and_partial_rows_survive_temporary_failure(self):
        with patch("ozon_act_jobs.time.time") as clock, patch("ozon_act_policy.random.random", return_value=0):
            clock.return_value = 1000
            task = self.store.request(self.query, self.owner)["task_id"]
            claim = self.store.claim()
            partial = {"tool": "ozon_supply_acts", "status": "pending", "items": [{"sku": 1}],
                       "source_complete": False, "source_issues": [{"status": "rate_limited",
                       "http_status": 429, "retry_after_seconds": 30}], "read_only": True}
            self.assertTrue(ozon_act_jobs.execute_claim(self.store, claim, lambda *_: partial))
            self.assertEqual(self.store.request({"task_id": task}, self.owner)["items"], [{"sku": 1}])
            clock.return_value = 1029
            self.assertIsNone(self.store.claim())
            clock.return_value = 1030
            claim = self.store.claim()
            def timeout(*_):
                raise TimeoutError()
            self.assertTrue(ozon_act_jobs.execute_claim(self.store, claim, timeout))
            result = self.store.request({"task_id": task}, self.owner)
            self.assertEqual(result["items"], [{"sku": 1}])
            self.assertEqual(result["source_issues"][0]["status"], "provider_timeout")

    def test_oversized_result_pauses_without_refetching_and_keeps_saved_rows(self):
        task = self.store.request(self.query, self.owner)["task_id"]
        first = self.store.claim()
        old = {"items": [{"sku": 1}], "status": "pending", "source_complete": False}
        self.store.finish(task, first[1], first[2], old, "retry_scheduled", time.time())
        second = self.store.claim()
        oversized = {"items": [{"description": "x" * 2000}], "status": "ready", "source_complete": True}
        with patch("ozon_act_jobs.MAX_RESULT_BYTES", 1024):
            self.assertTrue(ozon_act_jobs.execute_claim(self.store, second, lambda *_: oversized))
        result = self.store.request({"task_id": task}, self.owner)
        self.assertEqual(result["job_state"], "paused")
        self.assertEqual(result["items"], [{"sku": 1}])
        self.assertEqual(result["source_issues"][0]["reason"], "result_too_large")
        self.assertIsNone(self.store.claim())

    def test_completed_cache_force_refresh_and_stable_snapshot(self):
        task = self.store.request(dict(self.query, limit=1), self.owner)["task_id"]
        first = self.store.claim()
        partial = {"status": "pending", "items": [{"sku": 1}, {"sku": 2}],
                   "source_complete": False, "source_issues": [{"status": "pending", "retry_after_seconds": 1}]}
        self.store.finish(task, first[1], first[2], partial, "retry_scheduled", time.time())
        page = self.store.request({"task_id": task, "limit": 1, "mode": "details"}, self.owner)
        self.assertEqual(page["items"], [{"sku": 1}])
        cursor = page["next_cursor"]
        second = self.store.claim()
        complete = {"status": "ready", "items": [{"sku": 9}, {"sku": 10}, {"sku": 11}],
                    "source_complete": True, "source_issues": []}
        self.store.finish(task, second[1], second[2], complete, "completed", time.time())
        stable = self.store.request({"task_id": task, "cursor": cursor, "limit": 1, "mode": "details"}, self.owner)
        self.assertEqual(stable["items"], [{"sku": 2}])
        self.assertEqual(self.store.request(self.query, self.owner)["task_id"], task)
        forced = self.store.request(dict(self.query, force_refresh=True), self.owner)
        self.assertNotEqual(forced["task_id"], task)
        self.assertTrue(forced["stale"])
        self.assertFalse(forced["complete"])
        self.assertEqual(forced["items"], [{"sku": 9}, {"sku": 10}, {"sku": 11}])
        with closing(sqlite3.connect(self.store.path)) as db:
            row = db.execute('SELECT source,network_attempt FROM ozon_request_events '
                             'WHERE task=? ORDER BY rowid DESC LIMIT 1', (forced['task_id'],)).fetchone()
        self.assertEqual(row, ('stale_cache', 0))
        self.assertEqual(self.store.request(dict(self.query, force_refresh=True), self.owner)["task_id"], forced["task_id"])

    def test_42_orders_resume_from_encrypted_checkpoints_after_429(self):
        calls = []
        failed = [False]
        wire = market_transport.Wire("ozon", self.credentials, self.directory, time.monotonic() + 30)

        def dispatch(query, job):
            reader = seller_views.Reader.__new__(seller_views.Reader)
            reader.name, reader.args, reader.market = "ozon_supply_acts", query, "ozon"
            reader.article, reader.ids, reader.products = None, set(), {}
            reader.first, reader.last = date(2026, 12, 1), date(2026, 12, 27)
            reader.meta, reader.issues, reader.stamps = {}, [], []
            reader.deadline = time.monotonic() + 30
            reader.wire = wire
            reader.cached = lambda *_: {"order_ids": list(range(1, 43))}
            def fetch(_group, choice, params):
                body = params["body"]
                if choice == "acceptance_summary":
                    order = int(body["order_id"])
                    calls.append(("summary", order))
                    return {"supplies_acts": [{"supply_id": order + 1000}]}
                supply = int(body["supply_id"])
                calls.append(("detail", supply))
                if supply == 1018 and not failed[0]:
                    failed[0] = True
                    raise seller_views.SourceIssue(source="/v1/supply-order/act/product/get",
                                                   status="rate_limited", http_status=429, retry_after_seconds=30)
                return {"supply_acts": [{"act_id": supply, "items": [{
                    "sku_info": {"sku": supply, "offer_id": "item-" + str(supply)},
                    "declared_quantity": 2, "fact_quantity": 2}]}]}
            reader.fetch = fetch
            with ozon_act_runtime.worker(job["task"], job["key"], job["force_refresh"]):
                return seller_views.render(reader, seller_ozon_views._acts)

        with patch("ozon_act_jobs.time.time") as clock, patch("ozon_act_policy.random.random", return_value=0):
            clock.return_value = 1000
            task = self.store.request(self.query, self.owner)["task_id"]
            for _ in range(8):
                claim = self.store.claim()
                if claim:
                    ozon_act_jobs.execute_claim(self.store, claim, dispatch)
                result = self.store.request({"task_id": task, "mode": "details", "limit": 100}, self.owner)
                if any(x.get("previous_http_status") == 429 for x in result.get("source_issues", [])):
                    break
                clock.return_value += 1
            self.assertEqual(len(result["items"]), 17)
            self.assertEqual(result["job_state"], "waiting_rate_limit")
            clock.return_value += 29
            self.assertIsNone(self.store.claim())
            clock.return_value += 1
            self.credentials = {"client_id": "123", "api_key": "rotated-synthetic-key"}
            self.store = ozon_act_jobs.Store(self.directory, self.credentials, self.cipher)
            wire = market_transport.Wire("ozon", self.credentials, self.directory, time.monotonic() + 30)
            for _ in range(10):
                claim = self.store.claim()
                if claim:
                    ozon_act_jobs.execute_claim(self.store, claim, dispatch)
                result = self.store.request({"task_id": task, "mode": "details", "limit": 100}, self.owner)
                if result["job_state"] == "completed":
                    break
                clock.return_value += 1
            self.assertTrue(result["complete"])
            self.assertEqual(len(result["items"]), 42)
            self.assertEqual(len({item["sku"] for item in result["items"]}), 42)
            for order in range(1, 18):
                self.assertEqual(calls.count(("summary", order)), 1)
                self.assertEqual(calls.count(("detail", order + 1000)), 1)
            self.assertEqual(calls.count(("summary", 18)), 1)
            self.assertEqual(calls.count(("detail", 1018)), 2)

    def test_401_and_403_pause_without_retrying(self):
        for status in (401, 403):
            with self.subTest(status=status):
                task = self.store.request({"order_id": status}, self.owner)["task_id"]
                claim = self.store.claim()
                def denied(*_):
                    raise urllib.error.HTTPError("", status, "denied", {}, None)
                self.assertTrue(ozon_act_jobs.execute_claim(self.store, claim, denied))
                result = self.store.request({"task_id": task}, self.owner)
                self.assertEqual(result["job_state"], "paused")
                self.assertEqual(result["source_issues"][0]["reason"], "provider_access_denied")
                self.assertFalse(result["background_retry"])
                self.assertIsNone(self.store.claim())

    def test_retry_budget_pauses_and_explicit_resume_preserves_partial_result(self):
        with patch("ozon_act_jobs.time.time") as clock, patch("ozon_act_policy.random.random", return_value=0):
            clock.return_value = 1000
            task = self.store.request({"order_id": 81}, self.owner)["task_id"]
            claim = self.store.claim()
            partial = {"items": [{"sku": 7}], "source_complete": False, "source_issues": []}
            self.store.finish(task, claim[1], claim[2], partial, "retry_scheduled", clock.return_value)
            def limited(*_):
                raise urllib.error.HTTPError("", 429, "limited", {"Retry-After": "10"}, None)
            for _ in range(8):
                claim = self.store.claim()
                self.assertIsNotNone(claim)
                ozon_act_jobs.execute_claim(self.store, claim, limited)
                clock.return_value += 120
            result = self.store.request({"task_id": task}, self.owner)
            self.assertEqual(result["job_state"], "paused")
            self.assertEqual(result["items"], [{"sku": 7}])
            self.assertEqual(result["source_issues"][0]["reason"], "retry_budget_exhausted")
            self.assertIsNone(self.store.claim())
            resumed = self.store.request({"task_id": task, "resume": True}, self.owner)
            self.assertEqual(resumed["job_state"], "queued")
            claim = self.store.claim()
            self.assertTrue(claim[2]["resume"])
            self.assertEqual(claim[0], task)

    def test_force_refresh_bypasses_fresh_act_cache(self):
        wire = market_transport.Wire("ozon", self.credentials, self.directory, time.monotonic() + 30)
        url = "https://api-seller.ozon.ru/v1/supply-order/act/summary/get"
        body = {"order_id": 42}
        wire.store(wire._key("POST", url, None, body), b'{"supplies_acts":[]}', 3600, fetched=time.time())
        calls = []
        def send(*_, **__):
            calls.append(True)
            response = io.BytesIO(b'{"supplies_acts":[{"supply_id":17}]}')
            response.status = 200
            return response
        def gate(_directory, _provider, _creds, _request, callback, *, before_send=None, **_kwargs):
            if before_send:
                before_send()
            return callback()
        job = {"task": "mcpact_" + "d" * 32, "key": base64.b64encode(b"k" * 32).decode(), "force": True}
        with patch("market_transport.market_cooldown.request", side_effect=gate), patch.object(wire.opener, "open", side_effect=send):
            self.assertEqual(wire("POST", url, body=body), {"supplies_acts": []})
            with ozon_act_runtime.worker(job["task"], job["key"], job["force"]):
                self.assertEqual(wire("POST", url, body=body), {"supplies_acts": [{"supply_id": 17}]})
        self.assertEqual(len(calls), 1)

    def test_finance_retry_budget_pauses_without_losing_act_rows(self):
        with patch("ozon_act_jobs.time.time") as clock, patch("ozon_act_policy.random.random", return_value=0):
            clock.return_value = 1000
            task = self.store.request(dict(self.query, include_finance=True), self.owner)["task_id"]
            def pending(*_):
                return {"status": "pending", "items": [{"sku": 1}], "source_complete": False,
                        "source_issues": [{"status": "pending", "http_status": 429, "retry_after_seconds": 1}],
                        "financial_reconciliation": {"status": "pending",
                                                     "source_issues": [{"status": "rate_limited", "http_status": 429}]}}
            for _ in range(8):
                claim = self.store.claim()
                self.assertIsNotNone(claim)
                ozon_act_jobs.execute_claim(self.store, claim, pending)
                clock.return_value += 120
            result = self.store.request({"task_id": task}, self.owner)
            self.assertEqual(result["job_state"], "paused")
            self.assertEqual(result["items"], [{"sku": 1}])
            self.assertTrue(any(i.get("reason") == "retry_budget_exhausted" for i in result["source_issues"]))

    def test_health_distinguishes_provider_429_and_local_wait_without_credentials(self):
        with patch("ozon_act_jobs.time.time") as clock, patch.dict("os.environ", {"MCP_OZON_ACT_QUEUE_ALERT": "1"}):
            clock.return_value = 1000
            self.store.request({"order_id": 9}, self.owner)
            quota = ozon_account_quota.Quota(self.directory, self.credentials)
            for _ in range(5):
                quota.observe("https://api-seller.ozon.ru/v1/supply-order/act/summary/get", "provider_429")
            quota.observe("https://api-seller.ozon.ru/v1/supply-order/act/summary/get", "local_limiter")
            quota.record_429({"Retry-After": "1"})
            clock.return_value = 1901
            health = self.store.health()
        self.assertEqual(health["active_jobs"], 1)
        self.assertIn("scheduler_unavailable", health["alerts"])
        self.assertIn("no_progress", health["alerts"])
        self.assertIn("queue_size", health["alerts"])
        self.assertIn("repeated_429", health["alerts"])
        self.assertNotIn("synthetic-key", json.dumps(health))
        outcomes = {item["outcome"]: item["count"] for item in health["request_metrics"]}
        self.assertEqual(outcomes["provider_429"], 5)
        self.assertEqual(outcomes["local_limiter"], 1)
        self.assertGreater(health["account_interval_seconds"], 0.1)

    def test_health_detects_no_progress_despite_repeated_attempts(self):
        with patch("ozon_act_jobs.time.time") as clock:
            clock.return_value = 1000
            self.store.request({"order_id": 9}, self.owner)
            first = self.store.claim()
            result = {"items": [], "source_complete": False,
                      "progress": {"eligible_orders": 1, "completed_orders": 0}}
            self.assertTrue(self.store.finish(first[0], first[1], first[2], result, "retry_scheduled", 1000))
            clock.return_value = 1901
            second = self.store.claim()
            self.assertTrue(self.store.finish(second[0], second[1], second[2], result, "retry_scheduled", 1901))
            self.assertIn("no_progress", self.store.health()["alerts"])
            third = self.store.claim()
            result["progress"]["completed_orders"] = 1
            self.assertTrue(self.store.finish(third[0], third[1], third[2], result, "retry_scheduled", 1901))
            self.assertNotIn("no_progress", self.store.health()["alerts"])

    def test_cleanup_removes_progress_left_by_a_rollback(self):
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("INSERT INTO ozon_act_progress VALUES(?,?,?)", ("old-task", "", 1))
        self.assertIsNone(self.store.claim())
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ozon_act_progress").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
