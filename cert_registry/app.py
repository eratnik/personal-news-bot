import html
import quality
import alerts
import models
import procurement_export
import export_v2
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, urlencode
from throttle import bounded_fetch as get_xml
from preview import promote
from search import prepare, index_card, matches, values, query, KIND, project, model_in_names
from registry_sync import stamp_iso
from api_bridge import blocked_until, registry_tls_context
from registry_sync import initialize, stats, tick, stamp

OPTIONS = os.environ.get('CERT_REGISTRY_OPTIONS', '/data/options.json')
DB = os.environ.get('CERT_REGISTRY_DB', '/data/certificates.sqlite3')
lock = threading.Lock()
schedule_changed = threading.Event()
state = {'running': False, 'message': 'Обновление ещё не запускалось'}
v1_export = {'last_attempt': 0, 'last_success': 0, 'error': ''}


def options():
    with open(OPTIONS, encoding='utf-8') as f:
        return json.load(f)


@contextmanager
def db():
    os.makedirs(os.path.dirname(os.path.abspath(DB)), exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('CREATE TABLE IF NOT EXISTS cert_registry_documents (url TEXT PRIMARY KEY, updated TEXT NOT NULL, data TEXT NOT NULL)')
        conn.execute('CREATE TABLE IF NOT EXISTS cert_registry_raw_xml (url TEXT PRIMARY KEY, raw_xml TEXT NOT NULL)')
        with conn:
            cur = conn.cursor()
            prepare(cur)
            models.prepare(cur)
            migrate_model_search(cur)
            conn.commit()
            yield cur
    finally:
        conn.close()


def migrate_model_search(c):
    c.execute('CREATE TABLE IF NOT EXISTS registry_migrations(name TEXT PRIMARY KEY)')
    c.execute('CREATE TABLE IF NOT EXISTS registry_model_reindex_errors(url TEXT PRIMARY KEY, error TEXT NOT NULL)')
    if c.execute("SELECT 1 FROM registry_migrations WHERE name='model_norm_v1'").fetchone():
        return
    if not c.connection.in_transaction:
        c.execute('BEGIN IMMEDIATE')
    if c.execute("SELECT 1 FROM registry_migrations WHERE name='model_norm_v1'").fetchone():
        return
    rows = c.connection.execute('''SELECT s.url,coalesce(s.preview,d.data),x.raw_xml FROM registry_catalog s
                                   LEFT JOIN cert_registry_documents d USING(url)
                                   LEFT JOIN cert_registry_raw_xml x USING(url)''')
    for url, raw, raw_xml in rows:
        c.execute('SAVEPOINT model_migration_item')
        try:
            data = json.loads(raw)
            projected = project(data)
            c.execute('UPDATE registry_catalog SET model=?,name_model=? WHERE url=?',
                      (projected['model'],model_in_names(projected['name']),url))
            models.index_document(c,url,data,raw_xml)
            c.execute('DELETE FROM registry_model_reindex_errors WHERE url=?',(url,))
            c.execute('RELEASE model_migration_item')
        except (ValueError,TypeError,KeyError,AttributeError) as exc:
            c.execute('ROLLBACK TO model_migration_item')
            c.execute('RELEASE model_migration_item')
            c.execute('INSERT OR REPLACE INTO registry_model_reindex_errors VALUES(?,?)',(url,type(exc).__name__))
            print('Не удалось обновить индекс модели:',type(exc).__name__,flush=True)
    c.execute("INSERT INTO registry_migrations VALUES('model_norm_v1')")


def persist(c, url, data, now):
    raw_xml = data.get('raw_xml')
    compact = {key: value for key, value in data.items() if key != 'raw_xml'}
    c.execute('INSERT INTO cert_registry_documents (url, updated, data) VALUES (?, ?, ?) ON CONFLICT(url) DO UPDATE SET updated=excluded.updated, data=excluded.data',
              (url, datetime.fromtimestamp(now, timezone.utc).isoformat(), json.dumps(compact, ensure_ascii=False)))
    index_card(c, url, datetime.fromtimestamp(now, timezone.utc).isoformat(), compact)
    models.index_document(c,url,compact,raw_xml)
    c.execute('DELETE FROM registry_model_reindex_errors WHERE url=?',(url,))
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
        if time.monotonic() - v1_export['last_attempt'] >= (300 if v1_export['error'] else 6*3600) or not v1_export['last_attempt']:
            v1_export['last_attempt'] = time.monotonic()
            try:
                with db() as c:
                    procurement_export.publish(c, time.time())
                v1_export.update(last_success=time.time(),error='')
            except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
                v1_export['error'] = type(exc).__name__
                print('Обмен с закупками:', type(exc).__name__, flush=True)
    except Exception as exc:
        state.update(due=time.time()+300, message='Ошибка синхронизации: '+type(exc).__name__)
        print('Ошибка синхронизации:', exc, flush=True)
    finally:
        with lock:
            state['running'] = False
        schedule_changed.set()


def render(params):
    filters = {k:params.get(k,[''])[0].strip() for k in ('model','manufacturer','category','kind','name','status','number','registered','valid_to','scope','brand','identifier')}
    model, manufacturer, category, kind, name, status, number, registered, valid_to, scope, brand, identifier = filters.values()
    e = html.escape
    try:
        page = int(params.get('page',['1'])[0])
    except ValueError:
        page = 1
    now = time.time()
    exchange = export_v2.read_json(export_v2.ROOT/'export-status-v2.json') or {}
    last_attempt = exchange.get('last_attempt') if isinstance(exchange.get('last_attempt'), dict) else {}
    last_success = exchange.get('last_success') if isinstance(exchange.get('last_success'), dict) else {}
    try:
        exchange_size = (export_v2.ROOT/'snapshot-v2.jsonl.gz').stat().st_size
    except OSError:
        exchange_size = None
    def exchange_text(value):
        return str(value) if value is not None and value != '' else 'неизвестно'
    exchange_rows = [('V1 · последняя публикация',stamp(v1_export['last_success'])),
                     ('V1 · ошибка',v1_export['error'] or 'нет данных об ошибке'),
                     ('V2 · последняя попытка',exchange_text(last_attempt.get('started_at'))),
                     ('V2 · результат',exchange_text(last_attempt.get('state'))),
                     ('V2 · причины',', '.join(str(x) for x in last_attempt.get('reason_codes',[]) if isinstance(x,str)) if isinstance(last_attempt.get('reason_codes'),list) else 'неизвестно'),
                     ('V2 · последняя публикация',exchange_text(last_success.get('published_at'))),
                     ('V2 · число документов',exchange_text(last_success.get('document_count'))),
                     ('V2 · размер',f'{exchange_size/1048576:.2f} МиБ' if exchange_size is not None else 'неизвестно')]
    try:
        begin = datetime.fromisoformat(last_attempt['started_at'].replace('Z','+00:00'))
        end = datetime.fromisoformat(last_attempt['finished_at'].replace('Z','+00:00'))
        exchange_rows.append(('V2 · длительность',f'{(end-begin).total_seconds():.1f} с'))
    except (KeyError,AttributeError,TypeError,ValueError):
        pass
    with db() as c:
        c.execute('BEGIN')
        initialize(c)
        try:
            metrics, warning, message = stats(c, now)
        except (ValueError, KeyError, TypeError, OverflowError):
            metrics, warning, message = [], 'Проверьте журнал приложения.', 'Статистика недоступна'
        count = c.execute('SELECT count(*) FROM cert_registry_documents').fetchone()[0]
        total,pages,page,results = query(c,filters,page,stamp_iso(now))
        brand_options=models.brand_list(models.suggestions(c))
        labels_by_url={r[0]:[x[0] for x in c.execute('SELECT label FROM document_brands WHERE url=? ORDER BY token',(r[0],))] for r in results}
        histories={row[0]:quality.render_history(c,row[0],stamp) for row in results}
        kinds = [row[0] for row in c.execute("SELECT DISTINCT kind FROM registry_catalog WHERE kind<>'' ORDER BY kind LIMIT 100")]
    kind_options = ''.join(f'<option value="{e(x)}"></option>' for x in kinds)
    hidden = ''.join(f'<input type="hidden" name="{key}" value="{e(value)}">' for key,value in filters.items() if value)
    labels = {'active':'Действует', 'inactive':'Не действует', 'unknown':'Требует проверки'}
    statuses = ''.join(f'<option value="{key}" {"selected" if key==status else ""}>{label}</option>'
                       for key,label in [('', 'Все статусы'),*labels.items()])
    nav = f"""<form method="get" class="nav">{hidden}<span>Найдено: {total}. Страница {page} из {pages}.</span>
        <button name="page" value="{page-1}" {"disabled" if page<=1 else ""}>Назад</button>
        <button name="page" value="{page+1}" {"disabled" if page>=pages else ""}>Вперёд</button></form>"""
    metrics_html = ''.join(f'<div><dt>{e(label)}</dt><dd>{e(str(value))}</dd></div>' for label,value in metrics)
    until = blocked_until()
    if until > time.time() and '429' not in message:
        message = 'HTTP 429. Пауза до '+stamp(until)
    if state['message'].startswith('Ошибка синхронизации'):
        message = state['message']
    options = ''.join(f'<option value="{v}" {"selected" if category == v else ""}>{name}</option>' for v, name in [('', 'Все категории'), ('fridge', 'Холодильники'), ('freezer', 'Морозильники'), ('washer', 'Стиральные машины')])
    scope_options = ''.join(f'<option value="{key}" {"selected" if key==scope else ""}>{label}</option>'
                            for key,label in [('', 'Все записи'),('preview','Предварительные'),('full','Полные'),('errors','С ошибками')])
    cards = []
    for url, updated, raw, pending, validity, preview, urgent, error, seen, retry, name_hit in results:
        try:
            data = json.loads(raw)
            if not isinstance(data,dict) or not isinstance(data.get('fields'),list):
                raise ValueError('Некорректные поля')
        except ValueError:
            cards.append('<article>Не удалось прочитать карточку. Проверьте журнал приложения.</article>')
            continue
        def field(label, section=None):
            return '<br>'.join(e(v).replace('\n', '<br>') for v in values(data, label, section)) or '—'
        issue = f'<p class="inactive">Ошибка загрузки · {e(error)}. Повтор не ранее {stamp(retry)}</p>' if error else ''
        hint = '<p class="match">Совпадение в наименовании объекта. Проверьте модель и условия действия документа.</p>' if name_hit else ''
        if labels_by_url[url]:
            hint+='<p><b>Бренды в документе:</b> '+e(', '.join(labels_by_url[url]))+'</p>'
        if len(values(data,'Наименование хозяйствующего субъекта','Изготовитель'))>1 or len(labels_by_url[url])>1:
            hint+='<small>В документе несколько изготовителей или марок. Связь конкретной модели с заводом требует проверки.</small>'
        kind_code,why=models.scope(data)
        hint+=f'<p><b>{models.TYPES[kind_code]}</b> · {e(why)}</p>'
        if preview:
            ident = url.split('/')[-2]
            title = field('Регистрационный номер','Сведения о документе')
            if title=='—':
                title = 'Запись № '+e(ident)
            action = ('В приоритетной очереди' if urgent else
                      f'<form class="urgent" method="post" action="priority">{hidden}<input type="hidden" name="page" value="{page}"><button name="id" value="{e(ident)}">Загрузить в первую очередь</button></form>')
            cards.append(f"""<article><h2><a href="{e(url)}" target="_blank" rel="noopener">{title}</a></h2>
            <p><strong class="{validity}">{labels[validity]}</strong> · Предварительная запись. Подробные сведения ещё не загружены.</p>
            <p><b>Изготовитель:</b> {field('Наименование хозяйствующего субъекта','Изготовитель')}</p>
            {hint}<p><b>Наименование объекта:</b> {field('Наименование объекта оценки соответствия')}</p>
            <p><b>Вид объекта:</b> {field(KIND)}</p>
            <p><b>Начало действия:</b> {e(data['headings'][0] or '—')} · <b>По:</b> {e(data['headings'][1] or '—')}</p>
            <small>Список проверен {stamp(seen)}</small>{issue}{action}{histories[url]}</article>""")
            continue
        cards.append(f'''<article><h2><a href="{e(url, quote=True)}" target="_blank" rel="noopener">{field('Регистрационный номер', 'Сведения о документе')}</a></h2>
        <p><strong class="{validity}">{labels[validity]}</strong> {"⚠ Ожидается перепроверка. " if pending else ""}<b>Статус при загрузке:</b> {field('Статус действия сертификата (декларации)')}</p>
        <p><b>Изготовитель:</b> {field('Наименование хозяйствующего субъекта', 'Изготовитель')}</p>
        {hint}<p><b>Наименование объекта:</b> {field('Наименование объекта оценки соответствия')}</p>
        <p><b>Идентификатор:</b> {field('Идентификатор объекта оценки соответствия')}</p>
        <p><b>Модели и обозначения отдельных единиц:</b> {field('Заводской номер единичного изделия или обозначение у группы одинаковых единиц продукции')}</p>
        <p><b>Наименование единиц:</b> {field('Наименование единицы объекта оценки соответствия')}</p>
        <p><b>Иные сведения об объекте:</b> {field('Иные сведения об объекте оценки соответствия, обеспечивающие его идентификацию')}</p>
        <p><b>Иные сведения о единице:</b> {field('Иные сведения о единице объекта оценки соответствия, обеспечивающие ее идентификацию')}</p>
        <p><b>Вид объекта:</b> {field(KIND)}</p>
        <p><b>Другие сведения:</b> {field('Иная дополнительная информация')}</p>
        <p><b>Документы об испытаниях:</b> {field('Документ, подтверждающий соответствие')}</p>
        <p><b>Даты в карточке:</b> {e(' / '.join(data.get('headings', []))) or '—'}</p><small>Карточка проверена {stamp(datetime.fromisoformat(updated).timestamp())} · список {stamp(seen)}</small>{issue}{histories[url]}</article>''')
    return f'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Реестр сертификатов</title>
    <style>body{{font:16px system-ui;max-width:1000px;margin:auto;padding:20px;background:#f4f6f9;color:#203047}}h1{{font-size:28px}}form,.status,article{{background:white;padding:18px;border-radius:12px;margin:12px 0}}form{{display:flex;gap:12px;flex-wrap:wrap;align-items:end}}label{{display:grid;gap:5px;flex:1;min-width:180px}}input,select,button{{font:inherit;padding:10px;border:1px solid #aebaca;border-radius:6px;max-width:100%}}button{{background:#275f97;color:white;cursor:pointer}}article h2{{font-size:19px}}p{{line-height:1.4;overflow-wrap:anywhere}}small{{color:#586679}}dl{{display:grid;grid-template-columns:repeat(auto-fit,minmax(185px,1fr));gap:12px}}dl div{{padding:10px;background:#f4f6f9;border-radius:8px}}dt{{font-size:14px;color:#44566a}}dd{{margin:6px 0 0;font-weight:bold}}*{{box-sizing:border-box}}.status{{font-size:13px;padding:10px 14px}}summary{{cursor:pointer;font-weight:600}}.status form{{margin:6px 0 0;padding:0}}.status dt,.status small{{font-size:12px}}.status dl{{gap:6px}}.status dl div{{padding:7px}}.filters{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr))}}label,input,select{{min-width:0;width:100%}}.filters div{{display:flex;align-items:center;gap:15px}}.nav{{align-items:center;padding:10px 14px}}.nav span{{margin-right:auto}}button:disabled{{opacity:.45;cursor:default}}.active{{color:#166749}}.inactive{{color:#9e342b}}.unknown{{color:#845100}}article{{overflow-wrap:anywhere}}a{{color:#225d92}}@media(max-width:720px){{body{{padding:10px}}.filters{{grid-template-columns:1fr}}h1{{font-size:23px}}.nav span{{width:100%}}}}.urgent{{padding:0;margin:10px 0 0}}.urgent button{{font-size:14px}}.status dd{{overflow-wrap:anywhere}}.status dl>div:last-child{{grid-column:1/-1}}.filters div{{flex-wrap:wrap}}.match{{padding:8px 12px;background:#edf5ff;border-left:3px solid #275f97;font-size:14px}}</style>
    <h1>Реестр сертификатов НСПС</h1><a href="models?{e(urlencode(dict(model=model,brand=brand)))}">Справочник моделей и проверка применимости →</a><details class="status"><summary>Состояние синхронизации · загружено {count}</summary><p>{e(message)} {e(warning)}</p>
    <dl>{metrics_html}</dl><small>Время по Минску. Полных карточек: {count}. Пока идёт сверка, показатели могут быть неполными. Прогноз зависит от ограничений реестра.</small>
    <details><summary>Обмен с «Закупкой»</summary><dl>{''.join('<div><dt>'+e(k)+'</dt><dd>'+e(v)+'</dd></div>' for k,v in exchange_rows)}</dl></details>
    <p><a href="notifications">Настроить уведомление о простое</a></p><form method="post" action="update"><button type="submit" {"disabled" if state['running'] else ""}>Обновить из реестра</button></form></details>
    <form method="get" class="filters">
    <label>Модель или часть модели<input name="model" value="{e(model)}"></label>
    <label>Бренд<input name="brand" list="brands" autocomplete="off" placeholder="Все бренды" value="{e(brand)}"></label>
    {brand_options}
    <label>Изготовитель<input name="manufacturer" value="{e(manufacturer)}"></label>
    <label>Категория<select name="category">{options}</select></label>
    <label>Идентификатор объекта<input name="identifier" placeholder="Часть текста идентификатора" value="{e(identifier)}"></label>
    <label>Вид объекта<input name="kind" list="kinds" value="{e(kind)}" placeholder="Например, партия"></label>
    <label>Наименование объекта<input name="name" value="{e(name)}" placeholder="Часть наименования"></label>
    <label>Статус<select name="status">{statuses}</select></label>
    <label>Номер документа<input name="number" value="{e(number)}" placeholder="Номер или часть номера"></label>
    <label>Начало действия<input type="date" name="registered" value="{e(registered)}"></label>
    <label>Действителен по<input type="date" name="valid_to" value="{e(valid_to)}"></label>
    <label>Карточки<select name="scope">{scope_options}</select></label>
    <datalist id="kinds">{kind_options}</datalist><div><button>Найти</button><a href="./">Сбросить</a></div></form>
    <small>Бренд и изготовитель проверяются по документу. Идентификаторы доступны в полных карточках. В предварительных записях модель ищется в наименовании объекта. В полных карточках также проверяются идентификаторы и описания. Время по Минску.</small>{nav}{''.join(cards) or '<p>Совпадений нет. Это не означает, что сертификат отсутствует.</p>'}{nav if pages>1 else ''}</html>'''


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.rstrip('/') in ('/models','/api/v1/models'):
            is_json=parsed.path.rstrip('/')=='/api/v1/models'
            with db() as c:
                c.execute('BEGIN')
                initialize(c)
                result=models.directory(c,parse_qs(parsed.query),time.time())
                suggestions=[] if is_json else models.suggestions(c)
            body=(json.dumps(result,ensure_ascii=False) if is_json else models.render(result,suggestions)).encode()
            self.send_response(200)
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Type',('application/json' if is_json else 'text/html')+'; charset=utf-8')
            self.send_header('Content-Length',str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path.rstrip('/')=='/notifications':
            with db() as c:
                body=alerts.automation(c).encode()
            self.send_response(200)
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Content-Length',str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path.rstrip('/') not in ('', '/index.html'):
            self.send_error(404); return
        try:
            body = render(parse_qs(parsed.query)).encode('utf-8')
        except Exception as exc:
            print('Ошибка базы:', type(exc).__name__, flush=True)
            self.send_error(503, 'Registry temporarily unavailable')
            return
        self.send_response(200); self.send_header('Content-Type', 'text/html; charset=utf-8'); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_request(self,*args,**kwargs):
        # Do not log model numbers or query strings.
        pass

    def do_POST(self):
        if self.path.rstrip('/')=='/priority':
            try:
                size = int(self.headers.get('Content-Length',0))
                if not 0<size<=16384:
                    raise ValueError()
                params = parse_qs(self.rfile.read(size).decode(),max_num_fields=16)
                identifier = params.pop('id',[''])[0]
                with db() as c:
                    initialize(c)
                    if not promote(c,identifier,time.time()):
                        self.send_error(409,'Record already loaded or unavailable')
                        return
                start_collection()
                self.send_response(303)
                self.send_header('Location','./?'+urlencode(params,doseq=True))
                self.end_headers()
            except ValueError:
                self.send_error(400)
            except sqlite3.Error:
                self.send_error(503)
            return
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


def export_scheduler():
    last = 0
    last_scan = None
    while True:
        try:
            with db() as c:
                row = c.execute('SELECT data FROM registry_control WHERE id=1').fetchone()
                control = json.loads(row[0]) if row else {}
            complete = control.get('last_complete_id')
            elapsed = time.monotonic() - last
            if not last or elapsed >= export_v2.INTERVAL or (complete and complete != last_scan and elapsed >= 300):
                export_v2.publish(db)
                last = time.monotonic()
                last_scan = complete
        except Exception as exc:
            print('Обмен v2:', type(exc).__name__, getattr(exc, 'code', ''), flush=True)
            # Retry a failed export after five minutes without affecting collection.
            time.sleep(300)
            continue
        time.sleep(60)


if __name__ == '__main__':
    with db() as cursor:
        initialize(cursor)
    threading.Thread(target=alerts.monitor,args=(db,),daemon=True).start()
    threading.Thread(target=export_scheduler,daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    start_collection()
    ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '8099'))), Handler).serve_forever()
