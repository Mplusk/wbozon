'use strict';

// Produce an atomic MCP update for the three reviewed live graph revisions.
// This module does not execute workflows or publish a draft.
const fs = require('node:fs');
const {CLAIM, BEGIN, FINISH, SKIP_EXISTING, PLAN, QUEUE_CHECK, READER} = require('./schedule-runtime.cjs');
const LEGACY = '17841424373107722';
const TIMER = 'Instagram — проверять подключения';
const PENDING = 'Взять профиль на проверку';
const HAS_PENDING = 'Есть профиль на проверку?';
const PROFILE = 'Meta — проверить профиль';
const QUOTA = 'Meta — проверить доступ к публикации';
const RESULT = 'Сохранить проверку профиля';
const POLLER = [TIMER, PENDING, HAS_PENDING, PROFILE, QUOTA, RESULT];
const ORIGIN = 'https://3dprinta.shop/api/content-factory/';
const GRAPH = 'https://graph.facebook.com/v26.0/';
const META_TYPE = 'httpTemplatedCustomAuth';
const SNAPSHOT = `={{ $('${PLAN}').first().json.instagram_account_id }}`;
const scheduleInput = `$('${CLAIM}').first().json`;
const originalBody = `={{ JSON.stringify({local_date:${scheduleInput}.local_date,revision:${scheduleInput}.revision}) }}`;
const scheduleBody = `={{ JSON.stringify({local_date:${scheduleInput}.local_date,revision:${scheduleInput}.revision,instagram_account_id:${scheduleInput}.instagram_account_id}) }}`;

// Embedded in n8n expressions as well as exercised by tests. Do not coerce a
// numeric Graph ID: a rounded JS Number could identify a different account.
function accountId(value) {
  if (typeof value !== 'string' || !/^[1-9][0-9]{0,31}$/.test(value)) {
    throw new Error('Некорректный ID аккаунта Instagram');
  }
  return value;
}

function verificationResult(pending, profile, quota) {
  const username = profile?.username;
  const usage = quota?.data?.[0]?.quota_usage;
  const managed = typeof username === 'string' && /^[A-Za-z0-9._]{1,30}$/.test(username) &&
    profile.id === pending.instagram_account_id && !profile.error && !quota?.error &&
    Array.isArray(quota?.data) && quota.data.length === 1 && Number.isSafeInteger(usage) && usage >= 0;
  const denied = [profile, quota].some(response => {
    const error = response?.error;
    return error && !error.is_transient && [10, 100, 200, 803].includes(error.code);
  });
  return {instagram_account_id: pending.instagram_account_id, nonce: pending.nonce,
    status: managed ? 'verified' : denied ? 'denied' : 'error', username: managed ? username : ''};
}

function required(value, message) {
  if (!value) throw new Error(message);
}

function one(workflow, name, type) {
  const found = workflow.nodes.filter(node => node.name === name);
  required(found.length === 1 && found[0].type === 'n8n-nodes-base.' + type && !found[0].disabled, 'Unexpected node: ' + name);
  return found[0];
}

function guardVersion(workflow, id, version) {
  required(workflow?.id === id && workflow.active === true && workflow.versionId === version &&
    workflow.activeVersionId === version, 'Workflow changed: ' + id);
}

function build(main, prepare, publish) {
  guardVersion(main, 'zWAbNcKhgzOX2PZq', '4b198371-8a35-49f9-a055-771612834764');
  guardVersion(prepare, 'ayVf8TvkBSE4Z6VS', '37ee0dea-a1cf-4256-9813-ccbab16d0994');
  guardVersion(publish, 'tdjFrTTvkGl42fjm', 'f14e2357-eeb1-4f35-b0e7-979086e362f8');
  const create = one(prepare, 'Meta — создать контейнер', 'httpRequest');
  const status = one(publish, 'Meta — статус контейнера', 'httpRequest');
  const send = one(publish, 'Meta — опубликовать', 'httpRequest');
  for (const worker of [create, status, send]) {
    required(worker.credentials?.[META_TYPE]?.id === '13Uj0IpN21zaZk8a' &&
      worker.parameters.genericAuthType === META_TYPE && worker.parameters.authentication === 'genericCredentialType',
    'Worker credential changed');
  }
  required(create.parameters.url === `={{ '${GRAPH}' + $json.instagram_account_id + '/media' }}` &&
    status.parameters.url === `={{ '${GRAPH}' + $json.container_id }}` &&
    send.parameters.url === `={{ '${GRAPH}' + $('Заблокировать обработку').first().json.instagram_account_id + '/media_publish' }}` &&
    send.parameters.bodyParameters?.parameters?.[0]?.value === "={{ $('Заблокировать обработку').first().json.container_id }}",
  'Queue destination or container binding changed');
  required(!main.nodes.some(n => POLLER.includes(n.name)), 'Verification branch already exists');
  const ops = [];
  function change(name, type, edit) {
    const original = one(main, name, type);
    const parameters = structuredClone(original.parameters);
    edit(parameters);
    ops.push({type:'updateNodeParameters', nodeName:name, parameters});
    return original;
  }
  const claim = one(main, CLAIM, 'httpRequest');
  required(claim.credentials?.[META_TYPE]?.id === 'cfSchedClaimV01', 'Scheduler credential changed');
  for (const [name, url] of [[READER, 'selected-models'], [CLAIM, 'schedule/claim']]) {
    change(name, 'httpRequest', p => {
      required(p.url === ORIGIN + url && !p.sendHeaders && !p.headerParameters, 'Unexpected authenticated reader');
      p.sendHeaders = true;
      p.headerParameters = {parameters:[{name:'X-Content-Factory-Accounts', value:'1'}]};
    });
  }
  change(PLAN, 'set', p => {
    const entries = p.assignments?.assignments;
    required(Array.isArray(entries) && !entries.some(x => x.name === 'instagram_account_id'), 'Plan changed');
    const selected = `$('${CLAIM}').isExecuted ? ${scheduleInput} : $('${READER}').first().json`;
    entries.push({id:'cf-instagram-target', name:'instagram_account_id', type:'string',
      value:`={{ (${accountId.toString()})((${selected}).instagram_account_id) }}`});
  });
  change(QUEUE_CHECK, 'dataTable', p => {
    const [account, start, end] = p.filters.conditions;
    required(p.dataTableId?.value === 'IeU0DQdy1Qq33yxz' && p.operation === 'get' &&
      p.matchType === 'allConditions' && p.filters.conditions.length === 3 &&
      account.keyName === 'instagram_account_id' && account.condition === 'eq' && account.keyValue === LEGACY &&
      start.keyName === 'scheduled_at' && start.condition === 'gte' && end.keyName === 'scheduled_at' && end.condition === 'lt',
    'Unexpected queue guard');
    account.keyValue = SNAPSHOT;
  });
  for (const name of ['В очередь — изображение', 'В очередь — видео']) {
    change(name, 'dataTable', p => {
      required(p.dataTableId?.value === 'IeU0DQdy1Qq33yxz' && p.operation === 'insert' &&
        p.columns?.value?.instagram_account_id === LEGACY, 'Queue mapping changed');
      p.columns.value.instagram_account_id = SNAPSHOT;
    });
  }
  for (const name of [BEGIN, FINISH, SKIP_EXISTING]) {
    change(name, 'httpRequest', p => {
      required(p.jsonBody === originalBody, 'Schedule binding changed');
      p.jsonBody = scheduleBody;
    });
  }

  const newNodes = [];
  function add(name, type, typeVersion, parameters, credentials) {
    newNodes.push({name, type:'n8n-nodes-base.' + type, typeVersion,
      position:[newNodes.length * 240, 1632], parameters, ...(credentials ? {credentials} : {})});
  }
  const options = {timeout:10000, redirect:{redirect:{followRedirects:false}}, response:{response:{responseFormat:'json'}}};
  function portalPost(suffix, jsonBody) {
    return {method:'POST', url:ORIGIN + 'accounts/' + suffix, authentication:'genericCredentialType',
      genericAuthType:META_TYPE, sendBody:true, contentType:'json', specifyBody:'json', jsonBody, options};
  }
  add(TIMER, 'scheduleTrigger', 1.3, {rule:{interval:[{field:'cronExpression', expression:'2-59/5 * * * *'}]}});
  add(PENDING, 'httpRequest', 4.5, portalPost('pending','{}'), claim.credentials);
  const has = `={{ (() => {
    if ($json.pending === false) return false;
    if ($json.pending !== true || typeof $json.nonce !== 'string' || !/^[A-Za-z0-9_-]{43}$/.test($json.nonce)) throw new Error('Некорректный запрос проверки профиля');
    return Boolean((${accountId.toString()})($json.instagram_account_id));
  })() }}`;
  add(HAS_PENDING, 'if', 2.2, {conditions:{options:{caseSensitive:true,leftValue:'',typeValidation:'strict',version:2},
    conditions:[{leftValue:has,rightValue:true,operator:{type:'boolean',operation:'equals'}}],combinator:'and'},options:{}});
  const leased = `$('${PENDING}').first().json`;
  for (const [name, path, fields] of [[PROFILE, '', 'id,username'], [QUOTA, '/content_publishing_limit', 'quota_usage']]) {
    add(name, 'httpRequest', 4.5, {method:'GET', url:`={{ '${GRAPH}' + ${leased}.instagram_account_id + '${path}' }}`,
      authentication:'genericCredentialType', genericAuthType:META_TYPE, sendQuery:true,
      queryParameters:{parameters:[{name:'fields', value:fields}]},
      options:{...options,response:{response:{responseFormat:'json', neverError:true}}}}, create.credentials);
  }
  const resultBody = `={{ JSON.stringify((${verificationResult.toString()})(${leased}, $('${PROFILE}').first().json, $json)) }}`;
  add(RESULT, 'httpRequest', 4.5, portalPost('result', resultBody), claim.credentials);
  ops.push(...newNodes.map(node => ({type:'addNode', node})));
  for (const name of [PROFILE, QUOTA]) {
    ops.push({type:'setNodeSettings', nodeName:name, settings:{onError:'continueRegularOutput'}});
  }
  for (let index = 1; index < POLLER.length; index++) {
    ops.push({type:'addConnection', source:POLLER[index-1], target:POLLER[index]});
  }
  ops.push({type:'addNodeGroup', name:'Подключение Instagram', nodeNames:POLLER.slice(1),
    description:'Проверяет новый профиль из кабинета и доступ приложения Meta к публикации.'});
  return ops;
}

module.exports = {build, accountId, verificationResult, POLLER, SNAPSHOT, scheduleBody};
if (require.main === module) {
  const inputs = process.argv.slice(2);
  if (inputs.length !== 3) throw new Error('Expected three workflow JSON files: main, prepare, publish');
  const graphs = inputs.map(path => JSON.parse(fs.readFileSync(path, 'utf8').replace(/^\uFEFF/, '')));
  process.stdout.write(JSON.stringify(build(...graphs)));
}
