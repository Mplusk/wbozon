import copy
from decimal import Decimal
from datetime import datetime, timedelta, timezone
import tempfile
import time
import unittest
from unittest.mock import patch

import market_specs
import external_mcp
import ozon_supply_prepare as preview


class FboPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.creds={"client_id":"seller-test","api_key":"synthetic"}
        self.args={"supply_items":[{"sku":"900","quantity":3}],
                   "macrolocal_cluster_id":"10","supply_scheme":"DIRECT"}
        self.responses={
            "ozon_product_info_list":{"items":[{"id":101,"offer_id":"A-1","name":"Fixture",
                "sku":900,"sources":[{"sku":900,"source":"sds"}]}]},
            "ozon_product_attributes":{"result":[{"id":101,"offer_id":"A-1","height":100,"width":200,
                "depth":300,"dimension_unit":"mm","weight":500,"weight_unit":"g"}],"total":1,"last_id":""},
            "ozon_stocks_info":{"items":[{"product_id":101,"offer_id":"A-1","stocks":[
                {"type":"fbo","sku":900,"present":5,"reserved":1},
                {"type":"fbs","sku":900,"present":2,"reserved":0}]}],
                "total_items":1,"cursor":"a-nonempty-terminal-cursor"},
            "ozon_list_5":{"clusters":[{"id":20,"macrolocal_cluster_id":10,"name":"Fixture cluster",
                "logistic_clusters":[{"warehouses":[{"warehouse_id":31,"name":"Fixture warehouse","type":"STORAGE"}]}]}]}}
        self.calls=[]
        patcher=patch("ozon_supply_prepare.dev.fetch",side_effect=self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self,operation,body,creds,directory,deadline):
        self.calls.append(operation)
        if operation not in self.responses:
            raise AssertionError("Unexpected provider operation")
        return copy.deepcopy(self.responses[operation]),"2026-12-25T13:00:00Z"

    def call(self,args=None):
        value=args or self.args
        market_specs.validate("ozon_supply_draft_preview",value)
        return preview.read(value,self.creds,self.temp.name,time.monotonic()+15)

    def test_catalog_exposes_the_new_tools_only_as_read_only(self):
        for name in ("ozon_supply_draft_preview","ozon_supply_draft_info","ozon_supply_slots_search"):
            tool=next(tool for tool in external_mcp.TOOLS if tool["name"]==name)
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertTrue(external_mcp._builtin_tool_allowed("marketplaces",name))
            self.assertTrue(external_mcp._builtin_tool_allowed("catalog_read",name))
            self.assertFalse(external_mcp._builtin_tool_allowed("catalog_reviews",name))

    def test_local_preview_checks_identity_fbo_and_exact_volume(self):
        result=self.call()
        item,=result["items"]
        self.assertEqual((item["sku"],item["offer_id"],item["product_id"]),("900","A-1","101"))
        self.assertEqual(item["status"],"ready_for_provider_draft_check")
        self.assertEqual(Decimal(item["packaging"]["volume_litres"]),Decimal("6"))
        self.assertEqual(Decimal(result["total_volume_litres"]),Decimal("18"))
        self.assertEqual(item["fbo_stock"],{"present":5,"reserved":1,"source":"/v4/product/info/stocks"})
        self.assertFalse(result["technical_draft_created"])
        self.assertFalse(result["can_book"])
        self.assertIsNone(result["estimated_tariff"])
        self.assertEqual(result["data_as_of"],"2026-12-25T13:00:00Z")
        self.assertEqual(self.calls,["ozon_product_info_list","ozon_product_attributes","ozon_stocks_info","ozon_list_5"])

    def test_distinct_skus_may_not_be_inferred_or_duplicated(self):
        args=copy.deepcopy(self.args)
        args["supply_items"].append({"sku":"900","quantity":1})
        with self.assertRaises(ValueError):
            self.call(args)
        args=copy.deepcopy(self.args)
        args["supply_items"][0]["sku"]="901"
        self.responses["ozon_product_info_list"]["items"]=[]
        result=self.call(args)
        item,=result["items"]
        self.assertEqual(item["status"],"identity_unavailable")
        self.assertIsNone(item["total_volume_litres"])
        self.assertIsNone(result["total_volume_litres"])

    def test_fbs_stock_does_not_count_as_fbo_and_crossdock_is_unconfirmed(self):
        self.responses["ozon_stocks_info"]["items"][0]["stocks"].pop(0)
        args=dict(self.args,supply_scheme="CROSSDOCK")
        result=self.call(args)
        self.assertEqual(result["items"][0]["status"],"fbo_sku_unconfirmed")
        self.assertIsNone(result["items"][0]["fbo_stock"])
        self.assertEqual(result["route"]["dropoff_status"],"requires_separate_provider_check")
        self.assertFalse(result["technical_draft_created"])

    def test_dimensions_are_independent_from_missing_weight(self):
        self.responses["ozon_product_attributes"]["result"][0].pop("weight")
        item,=self.call()["items"]
        self.assertEqual(item["status"],"packaging_weight_unavailable")
        self.assertIsNone(item["packaging"]["weight_grams"])
        self.assertEqual(Decimal(item["total_volume_litres"]),Decimal("18"))

    def test_incomplete_or_conflicting_provider_data_is_not_accepted(self):
        self.responses["ozon_stocks_info"]["total_items"]=2
        with self.assertRaises(ValueError):
            self.call()
        self.responses["ozon_stocks_info"]["total_items"]=1
        self.responses["ozon_product_attributes"]["result"][0]["offer_id"]="DIFFERENT"
        result=self.call()
        self.assertEqual(result["items"][0]["status"],"source_identity_unconfirmed")
        self.assertIsNone(result["total_volume_litres"])

    def test_warehouse_list_is_paginated_and_stable(self):
        rows=self.responses["ozon_list_5"]["clusters"][0]["logistic_clusters"][0]["warehouses"]
        rows[:]=[{"warehouse_id":n,"name":"Warehouse "+str(n),"type":"STORAGE"} for n in range(100,177)]
        first=self.call(dict(self.args,limit=50))
        self.assertEqual(len(first["route"]["warehouses"]),50)
        self.assertEqual(first["route"]["warehouse_count"],77)
        self.assertEqual(first["route"]["next_warehouse_offset"],50)
        second=self.call(dict(self.args,limit=50,offset=50))
        self.assertEqual(len(second["route"]["warehouses"]),27)
        self.assertIsNone(second["route"]["next_warehouse_offset"])
        self.assertFalse({r["warehouse_id"] for r in first["route"]["warehouses"]} &
                         {r["warehouse_id"] for r in second["route"]["warehouses"]})

    def test_large_identifiers_require_exact_string_input(self):
        self.assertEqual(preview._id("9007199254740992"),"9007199254740992")
        with self.assertRaises(ValueError):
            preview._id(9007199254740992)
        self.assertEqual(preview._id(9007199254740992,provider=True),"9007199254740992")
        with self.assertRaises(ValueError):
            preview._id("9223372036854775808")

    def test_unverified_cluster_and_invalid_quantities_fail(self):
        with self.assertRaises(ValueError):
            self.call(dict(self.args,macrolocal_cluster_id="999"))
        for quantity in (0,-1,True,1.5,100001):
            broken=copy.deepcopy(self.args)
            broken["supply_items"][0]["quantity"]=quantity
            with self.subTest(quantity=quantity),self.assertRaises(ValueError):
                self.call(broken)


class FboSlotsTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        today=datetime.now(timezone.utc).date()
        self.start=today.isoformat()
        self.end=(today+timedelta(days=5)).isoformat()
        self.args={"draft_id":"501","supply_scheme":"DIRECT","date_from":self.start,"date_to":self.end,
                   "selected_warehouses":[{"macrolocal_cluster_id":"10","storage_warehouse_id":"31"}]}
        self.info={"status":"SUCCESS","errors":[],"clusters":[{"macrolocal_cluster_id":10,
            "supply_type":"DIRECT","warehouses":[{"storage_warehouse":{"warehouse_id":31}}]}]}
        self.slots={"error_reason":"UNSPECIFIED","result":{"requested_date_from":self.start,
            "requested_date_to":self.end,"drop_off_warehouse_timeslots":{"warehouse_timezone":"UTC",
            "days":[{"date_in_timezone":self.start,"timeslots":[{"from_in_timezone":self.start+"T09:00:00",
                                                                  "to_in_timezone":self.start+"T10:00:00"}]}]}}}
        self.calls=[]
        patcher=patch("ozon_supply_prepare.dev.fetch",side_effect=self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self,operation,body,creds,directory,deadline):
        self.calls.append((operation,body))
        if operation=="ozon_post_v2_draft_create_info":
            return copy.deepcopy(self.info),"2026-12-25T13:00:00Z"
        if operation=="ozon_post_v2_draft_timeslot_info":
            return copy.deepcopy(self.slots),"2026-12-25T13:01:00Z"
        raise AssertionError("Unexpected provider operation")

    def call(self,args=None):
        value=args or self.args
        market_specs.validate("ozon_supply_slots_search",value)
        return preview.slots(value,{"client_id":"seller","api_key":"synthetic"},self.temp.name,time.monotonic()+15)

    def test_draft_info_lists_seller_scoped_warehouse_ids_without_addresses(self):
        self.info["clusters"][0]["warehouses"][0]["storage_warehouse"]["address"]="private address"
        result=preview.draft_info({"draft_id":"501"},{"client_id":"seller","api_key":"synthetic"},
                                  self.temp.name,time.monotonic()+15)
        self.assertEqual(result["status"],"ready")
        self.assertEqual(result["items"][0]["macrolocal_cluster_id"],"10")
        self.assertEqual(result["items"][0]["storage_warehouse_id"],"31")
        self.assertNotIn("address",str(result))
        self.assertFalse(result["technical_draft_created"])
        self.assertEqual([c[0] for c in self.calls],["ozon_post_v2_draft_create_info"])

    def test_draft_info_does_not_claim_pending_is_empty_or_ready(self):
        self.info["status"]="IN_PROGRESS"
        result=preview.draft_info({"draft_id":"501"},{"client_id":"seller","api_key":"synthetic"},
                                  self.temp.name,time.monotonic()+15)
        self.assertEqual(result["status"],"pending")
        self.assertFalse(result["complete"])

    def test_draft_info_reports_errors_as_partial_even_when_provider_status_is_success(self):
        self.info["errors"]=[{"error_reasons":["INVALID_VOLUME"],"message":"provider text"}]
        result=preview.draft_info({"draft_id":"501"},{"client_id":"seller","api_key":"synthetic"},
                                  self.temp.name,time.monotonic()+15)
        self.assertEqual(result["status"],"partial")
        self.assertEqual(result["error_reasons"],["INVALID_VOLUME"])
        self.assertFalse(result["complete"])
        self.assertNotIn("provider text",str(result))

    def test_confirmed_slots_do_not_create_or_book_anything(self):
        result=self.call()
        self.assertEqual(result["status"],"available")
        self.assertEqual(len(result["items"]),1)
        self.assertEqual(result["warehouse_timezone"],"UTC")
        self.assertFalse(result["technical_draft_created"])
        self.assertFalse(result["can_book"])
        self.assertEqual([x[0] for x in self.calls],
                         ["ozon_post_v2_draft_create_info","ozon_post_v2_draft_timeslot_info"])
        self.assertEqual(self.calls[1][1]["selected_cluster_warehouses"],
                         [{"macrolocal_cluster_id":10,"storage_warehouse_id":31}])

    def test_empty_slots_are_confirmed_only_after_valid_response(self):
        self.slots["result"]["drop_off_warehouse_timeslots"]["days"]=[]
        result=self.call()
        self.assertEqual(result["status"],"no_slots")
        self.assertTrue(result["complete"])
        self.slots["result"]["requested_date_to"]="2001-01-01"
        with self.assertRaises(ValueError):
            self.call()

    def test_pending_or_mismatched_draft_never_requests_slots(self):
        self.info["status"]="IN_PROGRESS"
        self.assertEqual(self.call()["status"],"pending")
        self.assertEqual(len(self.calls),1)
        self.info["status"]="SUCCESS"
        wrong=copy.deepcopy(self.args)
        wrong["selected_warehouses"][0]["storage_warehouse_id"]="32"
        with self.assertRaises(ValueError):
            self.call(wrong)
        self.assertTrue(all(x[0]=="ozon_post_v2_draft_create_info" for x in self.calls))

    def test_provider_error_or_duplicate_slot_is_not_success(self):
        self.slots["error_reason"]="INVALID_CLUSTERS_COUNT"
        result=self.call()
        self.assertEqual(result["status"],"provider_rejected")
        self.assertFalse(result["complete"])
        self.slots["error_reason"]="UNSPECIFIED"
        day=self.slots["result"]["drop_off_warehouse_timeslots"]["days"][0]
        day["timeslots"].append(dict(day["timeslots"][0]))
        with self.assertRaises(ValueError):
            self.call()

    def test_slot_dates_are_bounded_before_any_provider_request(self):
        wrong=copy.deepcopy(self.args)
        wrong["date_to"]=(datetime.now(timezone.utc).date()+timedelta(days=28)).isoformat()
        with self.assertRaises(ValueError):
            self.call(wrong)
        self.assertFalse(self.calls)


if __name__=="__main__":
    unittest.main()
