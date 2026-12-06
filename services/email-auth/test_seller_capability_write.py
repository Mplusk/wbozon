import contextlib
import unittest
from unittest.mock import patch

import seller_reports


class Vault:
    def read(self, provider):
        return {'client_id': '1', 'api_key': 'synthetic'} if provider == 'ozon' else None


class Wire:
    def __init__(self, *args):
        pass

    def progress_snapshot(self, *args):
        return None

    @contextlib.contextmanager
    def progress(self, *args):
        yield None, lambda *args: None


class SellerCapabilityWriteTests(unittest.TestCase):
    def test_roles_recognize_business_mutations_but_not_report_generation(self):
        def read(_operation, _args, _creds):
            return {'http_status': 200, 'data': {'roles': [
                {'name': 'synthetic', 'methods': [
                    '/v1/product/import/prices',
                    '/v1/actions/products/update',
                    '/v1/report/finance/realization/number/create',
                ]}]}}

        with patch('market_transport.Wire', Wire):
            result = seller_reports.capabilities(Vault(), '/synthetic', True, read)['ozon_roles']
        self.assertEqual(result['confirmed_write_method_count'], 2)
        self.assertEqual(result['credential_write_access'], 'confirmed')

    def test_read_only_roles_do_not_report_write_access(self):
        def read(_operation, _args, _creds):
            return {'http_status': 200, 'data': {'roles': [
                {'name': 'synthetic', 'methods': ['/v3/product/list']}]}}

        with patch('market_transport.Wire', Wire):
            result = seller_reports.capabilities(Vault(), '/synthetic', True, read)['ozon_roles']
        self.assertEqual(result['confirmed_write_method_count'], 0)
        self.assertEqual(result['credential_write_access'], 'not_observed')


if __name__ == '__main__':
    unittest.main()
