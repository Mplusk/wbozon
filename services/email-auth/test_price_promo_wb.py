import unittest

import price_promo_wb as wb
import market_catalog


def response(data):
    return {'error': False, 'data': data}


class PreviewTests(unittest.TestCase):
    def read(self, promotion_type='regular', in_action=False):
        def call(operation, args):
            if operation == 'wb_get_api_calendar_promotions_details':
                return response({'promotions': [{'id': 42, 'type': promotion_type,
                    'startDateTime': '2026-12-06T00:00:00Z', 'endDateTime': '2026-12-13T23:59:59Z'}]})
            if operation == 'wb_get_api_calendar_promotions_nomenclatures':
                return response({'nomenclatures': [{'id': 123, 'inAction': in_action, 'currencyCode': 'RUB',
                                                    'price': 500, 'discount': 0, 'planPrice': 400, 'planDiscount': 20}]})
            if operation == 'wb_prices_list':
                return response({'listGoods': [{'nmID': 123, 'currencyIsoCode4217': 'RUB',
                                                'editableSizePrice': False, 'discount': 0, 'sizes': [{'price': 500}]}]})
            raise AssertionError('Unexpected operation')
        return call

    def test_price_preview_does_not_send_write(self):
        result = wb.preview_price_change(nm_id=123, price=550, read=self.read())
        self.assertEqual(result['input'], {'body': {'data': [{'nmID': 123, 'price': 550}]}})
        self.assertTrue(result['confirmation_required'])
        market_catalog.validate('market_api_propose', {'operation_id': result['operation_id'],
            'input': result['input'], 'request_id': 'synthetic-request-001'})

    def test_regular_promotion_uses_both_provider_reads(self):
        result = wb.preview_promotion_add(promotion_id=42, nm_id=123, upload_now=True, read=self.read())
        self.assertEqual(result['input']['body']['data']['nomenclatures'], [123])
        market_catalog.validate('market_api_propose', {'operation_id': result['operation_id'],
            'input': result['input'], 'request_id': 'synthetic-request-001'})
        for kind in ('auto', None, 'unknown'):
            with self.assertRaises(ValueError):
                wb.preview_promotion_add(promotion_id=42, nm_id=123, upload_now=True, read=self.read(kind))
        with self.assertRaises(ValueError):
            wb.preview_promotion_add(promotion_id=42, nm_id=123, upload_now=True, read=self.read(in_action=True))

    def test_server_adapter_uses_explicit_actions(self):
        preview = wb.verified_preview(self.read(), action='add_promotion', nm_id=123,
                                      promotion_id=42, upload_now=False)
        self.assertEqual(preview['observations']['plan_price'], 400)
        with self.assertRaises(ValueError):
            wb.verified_preview(self.read(), action='set_price', nm_id=123, price=500, promotion_id=42)


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.args = dict(nm_id=123, upload_id=10, price=500, discount=30,
            task=response({'uploadID': 10, 'status': 3, 'overAllGoodsNumber': 1}),
            details=response({'uploadID': 10, 'historyGoods': [{'nmID': 123, 'status': 2}]}),
            current=response({'listGoods': [{'nmID': 123, 'currencyIsoCode4217': 'RUB', 'discount': 30,
                                             'sizes': [{'price': 500}, {'price': 500}]}]}),
            quarantine=response({'quarantineGoods': []}), details_complete=True,
            current_sizes_complete=True, quarantine_complete=True)

    def test_applied_requires_success_and_matching_current_values(self):
        self.assertEqual(wb.reconcile_price_item(**self.args)['status'], 'applied')
        self.args['current']['data']['listGoods'][0]['sizes'][1]['price'] = 499
        self.assertEqual(wb.reconcile_price_item(**self.args)['status'], 'unknown')

    def test_pending_missing_pages_quarantine_and_provider_error(self):
        for field in ('details_complete', 'current_sizes_complete', 'quarantine_complete'):
            values = dict(self.args, **{field: False})
            self.assertEqual(wb.reconcile_price_item(**values)['status'], 'unknown')
        self.args['quarantine']['data']['quarantineGoods'].append({'nmID': 123})
        self.assertEqual(wb.reconcile_price_item(**self.args)['status'], 'unknown')
        self.args['quarantine']['data']['quarantineGoods'].clear()
        self.args['task']['data']['status'] = 5
        self.args['details']['data']['historyGoods'][0]['status'] = 3
        self.assertEqual(wb.reconcile_price_item(**self.args)['status'], 'failed')

    def test_no_upload_identity_never_confirms_causality(self):
        self.args['task']['data']['uploadID'] = 11
        self.assertEqual(wb.reconcile_price_item(**self.args)['status'], 'unknown')

    def test_conflicting_task_status_and_item_counts_are_unknown(self):
        self.args['task']['data']['status'] = 6
        self.assertEqual(wb.reconcile_price_item(**self.args)['status'], 'unknown')
        self.args['task']['data']['status'] = 3
        self.args['task']['data']['overAllGoodsNumber'] = 0
        self.assertEqual(wb.reconcile_price_item(**self.args)['status'], 'unknown')

    def test_server_reader_checks_all_sources_and_terminal_pages(self):
        calls = []
        def read(operation, inputs):
            calls.append(operation)
            query = inputs['query']
            if operation == 'wb_prices_history_tasks': return self.args['task']
            if operation == 'wb_prices_list':
                result = self.args['current']
                result['data']['listGoods'][0]['editableSizePrice'] = False
                return result
            if operation == 'wb_get_api_history_goods_task':
                return response({'uploadID': 10, 'historyGoods': [] if query['offset'] else [{'nmID': 123, 'status': 2}]})
            if operation == 'wb_get_api_quarantine_goods': return response({'quarantineGoods': []})
            raise AssertionError('Unexpected operation')
        result = wb.verify_price_upload(nm_id=123, upload_id=10, price=500, discount=30, read=read)
        self.assertEqual(result['status'], 'applied')
        self.assertEqual(calls.count('wb_get_api_history_goods_task'), 2)
        self.assertFalse(any('upload' in call for call in calls))

    def test_server_reader_handles_throttling_without_retry_or_false_success(self):
        def read(operation, inputs):
            if operation == 'wb_prices_history_tasks': return self.args['task']
            raise TimeoutError('no provider data')
        result = wb.verify_price_upload(nm_id=123, upload_id=10, price=500, read=read)
        self.assertEqual(result['status'], 'unknown')

        class Limited(Exception):
            code = 429
            retry_after_seconds = 17

        def limited(operation, inputs):
            raise Limited()
        result = wb.verify_price_upload(nm_id=123, upload_id=10, price=500, read=limited)
        self.assertEqual(result['status'], 'pending')
        self.assertEqual(result['http_status'], 429)
        self.assertEqual(result['retry_after_seconds'], 17)

    def test_repeated_pages_cannot_confirm_success(self):
        def read(operation, inputs):
            if operation == 'wb_prices_history_tasks': return self.args['task']
            if operation == 'wb_get_api_history_goods_task': return self.args['details']
            raise AssertionError('Unexpected operation')
        result = wb.verify_price_upload(nm_id=123, upload_id=10, price=500, read=read)
        self.assertEqual(result['status'], 'unknown')

    def test_server_reader_promotion_checks_membership_and_item_status(self):
        def read(operation, inputs):
            query = inputs['query']
            if operation == 'wb_prices_history_tasks': return self.args['task']
            if operation == 'wb_get_api_history_goods_task':
                return response({'uploadID': 10, 'historyGoods': [] if query['offset'] else [{'nmID': 123, 'status': 2}]})
            if operation == 'wb_get_api_calendar_promotions_nomenclatures':
                return response({'nomenclatures': [] if query['offset'] else [{'id': 123, 'inAction': True}]})
            raise AssertionError('Unexpected operation')
        result = wb.verify_promotion_upload(promotion_id=42, nm_id=123, upload_id=10, read=read)
        self.assertEqual(result['status'], 'applied')
        self.assertFalse(result['price_application_confirmed'])
        result = wb.check_application(read, action='add_promotion', promotion_id=42, nm_id=123, upload_id=10)
        self.assertEqual(result['status'], 'matches_current')
        self.assertFalse(result['causality_confirmed'])


if __name__ == '__main__':
    unittest.main()
