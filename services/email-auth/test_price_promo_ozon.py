import unittest

import price_promo_ozon as preview


class OzonPricePromotionPreviewTests(unittest.TestCase):
    def test_empty_repeated_cursor_only_terminates_with_stable_complete_total(self):
        rows = [
            {'products': [{'id': 41}, {'id': 42}], 'last_id': 'next', 'total': 2},
            {'products': [], 'last_id': 'next', 'total': 2},
        ]
        def reader(pages):
            iterator = iter(pages)
            return lambda *_: {'http_status': 200, 'data': next(iterator)}
        found = preview._find_product(reader(rows), 'fixture', 7, 41)
        self.assertEqual(found['id'], 41)
        self.assertIsNone(preview._find_product(reader(rows), 'fixture', 7, 99, allow_missing=True))
        cases = (
            [rows[0], {'products': [], 'last_id': 'next'}],
            [rows[0], {'products': [], 'last_id': 'next', 'total': 3}],
            [{'products': [{'id': 41}], 'last_id': 'next', 'total': 2}, rows[1]],
            [rows[0], {'products': [{'id': 43}], 'last_id': 'next', 'total': 2}],
            [{'products': [{'id': 41}, {'id': 41}], 'last_id': 'next', 'total': 2}, rows[1]],
            [{'products': [{'id': 41}, {'id': None}], 'last_id': 'next', 'total': 2}, rows[1]],
            [{'products': [{'id': 41}, {'id': 42}], 'last_id': 'next'}, rows[1]],
        )
        for pages in cases:
            with self.subTest(pages=pages), self.assertRaises(ValueError):
                preview._find_product(reader(pages), 'fixture', 7, 41)

    def test_verified_add_reads_price_action_and_candidate(self):
        calls = []
        def read(operation, inputs):
            calls.append((operation, inputs))
            data = {
                'ozon_prices_get': {'items': [{'product_id': 41, 'price': {
                    'price': 120, 'min_price': 80, 'currency_code': 'RUB'}}]},
                'ozon_get_available_promotions': {'result': [{'id': 7, 'is_voucher_action': False}]},
                'ozon_actions_candidates_v2': {'products': [{'id': 41, 'max_action_price': {
                    'amount': '100', 'currency': 'RUB'}}], 'last_id': ''},
            }
            return {'http_status': 200, 'data': data[operation]}
        result = preview.verified_preview(read, action='add', product_id='41', action_id='7',
                                          price='90', currency='RUB')
        self.assertTrue(result['provider_state_verified_at_preview'])
        self.assertFalse(result['impact_complete'])
        self.assertEqual(result['observations']['current_seller_price'], 120)
        self.assertEqual([x[0] for x in calls], ['ozon_prices_get', 'ozon_get_available_promotions',
                                                 'ozon_actions_candidates_v2'])
        self.assertEqual(result['input']['body']['products'][0]['product_id'], 41)

    def test_verified_preview_refuses_unavailable_or_mismatched_facts(self):
        with self.assertRaises(ValueError):
            preview.verified_preview(lambda *_: {'http_status': 403}, action='set_seller_price',
                                     product_id='41', price='90', currency='RUB')
        def wrong_product(operation, inputs):
            return {'http_status': 200, 'data': {'items': [{'product_id': 42,
                'price': {'price': 100, 'currency_code': 'RUB'}}]}}
        with self.assertRaises(ValueError):
            preview.verified_preview(wrong_product, action='set_seller_price',
                                     product_id='41', price='90', currency='RUB')

    def test_verified_remove_unknown_type_and_repeated_cursor_fail_closed(self):
        def read(operation, inputs):
            data = {
                'ozon_prices_get': {'items': [{'product_id': 41, 'price': {'price': 120, 'currency_code': 'RUB'}}]},
                'ozon_get_available_promotions': {'result': [{'id': 7, 'is_voucher_action': False}]},
                'ozon_actions_candidates_v2': {'products': [], 'last_id': 'same'},
            }
            return {'http_status': 200, 'data': data[operation]}
        with self.assertRaises(ValueError):
            preview.verified_preview(read, action='remove', product_id='41', action_id='7')
        with self.assertRaises(ValueError):
            preview.verified_preview(read, action='add', product_id='41', action_id='7', price='90', currency='RUB')

    def test_verified_voucher_removal_requires_complete_participant_page(self):
        def read(operation, inputs):
            data = {
                'ozon_prices_get': {'items': [{'product_id': 41, 'price': {'price': 120, 'currency_code': 'RUB'}}]},
                'ozon_get_available_promotions': {'result': [{'id': 7, 'is_voucher_action': True}]},
                'ozon_actions_products_v2': {'products': [{'id': 41}], 'last_id': ''},
            }
            return {'http_status': 200, 'data': data[operation]}
        result = preview.verified_preview(read, action='remove', product_id='41', action_id='7')
        self.assertEqual(result['operation_id'], 'ozon_actions_products_deactivate_v2')
        with self.assertRaises(ValueError):
            preview.verified_preview(read, action='remove', product_id='41', action_id='7', price='1')

    def test_verified_candidate_missing_cursor_and_duplicate_are_rejected(self):
        def missing_cursor(operation, inputs):
            if operation == 'ozon_prices_get':
                data = {'items': [{'product_id': 41, 'price': {'price': 120, 'currency_code': 'RUB'}}]}
            elif operation == 'ozon_get_available_promotions':
                data = {'result': [{'id': 7, 'is_voucher_action': False}]}
            else:
                data = {'products': [{'id': 41, 'max_action_price': {'amount': '100', 'currency': 'RUB'}}]}
            return {'http_status': 200, 'data': data}
        with self.assertRaises(ValueError):
            preview.verified_preview(missing_cursor, action='add', product_id='41', action_id='7', price='90', currency='RUB')

        def duplicate(operation, inputs):
            if operation != 'ozon_actions_candidates_v2':
                return missing_cursor(operation, inputs)
            cursor = inputs['body'].get('last_id', '')
            return {'http_status': 200, 'data': {'products': [{'id': 41,
                'max_action_price': {'amount': '100', 'currency': 'RUB'}}], 'last_id': 'next' if not cursor else ''}}
        with self.assertRaises(ValueError):
            preview.verified_preview(duplicate, action='add', product_id='41', action_id='7', price='90', currency='RUB')

    def test_seller_price_exact_payload_and_no_hidden_fields(self):
        result = preview.preview_price_change(product_id='12345', price='251.29', currency='RUB')
        self.assertEqual(result['operation_id'], 'ozon_prices_update')
        self.assertEqual(result['input'], {'body': {'prices': [
            {'product_id': 12345, 'price': '251.29', 'currency_code': 'RUB'}]}})
        self.assertTrue(result['preview_only'])
        self.assertTrue(result['confirmation_required'])
        self.assertTrue(result['requires_fresh_provider_check_before_approval'])
        self.assertFalse(result['impact_complete'])

    def test_add_and_remove_elastic_promotion_compare_observed_threshold(self):
        add = preview.preview_promotion_change(action='add', action_id='7', product_id='41',
            promotion_type='elastic_boosting', price='100.00', currency='RUB', max_action_price='100')
        self.assertEqual(add['operation_id'], 'ozon_actions_products_update')
        self.assertEqual(add['input']['body']['products'], [{'product_id': 41,
            'action_price': {'amount': '100.00', 'currency': 'RUB'}}])
        self.assertFalse(add['impact_complete'])
        removed = preview.preview_promotion_change(action='remove', action_id=7, product_id=41,
            promotion_type='stock_discount', price='101', currency='RUB', max_action_price='100')
        self.assertEqual(removed['action'], 'remove_from_promotion')
        self.assertEqual(removed['operation_id'], 'ozon_actions_products_update')
        for action, price in (('add', '100.01'), ('remove', '100.00')):
            with self.subTest(action=action), self.assertRaises(ValueError):
                preview.preview_promotion_change(action=action, action_id=7, product_id=41,
                    promotion_type='elastic_boosting', price=price, currency='RUB', max_action_price='100')

    def test_remove_promo_code_uses_deactivate_and_no_threshold_write(self):
        result = preview.preview_promotion_change(action='remove', action_id=7, product_id=41,
                                                   promotion_type='promo_code')
        self.assertEqual(result['operation_id'], 'ozon_actions_products_deactivate_v2')
        self.assertEqual(result['input'], {'body': {'action_id': 7, 'product_ids': ['41']}})
        with self.assertRaises(ValueError):
            preview.preview_promotion_change(action='remove', action_id=7, product_id=41,
                promotion_type='promo_code', price='100', currency='RUB', max_action_price='100')
        with self.assertRaises(ValueError):
            preview.preview_promotion_change(action='remove', action_id=7, product_id=41,
                promotion_type='other', price='101', currency='RUB', max_action_price='100')

    def test_reject_unsafe_identifiers_and_prices(self):
        for identifier in (True, 0, -1, 9007199254740992, '01', '1e3', '', None):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                preview.preview_price_change(product_id=identifier, price='1', currency='RUB')
        for amount in (True, 2.5, '0', '-1', '1e2', '1.001', 'NaN', ' 10 ', None):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                preview.preview_price_change(product_id=1, price=amount, currency='RUB')
        with self.assertRaises(ValueError):
            preview.preview_price_change(product_id=1, price='1', currency='USD')
        with self.assertRaises(ValueError):
            preview.preview_promotion_change(action='add', action_id=1, product_id=1,
                promotion_type='other', price='1', currency='RUB')


if __name__ == '__main__':
    unittest.main()
