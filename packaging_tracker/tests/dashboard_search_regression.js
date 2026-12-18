const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const source = fs.readFileSync('static/app.js', 'utf8');
const start = source.indexOf('function drawDashboard()');
const end = source.indexOf('\nfunction packageForm(', start);
assert(start >= 0 && end > start);
const box = {innerHTML: ''};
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
assert(search('001abc-42').includes('Первая коробка'));
assert(search('AbC').includes('Первая коробка'));
assert(!search('001abc-42').includes('Вторая коробка'));
assert(search('решётка').includes('Вторая коробка'));
assert(search('вторая коробка').includes('Вторая коробка'));
state.filters.orders = 'with';
assert(!search('001abc-42').includes('Первая коробка'));
state.filters.orders = 'without';
state.filters.alerts = 'critical';
assert(search('001abc-42').includes('Первая коробка'));
console.log('Dashboard searches SKU and preserves filters');
