from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import ozon_act_finance
import ozon_act_jobs
import ozon_act_runtime
import seller_views


class FinanceReconciliationTests(unittest.TestCase):
    def test_equal_amounts_remain_unlinked_and_currencies_stay_separate(self):
        acts = {"items": [{"supply_id": "1", "sku": "9", "difference": -1}],
                "source_complete": True, "complete": True}
        finance = {"status": "ready", "source_complete": True, "complete": True, "next_cursor": None,
                   "items": [{"kind": "service", "name": "shortage", "amount": "-485", "currency": "RUB"},
                             {"kind": "service", "name": "surplus", "amount": "485", "currency": "RUB"},
                             {"kind": "service", "name": "other", "amount": "2.5", "currency": "USD"}]}
        result = ozon_act_finance.combine(acts, finance, "2026-12-01", "2026-12-27")
        recon = result["financial_reconciliation"]
        self.assertEqual(recon["equal_shortage_and_surplus"], "hypothesis_only_without_a_documented_link")
        self.assertTrue(all(row["link_status"] == "unresolved" and row["supply_id"] is None for row in recon["items"]))
        self.assertEqual(recon["observed_service_sums"], [{"currency": "RUB", "amount": "0"},
                                                          {"currency": "USD", "amount": "2.5"}])
        self.assertEqual(acts["items"], result["items"])

    def test_incomplete_finance_is_not_reported_as_complete(self):
        acts = {"items": [{"sku": 1}], "source_complete": True, "complete": True}
        finance = {"status": "pending", "source_complete": False, "complete": False, "items": [],
                   "retry_after_seconds": 60}
        result = ozon_act_finance.combine(acts, finance, "2026-12-01", "2026-12-27")
        self.assertEqual(result["items"], [{"sku": 1}])
        self.assertFalse(result["source_complete"])
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["source_issues"][-1]["retry_after_seconds"], 60)

    def test_malformed_finance_rows_cannot_be_reported_as_complete(self):
        acts = {"items": [], "source_complete": True, "complete": True}
        for rows in (None, {"unexpected": "object"}, [None]):
            with self.subTest(rows=rows):
                finance = {"status": "ready", "source_complete": True, "complete": True,
                           "next_cursor": None, "items": rows}
                result = ozon_act_finance.combine(acts, finance, "2026-12-01", "2026-12-27")
                self.assertFalse(result["financial_reconciliation"]["complete"])
                self.assertFalse(result["complete"])
                self.assertEqual(result["source_issues"][-1]["reason"], "provider_response_invalid")


class BalancePages(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = str(Path(tmp.name, "gate"))
        self.credentials = {"client_id": "123", "api_key": "synthetic-key"}
        self.cipher = AESGCM(b"v" * 32)
        self.period = {"date_from": "2026-12-01", "date_to": "2026-12-27"}
        self.store = self.reopen()
        self.calls = []

    def reopen(self):
        return ozon_act_jobs.Store(self.directory, self.credentials, self.cipher)

    @staticmethod
    def balance(count, offset=0):
        price = {"value": "-1.20", "currency_code": "RUB"}
        return {"total": {name: price for name in ("opening_balance", "closing_balance", "accrued")},
                "cashflows": {"services": [{"name": "service", "operation_id": offset + i, "amount": price}
                                           for i in range(count)]}}

    def dispatch(self, query, job):
        reader = seller_views.Reader("ozon_supply_acts", query, self.credentials, self.directory, time.monotonic() + 30)
        reader.cached = lambda *_: {"order_ids": [777]}

        def fetch(_group, choice, params):
            self.calls.append((choice, params["body"]))
            if choice == "balance":
                reader.stamps.append("2026-12-27T09:30:00+00:00")
                return self.get_balance(params["body"])
            if choice == "acceptance_summary":
                if self.calls.count((choice, params["body"])) == 1:
                    raise seller_views.SourceIssue(status="rate_limited", http_status=429, retry_after_seconds=90,
                                                   source="/v1/supply-order/act/summary/get")
                return {"supplies_acts": [{"supply_id": 700}]}
            self.assertEqual(choice, "accepted_products")
            return {"supply_acts": [{"act_id": 1, "items": [{"sku_info": {"sku": 34, "offer_id": "item"},
                                                            "declared_quantity": 1, "fact_quantity": 1}]}]}

        reader.fetch = fetch
        with ozon_act_runtime.worker(job["task"], job["key"], job["force_refresh"]):
            return seller_views.render(reader)

    def tick(self):
        self.assertEqual(ozon_act_jobs.tick(self.store, self.dispatch, spawn=False)["status"], "processed")

    def test_full_finance_available_while_acts_are_limited_and_after_restart(self):
        self.get_balance = lambda _: self.balance(209)
        with patch("time.time", return_value=1000) as clock:
            task = self.store.request(dict(self.period, include_finance=True))["task_id"]
            self.tick()
            query = {"task_id": task, "mode": "details", "limit": 100}
            page = self.store.request(query)
            self.assertEqual(page["job_state"], "waiting_rate_limit")
            self.assertEqual(page["retry_after_seconds"], 90)
            self.assertFalse(page["complete"])
            self.assertEqual(page["items"], [])
            report = page["financial_reconciliation"]
            self.assertEqual(report["source"], "/v1/finance/balance")
            self.assertEqual(report["data_as_of"], "2026-12-27T09:30:00+00:00")
            self.assertEqual(report["observed_report_rows"], 212)
            self.assertEqual(report["observed_service_rows"], 209)
            self.assertEqual(report["observed_service_sums"], [{"currency": "RUB", "amount": "-250.80"}])
            self.assertTrue(report["source_complete"])
            self.assertFalse(report["complete"])
            self.assertEqual(page["next_cursor"], report["next_cursor"])
            rows = report["items"]
            while page["next_cursor"] is not None:
                page = self.store.request(dict(query, cursor=page["next_cursor"]))
                rows.extend(page["financial_reconciliation"]["items"])
            self.assertTrue(page["financial_reconciliation"]["complete"])
            self.assertEqual([item["operation_id"] for item in rows], list(range(209)))
            self.assertEqual([item[0] for item in self.calls], ["balance", "acceptance_summary"])
            clock.return_value += 90
            self.store = self.reopen()
            self.tick()
            self.assertEqual(self.store.request(query)["job_state"], "completed")
            self.assertEqual(self.store.request(query)["items"][0]["sku"], 34)
            self.assertEqual(sum(choice == "balance" for choice, _ in self.calls), 1)

    def test_recovery_retries_only_incomplete_window_without_double_counting(self):
        def get_balance(body):
            if body["date_from"] == "2026-12-01":
                return self.balance(112)
            if len(self.calls) == 2:
                raise seller_views.SourceIssue(status="rate_limited", http_status=429, retry_after_seconds=60)
            return self.balance(13, offset=112)

        self.get_balance = get_balance
        with patch("time.time", return_value=1000) as clock:
            task = self.store.request(dict(self.period, date_to="2026-12-31", include_finance=True))["task_id"]
            self.tick()
            query = {"task_id": task, "mode": "details", "limit": 100}
            first = self.store.request(query)
            self.assertFalse(first["financial_reconciliation"]["source_complete"])
            self.assertEqual(first["financial_reconciliation"]["completed_windows"], 1)
            self.assertEqual(first["retry_after_seconds"], 60)
            clock.return_value += 59
            self.assertIsNone(self.store.claim())
            clock.return_value += 1
            self.store = self.reopen()
            self.tick()
            latest = self.store.request(query)
            self.assertTrue(latest["financial_reconciliation"]["source_complete"])
            self.assertEqual(latest["financial_reconciliation"]["completed_windows"], 2)
            self.assertEqual(latest["financial_reconciliation"]["observed_service_rows"], 125)
            self.assertEqual(latest["financial_reconciliation"]["observed_service_sums"][0]["amount"], "-150.00")
            dates = [(body["date_from"], body["date_to"]) for choice, body in self.calls if choice == "balance"]
            self.assertEqual(dates, [("2026-12-01", "2026-12-30"), ("2026-12-31", "2026-12-31"),
                                     ("2026-12-31", "2026-12-31")])
            previous = self.store.request(dict(query, cursor=first["next_cursor"]))
            self.assertEqual(len(previous["financial_reconciliation"]["items"]), 12)
            self.assertFalse(previous["financial_reconciliation"]["source_complete"])

    def test_invalid_window_is_not_added_or_retried_during_act_resume(self):
        self.get_balance = lambda _: dict(self.balance(101), next_cursor="non-advancing")
        with patch("time.time", return_value=1000) as clock:
            task = self.store.request(dict(self.period, include_finance=True))["task_id"]
            self.tick()
            self.assertEqual(self.store.request({"task_id": task})["job_state"], "waiting_rate_limit")
            clock.return_value += 90
            self.tick()
            page = self.store.request({"task_id": task})
            self.assertEqual(page["job_state"], "partial")
            self.assertEqual(page["items"][0]["sku"], 34)
            report = page["financial_reconciliation"]
            self.assertFalse(report["source_complete"])
            self.assertEqual(report["items"], [])
            self.assertEqual(sum(choice == "balance" for choice, _ in self.calls), 1)

    def test_public_balance_has_pages_and_account_estimator_receives_all_rows(self):
        query = dict(self.period, mode="details", limit=100)
        def read(**kwargs):
            return seller_views.execute("ozon_balance", query, self.credentials, self.directory,
                                        time.monotonic() + 30, **kwargs)
        with patch.object(seller_views.Reader, "fetch", return_value=self.balance(125)):
            first = read()
            self.assertEqual(len(first["items"]), 100)
            self.assertEqual(first["next_cursor"], 100)
            self.assertFalse(first["complete"])
            self.assertEqual(len(read(full_balance=True)["items"]), 128)
            query["cursor"] = first["next_cursor"]
            last = read()
            self.assertEqual(len(last["items"]), 28)
            self.assertTrue(last["complete"])
            self.assertIsNone(last["next_cursor"])

    def test_forced_scan_replaces_cached_finance_and_uses_normal_catalog(self):
        requests = []
        def transfer(tool, arguments, *_):
            self.assertEqual(tool, "market_api_read")
            operation = arguments["operation_id"]
            if operation == "ozon_post_v1_finance_balance":
                requests.append(arguments["input"]["body"])
                return {"data": self.balance(len(requests))}
            self.assertEqual(operation, "ozon_post_v3_supply_order_list")
            return {"data": {"order_ids": [], "has_next": False}}

        def scan(query, job):
            with ozon_act_runtime.worker(job["task"], job["key"], job["force_refresh"]):
                return seller_views.execute("ozon_supply_acts", query, self.credentials, self.directory,
                                            time.monotonic() + 30)

        with patch("market_catalog.transfer", side_effect=transfer):
            seller_views.execute("ozon_balance", self.period, self.credentials, self.directory, time.monotonic() + 30)
            for refresh, count in ((False, 1), (True, 2)):
                query = dict(self.period, include_finance=True, force_refresh=refresh)
                task = self.store.request(query)["task_id"]
                ozon_act_jobs.tick(self.store, scan, spawn=False)
                result = self.store.request({"task_id": task})
                self.assertTrue(result["complete"])
                report = result["financial_reconciliation"]
                self.assertEqual(report["observed_service_rows"], count)
            self.assertEqual(requests, [self.period, self.period])

    def test_finance_access_error_pauses_job(self):
        def deny(_):
            raise seller_views.SourceIssue(status="provider_access_denied", http_status=403)
        self.get_balance = deny
        task = self.store.request(dict(self.period, include_finance=True))["task_id"]
        self.tick()
        page = self.store.request({"task_id": task})
        self.assertEqual(page["job_state"], "paused")
        self.assertEqual(page["financial_reconciliation"]["status"], "provider_access_denied")
        self.assertFalse(page["financial_reconciliation"]["source_complete"])
        self.assertIsNone(self.store.claim())
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main()
