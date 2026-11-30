'use strict';

const fs = require('node:fs');
const TABLE = 'zqJFSqVbdYPdfVLO';
const VERSION = '24946a8e-e9f9-4c9d-89e2-bae66b2f5887';
const PRODUCT = 'Товар';
const CHECK = 'Проверить карточку товара';
const PLAN = 'План публикации';
const READER = 'Модели из кабинета';
const CLAIM = 'Получить задачу по расписанию';
const SOURCE = `($('${CLAIM}').isExecuted ? $('${CLAIM}').first().json : $('${READER}').first().json)`;
const KEY = '={{ ' + SOURCE + '.product_key }}';
const REJECT = 'Видео отклонено — создать изображение';
const STOP = 'Видео отклонено';
const QUEUES = ['В очередь — изображение', 'В очередь — видео'];
const READERS = ['Получить фото товара', 'Фото товара', 'Фото для проверки изображения'];

// This function runs inside the workflow before reserving spend or fetching any URL.
function chooseProduct(rows, selection, scheduled) {
  const key = selection?.product_key;
  if (typeof key !== 'string' || !/^[A-Za-z0-9:_-]{1,100}$/.test(key) || rows.length !== 1) {
    throw new Error('Выбранная карточка отсутствует или ключ товара неоднозначен');
  }
  const item = rows[0];
  const nonblank = (value, limit) => typeof value === 'string' && value.trim().length > 0 &&
    [...value].length <= limit;
  const url = item.reference_image_url;
  const image = /^https:\/\/(?:[a-z0-9-]+\.)*(?:ozone\.ru|ozon\.ru|wbbasket\.ru|wbstatic\.net|wb\.ru|sidzen\.shop)\/.+/i;
  if (item.product_key !== key || !['pilot','active'].includes(item.status) ||
      !nonblank(item.product_name,200) || !nonblank(item.verified_facts,8000) ||
      typeof url !== 'string' || [...url].length > 2048 || !url.startsWith('https://') ||
      !image.test(url) || /[\\\s\x00-\x1f\x7f]/u.test(url)) {
    throw new Error('Карточка недоступна для генерации. Проверьте её статус, факты и фотографию');
  }
  const plan = scheduled ? selection : selection.manual_plan;
  if (!plan || !['image','reel'].includes(plan.media_type) || typeof plan.scheduled_at !== 'string' ||
      !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+03:00$/.test(plan.scheduled_at) ||
      !Number.isFinite(Date.parse(plan.scheduled_at))) {
    throw new Error('Для выбранного профиля нет подходящего дня и формата публикации');
  }
  return item;
}

function caption(draft, product) {
  const text = String(draft || '').slice(0,1900).trim();
  const sku = product.marketplace_sku;
  if (typeof sku !== 'string' || !/^[1-9][0-9]{0,31}$/.test(sku)) return text;
  const market = String(product.marketplace || '').trim().toLowerCase();
  const label = {ozon:'Ozon', wildberries:'Wildberries', wb:'Wildberries'}[market];
  if (!['Ozon','Wildberries'].includes(label)) return text;
  const shop = product.product_key === 'ozon:300023' && product.offer_id === '300023' && sku === '6453074399' ?
    'На sidzen.shop: найдите по артикулу 300023.\n' : '';
  return text + '\n\n' + shop + 'На ' + label + ': найдите по артикулу ' + sku + '.';
}

function build(workflow) {
  function requireState(value, message) { if (!value) throw new Error(message); }
  requireState(workflow.id === 'zWAbNcKhgzOX2PZq' && workflow.active &&
    workflow.versionId === VERSION && workflow.activeVersionId === VERSION,'Unexpected workflow revision');
  const ops = [];
  function modify(name, change) {
    const matches = workflow.nodes.filter(n => n.name === name);
    requireState(matches.length === 1 && !matches[0].disabled, 'Unexpected node: ' + name);
    const parameters = structuredClone(matches[0].parameters);
    change(parameters);
    ops.push({type:'updateNodeParameters',nodeName:name,parameters});
  }
  function disconnect(source, target) {
    const branches = workflow.connections[source]?.main;
    requireState(branches?.length === 1 && branches[0].length === 1 && branches[0][0].node === target,
      'Unexpected connection: ' + source);
    ops.push({type:'removeConnection',source,target});
  }
  for (const name of [CLAIM, READER, 'Получить блокировку бюджета', 'Подтвердить запуск по расписанию',
    'Снять блокировку бюджета', 'Подтвердить резерв бюджета']) {
    modify(name, p => {
      const headers = p.headerParameters?.parameters;
      requireState(p.sendHeaders && headers?.length === 1 && headers[0].name === 'X-Content-Factory-Accounts' &&
        headers[0].value === '2', 'Unexpected routing protocol');
      headers[0].value = '3';
    });
  }
  modify(PRODUCT, p => {
    const matches = p.filters?.conditions;
    requireState(p.operation === 'get' && p.dataTableId?.value === TABLE && p.limit === 1 &&
      matches?.length === 1 && matches[0].keyName === 'product_key' && matches[0].keyValue === 'ozon:300023',
      'Unexpected product lookup');
    matches[0].condition = 'eq';
    matches[0].keyValue = KEY;
    p.limit = 2;
    p.returnAll = false;
  });
  ops.push({type:'setNodeSettings',nodeName:PRODUCT,settings:{alwaysOutputData:true}});
  const jsCode = `const item = (${chooseProduct.toString()})($input.all().map(i => i.json), ${SOURCE}, $('${CLAIM}').isExecuted);\nreturn [{json:item}];`.replace(/\r\n/g,'\n');
  ops.push({type:'addNode',node:{name:CHECK,type:'n8n-nodes-base.code',typeVersion:2,position:[336,-72],
    parameters:{mode:'runOnceForAllItems',language:'javaScript',jsCode}}});
  disconnect(PRODUCT,PLAN);
  ops.push({type:'addConnection',source:PRODUCT,target:CHECK},{type:'addConnection',source:CHECK,target:PLAN});
  const group = workflow.nodeGroups.find(g => g.name === 'Товар и дата');
  requireState(group?.nodeNames.includes(PRODUCT) && group.nodeNames.includes(PLAN),'Unexpected product group');
  ops.push({type:'updateNodeGroup',groupName:group.name,nodeNames:[...group.nodeNames,CHECK]});
  modify(PLAN, p => {
    for (const field of ['scheduled_at','media_type']) {
      const item = p.assignments.assignments.find(a => a.name === field);
      requireState(item?.value.startsWith(`={{ $('${CLAIM}').isExecuted ? `),'Unexpected publication plan');
      item.value = `={{ ($('${CLAIM}').isExecuted ? $('${CLAIM}').first().json : $('${READER}').first().json.manual_plan).${field} }}`;
    }
  });
  for (const name of READERS) {
    modify(name, p => {
      requireState(p.url === "={{ $('Товар').first().json.reference_image_url }}", 'Unexpected photo source');
      p.options.redirect = {redirect:{followRedirects:false}};
    });
  }
  for (const name of ['Gemini — изображение','OpenAI — изображение']) {
    modify(name, p => {
      requireState(p.prompt.includes('оранжевый цвет светильника'),'Unexpected image instruction');
      p.prompt = p.prompt.replace('оранжевый цвет светильника','цвет товара с референсного фото');
    });
  }
  modify('Gemini Omni — видео', p => {
    requireState(p.jsonBody.includes('цвет реального светильника'),'Unexpected video instruction');
    p.jsonBody = p.jsonBody.replace('цвет реального светильника','цвет товара с референсного фото');
  });
  for (const name of ['Gemini — проверить изображение','Gemini — проверить видео',
    'Gemini — перепроверить видео','Gemini — финальная проверка видео']) {
    modify(name, p => {
      const source = name === 'Gemini — проверить изображение' ? 'Фото для проверки изображения' : 'Фото товара';
      const marker = "{inlineData:{mimeType:'image/jpeg',data:$('";
      requireState(p.jsonBody.includes(marker),'Unexpected reference photo MIME type');
      p.jsonBody = p.jsonBody.replace(marker, `{inlineData:{mimeType:$('${source}').first().binary.data.mimeType,data:$('`);
    });
  }
  for (const name of QUEUES) {
    modify(name, p => {
      requireState(p.columns.value.product_key === "={{ $('Товар').first().json.product_key }}",'Unexpected queue');
      p.columns.value.caption = `={{ (${caption.toString()})($('Сохранить черновик').first().json.caption_draft, $('Товар').first().json) }}`.replace(/\r\n/g,'\n');
    });
  }
  disconnect(REJECT,'Получить фото товара');
  modify(REJECT, p => {
    const imageFailure = workflow.nodes.find(n => n.name === 'Изображение отклонено').parameters;
    requireState(imageFailure.columns.value.status === 'needs_attention' && p.columns.value.format === 'image',
      'Unexpected rejection handling');
    p.columns = structuredClone(imageFailure.columns);
  });
  ops.push({type:'renameNode',oldName:REJECT,newName:STOP});
  return ops;
}

module.exports = {build,caption,chooseProduct,KEY,READER,CLAIM,TABLE,CHECK,STOP,PLAN,VERSION};
if (require.main === module) {
  const file = fs.readFileSync(process.argv[2],'utf8').replace(/^\uFEFF/,'');
  process.stdout.write(JSON.stringify(build(JSON.parse(file))));
}
