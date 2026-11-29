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
    image: /^models\/(?:gemini-[a-z0-9._-]*image[a-z0-9._-]*|nano-banana[a-z0-9._-]*)$/,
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
    ops.push({type:'setNodeParameter',nodeName:node.name,path:'modelId',value:{__rl:true,mode:'id',value:modelExpression(kind)}});
  }
  ops.push({type:'setNodeParameter',nodeName:video.name,path:'jsonBody',
    value:body.replace(oldVideo,()=>"model: $('"+guardName+"').first().json.models.video")});
  return ops;
}

module.exports = {readerNodes, resolveSelection, makeOperations, modelExpression};
