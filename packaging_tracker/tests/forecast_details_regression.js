const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync('static/app.js','utf8');
const start=source.indexOf('async function showForecastDetails('),end=source.indexOf('\nfunction packageForm(',start);
assert(start>=0&&end>start);
let response,dialog,requested;
const context={json:async path=>{requested=path;return response;},
  modal:(title,html,wide)=>{dialog={title,html,wide};},buttons:x=>x,
  esc:x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
  n:x=>x==null?'—':String(x)};
vm.createContext(context);vm.runInContext(source.slice(start,end),context);
const period={start:'2026-01-01',end:'2026-01-10',baseline_days:3,plan_days:6,baseline_usage:'30',plan_usage:'120'};
response={name:'Коробка <тест>',calculation_date:'2026-01-10',monthly_consumption:'300',
  stock:{id:5,day:'2026-01-01',quantity:'1000',created_at:'2026-01-01T12:00:00+00:00'},
  plan:{plan_day:'2026-01-04',imported_at:'2026-01-04T10:00:00Z',ozon:'500',wb:'400',total:'900'},
  calculation:{current:'970',forecast:'190',forecast_date:'2026-02-18',plan_end:'2026-02-18',baseline_rate:'10',plan_daily_rate:'20',plan_rate:'20',incoming_total:'120',past_usage:'150',future_usage:'780',past:period,future:{...period,start:'2026-01-10',end:'2026-02-18',baseline_days:0,plan_days:39},
    included_deliveries:[{delivery_id:2,day:'2026-01-01',quantity:'20',recorded_at:'2026-01-01T18:00:00Z'},{delivery_id:3,day:'2026-01-05',quantity:'100',recorded_at:null}],
    excluded_same_day:[{delivery_id:1,day:'2026-01-01',quantity:'10',recorded_at:'2026-01-01T09:00:00Z'}]}};
(async()=>{
  await context.showForecastDetails(7);
  assert.equal(requested,'api/packaging/7/forecast-details');
  for(const text of ['Дата расчёта','Замер № 5','Приход № 2','Приход № 3','Приход № 1','+120','150','970','780','190','Последний план','Заявки в прогноз не входят'])assert(dialog.html.includes(text),text);
  assert(dialog.html.indexOf('Приход № 1')>dialog.html.indexOf('Не учтены'));
  assert(dialog.wide);
  response.plan={plan_day:'2025-11-01',imported_at:'2025-11-01',ozon:'0',wb:'0',total:'0'};
  response.calculation={...response.calculation,plan_end:null,plan_rate:null,included_deliveries:[],excluded_same_day:[]};
  await context.showForecastDetails(7);
  assert(dialog.html.includes('План устарел'));
  assert(dialog.html.includes('Нулевой план считается отсутствующим'));
  assert(dialog.html.includes('Учтённых приходов после замера нет'));
  response.plan=null;response.calculation=null;response.stock=null;
  await context.showForecastDetails(7);
  assert(dialog.html.includes('Нет замера остатков'));
  assert(dialog.html.includes('План по позиции отсутствует'));
  assert(source.includes("action==='forecast-details'")&&source.includes('data-action="forecast-details"'));
  console.log('Forecast details show inputs, movements, rates and missing data');
})().catch(err=>{console.error(err);process.exit(1);});
