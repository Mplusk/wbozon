'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {buildMain,buildWorker,body,versions,LOCK,GRANTED,RECORD,RECORDED,DENY,GENERATE,PUBLISH}=require('./profile-schedules.cjs');
const {CLAIM,BEGIN,WON,SCHEDULED,BUDGET,RESERVE,PLAN,READER,GENERATION_POLL,POLL,DATE_FREE}=require('./schedule-runtime.cjs');
const {scheduleBody}=require('./accounts-runtime.cjs');
const node=(name,type,parameters)=>({name,type:'n8n-nodes-base.'+type,parameters,typeVersion:1});
function graph(role,nodes){
  const [id,versionId]=versions[role];
  return {id,versionId,activeVersionId:versionId,active:true,nodes,connections:{},nodeGroups:[]};
}
function main(){
  const header={sendHeaders:true,headerParameters:{parameters:[{name:'X-Content-Factory-Accounts',value:'1'}]}};
  const g=graph('main',[...[POLL,GENERATION_POLL].map(n=>node(n,'scheduleTrigger',{rule:{interval:[{field:'cronExpression',expression:'*/5 * * * *'}]}})),
    ...[READER,CLAIM].map(n=>node(n,'httpRequest',header)),{...node(BEGIN,'httpRequest',
      {url:'https://3dprinta.shop/api/content-factory/schedule/begin',jsonBody:scheduleBody}),credentials:{httpTemplatedCustomAuth:{id:'cfSchedClaimV01'}}},
    node(WON,'if',{conditions:{conditions:[{leftValue:'={{ $json.begun === true }}'}]}})]);
  g.nodeGroups=[{name:'Бюджет и идея',nodeNames:[SCHEDULED,'Настройки бюджета']}];
  for(const [from,to,index=0] of [[BUDGET,SCHEDULED],[BUDGET,'Бюджет исчерпан',1],[RESERVE,'OpenAI — идея и текст'],
    [DATE_FREE,'Настройки бюджета'],[SCHEDULED,BEGIN],[SCHEDULED,RESERVE,1]]){
    (g.connections[from]??={main:[]}).main[index]=[{node:to,index:0,type:'main'}];
  }
  return g;
}
test('generation and publication tick every minute, and writes negotiate the budget protocol',()=>{
  const g=main(),ops=buildMain(g);
  const updates=Object.fromEntries(ops.filter(o=>o.type==='updateNodeParameters').map(o=>[o.nodeName,o.parameters]));
  for(const name of [GENERATION_POLL,POLL]) assert.equal(updates[name].rule.interval[0].expression,'* * * * *');
  assert.deepEqual(ops.filter(o=>o.type==='renameNode').map(o=>o.newName),[GENERATE,PUBLISH]);
  for(const name of [BEGIN,CLAIM,READER]) assert.deepEqual(updates[name].headerParameters.parameters,[{name:'X-Content-Factory-Accounts',value:'2'}]);
  const pairs=ops.filter(o=>o.type==='addConnection').map(o=>[o.source,o.target]);
  assert.deepEqual(pairs,[[DATE_FREE,LOCK],[LOCK,GRANTED],[GRANTED,'Настройки бюджета'],[BUDGET,BEGIN],
    [BUDGET,DENY],[DENY,'Бюджет исчерпан'],[RESERVE,RECORD],[RECORD,RECORDED],[RECORDED,'OpenAI — идея и текст']]);
  for(const op of ops.filter(o=>o.type==='addNode' && o.node.type.endsWith('.httpRequest'))){
    assert.equal(op.node.credentials.httpTemplatedCustomAuth.id,'cfSchedClaimV01');
    assert.equal(op.node.parameters.headerParameters.parameters[0].value,'2');
  }
  g.activeVersionId='different';
  assert.throws(()=>buildMain(g));
});
test('budget lock, start and release bind one execution to its own exact account and claim',()=>{
  for(const scheduled of [true,false]) for(const outcome of [undefined,'reserved','denied']){
    const account='17841400000001111';
    const date='2026-12-01';
    const context=name=>{
      if(name===PLAN) return {first:()=>({json:{instagram_account_id:account}})};
      assert.equal(name,CLAIM);
      return {isExecuted:scheduled,first:()=>{assert.ok(scheduled);return {json:{revision:7,local_date:date}};}};
    };
    const value=Function('$','$execution','return ('+body(outcome).slice(3,-2)+')')(context,{id:'567'});
    assert.deepEqual(JSON.parse(value),{execution_id:'567',instagram_account_id:account,
      local_date:scheduled?date:null,revision:scheduled?7:null,...(outcome?{outcome}:{})});
  }
});
test('worker selects exactly one eligible queue row; slow containers yield priority after a retry',()=>{
  for(const role of ['prepare','publish']){
    const prep=role==='prepare',name=prep?'Выбор публикации':'Контейнер на проверку';
    const status={keyName:'status',keyValue:prep?'ready':'processing'};
    const original={operation:'get',matchType:'allConditions',dataTableId:{value:'IeU0DQdy1Qq33yxz'},limit:1,
      filters:{conditions:[status]},orderBy:true,orderByColumn:'scheduled_at',orderByDirection:'ASC'};
    const g=graph(role,[node(name,'dataTable',original)]);
    const [change]=buildWorker(g,role),p=change.parameters;
    assert.equal(change.nodeName,name);
    assert.deepEqual(p.filters.conditions,[status,{keyName:'scheduled_at',condition:'lte',
      keyValue:prep?'={{ $now.plus({minutes:5}).toUTC().toISO() }}':'={{ $now.toUTC().toISO() }}'}]);
    assert.equal(p.orderByColumn,prep?'scheduled_at':'updatedAt');
    assert.equal(original.filters.conditions.length,1);
    assert.equal(p.limit,1);
    g.nodes[0].parameters.orderBy=false;
    assert.throws(()=>buildWorker(g,role));
  }
});
