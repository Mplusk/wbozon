import copy
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import patch

import expansion_gateway
import external_mcp
import market_catalog


class SupplyCargoReadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.creds = {"client_id":"synthetic-client", "api_key":"synthetic-secret"}
        self.calls = []
        self.data = {"not_found_supply_ids":[], "supplies_cargoes":[{
            "supply_id":9007199254740993, "bundle_id":"supply-bundle",
            "cargoes_without_transport_cargoes":[{"cargo_id":9007199254740995,
                "barcode":"barcode-1", "bundle_id":"cargo-bundle-1"}],
            "transport_cargoes":[{"transport_cargo_id":9007199254740997,
                "type":"PALLET", "bundle_id":"pallet-bundle", "cargoes":[
                    {"cargo_id":9007199254740999,"barcode":"barcode-2","bundle_id":"cargo-bundle-2"}]}]}]}
        p = patch("ozon_development.market_catalog.transfer", side_effect=self.transfer)
        p.start()
        self.addCleanup(p.stop)

    def transfer(self, action, args, creds, directory, deadline):
        self.assertEqual(action,"market_api_read")
        self.assertEqual(args["operation_id"],"ozon_post_v1_cargoes_supplies_get")
        self.calls.append(copy.deepcopy(args["input"]["body"]))
        if isinstance(self.data,Exception):
            raise self.data
        return {"http_status":200,"data":copy.deepcopy(self.data),"fetched_at":"2026-12-25T17:00:00+00:00"}

    def read(self, **kwargs):
        return expansion_gateway.execute("ozon_supply_cargoes",
            {"supply_id":"9007199254740993", **kwargs}, self.creds, self.temp.name, time.monotonic()+10)

    def test_exact_identifiers_relationships_and_no_mutation(self):
        value = self.read()
        self.assertEqual(self.calls,[{"supply_ids":["9007199254740993"]}])
        self.assertEqual(value["status"],"available")
        self.assertTrue(value["complete"])
        self.assertTrue(value["read_only"])
        self.assertFalse(value["labels_created"])
        self.assertEqual((value["cargo_count"],value["transport_cargo_count"],value["unassigned_cargo_count"]),(2,1,1))
        self.assertEqual(value["items"][0]["cargo_id"],"9007199254740995")
        self.assertEqual(value["items"][2]["transport_cargo_id"],"9007199254740997")
        self.assertEqual(value["items"][2]["bundle_id"],"cargo-bundle-2")
        self.assertEqual(value["cargo_content"],"not_read")

    def test_pagination_and_summary_indicate_their_coverage(self):
        first=self.read(limit=1)
        self.assertEqual(first["status"],"partial")
        self.assertFalse(first["complete"])
        self.assertEqual(first["next_offset"],1)
        self.assertFalse(first["pagination_snapshot"])
        second=self.read(offset=1,limit=2)
        self.assertEqual(second["status"],"partial")
        self.assertFalse(second["complete"])
        self.assertIsNone(second["next_offset"])
        summary=self.read(mode="summary",limit=1)
        self.assertTrue(summary["complete"])
        self.assertEqual(summary["items"],[])
        self.assertEqual(summary["cargo_count"],2)

    def test_missing_supply_never_becomes_a_successful_empty_list(self):
        self.data={"not_found_supply_ids":["9007199254740993"],"supplies_cargoes":[]}
        value=self.read()
        self.assertEqual(value["status"],"supply_not_found")
        self.assertFalse(value["complete"])

    def test_identity_conflicts_and_duplicate_cargoes_are_rejected(self):
        self.data["supplies_cargoes"][0]["supply_id"]=5
        self.assertEqual(self.read()["status"],"provider_response_invalid")
        self.data["supplies_cargoes"][0]["supply_id"]=9007199254740993
        row=self.data["supplies_cargoes"][0]
        row["transport_cargoes"][0]["cargoes"][0]["cargo_id"]=row["cargoes_without_transport_cargoes"][0]["cargo_id"]
        value=self.read()
        self.assertEqual(value["status"],"provider_response_invalid")
        self.assertFalse(value["complete"])

    def test_denial_and_throttle_are_not_empty_success(self):
        for code in (403,429):
            self.data=urllib.error.HTTPError("",code,"blocked",{"Retry-After":"31"},None)
            value=self.read()
            self.assertEqual(value["http_status"],code)
            self.assertFalse(value["complete"])
            if code==403:
                self.assertEqual(value["source_issues"][0]["access_reason"],"not_determined")
            else:
                self.assertEqual(value["retry_after_seconds"],31)

    def test_credentials_and_untrusted_urls_are_never_returned(self):
        self.data["supplies_cargoes"][0]["bundle_id"]="https://private.invalid/?token=synthetic-secret"
        self.assertEqual(self.read()["status"],"provider_response_invalid")

    def test_scope_schema_and_unsafe_javascript_number(self):
        tool=next(x for x in external_mcp.TOOLS if x["name"]=="ozon_supply_cargoes")
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertTrue(external_mcp._builtin_tool_allowed("catalog_read","ozon_supply_cargoes"))
        self.assertFalse(external_mcp._builtin_tool_allowed("reviews_read","ozon_supply_cargoes"))
        with self.assertRaises(ValueError):
            expansion_gateway.execute("ozon_supply_cargoes",{"supply_id":9007199254740993},
                                      self.creds,self.temp.name,time.monotonic()+10)
        self.assertFalse(self.calls)
        market_catalog.validate("market_api_read",{"operation_id":"ozon_post_v1_cargoes_supplies_get",
                                                   "input":{"body":{"supply_ids":["9007199254740993"]}}})


if __name__ == "__main__":
    unittest.main()
