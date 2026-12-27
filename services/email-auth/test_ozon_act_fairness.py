import contextlib
import copy
from datetime import date
import os
from pathlib import Path
import subprocess
import time
import types
import unittest
from unittest.mock import patch

import seller_ozon_views
import seller_views


class IndependentAcceptanceProgress(unittest.TestCase):
    def setUp(self):
        self.state = {}
        self.calls = []
        self.first_failed = False
        self.always_fail = False
        self.second_limited = False
        self.second_error = None
        self.second_failed = False
        self.detail_timeout = False

    @contextlib.contextmanager
    def checkpoint(self, *_):
        def save(value, _ttl):
            self.state.clear()
            self.state.update(copy.deepcopy(value))
        yield copy.deepcopy(self.state), save

    def fetch(self, _group, operation, params):
        body = params['body']
        if operation == 'acceptance_summary':
            order = int(body['order_id'])
            self.calls.append(('summary', order))
            if order == 1 and not self.detail_timeout and (self.always_fail or not self.first_failed):
                self.first_failed = True
                raise seller_views.SourceIssue(source='/v1/supply-order/act/summary/get',
                                               status='provider_error', http_status=500)
            if order == 2 and self.second_limited:
                raise seller_views.SourceIssue(source='/v1/supply-order/act/summary/get',
                                               status='rate_limited', http_status=429, retry_after_seconds=30)
            if order == 2 and (self.second_error == 'permanent' or
                               self.second_error == 'transient' and not self.second_failed):
                self.second_failed = True
                raise seller_views.SourceIssue(source='/v1/supply-order/act/summary/get',
                                               status='provider_error', http_status=400 if self.second_error == 'permanent' else 500)
            return {'supplies_acts': [{'supply_id': order + 100}]}
        sid = int(body['supply_id'])
        self.calls.append(('detail', sid))
        if sid == 101 and self.detail_timeout and not self.first_failed:
            self.first_failed = True
            raise seller_views.SourceIssue(source='/v1/supply-order/act/product/get', status='provider_timeout')
        return {'supply_acts': [{'act_id': sid, 'items': [
            {'sku_info': {'sku': sid, 'offer_id': 'fixture-' + str(sid)},
             'declared_quantity': 1, 'fact_quantity': 1}]}]}

    def read(self, module=seller_ozon_views, arguments=None):
        r = seller_views.Reader.__new__(seller_views.Reader)
        r.name, r.args, r.market = 'ozon_supply_acts', arguments or {}, 'ozon'
        r.article, r.ids, r.products = None, set(), {}
        r.first, r.last = date(2026, 12, 1), date(2026, 12, 27)
        r.meta, r.issues, r.stamps = {}, [], []
        r.deadline = time.monotonic() + 30
        r.wire = types.SimpleNamespace(scope='fixture', progress=self.checkpoint)
        r.cached = lambda *_: {'order_ids': [1, 2, 3]}
        r.fetch = self.fetch
        return seller_views.render(r, module._acts)

    def test_other_orders_progress_and_confirmed_rows_are_not_read_twice(self):
        with patch('seller_ozon_views.time.time') as clock, patch('ozon_act_policy.random.random', return_value=0):
            clock.return_value = 1000
            partial = self.read()
            self.assertEqual(partial['status'], 'pending')
            self.assertEqual({row['sku'] for row in partial['items']}, {102, 103})
            self.assertEqual(partial['progress']['completed_orders'], 2)
            self.assertEqual(partial['unread_order_ids'], [1])
            clock.return_value = 1003
            result = self.read()
        self.assertTrue(result['complete'])
        self.assertEqual({row['sku'] for row in result['items']}, {101, 102, 103})
        self.assertEqual(self.calls.count(('summary', 2)), 1)
        self.assertEqual(self.calls.count(('summary', 3)), 1)
        self.assertEqual(self.calls.count(('detail', 102)), 1)
        self.assertEqual(self.calls.count(('detail', 103)), 1)

    def test_rate_limit_on_another_order_stops_further_prefetch(self):
        self.second_limited = True
        with patch('seller_ozon_views.time.time', return_value=1000), \
             patch('ozon_act_policy.random.random', return_value=0):
            partial = self.read()
        self.assertEqual(partial['status'], 'pending')
        self.assertNotIn(('summary', 3), self.calls)
        self.assertEqual(partial['source_issues'][-1]['http_status'], 429)
        self.assertGreaterEqual(partial['source_issues'][-1]['retry_after_seconds'], 30)

    def test_detail_timeout_keeps_summary_and_other_confirmed_orders(self):
        self.detail_timeout = True
        with patch('seller_ozon_views.time.time') as clock, patch('ozon_act_policy.random.random', return_value=0):
            clock.return_value = 1000
            partial = self.read()
            self.assertEqual({row['sku'] for row in partial['items']}, {102, 103})
            clock.return_value = 1003
            result = self.read()
        self.assertTrue(result['complete'])
        self.assertEqual(self.calls.count(('summary', 1)), 1)
        self.assertEqual(self.calls.count(('detail', 101)), 2)

    def test_deferred_order_is_not_retried_before_its_backoff(self):
        self.second_error = 'transient'
        with patch('seller_ozon_views.time.time') as clock, patch('ozon_act_policy.random.random', return_value=0):
            clock.return_value = 1000
            first = self.read()
            self.assertEqual({row['sku'] for row in first['items']}, {103})
            self.state['prefetch_attempts']['2']['retry_at'] = 1100
            clock.return_value = 1003
            waiting = self.read()
            self.assertEqual(waiting['status'], 'pending')
            self.assertEqual(self.calls.count(('summary', 2)), 1)
            clock.return_value = 1101
            result = self.read()
        self.assertTrue(result['complete'])
        self.assertEqual({row['sku'] for row in result['items']}, {101, 102, 103})
        self.assertEqual(self.calls.count(('summary', 2)), 2)

    def test_permanent_prefetch_error_is_reported_without_repeating_it(self):
        self.second_error = 'permanent'
        with patch('seller_ozon_views.time.time') as clock, patch('ozon_act_policy.random.random', return_value=0):
            clock.return_value = 1000
            self.read()
            clock.return_value = 1003
            result = self.read()
        self.assertFalse(result['complete'])
        self.assertEqual(self.calls.count(('summary', 2)), 1)
        self.assertEqual({row['sku'] for row in result['items']}, {101, 103})
        self.assertTrue(any(issue.get('http_status') == 400 for issue in result['source_issues']))

    def test_repeated_failure_pauses_after_other_orders_and_can_resume(self):
        self.always_fail = True
        with patch('seller_ozon_views.time.time') as clock, patch('ozon_act_policy.random.random', return_value=0):
            for attempt in range(8):
                clock.return_value = 1000 + attempt * 1000
                result = self.read()
            self.assertEqual(result['job_state'], 'paused')
            self.assertEqual({row['sku'] for row in result['items']}, {102, 103})
            self.assertEqual(self.calls.count(('summary', 1)), 8)
            self.assertEqual(self.read()['job_state'], 'paused')
            self.assertEqual(self.calls.count(('summary', 1)), 8)
            self.always_fail = False
            resumed = self.read(arguments={'resume': True})
        self.assertTrue(resumed['complete'])
        self.assertEqual({row['sku'] for row in resumed['items']}, {101, 102, 103})

    def test_previous_release_can_resume_the_checkpoint(self):
        root = Path(os.environ.get('GITHUB_WORKSPACE') or Path(__file__).resolve().parents[2])
        if not (root / '.git').exists():
            self.skipTest('Previous Git release is unavailable in this standalone bundle')
        source = subprocess.check_output(['git', '-C', str(root), 'show',
            '23050e4fba70b94f6b53984f8bcb4394319d514d:services/email-auth/seller_ozon_views.py'])
        previous = types.ModuleType('previous_seller_ozon_views')
        exec(compile(source, '<previous-release>', 'exec'), previous.__dict__)
        with patch('seller_ozon_views.time.time') as clock, patch('ozon_act_policy.random.random', return_value=0):
            clock.return_value = 1000
            partial = self.read()
            self.assertEqual(len(partial['items']), 2)
            clock.return_value = 1003
            restored = self.read(previous)
        self.assertTrue(restored['complete'])
        self.assertEqual({row['sku'] for row in restored['items']}, {101, 102, 103})
        self.assertEqual(len(restored['items']), 3)


if __name__ == '__main__':
    unittest.main()
