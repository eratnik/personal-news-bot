const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const source=fs.readFileSync('static/app.js','utf8');
const start=source.indexOf('async function importPreview(');
const end=source.indexOf('\nfunction orderExportForm(',start);
assert(start>=0&&end>start);
let content='';
const nodes={'#plan-day':{value:''},'#apply-import':{}};
const state={dashboard:[],planDay:null};
const context={state,today:()=> '2026-03-10',json:async()=>({changes:[],issues:[],unmatched:[],conflicts:[],skipped:[]}),
  esc:x=>String(x??''),buttons:x=>x,modal:(_,html)=>{content=html;},$:selector=>nodes[selector]||null,
  toast:message=>{if(message!=='Проверяем данные…')throw new Error(message);}};
vm.createContext(context);vm.runInContext(source.slice(start,end),context);
(async()=>{
  state.dashboard=[{plan:{plan_day:'2026-02-01',imported_at:'2026-02-01T10:00:00Z'}},{plan:{plan_day:'2026-02-15',imported_at:'2026-02-20T10:00:00Z'}}];
  await context.importPreview('plans');
  assert(content.includes('value="2026-02-15"'));
  assert(!content.includes('старше 30 дней'));
  state.dashboard[1].plan.plan_day='2026-02-08'; // Exactly 30 days, no warning.
  await context.importPreview('plans');assert(!content.includes('старше 30 дней'));
  state.dashboard[1].plan.plan_day='2026-02-07';
  await context.importPreview('plans');assert(content.includes('value="2026-02-07"'));assert(content.includes('старше 30 дней'));
  state.planDay='2026-03-01';
  await context.importPreview('plans');assert(content.includes('value="2026-03-01"'));
  state.planDay=null;state.dashboard=[];
  await context.importPreview('plans');assert(content.includes('value="2026-03-10"'));
  state.dashboard=[{plan:{plan_day:null,imported_at:'2026-03-01T10:00:00Z'}}];
  await context.importPreview('plans');assert(content.includes('У последнего плана не указана дата'));
  console.log('Plan preview retains the last plan date and warns after 30 days');
})().catch(err=>{console.error(err);process.exitCode=1;});
