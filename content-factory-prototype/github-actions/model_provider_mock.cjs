/* Synthetic provider endpoints; bind only loopback in an isolated container. */
'use strict';
const http = require('node:http');
const {URL} = require('node:url');
const OPENAI_KEY = 'fake-openai-fixture-key';
const GEMINI_KEY = 'fake-gemini-fixture-key';
const CANARY = ['n8n','fixture','gemini','canary','d0e51a'].join('-');

function createMock() {
  const calls = {openai: 0, gemini: 0, status401:0, status429:0, timeout:0, timeoutResponses:0, pending:0, rejected:0};
  const server = http.createServer((req, res) => {
    const u = new URL(req.url, 'http://127.0.0.1');
    const send = (status, body) => { res.writeHead(status, {'content-type':'application/json'}); res.end(JSON.stringify(body)); };
    if (req.method !== 'GET') return send(405, {error:'method'});
    if (u.pathname === '/canary/stats') return send(200, calls);
    if (u.pathname.startsWith('/canary/')) {
      if (u.searchParams.get('key') !== CANARY) { calls.rejected++; return send(403,{error:'wrong synthetic auth'}); }
      if (u.pathname === '/canary/401') { calls.status401++; return send(401,{error:{message:'synthetic reflection '+CANARY}}); }
      if (u.pathname === '/canary/429') { calls.status429++; return send(429,{error:{message:'synthetic reflection '+CANARY}}); }
      if (u.pathname === '/canary/timeout') {
        calls.timeout++; calls.pending++;
        let settled=false;
        const timer=setTimeout(()=>{ if(!res.destroyed){ calls.timeoutResponses++; send(200,{ok:true}); } },10000);
        timer.unref();
        res.once('close',()=>{ if(!settled){settled=true;calls.pending--;clearTimeout(timer);} });
        return;
      }
      return send(404,{error:'not found'});
    }
    if (u.pathname === '/openai/v1/models') {
      calls.openai++;
      if (req.headers.authorization !== 'Bearer '+OPENAI_KEY) return send(401, {error:'unauthorized'});
      return send(200, {data:[{id:'gpt-fixture-text'},{id:'gpt-image-fixture'}]});
    }
    if (u.pathname === '/gemini/v1beta/models') {
      calls.gemini++;
      if (req.headers['x-goog-api-key'] !== GEMINI_KEY || u.searchParams.has('key')) return send(401, {error:'unauthorized'});
      const page = u.searchParams.get('pageToken');
      if (page === null) return send(200, {models:[{name:'models/gemini-fixture'}],nextPageToken:'fixture-page-2'});
      if (page === 'fixture-page-2') return send(200, {models:[{name:'models/veo-fixture'}]});
      return send(400, {error:'bad page'});
    }
    if (u.pathname === '/fixture/error-reflect') {
      // Intentionally reflects ONLY the synthetic header to test redaction.
      return send(500, {error:String(req.headers['x-goog-api-key'] || '')});
    }
    return send(404, {error:'not found'});
  });
  return {server, calls};
}
if (require.main === module) {
  const {server} = createMock();
  server.listen(18765, '127.0.0.1', () => console.log('Synthetic provider mock listening on loopback'));
}
module.exports = {createMock, OPENAI_KEY, GEMINI_KEY, CANARY};
