const fs=require('fs');
const vm=require('vm');
const assert=require('assert');
const source=fs.readFileSync('static/app.js','utf8');
const start=source.indexOf('async function renderSettings()');
const end=source.indexOf('\nfunction userForm(',start);
assert(start>=0&&end>start);
let backup={};
const workspace={innerHTML:''},form={},panel={appendChild(){}},heading={textContent:'Пользователи',nextElementSibling:{innerHTML:''}};
const context={state:{user:{id:1}},head:()=>{},json:async path=>path==='api/settings'?{backup_status:backup,app_version:'0.1.42',schema_version:1,migration_backups:2}:path==='api/users'?[]:{roles:[],permissions:[]},
  $:selector=>selector==='#workspace'?workspace:selector==='#settings-form'?form:panel,
  document:{querySelectorAll:()=>[heading],createElement:()=>({innerHTML:''})},
  input:()=>'',esc:x=>String(x??''),n:x=>String(x),actionIcon:()=>'',toast:()=>{},render:async()=>{},api:async()=>{}};
vm.createContext(context);vm.runInContext(source.slice(start,end),context);
(async()=>{
  await context.renderSettings();assert(workspace.innerHTML.includes('Проверенных локальных копий пока нет'));
  assert(workspace.innerHTML.includes('версия базы: 1'));
  assert(workspace.innerHTML.includes('копий перед изменением схемы: 2'));
  backup={last_verified_at:'2026-01-01T10:00:00Z',available:true,size_bytes:1048576};
  await context.renderSettings();assert(workspace.innerHTML.includes('Последняя проверенная локальная копия'));
  assert(workspace.innerHTML.includes('внешней резервной копии Home Assistant'));
  backup.last_error_at='2026-01-02T10:00:00Z';
  await context.renderSettings();assert(workspace.innerHTML.includes('завершилась ошибкой'));
  backup.available=false;backup.last_error_at=null;
  await context.renderSettings();assert(workspace.innerHTML.includes('файл не найден'));
  backup.available=true;backup.stale=true;
  await context.renderSettings();assert(workspace.innerHTML.includes('прошло более суток'));
  console.log('Backup status distinguishes unknown, success, error, and missing file');
})().catch(err=>{console.error(err);process.exitCode=1;});
