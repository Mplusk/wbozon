import io
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

import finance_gate
import market_catalog
import market_specs
import seller_reports


class ReportContracts(unittest.TestCase):
    def test_every_report_selects_a_reviewed_read_operation(self):
        for group, (_, choices) in seller_reports.GROUPS.items():
            props, required = market_specs.schema(group)
            self.assertEqual(required, ["report"])
            self.assertEqual(set(props["report"]["enum"]), set(choices))
            for option, op in choices.items():
                with self.subTest(group=group, report=option):
                    route, inp = seller_reports.request(group, {"report":option})
                    self.assertIsNone(inp)
                    self.assertEqual((route["category"],route["operation_id"]), ("read",op))
        group="ozon_settlement_reports"
        route,inputs=seller_reports.request(group, {"report":"decompensations","input":{}})
        self.assertEqual(inputs["body"],{"page":1,"page_size":100,"report_type":"DECOMPENSATION_REPORT"})
        with self.assertRaises(ValueError):
            seller_reports.request(group,{"report":"decompensations","input":{"body":{"report_type":"ALL"}}})

    def test_macrocluster_result_has_names_and_counts_without_warehouse_dump(self):
        raw={"data":{"result":[{"macrolocal_cluster_id":"4036","data":{
            "macrolocal_cluster":{"name":"Воронеж"},"fulfillments":[{"warehouse_id":1}]}},
            {"macrolocal_cluster_id":4039,"data":{"macrolocal_cluster":{"name":"Москва"},"fulfillments":[]}}]}}
        with patch.object(market_catalog,"transfer",return_value=raw):
            result=seller_reports.execute("ozon_fbo_reports",{"report":"macroclusters","input":{},"cluster_id":4036},{},None,0)
        self.assertEqual(result["data"],{"clusters":[{"cluster_id":4036,"name":"Воронеж","warehouse_count":1}]})
