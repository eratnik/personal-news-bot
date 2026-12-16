// Exercise the real form with a fetch-like Response and unassigned products.
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const source = fs.readFileSync('static/app.js', 'utf8');
const start = source.indexOf('async function productForm(');
const end = source.indexOf('\nfunction stocktakeForm(', start);
assert(start >= 0 && end > start);
let modalTitle = '';
const existingSelect = {value: '', innerHTML: ''};
const search = {value: ''};
const form = {elements: {existing: existingSelect, product_search: search, name: {required: true}}};
const nodes = {
  '#modal': {classList: {add() {}}},
  '#product-form': form,
  '#new-product-fields': {hidden: false},
  '#product-search-count': {textContent: ''},
};
const unassigned = [{id: 42, name: 'Свободный товар', sku: 'TEST-42', packaging_id: null}];
const context = {
  state: {dashboard: []},
  api: async () => ({json: async () => unassigned}),
  json: async function(path) { return (await context.api(path)).json(); },
  modal: title => { modalTitle = title; },
  $: selector => nodes[selector],
  esc: value => String(value ?? ''),
  input: () => '', buttons: () => '',
};
vm.createContext(context);
vm.runInContext(source.slice(start, end), context);
(async () => {
  await context.productForm(1);
  assert.strictEqual(modalTitle, 'Добавить товар');
  assert(existingSelect.innerHTML.includes('TEST-42'));
  search.value = 'TEST-42';
  search.oninput();
  assert(existingSelect.innerHTML.includes('Свободный товар'));
  console.log('Product form loads and searches unassigned items');
})().catch(error => { console.error(error); process.exitCode = 1; });
