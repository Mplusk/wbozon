import json
import io
import unittest
from unittest.mock import patch

import content_factory_live_schedule as schedule
import test_portal


class SchedulePortalTests(test_portal.Tests):
    def test_owner_changes_require_csrf_origin_and_current_revision(self):
        path = '/settings/content-factory/schedule'
        fields = {'csrf': self.csrf, 'revision': '1', 'generation_time': '09:15', 'publication_time': '12:35'}
        self.assertTrue(self.request(path, 'POST', fields)['status'].startswith('503'))
        self.app.schedule_enabled = True
        self.app.schedule_edit_enabled = True
        schedule.compare_and_save(self.vault, 0, '10:00', '12:00')
        self.assertTrue(self.request(path, 'POST', fields, cookie=False)['status'].startswith('401'))
        self.assertTrue(self.request(path, 'POST', fields, origin=False)['status'].startswith('403'))
        self.assertTrue(self.request(path, 'POST', {**fields, 'csrf': 'bad'})['status'].startswith('403'))
        self.assertTrue(self.request(path, 'POST', {**fields, 'generation_time': '24:00'})['status'].startswith('400'))
        self.assertTrue(self.request(path, 'POST', fields)['status'].startswith('303'))
        self.assertEqual(schedule.read(self.vault)['generation_time'], '09:15')
        self.assertTrue(self.request(path, 'POST', fields)['status'].startswith('400'))

    def test_unreachable_schedule_shows_explanation_and_does_not_save(self):
        self.app.schedule_enabled = True
        self.app.schedule_edit_enabled = True
        original = schedule.compare_and_save(self.vault, 0, '10:00', '12:00')
        fields = {'csrf': self.csrf, 'revision': '1', 'generation_time': '10:01', 'publication_time': '10:02'}
        result = self.request('/settings/content-factory/schedule', 'POST', fields)
        self.assertTrue(result['status'].startswith('400'))
        self.assertIn('при создании в 10:01', result['body'])
        self.assertEqual(schedule.read(self.vault), original)

    def test_reader_requires_bearer_and_claim_is_post_only(self):
        token = 'x' * 43
        schedule.create_claim_token(self.vault)
        claim_token = self.vault.read(schedule.CLAIM_TOKEN_SLOT)['token']
        claim_headers = {'HTTP_AUTHORIZATION': 'Bearer ' + claim_token}
        schedule.compare_and_save(self.vault, 0, '00:00', '23:59')
        read = '/api/content-factory/schedule'
        claim = read + '/claim'
        headers = {'HTTP_AUTHORIZATION': 'Bearer ' + token}
        self.assertTrue(self.request(read, cookie=False, headers=headers)['status'].startswith('404'))
        self.app.schedule_enabled = True
        self.assertTrue(self.request(read, cookie=False)['status'].startswith('401'))
        with patch('content_factory_ai.authenticate_reader', side_effect=lambda value: value == 'Bearer ' + token):
            result = self.request(read, cookie=False, headers=headers)
            self.assertEqual(json.loads(result['body'])['revision'], 1)
            self.assertTrue(self.request(claim, cookie=False, headers=headers)['status'].startswith('400'))
            self.assertTrue(self.request(claim, 'POST', cookie=False, headers=headers)['status'].startswith('401'))
            with patch.object(schedule, 'claim_due', return_value={'claimed': False}) as claim_due:
                result = self.request(claim, 'POST', cookie=False, headers=claim_headers)
                self.assertTrue(result['status'].startswith('200'))
                self.assertEqual(json.loads(result['body']), {'claimed': False})
                self.assertEqual(claim_due.call_args.args[1], '17841424373107722')

    def test_begin_and_finish_use_separate_claim_credential(self):
        self.app.schedule_enabled = True
        schedule.create_claim_token(self.vault)
        token = self.vault.read(schedule.CLAIM_TOKEN_SLOT)['token']
        payload = json.dumps({'local_date': '2026-11-30', 'revision': 1}).encode()
        def request(path, bearer=token):
            env = {'PATH_INFO': path, 'REQUEST_METHOD': 'POST', 'HTTP_HOST': '3dprinta.shop',
                   'CONTENT_TYPE': 'application/json', 'CONTENT_LENGTH': str(len(payload)),
                   'HTTP_AUTHORIZATION': 'Bearer ' + bearer, 'wsgi.input': io.BytesIO(payload)}
            response = {}
            def start(status, headers): response['status'] = status
            response['body'] = json.loads(b''.join(self.app(env, start)))
            return response
        with patch.object(schedule, 'begin_claim', return_value={'begun': True}) as begin:
            result = request('/api/content-factory/schedule/begin')
            self.assertTrue(result['status'].startswith('200'))
            self.assertTrue(result['body']['begun'])
            self.assertEqual(begin.call_args.args[2:4], ('2026-11-30', 1))
        with patch.object(schedule, 'finish_claim', return_value={'finished': True}):
            self.assertTrue(request('/api/content-factory/schedule/finish')['body']['finished'])
        with patch.object(schedule, 'skip_claim', return_value={'skipped': True}) as skip:
            self.assertTrue(request('/api/content-factory/schedule/skip', 'z' * 43)['status'].startswith('401'))
            skip.assert_not_called()
            self.assertEqual(request('/api/content-factory/schedule/skip')['body'], {'skipped': True})
            self.assertEqual(skip.call_args.args[2:4], ('2026-11-30', 1))

    def test_vault_activation_and_live_version_drift_fail_closed(self):
        schedule.compare_and_save(self.vault, 0, '10:00', '12:00')
        schedule.create_claim_token(self.vault)
        schedule.activate_runtime(self.vault)
        self.assertTrue(self.app.schedule_runtime_available())
        version = '12345678-1234-1234-1234-123456789abc'
        schedule.activate_edit(self.vault, version)
        current = {'workflow': {'status':'active', 'active_version':version}}
        changed = {'workflow': {'status':'active', 'active_version':'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'}}
        path = '/settings/content-factory/schedule'
        fields = {'csrf':self.csrf, 'revision':'1', 'generation_time':'09:15', 'publication_time':'12:30'}
        with patch('content_factory.snapshot', return_value=changed):
            self.assertTrue(self.request(path, 'POST', fields)['status'].startswith('503'))
        self.assertEqual(schedule.read(self.vault)['revision'], 1)
        with patch('content_factory.snapshot', side_effect=[current, changed]):
            result = self.request(path, 'POST', fields)
        self.assertTrue(result['status'].startswith('503'))
        self.assertIn('сохранено', result['body'])
        self.assertEqual(schedule.read(self.vault)['revision'], 2)
        with patch('content_factory.snapshot', return_value=changed):
            self.assertTrue(self.request(path, 'POST', {**fields, 'revision':'2'})['status'].startswith('503'))

    def test_restore_disables_claim_endpoint_with_existing_token(self):
        import gc, os, sqlite3
        from contextlib import closing
        schedule.compare_and_save(self.vault, 0, '10:00', '12:00')
        schedule.create_claim_token(self.vault)
        schedule.activate_runtime(self.vault)
        token = self.vault.read(schedule.CLAIM_TOKEN_SLOT)['token']
        path = '/api/content-factory/schedule/claim'
        headers = {'HTTP_AUTHORIZATION':'Bearer ' + token}
        with patch.object(schedule, 'claim_due', return_value={'claimed':False}):
            self.assertTrue(self.request(path, 'POST', cookie=False, headers=headers)['status'].startswith('200'))
        restored = os.path.join(self.tmp.name, 'restored.sqlite')
        with closing(sqlite3.connect(self.vault.path)) as source, closing(sqlite3.connect(restored)) as target:
            source.backup(target)
        gc.collect()
        os.replace(restored, self.vault.path)
        with patch.object(schedule, 'claim_due') as claim:
            self.assertTrue(self.request(path, 'POST', cookie=False, headers=headers)['status'].startswith('404'))
            claim.assert_not_called()


if __name__ == '__main__':
    unittest.main()
