import html
import json
import os
import re
import socket
import ssl
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen
from urllib.error import HTTPError, URLError

from collector import collect
from api_bridge import blocked_until, remember_limit, registry_tls_context

OPTIONS = os.environ.get('CERT_REGISTRY_OPTIONS', '/data/options.json')
DB = os.environ.get('CERT_REGISTRY_DB', '/data/certificates.sqlite3')
lock = threading.Lock()
schedule_changed = threading.Event()
state = {'running': False, 'message': 'Обновление ещё не запускалось'}


def options():
    with open(OPTIONS, encoding='utf-8') as f:
        return json.load(f)


@contextmanager
def db():
    os.makedirs(os.path.dirname(os.path.abspath(DB)), exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE IF NOT EXISTS cert_registry_documents (url TEXT PRIMARY KEY, updated TEXT NOT NULL, data TEXT NOT NULL)')
        conn.execute('CREATE TABLE IF NOT EXISTS cert_registry_raw_xml (url TEXT PRIMARY KEY, raw_xml TEXT NOT NULL)')
        with conn:
            cur = conn.cursor()
            yield cur
    finally:
        conn.close()


def save(url, data):
    raw_xml = data.get('raw_xml')
    compact = {key: value for key, value in data.items() if key != 'raw_xml'}
    with db() as c:
        c.execute('INSERT INTO cert_registry_documents (url, updated, data) VALUES (?, ?, ?) ON CONFLICT(url) DO UPDATE SET updated=excluded.updated, data=excluded.data',
                  (url, datetime.now(timezone.utc).isoformat(), json.dumps(compact, ensure_ascii=False)))
        if raw_xml is not None:
            c.execute('INSERT INTO cert_registry_raw_xml (url, raw_xml) VALUES (?, ?) ON CONFLICT(url) DO UPDATE SET raw_xml=excluded.raw_xml', (url, raw_xml))


def already_saved_since(url, since):
    with db() as c:
        c.execute('SELECT updated FROM cert_registry_documents WHERE url = ?', (url,))
        row = c.fetchone()
        return bool(row and row[0] >= since)


def check_api():
    """Probe a public dictionary endpoint using normal DNS and TLS verification."""
    host = 'api.belgiss.by'
    try:
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if not addresses:
            return 'DNS: адрес не найден'
    except OSError as exc:
        return f'DNS: {type(exc).__name__}: {exc}'
    try:
        context = registry_tls_context()
        with urlopen(f'https://{host}/tsouz/applicant-type', timeout=20, context=context) as response:
            return f'DNS: OK; HTTPS: HTTP {response.status}'
    except HTTPError as exc:
        if exc.code == 429:
            remember_limit(exc.headers.get('Retry-After'))
        return f'DNS: OK; HTTPS: HTTP {exc.code}'
    except (OSError, URLError) as exc:
        result = f'DNS: OK; HTTPS: {type(exc).__name__}: {exc}'
        # Inspect the certificate offered by the endpoint for diagnostics only.
        # It is untrusted until independently verified; no data is accepted from it.
        try:
            pem = ssl.get_server_certificate((host, 443), timeout=10)
            with tempfile.NamedTemporaryFile(mode='w', encoding='ascii', suffix='.pem') as file:
                file.write(pem)
                file.flush()
                cert = ssl._ssl._test_decode_cert(file.name)
            issuer = ', '.join(f'{key}={value}' for group in cert.get('issuer', ()) for key, value in group)
            subject = ', '.join(f'{key}={value}' for group in cert.get('subject', ()) for key, value in group)
            issuing_urls = ', '.join(cert.get('caIssuers', ())) or 'не указано'
            return f'{result}; предоставленный сертификат (не проверен): {subject}; издатель: {issuer}; сертификат издателя: {issuing_urls}'
        except Exception as diagnostic_exc:
            return f'{result}; описание сертификата недоступно: {type(diagnostic_exc).__name__}'


def run_collection():
    try:
        if blocked_until() > time.time():
            when = datetime.fromtimestamp(blocked_until(), timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
            state['message'] = f'Реестр ограничил запросы (HTTP 429). Повтор не ранее {when}.'
            return
        state['message'] = 'Проверка соединения с реестром'
        state['network'] = check_api()
        if blocked_until() > time.time():
            when = datetime.fromtimestamp(blocked_until(), timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
            state['message'] = f'Реестр ограничил запросы (HTTP 429). Повтор не ранее {when}.'
            return
        time.sleep(8)
        try:
            settings = options()
            limit = max(1, min(10000, int(settings.get('max_records_per_query', 10000))))
            hours = max(1, min(168, int(settings.get('refresh_hours', 24))))
        except (OSError, ValueError, TypeError):
            limit = 10000
            hours = 24
        def progress(message):
            state['message'] = message
        found, errors = collect(save, limit, progress, already_saved=already_saved_since, refresh_hours=hours)
        state['message'] = f'Обработано ссылок: {len(found)}. ' + ('Ошибки: ' + '; '.join(errors[:5]) if errors else 'Загрузка завершена.')
    except Exception as exc:
        state['message'] = 'Ошибка загрузки. Проверьте подключение к базе и журнал приложения.'
        print('Ошибка загрузки:', type(exc).__name__, flush=True)
    finally:
        with lock:
            state['running'] = False
        schedule_changed.set()


def values(data, label, section=None):
    return [x['value'] for x in data.get('fields', []) if x.get('label', '').strip().casefold() == label.casefold() and x.get('value') and (section is None or x.get('section', '').strip() == section)]


def matches(data, model='', category='', manufacturer=''):
    # Search all identifiers and descriptions, preserving unusual free-text model lists.
    model_text = ' '.join(values(data, 'Идентификатор объекта оценки соответствия') + values(data, 'Заводской номер единичного изделия или обозначение у группы одинаковых единиц продукции') + values(data, 'Иные сведения об объекте оценки соответствия, обеспечивающие его идентификацию') + values(data, 'Иные сведения о единице объекта оценки соответствия, обеспечивающие ее идентификацию'))
    product_text = ' '.join(values(data, 'Наименование объекта оценки соответствия') + values(data, 'Наименование единицы объекта оценки соответствия') + values(data, 'Иные сведения об объекте оценки соответствия, обеспечивающие его идентификацию'))
    manufacturer_text = ' '.join(values(data, 'Наименование хозяйствующего субъекта', 'Изготовитель'))
    def norm(s):
        return re.sub(r'[^\w]+', '', s.casefold())
    stems = {'fridge': ('холодиль', 'холодильн'), 'freezer': ('морозиль',), 'washer': ('стираль',)}
    return (not model or norm(model) in norm(model_text)) and (not manufacturer or norm(manufacturer) in norm(manufacturer_text)) and (not category or any(s in product_text.casefold() for s in stems.get(category, ())))


def render(params):
    model = params.get('model', [''])[0].strip()
    manufacturer = params.get('manufacturer', [''])[0].strip()
    category = params.get('category', [''])[0]
    with db() as c:
        c.execute('SELECT url, updated, data FROM cert_registry_documents ORDER BY updated DESC')
        rows = c.fetchall()
    results = [(url, updated, json.loads(data)) for url, updated, data in rows]
    results = [r for r in results if matches(r[2], model, category, manufacturer)]
    total = len(results)
    try:
        page = max(1, int(params.get('page', ['1'])[0]))
    except ValueError:
        page = 1
    pages = max(1, (total + 24) // 25)
    page = min(page, pages)
    results = results[(page - 1) * 25:page * 25]
    e = html.escape
    options = ''.join(f'<option value="{v}" {"selected" if category == v else ""}>{name}</option>' for v, name in [('', 'Все категории'), ('fridge', 'Холодильники'), ('freezer', 'Морозильники'), ('washer', 'Стиральные машины')])
    cards = []
    for url, updated, data in results:
        def field(label, section=None):
            return '<br>'.join(e(v).replace('\n', '<br>') for v in values(data, label, section)) or '—'
        cards.append(f'''<article><h2><a href="{e(url, quote=True)}" target="_blank" rel="noopener">{field('Регистрационный номер', 'Сведения о документе')}</a></h2>
        <p><b>Статус:</b> {field('Статус действия сертификата (декларации)')}</p>
        <p><b>Изготовитель:</b> {field('Наименование хозяйствующего субъекта', 'Изготовитель')}</p>
        <p><b>Наименование объекта:</b> {field('Наименование объекта оценки соответствия')}</p>
        <p><b>Идентификатор:</b> {field('Идентификатор объекта оценки соответствия')}</p>
        <p><b>Модели и обозначения отдельных единиц:</b> {field('Заводской номер единичного изделия или обозначение у группы одинаковых единиц продукции')}</p>
        <p><b>Наименование единиц:</b> {field('Наименование единицы объекта оценки соответствия')}</p>
        <p><b>Иные сведения об объекте:</b> {field('Иные сведения об объекте оценки соответствия, обеспечивающие его идентификацию')}</p>
        <p><b>Иные сведения о единице:</b> {field('Иные сведения о единице объекта оценки соответствия, обеспечивающие ее идентификацию')}</p>
        <p><b>Вид объекта:</b> {field('Наименованиe вида объекта оценки соответствия')}</p>
        <p><b>Другие сведения:</b> {field('Иная дополнительная информация')}</p>
        <p><b>Документы об испытаниях:</b> {field('Документ, подтверждающий соответствие')}</p>
        <p><b>Даты в карточке:</b> {e(' / '.join(data.get('headings', []))) or '—'}</p><small>Проверено: {e(updated)}</small></article>''')
    return f'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Реестр сертификатов</title>
    <style>body{{font:16px system-ui;max-width:1000px;margin:auto;padding:20px;background:#f4f6f9;color:#203047}}h1{{font-size:28px}}form,.status,article{{background:white;padding:18px;border-radius:12px;margin:12px 0}}form{{display:flex;gap:12px;flex-wrap:wrap;align-items:end}}label{{display:grid;gap:5px;flex:1;min-width:180px}}input,select,button{{font:inherit;padding:10px;border:1px solid #aebaca;border-radius:6px;max-width:100%}}button{{background:#275f97;color:white;cursor:pointer}}article h2{{font-size:19px}}p{{line-height:1.4;overflow-wrap:anywhere}}small{{color:#586679}}</style>
    <h1>Реестр сертификатов НСПС</h1><div class="status"><b>Пилот:</b> база может быть неполной. {e(state['message'])}<br>Соединение с API: {e(state.get('network', 'не проверено'))}<br>Всего документов: {len(rows)}. Для проверки откройте исходную карточку.</div>
    <form method="post" action="update"><button type="submit" {"disabled" if state['running'] else ""}>Обновить из реестра</button></form>
    <form method="get"><label>Модель или часть модели<input name="model" value="{e(model, quote=True)}"></label><label>Изготовитель<input name="manufacturer" value="{e(manufacturer, quote=True)}"></label><label>Категория<select name="category">{options}</select></label><button>Найти</button></form>
    <p>Найдено: {total}. Страница {page} из {pages}.</p><form method="get"><input type="hidden" name="model" value="{e(model, quote=True)}"><input type="hidden" name="manufacturer" value="{e(manufacturer, quote=True)}"><input type="hidden" name="category" value="{e(category, quote=True)}"><button name="page" value="{page - 1}" {"disabled" if page <= 1 else ""}>Назад</button><button name="page" value="{page + 1}" {"disabled" if page >= pages else ""}>Вперёд</button></form>{''.join(cards) or '<p>Совпадений нет. Это не означает, что сертификат отсутствует.</p>'}</html>'''


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.rstrip('/') not in ('', '/index.html'):
            self.send_error(404); return
        try:
            body = render(parse_qs(parsed.query)).encode('utf-8')
        except Exception as exc:
            print('Ошибка базы:', type(exc).__name__, flush=True)
            body = '<h1>Нет доступа к базе приложения</h1><p>Проверьте журнал приложения.</p>'.encode('utf-8')
        self.send_response(200); self.send_header('Content-Type', 'text/html; charset=utf-8'); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_POST(self):
        if self.path.rstrip('/') != '/update':
            self.send_error(404); return
        start_collection()
        self.send_response(303); self.send_header('Location', './'); self.end_headers()


def start_collection():
    with lock:
        if not state['running']:
            state.update(running=True, message='Загрузка запущена')
            threading.Thread(target=run_collection, daemon=True).start()


def scheduler():
    while True:
        schedule_changed.wait()
        schedule_changed.clear()
        try:
            hours = max(1, min(168, int(options().get('refresh_hours', 24))))
        except (OSError, ValueError, TypeError):
            hours = 24
        now = time.time()
        delay = max(1, blocked_until() - now + 5) if blocked_until() > now else hours * 3600
        if not schedule_changed.wait(delay):
            start_collection()


if __name__ == '__main__':
    threading.Thread(target=scheduler, daemon=True).start()
    start_collection()
    ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '8099'))), Handler).serve_forever()
