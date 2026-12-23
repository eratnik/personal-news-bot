const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const source = fs.readFileSync('static/app.js', 'utf8');
const start = source.indexOf('function drawDashboard()');
const end = source.indexOf('\nfunction packageForm(', start);
assert(start >= 0 && end > start);
const productDetail = {dataset:{productsId:'1'},open:false,addEventListener:(_event,handler)=>{productDetail.onToggle=handler;}};
const box = {innerHTML: '',querySelectorAll:()=>[productDetail]};
const header = {};
const state = {
  dashboard: [
    {id: 1, name: 'Первая коробка', note: '', products: [{name: 'Фильтр', sku: '001AbC-42'}], orders: [], category: 'normal', critical: true},
    {id: 2, name: 'Вторая коробка', note: '', products: [{name: 'Решётка', sku: null}], orders: [{remaining: 1}], category: 'normal', critical: false},
  ],
  search: '', filters: {orders: 'all', alerts: 'all', category: 'all'}, group: 'none', sort: 'name', sortDirection: 1,
};
const context = {state, categories: {normal: '● Обычная'}, capturePosition: () => ({}), restorePosition: () => {},
  $: s => s === '#dashboard-table' ? box : header, table: (_, rows) => rows,
  esc: x => String(x ?? ''), n: x => String(x ?? ''), can: () => false};
vm.createContext(context);
vm.runInContext(source.slice(start, end), context);
function search(query) { state.search = query; context.drawDashboard(); return box.innerHTML; }
assert(search('').includes('data-products-id="1" ><summary>Товары: 1</summary>'));
productDetail.open=true; productDetail.onToggle();
assert(search('').includes('data-products-id="1" open><summary>Товары: 1</summary>'));
productDetail.open=false; productDetail.onToggle();
assert(search('').includes('data-products-id="1" ><summary>Товары: 1</summary>'));
assert(search('001abc-42').includes('Первая коробка'));
assert(search('001abc-42').includes('data-products-id="1" open>'));
assert(search('001abc-42').includes('class="sku-match"'));
assert(search('AbC').includes('Первая коробка'));
assert(search('AbC').includes('class="sku-match"'));
assert(!search('001abc-42').includes('Вторая коробка'));
assert(search('решётка').includes('Вторая коробка'));
assert(!search('решётка').includes('class="sku-match"'));
assert(search('вторая коробка').includes('Вторая коробка'));
assert(search('вторая коробка').includes('data-products-id="2" open>'));
state.filters.orders = 'with';
assert(!search('001abc-42').includes('Первая коробка'));
state.filters.orders = 'without';
state.filters.alerts = 'critical';
assert(search('001abc-42').includes('Первая коробка'));
const renderStart = source.indexOf('function renderDashboard()');
const renderEnd = source.indexOf('\nfunction drawDashboard()', renderStart);
const nodes = new Map();
const element = selector => {if (!nodes.has(selector)) nodes.set(selector, {innerHTML: ''}); return nodes.get(selector);};
const view = {dashboard: [{plan: {plan_day: '2026-01-01'}}], filters: {orders:'all',alerts:'all',category:'all'}, search:'',sort:'name',group:'none',sortDirection:1};
const renderContext = {state:view,$:element,today:()=> '2026-01-31',head:()=>{},can:()=>false,isAdmin:()=>false,esc:x=>String(x??''),drawDashboard:()=>{}};
vm.createContext(renderContext);
vm.runInContext(source.slice(renderStart,renderEnd),renderContext);
renderContext.renderDashboard();
assert(element('#workspace').innerHTML.includes('План пора обновить'));
assert(element('#workspace').innerHTML.includes('только последний сохранённый план'));
assert(element('#workspace').innerHTML.includes('до даты нового плана'));
view.dashboard[0].plan.plan_day='2025-12-17';
renderContext.renderDashboard();
assert(element('#workspace').innerHTML.includes('План устарел'));
view.dashboard[0].plan.plan_day=null;
renderContext.renderDashboard();
assert(element('#workspace').innerHTML.includes('Дата плана не указана'));
console.log('Dashboard searches SKU and preserves filters');
