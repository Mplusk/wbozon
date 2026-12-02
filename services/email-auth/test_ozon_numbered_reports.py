"""Ozon's numbered realization reports do not imply article-level totals."""
import json
import io
import unittest
from contextlib import contextmanager
from datetime import date
from unittest.mock import patch, MagicMock

import expansion_gateway
import market_composites
import ozon_realization as report
import portal


CREDS = {'client_id': '123', 'api_key': 'synthetic-private-key'}
ARGS = {'year': 2026, 'month': 11, 'offer_id': '0030'}


class BeforeShutdown(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 2)


class AfterShutdown(date):
    @classmethod
    def today(cls):
        return cls(2027, 1, 17)


class NumberedReportTests(unittest.TestCase):
    def test_new_month_requests_number_list_with_exact_period(self):
        request = report.build_request(ARGS, CREDS)
        self.assertEqual(request.full_url, report.NUMBER_LIST_ENDPOINT)
        self.assertEqual(json.loads(request.data), {'from': '2026-11-01', 'to': '2026-11-30'})
        result = report.project_response(ARGS, {'reports': [
            {'number': 'REPORT-1', 'from': '2026-11-01', 'to': '2026-11-15', 'untrusted': 'ignore'},
            {'number': 'REPORT-2', 'from': '2026-11-16', 'to': '2026-11-30'}]}, CREDS)
        self.assertEqual(result['status'], 'report_generation_required')
        self.assertEqual([r['number'] for r in result['reports']], ['REPORT-1', 'REPORT-2'])
        self.assertTrue(result['next_steps']['confirmation_required'])
        self.assertEqual(result['next_steps']['required_key_access'], 'catalog_operations')
        self.assertIsNone(result['observed_delivery_units'])
        self.assertFalse(result['complete'])
        self.assertNotIn('ignore', json.dumps(result))

    def test_legacy_month_is_preserved_until_shutdown_then_uses_list(self):
        args = {**ARGS, 'month': 10}
        with patch.object(report, 'date', BeforeShutdown):
            self.assertEqual(report.build_request(args, CREDS).full_url, report.ENDPOINT)
        with patch.object(report, 'date', AfterShutdown):
            request = report.build_request(args, CREDS)
            self.assertEqual(request.full_url, report.NUMBER_LIST_ENDPOINT)
            self.assertEqual(json.loads(request.data), {'from': '2026-10-01', 'to': '2026-10-31'})

    def test_empty_or_ambiguous_list_is_never_a_zero_sale(self):
        empty = report.project_response(ARGS, {'reports': []}, CREDS)
        self.assertEqual(empty['status'], 'no_numbered_reports_returned')
        self.assertIsNone(empty['observed_delivery_units'])
        repeated = report.project_response(ARGS, {'reports': [
            {'number': 'R', 'from': '2026-11-01', 'to': '2026-11-30'},
            {'number': 'R'}, {'number': None}]}, CREDS)
        self.assertEqual(repeated['issues'], ['duplicate_report_number', 'report_number_missing', 'report_period_missing'])
        self.assertFalse(repeated['complete'])

    def test_invalid_or_secret_reflecting_rows_are_rejected(self):
        for data in ({'reports': {}}, {'reports': [1]},
                     {'reports': [{'number': CREDS['api_key']}]},
                     {'header': {}, 'rows': []}):
            with self.subTest(data_type=type(data.get('reports')).__name__), self.assertRaises(ValueError):
                report.project_response(ARGS, data, CREDS)

    def test_portal_uses_the_number_list_without_creating_a_report(self):
        response = io.BytesIO(json.dumps({'reports': [{'number': 'R-1', 'from': '2026-11-01',
                                                     'to': '2026-11-30'}]}).encode())
        context = MagicMock()
        context.__enter__.return_value = response
        with patch('portal.urllib.request.build_opener') as opener, \
             patch('portal.market_cooldown.legacy_open', return_value=context) as send:
            value = portal._provider_read('ozon_realization_article_month', ARGS, CREDS)
        request = send.call_args.args[1]
        self.assertEqual(request.full_url, report.NUMBER_LIST_ENDPOINT)
        self.assertEqual(json.loads(request.data), {'from': '2026-11-01', 'to': '2026-11-30'})
        self.assertEqual(value['status'], 'report_generation_required')
        self.assertEqual(value['reports'][0]['number'], 'R-1')
        self.assertEqual(send.call_count, 1)

    def test_unit_economics_exposes_the_missing_report_instead_of_zero_sales(self):
        value = report.project_response(ARGS, {'reports': [
            {'number': 'R-1', 'from': '2026-11-01', 'to': '2026-11-30'}]}, CREDS)
        result = market_composites.accounting({'month': '2026-11'}, {'ozon': object()},
                                              {'ozon_offer_id': '0030'}, None,
                                              lambda *_: value)
        self.assertIsNone(result['items'][0]['sold_units'])
        self.assertIsNone(result['items'][0]['net_after_expenses']['amount'])
        self.assertEqual(result['sources']['ozon']['status'], 'report_generation_required')
        self.assertEqual(result['sources']['ozon']['reports'][0]['number'], 'R-1')

    def test_numbered_workflow_does_not_read_old_finance_cache(self):
        class Wire:
            creds, gate_dir, deadline = CREDS, '/synthetic', float('inf')
            namespace = None
            @contextmanager
            def progress(self, namespace, key):
                self.namespace = namespace
                yield ({'matched_rows': 999} if namespace == 'composite-finance-v2' else None), lambda *_: None
        wire = Wire()
        expected = report.project_response(ARGS, {'reports': []}, CREDS)
        with patch.object(portal, 'finance_request_preflight'), \
             patch.object(portal, '_finance_read_with_retry', return_value=expected):
            actual = expansion_gateway.regulated_ozon('ozon_realization_article_month', ARGS, wire)
        self.assertEqual(wire.namespace, 'composite-realization-numbered-v1')
        self.assertEqual(actual['status'], 'no_numbered_reports_returned')


if __name__ == '__main__':
    unittest.main()
