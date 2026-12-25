import copy
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import patch

import external_mcp
import market_specs
import ozon_development as dev


class PromotionPreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.creds = {"client_id":"synthetic", "api_key":"synthetic-key"}
        self.args = {"product_id":"41", "action_id":"7", "promotion_action":"add",
                     "promotion_price":"90", "promotion_currency":"RUB"}
        self.responses = {
            "ozon_product_info_list":{"items":[{"id":41,"offer_id":"fixture","name":"Fixture",
                "sku":55,"sources":[{"sku":55,"source":"fbo"},{"sku":56,"source":"fbs"}]}]},
            "ozon_prices_get":{"items":[{"product_id":41,"price":{
                "price":"120","min_price":"80","currency_code":"RUB"}}]},
            "ozon_get_available_promotions":{"result":[{"id":7,"is_voucher_action":False}]},
            "ozon_actions_candidates_v2":{"products":[{"id":41,"max_action_price":{
                "amount":"100","currency":"RUB"}}],"last_id":"","total":1},
            "ozon_actions_products_v2":{"products":[{"id":41}],"last_id":"","total":1}}
        self.calls = []
        mocked = patch("ozon_development.market_catalog.transfer", side_effect=self.transfer)
        mocked.start()
        self.addCleanup(mocked.stop)

    def transfer(self, tool, arguments, creds, directory, deadline):
        self.assertEqual(tool, "market_api_read")
        operation = arguments["operation_id"]
        self.calls.append(operation)
        return {"http_status":200,"data":copy.deepcopy(self.responses[operation]),
                "fetched_at":"2026-12-25T12:00:00Z"}

    def read(self, args=None):
        args = args or self.args
        market_specs.validate("ozon_promotion_preview", args)
        return dev.read("ozon_promotion_preview", args, self.creds, self.tmp.name, time.monotonic()+10)

    def test_add_is_read_only_and_keeps_every_observed_sku(self):
        result = self.read()
        self.assertEqual(result["status"], "preview")
        self.assertTrue(result["read_only"])
        self.assertTrue(result["requires_user_confirmation"])
        self.assertEqual(result["publication_status"], "not_sent")
        self.assertFalse(result["complete"])
        preview = result["items"][0]
        self.assertEqual(preview["targets"][0]["offer_id"], "fixture")
        self.assertEqual(preview["targets"][0]["sku_candidates"], ["55","56"])
        self.assertEqual(preview["observations"]["current_seller_price"], "120")
        self.assertEqual(preview["profit_model"]["status"], "unknown")
        self.assertFalse(preview["automatic_change"])
        self.assertEqual(self.calls, ["ozon_product_info_list","ozon_prices_get",
                                      "ozon_get_available_promotions","ozon_actions_candidates_v2"])

    def test_voucher_removal_reads_current_participation_without_sending(self):
        self.responses["ozon_get_available_promotions"]["result"][0]["is_voucher_action"] = True
        result = self.read({"product_id":"41","action_id":"7","promotion_action":"remove"})
        self.assertEqual(result["status"], "preview")
        self.assertEqual(result["items"][0]["operation_id"], "ozon_actions_products_deactivate_v2")
        self.assertEqual(self.calls[-1], "ozon_actions_products_v2")

    def test_denial_and_invalid_provider_data_never_claim_a_preview(self):
        with patch("ozon_development.market_catalog.transfer", side_effect=urllib.error.HTTPError("",403,"Forbidden",{},None)):
            result = self.read()
        self.assertEqual(result["status"], "provider_access_denied")
        self.assertEqual(result["http_status"], 403)
        self.assertFalse(result["complete"])
        self.assertEqual(result["items"], [])
        self.responses["ozon_actions_candidates_v2"]["products"][0]["max_action_price"]["amount"] = "80"
        result = self.read()
        self.assertEqual(result["status"], "preview_unavailable")
        self.assertEqual(result["source_issues"][0]["reason"], "price_outside_promotion_threshold")
        self.assertEqual(result["publication_status"], "not_sent")

    def test_rate_limit_and_repeated_cursor_never_send_a_change(self):
        limited = urllib.error.HTTPError("",429,"Too Many Requests",{"Retry-After":"17"},None)
        with patch("ozon_development.market_catalog.transfer", side_effect=limited):
            result = self.read()
        self.assertEqual(result["status"], "rate_limited")
        self.assertEqual(result["retry_after_seconds"], 17)
        self.assertEqual(result["publication_status"], "not_sent")
        self.responses["ozon_actions_candidates_v2"]["last_id"] = "repeated"
        result = self.read()
        self.assertEqual(result["status"], "preview_unavailable")
        self.assertFalse(result["complete"])

    def test_bad_arguments_are_rejected_before_provider_reads(self):
        for args in (dict(self.args,promotion_price="0"), dict(self.args,promotion_currency="USD"),
                     {"product_id":"41","action_id":"7","promotion_action":"add"},
                     dict(self.args,product_id="9007199254740992")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.read(args)
        self.assertFalse(self.calls)

    def test_read_only_catalog_scope_can_discover_the_tool(self):
        tool = next(x for x in external_mcp.TOOLS if x["name"] == "ozon_promotion_preview")
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertTrue(external_mcp._builtin_tool_allowed("catalog_read", "ozon_promotion_preview"))
        self.assertFalse(external_mcp._builtin_tool_allowed("reviews_read", "ozon_promotion_preview"))


if __name__ == "__main__":
    unittest.main()
