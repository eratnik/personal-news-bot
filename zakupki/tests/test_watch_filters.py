import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor
import inventory


class WatchFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data, self.old_options = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = Path(self.tmp.name), {}
        monitor.initialize()
        monitor.Handler.change(object(), {'item': '111', 'name': 'Модель Альфа'}, 'add')
        monitor.Handler.change(object(), {'item': '222', 'name': 'Модель Бета'}, 'add')

    def tearDown(self):
        monitor.DATA, monitor.OPTIONS = self.old_data, self.old_options
        self.tmp.cleanup()

    def test_server_filters_links_and_non_javascript_fallback(self):
        body = monitor.page({'watch_q': ['Альфа']})
        self.assertIn('Список наблюдения · 1 из 2', body)
        self.assertIn('id="watch-filters"', body)
        self.assertIn('<button>Применить</button>', body)
        self.assertIn('id="watch-results"', body)
        self.assertIn('id="watch-modals"', body)
        self.assertIn('id="watch-top"', body)
        self.assertIn('Модель Альфа', body)
        self.assertNotIn('Модель Бета', body)
        self.assertIn('watch_q%3D%25D0%2590', body)
        export = urllib.parse.urlencode({'watch_q': 'Альфа'})
        self.assertIn(export, body)

    def test_local_appliance_appears_in_prices_without_forging_shopmanager_id(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'Новая техника', 'appliances', article='MODEL-42')
            inventory.add_product(db, 'Запчасть', 'parts', article='PART-42')
            monitor.save_manual_purchase(db, str(product), 'appliances', '100', 'User')
            rows = monitor.results(db, include_local=True)
            local = next(r for r in rows if r.get('local_product'))
            self.assertEqual(local['inventory_product_id'], product)
            self.assertEqual(local['buy'], 10000)
            self.assertEqual(monitor.watch_view(rows, {'watch_q':['MODEL-42']})[0][0]['name'], 'Новая техника')
            self.assertNotIn(local, monitor.watch_view(rows, {'stock':['available']})[0])
            self.assertEqual([r['name'] for r in monitor.watch_view(rows, {'link_filter':['unlinked']})[0]], ['Новая техника'])
            self.assertNotIn(local, monitor.results(db))
            self.assertNotIn('Запчасть', [r['name'] for r in rows])
        page = monitor.page({'watch_q':['Новая техника']})
        self.assertIn('Новая техника', page)
        self.assertIn('Не связан с ShopManager', page)
        self.assertIn('Вручную ·', page)
        self.assertIn('stock_item=', page)

    def test_supplier_filter_uses_fresh_minimum_with_available_stock_and_ties(self):
        now = int(time.time())
        with monitor.database() as db:
            db.execute("INSERT INTO snapshots VALUES(1,'feed',?,'')", (now,))
            db.execute("INSERT OR REPLACE INTO state VALUES('checked',?)", (now,))
            db.executemany('INSERT INTO sources VALUES(?,?,?)', [
                ('a', 'Поставщик А', 'supplier'), ('b', 'Поставщик Б', 'supplier'),
                ('c', 'Дороже', 'supplier'), ('x', 'Исключён', 'ignored')])
            db.executemany('INSERT INTO offers VALUES(?,?,?,?,?,?)', [
                (1, '111', 'a', 10000, 5000, 1), (1, '111', 'b', 10000, 5000, 2),
                (1, '111', 'c', 10000, 6000, 2), (1, '111', 'x', 10000, 1000, 3),
                (1, '222', 'b', 10000, 4000, 0), (1, '222', 'c', 10000, 7000, 3)])
            rows = monitor.results(db)
            first = next(x for x in rows if x['item'] == '111')
            self.assertEqual(first['buy_suppliers'], ['Поставщик А', 'Поставщик Б'])
            self.assertEqual([x['item'] for x in monitor.watch_view(rows, {'supplier':['Поставщик Б']})[0]], ['111'])
            self.assertEqual([x['item'] for x in monitor.watch_view(rows, {'supplier':['Дороже']})[0]], ['222'])
            self.assertEqual(monitor.watch_view(rows, {'supplier':['Исключён']})[0], [])
            self.assertIn('Поставщик А, Поставщик Б', monitor.watch_metrics(first)[0])
            with patch.object(monitor.time, 'time', return_value=now + 13*3600):
                stale_rows = monitor.results(db)
                self.assertEqual(monitor.watch_view(stale_rows, {'supplier':['Поставщик Б']})[0], [])
        page = monitor.page({'supplier':['Поставщик Б']}, editor=True)
        self.assertIn('Поставщик (мин. цена)', page)
        self.assertIn('supplier=', page)
        self.assertIn('supplier=', monitor.watch_return_url('supplier=Test', '111'))

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for JavaScript unit test')
    def test_latest_request_wins_and_failure_restores_manual_submit(self):
        harness = r'''
const vm = require('vm');
const assert = require('assert');
const events = {}, windowEvents = {}, classNames = new Set();
const nodes = {};
function node(id) {
  return nodes[id] = {id, textContent:'', attrs:{}, listeners:{},
    setAttribute(k,v) {this.attrs[k]=v}, removeAttribute(k) {delete this.attrs[k]},
    getAttribute(k) {return this.attrs[k]}, addEventListener(k,f) {this.listeners[k]=f},
    replaceWith(other) {nodes[id]=other}};
}
const fields = [{name:'watch_q', value:'', tagName:'INPUT'}, {name:'order', value:'signal', tagName:'SELECT'}];
const form = node('watch-filters'); form.action = 'https://app.test/?#watchlist';
form.querySelectorAll = () => fields;
node('watch-filter-status'); node('watch-top'); node('watch-mobile-filters');
node('watch-filter-count'); node('watch-results'); node('watch-modals'); node('watch-count'); node('watch-export'); node('watch-reset');
let dialogOpen = false;
const document = {getElementById: id => nodes[id], querySelector: selector => selector.startsWith('.comment-overlay') && dialogOpen ? {} : null,
 documentElement:{classList:{add:x => classNames.add(x), remove:x => classNames.delete(x), contains:x => classNames.has(x)}},
 addEventListener:(k,f) => {events[k]=f}};
const window = {fetch:true, AbortController, DOMParser:true, location:{href:'https://app.test/'}, scrollY:0,
 matchMedia:() => ({matches:false}), addEventListener:(k,f) => {windowEvents[k]=f}, scrollTo:() => {}};
let timer;
const requests = [];
const fetch = (url, opts) => new Promise((resolve, reject) => requests.push({url, opts, resolve, reject}));
const histories = [];
const history = {replaceState:(_a,_b,url) => histories.push(url)};
class FakeFormData { constructor() { return fields.map(x => [x.name, x.value]); } }
class FakeDOMParser { parseFromString(value) { return {getElementById:id => {
  if (id === 'watch-count') return {textContent:value};
  if (id === 'watch-export') return {getAttribute:() => '?export='+value};
  return {id, replaceWith(other) {nodes[id]=other}};
}}; }}
const ctx = {window, document, URL, URLSearchParams, FormData:FakeFormData,
 AbortController, DOMParser:FakeDOMParser, fetch, history,
 setTimeout:fn => {timer=fn; return 1}, clearTimeout:() => {}};
vm.runInNewContext(SOURCE, ctx);
async function tick() { await new Promise(resolve => setImmediate(resolve)); }
(async () => {
  fields[0].value='old'; form.listeners.input({target:fields[0]}); timer();
  fields[0].value='new'; form.listeners.input({target:fields[0]}); timer();
  assert(requests[0].opts.signal.aborted); assert.equal(requests.length,2);
  requests[1].resolve({ok:true,text:async()=> 'new'}); await tick();
  assert.equal(nodes['watch-count'].textContent,'new');
  assert(nodes['watch-export'].getAttribute('href').endsWith('new'));
  assert(histories[0].includes('watch_q=new'));
  requests[0].resolve({ok:true,text:async()=> 'old'}); await tick();
  assert.equal(nodes['watch-count'].textContent,'new');
  fields[1].value='cost'; form.listeners.change({target:fields[1]});
  assert.equal(requests.length,3); assert.equal(nodes['watch-filter-count'].textContent,' (1)');
  let resetPrevented=false;
  nodes['watch-reset'].listeners.click({preventDefault:() => {resetPrevented=true;}});
  assert(resetPrevented); assert(requests[2].opts.signal.aborted);
  assert.equal(fields[0].value,''); assert.equal(fields[1].value,'signal');
  requests[3].resolve({ok:true,text:async()=> 'reset'}); await tick();
  assert.equal(nodes['watch-count'].textContent,'reset');
  fields[1].value='cost'; form.listeners.change({target:fields[1]});
  dialogOpen=true; requests[4].resolve({ok:true,text:async()=> 'deferred'}); await tick();
  assert.equal(nodes['watch-count'].textContent,'reset');
  dialogOpen=false; windowEvents.hashchange();
  requests[5].resolve({ok:true,text:async()=> 'resumed'}); await tick();
  assert.equal(nodes['watch-count'].textContent,'resumed');
  fields[1].value='signal'; form.listeners.change({target:fields[1]});
  requests[6].reject(new Error('offline')); await tick();
  assert(!classNames.has('watch-js'));
  assert(nodes['watch-filter-status'].textContent.length > 0);
  assert.equal(nodes['watch-export'].getAttribute('aria-disabled'), undefined);
})().catch(err => {console.error(err); process.exitCode=1;});
'''.replace('SOURCE', json.dumps(monitor.WATCH_SCRIPT))
        result = subprocess.run(['node', '-'], input=harness, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
