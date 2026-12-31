import copy
import base64
import json
import unittest
import urllib.error
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import expansion_gateway
import finance_gate
import market_archive
import market_composites
import market_cooldown
import market_health
import market_history
import market_specs
import market_transport
import ozon_details
import ozon_expansion
import supply_history
import supply_plan


class ResumeWire:
    deadline = float("inf")

    def __init__(self):
        self.records = {}

    @contextmanager
    def progress(self, name, args):
        key = (name, json.dumps(args, sort_keys=True))
        yield copy.deepcopy(self.records.get(key)), lambda value, ttl: self.records.update({key: copy.deepcopy(value)})


class Recovery(unittest.TestCase):
    def test_split_orders_are_detected_by_order_number_without_a_seller_override(self):
        state = {"locations":{}, "orders":{}, "issues":set(), "transit":{}}
        def posting(i):
            return {"warehouse_id":8, "warehouse_name":"N", "created_at":"2026-09-09T12:00:00Z",
                    "quantity":1, "posting_number":f"P{i}", "order_number":"bulk" if i<13 else f"normal-{i}",
                    "order_id":i+100, "sku":42, "status":"delivered"}
        rows = [posting(i) for i in range(15)]
        supply_plan._scan(state,"orders",{"items":rows+[rows[0]]},"ozon","2026-09-01","2026-09-30")
        loc = state["locations"]["8"]
        loc["wholesale_daily"] = {}
        seen = supply_plan._wholesale(state, {"bulk_order_min_units":10})
        self.assertEqual([(g["basis"],g["order_number"],g["postings"],g["units"]) for g in seen],
                         [("order_number","bulk",13,13)])
        self.assertEqual(loc["daily"]["2026-09-09"]-loc["wholesale_daily"]["2026-09-09"],2)

    def test_sales_uses_same_wholesale_groups_and_config_as_supply_plan(self):
        day = "2026-09-09"
        rows = [{"article": "A", "created_at": day + "T12:00:00+00:00", "warehouse_id": 8,
                 "sku": 42, "posting_number": str(i), "order_number": "bulk" if i < 13 else str(i),
                 "status": "delivered", "quantity": 1} for i in range(15)]
        wire = ResumeWire()
        with patch.object(supply_plan, "archived_ozon_orders", return_value=rows):
            output = supply_plan.ozon_wholesale(wire, "A", "2026-09-01", "2026-09-30")
        self.assertEqual((output["gross_fbo_units"], output["units"], output["detected_orders"]), (15, 13, 1))







    def test_actual_last_mile_type_names_are_separate_from_main_logistics(self):
        dictionary = {"types":[
            {"id":1, "name":"LastMileCourier", "description":"Доставка до места выдачи", "category":"other"},
            {"id":2, "name":"DeliveryToHandoverPlaceByOzon", "description":"Доставка до места выдачи силами Ozon", "category":"other"},
            {"id":3, "name":"Logistic", "description":"Логистика", "category":"logistics"}]}
        breakdown = [dict(sku="20",type_id=i,currency="RUB",observed_row_sum=value)
                     for i,value in ((1,"-4"),(2,"-3"),(3,"-12"))]
        cost = ozon_details.label_posting_accruals({"breakdown":breakdown,"returned_posting_numbers":["P"]},dictionary)
        report = {"currency":"RUB","observed_delivery_units":2,"observed_return_rows":0,
                  "selected_rows":[{"sku":"20","posting_number":"P","delivery_commission":{"total":"90","amount":"100","standard_fee":"10"}}]}
        def finance(name, args, wire):
            return report if name=="ozon_realization_article_month" else cost
        result = market_composites.accounting({"month":"2026-10"},{"ozon":object()},
                                              {"ozon_offer_id":"A"},finance)
        row, = result["items"]
        self.assertEqual((row["amounts"]["logistics"],row["amounts"]["last_mile"]),("12","7"))
        self.assertEqual((row["per_sold_unit"]["last_mile"],row["reported_return_rows"]),( "3.5",0))
        self.assertEqual(result["sources"]["ozon"]["accrual_postings_returned"],1)

    def test_dictionary_retry_uses_the_previously_saved_postings(self):
        wire = ResumeWire()
        wire.creds,wire.gate_dir={"client_id":"17","api_key":"fixture"}, "/fixture"
        args=dict(posting_numbers=["P"],view="summary",include_types=True)
        def gate(_dir,_creds,read,_end,*,allow_retry):
            self.assertTrue(allow_retry)
            return read()
        with patch("portal._finance_read_with_retry",side_effect=gate), patch("portal._provider_read",
                side_effect=[{"breakdown":[]},finance_gate.GateError("cooldown",1),{"types":[]}]) as read:
            with self.assertRaises(finance_gate.GateError):
                expansion_gateway.regulated_ozon("ozon_posting_accruals",args,wire)
            final=expansion_gateway.regulated_ozon("ozon_posting_accruals",args,wire)
        self.assertEqual([a.args[0] for a in read.call_args_list],["ozon_posting_accruals","ozon_accrual_types","ozon_accrual_types"])
        self.assertFalse(read.call_args_list[0].args[1]["include_types"])
        self.assertEqual(final["observed_category_breakdown"],[])

    def test_received_malformed_cash_statement_releases_account_but_lost_headers_do_not(self):
        args = {"date_from":"2026-10-01","date_to":"2026-10-31"}
        with TemporaryDirectory() as tmp, patch.object(finance_gate,"_boot_identity",return_value="a"*64):
            gate = str(Path(tmp,"finance"))
            with self.assertRaises(finance_gate.ProviderResponseInvalid):
                finance_gate.run(gate,"17",lambda:ozon_expansion._cash(args,lambda *a,**k:{"result":[]}))
            def lost_headers(*args,**kwargs):
                raise TimeoutError()
            with self.assertRaises(TimeoutError):
                finance_gate.run(gate,"17",lambda:ozon_expansion._cash(args,lost_headers))
            with self.assertRaises(finance_gate.GateError) as blocked:
                finance_gate.run(gate,"17",lambda:self.fail("unknown upstream response"))
            self.assertEqual(blocked.exception.reason,"retry_time_unknown")

    def test_lost_body_after_successful_headers_keeps_finance_account_available(self):
        from unittest.mock import MagicMock
        with TemporaryDirectory() as tmp, patch.object(finance_gate,"_boot_identity",return_value="a"*64):
            gate = str(Path(tmp,"finance"))
            wire = market_transport.Wire("ozon",{"client_id":"17","api_key":"fixture"},gate,float("inf"))
            reply = MagicMock()
            reply.__enter__.return_value=reply
            reply.status=200
            reply.read.side_effect=TimeoutError()
            wire.opener = SimpleNamespace(open=lambda *a,**kw:reply)
            with self.assertRaises(finance_gate.ProviderBodyTimeout):
                finance_gate.run(gate,"17",lambda:wire("POST",ozon_expansion.BASE+"/v1/finance/cash-flow-statement/list",body={}))
            self.assertEqual(finance_gate.run(gate,"17",lambda:"ready"),"ready")

    def test_recurring_display_rate_keeps_the_exact_source_total(self):
        record=market_composites.unit_row("ozon","A","RUB",3,None,{"logistics":"10","last_mile":"5.01"})
        self.assertEqual(record["per_sold_unit"]["logistics"],"3.3333")
        self.assertEqual((record["amounts"]["logistics"],record["per_sold_unit"]["last_mile"]),("10","1.67"))



    def test_two_ozon_catalogs_confirm_all_skus(self):
        def wire(method, url, **kwargs):
            if url.endswith("/info/list"):
                raise market_cooldown.MethodLimited("retry_time_unknown")
            if url.endswith("/attributes"):
                return {"result": [{"id": 81, "offer_id": "001", "name": "Товар", "sku": 17}]}
            return {"items": [{"product_id": 81, "offer_id": "001", "stocks": [
                {"sku": 17, "type": "fbo"}, {"sku": 22, "type": "fbs"}]}]}
        self.assertEqual(ozon_expansion._article_card("001", wire)["sku_candidates"], ["17", "22"])
        self.assertIsNone(ozon_expansion._article_card("1", wire))

    def test_single_order_schema_preserves_nested_bundle_and_timeslot(self):
        class Details(ResumeWire):
            def __call__(self, method, url, **kwargs):
                if url.endswith("/supply-order/get"):
                    raise market_cooldown.MethodLimited("retry_time_unknown")
                assert url.endswith("/v1/supply-order/details") and kwargs["body"] == {"order_id":91}
                return {"order_id":91,"order_number":"S-91","timeslot":{"value":{"timeslot":{"from":"2026-10-02T08:00:00Z"}}},
                        "supplies":[{"supply_id":71,"content":{"bundle_id":"bundle-1"},"supply_state":"COMPLETED"}]}
        data = ozon_expansion._order_details({"order_ids":["91"]},Details())
        row, = data["orders"]
        self.assertEqual((row["supplies"][0]["bundle_id"],row["timeslot_from"]),("bundle-1","2026-10-02T08:00:00Z"))
        self.assertFalse(data["pending"])

    def test_delivered_postings_account_for_amounts_only_in_their_reported_currency(self):
        class Postings(ResumeWire):
            def __call__(self, method, url, **kwargs):
                assert kwargs["body"]["filter"]["statuses"] == ["delivered"]
                return {"has_next":False,"postings":[{"posting_number":"X-7","status":"delivered","products":[
                    {"offer_id":"A","quantity":1,"sku":71,"price":{"amount":"180","currency":"RUB"}},
                    {"offer_id":"A","quantity":2,"sku":72,"price":{"amount":"170","currency":"RUB"}}],
                    "financial_data":{"products":[{"product_id":71,"commission":{"amount":20,"currency":"RUB"},"payout":160},
                                                 {"product_id":72,"commission":{"amount":30,"currency":"RUB"},"payout":310}]}}]}
        data = ozon_expansion.delivered_economics(dict(date_from="2026-10-01",date_to="2026-10-31"),"A",Postings())
        self.assertTrue(data["complete"])
        self.assertEqual(data["observed_delivered_units"], 3)
        self.assertEqual(data["item_prices"]["RUB"]["amount"], "520")
        self.assertEqual(data["commissions"]["RUB"], {"amount":"20","covered_units":1,"per_covered_unit":"20.0000"})
        self.assertFalse(data["included_in_realization"])

    def test_wholesale_across_postings_requires_shared_order_identity(self):
        state = {"locations": {"W": {"wholesale_daily": {}}}, "orders": {}, "order_groups": {}}
        for i in range(20):
            key = str(i)
            state["orders"][key] = ["W", "2026-09-09", 1, False]
            state["order_groups"][key] = "bulk" if i < 13 else key
        supply_plan._wholesale(state, {"bulk_order_min_units": 10})
        self.assertEqual(state["locations"]["W"]["wholesale_daily"], {"2026-09-09": 13})
        state["locations"]["W"]["wholesale_daily"].clear()
        state["order_groups"].clear()
        supply_plan._wholesale(state, {"bulk_order_min_units": 10})
        self.assertFalse(state["locations"]["W"]["wholesale_daily"])

    def test_verified_seller_adjustment_preserves_other_orders_and_overlapping_group(self):
        with TemporaryDirectory() as folder:
            day = "2026-09-09"
            plan = {"done": {"orders": True}, "locations": {"W": {"daily": {day: 15}, "wholesale_daily": {day: 5}}}}
            entry = {"marketplace":"ozon","article":"01","warehouse":"W","date":day,"units":13,"source":"owner confirmation"}
            Path(folder,"supply-order-adjustments.json").write_text(json.dumps({"version":1,"entries":[entry]}), encoding="utf8")
            wire = SimpleNamespace(gate_dir=str(Path(folder, "gate")))
            check = lambda: supply_plan._seller_wholesale(wire,plan,"ozon","01",day,day)
            result = check()
            self.assertTrue(result[0]["applied"])
            self.assertEqual(result[0]["already_classified"], 5)
            self.assertEqual(plan["locations"]["W"]["wholesale_daily"][day], 13)
            self.assertEqual(plan["locations"]["W"]["daily"][day], 15)
            self.assertEqual(check()[0]["already_classified"], 13)
            plan["locations"]["W"].update(daily={day:8}, wholesale_daily={})
            self.assertFalse(check()[0]["applied"])
            self.assertEqual(plan["locations"]["W"]["wholesale_daily"], {})

    def test_exact_directory_join_and_bounded_catalog(self):
        warehouses = [{"warehouse_id": i, "name": str(i)} for i in range(200)]
        wire = lambda *a, **k: {"clusters": [{"id": 8, "name": "Центр", "logistic_clusters": [{"warehouses": warehouses}]}]}
        state = {"locations": {"111": {"cluster_id": None}}, "issues": set()}
        supply_plan._assign_clusters(state, wire)
        self.assertEqual(state["locations"]["111"], {"cluster_id": 8, "cluster": "Центр"})
        group, = ozon_expansion.read("ozon_clusters", {}, wire)["items"]
        self.assertEqual((group["warehouse_count"], len(group["warehouses"])), (200, 3))
        page = ozon_expansion.read("ozon_clusters", {"mode": "details", "offset": 100, "limit": 10}, wire)
        self.assertEqual((page["items"][0]["warehouse_id"], page["next_cursor"]), (100, 110))






    def test_postings_archive_requires_both_schemes_and_keeps_financial_metrics_separate(self):
        class PostingWire(ResumeWire):
            provider, creds = "ozon", {"client_id":"1", "api_key":"fixture"}
            def __call__(self, method, url, **kwargs):
                scheme = "FBO" if "/fbo/" in url else "FBS"
                day_field = "created_at" if scheme == "FBO" else "in_process_at"
                item = {"sku":1, "offer_id":"01", "quantity":2, "price":{"amount":"12.50","currency":"RUB"}}
                return {"postings":[{"posting_number":scheme, day_field:"2026-11-15T06:00:00Z", "products":[item]}], "has_next":False}
        stored = {}
        history = SimpleNamespace(save_day=lambda owner, name, day, rows, stamp: stored.update({day:(stamp,rows)}),
                                  confirm=lambda *_:None,
                                  read_days=lambda _,name,*dates: stored if name=="ozon_posting_sku_daily" else {})
        self.assertEqual(market_archive.collect_posting_days(PostingWire(), history, "2026-11-15"), "complete")
        report = market_history.historical_read(history,"owner","ozon_sku_daily",
                        {"date_from":"2026-11-09","date_to":"2026-11-15","article":"01"})
        self.assertEqual((len(report["posting_archive_days"]),report["archived_days"],report["complete"]), (7,0,False))
        self.assertEqual({r["date_basis"] for r in report["items"]},{"created_at_utc","in_process_at_utc"})
        self.assertTrue(all(r["posting_units"]==2 and r["posting_item_value"]=="25.00" and
                            r["ordered_units"] is None and r["revenue"] is None for r in report["items"]))






    def test_seven_archived_ozon_days_come_from_one_complete_page(self):
        wire, saved = ResumeWire(), {}
        wire.provider, wire.creds = "ozon", {"client_id":"1"}
        day = "2026-11-15"
        history = SimpleNamespace(save_day=lambda owner, name, day, rows, stamp: saved.update({day: rows}), confirm=lambda *a: None)
        with patch.object(ozon_expansion, "_daily", return_value=market_specs.result([{"date":day,"article":"A","sku":1}] )) as report:
            self.assertEqual(market_archive.collect(wire, history, "ozon_sku_daily", day), "complete")
        self.assertEqual(report.call_args.args[0]["date_from"], "2026-11-09")
        self.assertEqual((len(saved),len(saved[day]),saved["2026-11-10"]), (7,1,[]))

    def test_availability_uses_current_verified_day_and_exact_seller_code(self):
        wire = SimpleNamespace(gate_dir="/fixture", creds={"client_id":"17"})
        day, stamp = "2026-11-19", "2026-11-19T06:01:11+00:00"
        data = [{"article":"01","warehouse_id":7,"sku":4,"available_stock_count":3},
                {"article":"1","warehouse_id":9,"sku":8,"available_stock_count":70}]
        with patch("market_history.History") as factory:
            db = factory.return_value
            db.verified_days.return_value = {day: (stamp,data)}
            page = supply_plan._archived_stock("ozon","01",None,wire,day)
            self.assertEqual(page["items"], data[:1])
            self.assertEqual(page["stock_observed_at"], stamp)
            db.verified_days.assert_called_once_with("ozon",wire.creds,"ozon_availability",day,day)
            db.verified_days.return_value = {}
            self.assertIsNone(supply_plan._archived_stock("ozon","01",None,wire,day))


if __name__ == "__main__":
    unittest.main()
