import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor


class CommentAccessibilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data, self.old_options = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = Path(self.tmp.name), {}
        monitor.initialize()

    def tearDown(self):
        monitor.DATA, monitor.OPTIONS = self.old_data, self.old_options
        self.tmp.cleanup()

    def test_editor_policy_allows_only_the_specific_script(self):
        class FakeEditor(monitor.Handler):
            editor = True
            def verify_request(self):
                return True
        with ThreadingHTTPServer(('127.0.0.1', 0), FakeEditor) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/', timeout=5) as response:
                    policy = response.headers['Content-Security-Policy']
                    body = response.read().decode()
                self.assertIn(f"'sha256-{monitor.COMMENT_SCRIPT_HASH}'", policy)
                self.assertIn(f"'sha256-{monitor.WATCH_SCRIPT_HASH}'", policy)
                self.assertIn("connect-src 'self'", policy)
                self.assertNotIn("script-src 'unsafe-inline'", policy)
                self.assertIn('<script>' + monitor.COMMENT_SCRIPT + '</script>', body)
                self.assertIn('<script>' + monitor.WATCH_SCRIPT + '</script>', body)
            finally:
                server.shutdown()
                thread.join()

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for JavaScript unit test')
    def test_dialog_keyboard_and_focus_logic(self):
        harness = r'''
const vm = require('vm');
const assert = require('assert');
const events = {};
const location = {hash:'#row-1'};
const document = {activeElement:null, body:{}, documentElement:{}, addEventListener:(name, fn) => {events[name]=fn;}};
function control(name) {return {name, focus:() => {document.activeElement = controls[name];}};}
const controls = {field:control('field'), save:control('save'), cancel:control('cancel'), product:control('product')};
let cancelled = false;
controls.cancel.click = () => {cancelled = true;};
const dialog = {classList:{contains:(name) => name === 'comment-overlay'},
 querySelector:(selector) => selector === 'textarea' ? controls.field : selector === '[data-comment-cancel]' ? controls.cancel : null,
 querySelectorAll:() => [controls.field, controls.save, controls.cancel]};
const row = {classList:{contains:() => false}, matches:(selector) => selector === 'tr[id]',
 querySelector:() => controls.product};
document.getElementById = id => id === 'row-1' ? row : id === 'comment-1' ? dialog : null;
document.querySelector = () => null;
let frame;
const window = {addEventListener:(name, fn) => {events[name]=fn;}, requestAnimationFrame:fn => {frame=fn;}};
vm.runInNewContext(SOURCE, {document, location, window, Array});
assert.equal(document.activeElement, controls.product);
document.activeElement = document.body; events.load(); frame();
assert.equal(document.activeElement, controls.product);
document.activeElement = controls.save; events.load(); frame();
assert.equal(document.activeElement, controls.save);
location.hash = '#comment-1'; events.hashchange();
assert.equal(document.activeElement, controls.field);
let prevented = false;
events.keydown({key:'Tab', shiftKey:true, preventDefault:() => {prevented=true;}});
assert(prevented); assert.equal(document.activeElement, controls.cancel);
prevented = false;
events.keydown({key:'Tab', shiftKey:false, preventDefault:() => {prevented=true;}});
assert(prevented); assert.equal(document.activeElement, controls.field);
events.keydown({key:'Escape', preventDefault:() => {}});
assert(cancelled);
location.hash = '#row-1'; events.hashchange();
assert.equal(document.activeElement, controls.product);
document.activeElement = document.body; frame();
assert.equal(document.activeElement, controls.product);
events.hashchange(); document.activeElement = controls.save; frame();
assert.equal(document.activeElement, controls.save);
events.hashchange(); location.hash = '#unrelated'; document.activeElement = document.body; frame();
assert.equal(document.activeElement, document.body);
'''.replace('SOURCE', json.dumps(monitor.COMMENT_SCRIPT))
        result = subprocess.run(['node', '-'], input=harness, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
