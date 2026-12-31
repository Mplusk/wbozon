"""Synthetic raw provider payload validation; never performs network requests."""
import json
import unittest
from unittest.mock import patch
import test_portal
from portal import _provider_read as provider_read, decode_provider_payload

class ProviderPayloadTests(unittest.TestCase):
    def read(self,payload,operation='ozon_products'):
        raw=payload if isinstance(payload,bytes) else json.dumps(payload).encode()
        creds={'client_id':'123','api_key':'synthetic-secret'}
        with patch('portal.urllib.request.build_opener') as build:
            build.return_value.open.return_value.__enter__.return_value.read.return_value=raw
            args={'limit':1,'include_identity':False} if operation=='ozon_products' else {'limit':1}
            return provider_read(operation,args,creds)
    def test_nonstandard_json_numbers_and_overflow_rejected(self):
        for value in (b'NaN',b'Infinity',b'-Infinity',b'1e9999',b'-1e9999'):
            for operation in ('ozon_products',):
                raw=b'{"result":{"items":[{"product_id":'+value+b'}]}}'
                with self.subTest(value=value,operation=operation),self.assertRaises(ValueError):self.read(raw,operation)
    def test_all_response_must_be_valid_json_even_unused_metadata(self):
        with self.assertRaises(ValueError):
            self.read(b'{"data":{"listGoods":[]},"metadata":NaN}')
    def test_object_shape_and_normal_json_scalars(self):
        for raw in (b'null',b'[]',b'1',b'"text"',b'true'):
            with self.assertRaises(ValueError):decode_provider_payload(raw)
        self.assertEqual(decode_provider_payload(b'{"x":1.25,"y":1e2,"z":null}'),{'x':1.25,'y':100.0,'z':None})
    def test_ozon_valid_payload_unchanged(self):
        result=self.read({'result':{'items':[{'product_id':456,'offer_id':'article','archived':False}]}},'ozon_products')
        self.assertEqual(result['items'][0],{'product_id':456,'offer_id':'article','archived':False})

    def test_ozon_rejects_duplicate_json_keys_at_any_depth(self):
        payloads = (
            b'{"result":{"items":[{"product_id":1,"offer_id":"A","offer_id":"B"}]}}',
            b'{"result":{"items":[{"product_id":1,"sku":1,"sku":2}]}}',
            b'{"result":{"items":[],"metadata":{"k":1,"k":2}}}',
        )
        for raw in payloads:
            with self.subTest(payload=raw), self.assertRaisesRegex(ValueError, 'Duplicate provider JSON key'):
                self.read(raw, 'ozon_products')
        self.assertEqual(decode_provider_payload(b'{"k":1,"k":2}'), {'k':2})

    def test_ozon_raw_large_sku_and_client_id_collision_are_preserved(self):
        raw = (b'{"result":{"items":[{"product_id":123,"offer_id":"ABC123",'
               b'"sku":9007199254740993}],"last_id":"p123end"}}')
        result = self.read(raw, 'ozon_products')
        self.assertEqual(result['items'][0]['offer_id'], 'ABC123')
        self.assertEqual(result['items'][0]['sku'], '9007199254740993')
        self.assertEqual(result['last_id'], 'p123end')

    def test_order_analytics_preserves_original_json_decimal_precision(self):
        raw=(b'{"result":{"data":['
             b'{"dimensions":[{"id":"2026-11-09"}],"metrics":[1234567890.123456789,2]},'
             b'{"dimensions":[{"id":"2026-11-10"}],"metrics":[0.000000001,1]}]}}')
        with patch('portal.urllib.request.build_opener') as build:
            build.return_value.open.return_value.__enter__.return_value.read.return_value=raw
            result=provider_read('ozon_orders_analytics',{'date_from':'2026-11-09','date_to':'2026-11-10'},
                {'client_id':'123','api_key':'synthetic-secret'})
        self.assertEqual(result['ordered_amount'],'1234567890.123456790')
        self.assertIsNone(result['currency'])
        json.dumps(result,allow_nan=False)

    def test_order_analytics_rejects_extreme_decimal_json(self):
        for value in (b'NaN',b'1e9999',b'1e-9999',b'0.'+b'1'*81):
            with self.subTest(value=value),self.assertRaises(ValueError):
                decode_provider_payload(b'{"value":'+value+b'}',preserve_decimal=True)

class ProviderPayloadIntegrationTests(unittest.TestCase):
    setUp=test_portal.Tests.setUp
    tearDown=test_portal.Tests.tearDown
    request=test_portal.Tests.request
    save=test_portal.Tests.save
    def test_error_flag_is_failed_check_not_success(self):
        self.save();self.app.gateway=provider_read
        with patch('portal.urllib.request.build_opener') as build:
            build.return_value.open.return_value.__enter__.return_value.read.return_value=b'{"error":true,"errorText":"SECRET-MESSAGE","data":{"listGoods":[]}}'
            result=self.request('/settings/check','POST',{'provider':'ozon','csrf':self.csrf})
            self.assertTrue(result['status'].startswith('303'))
        self.assertEqual(self.vault.check_status('ozon')[0],'failed')
        self.assertNotIn('SECRET-MESSAGE',self.request()['body'])
    def test_preview_and_bearer_never_echo_error_or_nonfinite_number(self):
        self.save();self.app.gateway=provider_read
        for raw in (b'{"error":true,"errorText":"SECRET-MESSAGE","data":{"listGoods":[]}}',b'{"data":{"listGoods":[{"sizes":[{"price":Infinity}]}]}}'):
            with patch('portal.urllib.request.build_opener') as build:
                build.return_value.open.return_value.__enter__.return_value.read.return_value=raw
                result=self.request('/settings/preview','POST',{'provider':'ozon','csrf':self.csrf})
                self.assertTrue(result['status'].startswith('502'))
                self.assertNotIn('SECRET-MESSAGE',result['body']);self.assertNotIn('Infinity',result['body'])
                result=self.request('/api/read','POST',{'operation':'ozon_products','arguments':{'limit':1}},auth=self.token)
                self.assertTrue(result['status'].startswith('502'))
                self.assertEqual(json.loads(result['body']),{'error':'provider_response_invalid'})
            self.now+=61
