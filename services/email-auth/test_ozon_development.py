import json
from pathlib import Path
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import patch

import market_specs
import ozon_development as dev


class OzonDevelopmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = str(Path(self.temp.name) / "gates")
        self.credentials = {"client_id": "user-1", "api_key": "synthetic-secret"}
        self.basic = {"id": 101, "offer_id": "300020", "name": "Лампа",
                      "description_category_id": 10, "type_id": 20, "sku": 900,
                      "sources": [{"sku": 900, "source": "fbo"}], "barcodes": ["100"],
                      "statuses": {"moderate_status": "approved"}}
        self.attrs = {"id": 101, "offer_id": "300020", "name": "Лампа", "sku": 900,
                      "description_category_id": 10, "type_id": 20,
                      "primary_image": "https://ir-20.ozone.ru/img/a.jpg",
                      "color_image": "", "images": ["https://ir-20.ozone.ru/img/a.jpg",
                                                        "https://ir-20.ozone.ru/img/b.jpg"],
                      "height": 300, "width": 200, "depth": 200, "dimension_unit": "mm",
                      "weight": 400, "weight_unit": "g", "barcodes": ["100"],
                      "attributes": [{"id": 42, "complex_id": 0,
                                      "values": [{"dictionary_value_id": 0, "value": "красный"}]}],
                      "complex_attributes": [], "attributes_with_defaults": []}
        self.price = {"product_id": 101, "offer_id": "300020",
                      "price": {"price": "2400.00", "min_price": "2000.00",
                                "marketing_seller_price": "2300.00", "currency_code": "RUB",
                                "auto_action_enabled": False, "auto_add_to_ozon_actions_list_enabled": True},
                      "commissions": {"sales_percent_fbo": "24.5"}, "marketing_actions": {}}
        self.responses = {
            "ozon_product_info_list": {"items": [self.basic]},
            "ozon_product_attributes": {"result": [self.attrs], "total": 1, "last_id": ""},
            "ozon_category_attributes": {"result": [{"id": 42, "name": "Цвет", "dictionary_id": 0}]},
            "ozon_get_product_description": {"result":{"id":101,"offer_id":"300020","description":"Текст карточки"}},
            "ozon_prices_get": {"items": [self.price], "total": 1, "cursor": ""},
            "ozon_post_v1_product_action_timer_status": {"statuses": [{"product_id": 101,
                  "min_price_for_auto_actions_enabled": True, "expired_at": "2026-12-31T10:00:00Z"}]},
            "ozon_post_v1_analytics_product_queries_details": {
                "queries": [{"sku": 900, "query": "светильник", "unique_search_users": 40,
                             "unique_view_users": 4, "order_count": 1, "currency": "RUB"}],
                "total": 2, "page_count": 2},
            "ozon_get_product_queries": {"items": [{"sku": 900, "unique_search_users": 40}],
                                          "total": 1, "page_count": 1},
        }
        self.calls = []
        patcher = patch("ozon_development.market_catalog.transfer", side_effect=self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, tool, request, credentials, directory, deadline):
        self.assertEqual(tool, "market_api_read")
        self.assertEqual(directory, self.directory)
        self.calls.append((request["operation_id"], request["input"]))
        data = self.responses[request["operation_id"]]
        if isinstance(data, Exception):
            raise data
        return {"http_status": 200, "data": data, "fetched_at": "2026-12-25T12:00:00+00:00"}

    def invoke(self, name, args, credentials=None):
        market_specs.validate(name, args)
        return dev.read(name, args, credentials or self.credentials, self.directory, time.monotonic()+30)

    def test_snapshots_are_versioned_encrypted_and_rollback_compatible(self):
        args = {"article": "300020"}
        initial = self.invoke("ozon_card_snapshot", args)
        row, = initial["items"]
        self.assertEqual(row["sku_candidates"], ["900"])
        self.assertEqual((row["media"]["primary_image"], len(row["media"]["images"])),
                         ("https://ir-20.ozone.ru/img/a.jpg", 2))
        self.assertEqual(row["dimensions"]["dimension_unit"], "mm")
        self.assertEqual(row["description"],"Текст карточки")
        self.assertTrue(row["media_reorder_ready"])
        self.assertFalse(initial["complete"])
        self.assertEqual({i["status"] for i in initial["source_issues"]},
                         {"video_not_separately_verified"})
        self.attrs["weight"] = 450
        next_row, = self.invoke("ozon_card_snapshot", args)["items"]
        self.assertNotEqual(row["revision"], next_row["revision"])
        history = self.invoke("ozon_card_history", dict(args, limit=1))
        self.assertEqual(len(history["items"]), 1)
        self.assertEqual(history["next_cursor"], 1)
        second = self.invoke("ozon_card_history", dict(args, limit=1, offset=1))
        self.assertEqual({history["items"][0]["revision"], second["items"][0]["revision"]},
                         {row["revision"], next_row["revision"]})
        self.assertIsNone(second["next_cursor"])
        db = Path(self.temp.name) / ".market-reports" / "history-v2.db"
        self.assertNotIn("Лампа".encode(), db.read_bytes())
        self.assertNotIn(self.credentials["api_key"].encode(), db.read_bytes())
        other = self.invoke("ozon_card_history", args, {"client_id": "other", "api_key": "other-key"})
        self.assertEqual(other["items"], [])
        self.assertFalse(other["complete"])

    def test_partial_and_unsafe_data_are_never_described_as_complete(self):
        self.attrs["images"].append("https://example.org/private?signature=secret")
        self.attrs["attributes"][0]["values"][0]["value"] = "https://example.org/image?token=sensitive"
        row, = self.invoke("ozon_card_snapshot", {"sku": "900"})["items"]
        self.assertFalse(row["media_reorder_ready"])
        serialized = json.dumps(row)
        self.assertNotIn("signature", serialized)
        self.assertNotIn("sensitive", serialized)
        self.assertIsNone(dev.safe_url("https://127.0.0.1/file"))
        self.assertIsNone(dev.safe_url("https://user:pass@example.org/file"))
        self.responses["ozon_product_attributes"] = urllib.error.HTTPError("", 403, "", {}, None)
        result = self.invoke("ozon_card_snapshot", {"article": "300020"})
        self.assertFalse(result["complete"])
        self.assertEqual(result["source_issues"][0]["http_status"], 403)
        self.assertIsNone(result["items"][0]["attributes"])
        self.assertIsNone(result["items"][0]["media"]["images"])

    def test_mismatched_identity_and_incomplete_page_fail_closed(self):
        self.attrs["offer_id"] = "different"
        out = self.invoke("ozon_card_snapshot", {"article": "300020"})
        self.assertFalse(out["complete"])
        self.assertIsNone(out["items"][0]["attributes"])
        self.responses["ozon_product_info_list"] = {"items": [self.basic, self.basic]}
        with self.assertRaises(ValueError):
            self.invoke("ozon_card_snapshot", {"article": "300020"})
        with self.assertRaises(ValueError):
            market_specs.validate("ozon_card_snapshot", {"article": "300020", "sku": 900})

    def test_price_snapshot_guard_and_independent_timer_denial(self):
        result = self.invoke("ozon_price_snapshot", {"product_id": "101"})
        row, = result["items"]
        self.assertEqual(row["seller_prices"]["price"], "2400.00")
        self.assertEqual(row["minimum_price_timer"]["expired_at"], "2026-12-31T10:00:00Z")
        self.assertIsNone(row["buyer_price"])
        self.assertEqual(row["change_source"], "unknown")
        guard, = self.invoke("ozon_margin_guard", {"sku": 900, "target_price": "2990",
                                                   "currency": "RUB"})["items"]
        self.assertEqual((guard["status"], guard["deviation"]), ("target_deviation", "-590.00"))
        self.assertIsNone(guard["minimum_profitable_price"])
        self.assertFalse(guard["automatic_change"])
        self.responses["ozon_post_v1_product_action_timer_status"] = urllib.error.HTTPError("",403,"",{},None)
        partial = self.invoke("ozon_price_snapshot", {"article": "300020"})
        self.assertFalse(partial["complete"])
        self.assertEqual(partial["items"][0]["seller_prices"]["price"], "2400.00")
        self.assertIsNone(partial["items"][0]["minimum_price_timer"])
        self.assertEqual(partial["source_issues"][0]["http_status"], 403)

    def test_search_sources_are_separate_and_paged_without_fake_ctr(self):
        args = {"sku": "900", "date_from": "2026-12-17", "date_to": "2026-12-24"}
        out = self.invoke("ozon_search_queries", args)
        self.assertEqual(out["next_cursor"], 1)
        self.assertEqual(out["page_parameter"], "offset")
        self.assertEqual(out["items"][0]["unique_search_users"], 40)
        self.assertNotIn("ctr", out["items"][0])
        out = self.invoke("ozon_search_queries", dict(args, mode="summary"))
        self.assertTrue(out["complete"])
        self.responses["ozon_post_v1_search_queries_top"] = urllib.error.HTTPError("",403,"",{},None)
        out = self.invoke("ozon_search_market", {})
        self.assertEqual(out["status"], "provider_access_denied")
        self.assertEqual(out["http_status"], 403)
        self.assertEqual(out["items"], [])
        self.assertFalse(out["complete"])
        self.assertEqual(out["source_issues"][0]["access_reason"], "not_determined")
        self.assertTrue(all(name != "ozon_post_v1_search_queries_top" for name, _ in self.calls[:3]))

    def test_search_rejects_repeated_rows_and_sku_mismatch(self):
        args = {"sku": "900", "date_from": "2026-12-17", "date_to": "2026-12-24"}
        duplicate = self.responses["ozon_post_v1_analytics_product_queries_details"]["queries"][0]
        self.responses["ozon_post_v1_analytics_product_queries_details"]["queries"] = [duplicate, dict(duplicate)]
        response = self.invoke("ozon_search_queries", args)
        self.assertFalse(response["complete"])
        self.assertEqual(response["source_issues"][0]["status"], "provider_response_invalid")
        duplicate["sku"] = 901
        response = self.invoke("ozon_search_queries", args)
        self.assertEqual(response["source_issues"][0]["status"], "provider_response_invalid")

    def test_search_does_not_claim_complete_when_provider_total_disagrees(self):
        args={"sku":"900","date_from":"2026-12-17","date_to":"2026-12-24","mode":"summary"}
        self.responses["ozon_get_product_queries"]["total"]=5
        result=self.invoke("ozon_search_queries",args)
        self.assertFalse(result["complete"])
        self.assertEqual(result["source_issues"][0]["status"],"pagination_completeness_unconfirmed")


if __name__ == "__main__":
    unittest.main()
