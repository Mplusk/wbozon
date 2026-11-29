'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {makeOperations, resolveSelection, modelExpression} = require('./model-selection.cjs');

test('Google URI variants yield only a file ID while preserving the video request, polling and download', () => {
  const expression = "={{ String(($json.steps || []).filter(s => s.type === 'model_output').flatMap(s => s.content || []).find(c => c.type === 'video')?.uri || $json.output_video?.uri || '').match(/^https:\\/\\/generativelanguage\\.googleapis\\.com\\/v1beta\\/files\\/([A-Za-z0-9_-]+)(?::download(?:\\?[^#]*)?)?$/)?.[1] || '' }}";
  const poll = {name:'poll_started_at', value:'={{ $now.toISO() }}'};
  const request = "={{ JSON.stringify({model: 'gemini-omni-1.2-flash', response_format:{type:'video',delivery:'uri'}}) }}";
  const base = 'https://generativelanguage.googleapis.com/v1beta/files/';
  const download = "={{ '" + base + "' + $('Временная ссылка на видео').first().json.video_file_id + ':download?alt=media' }}";
  const triggers = ['Ручной запуск', 'Генерация — 10:00 МСК'];
  const model = (name, value) => ({name, parameters:{modelId:{mode:'id', value}}});
  const graph = {
    id:'zWAbNcKhgzOX2PZq', active:true, versionId:'published', activeVersionId:'published',
    nodeGroups:[{id:'cf-group-2',name:'Создание изображения',nodeNames:['Gemini — изображение']}],
    connections:{...Object.fromEntries(triggers.map(name => [name,{main:[[{node:'Товар'}]]}])),
      'Получить фото товара':{main:[[{node:'Gemini — изображение'}]]},
      'Gemini — изображение':{main:[[{node:'Привести изображение к JPEG'}],[{node:'Изображение отклонено'}]]}},
    nodes:[...triggers.map(name => ({name, position:[0,80]})),
      {...model('OpenAI — идея и текст','gpt-5.4-mini'),type:'@n8n/n8n-nodes-langchain.openAi',typeVersion:2.3,
        credentials:{openAiApi:{id:'test-openai',name:'test'}}},
      {name:'Gemini — изображение',parameters:{prompt:'test product reference',
        modelId:{value:'models/gemini-3.1-flash-image'},options:{binaryPropertyOutput:'edited'}}},
      {name:'Привести изображение к JPEG',parameters:{dataPropertyName:'edited'}},
      {name:'Gemini Omni — видео',parameters:{jsonBody:request}},
      {name:'Временная ссылка на видео',parameters:{assignments:{assignments:[{name:'video_file_id',value:expression},poll]}}},
      {name:'Google — скачать видео',parameters:{url:download}}],
  };
  const ops = makeOperations(graph);
  const edit = ops.find(op => op.node?.id === 'cf-i-openai-edit').node;
  assert.deepEqual(edit.parameters.images,{values:[{binaryPropertyName:'data'}]});
  assert.equal(edit.parameters.prompt,'test product reference');
  assert.equal(edit.parameters.modelId.value,modelExpression('image'));
  assert.equal(edit.credentials.openAiApi.id,'test-openai');
  const selector = ops.find(op => op.node?.id === 'cf-i-provider-switch').node;
  const [condition] = selector.parameters.conditions.conditions;
  assert.deepEqual(condition,{leftValue:modelExpression('image'),rightValue:'gpt-image-',operator:{type:'string',operation:'startsWith'}});
  assert.deepEqual(ops.filter(op => op.type === 'addConnection' && op.source === selector.name).map(op=>[op.sourceIndex || 0,op.target]),
    [[0,edit.name],[1,'Gemini — изображение']]);
  assert.equal(ops.find(op => op.nodeName === 'Привести изображение к JPEG').value,'data');
  assert.equal(ops.find(op => op.nodeName === 'Gemini — изображение' && op.path === '/options').value.binaryPropertyOutput,'data');
  assert.ok(ops.filter(op=>op.type === 'setNodeParameter').every(op=>op.path.startsWith('/')));
  assert.deepEqual(ops.filter(op => op.source === edit.name).map(op=>op.target),['Привести изображение к JPEG','Изображение отклонено']);
  const assignment = ops.find(op => op.nodeName === 'Временная ссылка на видео');
  assert.equal(assignment.path, '/assignments/assignments');
  assert.deepEqual(assignment.value[1], poll);
  const evaluate = (expr, context) => Function(...Object.keys(context), 'return (' + expr.slice(3,-2) + ')')(...Object.values(context));
  const getId = response => evaluate(assignment.value[0].value, {$json:response});
  const create = ops.find(op => op.nodeName === 'Gemini Omni — видео');
  const reader = () => ({first:() => ({json:{models:{video:'gemini-omni-test'}}})});
  assert.deepEqual(JSON.parse(evaluate(create.value, {$:reader})), {model:'gemini-omni-test',response_format:{type:'video',delivery:'uri'}});
  assert.equal(ops.some(op => op.nodeName === 'Google — скачать видео' || op.nodeName === 'Google — статус видео'), false);

  for (const uri of ['files/abc-123', base+'abc-123', base+'abc-123:download?alt=media']) {
    assert.equal(getId({steps:[{type:'model_output',content:[{type:'video',uri}]}]}), 'abc-123');
    const id = getId({output_video:{uri}});
    assert.equal(id, 'abc-123');
    assert.equal(evaluate(download, {$:() => ({first:() => ({json:{video_file_id:id}})})}), base+'abc-123:download?alt=media');
  }
  for (const uri of ['https://other.example/v1beta/files/abc','https://generativelanguage.googleapis.com.evil/v1beta/files/abc',
                     '//other.example/files/abc','files/abc/../def','files/abc%2fdef','files/abc#fragment', 'files/']) {
    assert.equal(getId({output_video:{uri}}), '');
  }
});

test('owner selection works with either image provider and a blank video', () => {
  const selection = {revision:'a'.repeat(64),models:{text:'gpt-6.2-sol',image:'gpt-image-2.6-sunburst',video:null}};
  assert.deepEqual(resolveSelection(selection).models,{...selection.models,video:'gemini-omni-1.2-flash'});
  selection.models.image = 'models/gemini-3.1-flash-image';
  assert.equal(resolveSelection(selection).models.image,selection.models.image);
  selection.models.image = 'gpt-6.2-sol';
  assert.throws(()=>resolveSelection(selection),/image/);
});
