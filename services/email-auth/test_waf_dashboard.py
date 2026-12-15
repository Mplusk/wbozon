import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import test_portal
import waf_dashboard


class DashboardTests(unittest.TestCase):
    setUp = test_portal.Tests.setUp
    tearDown = test_portal.Tests.tearDown
    request = test_portal.Tests.request

    def fixture(self):
        return {"version":1,"generated_at":"2026-12-15T19:00:00+00:00",
                "traffic":{"total":12,"matches":2,"errors":0},
                "decisions":{"geo":3,"scanner":1,"rate":2,"crs":0},
                "countries":{"CN":3,"UA":1,"RU":8},
                "geo":{"status":"available","release":"2026-12"},
                "geo_runtime":"ready","policy":{"profiles":["catalog"]}}

    def test_dashboard_requires_owner_and_shows_sanitised_statistics(self):
        headers={"QUERY_STRING":"tab=waf"}
        self.assertEqual(self.request(cookie=False,headers=headers)["status"],"401 Unauthorized")
        with patch.object(waf_dashboard,"read_summary",return_value=self.fixture()):
            page=self.request(headers=headers)
        self.assertEqual(page["status"],"200 OK")
        for text in ("Безопасность и WAF","Всего запросов","Китай","Украина","Блокировка",
                     "Наблюдение","DB-IP"):
            self.assertIn(text,page["body"])
        self.assertNotIn("192.0.2.1",page["body"])
        self.assertEqual(page["headers"]["Cache-Control"],"no-store")

    def test_unsafe_data_is_not_reflected_and_unavailable_is_clear(self):
        sample=self.fixture()
        sample["countries"]={"<script>":2}
        sample["policy"]={"profiles":["<img>",{}]}
        page=waf_dashboard.render(sample,now=datetime(2026,12,15,19,tzinfo=timezone.utc))
        self.assertNotIn("<script>",page)
        self.assertNotIn("<img>",page)
        with patch.object(waf_dashboard,"read_summary",side_effect=FileNotFoundError):
            page=self.request(headers={"QUERY_STRING":"tab=waf"})
        self.assertIn("Данные временно недоступны",page["body"])

    def test_dashboard_does_not_accept_post(self):
        result=self.request(method="POST",data={},headers={"QUERY_STRING":"tab=waf"})
        self.assertEqual(result["status"],"400 Bad Request")
