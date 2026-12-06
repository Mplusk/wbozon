import json
import base64
import io
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import secrets
import threading
import unittest
from unittest.mock import patch

import market_actions as actions
import finance_gate
import test_external_mcp_integration
import test_portal


class CheckedPriceGatewayTests(unittest.TestCase):
    setUp = test_portal.Tests.setUp
    tearDown = test_portal.Tests.tearDown
    request = test_portal.Tests.request
    mcp = test_external_mcp_integration.ExternalMCPIntegrationTests.mcp

    def call(self, token, name, args):
        value = json.loads(self.mcp({'jsonrpc':'2.0','id':1,'method':'tools/call',
            'params':{'name':name,'arguments':args}},token)['body'])
        if 'error' in value:
            return value['error']
        return json.loads(value['result']['content'][0]['text'])

    def setup_checked(self):
        self.vault.save('ozon', {'client_id':'123', 'api_key':'test-key'})
        key,token=self.app.external_keys.create('price-test',secrets.token_urlsafe(16),self.now,'catalog_operations')
        self.current_price=100
        self.sends=[]
        def gateway(operation,args,creds):
            if operation=='market_api_read':
                self.assertEqual(args['operation_id'],'ozon_prices_get')
                return {'http_status':200,'data':{'items':[{'product_id':41,
                    'price':{'price':self.current_price,'min_price':50,'currency_code':'RUB'}}]}}
            self.sends.append((operation,args))
            return {'operation_status':'accepted','http_status':200}
        self.app.gateway=gateway
        args={'market':'ozon','action':'set_seller_price','input':{'product_id':'41',
              'price':'90','currency':'RUB'},'request_id':secrets.token_urlsafe(16)}
        result=self.call(token,'market_price_promo_propose',args)
        pid=result['proposal_id']
        form={'action':'approve','pid':pid,'csrf':self.csrf,'confirm':'yes',
              'fingerprint':actions.fingerprint(result['preview']['operation_id'],result['preview']['input'])}
        return key,token,args,result,form

    def test_write_tools_are_not_exposed_to_read_only_keys(self):
        tokens = {}
        for access in ('marketplaces', 'catalog_read', 'catalog_operations'):
            _, tokens[access] = self.app.external_keys.create(
                'scope-test', secrets.token_urlsafe(16), self.now, access)
        def names(token):
            result = json.loads(self.mcp({'jsonrpc':'2.0','id':1,'method':'tools/list'}, token)['body'])
            return {item['name'] for item in result['result']['tools']}
        old_read = names(tokens['marketplaces'])
        catalog_read = names(tokens['catalog_read'])
        writable = names(tokens['catalog_operations'])
        self.assertIn('ozon_prices', old_read)
        self.assertIn('market_api_read', catalog_read)
        for name in ('market_price_promo_propose', 'market_price_promo_check'):
            self.assertNotIn(name, old_read)
            self.assertNotIn(name, catalog_read)
            self.assertIn(name, writable)

    def test_owner_approval_is_single_and_deduplicated(self):
        key,token,args,result,form=self.setup_checked()
        self.assertEqual(self.call(token,'market_price_promo_propose',args)['proposal_id'],result['proposal_id'])
        self.assertFalse(self.sends)
        self.assertIn('Проверенные данные',self.request('/settings/catalog')['body'])
        self.assertIn('303',self.request('/settings/catalog','POST',form)['status'])
        self.assertIn('409',self.request('/settings/catalog','POST',form)['status'])
        self.assertEqual(len(self.sends),1)
        self.assertEqual(self.call(token,'market_api_status',{'proposal_id':result['proposal_id']})['status'],'accepted')

    def test_changed_observation_or_key_prevents_dispatch(self):
        key,token,args,result,form=self.setup_checked()
        self.current_price=101
        self.assertIn('409',self.request('/settings/catalog','POST',form)['status'])
        self.assertFalse(self.sends)
        self.current_price=100
        self.vault.save('ozon', {'client_id':'123', 'api_key':'rotated'})
        self.assertIn('409',self.request('/settings/catalog','POST',form)['status'])
        self.assertFalse(self.sends)

    def test_unknown_result_cannot_be_resent(self):
        key,token,args,result,form=self.setup_checked()
        original=self.app.gateway
        def gateway(operation,args,creds):
            if operation=='market_api_read':
                return original(operation,args,creds)
            self.sends.append(operation)
            raise TimeoutError()
        self.app.gateway=gateway
        self.assertIn('303',self.request('/settings/catalog','POST',form)['status'])
        self.assertEqual(self.call(token,'market_api_status',{'proposal_id':result['proposal_id']})['status'],'unknown')
        self.assertIn('409',self.request('/settings/catalog','POST',form)['status'])
        self.assertEqual(len(self.sends),1)

    def test_generic_and_old_pending_cannot_bypass_checked_route(self):
        key,token,args,result,form=self.setup_checked()
        generic={'operation_id':'ozon_prices_update','input':{'body':{'prices':[{'product_id':44,
                 'price':'90','currency_code':'RUB'}]}},'request_id':secrets.token_urlsafe(16)}
        self.assertEqual(self.call(token,'market_api_propose',generic)['status'],'action_unavailable')
        store=actions.Store(self.app)
        with patch.object(actions,'checked_price_route',return_value=False):
            old=store.propose(key,generic)
        with self.assertRaises(actions.ActionError):
            store.decision(old['proposal_id'],'approve',{'confirm':'yes',
                'fingerprint':actions.fingerprint(generic['operation_id'],generic['input'])})
        self.assertFalse(self.sends)
        self.assertTrue(actions.checked_price_route({'host':'api-seller.ozon.ru','method':'POST',
            'path':'/alias','official_path':'/v1/product/import/prices'}))
        self.assertFalse(actions.checked_price_route({'host':'api-seller.ozon.ru','method':'POST',
            'path':'/some-other-operation'}))

    def test_stop_completes_during_provider_read_and_prevents_dispatch(self):
        key,token,args,result,form=self.setup_checked()
        original=self.app.gateway
        started=threading.Event()
        resume=threading.Event()
        def delayed(operation,arguments,credentials):
            if operation=='market_api_read':
                started.set()
                if not resume.wait(3):
                    raise TimeoutError()
            return original(operation,arguments,credentials)
        self.app.gateway=delayed
        store=actions.Store(self.app)
        errors=[]
        def approve():
            try: store.decision(result['proposal_id'],'approve',form)
            except Exception as error: errors.append(type(error).__name__)
        worker=threading.Thread(target=approve)
        worker.start()
        self.assertTrue(started.wait(2))
        try:
            store.pause(True)
        finally:
            resume.set()
            worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors,['ActionError'])
        self.assertFalse(self.sends)

    def test_revocation_during_provider_read_prevents_dispatch(self):
        key,token,args,result,form=self.setup_checked()
        original=self.app.gateway
        started=threading.Event()
        resume=threading.Event()
        def delayed(operation,arguments,credentials):
            if operation=='market_api_read':
                started.set()
                if not resume.wait(3): raise TimeoutError()
            return original(operation,arguments,credentials)
        self.app.gateway=delayed
        store=actions.Store(self.app)
        errors=[]
        def approve():
            try: store.decision(result['proposal_id'],'approve',form)
            except Exception as error: errors.append(type(error).__name__)
        worker=threading.Thread(target=approve)
        worker.start()
        self.assertTrue(started.wait(2))
        try:
            self.app.external_keys.revoke(key,self.now)
        finally:
            resume.set()
            worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors,['ActionError'])
        self.assertFalse(self.sends)

    def test_long_read_cooldown_does_not_sleep_or_retry(self):
        store=actions.Store(self.app)
        calls=[]
        def limited(operation,args,creds):
            calls.append(operation)
            raise finance_gate.GateError('cooldown',60)
        self.app.gateway=limited
        with patch.object(actions.time,'sleep') as sleep, self.assertRaises(finance_gate.GateError):
            store.checked_read({'api_key':'fixture'})('ozon_prices_get',
                {'body':{'filter':{'product_id':['41'],'visibility':'ALL'},'limit':1}})
        self.assertEqual(calls,['market_api_read'])
        sleep.assert_not_called()

    def test_two_checked_approvals_do_not_dispatch_on_same_stale_snapshot(self):
        key,token,args,first,form=self.setup_checked()
        next_args={'market':'ozon','action':'set_seller_price','input':{'product_id':'41',
                   'price':'80','currency':'RUB'},'request_id':secrets.token_urlsafe(16)}
        second=self.call(token,'market_price_promo_propose',next_args)
        second_form={'confirm':'yes','fingerprint':actions.fingerprint(second['preview']['operation_id'],second['preview']['input'])}
        original=self.app.gateway
        started=threading.Event()
        resume=threading.Event()
        def delayed(operation,arguments,credentials):
            if operation=='market_api_propose':
                started.set()
                if not resume.wait(3): raise TimeoutError()
                self.current_price=90
            return original(operation,arguments,credentials)
        self.app.gateway=delayed
        store=actions.Store(self.app)
        errors=[]
        def approve(pid,fields):
            try: store.decision(pid,'approve',fields)
            except Exception as error: errors.append(type(error).__name__)
        first_thread=threading.Thread(target=approve,args=(first['proposal_id'],form))
        second_thread=threading.Thread(target=approve,args=(second['proposal_id'],second_form))
        first_thread.start()
        self.assertTrue(started.wait(2))
        second_thread.start()
        resume.set()
        first_thread.join(4); second_thread.join(4)
        self.assertFalse(first_thread.is_alive() or second_thread.is_alive())
        self.assertEqual(len(self.sends),1)
        self.assertEqual(errors,['ActionError'])

    def test_separate_check_reports_state_without_claiming_causation(self):
        key,token,args,result,form=self.setup_checked()
        self.assertIn('303',self.request('/settings/catalog','POST',form)['status'])
        check=self.call(token,'market_price_promo_check',{'proposal_id':result['proposal_id']})
        self.assertEqual(check['verification']['status'],'pending')
        self.current_price=90
        check=self.call(token,'market_price_promo_check',{'proposal_id':result['proposal_id']})
        self.assertEqual(check['verification']['status'],'matches_current')
        self.assertFalse(check['verification']['causality_confirmed'])

    def test_wb_personal_only_and_short_read_cooldown(self):
        def token(kind, test=False):
            payload=base64.urlsafe_b64encode(json.dumps({'acc':kind,'t':test}).encode()).decode().rstrip('=')
            return 'test.'+payload+'.test'
        self.vault.save('wb',{'api_token':token(1)})
        key,auth=self.app.external_keys.create('wb-test',secrets.token_urlsafe(16),self.now,'catalog_operations')
        reads=[]
        def gateway(operation,args,creds):
            if operation=='market_api_read':
                reads.append(args['operation_id'])
                if len(reads)==1:
                    raise finance_gate.GateError('cooldown',1)
                return {'operation_id':'wb_prices_list','http_status':200,'data':{'error':False,'data':{'listGoods':[
                    {'nmID':123,'currencyIsoCode4217':'RUB','editableSizePrice':False,'discount':0,
                     'sizes':[{'price':500}]}]}}}
            return {'operation_status':'accepted','http_status':200}
        self.app.gateway=gateway
        params={'market':'wb','action':'set_price','input':{'nm_id':123,'price':550},'request_id':secrets.token_urlsafe(16)}
        result=self.call(auth,'market_price_promo_propose',params)
        self.assertEqual(result['status'],'action_unavailable')
        self.assertIn('персональный',result['reason'])
        self.assertFalse(reads)
        self.vault.save('wb',{'api_token':token(4,True)})
        self.assertEqual(self.call(auth,'market_price_promo_propose',params)['status'],'action_unavailable')
        self.assertFalse(reads)
        self.vault.save('wb',{'api_token':token(4)})
        with patch.object(actions.time,'sleep') as sleep:
            result=self.call(auth,'market_price_promo_propose',params)
        self.assertEqual(result['status'],'pending')
        self.assertEqual(len(reads),2)
        self.assertEqual(sleep.call_count,1)
        form={'action':'approve','pid':result['proposal_id'],'csrf':self.csrf,'confirm':'yes',
              'fingerprint':actions.fingerprint(result['preview']['operation_id'],result['preview']['input'])}
        with patch.object(actions.time,'sleep') as sleep:
            self.assertIn('303',self.request('/settings/catalog','POST',form)['status'])
        self.assertEqual(len(reads),3)
        self.assertTrue(any(call.args[0]>=1 for call in sleep.call_args_list))
        checked=self.call(auth,'market_price_promo_check',{'proposal_id':result['proposal_id']})
        self.assertEqual(checked['verification']['status'],'unknown')
        self.assertEqual(checked['verification']['reason'],'upload_id_unavailable')

    def test_exact_previous_release_cannot_approve_checked_pending_or_unknown(self):
        key,token,args,pending,form=self.setup_checked()
        other={'market':'ozon','action':'set_seller_price','input':{'product_id':'41',
               'price':'80','currency':'RUB'},'request_id':secrets.token_urlsafe(16)}
        uncertain=self.call(token,'market_price_promo_propose',other)
        store=actions.Store(self.app)
        with store.db() as db:
            db.execute("UPDATE proposals SET status='unknown' WHERE id=?",(uncertain['proposal_id'],))
            before=[tuple(r) for r in db.execute('SELECT id,status,body,result FROM proposals ORDER BY id')]
            proofs=[tuple(r) for r in db.execute('SELECT proposal,details FROM checked_price_proposals ORDER BY proposal')]
        root=Path(__file__).resolve().parents[2]
        old_ref='7be6e024ada4bb0d397d06cf2eed3092441fe92b:services/email-auth'
        try:
            subprocess.run(['git','-C',str(root),'cat-file','-e',old_ref],
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True)
        except (OSError,subprocess.CalledProcessError):
            self.skipTest('Historical Git tree required; run the rollback check in the full-history CI job')
        archive=subprocess.check_output(['git','-C',str(root),'-c','core.autocrlf=false','archive',
            old_ref])
        script=r'''
import sys
from types import SimpleNamespace
import market_actions
vault=SimpleNamespace(path=sys.argv[1])
login=SimpleNamespace(clock=lambda:100000)
portal=SimpleNamespace(vault=vault,login=login)
store=market_actions.Store(portal)
for pid,fingerprint in ((sys.argv[2],sys.argv[3]),(sys.argv[4],sys.argv[5])):
    try:
        store.decision(pid,'approve',{'confirm':'yes','fingerprint':fingerprint})
    except market_actions.ActionError:
        print('rejected')
    else:
        raise RuntimeError('previous release accepted checked proposal')
'''
        with tempfile.TemporaryDirectory() as old:
            with tarfile.open(fileobj=io.BytesIO(archive)) as source:
                source.extractall(old,filter='data')
            output=subprocess.check_output([sys.executable,'-B','-c',script,self.vault.path,
                pending['proposal_id'],form['fingerprint'],uncertain['proposal_id'],
                actions.fingerprint(uncertain['preview']['operation_id'],uncertain['preview']['input'])],
                cwd=old,text=True)
        self.assertEqual(output.splitlines(),['rejected','rejected'])
        with store.db() as db:
            self.assertEqual(before,[tuple(r) for r in db.execute('SELECT id,status,body,result FROM proposals ORDER BY id')])
            self.assertEqual(proofs,[tuple(r) for r in db.execute('SELECT proposal,details FROM checked_price_proposals ORDER BY proposal')])
        self.assertFalse(self.sends)


if __name__ == '__main__':
    unittest.main()
