"""Run the browser importer, pagination and SQLite search against a local fixture."""
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from email.message import Message
from types import SimpleNamespace
from unittest.mock import patch
from playwright.sync_api import sync_playwright

import app
import api_bridge
import collector

HTML = '''<!doctype html><meta charset="utf-8"><div id="root"></div><script>
const root = document.querySelector('#root');
let index = 0;
function renderList() {
 let start = index ? 12 : 1, end = index ? 13 : 11;
 let links = Array.from({length: end-start+1}, (_,i) =>
   `<a href="${location.origin}/#!/nsps/certifs/${start+i}/view">Документ ${start+i}</a>`).join('');
 root.querySelector('#results').innerHTML = links + `<ul><li class="paginate_button next ${index?'disabled':''}"><a href="#" id="next">След</a></li></ul>`;
 root.querySelector('#next').onclick = e => {e.preventDefault(); index=1; renderList()};
}
function route() {
 if (location.hash.includes('/view')) {
   const id = location.hash.split('/')[3];
   root.innerHTML = `<h3>Сведения о документе</h3><table><tr><th>Регистрационный номер</th><td>BY-${id}</td></tr><tr><th>Статус действия сертификата (декларации)</th><td>действует</td></tr></table><h3>Изготовитель</h3><table><tr><th>Наименование хозяйствующего субъекта</th><td>Fixture Factory</td></tr></table><h3>Сведения об объекте оценки соответствия</h3><table><tr><th>Наименование объекта оценки соответствия</th><td>Холодильные приборы</td></tr><tr><th>Идентификатор объекта оценки соответствия</th><td>Модель RF-${id}AB</td></tr></table>`;
 } else {
   root.innerHTML = `<input id="ProductName"><a href="#" id="apply">Применить</a><select id="ButtonPanelRecordCount"><option>10</option><option>100</option></select><div id="results"></div>`;
   root.querySelector('#apply').onclick = e => {e.preventDefault(); index=0; renderList()};
   root.querySelector('#ButtonPanelRecordCount').onchange = renderList;
 }
}
window.onhashchange=route; route();
</script>'''


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        data = HTML.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
collector.BASE = f'http://127.0.0.1:{server.server_port}/'
collector.SEARCH = collector.BASE + '#!/nsps/certifs'
collector.time.sleep = lambda _: None
with tempfile.TemporaryDirectory() as tmp:
    app.DB = str(Path(tmp) / 'certificates.sqlite3')
    found, errors = collector.collect(app.save, 20, print)
    assert not errors, errors
    assert len(found) == 13, len(found)
    html = app.render({'model': ['RF-13'], 'manufacturer': ['Factory'], 'category': ['fridge']})
    assert 'BY-13' in html and 'RF-13AB' in html
    assert 'Найдено: 1' in html
    collector.collect(app.save, 20, print)
    with app.db() as cursor:
        cursor.execute('SELECT count(*) FROM cert_registry_documents')
        assert cursor.fetchone()[0] == 13
    print('Fixture import, pagination, search and repeat import passed')
server.shutdown()

class ApiResponse:
    status = 200
    headers = Message()
    headers['Content-Type'] = 'text/html; charset=utf-8'
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def read(self, _): return b'<html><body>Verified API bridge</body></html>'

with patch.object(api_bridge, 'build_opener', return_value=SimpleNamespace(open=lambda *_a, **_kw: ApiResponse())):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=['--no-sandbox'])
        context = browser.new_context()
        context.route('https://api.belgiss.by/**', api_bridge.forward)
        page = context.new_page()
        response = page.goto('https://api.belgiss.by/tsouz/applicant-type')
        assert response.status == 200 and 'Verified API bridge' in page.locator('body').inner_text()
        browser.close()
print('Browser API bridge passed')
