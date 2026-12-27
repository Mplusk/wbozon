import unittest

import ozon_act_finance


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


if __name__ == "__main__":
    unittest.main()
