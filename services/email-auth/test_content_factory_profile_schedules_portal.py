import io
import json
import unittest
from datetime import datetime, timezone
from urllib.parse import urlencode
from unittest.mock import patch

import content_factory_accounts as accounts
import content_factory_live_schedule as scheduler
import content_factory_schedule_ui as editor
import test_portal


class ProfileScheduleForms(unittest.TestCase):
    request = test_portal.Tests.request
    tearDown = test_portal.Tests.tearDown
    second = '17841490000000019'

    def setUp(self):
        test_portal.Tests.setUp(self)
        scheduler.compare_and_save(self.vault, 0, '10:00', '12:00')
        accounts.add(self.vault, self.second, 0)
        nonce = accounts.challenge(self.vault)['nonce']
        accounts.complete(self.vault, self.second, nonce, 'verified', 'second_shop')
        self.app.schedule_enabled = self.app.schedule_edit_enabled = True
        self.snapshot = {'workflow':{'status':'active','config':{'routes_instagram_accounts':True,'per_profile_schedules':True}}}
        self.form = [('csrf', self.csrf), ('revision', '2'), ('schedule_revision', '1')]
        for ident, start, end, days in [(accounts.LEGACY_ACCOUNT_ID,'23:20','09:10',['1','2']), (self.second,'08:00','12:30',['2','7'])]:
            self.form.extend([('enabled.'+ident,'1'),('generation_time.'+ident,start),('publication_time.'+ident,end)])
            self.form.extend(('days.'+ident, n) for n in days)

    def save(self, fields, **kwargs):
        raw = urlencode(fields).encode('ascii')
        return self.request(editor.MULTI_PATH, 'POST', headers={'CONTENT_LENGTH':str(len(raw)),'wsgi.input':io.BytesIO(raw)}, **kwargs)

    def test_owner_saves_two_schedules_and_pauses_all(self):
        with patch('content_factory.snapshot', return_value=self.snapshot):
            self.assertTrue(self.save(self.form, origin=False)['status'].startswith('403'))
            self.assertTrue(self.save(self.form, cookie=False)['status'].startswith('401'))
            self.assertTrue(self.save([('csrf','foreign')] + self.form[1:])['status'].startswith('403'))
            self.assertTrue(self.save(self.form+[(f'enabled.{self.second}','1')])['status'].startswith('400'))
            self.assertTrue(self.save(self.form[:3])['status'].startswith('400'))
            self.assertTrue(self.save(self.form)['status'].startswith('303'))
            saved = accounts.schedule_state(self.vault)
            self.assertEqual([(r['enabled'],r['generation_time'],r['publication_time'],r['days']) for r in saved['accounts']],
                             [(True,'23:20','09:10',[1,2]),(True,'08:00','12:30',[2,7])])
            page = self.request(headers={'QUERY_STRING':'tab=content-factory'})['body']
            self.assertIn('Вт, Вс · создание 08:00 · публикация 12:30',page)
            self.assertIn('value="1" checked',page)
            self.assertNotIn('Новые задания используют один выбранный профиль',page)
            self.assertTrue(self.save(self.form)['status'].startswith('409'))
            paused = [(k,str(saved['schedule_revision']) if k=='schedule_revision' else v)
                      for k,v in self.form if not k.startswith('enabled.')]
            self.assertTrue(self.save(paused)['status'].startswith('303'))
            self.assertFalse(any(r['enabled'] for r in accounts.schedule_state(self.vault)['accounts']))
            self.assertTrue(self.request('/settings/content-factory/schedule','POST',
                            {'csrf':self.csrf,'revision':'1','generation_time':'09:00','publication_time':'12:00'})['status'].startswith('409'))

    def test_worker_uses_multi_protocol_and_separate_bearer(self):
        scheduler.create_claim_token(self.vault)
        token = self.vault.read(scheduler.CLAIM_TOKEN_SLOT)['token']
        def worker(action,payload=None,version='2',auth=token):
            raw = json.dumps(payload).encode('utf-8') if payload is not None else b''
            return self.request('/api/content-factory/schedule/'+action, 'POST', auth=auth, cookie=False, origin=False,
                                headers={'HTTP_X_CONTENT_FACTORY_ACCOUNTS':version,'CONTENT_TYPE':'application/json',
                                         'CONTENT_LENGTH':str(len(raw)),'wsgi.input':io.BytesIO(raw)})
        instant = datetime(2026,11,30,7,0,tzinfo=timezone.utc)
        with patch('portal.datetime', wraps=datetime) as clock:
            clock.now.return_value = instant
            self.assertTrue(worker('claim',auth='x'*43)['status'].startswith('401'))
            claim = json.loads(worker('claim')['body'])
            self.assertTrue(claim['claimed'])
            binding = {key:claim[key] for key in ('instagram_account_id','local_date','revision')}
            binding['execution_id'] = '900001'
            self.assertTrue(worker('budget-lock',binding,version='1')['status'].startswith('400'))
            self.assertTrue(json.loads(worker('budget-lock',binding)['body'])['granted'])
            self.assertTrue(json.loads(worker('begin',binding)['body'])['begun'])
            self.assertTrue(json.loads(worker('budget-release',{**binding,'outcome':'reserved'})['body'])['released'])

    def test_incompatible_workflow_keeps_edits_closed(self):
        older = {'workflow':{'config':{'routes_instagram_accounts':True}}}
        with patch('content_factory.snapshot', return_value=older):
            self.assertTrue(self.save(self.form)['status'].startswith('503'))
            self.assertFalse(accounts.schedules_configured(self.vault))
        with patch('content_factory.snapshot', return_value=self.snapshot):
            self.assertTrue(self.save(self.form)['status'].startswith('303'))
        with patch('content_factory.snapshot', return_value=older):
            response = self.request('/settings/content-factory/accounts/select', 'POST',
                                    {'csrf':self.csrf, 'revision':'2', 'account_id':self.second})
            self.assertTrue(response['status'].startswith('503'))
            self.assertEqual(accounts.selected_account_id(self.vault), accounts.LEGACY_ACCOUNT_ID)

    def test_maximum_verified_profiles_round_trip_through_owner_form(self):
        identifiers = [str(10**31 + n) for n in range(100)]
        self.vault.save(accounts.SLOT, {'revision':42,'selected_account_id':identifiers[0], 'accounts':[
            {'instagram_account_id':i,'username':'shop_'+str(n),'status':'verified'}
            for n,i in enumerate(identifiers)]})
        fields = [('csrf',self.csrf),('revision','42'),('schedule_revision','1')]
        for ident in identifiers:
            fields.extend([('enabled.'+ident,'1'),('generation_time.'+ident,'09:12'),('publication_time.'+ident,'10:29')])
            fields.extend(('days.'+ident,str(day)) for day in range(1,8))
        with patch('content_factory.snapshot',return_value=self.snapshot):
            response = self.save(fields)
            self.assertEqual(response['status'],'303 See Other')
            self.assertEqual(response['headers']['Cache-Control'],'no-store')
            page = self.request(headers={'QUERY_STRING':'tab=content-factory'})
            self.assertIn('X-Content-Type-Options',page['headers'])
            self.assertEqual(page['body'].count('type="checkbox" name="enabled.'),100)
            self.assertIn(f'name="days.{identifiers[-1]}" value="7" checked',page['body'])
            self.assertTrue(all(row['enabled'] and row['days']==list(range(1,8))
                                for row in accounts.schedule_state(self.vault)['accounts']))

    def test_product_form_saves_formats_and_worker_reads_matching_assignment(self):
        first = accounts.LEGACY_ACCOUNT_ID
        items = [{'key':accounts.LEGACY_PRODUCT_KEY, 'name':'Бутон'}, {'key':'ozon:42', 'name':'Другой <товар>'}]
        self.snapshot.update(products={'status':'available','items':items})
        self.snapshot['workflow']['config']['product_schedules'] = True
        form = self.form[:3] + [('editor_version','3')]
        for ident, key, fmt in ((first,accounts.LEGACY_PRODUCT_KEY,'image'),(self.second,'ozon:42','reel')):
            form += [('enabled.'+ident,'1'), ('generation_time.'+ident,'10:00'),
                     ('publication_time.'+ident,'12:00'), ('product_key.'+ident,key)]
            form += [(f'format.{ident}.{day}', fmt if day == 1 else 'off') for day in range(1, 8)]
        with patch('content_factory.snapshot', return_value=self.snapshot):
            self.assertTrue(self.save(self.form)['status'].startswith('409'))
            self.assertTrue(self.save(form)['status'].startswith('400'))
            form.append(('rights_confirmed','1'))
            self.assertTrue(self.save([p for p in form if p[0] != f'format.{first}.7'])['status'].startswith('400'))
            self.assertEqual(self.save(form)['status'], '303 See Other')
            page = self.request(headers={'QUERY_STRING':'tab=content-factory'})['body']
            self.assertIn('Другой &lt;товар&gt;',page)
            self.assertIn('Фото: Пн · Reels: —',page)
            self.assertIn('Фото: — · Reels: Пн',page)
            self.assertIn(f'<select required name="format.{self.second}.7">',page)
            self.assertTrue(self.save(form)['status'].startswith('409'))
            self.snapshot['products'] = {'status':'unavailable','items':[]}
            self.assertTrue(self.save(form)['status'].startswith('503'))
        scheduler.create_claim_token(self.vault)
        token = self.vault.read(scheduler.CLAIM_TOKEN_SLOT)['token']
        def claim(protocol):
            return self.request('/api/content-factory/schedule/claim','POST',auth=token,cookie=False,origin=False,
                                headers={'HTTP_X_CONTENT_FACTORY_ACCOUNTS':protocol})
        instant = datetime(2026,11,30,7,0,tzinfo=timezone.utc)
        with patch('portal.datetime', wraps=datetime) as clock, patch('content_factory_ai.authenticate_reader', return_value=True), \
                patch('content_factory_ai.selected_models',return_value={'models':{}}):
            clock.now.return_value=instant
            self.assertTrue(claim('2')['status'].startswith('409'))
            rows = [json.loads(claim('3')['body']) for _ in range(2)]
            self.assertEqual({(r['instagram_account_id'],r['product_key'],r['media_type']) for r in rows},
                             {(first,accounts.LEGACY_PRODUCT_KEY,'image'),(self.second,'ozon:42','reel')})
            manual = self.request('/api/content-factory/selected-models',cookie=False,origin=False,
                                  headers={'HTTP_X_CONTENT_FACTORY_ACCOUNTS':'3'})
            self.assertEqual(json.loads(manual['body'])['manual_plan']['media_type'],'image')
