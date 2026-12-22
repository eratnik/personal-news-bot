const fs=require('fs');
const vm=require('vm');
const assert=require('assert');
const source=fs.readFileSync('static/app.js','utf8');
const start=source.indexOf('function downloadIssues('),end=source.indexOf('\nasync function importPreview(',start);
assert(start>=0&&end>start);
let blob;
const context={Blob,URL:{createObjectURL:x=>{blob=x;return 'blob:test';},revokeObjectURL:()=>{}},document:{createElement:()=>({click(){}})},setTimeout:()=>{}};
vm.createContext(context);vm.runInContext(source.slice(start,end),context);
(async()=>{
  context.downloadIssues(['=1+1','  =2+2','+3','-4','@x','\t5','Обычное значение'].map(value=>({value})));
  const text=await blob.text();
  for(const value of ['=1+1','  =2+2','+3','-4','@x','\t5']) assert(text.includes(`"'${value}"`),value);
  assert(text.includes('"Обычное значение"'));
  console.log('CSV text that resembles a formula is neutralized');
})().catch(err=>{console.error(err);process.exitCode=1;});
