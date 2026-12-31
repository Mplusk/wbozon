"""Offline integration regressions for sales-period comparison.

All provider responses, dates and product identifiers are synthetic. These
tests exercise the real provider adapters but replace their HTTP transport.
"""

import socket
import unittest
from decimal import Decimal
from unittest.mock import patch
from urllib.error import HTTPError

import market_composites


ARGS = {
    "previous_from": "2026-03-25", "previous_to": "2026-03-31",
    "date_from": "2026-04-01", "date_to": "2026-04-07",
}
MAPPING = {"ozon_offer_id": "A"}


def denied(url):
    return HTTPError(url, 403, "synthetic denial", {}, None)


class Ozon:
    def __init__(self, duplicate=False, wrong_day=False):
        self.duplicate = duplicate
        self.wrong_day = wrong_day

    def __call__(self, method, url, **options):
        if url.endswith("/v3/product/info/list"):
            return {"items": [{"id": 1, "offer_id": "A", "name": "A", "sku": 101,
                               "sources": [{"sku": 101, "source": "FBO"}]}]}
        if url.endswith("/v1/analytics/data"):
            body = options["body"]
            values = {"ordered_units": 5, "revenue": 500, "hits_view_pdp": 100,
                      "hits_tocart_pdp": 10, "conv_tocart_pdp": 10}
            points = [{
                "dimensions": [{"id": "101"}, {"id": "2026-01-01" if self.wrong_day else day}],
                "metrics": [values[metric] for metric in body["metrics"]],
            } for day in (ARGS["previous_from"], ARGS["date_from"])
                      if body["date_from"] <= day <= body["date_to"]]
            if self.duplicate and points:
                points.append(points[0].copy())
            return {"result": {"data": points}}
        if url.endswith("/v2/review/list"):
            raise denied(url)
        raise AssertionError("unexpected synthetic Ozon request")


class SalesComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for name in ("connect", "connect_ex"):
            restriction = patch.object(socket.socket, name, side_effect=AssertionError("network prohibited"))
            restriction.start()
            cls.addClassCleanup(restriction.stop)

    @staticmethod
    def compare(ozon=None):
        wires = {}
        if ozon is not None:
            wires["ozon"] = ozon
        return market_composites.comparison(ARGS, wires, MAPPING)

    def test_missing_ads_and_reviews_are_partial_but_core_metrics_remain(self):
        report = self.compare(Ozon())
        self.assertFalse(report["complete"])
        by_market = {row["marketplace"]: row for row in report["items"]}
        self.assertEqual(set(by_market), {"ozon"})
        for row in by_market.values():
            for period in (row["previous"], row["current"]):
                self.assertEqual(Decimal(str(period["ordered_units"])), 5)
                self.assertEqual(Decimal(str(period["views"])), 100)
                self.assertFalse(period["ads"]["complete"])
                self.assertIsNone(period["ads"].get("spend_by_currency"))
                self.assertFalse(period["reviews"]["complete"])
                self.assertIsNone(period["reviews"].get("mean_rating"))


    def test_ozon_duplicate_sku_day_is_not_counted_as_twice_the_orders(self):
        report = self.compare(ozon=Ozon(duplicate=True))
        row, = report["items"]
        self.assertFalse(row["current"]["complete"])
        self.assertNotIn("ordered_units", row["changes"])

    def test_ozon_outside_period_is_not_compared(self):
        report = self.compare(ozon=Ozon(wrong_day=True))
        row, = report["items"]
        self.assertFalse(row["current"]["complete"])
        self.assertNotIn("ordered_units", row["changes"])


if __name__ == "__main__":
    unittest.main()
