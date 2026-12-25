import copy
import json
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import patch

import expansion_gateway
import external_mcp
import market_specs
import ozon_numbered_report_list as reports


class NumberedReportListTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.creds = {"client_id": "seller-fixture", "api_key": "secret-fixture"}
        self.args = {"date_from": "2026-11-01", "date_to": "2026-11-30"}
        self.calls = []
        self.responses = {
            "numbers": {"reports": [{"number": "REP-1", "from": "2026-11-1", "to": "2026-11-30"}]},
            "standard": {"result": {"reports": [{"code": "FILE-1", "report_type": "FINANCE_REALIZATION_NUMBER",
                "status": "success", "created_at": "2026-12-01T00:00:00Z",
                "file": "https://private.example/export?token=secret-fixture",
                "params": {"number": "REP-1"}}], "total": 1}},
            "posting": {"result": {"reports": [], "total": 0}},
        }
        p = patch("ozon_development.market_catalog.transfer", side_effect=self.transfer)
        p.start()
        self.addCleanup(p.stop)
        p = patch("market_history.utc", return_value="2026-12-25T16:00:00+00:00")
        p.start()
        self.addCleanup(p.stop)

    def transfer(self, operation, arguments, creds, directory, deadline):
        self.assertEqual(operation, "market_api_read")
        op, body = arguments["operation_id"], arguments["input"]["body"]
        self.calls.append((op, copy.deepcopy(body)))
        key = "numbers" if op == "ozon_post_v1_report_finance_realization_list" else (
            "standard" if body["report_type"] == "FINANCE_REALIZATION_NUMBER" else "posting")
        response = self.responses[key]
        if isinstance(response, Exception):
            raise response
        return {"http_status": 200, "data": copy.deepcopy(response), "fetched_at": "2026-12-25T16:00:00+00:00"}

    def read(self, **kwargs):
        return expansion_gateway.execute("ozon_realization_reports", {**self.args, **kwargs},
                                         self.creds, self.temp.name, time.monotonic() + 10)

    def test_provider_date_and_states_are_kept_separate(self):
        value = self.read()
        self.assertEqual(value["items"], [{"number": "REP-1", "date_from": "2026-11-01", "date_to": "2026-11-30"}])
        self.assertTrue(value["number_list_complete"])
        self.assertEqual(value["generated_reports"]["standard"]["items"][0]["status"], "success")
        self.assertIsNone(value["generated_reports"]["standard"]["items"][0]["document_number"])
        self.assertEqual(value["document_number_to_export_code"], "not_verified")
        self.assertFalse(value["complete"])
        self.assertIsNone(value["sales_and_profit"])
        self.assertTrue(value["read_only"])
        text = json.dumps(value)
        self.assertNotIn("secret-fixture", text)
        self.assertNotIn("private.example", text)
        self.assertEqual([x[0] for x in self.calls], ["ozon_post_v1_report_finance_realization_list", "ozon_get_list", "ozon_get_list"])

    def test_no_file_or_number_is_not_zero_sales(self):
        self.responses["numbers"] = {"reports": []}
        self.responses["standard"] = {"result": {"reports": [], "total": 0}}
        value = self.read()
        self.assertEqual(value["items"], [])
        self.assertIsNone(value["sales_and_profit"])
        self.assertFalse(value["report_contents_available"])

    def test_duplicate_and_conflicting_numbers_are_not_silently_combined(self):
        one = {"number": "REP-1", "from": "2026-11-1", "to": "2026-11-15"}
        self.responses["numbers"] = {"reports": [one, one,
            {"number": "REP-1", "from": "2026-11-16", "to": "2026-11-30"}]}
        value = self.read()
        self.assertEqual(len(value["items"]), 2)
        self.assertTrue(all(item["period_conflict"] for item in value["items"]))
        self.assertFalse(value["number_list_complete"])
        self.assertEqual({x["status"] for x in value["source_issues"]},
                         {"duplicate_report_number", "conflicting_report_period"})

    def test_pagination_and_unverified_type_remain_partial(self):
        self.responses["standard"]["result"]["total"] = 101
        self.responses["standard"]["result"]["reports"][0]["report_type"] = "OTHER"
        value = self.read(report_kind="standard", limit=100)
        self.assertEqual(value["generated_reports"]["standard"]["next_page"], 2)
        self.assertFalse(value["generated_reports"]["standard"]["complete"])
        self.assertIsNone(value["generated_reports"]["standard"]["items"][0]["report_type"])
        self.assertNotIn("posting", value["generated_reports"])

    def test_denied_numbers_leave_independent_status_data_available(self):
        self.responses["numbers"] = urllib.error.HTTPError("", 403, "denied", {}, None)
        value = self.read()
        self.assertEqual(value["status"], "partial")
        self.assertEqual(value["source_issues"][0]["http_status"], 403)
        self.assertEqual(value["source_issues"][0]["access_reason"], "not_determined")
        self.assertEqual(value["generated_reports"]["standard"]["items"][0]["status"], "success")
        self.assertFalse(value["number_list_complete"])

    def test_retry_after_prevents_immediate_second_status_call(self):
        self.responses["standard"] = urllib.error.HTTPError("", 429, "busy", {"Retry-After": "23"}, None)
        value = self.read()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(value["source_issues"][0]["retry_after_seconds"], 23)
        self.assertEqual(value["source_issues"][1]["status"], "deferred_after_rate_limit")

    def test_invalid_provider_fields_and_future_are_never_complete(self):
        self.responses["numbers"] = {"reports": [{"number": "REP-1", "from": "2026-02-30", "to": "2026-11-30"}]}
        value = self.read(date_from="2026-12-24", date_to="2026-12-26")
        self.assertEqual(value["provisional_dates"], ["2026-12-25", "2026-12-26"])
        self.assertIsNone(value["items"][0]["date_from"])
        self.assertFalse(value["number_list_complete"])

    def test_one_bad_entry_does_not_hide_independent_good_entries(self):
        self.responses["numbers"]["reports"].extend([None, {"number": "secret-fixture"}])
        self.responses["standard"]["result"]["reports"].append({"code": "secret-fixture"})
        self.responses["standard"]["result"]["total"] = 2
        value = self.read()
        self.assertEqual(value["items"][0]["number"], "REP-1")
        self.assertEqual(value["generated_reports"]["standard"]["items"][0]["code"], "FILE-1")
        self.assertFalse(value["number_list_complete"])
        self.assertNotIn("secret-fixture", json.dumps(value))

    def test_permissions_validation_and_legacy_tool(self):
        tool = next(x for x in external_mcp.TOOLS if x["name"] == "ozon_realization_reports")
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertTrue(external_mcp._builtin_tool_allowed("catalog_read", "ozon_realization_reports"))
        self.assertFalse(external_mcp._builtin_tool_allowed("reviews_read", "ozon_realization_reports"))
        self.assertIn("ozon_realization_article_month", external_mcp.TOOL_NAMES)
        for args in ({"date_from": "2026-11-30", "date_to": "2026-11-01"},
                     {"date_from": "2026-11-01", "date_to": "2026-11-30", "report_kind": "other"}):
            with self.assertRaises(ValueError):
                market_specs.validate("ozon_realization_reports", args)
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main()
