import html
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from collector import get_xml
from api_bridge import blocked_until, registry_tls_context
from registry_sync import initialize, stats, tick, stamp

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


def persist(c, url, data, now):
    raw_xml = data.get('raw_xml')
    compact = {key: value for key, value in data.items() if key != 'raw_xml'}
    c.execute('INSERT INTO cert_registry_documents (url, updated, data) VALUES (?, ?, ?) ON CONFLICT(url) DO UPDATE SET updated=excluded.updated, data=excluded.data',
              (url, datetime.fromtimestamp(now, timezone.utc).isoformat(), json.dumps(compact, ensure_ascii=False)))
    if raw_xml is not None:
        c.execute('INSERT INTO cert_registry_raw_xml (url, raw_xml) VALUES (?, ?) ON CONFLICT(url) DO UPDATE SET raw_xml=excluded.raw_xml', (url, raw_xml))


def save(url, data):
    with db() as c:
        persist(c, url, data, time.time())


def already_saved_since(url, since):
    with db() as c:
        c.execute('SELECT updated FROM cert_registry_documents WHERE url = ?', (url,))
        row = c.fetchone()
        return bool(row and row[0] >= since)


def run_collection(manual=False):
    try:
        try:
            settings = options()
            limit = max(1, min(10000, int(settings.get('max_records_per_query', 10000))))
            hours = max(1, min(168, int(settings.get('refresh_hours', 24))))
        except (OSError, ValueError, TypeError):
            limit, hours = 10000, 24
        due, message = tick(db, persist, get_xml, hours, limit, manual)
        state.update(due=due, message=message)
    except Exception as exc:
        state.update(due=time.time()+300, message='Ошибка синхронизации: '+type(exc).__name__)
        print('Ошибка синхронизации:', exc, flush=True)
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
    e = html.escape
    with db() as c:
        metrics, warning, message = stats(c, time.time())
        count = c.execute('SELECT count(*) FROM cert_registry_documents').fetchone()[0]
        sql = """SELECT d.url,d.updated,d.data,q.pending
                 FROM cert_registry_documents d LEFT JOIN registry_queue q USING(url)
                 ORDER BY d.updated DESC,d.url"""
        filtered = bool(model or manufacturer or category)
        try:
            page = max(1, int(params.get('page', ['1'])[0]))
        except ValueError:
            page = 1
        if not filtered:
            page = min(page, max(1, (count+24)//25))
            rows = c.execute(sql+' LIMIT 25 OFFSET ?', ((page-1)*25,))
        else:
            rows = c.execute(sql)
        results = []
        total = 0
        for url, updated, raw, pending in rows:
            data = json.loads(raw)
            if not filtered or matches(data, model, category, manufacturer):
                total += 1
                if not filtered or (page-1)*25 < total <= page*25:
                    results.append((url,updated,data,pending))
        if not filtered:
            total = count
        pages = max(1,(total+24)//25)
        if page>pages:
            return render(dict(params,page=[str(pages)]))
    metrics_html = ''.join(f'<div><dt>{e(label)}</dt><dd>{e(str(value))}</dd></div>' for label,value in metrics)
    until = blocked_until()
    if until > time.time() and '429' not in message:
        message = 'HTTP 429. Пауза до '+stamp(until)
    if state['message'].startswith('Ошибка синхронизации'):
        message = state['message']
    options = ''.join(f'<option value="{v}" {"selected" if category == v else ""}>{name}</option>' for v, name in [('', 'Все категории'), ('fridge', 'Холодильники'), ('freezer', 'Морозильники'), ('washer', 'Стиральные машины')])
    cards = []
    for url, updated, data, pending in results:
        def field(label, section=None):
            return '<br>'.join(e(v).replace('\n', '<br>') for v in values(data, label, section)) or '—'
        cards.append(f'''<article><h2><a href="{e(url, quote=True)}" target="_blank" rel="noopener">{field('Регистрационный номер', 'Сведения о документе')}</a></h2>
        <p>{"⚠ Ожидается перепроверка. " if pending else ""}<b>Статус при загрузке:</b> {field('Статус действия сертификата (декларации)')}</p>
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
    <style>body{{font:16px system-ui;max-width:1000px;margin:auto;padding:20px;background:#f4f6f9;color:#203047}}h1{{font-size:28px}}form,.status,article{{background:white;padding:18px;border-radius:12px;margin:12px 0}}form{{display:flex;gap:12px;flex-wrap:wrap;align-items:end}}label{{display:grid;gap:5px;flex:1;min-width:180px}}input,select,button{{font:inherit;padding:10px;border:1px solid #aebaca;border-radius:6px;max-width:100%}}button{{background:#275f97;color:white;cursor:pointer}}article h2{{font-size:19px}}p{{line-height:1.4;overflow-wrap:anywhere}}small{{color:#586679}}dl{{display:grid;grid-template-columns:repeat(auto-fit,minmax(185px,1fr));gap:12px}}dl div{{padding:10px;background:#f4f6f9;border-radius:8px}}dt{{font-size:14px;color:#44566a}}dd{{margin:6px 0 0;font-weight:bold}}</style>
    <h1>Реестр сертификатов НСПС</h1><div class="status"><h2>Состояние синхронизации</h2>{e(message)} {e(warning)}
    <dl>{metrics_html}</dl><small>Время по Минску. Всего документов: {count}. Поиск по загруженным карточкам. Пока идёт сверка, показатели могут быть неполными. Прогноз зависит от ограничений реестра.</small></div>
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
        start_collection(manual=True)
        self.send_response(303); self.send_header('Location', './'); self.end_headers()


def start_collection(manual=False):
    with lock:
        if not state['running']:
            state.update(running=True, message='Загрузка запущена')
            threading.Thread(target=run_collection, args=(manual,), daemon=True).start()


def scheduler():
    while True:
        schedule_changed.wait()
        schedule_changed.clear()
        now = time.time()
        until = blocked_until()
        delay = max(1, state.get('due', now)-now, until-now+5 if until>now else 0)
        if not schedule_changed.wait(delay):
            start_collection()


if __name__ == '__main__':
    with db() as cursor:
        initialize(cursor)
    threading.Thread(target=scheduler, daemon=True).start()
    start_collection()
    ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '8099'))), Handler).serve_forever()
