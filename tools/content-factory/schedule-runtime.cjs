'use strict';

// Build narrow operations for the factory workflow. The caller must verify the
// live revision, apply to an isolated copy first, and publish separately.
const CLAIM = 'Получить задачу по расписанию';
const DUE = 'Наступило время генерации?';
const BEGIN = 'Подтвердить запуск по расписанию';
const WON = 'Запуск получен?';
const SCHEDULED = 'Запуск по расписанию?';
const FINISH_GATE = 'Завершить запланированный запуск?';
const FINISH = 'Отметить успешную постановку в очередь';
const READER = 'Модели из кабинета';
const TRIGGER = 'Генерация — 10:00 МСК';
const POLL = 'Публикация — проверка каждые 5 минут';
const GENERATION_POLL = 'Генерация — проверка каждые 5 минут';
const PREPARE = 'Instagram — подготовить';
const PLAN = 'План публикации';
const QUEUE_CHECK = 'Проверить дату в очереди';
const DATE_FREE = 'Дата свободна?';
const OCCUPIED_SCHEDULED = 'Занятая дата по расписанию?';
const SKIP_EXISTING = 'Отметить занятую дату';
const BUDGET = 'Бюджет позволяет?';
const RESERVE = 'Зарезервировать расход';
const IMAGE_QUEUED = 'Идея в очереди — изображение';
const VIDEO_QUEUED = 'Идея в очереди — видео';
const CLAIM_URL = 'https://3dprinta.shop/api/content-factory/schedule/claim';

const dueExpression = `={{ (() => {
  const claim = $json;
  if (claim.claimed === false) return false;
  if (claim.claimed !== true || !Number.isSafeInteger(claim.revision) || claim.revision < 1 ||
      typeof claim.scheduled_at !== 'string' || !/^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(?:\\.\\d{1,3})?\\+03:00$/.test(claim.scheduled_at) ||
      !Number.isFinite(Date.parse(claim.scheduled_at)) || !['image','reel'].includes(claim.media_type) ||
      typeof claim.resumed !== 'boolean' || typeof claim.local_date !== 'string' ||
      !/^\\d{4}-\\d{2}-\\d{2}$/.test(claim.local_date) || claim.scheduled_at.slice(0,10) !== claim.local_date) {
    throw new Error('Некорректный ответ планировщика');
  }
  return true;
})() }}`;

function build(workflow, claimCredential) {
  if (!workflow || workflow.id !== 'zWAbNcKhgzOX2PZq' || !Array.isArray(workflow.nodes)) throw new Error('Unexpected workflow');
  if (!claimCredential || !/^[A-Za-z0-9_-]{8,64}$/.test(claimCredential.id || '') || claimCredential.name !== 'SIDZEN CF Schedule Claim') throw new Error('Invalid schedule credential reference');
  const find = name => {
    const nodes = workflow.nodes.filter(node => node.name === name);
    if (nodes.length !== 1) throw new Error('Missing or duplicate node: ' + name);
    return nodes[0];
  };
  if (workflow.nodes.some(node => [CLAIM,DUE,BEGIN,WON,SCHEDULED,FINISH_GATE,FINISH,GENERATION_POLL,OCCUPIED_SCHEDULED,SKIP_EXISTING].includes(node.name))) throw new Error('Schedule nodes already exist');
  const trigger = find(TRIGGER), poll = find(POLL), reader = find(READER), plan = find(PLAN), queueCheck = find(QUEUE_CHECK), dateFree = find(DATE_FREE);
  for (const name of [BUDGET,RESERVE,IMAGE_QUEUED,VIDEO_QUEUED]) find(name);
  if (trigger.type !== 'n8n-nodes-base.scheduleTrigger' || reader.type !== 'n8n-nodes-base.httpRequest' || plan.type !== 'n8n-nodes-base.set') throw new Error('Unexpected node type');
  const queue = queueCheck.parameters;
  const expectedFilters = [
    {keyName:'instagram_account_id', condition:'eq', keyValue:'17841424373107722'},
    {keyName:'scheduled_at', condition:'eq', keyValue:"={{ $('План публикации').first().json.scheduled_at }}"},
  ];
  if (queueCheck.type !== 'n8n-nodes-base.dataTable' || queueCheck.alwaysOutputData !== true || queue?.resource !== 'row' || queue.operation !== 'get' ||
      queue.dataTableId?.value !== 'IeU0DQdy1Qq33yxz' || queue.matchType !== 'allConditions' ||
      JSON.stringify(queue.filters?.conditions) !== JSON.stringify(expectedFilters) || queue.returnAll !== false || queue.limit !== 1) {
    throw new Error('Unexpected queue date guard');
  }
  const onlyEdge = target => [[{node:target,type:'main',index:0}]];
  const freeConditions = dateFree.parameters?.conditions;
  if (dateFree.type !== 'n8n-nodes-base.if' || dateFree.disabled === true ||
      JSON.stringify(freeConditions?.conditions) !== JSON.stringify([{leftValue:'={{ !$json.id }}',rightValue:true,operator:{type:'boolean',operation:'equals'}}]) ||
      freeConditions?.combinator !== 'and' ||
      JSON.stringify(workflow.connections?.[PLAN]?.main) !== JSON.stringify(onlyEdge(QUEUE_CHECK)) ||
      JSON.stringify(workflow.connections?.[QUEUE_CHECK]?.main) !== JSON.stringify(onlyEdge(DATE_FREE)) ||
      JSON.stringify(workflow.connections?.[DATE_FREE]?.main) !== JSON.stringify(onlyEdge('Настройки бюджета'))) {
    throw new Error('Unexpected queue guard connections');
  }
  const queueParams = JSON.parse(JSON.stringify(queue));
  const day = "DateTime.fromISO($('План публикации').first().json.scheduled_at, {setZone: true}).setZone('Europe/Moscow').startOf('day')";
  queueParams.filters.conditions = [expectedFilters[0],
    {keyName:'scheduled_at', condition:'gte', keyValue:`={{ ${day}.toUTC().toISO() }}`},
    {keyName:'scheduled_at', condition:'lt', keyValue:`={{ ${day}.plus({days: 1}).toUTC().toISO() }}`},
  ];
  const edge = workflow.connections?.[TRIGGER]?.main;
  if (JSON.stringify(edge) !== JSON.stringify([[{node:READER,type:'main',index:0}]])) throw new Error('Unexpected trigger connection');
  if (poll.type !== 'n8n-nodes-base.scheduleTrigger' || JSON.stringify(poll.parameters?.rule?.interval) !== JSON.stringify([{field:'cronExpression',expression:'*/5 * * * *'}]) ||
      JSON.stringify(workflow.connections?.[POLL]?.main) !== JSON.stringify([[{node:PREPARE,type:'main',index:0}]])) throw new Error('Unexpected publish timer');
  if (JSON.stringify(workflow.connections?.[BUDGET]?.main?.[0]) !== JSON.stringify([{node:RESERVE,type:'main',index:0}])) throw new Error('Unexpected budget connection');
  if (workflow.connections?.[IMAGE_QUEUED] || workflow.connections?.[VIDEO_QUEUED]) throw new Error('Unexpected queue continuation');
  if (reader.parameters?.url !== 'https://3dprinta.shop/api/content-factory/selected-models' ||
      reader.parameters?.genericAuthType !== 'httpHeaderAuth' || !reader.credentials?.httpHeaderAuth) throw new Error('Unexpected reader configuration');
  const params = JSON.parse(JSON.stringify(plan.parameters));
  const assignments = params.assignments?.assignments;
  if (!Array.isArray(assignments)) throw new Error('Missing plan assignments');
  for (const [id, field] of [['scheduled','scheduled_at'],['format','media_type']]) {
    const matches = assignments.filter(item => item.id === id && item.name === field);
    if (matches.length !== 1 || !matches[0].value?.startsWith('={{ ') || !matches[0].value.endsWith(' }}')) throw new Error('Unexpected assignment: ' + field);
    const original = matches[0].value.slice(4, -3);
    matches[0].value = `={{ $('${CLAIM}').isExecuted ? $('${CLAIM}').first().json.${field} : (${original}) }}`;
  }
  const claim = {name:CLAIM,type:'n8n-nodes-base.httpRequest',typeVersion:reader.typeVersion,position:[poll.position[0]+160,poll.position[1]+240],
    parameters:{method:'POST',url:CLAIM_URL,authentication:'genericCredentialType',genericAuthType:'httpTemplatedCustomAuth',options:{timeout:10000,redirect:{redirect:{followRedirects:false}},response:{response:{responseFormat:'json'}}}},
    credentials:{httpTemplatedCustomAuth:claimCredential}};
  const due = {name:DUE,type:'n8n-nodes-base.if',typeVersion:2.2,position:[trigger.position[0]+320,trigger.position[1]-120],
    parameters:{conditions:{options:{caseSensitive:true,leftValue:'',typeValidation:'strict',version:2},conditions:[{leftValue:dueExpression,rightValue:true,operator:{type:'boolean',operation:'equals'}}],combinator:'and'},options:{}}};
  const begin = {name:BEGIN,type:'n8n-nodes-base.httpRequest',typeVersion:reader.typeVersion,position:[trigger.position[0]+480,trigger.position[1]-120],
    parameters:{method:'POST',url:'https://3dprinta.shop/api/content-factory/schedule/begin',authentication:'genericCredentialType',genericAuthType:'httpTemplatedCustomAuth',sendBody:true,contentType:'json',specifyBody:'json',jsonBody:`={{ JSON.stringify({local_date:$('${CLAIM}').first().json.local_date,revision:$('${CLAIM}').first().json.revision}) }}`,options:{timeout:10000,redirect:{redirect:{followRedirects:false}},response:{response:{responseFormat:'json'}}}},
    credentials:{httpTemplatedCustomAuth:claimCredential}};
  const won = {name:WON,type:'n8n-nodes-base.if',typeVersion:2.2,position:[trigger.position[0]+640,trigger.position[1]-120],
    parameters:{conditions:{options:{caseSensitive:true,leftValue:'',typeValidation:'strict',version:2},conditions:[{leftValue:'={{ $json.begun === true }}',rightValue:true,operator:{type:'boolean',operation:'equals'}}],combinator:'and'},options:{}}};
  const isScheduled = name => ({name,type:'n8n-nodes-base.if',typeVersion:2.2,position:[trigger.position[0]+800,trigger.position[1]-120],
    parameters:{conditions:{options:{caseSensitive:true,leftValue:'',typeValidation:'strict',version:2},conditions:[{leftValue:`={{ $('${CLAIM}').isExecuted }}`,rightValue:true,operator:{type:'boolean',operation:'equals'}}],combinator:'and'},options:{}}});
  const finish = {...begin,name:FINISH,parameters:{...begin.parameters,url:'https://3dprinta.shop/api/content-factory/schedule/finish'}};
  const occupiedScheduled = {...isScheduled(OCCUPIED_SCHEDULED),position:[queueCheck.position[0]+460,queueCheck.position[1]+240]};
  const skip = {...begin,name:SKIP_EXISTING,position:[queueCheck.position[0]+680,queueCheck.position[1]+240],
    parameters:{...begin.parameters,url:'https://3dprinta.shop/api/content-factory/schedule/skip'}};
  const generationPoll = {name:GENERATION_POLL,type:poll.type,typeVersion:poll.typeVersion,position:[poll.position[0],poll.position[1]+400],parameters:JSON.parse(JSON.stringify(poll.parameters))};
  return [
    {type:'addNode',node:generationPoll}, {type:'addNode',node:claim}, {type:'addNode',node:due}, {type:'addNode',node:begin}, {type:'addNode',node:won},
    {type:'addNode',node:isScheduled(SCHEDULED)}, {type:'addNode',node:isScheduled(FINISH_GATE)}, {type:'addNode',node:finish},
    {type:'addNode',node:occupiedScheduled}, {type:'addNode',node:skip},
    {type:'setNodeDisabled',nodeName:TRIGGER,disabled:true},
    {type:'updateNodeParameters',nodeName:PLAN,parameters:params},
    {type:'updateNodeParameters',nodeName:QUEUE_CHECK,parameters:queueParams},
    {type:'addConnection',source:GENERATION_POLL,target:CLAIM},
    {type:'addConnection',source:CLAIM,target:DUE},
    {type:'addConnection',source:DUE,target:READER,sourceIndex:0},
    {type:'removeConnection',source:BUDGET,target:RESERVE,sourceIndex:0},
    {type:'addConnection',source:BUDGET,target:SCHEDULED,sourceIndex:0},
    {type:'addConnection',source:SCHEDULED,target:BEGIN,sourceIndex:0},
    {type:'addConnection',source:SCHEDULED,target:RESERVE,sourceIndex:1},
    {type:'addConnection',source:BEGIN,target:WON},
    {type:'addConnection',source:WON,target:RESERVE,sourceIndex:0},
    {type:'addConnection',source:DATE_FREE,target:OCCUPIED_SCHEDULED,sourceIndex:1},
    {type:'addConnection',source:OCCUPIED_SCHEDULED,target:SKIP_EXISTING,sourceIndex:0},
    {type:'addConnection',source:IMAGE_QUEUED,target:FINISH_GATE},
    {type:'addConnection',source:VIDEO_QUEUED,target:FINISH_GATE},
    {type:'addConnection',source:FINISH_GATE,target:FINISH,sourceIndex:0},
  ];
}
module.exports = {build, CLAIM, DUE, BEGIN, WON, SCHEDULED, FINISH_GATE, FINISH, READER, TRIGGER, POLL, GENERATION_POLL, PREPARE, PLAN, QUEUE_CHECK, DATE_FREE, OCCUPIED_SCHEDULED, SKIP_EXISTING, BUDGET, RESERVE, IMAGE_QUEUED, VIDEO_QUEUED, CLAIM_URL, dueExpression};
