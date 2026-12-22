const fs=require('fs');const vm=require('vm');const assert=require('assert');
const source=fs.readFileSync('static/app.js','utf8');
const start=source.indexOf('async function deliveryForm('),end=source.indexOf('\nfunction orderForm(',start);
assert(start>=0&&end>start);
const qty={value:'30',addEventListener(){}},price={value:'1.00'},done={checked:false,addEventListener(){}};
const label={textContent:'Коробка'};
const row={dataset:{order:'1',package:'10',remain:'100',ordered:'100',day:'2026-01-01',oldest:'yes',original:'0'},cells:[{querySelector:()=>label}],
  querySelector:selector=>selector==='.qty'?qty:selector==='.price'?price:selector==='.done'?done:null};
const primary={textContent:''},actions={insertAdjacentHTML(){}},preview={remove(){},scrollIntoView(){}};
const form={dataset:{},elements:{day:{value:'2026-01-02'},total_override:{value:''}},
  querySelectorAll:()=>[row],querySelector:selector=>selector==='.form-actions'?actions:selector==='.form-actions .primary'?primary:selector==='#delivery-preview'?preview:null};
let calls=[],rejectFirst;
const context={state:{orders:[{id:1,packaging_id:10,packaging_name:'Коробка',quantity:100,remaining:100,day:'2026-01-01',status:'active'}]},
  crypto:{randomUUID:()=> 'fixed-delivery-request-001'},today:()=> '2026-01-02',
  json:async path=>path==='api/delivery-options'?{delivery_tolerance:'5'}:{total:'36',calculated_total:'36',difference:'0'},
  api:async(path,options)=>{calls.push(options.body);if(calls.length===1)return new Promise((_resolve,reject)=>{rejectFirst=reject;});},
  $:()=>form,itemById:()=>({name:'Коробка',current_price:'1.00'}),modal:()=>{},input:()=>'',buttons:()=>'',esc:x=>String(x??''),n:x=>String(x??''),
  toast:()=>{},closeModal:()=>{},refresh:async()=>{},render:async()=>{}};
vm.createContext(context);vm.runInContext(source.slice(start,end),context);
(async()=>{
  await context.deliveryForm();
  const event={preventDefault(){},target:form};
  await form.onsubmit(event); // Preview first.
  const pending=form.onsubmit(event);
  await form.onsubmit(event); // Double click while the first request is pending.
  assert.strictEqual(calls.length,1);
  rejectFirst(new Error('offline'));await pending;
  await form.onsubmit(event); // Retry the same receipt after an uncertain response.
  assert.strictEqual(calls.length,2);
  assert.strictEqual(calls[0].request_id,'fixed-delivery-request-001');
  assert.strictEqual(calls[1].request_id,calls[0].request_id);
  assert.strictEqual(JSON.stringify(calls[0]),JSON.stringify(calls[1]));
  console.log('Delivery prevents double submit and preserves request identity on retry');
})().catch(err=>{console.error(err);process.exitCode=1;});
