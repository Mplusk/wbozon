"""Real loopback proxy and synthetic portal. No email, seller calls or external secrets."""
import gc
import hashlib
from http.client import HTTPConnection
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from wsgiref.simple_server import make_server, WSGIRequestHandler

sys.path.insert(0,str(Path(__file__).resolve().parents[2] / "services" / "email-auth"))
import app
import cost_catalog
import portal
import test_cost_calculator
import waf_dashboard
import test_yandex_restore_admin as restore_test


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


class Form(HTMLParser):
    def __init__(self, content):
        super().__init__()
        self.fields = {}
        self.feed(content.decode())

    def handle_starttag(self, tag, attrs):
        if tag == 'input':
            item = dict(attrs)
            self.fields[item.get('name')] = item.get('value')


def check(binary, root):
    origin = 'https://3dprinta.shop'
    os.environ['PORTAL_TRUST_LOCAL_EDGE'] = '1'
    sent = []
    login = app.LoginApp(root/'auth.db', secrets.token_hex(32), origin, recipient='owner@example.org',
                         mailer=lambda _, link:sent.append(link))
    vault = portal.Vault(str(root/'vault.db'), secrets.token_bytes(32))
    def no_provider(*args, **kwargs):
        raise AssertionError("Unexpected provider call")
    bridge=secrets.token_urlsafe(32)
    site = portal.Portal(login,vault,hashlib.sha256(bridge.encode()).hexdigest(),gateway=no_provider)
    calculator=cost_catalog.Store(cost_catalog.database_path(vault.path))
    test_cost_calculator.seed(calculator)
    import cost_sync
    cards = {}
    for sku in ("42", "43"):
        cost_sync._merge_variant(cards, cost_sync._record("ozon", dict(
            offer_id="300304", name="Крючки", sku_candidates=[sku])))
    with calculator.connect() as conn:
        cost_sync.publish(calculator, conn, "ozon", cards)
    sample=dict(article="5215904379",marketplace="ozon",date="2026-09-15")
    expected=calculator.at("300030",sample["date"])["calculation"]["amount"]
    with make_server('127.0.0.1',0,site,handler_class=Quiet) as server:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            port = sock.getsockname()[1]
        settings = {'EDGE_LISTEN':f'127.0.0.1:{port}', 'EDGE_CADDY':'127.0.0.1',
                    'EDGE_BACKEND':f'127.0.0.1:{server.server_port}', 'EDGE_MODE':'block'}
        threading.Thread(target=server.serve_forever,daemon=True).start()
        child = subprocess.Popen([binary],env={**{k:os.environ[k] for k in ('SystemRoot','TEMP','TMP') if k in os.environ},
                                             **settings},stderr=subprocess.PIPE,stdout=subprocess.DEVNULL)
        durations = []
        def request(path, status, body=None, cookie='', **headers):
            if isinstance(body,dict):
                body = urlencode(body).encode()
                headers['Content-Type']='application/x-www-form-urlencoded'
            headers.update({'Host':'3dprinta.shop','User-Agent':'Portal integration test','Accept':'application/json, text/event-stream',
                            'Origin':origin,'X-Portal-Client':'192.0.2.3'})
            if cookie:
                headers['Cookie']=cookie
            t0=time.monotonic()
            connection=HTTPConnection('127.0.0.1',port,timeout=10)
            try:
                connection.request('GET' if body is None else 'POST',path,body,headers)
                reply=connection.getresponse()
                data=reply.read()
                if reply.status != status:
                    raise AssertionError(f'{path.split("?")[0]}: {reply.status}, expected {status}')
                if not reply.getheader('X-Request-Id') or reply.getheader('Cache-Control')!='no-store':
                    raise AssertionError('missing protection headers')
                durations.append(time.monotonic()-t0)
                return reply.headers,data
            finally:
                connection.close()
        try:
            for _ in range(100):
                if child.poll() is not None:
                    raise RuntimeError('filter startup failed')
                try:
                    request('/healthz',200)
                    break
                except ConnectionRefusedError:
                    time.sleep(.05)
            else:
                raise RuntimeError('filter not ready')
            request('/settings',401)
            request('/auth/request',200,{'email':login.recipient})
            url=urlsplit(sent.pop())
            _,landing=request(url.path,200)
            if app.ENTRY_SCRIPT.encode() not in landing:
                raise AssertionError('missing login script')
            # Run only the local static script on an isolated synthetic form.
            entry = subprocess.run(['node','-e',"""
                const vm = require('node:vm');
                const input=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
                let clean=false;
                const form={elements:{token:{}},submit(){
                    if(!clean) throw Error('fragment still present');
                    process.stdout.write(form.elements.token.value)
                }};
                vm.runInNewContext(input.script,{location:{hash:input.hash},
                  history:{replaceState(a,b,path){clean=path==='/auth/entry'}},
                  document:{getElementById(id){if(id==='entry')return form}}});
            """], input=json.dumps({'script': app.ENTRY_SCRIPT, 'hash':'#'+url.fragment}),
                text=True, capture_output=True, check=True, timeout=10)
            if entry.stdout != parse_qs(url.fragment)['token'][0]:
                raise AssertionError('wrong form value')
            meta,content=request('/auth/link',200,{'token':entry.stdout})
            fields=Form(content).fields
            meta,_=request('/auth/confirm',200,fields,meta['Set-Cookie'].split(';')[0])
            session=meta['Set-Cookie'].split(';')[0]
            _,page=request('/settings',200,cookie=session)
            if b'content-factory' in page or 'Контент-фабрика'.encode() in page:
                raise AssertionError('retired workspace is still in navigation')
            request('/settings?tab=content-factory',404,cookie=session)
            request('/api/content-factory/schedule',404,cookie=session)
            request('/settings/content-factory/connect',404,cookie=session)
            form=Form(page).fields
            _,catalog=request('/settings?tab=calculator',200,cookie=session)
            _,export=request('/settings?tab=calculator&view=export',200,cookie=session)
            if b'300030' not in catalog or b'300030' not in export:
                raise AssertionError('missing calculator sample')
            _,inbox=request('/settings?tab=calculator&view=inbox',200,cookie=session)
            if inbox.count(b'name="id"') != 1 or b'300304' not in inbox or 'Габариты'.encode() in inbox:
                raise AssertionError('expected one inbox choice for both product variants')
            with patch.object(waf_dashboard, 'read_summary', return_value={
                    'version':1,'traffic':{'total':2},'decisions':{'geo':1},
                    'countries':{'CN':1},'geo':{'status':'available','release':'2026-12'},
                    'geo_runtime':'ready','policy':{'profiles':[]}}):
                _,security=request('/settings?tab=waf',200,cookie=session)
            if 'Безопасность и WAF'.encode() not in security or 'Китай'.encode() not in security:
                raise AssertionError('missing WAF dashboard')
            raw,kind=restore_test.multipart([('csrf',form['csrf']),('request_id',secrets.token_urlsafe(16)),
                                ('archive',restore_test.ARCHIVE),('confirm','yes'),('identity',restore_test.IDENTITY)])
            with patch.object(restore_test.restore,'broker',return_value={'status':'accepted'}) as broker:
                request('/settings/yandex-restore/submit',202,raw,session,**{'Content-Type':kind})
                broker.assert_called_once()
            _,created=request('/settings/mcp/create',200,dict(name='Проверка',request_id=form['request_id'],
                                                        csrf=form['csrf']),session)
            import re
            token=re.search(rb'mcp_[A-Za-z0-9_-]{43}',created)[0].decode()
            request('/.well-known/oauth-protected-resource/mcp',200)
            rpc={'Content-Type':'application/json'}
            query=json.dumps(dict(operation='cost_card',arguments=sample)).encode()
            request('/api/read',401,query,session,**rpc)
            _,report=request('/api/read',200,query,Authorization='Bearer '+bridge,**rpc)
            if json.loads(report)['items'][0]['calculation']['amount']!=expected:
                raise AssertionError('incorrect REST calculation')
            request('/mcp',401,b'{}',**rpc)
            rpc['Authorization']='Bearer '+token
            for method in ('ping','tools/list'):
                _,raw=request('/mcp',200,json.dumps(dict(jsonrpc='2.0',id=1,method=method)).encode(),**rpc)
                if 'result' not in json.loads(raw):
                    raise AssertionError('missing RPC result')
            names = {item['name'] for item in json.loads(raw)['result']['tools']}
            if 'cost_inbox' not in names or any(name.startswith('wb_') for name in names):
                raise AssertionError('unexpected marketplace in the public calculator catalog')
            query = dict(jsonrpc='2.0',id=3,method='tools/call',params=dict(name='cost_inbox',arguments={}))
            _,raw=request('/mcp',200,json.dumps(query).encode(),**rpc)
            offers=json.loads(json.loads(raw)['result']['content'][0]['text'])
            proposal, = offers['items']
            if (proposal['product']['code'] != '300304' or
                    {row['marketplace_id'] for row in proposal['product']['links']} != {'42','43'}):
                raise AssertionError('inbox variants not preserved through MCP')
            message=dict(jsonrpc='2.0',id=2,method='tools/call',params=dict(name='cost_card',arguments=sample))
            _,raw=request('/mcp',200,json.dumps(message).encode(),**rpc)
            card=json.loads(json.loads(raw)['result']['content'][0]['text'])
            if not card.get('read_only') or card['items'][0]['calculation']['amount']!=expected:
                raise AssertionError('incorrect MCP calculation')
            request('/logout',200,dict(csrf=form['csrf'],scope='all',confirm='yes'),session)
            request('/settings',401,cookie=session)
            p95=sorted(durations)[math.ceil(len(durations)*.95)-1]
            print(f'loopback checks: {len(durations)}, elapsed {sum(durations):.3f}s, p95 {p95*1000:.1f}ms')
        finally:
            child.terminate()
            _,log=child.communicate(timeout=10)
            server.shutdown()
            if b'mcp_' in log or b'owner@example' in log or b'__Host-' in log or bridge.encode() in log:
                raise AssertionError('sensitive value in edge logs')


if __name__=='__main__':
    with tempfile.TemporaryDirectory() as work:
        try:
            check(str(Path(sys.argv[1]).resolve()), Path(work))
        finally:
            gc.collect()
