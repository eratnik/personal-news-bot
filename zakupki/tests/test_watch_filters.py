import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor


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
