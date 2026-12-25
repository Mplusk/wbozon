import unittest
from datetime import datetime, timedelta, timezone

import price_promo_ozon as preview


class OzonPricePromotionPreviewTests(unittest.TestCase):
    def test_scheduled_promotion_requires_checked_date_candidate_and_price(self):
        date=(datetime.now(timezone.utc)+timedelta(days=2)).replace(microsecond=0).isoformat().replace('+00:00','Z')
        scheduled=[]
        def read(operation,inputs):
            data={
                'ozon_product_info_list':{'items':[{'id':41,'offer_id':'300221','name':'Lamp','sku':55,
                    'sources':[{'sku':55,'source':'fbo'}]}]},
                'ozon_prices_get':{'items':[{'product_id':41,'price':{'price':120,'currency_code':'RUB'}}]},
                'ozon_get_available_promotions':{'result':[{'id':7,'auto_add_dates':[date]}]},
                'ozon_post_v2_actions_auto_add_products_candidates':{'products':[{'id':41}], 'total':1},
                'ozon_actions_candidates_v2':{'products':[{'id':41,'max_action_price':
                    {'amount':'100','currency':'RUB'}}],'last_id':'','total':1},
                'ozon_post_v2_actions_auto_add_products_list':{'products':scheduled,'total':len(scheduled)}}
            return {'http_status':200,'data':data[operation]}
        args={'action':'schedule_auto_add','product_id':'41','action_id':'7','auto_add_date':date,
              'price':'90','currency':'RUB','require_identity':True,'allow_auto_schedule':True}
        result=preview.verified_preview(read,**args)
        self.assertEqual(result['operation_id'],'ozon_post_v2_actions_auto_add_products_update')
        self.assertEqual(result['input']['body']['products'][0]['id'],41)
        self.assertEqual(preview.check_application(read,**{k:v for k,v in args.items() if k not in
                         ('require_identity','allow_auto_schedule')})['status'],'pending')
        scheduled.append({'product_id':41,'action_price_to_auto_add':{'amount':'90','currency':'RUB'}})
        self.assertEqual(preview.check_application(read,**{k:v for k,v in args.items() if k not in
                         ('require_identity','allow_auto_schedule')})['status'],'matches_current')
        removed=preview.verified_preview(read,action='schedule_auto_remove',product_id='41',action_id='7',
                   auto_add_date=date,require_identity=True,allow_auto_schedule=True)
        self.assertEqual(removed['operation_id'],'ozon_post_v2_actions_auto_add_products_delete')
        for wrong in (dict(args,price='101'),dict(args,allow_auto_schedule=False),
                      dict(args,auto_add_date='2020-01-01T00:00:00Z')):
            with self.assertRaises(ValueError):
                preview.verified_preview(read,**wrong)

    def test_timer_preview_and_readback_require_explicit_scope(self):
        expiry='2026-12-30T10:00:00Z'
        def read(operation, inputs):
            data = {
                'ozon_product_info_list': {'items':[{'id':41,'offer_id':'300221','name':'Lamp','sku':55,
                    'sources':[{'sku':55,'source':'fbo'}]}]},
                'ozon_prices_get': {'items':[{'product_id':41,'price':{'price':2400,'currency_code':'RUB'}}]},
                'ozon_post_v1_product_action_timer_status': {'statuses':[{'product_id':41,
                    'min_price_for_auto_actions_enabled':True,'expired_at':expiry}]}}
            return {'http_status':200,'data':data[operation]}
        with self.assertRaises(ValueError):
            preview.verified_preview(read,action='extend_min_price_timer',product_id='41')
        proposal=preview.verified_preview(read,action='extend_min_price_timer',product_id='41',
                                          require_identity=True,allow_timer=True)
        self.assertEqual(proposal['operation_id'],'ozon_update_price_relevance_timer')
        self.assertEqual(proposal['input']['body'],{'product_ids':['41']})
        before=proposal['observations']['timer_before']
        self.assertEqual(preview.check_application(read,action='extend_min_price_timer',
                         product_id='41',timer_before=before)['status'],'pending')
        expiry='2027-01-29T10:00:00Z'
        after=preview.check_application(read,action='extend_min_price_timer',product_id='41',timer_before=before)
        self.assertEqual(after['status'],'matches_current')
        self.assertFalse(after['causality_confirmed'])

    def test_remove_elastic_uses_checked_threshold_not_promo_code_deactivate(self):
        def read(operation, inputs):
            data = {
                'ozon_prices_get': {'items':[{'product_id':41,'price':{'price':120,'currency_code':'RUB'}}]},
                'ozon_get_available_promotions': {'result':[{'id':7,'is_voucher_action':False,
                                                              'action_type':'ELASTIC_BOOSTING'}]},
                'ozon_actions_products_v2': {'products':[{'id':41,'max_action_price':{'amount':'100','currency':'RUB'}}],
                                               'last_id':'','total':1}}
            return {'http_status':200,'data':data[operation]}
        result=preview.verified_preview(read,action='remove',product_id='41',action_id='7',price='101',
                                         currency='RUB',allow_threshold_removal=True)
        self.assertEqual(result['operation_id'],'ozon_actions_products_update')
        self.assertEqual(result['input']['body']['products'][0]['action_price']['amount'],'101')
        self.assertFalse(result['impact_complete'])
        self.assertEqual(result['profit_model']['status'],'unknown')
        with self.assertRaises(ValueError):
            preview.verified_preview(read,action='remove',product_id='41',action_id='7',price='99',
                                     currency='RUB',allow_threshold_removal=True)
        with self.assertRaises(ValueError):
            preview.verified_preview(read,action='remove',product_id='41',action_id='7',price='101',currency='RUB')

    def test_separate_price_scope_checks_all_product_identifiers(self):
        def read(operation, inputs):
            data = {
                'ozon_product_info_list': {'items':[{'id':41,'offer_id':'300221','name':'Лампа','sku':55,
                    'sources':[{'sku':55,'source':'fbo'}]}]},
                'ozon_prices_get': {'items':[{'product_id':41,'price':{'price':2400,'currency_code':'RUB'}}]}}
            return {'http_status':200,'data':data[operation]}
        result=preview.verified_preview(read,action='set_seller_price',product_id='41',
                                        price='2990',currency='RUB',require_identity=True)
        self.assertEqual(result['targets'],[{'product_id':'41','offer_id':'300221','sku_candidates':['55']}])
        self.assertEqual(result['observations']['current_seller_price'],2400)
        self.assertEqual(result['profit_model']['status'],'unknown')
        self.assertFalse(result['automatic_change'])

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
