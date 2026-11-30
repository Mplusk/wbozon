'use strict';
const assert = require('node:assert/strict');
const test = require('node:test');
const {chooseProduct,caption,KEY,CLAIM,READER} = require('./product-calendar.cjs');

const first = {product_key:'ozon:300023', marketplace:'Ozon', offer_id:'300023',marketplace_sku:'6453074399',
  product_name:'Настольный светильник',status:'pilot',verified_facts:'Проверено по карточке.',
  reference_image_url:'https://ir-20.ozone.ru/s3/reference.jpg'};
const second = {...first,product_key:'wb:fixture',product_name:'Кашпо',marketplace:'Wildberries',
  offer_id:'fixture',marketplace_sku:'99001',status:'active',reference_image_url:'https://basket-03.wbbasket.ru/ref.webp'};
const monday = {scheduled_at:'2026-11-30T12:00:00+03:00',media_type:'image'};
const friday = {scheduled_at:'2026-12-04T16:45:00+03:00',media_type:'reel'};
const manual = {product_key:first.product_key,manual_plan:monday};
const claim = {product_key:second.product_key,...friday};

test('scheduled lookup uses the job even when the manual profile points elsewhere', () => {
  const evaluate = Function('$','return (' + KEY.slice(3,-2) + ')');
  const context = values => name => ({isExecuted:Object.hasOwn(values,name),first:()=>({json:values[name]})});
  assert.equal(evaluate(context({[CLAIM]:claim,[READER]:manual})),second.product_key);
  assert.equal(evaluate(context({[READER]:manual})),first.product_key);
  assert.equal(chooseProduct([second],claim,true),second);
  assert.equal(chooseProduct([first],manual,false),first);
  assert.throws(()=>chooseProduct([second],manual,false));
  assert.throws(()=>chooseProduct([first],{...manual,manual_plan:null},false));
  assert.throws(()=>chooseProduct([second],{...claim,media_type:'carousel'},true));
});

test('lookup requires a single usable row and an HTTPS reference from an approved media host', () => {
  for (const rows of [[],[{}],[first,first],[first,{...first,status:'archived'}]]) {
    assert.throws(()=>chooseProduct(rows,manual,false));
  }
  for (const field of [{status:'archived'},{verified_facts:' '},{product_name:'a'.repeat(201)},
    {reference_image_url:'https://sidzen.shop.evil.test/a'},{reference_image_url:'http://ir.ozone.ru/x'},
    {reference_image_url:'https://127.0.0.1/a'},{reference_image_url:'https://sidzen.shop:443/a'},
    {reference_image_url:'https://x@sidzen.shop/a'},{reference_image_url:'https://sidzen.shop/a\\b'}]) {
    assert.throws(()=>chooseProduct([{...first,...field}],manual,false));
  }
  assert.throws(()=>chooseProduct([first],{...manual,product_key:' '},false));
});

test('purchase details follow the selected product and marketplace', () => {
  assert.match(caption('Идея',first),/sidzen\.shop.*300023\.\nНа Ozon:.*6453074399\./);
  assert.equal(caption('Идея',second),'Идея\n\nНа Wildberries: найдите по артикулу 99001.');
  assert.equal(caption('Идея',{...first,marketplace_sku:''}),'Идея');
  assert.equal(caption('Идея',{...first,marketplace:'иной'}),'Идея');
});
