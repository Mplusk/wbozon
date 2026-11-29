'use strict';

// Build revision-pinned n8n draft updates. No external requests or publication.
const fs = require('node:fs');
const {CLAIM, BEGIN, WON, SCHEDULED, BUDGET, RESERVE, PLAN, READER, GENERATION_POLL, POLL,
  DATE_FREE} = require('./schedule-runtime.cjs');
const {scheduleBody} = require('./accounts-runtime.cjs');
const URL = 'https://3dprinta.shop/api/content-factory/';
const GENERATE = 'Генерация — проверка каждую минуту';
const PUBLISH = 'Публикация — проверка каждую минуту';
const LOCK = 'Получить блокировку бюджета';
const GRANTED = 'Блокировка бюджета получена?';
const RECORD = 'Подтвердить резерв бюджета';
const RECORDED = 'Резерв бюджета подтверждён?';
const DENY = 'Снять блокировку бюджета';
const EMPTY = 'Бюджет исчерпан';
const SETTINGS = 'Настройки бюджета';
const TEXT = 'OpenAI — идея и текст';
const HEADER = 'X-Content-Factory-Accounts';
const versions = {
  main: ['zWAbNcKhgzOX2PZq','bd329a95-e62b-48b7-8d65-9a81c17cc101'],
  prepare: ['ayVf8TvkBSE4Z6VS','37ee0dea-a1cf-4256-9813-ccbab16d0994'],
  publish: ['tdjFrTTvkGl42fjm','f14e2357-eeb1-4f35-b0e7-979086e362f8'],
};

function ensure(condition, message) {
  if (!condition) throw new Error(message);
}
function checked(graph, role) {
  const [id,version] = versions[role];
  ensure(graph?.id === id && graph.active && graph.versionId === version && graph.activeVersionId === version,
    'Workflow revision changed: ' + role);
}
function node(graph, name, type) {
  const nodes = graph.nodes.filter(n => n.name === name);
  ensure(nodes.length === 1 && nodes[0].type === 'n8n-nodes-base.' + type && !nodes[0].disabled, 'Unexpected node: ' + name);
  return nodes[0];
}
function body(outcome) {
  const claim = `$('${CLAIM}')`;
  return `={{ JSON.stringify({execution_id:$execution.id,instagram_account_id:$('${PLAN}').first().json.instagram_account_id,` +
    `local_date:${claim}.isExecuted ? ${claim}.first().json.local_date : null,` +
    `revision:${claim}.isExecuted ? ${claim}.first().json.revision : null` +
    (outcome ? `,outcome:'${outcome}'` : '') + '}) }}';
}
function update(nodeName, parameters) { return {type:'updateNodeParameters',nodeName,parameters}; }
function header(parameters) {
  return {...parameters, sendHeaders:true, headerParameters:{parameters:[{name:HEADER,value:'2'}]}};
}
function buildMain(graph) {
  checked(graph,'main');
  const ops = [];
  function edge(source, target, sourceIndex=0) {
    return {type:'addConnection',source,target,sourceIndex};
  }
  function disconnect(source, target, sourceIndex=0) {
    const outputs = graph.connections[source]?.main?.[sourceIndex];
    ensure(outputs?.length === 1 && outputs[0].node === target && outputs[0].index === 0, 'Unexpected branch: ' + source);
    ops.push({...edge(source,target,sourceIndex),type:'removeConnection'});
  }
  for (const [from,to] of [[GENERATION_POLL,GENERATE],[POLL,PUBLISH]]) {
    const timer = node(graph,from,'scheduleTrigger');
    const intervals = timer.parameters.rule?.interval;
    ensure(intervals?.length === 1 && intervals[0].expression === '*/5 * * * *', 'Unexpected timer');
    ops.push(update(from,{rule:{interval:[{field:'cronExpression',expression:'* * * * *'}]}}));
    ops.push({type:'renameNode',oldName:from,newName:to});
  }
  for (const name of [CLAIM,READER]) {
    const p = node(graph,name,'httpRequest').parameters;
    const h = p.headerParameters?.parameters;
    ensure(p.sendHeaders === true && h?.length === 1 && h[0].name === HEADER && h[0].value === '1', 'Original routing header required');
    ops.push(update(name,header(p)));
  }
  const begin = node(graph,BEGIN,'httpRequest');
  ensure(begin.parameters.jsonBody === scheduleBody && begin.parameters.url === URL + 'schedule/begin' &&
    begin.credentials?.httpTemplatedCustomAuth?.id === 'cfSchedClaimV01', 'Start guard changed');
  ops.push(update(BEGIN,header({...begin.parameters,jsonBody:body()})));
  const add = (name,type,version,position,parameters,credentials) => {
    ensure(!graph.nodes.some(n => n.name === name), 'Duplicate budget node');
    ops.push({type:'addNode',node:{name,type:'n8n-nodes-base.' + type,typeVersion:version,position,parameters,...(credentials?{credentials}:{})}});
  };
  function request(name,path,outcome,position) {
    const p = header({...begin.parameters,url:URL+'schedule/'+path,jsonBody:body(outcome)});
    add(name,'httpRequest',begin.typeVersion,position,p,begin.credentials);
  }
  function condition(name,field,position) {
    const test = node(graph,WON,'if');
    const parameters = structuredClone(test.parameters);
    const expressions = parameters.conditions.conditions;
    ensure(expressions.length === 1 && expressions[0].leftValue === '={{ $json.begun === true }}', 'Unexpected start condition');
    expressions[0].leftValue = `={{ $json.${field} === true }}`;
    add(name,'if',test.typeVersion,position,parameters);
  }
  request(LOCK,'budget-lock',null,[880,520]);
  condition(GRANTED,'granted',[1104,520]);
  request(DENY,'budget-release','denied',[1776,400]);
  request(RECORD,'budget-release','reserved',[2000,520]);
  condition(RECORDED,'released',[2224,520]);
  disconnect(DATE_FREE,SETTINGS);
  disconnect(BUDGET,SCHEDULED);
  disconnect(BUDGET,EMPTY,1);
  disconnect(RESERVE,TEXT);
  disconnect(SCHEDULED,BEGIN);
  disconnect(SCHEDULED,RESERVE,1);
  ops.push({type:'removeNode',nodeName:SCHEDULED});
  ops.push(edge(DATE_FREE,LOCK),edge(LOCK,GRANTED),edge(GRANTED,SETTINGS),
    edge(BUDGET,BEGIN),edge(BUDGET,DENY,1),edge(DENY,EMPTY),edge(RESERVE,RECORD),edge(RECORD,RECORDED),edge(RECORDED,TEXT));
  const name='Бюджет и идея';
  const group=graph.nodeGroups.find(g=>g.name===name);
  ensure(group?.nodeNames.includes(SCHEDULED) && group.nodeNames.includes(SETTINGS), 'Budget group changed');
  const members = group.nodeNames.filter(n=>n!==SCHEDULED).concat([LOCK,GRANTED,DENY,RECORD,RECORDED]);
  ops.unshift({type:'removeNodeGroup',groupName:name});
  ops.push({type:'addNodeGroup',name,nodeNames:members,description:group.description});
  return ops;
}
function buildWorker(graph,role) {
  ensure(role==='publish'||role==='prepare','Unexpected worker role');
  checked(graph,role);
  const prep=role==='prepare';
  const name=prep?'Выбор публикации':'Контейнер на проверку';
  const p=node(graph,name,'dataTable').parameters;
  const [status,...other]=p.filters?.conditions ?? [];
  ensure(p.operation==='get' && p.matchType==='allConditions' && p.dataTableId?.value==='IeU0DQdy1Qq33yxz' &&
    p.limit===1 && p.orderBy===true && p.orderByColumn==='scheduled_at' && p.orderByDirection==='ASC' &&
    !other.length && status.keyName==='status' && status.keyValue===(prep?'ready':'processing'),'Queue selector changed');
  const cutoff=prep?'={{ $now.plus({minutes:5}).toUTC().toISO() }}':'={{ $now.toUTC().toISO() }}';
  return [update(name,{...p,filters:{conditions:[status,{keyName:'scheduled_at',condition:'lte',keyValue:cutoff}]},
    // Rechecking a processing container updates its timestamp. Other due
    // containers get a turn even when Meta continues processing one video.
    orderByColumn:prep?'scheduled_at':'updatedAt'})];
}
module.exports={buildMain,buildWorker,body,versions,LOCK,RECORD,RECORDED,DENY,GRANTED,GENERATE,PUBLISH};
if(require.main===module){
  const [role,path]=process.argv.slice(2);
  const graph=JSON.parse(fs.readFileSync(path,'utf8').replace(/^\uFEFF/,''));
  process.stdout.write(JSON.stringify(role==='main'?buildMain(graph):buildWorker(graph,role)));
}
