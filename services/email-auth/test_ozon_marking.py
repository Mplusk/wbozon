"""Read-only marking request and bounded response tests."""
import json
import unittest

import ozon_mcp


CREDS = {'client_id': '123', 'api_key': 'synthetic-private-key'}


class MarkingTests(unittest.TestCase):
    def test_request_and_response_preserve_sku_and_gtin(self):
        args = {'skus': ['9007199254740993'], 'limit': 2}
        request = ozon_mcp.build_request('ozon_product_marking', args, CREDS)
        self.assertEqual(request.full_url, 'https://api-seller.ozon.ru/v1/product/marking/info/list')
        self.assertEqual(json.loads(request.data), {'skus': ['9007199254740993'], 'limit': 2, 'cursor': ''})
        data = {'cursor': 'next', 'response': [{'sku': 9007199254740993, 'is_marking': True,
                'gtins': [{'gtin': '04601234567890', 'validation_status': 'VALID', 'private': 'ignored'}],
                'validation_statuses': ['GTIN_PENDING'], 'private': 'ignored'}]}
        result = ozon_mcp.project_response('ozon_product_marking', args, data, CREDS)
        self.assertEqual(result['items'][0]['sku'], '9007199254740993')
        self.assertEqual(result['items'][0]['gtins'][0]['gtin'], '04601234567890')
        self.assertEqual(result['next_cursor'], 'next')
        self.assertFalse(result['complete'])
        self.assertNotIn('private', json.dumps(result))

    def test_missing_and_repeated_pagination_is_not_complete(self):
        for args, data, issue in [({}, {'response': []}, 'cursor_missing'),
                                  ({'cursor': 'same'}, {'response': [], 'cursor': 'same'}, 'cursor_repeated'),
                                  ({}, {'cursor': ''}, 'response_items_omitted')]:
            result = ozon_mcp.project_response('ozon_product_marking', args, data, CREDS)
            self.assertIn(issue, result['issues'])
            self.assertFalse(result['complete'])

    def test_missing_requested_sku_is_explicit_only_for_complete_first_page(self):
        result = ozon_mcp.project_response('ozon_product_marking', {'skus': ['1', '2']},
                    {'response': [{'sku': 1}], 'cursor': ''}, CREDS)
        self.assertEqual(result['requested_skus_not_returned'], ['2'])
        self.assertFalse(result['complete'])
        later = ozon_mcp.project_response('ozon_product_marking', {'skus': ['1', '2'], 'cursor': 'next'},
                    {'response': [{'sku': 2}], 'cursor': ''}, CREDS)
        self.assertIsNone(later['requested_skus_not_returned'])

    def test_malformed_or_unexpected_provider_data_is_rejected(self):
        bad = [({'skus': ['1']}, {'response': [{'sku': 2}], 'cursor': ''}),
               ({}, {'response': {}, 'cursor': ''}),
               ({}, {'response': [{'sku': 1, 'is_marking': 'false'}], 'cursor': ''}),
               ({}, {'response': [{'sku': 1, 'gtins': {}}], 'cursor': ''}),
               ({}, {'response': [{'sku': 1}], 'cursor': CREDS['api_key']})]
        for args, data in bad:
            with self.subTest(data=data), self.assertRaises(ValueError):
                ozon_mcp.project_response('ozon_product_marking', args, data, CREDS)

    def test_invalid_input_cannot_select_an_endpoint(self):
        for args in ({'url': 'https://invalid'}, {'skus': []}, {'skus': ['1', 1]},
                     {'skus': [True]}, {'limit': 101}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                ozon_mcp.build_request('ozon_product_marking', args, CREDS)


if __name__ == '__main__':
    unittest.main()
