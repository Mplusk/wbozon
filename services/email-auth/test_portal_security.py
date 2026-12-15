"""Synthetic owner sessions and WSGI ingress. No delivery or provider request."""
import io
import os
import re
import secrets
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from app import ENTRY_HASH, LoginApp, _totp_step
import test_app
import test_portal


class LoginDefense(unittest.TestCase):
    setUp = test_app.AuthTests.setUp
    tearDown = test_app.AuthTests.tearDown
    call = test_app.AuthTests.call
    request = test_app.AuthTests.request
    landing = test_app.AuthTests.landing

    def test_fragment_and_old_mail(self):
        link = self.request()
        parsed = urlsplit(link)
        self.assertFalse(parsed.query)
        token = parsed.fragment.split('=')[1]
        response = self.call(link)
        self.assertNotIn(token, response['body'])
        self.assertIn('history.replaceState', response['body'])
        self.assertIn(ENTRY_HASH, dict(response['headers'])['Content-Security-Policy'])
        self.assertTrue(self.call('/auth/link','POST',{'token':token},origin='null')['status'].startswith('403'))
        self.assertIn('name="csrf"',self.call('/auth/link?token='+token)['body'])

    def test_second_factor_replay_and_wrong_code(self):
        # RFC 6238, appendix B. Last six digits, no real authenticator.
        self.now=59
        self.app.totp_key=b'12345678901234567890'
        self.assertEqual(_totp_step(self.app.totp_key,'287082',self.now),1)
        data,cookie=self.landing()
        for code in ('','000000','１２３４５６'):
            self.assertTrue(self.call('/auth/confirm','POST',dict(data,otp=code),cookie)['status'].startswith('403'))
        self.assertTrue(self.call('/auth/confirm','POST',dict(data,otp='287082'),cookie)['status'].startswith('200'))
        other,cookie=self.landing()
        result=self.call('/auth/confirm','POST',dict(other,otp='287082'),cookie)
        self.assertTrue(result['status'].startswith('403'))
        with self.app.connect() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM sessions').fetchone()[0],1)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM tokens').fetchone()[0],1)

    def test_second_factor_limits_and_bad_configuration(self):
        with self.assertRaises(ValueError):
            LoginApp(self.tmp.name+'/other','x'*32,'https://example.org',totp_key=b'')
        self.app.totp_key=secrets.token_bytes(20)
        data,cookie=self.landing()
        for _ in range(5):
            self.assertTrue(self.call('/auth/confirm','POST',data,cookie)['status'].startswith('403'))
        self.assertTrue(self.call('/auth/confirm','POST',data,cookie)['status'].startswith('429'))


class PortalDefense(unittest.TestCase):
    setUp=test_portal.Tests.setUp
    tearDown=test_portal.Tests.tearDown
    request=test_portal.Tests.request

    def test_signed_in_with_second_factor(self):
        self.now=59
        self.login.totp_key=b'12345678901234567890'
        self.assertTrue(self.request()['status'].startswith('401'))
        sent=[]
        self.login.mailer=lambda recipient,link:sent.append(link)
        self.request('/auth/request','POST',{'email':self.login.recipient})
        token=urlsplit(sent[0]).fragment.split('=')[1]
        landing=self.request('/auth/link','POST',{'token':token})
        nonce=re.search(r'name="csrf" value="([^"]+)',landing['body'])[1]
        cookie=landing['headers']['Set-Cookie'].split(';')[0]
        self.assertIn('name="otp"',landing['body'])
        result={}
        def start(status,headers):
            result.update(status=status, headers=headers)
        from urllib.parse import urlencode
        raw=urlencode(dict(csrf=nonce,token=token,otp='287082')).encode()
        self.app({'HTTP_HOST':'3dprinta.shop','REQUEST_METHOD':'POST','PATH_INFO':'/auth/confirm',
                  'HTTP_ORIGIN':self.login.origin,'CONTENT_TYPE':'application/x-www-form-urlencoded',
                  'HTTP_COOKIE':cookie,'wsgi.input':io.BytesIO(raw),'CONTENT_LENGTH':str(len(raw))},start)
        self.sid=next(v.split(';')[0].split('=')[1] for k,v in result['headers']
                      if k=='Set-Cookie' and v.startswith('__Host-sid='))
        self.assertTrue(self.request()['status'].startswith('200'))
        self.assertEqual(self.request('/')['headers']['Location'],'/settings')
        self.login.totp_key=secrets.token_bytes(20)
        self.assertTrue(self.request()['status'].startswith('401'))

    def test_logout_everywhere_is_explicit(self):
        with self.login.connect() as db:
            db.execute("INSERT INTO sessions VALUES('other',?,?)",(self.now+100,'dummy'))
            db.execute("INSERT INTO tokens VALUES('pending',?)",(self.now+100,))
        page=self.request()['body']
        self.assertIn('Другой сеанс',page)
        form=dict(csrf=self.csrf,scope='all')
        self.assertTrue(self.request('/logout','POST',form)['status'].startswith('400'))
        form['confirm']='yes'
        self.assertTrue(self.request('/logout','POST',form,origin=False)['status'].startswith('403'))
        self.assertTrue(self.request('/logout','POST',form)['status'].startswith('200'))
        with self.login.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM tokens').fetchone()[0],0)

    def test_proxy_boundary_and_logs(self):
        stream=io.StringIO()
        headers={'HTTP_X_REQUEST_ID':'b'*32,'HTTP_X_PORTAL_CLIENT':'192.0.2.5','REMOTE_ADDR':'192.0.2.2',
                 'HTTP_X_FORWARDED_FOR':'192.0.2.8','wsgi.errors':stream,'QUERY_STRING':'token=fixture-only'}
        with patch.dict(os.environ,PORTAL_TRUST_LOCAL_EDGE='1'):
            first=self.request(headers=headers)['headers']
            self.assertNotEqual(first['X-Request-ID'],headers['HTTP_X_REQUEST_ID'])
            headers['REMOTE_ADDR']='127.0.0.1'
            second=self.request(headers=headers)['headers']
            self.assertEqual(second['X-Request-ID'],headers['HTTP_X_REQUEST_ID'])
            self.assertEqual(second['X-Frame-Options'],'DENY')
            self.assertIn('max-age=',second['Strict-Transport-Security'])
            self.assertNotIn('fixture-only',stream.getvalue())
            self.assertNotIn(self.sid,stream.getvalue())
            self.assertIn(headers['HTTP_X_REQUEST_ID'],stream.getvalue())

    def test_safe_exception(self):
        with patch.object(self.app,'_route',side_effect=RuntimeError('synthetic-secret')):
            result=self.request()
        self.assertTrue(result['status'].startswith('503'))
        self.assertNotIn('synthetic-secret',result['body'])
