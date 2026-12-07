const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[2], 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
class Element {
  constructor() { this.children=[]; this.handlers={}; this.textContent=''; this.value=''; }
  addEventListener(name, fn) { this.handlers[name]=fn; }
  replaceChildren(...items) { this.children=items; this.value=''; }
  append(item) { this.children.push(item); }
  add(item) { this.children.push(item); }
}
const fields = Object.fromEntries(['file','sheet','encoding','delimiter'].map(k=>[k,new Element()]));
fields.file.files=[{name:'first.xls'}];
const selects=[new Element(), new Element()];
const form={elements:fields,querySelectorAll:()=>selects,querySelector:()=>({value:'csrf'})};
const preview=new Element(), status=new Element(), head=new Element(), body=new Element();
const nodes={'#setup':form,'#preview':preview,'#status':status,'#head':head,'#rows':body};
const pending=[];
const context={document:{querySelector:s=>nodes[s],createElement:()=>new Element()},
  Option:class {constructor(text,value){this.text=text;this.value=value}},
  FormData:class {set(){}},location:{href:'/'},fetch:()=>new Promise((resolve,reject)=>pending.push({resolve,reject}))};
vm.runInNewContext(script,context);
const response=(rows,width)=>({ok:true,json:async()=>({rows,width})});
(async()=>{
  let task=preview.handlers.click(); pending.shift().resolve(response([['one',0]],2)); await task;
  assert.equal(status.textContent,'Показано строк: 1');
  assert.equal(body.children[0].children[1].textContent,0);
  assert.equal(selects[0].children.length,3);
  fields.file.handlers.change();
  assert.equal(body.children.length,0); assert.equal(selects[0].children.length,1);
  let old=preview.handlers.click(); let oldRequest=pending.shift();
  fields.sheet.handlers.change(); let fresh=preview.handlers.click(); let freshRequest=pending.shift();
  freshRequest.resolve(response([['new']],1)); await fresh;
  oldRequest.resolve(response([['old','extra']],2)); await old;
  assert.equal(body.children[0].children[0].textContent,'new');
  assert.equal(selects[0].children.length,2);
  let failure=preview.handlers.click(); pending.shift().reject(Error('Failed to fetch')); await failure;
  assert.equal(body.children.length,0); assert.equal(selects[0].children.length,1);
  assert.match(status.textContent,/Не удалось связаться/);
  console.log('Preview: replacement, stale response, failure and zero values passed.');
})().catch(error=>{console.error(error);process.exitCode=1});
