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
  if (!res.ok) throw Error(stage + ' HTTP ' + res.status + ' ' + JSON.stringify(body?.message || ''));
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
  const issued = await request('synthetic api key','/rest/api-keys/',{method:'POST',data:{label:'isolated fixture',expiresAt:null,scopes:['dataTable:create','dataTableRow:create','dataTableRow:read','dataTableRow:update','workflow:create','workflow:read','workflow:activate','workflow:deactivate']}});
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

}
main().catch(e=>{ console.error('FAIL '+ e.message); process.exitCode=1; });
