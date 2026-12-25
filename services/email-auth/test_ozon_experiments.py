import copy
from datetime import date, timedelta, timezone, datetime
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

import market_history
import ozon_development as dev
import ozon_experiments as experiments
from test_ozon_card_actions import snapshot, SECOND


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory=str(Path(self.temp.name)/"gates")
        self.store=SimpleNamespace(subject="fixture-client",portal=SimpleNamespace(finance_gate_dir=self.directory))
        self.credentials={"client_id":"seller-1","api_key":"synthetic-secret"}
        current=datetime.now(timezone.utc).date()
        start=current-timedelta(days=current.weekday()+70)
        self.dates=[start+timedelta(days=i) for i in range(28)]
        self.args={"sku":"900","variant_b_image":SECOND,
                   "a_from":self.dates[0].isoformat(),"a_to":self.dates[13].isoformat(),
                   "b_from":self.dates[14].isoformat(),"b_to":self.dates[-1].isoformat(),
                   "primary_metric":"units_per_1000_card_views","request_id":"fixture-request-1234"}
        self.state=snapshot()
        self.report={"complete":True,"items":[{"sku":"900","date":day.isoformat(),"ordered_units":2,
                      "hits_view_pdp":100,"hits_tocart_pdp":10} for day in self.dates]}

    def read(self,name,args):
        if name=="ozon_card_snapshot":
            return {"items":[copy.deepcopy(self.state)]}
        if name=="ozon_sku_daily":
            return copy.deepcopy(self.report)
        raise AssertionError("Unexpected marketplace operation")

    def plan(self):
        return experiments.create(self.read,self.store,"oc_fixture",self.args,self.credentials)

    def record(self,changed_price=False):
        product={"product_id":"101"}
        for index,day in enumerate(self.dates):
            stamp=day.isoformat()+"T12:00:00+00:00"
            data=copy.deepcopy(self.state)
            if index>=14:
                data["media"]["primary_image"]=SECOND
                data["revision"]="b"*64
            dev._save("card",data,product,self.credentials,self.directory,stamp)
            price={"revision":("d" if changed_price and index>=14 else "c")*64,
                   "currency":"RUB","seller_prices":{"price":"100" if index<14 or not changed_price else "120"}}
            dev._save("price",price,product,self.credentials,self.directory,stamp)

    def test_local_plan_is_idempotent_and_bound_to_client_and_account(self):
        first=self.plan()
        self.assertEqual(first["status"],"planned")
        self.assertFalse(first["plan"]["marketplace_change"])
        self.assertEqual(first,self.plan())
        changed=dict(self.args,variant_b_image="https://ir-20.ozone.ru/p/other.jpg")
        with self.assertRaises(ValueError):
            experiments.create(self.read,self.store,"oc_fixture",changed,self.credentials)
        other=SimpleNamespace(subject="different",portal=self.store.portal)
        with self.assertRaises(ValueError):
            experiments.measure(self.read,other,"oc_fixture",first["experiment_id"],self.credentials)
        db=Path(self.temp.name)/".market-reports"/"history-v2.db"
        self.assertNotIn(self.credentials["api_key"].encode(),db.read_bytes())
        self.assertNotIn(SECOND.encode(),db.read_bytes())

    def test_measurement_keeps_units_separate_from_orders_and_never_claims_causality(self):
        saved=self.plan()
        self.record(changed_price=True)
        result=experiments.measure(self.read,self.store,"oc_fixture",saved["experiment_id"],self.credentials)
        self.assertEqual(result["status"],"inconclusive")
        self.assertFalse(result["causal_effect_confirmed"])
        self.assertIsNone(result["winner"])
        self.assertIn("seller_price_changed",result["limitations"])
        self.assertIn("stock_history_not_verified",result["limitations"])
        self.assertEqual([p["ordered_units"] for p in result["variants"]],["28","28"])
        self.assertEqual([p["units_per_1000_card_views"] for p in result["variants"]],["20.0000","20.0000"])
        self.assertIsNone(result["variants"][0]["search_impressions"])
        self.assertNotIn("orders",result["variants"][0])

    def test_missing_days_or_small_samples_never_become_zero_or_winner(self):
        saved=self.plan()
        self.record()
        self.report["items"].pop()
        result=experiments.measure(self.read,self.store,"oc_fixture",saved["experiment_id"],self.credentials)
        self.assertIsNone(result["variants"][1]["ordered_units"])
        self.assertIn("analytics_days_missing",result["limitations"])
        self.assertIsNone(result["winner"])

    def test_periods_must_cover_comparable_weekdays(self):
        broken=dict(self.args,b_from=self.dates[15].isoformat(),b_to=(self.dates[-1]+timedelta(days=1)).isoformat())
        with self.assertRaises(ValueError):
            experiments.create(self.read,self.store,"oc_fixture",broken,self.credentials)
        broken=dict(self.args,variant_b_image="https://example.org/image?signature=secret")
        with self.assertRaises(ValueError):
            experiments.create(self.read,self.store,"oc_fixture",broken,self.credentials)


if __name__ == "__main__":
    unittest.main()
