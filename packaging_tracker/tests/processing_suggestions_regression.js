const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const source = fs.readFileSync('static/app.js', 'utf8');
const start = source.indexOf('async function renderProcessing()');
const end = source.indexOf('\nfunction renderFinance()', start);
assert(start >= 0 && end > start);
const rows = [
  {row:2,sku:'001',name:'Один',packaging:'Коробка A',message:'Проверьте',linkable:true,table_packaging_id:10},
  {row:3,sku:'002',name:'Два',packaging:'Коробка B',message:'Проверьте',linkable:true,table_packaging_id:20},
  {row:4,sku:'003',name:'Три',packaging:'?',message:'Не найдено',linkable:true,table_packaging_id:null},
];
const selects = rows.map((_,i)=>({dataset:{processing:String(i)},value:['10','20',''][i]}));
const checks = rows.map((_,i)=>({dataset:{selectProcessing:String(i)},checked:false}));
const buttons = rows.map((_,i)=>({dataset:{confirmProcessing:String(i)}}));
const tableRows = rows.map((_,i)=>({dataset:{processingRow:String(i)},hidden:false,querySelector:()=>checks[i]}));
const filters = ['sku','name','packaging','message','chosen'].map(key=>({dataset:{processingFilter:key},value:''}));
const nodes = new Map();
function node(key){if(!nodes.has(key))nodes.set(key,{innerHTML:'',value:''});return nodes.get(key);}
const document = {
  querySelectorAll: selector => selector==='[data-processing]'?selects:selector==='[data-confirm-processing]'?buttons:selector==='[data-select-processing]'?checks:selector==='[data-select-processing]:checked'?checks.filter(x=>x.checked):selector==='[data-processing-row]'?tableRows:selector==='[data-processing-filter]'?filters:[],
  querySelector: selector => selector.startsWith('[data-processing-row=')?tableRows[Number(selector.match(/\d+/)[0])]:selects[Number(selector.match(/\d+/)[0])],
};
const calls=[],messages=[];
const context={state:{dashboard:[{id:10,name:'Коробка A'},{id:20,name:'Коробка B'}]},document,
  $:node,head:()=>{},can:p=>p==='processing_edit',esc:x=>String(x??''),table:(_,html)=>html,
  json:async()=>({unmatched:rows}),api:async(_,opts)=>calls.push(opts.body),refresh:async()=>{},render:async()=>{},toast:x=>messages.push(x)};
vm.createContext(context);vm.runInContext(source.slice(start,end),context);
(async()=>{
  await context.renderProcessing();
  assert(node('#workspace').innerHTML.includes('Предложение из таблицы'));
  assert(node('#workspace').innerHTML.includes('После сохранения связей обновите планы'));
  assert(node('#workspace').innerHTML.includes('value="10" selected'));
  await node('#processing-save').onclick();
  assert.strictEqual(calls.length,0); // Untouched proposals must never be saved implicitly.
  await buttons[0].onclick();
  assert.deepStrictEqual(JSON.parse(JSON.stringify(calls[0])),[{sku:'001',name:'Один',packaging_id:10,no_packaging:false,expected_packaging_id:null}]);
  checks[1].checked=true;
  await node('#processing-confirm-selected').onclick();
  assert.strictEqual(calls.length,2);
  assert.strictEqual(calls[1][0].sku,'002');
  checks[2].checked=true;
  await node('#processing-confirm-selected').onclick();
  assert.strictEqual(calls.length,2); // One missing suggestion blocks the whole batch.
  checks[2].checked=false;
  selects[1].value='10'; selects[1].onchange();
  await node('#processing-confirm-selected').onclick();
  assert.strictEqual(calls.length,2); // Changed selections are not confirmed as suggestions.
  await node('#processing-save').onclick();
  assert.strictEqual(calls[2][0].packaging_id,10);
  assert(messages.some(x=>x.includes('неизменённое предложение')));
  await context.renderProcessing();
  checks.forEach(x=>{x.checked=false;});
  const packageFilter=filters.find(x=>x.dataset.processingFilter==='packaging');
  packageFilter.value='КОРОБКА B';packageFilter.oninput();
  assert.deepStrictEqual(tableRows.map(x=>x.hidden),[true,false,true]);
  node('#processing-select-all').onchange({target:{checked:true}});
  assert.deepStrictEqual(checks.map(x=>x.checked),[false,true,false]);
  selects[1].value='20';
  await node('#processing-confirm-selected').onclick();
  assert.strictEqual(calls.length,4);
  assert.strictEqual(calls[3].length,1);
  assert.strictEqual(calls[3][0].sku,'002');
  const skuFilter=filters.find(x=>x.dataset.processingFilter==='sku');
  skuFilter.value='001';skuFilter.oninput();
  assert.deepStrictEqual(tableRows.map(x=>x.hidden),[true,true,true]);
  assert.strictEqual(checks[1].checked,false);
  node('#processing-filter-reset').onclick();
  assert.deepStrictEqual(tableRows.map(x=>x.hidden),[false,false,false]);
  checks.forEach(x=>{x.checked=false;});
  selects[0].value='20';selects[0].onchange();
  skuFilter.value='002';skuFilter.oninput();
  await node('#processing-save').onclick();
  assert.strictEqual(calls.length,4);
  assert(messages.some(x=>x.includes('скрытые строки')));
  node('#processing-filter-reset').onclick();
  await node('#processing-save').onclick();
  assert.strictEqual(calls.length,5);
  console.log('Suggested packaging requires explicit single or batch confirmation');
})().catch(err=>{console.error(err);process.exitCode=1;});
