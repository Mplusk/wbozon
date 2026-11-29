'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {build, POLLER, SNAPSHOT} = require('./accounts-runtime.cjs');
const {CLAIM, READER, PLAN, QUEUE_CHECK, BEGIN, FINISH, SKIP_EXISTING} = require('./schedule-runtime.cjs');

const [timer, pending, condition, profile, quota, result] = POLLER;
const originalAccount = '17841424373107722', newAccount = '17841000000000002';
const nonce = 'X'.repeat(43);
const claimCredential = {httpTemplatedCustomAuth:{id:'cfSchedClaimV01',name:'SIDZEN CF Schedule Claim'}};
const metaCredential = {httpTemplatedCustomAuth:{id:'13Uj0IpN21zaZk8a',name:'Instagram — Sidzen (Meta)'}};
const api = 'https://3dprinta.shop/api/content-factory/';
const graph = 'https://graph.facebook.com/v26.0/';
function node(name, type, parameters, credentials) {
  return {name,type:'n8n-nodes-base.'+type,parameters,credentials};
}
function workflow(id, version, nodes) {
  return {id,active:true,versionId:version,activeVersionId:version,nodes};
}
function baseline() {
  const dataTableId = {value:'IeU0DQdy1Qq33yxz'};
  const source = `$('${CLAIM}').first().json`;
  const oldBody = `={{ JSON.stringify({local_date:${source}.local_date,revision:${source}.revision}) }}`;
  const auth = {genericAuthType:'httpTemplatedCustomAuth',authentication:'genericCredentialType'};
  return [
    workflow('zWAbNcKhgzOX2PZq','4b198371-8a35-49f9-a055-771612834764',[
      node(READER,'httpRequest',{url:api+'selected-models'}), node(CLAIM,'httpRequest',{url:api+'schedule/claim'},claimCredential),
      node(PLAN,'set',{assignments:{assignments:[{name:'media_type',value:'original'}]}}),
      node(QUEUE_CHECK,'dataTable',{dataTableId,operation:'get',matchType:'allConditions',filters:{conditions:[
        {keyName:'instagram_account_id',condition:'eq',keyValue:originalAccount},
        {keyName:'scheduled_at',condition:'gte',keyValue:'start'}, {keyName:'scheduled_at',condition:'lt',keyValue:'end'},
      ]}}),
      ...['В очередь — изображение','В очередь — видео'].map(name => node(name,'dataTable',{dataTableId,operation:'insert',
        columns:{value:{instagram_account_id:originalAccount,job_key:'original'}}})),
      ...[BEGIN,FINISH,SKIP_EXISTING].map(name=>node(name, 'httpRequest',{jsonBody:oldBody})),
    ]),
    workflow('ayVf8TvkBSE4Z6VS','37ee0dea-a1cf-4256-9813-ccbab16d0994',[
      node('Meta — создать контейнер','httpRequest',{...auth,url:`={{ '${graph}' + $json.instagram_account_id + '/media' }}`},metaCredential)]),
    workflow('tdjFrTTvkGl42fjm','f14e2357-eeb1-4f35-b0e7-979086e362f8',[
      node('Meta — статус контейнера','httpRequest',{...auth,url:`={{ '${graph}' + $json.container_id }}`},metaCredential),
      node('Meta — опубликовать','httpRequest',{...auth,url:`={{ '${graph}' + $('Заблокировать обработку').first().json.instagram_account_id + '/media_publish' }}`,
        bodyParameters:{parameters:[{value:"={{ $('Заблокировать обработку').first().json.container_id }}"}]}},metaCredential)]),
  ];
}
const ops = build(...baseline());
const added = name => ops.find(op=>op.node?.name===name).node;
const changed = name => ops.find(op=>op.nodeName===name && op.type==='updateNodeParameters').parameters;
function evaluate(expression, values, input = {}) {
  const lookup = name => ({isExecuted:Object.hasOwn(values, name), first:() => ({json:values[name]})});
  return Function('$','$json','return (' + expression.slice(3,-2) + ')')(lookup,input);
}

test('manual and scheduled jobs pin one verified ID before generation and reuse it even if cabinet selection changes', () => {
  const assignment = changed(PLAN).assignments.assignments.at(-1);
  const values = {[READER]:{instagram_account_id:newAccount}};
  assert.equal(evaluate(assignment.value,values),newAccount);
  values[CLAIM] = {instagram_account_id:originalAccount, revision:2,local_date:'2026-11-30'};
  values[PLAN] = {instagram_account_id:evaluate(assignment.value, values)};
  assert.equal(values[PLAN].instagram_account_id,originalAccount);
  for (const name of ['В очередь — изображение','В очередь — видео']) {
    const mapping = changed(name).columns.value;
    assert.equal(mapping.instagram_account_id, SNAPSHOT);
    assert.equal(evaluate(mapping.instagram_account_id, values),originalAccount);
    assert.equal(mapping.job_key,'original');
  }
  assert.equal(changed(QUEUE_CHECK).filters.conditions[0].keyValue,SNAPSHOT);
  for (const name of [BEGIN,FINISH,SKIP_EXISTING]) {
    assert.deepEqual(JSON.parse(evaluate(changed(name).jsonBody,values)), values[CLAIM]);
  }
  for (const bad of [undefined, Number(originalAccount), '', '01', '../../me', '12?fields=token']) {
    values[CLAIM].instagram_account_id = bad;
    assert.throws(()=>evaluate(assignment.value,values),/ID аккаунта/);
  }
  for (const name of [CLAIM,READER]) {
    assert.deepEqual(changed(name).headerParameters.parameters,[{name:'X-Content-Factory-Accounts',value:'1'}]);
  }
});

test('verification stays on an independent trigger with a valid lease, two read-only fixed-origin probes and a bounded callback', () => {
  assert.equal(added(timer).parameters.rule.interval[0].expression,'2-59/5 * * * *');
  const connected = ops.filter(op=>op.type==='addConnection').map(op=>[op.source,op.target]);
  assert.deepEqual(connected, POLLER.slice(1).map((next,i)=>[POLLER[i],next]));
  const group = ops.find(op => op.type === 'addNodeGroup');
  assert.equal(group.name, 'Подключение Instagram');
  assert.deepEqual(group.nodeNames, POLLER.slice(1));
  const request = {pending:true,instagram_account_id:newAccount,nonce};
  const valid = added(condition).parameters.conditions.conditions[0].leftValue;
  assert.equal(evaluate(valid,{},request),true);
  assert.equal(evaluate(valid,{}, {pending:false}),false);
  assert.throws(()=>evaluate(valid,{}, {...request,nonce:'old'}));
  assert.throws(()=>evaluate(valid,{}, {...request,instagram_account_id:'//example.net'}));
  const scope = {[pending]:request};
  for (const [name,suffix] of [[profile,''],[quota,'/content_publishing_limit']]) {
    const probe = added(name);
    assert.equal(probe.parameters.method,'GET');
    assert.equal(evaluate(probe.parameters.url,scope),graph+newAccount+suffix);
    assert.deepEqual(probe.credentials,metaCredential);
    assert.equal(probe.parameters.options.redirect.redirect.followRedirects,false);
  }
  assert.deepEqual(added(pending).credentials,claimCredential);
  assert.deepEqual(added(result).credentials,claimCredential);
  assert.equal(added(pending).parameters.url, api+'accounts/pending');
  assert.equal(added(result).parameters.url, api+'accounts/result');
});

test('requires returned ID, username and valid publishing quota from the same leased ID; errors return no provider text', () => {
  const request = {pending:true,instagram_account_id:newAccount,nonce};
  const user = {id:newAccount,username:'sidzen.test'};
  const usage = {data:[{quota_usage:0}]};
  const finish = (p,q)=>JSON.parse(evaluate(added(result).parameters.jsonBody,{[pending]:request,[profile]:p},q));
  assert.deepEqual(finish(user, usage),{instagram_account_id:newAccount,nonce,status:'verified',username:'sidzen.test'});
  for (const [p,q,status] of [
    [{...user,id:originalAccount},usage,'error'],[{...user,username:'not allowed'},usage,'error'],
    [user,{data:[]},'error'],[user,{data:[{quota_usage:-1}]},'error'],[user,{data:[{quota_usage:'0'}]},'error'],
    [user,{error:{code:10,message:'must not return'}},'denied'],[user,{error:'request timeout'},'error'],
    [{error:{code:100,is_transient:true}},usage,'error'],[user,{error:{code:190}},'error'],
  ]) assert.deepEqual(finish(p,q),{instagram_account_id:newAccount,nonce,status,username:''});
});

test('rejects changed graph, wrong worker credential or changed source of a publication account', () => {
  const input = baseline();
  const expected = JSON.stringify(input);
  build(...input);
  assert.equal(JSON.stringify(input),expected);
  for (const modify of [
    graphs=>{graphs[0].activeVersionId='another';},
    graphs=>{graphs[1].nodes[0].credentials={httpTemplatedCustomAuth:{id:'other'}};},
    graphs=>{graphs[2].nodes[1].parameters.url=graph+'me/media_publish';},
    graphs=>{graphs[0].nodes.find(n=>n.name===QUEUE_CHECK).parameters.filters.conditions[0].keyValue='other';},
  ]) {
    const graphs = baseline();
    modify(graphs);
    assert.throws(()=>build(...graphs));
  }
});
