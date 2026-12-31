"""Contract regressions for the v2 provider projections using published response shapes."""

import unittest
from unittest.mock import patch
from contextlib import contextmanager
from types import SimpleNamespace
from datetime import datetime, timedelta
from decimal import Decimal

import market_specs, ozon_expansion
import market_history
import expansion_gateway
import finance_gate
import market_composites


class Reports(unittest.TestCase):
    def setUp(self):
        self.today = datetime.now(market_specs.MOSCOW).date().isoformat()
        self.dates = dict(date_from=self.today, date_to=self.today)


    def test_locality_dates_and_unknown_duration(self):
        def provider(method, url, **kwargs):
            self.assertEqual(kwargs["body"]["filter"]["period"], {"from": self.today, "to": self.today})
            return {
                "items": [
                    {
                        "cluster_to_id": "7",
                        "item": {"offer_id": "A", "sku": "17"},
                        "metrics": {"local_data": {"local_quantity": 2, "total_quantity": 3, "index": 67}},
                    }
                ],
                "total": 1,
            }

        (row,) = ozon_expansion.read("ozon_delivery_time", dict(self.dates, cluster_id=7), provider)["items"]
        self.assertEqual((row["article"], row["local_units"]), ("A", 2))
        self.assertIsNone(row["average_delivery_hours"])

    def test_locality_by_sku_uses_the_product_first_contract(self):
        def provider(method, url, *, body, ttl):
            if url.endswith("/v3/product/info/list"):
                self.assertEqual(body, {"sku":[17]})
                return {"items":[{"id":2,"offer_id":"A","sku":17}]}
            self.assertTrue(url.endswith("/items-clusters/info"))
            self.assertEqual(body["filter"]["skus"], ["17"])
            self.assertNotIn("macrolocal_cluster_to_ids", body["filter"])
            return {"items": [{"sku": "17", "macrolocal_cluster_to_id": "7",
                               "metrics": {"local_data": {"index": 67, "local_quantity": 2, "total_quantity": 3}}}],
                    "total": 1}
        (row,) = ozon_expansion.read("ozon_delivery_time", dict(self.dates, sku=17), provider)["items"]
        self.assertEqual((row["article"], row["sku"], row["cluster_id"], row["local_units"]), ("A", "17", "7", 2))

    def test_unfiltered_locality_returns_account_total_without_inventing_clusters(self):
        def provider(method, url, *, body, ttl):
            self.assertTrue(url.endswith("/local-sale/total"))
            self.assertEqual(body, {"period": {"from": self.today, "to": self.today}})
            return {"local_data": {"local_quantity": 3, "total_quantity": 4, "index": 75}}
        answer = ozon_expansion.read("ozon_delivery_time", self.dates, provider)
        self.assertFalse(answer["complete"])
        self.assertEqual(answer["items"][0]["local_units"], 3)
        self.assertIsNone(answer["items"][0]["cluster_id"])
        self.assertNotIn("article", answer["items"][0])

    def test_supply_slots_by_sku_does_not_request_account_warehouse_workload(self):
        from seller_ozon_views import _slots

        def fetch(group, report, inputs):
            self.assertEqual(report, "placement_zones")
            self.assertEqual(inputs, {"body": {"skus": ["17"]}})
            return {"products_placement": [{"sku": 17, "placement_zone": "zone"}]}

        reader = SimpleNamespace(args={"sku":17}, ids={"17"}, meta={}, fetch=fetch,
                                 section=lambda _, action: list(action()),
                                 product=lambda row, _, sku: [dict(row, article="A", sku=sku)])
        (row,) = _slots(reader)
        self.assertEqual((row["article"], row["sku"]), ("A", 17))
        self.assertEqual(reader.meta["warehouse_workload_status"], "product_eligibility_not_reported")


    def test_only_complete_requested_weeks_have_confirmed_totals(self):
        args = dict(article='A', group_by='week', date_from='2026-11-16', date_to='2026-11-18')
        for covered, expected in ((['2026-11-16'], None), (['2026-11-16', '2026-11-17', '2026-11-18'], 0)):
            row, = market_history.grouped_orders(args, [], covered)
            self.assertEqual((row['ordered_units'], row['cancelled_units']), (expected, expected))
            self.assertEqual((row['period_start'], row['period_end'], row['covered_days'], row['requested_days']),
                             ('2026-11-16', '2026-11-18', len(covered), 3))
            self.assertEqual(row['observed_ordered_units'], 0)

    def test_archive_article_keeps_known_rows_and_distinguishes_unmapped_skus_from_zero(self):
        day = self.today
        rows = [dict(article='A', sku='11', ordered_units=2), dict(article=None, sku='17', ordered_units=0)]
        history = SimpleNamespace(read_days=lambda *_: {day: (day+'T12:00:00Z', rows)})

        def read(**query):
            return market_history.historical_read(history, 'owner', 'ozon_sku_daily', dict(self.dates, **query))

        for article, observed in [('A', [rows[0]]), ('X', [])]:
            report = read(article=article)
            self.assertEqual(report['items'], observed)
            self.assertEqual(report['unresolved_article_rows'], 1)
            self.assertIn('archived_article_identity_missing', report['issues'])
            self.assertFalse(report['complete'])
        self.assertFalse(read(article='X', sku=17)['complete'])
        self.assertTrue(read(article='X', sku=11)['complete'])
        self.assertTrue(read(sku=17)['complete'])
        self.assertEqual(read(sku=17)['items'], [rows[1]])

    def test_comparison_uses_exact_seller_posting_during_a_catalog_cooldown(self):
        args={"article":"internal","previous_from":"2026-09-01","previous_to":"2026-09-30",
              "date_from":"2026-10-01","date_to":"2026-10-31"}
        offer={"ozon_offer_id":"O-A"}
        wires={"ozon":SimpleNamespace(gate_dir="fixture",creds={})}
        identity=market_specs.result([{"ozon":market_specs.result([],complete=False,status="cooldown"),
                                      }],complete=False)
        with patch.object(market_history,"History") as history, patch.object(market_composites,"comparison",return_value={}) as compare:
            history.return_value.verified_days.return_value={"2026-09-10":("stamp",[{"article":"O-A","offer_id":"O-A","sku":"19"}])}
            result=market_composites.verified_comparison(args,wires,offer,identity)
            self.assertIn("ozon",result["historical_identity_sources"])
            self.assertEqual(compare.call_args.args[2]["ozon_offer_id"],"O-A")
            other=dict(offer,ozon_offer_id="other")
            result=market_composites.verified_comparison(args,wires,other,identity)
            self.assertIn("ozon",result["unavailable_marketplaces"])

    def test_comparison_rejects_unverified_mapping(self):
        args = {"article": "napkin"}
        wires = {"ozon": object(), "performance": object()}
        failed = market_specs.result([], complete=False, status="retry_time_unknown", http_status=429,
                                     retry_after_seconds=None)
        with patch.object(market_composites, "comparison", side_effect=lambda *a: market_specs.result([{"observed": 1}])) as compare:
            unresolved = market_specs.result([{"ozon":failed}],complete=False)
            empty=market_composites.verified_comparison(args, wires, None, unresolved)
            self.assertFalse(empty["complete"])
            self.assertEqual((empty["items"],empty["status"]),([],"unverified_mapping"))
            self.assertEqual(empty["catalog_matches"],unresolved["items"])
            compare.assert_not_called()

    def test_rating_accepts_single_localization_snapshot_and_history(self):
        index = {"calculation_date": "2026-10-01T00:00:00Z", "localization_percentage": 0}
        for source, expected in ((index, [index]), ([index], [index]), (None, []), ({}, [])):
            with self.subTest(source=source):
                result = ozon_expansion.read("ozon_rating", {}, lambda *a, **kw: {
                    "groups": [{"group_name": "service", "items": []}], "localization_index": source})
                self.assertEqual(result["localization_index"], expected)
                self.assertEqual(len(result["items"]), 1)
        partial = ozon_expansion.read('ozon_rating', {}, lambda *a, **kw: {'localization_index': index})
        self.assertFalse(partial['complete'])
        self.assertEqual(partial['groups_status'], 'not_reported')
        self.assertEqual(partial['localization_index'], [index])
