"""Offline tests of the test-only inspection boundary; no services started."""
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


class Atomic:
    def read(self, provider):
        return {'updated_at': 1, 'ids': ['gpt-demo-alpha']} if provider == 'openai' else None
    def attempt(self, provider):
        return {'attempted_at': 1, 'outcome': 'refreshed'} if provider == 'openai' else None


class Portal:
    def __init__(self):
        self.catalog_atomic = Atomic()
        self.model_catalog = object()
        self.login = object()
    def __call__(self, _environ, start):
        start('204 No Content', [])
        return [b'']


class WrapperTests(unittest.TestCase):
    def setUp(self):
        self.marker_checks = []
        seed = types.ModuleType('synthetic_portal_seed')
        seed.verify_existing = lambda: self.marker_checks.append(True)
        seed.seed_session = lambda _login: None
        portal = types.ModuleType('portal')
        portal.create_portal = lambda: Portal()
        path = Path(__file__).with_name('synthetic_portal_wsgi.py')
        spec = importlib.util.spec_from_file_location('test_synthetic_wsgi', path)
        self.wrapper = importlib.util.module_from_spec(spec)
        coordinator = types.SimpleNamespace(run=lambda _atomic, clock: clock())
        with patch.dict(sys.modules, {'synthetic_portal_seed': seed, 'portal': portal,
                                     'content_factory_catalog_run': coordinator}):
            spec.loader.exec_module(self.wrapper)
        self.environ = {'PATH_INFO': '/__fixture__/catalog', 'REQUEST_METHOD': 'GET',
                        'QUERY_STRING': '', 'REMOTE_ADDR': '127.0.0.1',
                        'HTTP_HOST': '3dprinta.shop', 'HTTP_AUTHORIZATION': 'Bearer ' + 'x' * 43}

    def call(self, environ):
        status = []
        with patch.object(self.wrapper, '_token', return_value=b'x' * 43):
            body = b''.join(self.wrapper.application(environ, lambda value, _headers: status.append(value)))
        return status[0], body

    def test_authenticated_response_and_marker_recheck(self):
        status, body = self.call(self.environ)
        self.assertEqual(status, '200 OK')
        self.assertEqual(json.loads(body)['openai']['cache']['ids'], ['gpt-demo-alpha'])
        self.assertEqual(len(self.marker_checks), 2)
        self.assertNotIn(b'x' * 43, body)

    def test_invalid_boundary_never_returns_data(self):
        for field, value in (('REQUEST_METHOD', 'POST'), ('QUERY_STRING', 'x=1'),
                             ('REMOTE_ADDR', '192.0.2.1'), ('HTTP_HOST', 'other'),
                             ('HTTP_AUTHORIZATION', 'Bearer ' + 'y' * 43)):
            with self.subTest(field=field):
                status, body = self.call({**self.environ, field: value})
                self.assertEqual((status, body), ('404 Not Found', b'{}'))

    def test_unexpected_model_value_is_not_exposed(self):
        self.wrapper._REAL_APPLICATION.catalog_atomic.read = lambda _provider: {'ids': ['untrusted-value']}
        status, body = self.call(self.environ)
        self.assertEqual((status, body), ('503 Service Unavailable', b'{}'))

    def test_marker_failure_blocks_fixture_route(self):
        with patch.object(self.wrapper, 'verify_existing', side_effect=RuntimeError('synthetic guard failure')):
            status, body = self.call(self.environ)
        self.assertEqual((status, body), ('503 Service Unavailable', b'{}'))

    def test_nonfixture_routes_reach_real_portal(self):
        status, body = self.call({**self.environ, 'PATH_INFO': '/healthz'})
        self.assertEqual((status, body), ('204 No Content', b''))


if __name__ == '__main__':
    unittest.main()
