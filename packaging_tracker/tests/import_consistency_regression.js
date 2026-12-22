const fs=require('fs');
const vm=require('vm');
const assert=require('assert');
const source=fs.readFileSync('static/app.js','utf8');
const start=source.indexOf('async function importPreview('),end=source.indexOf('\nfunction orderExportForm(',start);
assert(start>=0&&end>start);
const nodes={'#apply-import':{}};
let lastPath='',previews=0,stale=false;
class FormDataStub{append(_key,_value){}}
const context={state:{dashboard:[]},today:()=> '2026-03-10',FormData:FormDataStub,esc:x=>String(x??''),buttons:x=>x,
  json:async()=>{previews++;return {changes:[],issues:[],unmatched:[],conflicts:[],skipped:[],source_hash:'preview123'};},
  api:async(path)=>{lastPath=path;if(stale)throw new Error('Файл или данные изменились после предварительного просмотра; проверьте их заново');},
  modal:()=>{},$:selector=>nodes[selector]||null,toast:()=>{},closeModal:()=>{},refresh:async()=>{},render:async()=>{}};
vm.createContext(context);vm.runInContext(source.slice(start,end),context);
(async()=>{
  await context.importPreview('sales',{},6);
  await nodes['#apply-import'].onclick();
  assert.strictEqual(lastPath,'api/import/sales?months=6&apply=true&source_hash=preview123');
  await context.importPreview('products',{});
  await nodes['#apply-import'].onclick();
  assert.strictEqual(lastPath,'api/import/products?apply=true&source_hash=preview123');
  stale=true;const before=previews;
  await nodes['#apply-import'].onclick();
  assert.strictEqual(previews,before+1);
  console.log('Import confirmation uses the preview token and refreshes stale previews');
})().catch(err=>{console.error(err);process.exitCode=1;});
