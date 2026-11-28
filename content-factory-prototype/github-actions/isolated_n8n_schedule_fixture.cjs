/* Runs only inside a disposable, network=none n8n container; synthetic data. */
'use strict';
const assert = require('node:assert/strict');
const root = 'http://127.0.0.1:5678';
let cookie = '', key = '';
async function request(stage, path, {method='GET', data, api=false}={}) {
  const headers = {'Content-Type':'application/json'};
  if (api) headers['X-N8N-API-KEY'] = key;
  else if (cookie) headers.Cookie = cookie;
  const res = await fetch(root + path, {method, headers, redirect:'manual', ...(data === undefined ? {} : {body:JSON.stringify(data)})});
  if (stage === 'owner setup') console.log('owner setup status='+res.status+' type='+(res.headers.get('content-type')||'none')+' cookie='+Boolean(res.headers.get('set-cookie')));
  if (!cookie && res.headers.get('set-cookie')) cookie = res.headers.get('set-cookie').split(';')[0];
  let body; try { body = await res.json(); } catch { body = null; }
  if (!res.ok) throw Error(stage + ' HTTP ' + res.status);
  return body?.data !== undefined && !api ? body.data : body;
}
async function main() {
  for (let i=0; i<90; i++) {
    try {
      const response = await fetch(root + '/rest/settings');
      if (response.ok && (response.headers.get('content-type') || '').includes('application/json')) break;
    } catch (_) {}
    if (i===89) throw Error('server startup timeout');
    await new Promise(r=>setTimeout(r,1000));
  }
  await request('owner setup','/rest/owner/setup',{method:'POST',data:{email:'fixture@example.invalid',firstName:'Test',lastName:'Owner',password:'FixtureOnly123!'}});
  assert.ok(cookie, 'session missing');
  const issued = await request('synthetic api key','/rest/api-keys/',{method:'POST',data:{label:'isolated fixture',expiresAt:null,scopes:['dataTable:create','dataTableRow:create','dataTableRow:read','dataTableRow:update','workflow:create','workflow:read','workflow:activate','workflow:deactivate','credential:create','execution:read']}});
  key = issued.rawApiKey; assert.ok(key, 'synthetic API key missing');
  const table = await request('create table','/api/v1/data-tables',{method:'POST',api:true,data:{name:'fixture budget',columns:[{name:'setting_key',type:'string'},{name:'enabled',type:'boolean'},{name:'monthly_budget_usd',type:'number'}]}});
  assert.ok(table.id);
  const path='/api/v1/data-tables/'+encodeURIComponent(table.id)+'/rows';
  await request('insert rows',path,{method:'POST',api:true,data:{data:[{setting_key:'pilot',enabled:true,monthly_budget_usd:10},{setting_key:'unrelated',enabled:true,monthly_budget_usd:7}]}});
  const first=await request('read rows',path+'?limit=100',{api:true});
  assert.equal(first.nextCursor,null); const before=first.data.find(r=>r.setting_key==='pilot');
  assert.ok(before && Number.isInteger(before.id) && before.updatedAt);
  console.log('staging GET timestamp='+before.updatedAt);
  try {
    const {DatabaseSync}=require('node:sqlite');
    const db=new DatabaseSync('/home/node/.n8n/database.sqlite',{readOnly:true});
    const names=db.prepare("SELECT name FROM sqlite_master WHERE name LIKE 'data_table_user_%'").all().map(row=>row.name);
    for (const name of names) if (/^data_table_user_[A-Za-z0-9_-]+$/.test(name)) {
      const rows=db.prepare('SELECT updatedAt FROM "'+name+'" LIMIT 1').all();
      if (rows.length) console.log('staging SQLite raw timestamp='+rows[0].updatedAt);
    }
    db.close();
  } catch (_) { console.log('staging raw SQLite timestamp unavailable'); }
  const filters = [{columnName:'id',condition:'eq',value:before.id},{columnName:'setting_key',condition:'eq',value:'pilot'},
    {columnName:'enabled',condition:'eq',value:true},{columnName:'monthly_budget_usd',condition:'eq',value:10},
    {columnName:'updatedAt',condition:'eq',value:before.updatedAt}];
  const payload={filter:{type:'and',filters},data:{monthly_budget_usd:15},returnData:true};
  for (const f of filters) {
    const dry = await request('filter dry run '+f.columnName,path+'/update',{method:'PATCH',api:true,
      data:{filter:{type:'and',filters:[f]},data:{monthly_budget_usd:15},returnData:true,dryRun:true}});
    console.log('dry filter '+f.columnName+' rows='+dry.length);
  }
  for (const [name,value] of [['iso',before.updatedAt],
      ['space_no_z',before.updatedAt.replace('T',' ').replace(/Z$/, '')],
      ['space_z',before.updatedAt.replace('T',' ')],
      ['no_millis',before.updatedAt.replace(/\.\d{3}Z$/, 'Z')],
      ['epoch_ms', Date.parse(before.updatedAt)]]) {
    try {
      const dry = await request('date '+name,path+'/update',{method:'PATCH',api:true,
        data:{filter:{type:'and',filters:[{columnName:'updatedAt',condition:'eq',value}]},data:{monthly_budget_usd:15},returnData:true,dryRun:true}});
      console.log('date variant '+name+' rows='+dry.length);
    } catch (e) { console.log('date variant '+name+' rejected '+e.message); }
  }
  const changed=await request('conditional update',path+'/update',{method:'PATCH',api:true,data:payload});
  assert.equal(changed.length,1); assert.equal(changed[0].id,before.id); assert.equal(changed[0].monthly_budget_usd,15);
  assert.equal(changed[0].setting_key,'pilot'); assert.equal(changed[0].enabled,true);
  assert.ok(typeof changed[0].updatedAt === 'string' && !Number.isNaN(Date.parse(changed[0].updatedAt)));
  console.log('SYNTHETIC_PATCH_RESPONSE='+JSON.stringify({data:changed,nextCursor:null}));
  const stale=await request('stale update',path+'/update',{method:'PATCH',api:true,data:payload});
  assert.deepEqual(stale,[]);
  await new Promise(r=>setTimeout(r,25));
  const reverseFilters=filters.map(f=>f.columnName==='updatedAt' ? {...f,value:changed[0].updatedAt} :
    f.columnName==='monthly_budget_usd' ? {...f,value:15} : f);
  const reverse=await request('reverse update',path+'/update',{method:'PATCH',api:true,
    data:{filter:{type:'and',filters:reverseFilters},data:{monthly_budget_usd:10},returnData:true}});
  assert.equal(reverse.length,1);
  const aba=await request('stale ABA update',path+'/update',{method:'PATCH',api:true,data:payload});
  assert.deepEqual(aba,[]);
  const last=await request('verify rows',path+'?limit=100',{api:true});
  assert.equal(last.data.find(r=>r.setting_key==='pilot').monthly_budget_usd,10);
  assert.equal(last.data.find(r=>r.setting_key==='unrelated').monthly_budget_usd,7);
  console.log('PASS isolated n8n API: conditional update, stale and ABA replays rejected, unrelated row unchanged');

  // This workflow exists only inside the disposable n8n container. It inserts
  // synthetic values every five seconds; it is not the model catalogue.
  const columns={mappingMode:'defineBelow',value:{setting_key:'scheduled-fixture',enabled:true,monthly_budget_usd:2},
    schema:[{id:'setting_key',displayName:'setting_key',required:false,defaultMatch:false,display:true,type:'string',canBeUsedToMatch:true},
      {id:'enabled',displayName:'enabled',required:false,defaultMatch:false,display:true,type:'boolean',canBeUsedToMatch:true},
      {id:'monthly_budget_usd',displayName:'monthly_budget_usd',required:false,defaultMatch:false,display:true,type:'number',canBeUsedToMatch:true}]};
  const nodes=[
    {id:'schedule',name:'Synthetic schedule',type:'n8n-nodes-base.scheduleTrigger',typeVersion:1.4,position:[0,0],parameters:{rule:{interval:[{field:'seconds',secondsInterval:5}]}}},
    {id:'insert',name:'Synthetic table row',type:'n8n-nodes-base.dataTable',typeVersion:1.1,position:[240,0],parameters:{resource:'row',operation:'insert',dataTableId:{__rl:true,mode:'id',value:table.id},columns,options:{}}}
  ];
  const wf=await request('create synthetic schedule','/api/v1/workflows',{api:true,method:'POST',data:{name:'Synthetic schedule smoke test',nodes,connections:{'Synthetic schedule':{main:[[{node:'Synthetic table row',type:'main',index:0}]]}},settings:{executionOrder:'v1',timezone:'Europe/Moscow'}}});
  assert.ok(wf.id && wf.versionId && !wf.active);
  try {
    await request('publish synthetic schedule','/api/v1/workflows/'+wf.id+'/publish',{api:true,method:'POST',data:{versionId:wf.versionId}});
    let observed=false;
    for(let i=0;i<100;i++){
      const state=await request('read scheduled row',path+'?limit=100',{api:true});
      if(state.data.some(row=>row.setting_key==='scheduled-fixture' && row.enabled===true && row.monthly_budget_usd===2)){observed=true;break;}
      await new Promise(r=>setTimeout(r,500));
    }
    assert.ok(observed,'scheduled workflow did not insert a fixture row');
    console.log('PASS isolated schedule executed and wrote synthetic Data Table row');
  } finally {
    await request('unpublish synthetic schedule','/api/v1/workflows/'+wf.id+'/unpublish',{api:true,method:'POST',data:{}});
  }

  // Deliberately vulnerable synthetic provider reflects ONLY a fake canary.
  // Inspect persisted input, output and errors without printing the canary.
  const canary=['n8n','fixture','gemini','canary','d0e51a'].join('-');
  const cred={id:'FixtureCanary001',name:'Synthetic Google Canary',type:'googlePalmApi',data:{apiKey:canary,host:'http://127.0.0.1:18765'}};
  const saved=await request('synthetic credential','/api/v1/credentials',{api:true,method:'POST',data:cred});
  assert.equal(saved.id,cred.id);
  const stats=async()=>{const r=await fetch('http://127.0.0.1:18765/canary/stats');if(!r.ok)throw Error('mock stats unavailable');return await r.json()};
  let leaked=false;
  for(const kind of ['401','429','timeout']) for(const continued of [false,true]){
    const marker='synthetic-input-marker';
    const nodes=[
      {id:'start',name:'Synthetic manual',type:'n8n-nodes-base.manualTrigger',typeVersion:1,position:[0,0],parameters:{}},
      {id:'input',name:'Synthetic input',type:'n8n-nodes-base.set',typeVersion:3.4,position:[200,0],parameters:{assignments:{assignments:[{id:'input',name:'synthetic_input',type:'string',value:marker}]},options:{}}},
      {id:'http',name:'Synthetic HTTP',type:'n8n-nodes-base.httpRequest',typeVersion:4.5,position:[400,0],
       ...(continued?{onError:'continueRegularOutput'}:{}),
       parameters:{method:'GET',url:'http://127.0.0.1:18765/canary/'+kind,authentication:'predefinedCredentialType',nodeCredentialType:'googlePalmApi',options:{timeout:500,redirect:{redirect:{followRedirects:false}}}},
       credentials:{googlePalmApi:{id:cred.id,name:cred.name}}}
    ];
    const connections={'Synthetic manual':{main:[[{node:'Synthetic input',type:'main',index:0}]]},'Synthetic input':{main:[[{node:'Synthetic HTTP',type:'main',index:0}]]}};
    const before=await stats();
    const workflow=await request('create canary workflow','/api/v1/workflows',{api:true,method:'POST',data:{name:'Synthetic canary '+kind+' '+continued,nodes,connections,settings:{executionOrder:'v1',saveManualExecutions:true,saveDataErrorExecution:'all',saveDataSuccessExecution:'all'}}});
    const started=Date.now();
    const run=await request('run canary workflow','/rest/workflows/'+workflow.id+'/run',{method:'POST',data:{triggerToStartFrom:{name:'Synthetic manual'}}});
    if(!run.executionId)throw Error('missing canary execution');
    let detail;
    for(let i=0;i<80;i++){
      await new Promise(resolve=>setTimeout(resolve,250));
      detail=await request('read canary execution','/api/v1/executions/'+run.executionId+'?includeData=true',{api:true});
      if(['success','error','crashed','canceled'].includes(detail.status))break;
    }
    const runData=detail?.data?.resultData?.runData;
    if(!['success','error'].includes(detail?.status) || !runData?.['Synthetic input'] || !runData?.['Synthetic HTTP']) throw Error('incomplete canary execution');
    if((continued && detail.status!=='success') || (!continued && detail.status!=='error')) throw Error('unexpected synthetic execution status');
    const input=runData['Synthetic input'][0]?.data?.main?.[0];
    const httpRun=runData['Synthetic HTTP'][0];
    if(!Array.isArray(input) || !input.some(item=>item?.json?.synthetic_input===marker)) throw Error('missing synthetic execution input');
    const output=httpRun?.data?.main?.[0];
    if(continued && (!Array.isArray(output) || !output.some(item=>item?.json && Object.hasOwn(item.json,'error')))) throw Error('missing expected synthetic HTTP error output');
    if(Array.isArray(output) && output.some(item=>item?.json?.ok===true)) throw Error('synthetic timeout unexpectedly succeeded');
    if(!continued && !httpRun?.error && !detail?.data?.resultData?.error) throw Error('missing synthetic HTTP error');
    const errorText=JSON.stringify(continued?output:(httpRun.error || detail.data.resultData.error)).toLowerCase();
    const markerPattern=kind==='401'?/401|unauthori[sz]ed|authorization failed/:kind==='429'?/429|too many requests|rate.limit|spacing your requests/:/timeout|timed.out|econnaborted|etimedout/;
    if(!markerPattern.test(errorText)) throw Error('unexpected synthetic HTTP error category');
    if(kind==='timeout' && Date.now()-started>8000) throw Error('synthetic HTTP timeout exceeded bound');
    const text=JSON.stringify(detail);
    if(text.includes(canary)){leaked=true;const sites=[];if(JSON.stringify(input).includes(canary))sites.push('input');if(JSON.stringify(httpRun).includes(canary))sites.push('HTTP');if(!sites.length)sites.push('other');console.log('LEAK: synthetic canary in execution '+sites.join(',')+' for '+kind+' continued='+continued);}
    else console.log('PASS no synthetic canary in execution data for '+kind+' continued='+continued);
    let after=await stats(); const field=kind==='401'?'status401':kind==='429'?'status429':'timeout';
    for(let i=0;i<80 && after.pending!==0;i++){await new Promise(resolve=>setTimeout(resolve,100));after=await stats();}
    if(after.pending!==0 || after[field]!==before[field]+1 || after.rejected!==before.rejected || after.timeoutResponses!==before.timeoutResponses)throw Error('mock did not complete expected synthetic request');
  }
  await new Promise(resolve=>setTimeout(resolve,500));
  if((await stats()).pending!==0)throw Error('synthetic mock request still pending');
  if(leaked) process.exitCode=1;


}
main().catch(e=>{ console.error('FAIL '+ e.message); process.exitCode=1; });
