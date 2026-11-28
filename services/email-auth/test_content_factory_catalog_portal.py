"""Full WSGI-route checks using a real encrypted vault and synthetic keys."""
import gc
import hashlib
import os
import secrets
import re
import shutil
import time
import unittest
import uuid
from unittest.mock import patch

from app import LoginApp
from portal import Portal, Vault
from portal import create_portal
import test_portal


def cleanup_synthetic_fixture(prefix):
    absolute = os.path.abspath(prefix)
    if os.path.dirname(absolute) != os.path.abspath(os.getcwd()) or not re.fullmatch(r'cf-catalog-test-[0-9a-f]{32}', os.path.basename(absolute)):
        raise ValueError('Invalid synthetic fixture path')
    for base in ('-login.sqlite', '-vault.sqlite', '-vault.sqlite.avito-keys', '-vault.sqlite.catalog-keys'):
        for ending in ('', '-journal', '-wal', '-shm'):
            path = absolute + base + ending
            try: os.unlink(path)
            except FileNotFoundError: pass


class CatalogPortalTests(unittest.TestCase):
    request = test_portal.Tests.request

    def setUp(self):
        self.prefix = os.path.join(os.getcwd(), 'cf-catalog-test-' + uuid.uuid4().hex)
        self.now = 100000
        self.login = LoginApp(self.prefix + '-login.sqlite', 'x' * 32, 'https://3dprinta.shop', clock=lambda:self.now)
        self.vault = Vault(self.prefix + '-vault.sqlite', secrets.token_bytes(32))
        self.app = Portal(self.login, self.vault, hashlib.sha256(b'test-read').hexdigest(), lambda *_:{'items':[]})
        self.sid, self.csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with self.login.connect() as db:
            db.execute('INSERT INTO sessions VALUES (?,?,?)', (self.login.digest(self.sid), self.now + 43200, self.csrf))
        class Catalog:
            def read(self, provider, key):
                return {'updated_at': int(time.time()), 'ids':['gpt-synthetic-model']} if provider == 'openai' else None
        self.app.model_catalog = Catalog()

    def tearDown(self):
        gc.collect()
        cleanup_synthetic_fixture(self.prefix)

    def test_fixture_cleanup_removes_only_its_sqlite_sidecars(self):
        prefix = os.path.join(os.getcwd(), 'cf-catalog-test-' + uuid.uuid4().hex)
        paths = [prefix + base + suffix for base in ('-vault.sqlite.avito-keys', '-vault.sqlite.catalog-keys')
                 for suffix in ('', '-journal', '-wal', '-shm')]
        foreign = prefix + '-unrelated'
        try:
            for path in paths + [foreign]:
                with open(path, 'xb') as f: f.write(b'synthetic')
            cleanup_synthetic_fixture(prefix)
            self.assertTrue(all(not os.path.exists(path) for path in paths))
            self.assertTrue(os.path.exists(foreign))
        finally:
            cleanup_synthetic_fixture(prefix)
            if os.path.exists(foreign): os.unlink(foreign)

    def test_route_auth_csrf_origin_recent_login_and_disabled(self):
        path = '/settings/content-factory/catalog/key'
        form = {'csrf':self.csrf, 'provider':'openai', 'api_key':'synthetic-provider-key'}
        self.assertTrue(self.request(path, 'POST', form, cookie=False)['status'].startswith('401'))
        self.assertTrue(self.request(path, 'POST', form, origin=False)['status'].startswith('403'))
        self.assertTrue(self.request(path, 'POST', {**form, 'csrf':'x' * 32})['status'].startswith('403'))
        self.now += 301
        self.assertTrue(self.request(path, 'POST', form)['status'].startswith('403'))
        self.now -= 301
        self.app.model_catalog = None
        self.assertTrue(self.request(path, 'POST', form)['status'].startswith('503'))
        self.assertIsNone(self.vault.read('content_factory_catalog_openai'))

    def test_key_is_encrypted_not_rendered_and_catalog_reaches_ui(self):
        path = '/settings/content-factory/catalog/key'
        key = 'synthetic-provider-key'
        result = self.request(path, 'POST', {'csrf':self.csrf, 'provider':'openai', 'api_key':key})
        self.assertTrue(result['status'].startswith('303'), result['status'])
        self.assertNotIn(key, result['body'])
        self.assertEqual(self.vault.read('content_factory_catalog_openai'), {'api_key':key})
        with open(self.vault.path, 'rb') as f: self.assertNotIn(key.encode(), f.read())
        with patch('content_factory.snapshot', return_value={'status':'unavailable'}):
            page = self.request('/settings', headers={'QUERY_STRING':'tab=content-factory'})
        self.assertTrue(page['status'].startswith('200'), page['status'])
        self.assertIn('gpt-synthetic-model', page['body'])
        self.assertIn('совместимость с конвейером', page['body'])
        self.assertNotIn(key, page['body'])

    def test_opt_in_requires_owner_and_other_worker_loads_shared_configuration(self):
        import content_factory_model_catalog_vault as optin
        from portal import Portal
        path = '/settings/content-factory/catalog/enable'
        self.app.model_catalog = None
        self.app.catalog_setup_feature = True
        first = self.app
        second = Portal(self.login, self.vault, hashlib.sha256(b'test-read').hexdigest(),
                        lambda *_:{'items':[]}, catalog_setup_feature=True)
        state = {'configured':None}
        catalog = object()
        def enable(vault, environ, secret_reader, *, confirmed):
            self.assertIs(vault, self.vault)
            self.assertTrue(confirmed)
            state['configured'] = (catalog, 'synthetic-schedule')
            return state['configured']
        def load(vault, environ, secret_reader):
            return state['configured']
        with patch.object(optin, 'enable', side_effect=enable), patch.object(optin, 'load', side_effect=load):
            self.assertTrue(self.request(path, 'POST', {'csrf':self.csrf}, cookie=False)['status'].startswith('401'))
            self.assertTrue(self.request(path, 'POST', {'csrf':self.csrf}, origin=False)['status'].startswith('403'))
            self.assertTrue(self.request(path, 'POST', {'csrf':'bad'})['status'].startswith('403'))
            self.now += 301
            self.assertTrue(self.request(path, 'POST', {'csrf':self.csrf})['status'].startswith('403'))
            self.now -= 301
            self.assertIsNone(state['configured'])
            self.assertTrue(self.request(path, 'POST', {'csrf':self.csrf})['status'].startswith('303'))
            self.assertIs(first.model_catalog, catalog)
            self.app = second
            self.assertTrue(second.model_catalog_ready())
            self.assertIs(second.model_catalog, catalog)


class CatalogProductionWsgiTest(unittest.TestCase):
    request = test_portal.Tests.request

    def setUp(self):
        self.root = os.path.join(os.getcwd(), 'cf-production-test-' + uuid.uuid4().hex)
        os.mkdir(self.root)
        self.env = {'DATABASE_PATH':os.path.join(self.root, 'auth.sqlite'),
                    'VAULT_PATH':os.path.join(self.root, 'vault.sqlite')}
        secrets_to_write = {'SESSION_SECRET_FILE':secrets.token_hex(32).encode(),
                            'VAULT_KEY_FILE':secrets.token_bytes(32),
                            'READ_TOKEN_HASH_FILE':hashlib.sha256(b'fake-test-token').hexdigest().encode()}
        for name, value in secrets_to_write.items():
            filename = os.path.join(self.root, name)
            with open(filename, 'wb') as file: file.write(value)
            self.env[name] = filename
        self.app = self.make_app()
        self.assertIsNotNone(self.app.model_catalog, 'Production composition must enable test catalogue')
        self.login, self.vault = self.app.login, self.app.vault
        self.sid, self.csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with self.login.connect() as db:
            db.execute('INSERT INTO sessions VALUES (?,?,?)', (self.login.digest(self.sid), int(time.time()) + 43200, self.csrf))

    def make_app(self):
        with patch.dict(os.environ, self.env, clear=True), \
                patch('content_factory_catalog_invocation.current', return_value='a' * 32), \
                patch('content_factory_catalog_invocation.is_current', return_value=True):
            app = create_portal()
        # Synthetic fixture only; production uses the strict vault verifier.
        app.catalog_atomic.path_verifier = lambda vault: None
        return app

    def tearDown(self):
        gc.collect()
        target = os.path.realpath(self.root)
        base = os.path.realpath(os.getcwd())
        if os.path.dirname(target) != base or not os.path.basename(target).startswith('cf-production-test-'):
            raise AssertionError('Refusing unsafe cleanup')
        shutil.rmtree(target)

    def test_restart_with_saved_key_and_fake_nightly_provider(self):
        from datetime import datetime, timezone
        import content_factory_catalog_run as schedule
        model_form = {'csrf':self.csrf, 'text_model':'gpt-previous-model',
                      'image_model':'models/gemini-previous', 'video_model':''}
        self.assertTrue(self.request('/settings/content-factory/models', 'POST', model_form)['status'].startswith('303'))
        key = 'synthetic-provider-secret'
        saved = self.request('/settings/content-factory/catalog/key', 'POST',
                             {'csrf':self.csrf, 'provider':'openai', 'api_key':key})
        self.assertTrue(saved['status'].startswith('303'))
        def fake_fetch(provider, api_key, *, timeout):
            self.assertEqual((provider, api_key), ('openai', key))
            return ['gpt-current-model']
        result = schedule.run(self.app.catalog_atomic,
                              clock=lambda: datetime(2026,11,28,1,tzinfo=timezone.utc).timestamp(),
                              provider_fetch=fake_fetch)
        self.assertEqual(result['providers']['openai'], 'refreshed')
        self.app = self.make_app()
        self.assertIsNotNone(self.app.model_catalog)
        with patch('content_factory.snapshot', return_value={'status':'unavailable'}):
            page = self.request('/settings', headers={'QUERY_STRING':'tab=content-factory'})
        self.assertTrue(page['status'].startswith('200'), page['status'])
        self.assertIn('gpt-current-model', page['body'])
        self.assertIn('gpt-previous-model', page['body'])
        self.assertIn('Последнее успешное обновление OpenAI', page['body'])
        self.assertNotIn(key, page['body'])
        with open(self.env['VAULT_PATH'], 'rb') as file: self.assertNotIn(key.encode(), file.read())

    def test_timer_endpoint_checks_auth_before_running(self):
        path = '/internal/content-factory/catalog/refresh'
        with patch('content_factory_catalog_endpoint.authenticate', return_value=False), \
                patch('content_factory_catalog_run.run') as run:
            self.assertTrue(self.request(path, 'POST', cookie=False)['status'].startswith('401'))
            run.assert_not_called()
        with patch('content_factory_catalog_endpoint.authenticate', return_value=True), \
                patch('content_factory_catalog_run.run', return_value={'status':'not_due'}) as run:
            self.assertTrue(self.request(path, 'POST', cookie=False)['status'].startswith('204'))
            run.assert_called_once_with(self.app.catalog_atomic)
        with patch('content_factory_catalog_endpoint.authenticate', return_value=True), \
                patch('content_factory_catalog_run.run', return_value={'status':'attempted', 'providers':{'openai':'unavailable'}}):
            self.assertTrue(self.request(path, 'POST', cookie=False)['status'].startswith('503'))

    def test_failed_provider_attempt_is_visible_without_error_or_key(self):
        from datetime import datetime, timezone
        import content_factory_catalog_run as schedule
        key = 'synthetic-provider-secret'
        self.assertTrue(self.request('/settings/content-factory/catalog/key', 'POST',
                         {'csrf':self.csrf, 'provider':'openai', 'api_key':key})['status'].startswith('303'))
        def unavailable(*args, **kwargs): raise RuntimeError('raw-provider-error ' + key)
        result = schedule.run(self.app.catalog_atomic,
                              clock=lambda: datetime(2026,11,28,1,tzinfo=timezone.utc).timestamp(),
                              provider_fetch=unavailable)
        self.assertEqual(result['providers']['openai'], 'unavailable')
        with patch('content_factory.snapshot', return_value={'status':'unavailable'}):
            page = self.request('/settings', headers={'QUERY_STRING':'tab=content-factory'})
        self.assertIn('Последняя попытка обновления OpenAI не удалась', page['body'])
        self.assertNotIn(key, page['body'])
        self.assertNotIn('raw-provider-error', page['body'])


if __name__ == '__main__': unittest.main()
