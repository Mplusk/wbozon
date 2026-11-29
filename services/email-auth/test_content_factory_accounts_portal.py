import io
import json
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import content_factory_accounts as accounts
import content_factory_live_schedule as schedule
import test_portal


class AccountRoutingTests(unittest.TestCase):
    setUp = test_portal.Tests.setUp
    tearDown = test_portal.Tests.tearDown
    request = test_portal.Tests.request
    account = '17841420000000002'

    def worker(self, path, payload, bearer):
        raw = json.dumps(payload).encode()
        return self.request('/api/content-factory/accounts/' + path, 'POST', auth=bearer, cookie=False,
                            origin=False, headers={'CONTENT_LENGTH':str(len(raw)), 'CONTENT_TYPE':'application/json',
                                                   'wsgi.input':io.BytesIO(raw)})

    def test_owner_worker_and_job_routing(self):
        schedule.compare_and_save(self.vault, 0, '10:00', '12:00')
        schedule.create_claim_token(self.vault)
        schedule.activate_runtime(self.vault)
        token = self.vault.read(schedule.CLAIM_TOKEN_SLOT)['token']
        version = '11111111-1111-1111-1111-111111111111'
        schedule.activate_edit(self.vault, version)
        workflow = {'status':'active', 'active_version':version, 'config':{'routes_instagram_accounts':True}}
        form = {'csrf':self.csrf, 'revision':'0', 'account_id':self.account}
        path = '/settings/content-factory/accounts/'
        with patch('content_factory.snapshot', return_value={'workflow':workflow}):
            for fields, cookie, origin, code in [(form, False, True, '401'), (form, True, False,'403'),
                                                   ({**form,'csrf':'x'*32},True,True,'403')]:
                self.assertTrue(self.request(path+'add','POST',fields,cookie=cookie,origin=origin)['status'].startswith(code))
            self.assertTrue(self.request(path+'add','POST',form)['status'].startswith('303'))
            self.assertTrue(self.request(path+'select','POST',{**form,'revision':'1'})['status'].startswith('400'))
            self.assertTrue(self.worker('pending',{},'x'*43)['status'].startswith('401'))
            lease = json.loads(self.worker('pending',{},token)['body'])
            result = {key:lease[key] for key in ('instagram_account_id','nonce')}
            result.update(status='verified',username='second_shop')
            self.assertEqual(json.loads(self.worker('result',result,token)['body']), {'updated':True})
            self.assertEqual(json.loads(self.worker('result',result,token)['body']), {'updated':False})
            self.assertTrue(self.request(path+'select','POST',{**form,'revision':'1'})['status'].startswith('409'))
            self.assertTrue(self.request(path+'select','POST',{**form,'revision':'2'})['status'].startswith('303'))
            page = self.request(headers={'QUERY_STRING':'tab=content-factory'})['body']
            self.assertIn('@second_shop</strong> · Для новых публикаций', page)
            self.assertIn('@sidzenshop', page)
            self.assertNotIn(lease['nonce'], page)
            self.assertTrue(self.request(path+'remove','POST',{**form,'revision':'3'})['status'].startswith('400'))
        with patch('content_factory_ai.authenticate_reader', return_value=True):
            models = '/api/content-factory/selected-models'
            self.assertTrue(self.request(models)['status'].startswith('409'))
            aware = self.request(models,headers={'HTTP_X_CONTENT_FACTORY_ACCOUNTS':'1'})
            self.assertEqual(json.loads(aware['body'])['instagram_account_id'], self.account)
        now = datetime(2026,11,30,10,1,tzinfo=ZoneInfo('Europe/Moscow'))
        def claim():
            return schedule.claim_due(self.vault, accounts.LEGACY_ACCOUNT_ID, now, registry=True, account_aware=True)
        first = claim()
        self.assertEqual(first['instagram_account_id'], self.account)
        accounts.select(self.vault, accounts.LEGACY_ACCOUNT_ID, 3)
        accounts.remove(self.vault, self.account, 4)
        resumed = claim()
        self.assertTrue(resumed['resumed'])
        self.assertEqual(resumed['instagram_account_id'], self.account)
        with self.assertRaises(ValueError):
            schedule.claim_due(self.vault, accounts.LEGACY_ACCOUNT_ID, now, registry=True)
        self.assertTrue(schedule.begin_claim(self.vault, self.account, first['local_date'], first['revision'], now)['begun'])
        self.assertEqual(claim(), {'claimed':False})

    def test_old_graph_refuses_owner_write(self):
        self.app.schedule_edit_enabled = True
        with patch('content_factory.snapshot', return_value={'workflow':{'config':{'routes_instagram_accounts':False}}}):
            res = self.request('/settings/content-factory/accounts/add','POST',
                               {'csrf':self.csrf,'account_id':self.account,'revision':'0'})
        self.assertTrue(res['status'].startswith('503'))
        self.assertEqual(accounts.public_state(self.vault)['revision'], 0)
