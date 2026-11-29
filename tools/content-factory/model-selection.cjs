'use strict';

const sourceName = 'Модели из кабинета';
const guardName = 'Проверить выбор моделей';
const credentials = {httpHeaderAuth: {id: 'cfModelReaderV01', name: '3dprinta - selected model IDs'}};
const url = 'https://3dprinta.shop/api/content-factory/selected-models';

function resolveSelection(input) {
  if (!input || !/^[a-f0-9]{64}$/.test(input.revision) ||
      !input.models || Array.isArray(input.models) ||
      Object.keys(input.models).sort().join(',') !== 'image,text,video') {
    throw new Error('Некорректная версия настроек моделей в кабинете');
  }
  const models = {...input.models};
  const formats = {
    text: /^(?:gpt-[a-z0-9]|o[1-9])[a-z0-9._-]*$/,
    image: /^(?:gpt-image-[a-z0-9][a-z0-9._-]*|models\/(?:gemini-[a-z0-9._-]*image[a-z0-9._-]*|nano-banana[a-z0-9._-]*))$/,
    video: /^gemini-omni-[a-z0-9][a-z0-9._-]*$/,
  };
  const defaults = {text: 'gpt-5.4-mini', image: 'models/gemini-3.1-flash-image', video: 'gemini-omni-1.2-flash'};
  for (const [kind, format] of Object.entries(formats)) {
    if (models[kind] === null) models[kind] = defaults[kind];
    if (typeof models[kind] !== 'string' || models[kind].length > 80 || !format.test(models[kind]) ||
        /sk-|aiza/i.test(models[kind]) || (kind === 'text' && /image|audio|realtime|transcribe|tts|embedding|moderation/.test(models[kind]))) {
      throw new Error('Неподдерживаемая модель в настройках ' + kind);
    }
  }
  return {models, revision: input.revision};
}

function readerNodes() {
  return [
    {id:'cf-model-read-v1', name:sourceName, type:'n8n-nodes-base.httpRequest', typeVersion:4.5,
     position:[-216,96], credentials, parameters:{
       method:'GET', url, authentication:'genericCredentialType', genericAuthType:'httpHeaderAuth',
       options:{timeout:10000,redirect:{redirect:{followRedirects:false}},
                response:{response:{responseFormat:'json'}}}
     }},
    {id:'cf-model-guard-v1', name:guardName, type:'n8n-nodes-base.code', typeVersion:2,
     position:[0,96], parameters:{mode:'runOnceForAllItems',language:'javaScript',
       jsCode:resolveSelection.toString()+'\nreturn [{json:resolveSelection($input.first().json)}];'}},
  ];
}

function modelExpression(kind) {
  return "={{ $('" + guardName + "').first().json.models." + kind + " }}";
}

function imageProviderOperations(workflow, text, image) {
  const photo = 'Получить фото товара';
  const convert = 'Привести изображение к JPEG';
  const reject = 'Изображение отклонено';
  const route = 'Изображение через OpenAI?';
  const openai = 'OpenAI — изображение';
  const next = name => (workflow.connections[name]?.main || []).map(branch => branch.map(link => link.node).join(',')).join('|');
  const converter = workflow.nodes.find(node => node.name === convert);
  if (next(photo) !== image.name || next(image.name) !== convert + '|' + reject ||
      image.parameters.options?.binaryPropertyOutput !== 'edited' || converter?.parameters.dataPropertyName !== 'edited' ||
      !text.credentials?.openAiApi || !image.parameters.prompt) throw new Error('Image workflow changed');
  const selector = {id:'cf-i-provider-switch', name:route, type:'n8n-nodes-base.if', typeVersion:2.2,
    position:[2896,-320], parameters:{conditions:{options:{caseSensitive:true,leftValue:'',typeValidation:'strict',version:2},
      conditions:[{leftValue:modelExpression('image'),rightValue:'gpt-image-',operator:{type:'string',operation:'startsWith'}}],
      combinator:'and'},options:{}}};
  const edit = {id:'cf-i-openai-edit', name:openai, type:text.type, typeVersion:text.typeVersion,
    credentials:{openAiApi:text.credentials.openAiApi}, position:[3120,-432],
    parameters:{resource:'image',operation:'edit',modelId:{__rl:true,mode:'id',value:modelExpression('image')},
      images:{values:[{binaryPropertyName:'data'}]},prompt:image.parameters.prompt,
      size:'1024x1536',n:1,responseFormat:'b64_json',options:{}}};
  return [
    {type:'addNode',node:selector}, {type:'addNode',node:edit},
    {type:'setNodeSettings',nodeName:openai,settings:{onError:'continueErrorOutput'}},
    {type:'setNodeParameter',nodeName:convert,path:'/dataPropertyName',value:'data'},
    {type:'setNodeParameter',nodeName:image.name,path:'/options',value:{...image.parameters.options,binaryPropertyOutput:'data'}},
    {type:'removeConnection',source:photo,target:image.name}, {type:'addConnection',source:photo,target:route},
    {type:'addConnection',source:route,target:openai}, {type:'addConnection',source:route,sourceIndex:1,target:image.name},
    {type:'addConnection',source:openai,target:convert}, {type:'addConnection',source:openai,sourceIndex:1,target:reject},
  ];
}

function videoFileAssignments(node) {
  const assignments = node.parameters.assignments?.assignments;
  if (!Array.isArray(assignments)) throw new Error('Missing generated video file assignments');
  const ids = assignments.filter(field => field.name === 'video_file_id');
  // Keep the existing extraction of the result part. Accept the Files API's
  // resource name as well as its own HTTPS URL, and return only the file ID.
  const oldPrefix = '^https:\\/\\/generativelanguage\\.googleapis\\.com\\/v1beta\\/files\\/';
  const newPrefix = '^(?:https:\\/\\/generativelanguage\\.googleapis\\.com\\/v1beta\\/)?files\\/';
  if (ids.length !== 1 || typeof ids[0].value !== 'string' || ids[0].value.split(oldPrefix).length !== 2) {
    throw new Error('Generated video ID expression changed');
  }
  return assignments.map(field => field === ids[0] ? {...field, value:field.value.replace(oldPrefix, newPrefix)} : field);
}

function makeOperations(workflow) {
  const graph = workflow.nodes;
  const existing = name => {
    const nodes = graph.filter(n => n.name === name);
    if (nodes.length !== 1) throw new Error('Unexpected workflow node: ' + name);
    return nodes[0];
  };
  const triggers = ['Ручной запуск', 'Генерация — 10:00 МСК'];
  if (workflow.id !== 'zWAbNcKhgzOX2PZq' || !workflow.active || workflow.versionId !== workflow.activeVersionId ||
      graph.some(n => n.name === sourceName || n.name === guardName)) throw new Error('Workflow version or reader state changed');
  for (const name of triggers) {
    const edges = workflow.connections[name]?.main;
    if (edges?.length !== 1 || edges[0].length !== 1 || edges[0][0].node !== 'Товар') throw new Error('Generation entry changed');
  }
  const text = existing('OpenAI — идея и текст');
  const image = existing('Gemini — изображение');
  const video = existing('Gemini Omni — видео');
  const body = video.parameters.jsonBody;
  const oldVideo = "model: 'gemini-omni-1.2-flash'";
  if (text.parameters.modelId?.value !== 'gpt-5.4-mini' || image.parameters.modelId?.value !== 'models/gemini-3.1-flash-image' ||
      typeof body !== 'string' || body.split(oldVideo).length !== 2) throw new Error('Generation models changed');
  const ops = readerNodes().map(node=>({type:'addNode',node}));
  for (const name of triggers) {
    ops.push({type:'removeConnection',source:name,target:'Товар'},
             {type:'setNodePosition',nodeName:name,position:[-440,existing(name).position[1]]},
             {type:'addConnection',source:name,target:sourceName});
  }
  ops.push({type:'addConnection',source:sourceName,target:guardName},{type:'addConnection',source:guardName,target:'Товар'});
  for (const [node,kind] of [[text,'text'],[image,'image']]) {
    ops.push({type:'setNodeParameter',nodeName:node.name,path:'/modelId',value:{__rl:true,mode:'id',value:modelExpression(kind)}});
  }
  ops.push({type:'setNodeParameter',nodeName:video.name,path:'/jsonBody',
    value:body.replace(oldVideo,()=>"model: $('"+guardName+"').first().json.models.video")});
  const file = existing('Временная ссылка на видео');
  ops.push({type:'setNodeParameter',nodeName:file.name,path:'/assignments/assignments',value:videoFileAssignments(file)});
  ops.push(...imageProviderOperations(workflow,text,image));
  const additions = {'cf-group-1':[sourceName,guardName], 'cf-group-2':['Изображение через OpenAI?', 'OpenAI — изображение']};
  const groups = workflow.nodeGroups.map(group => additions[group.id] ?
    {...group,nodeNames:[...group.nodeNames,...additions[group.id]]} : group);
  ops.push({type:'setNodeGroups',nodeGroups:groups});
  return ops;
}

module.exports = {readerNodes, resolveSelection, makeOperations, modelExpression};
