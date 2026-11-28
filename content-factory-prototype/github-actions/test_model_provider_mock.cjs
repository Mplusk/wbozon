'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {createMock, OPENAI_KEY, GEMINI_KEY, CANARY} = require('./model_provider_mock.cjs');

test('synthetic endpoints require headers and paginate without logging keys', async () => {
  const {server, calls} = createMock();
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  try {
    const base = `http://127.0.0.1:${server.address().port}`;
    let r = await fetch(base+'/openai/v1/models');
    assert.equal(r.status, 401);
    r = await fetch(base+'/openai/v1/models', {headers:{authorization:'Bearer '+OPENAI_KEY}});
    assert.deepEqual((await r.json()).data.map(x=>x.id), ['gpt-fixture-text','gpt-image-fixture']);
    r = await fetch(base+'/gemini/v1beta/models?key=wrong', {headers:{'x-goog-api-key':GEMINI_KEY}});
    assert.equal(r.status, 401);
    r = await fetch(base+'/gemini/v1beta/models', {headers:{'x-goog-api-key':GEMINI_KEY}});
    const first = await r.json(); assert.equal(first.nextPageToken,'fixture-page-2');
    r = await fetch(base+'/gemini/v1beta/models?pageToken='+first.nextPageToken, {headers:{'x-goog-api-key':GEMINI_KEY}});
    assert.equal((await r.json()).models[0].name,'models/veo-fixture');
    r = await fetch(base+'/fixture/error-reflect', {headers:{'x-goog-api-key':GEMINI_KEY}});
    assert.equal(r.status,500); assert.equal((await r.json()).error,GEMINI_KEY);
    for (const [kind,code] of [['401',401],['429',429]]) {
      r=await fetch(base+'/canary/'+kind+'?key='+encodeURIComponent(CANARY));
      assert.equal(r.status,code); assert.ok((await r.text()).includes(CANARY));
    }
    r=await fetch(base+'/canary/401'); assert.equal(r.status,403);
    await assert.rejects(fetch(base+'/canary/timeout?key='+encodeURIComponent(CANARY),{signal:AbortSignal.timeout(150)}));
    for(let i=0;i<50 && calls.pending;i++) await new Promise(resolve=>setTimeout(resolve,20));
    assert.deepEqual(calls,{openai:2,gemini:3,status401:1,status429:1,timeout:1,timeoutResponses:0,pending:0,rejected:1});
  } finally { await new Promise(resolve=>server.close(resolve)); }
});
