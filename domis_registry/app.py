import csv
import json
import logging
import os
import re
import secrets
import sqlite3
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from catalog_match import CATALOG_URL, compare
from registry_export import collect, csv_bytes
import registry_store
import registry_view

URL = "https://danger.gskp.by/products-registry"
INGRESS_IP = "172.30.32.2"
SNAPSHOT = Path("/data/registry-response.html")
EXPORT_DIAGNOSTIC = Path("/data/registry-filter-response.html")
EXPORT = Path("/data/registry-export.csv")
BATCH_EXPORT = Path("/data/registry-export-all.csv")
MATCH_REPORT = Path("/data/domis-registry-matches.csv")
FILTERS = Path("/data/registry-filters.json")
DATABASE = Path("/data/registry.sqlite3")
PUBLIC_DATA = Path("/share/procurement/registry-records.json")
OPTIONS = {}
DELIVERY_LOCK = threading.Lock()
RUN_LOCK = threading.Lock()
MINSK = timezone(timedelta(hours=3))
DEFAULT_FILTERS = {
    "name": [
        "холодильник", "морозильник", "стиральная машина", "посудомоечная машина",
        "пылесос", "кондиционер", "варочная панель", "микроволновая печь",
    ],
    "tnved": [],
}
TOKEN = secrets.token_urlsafe()
MAX_BYTES = 5 * 1024 * 1024
batch_running = False
batch_status = ""


class SameHostRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc.lower() != urlsplit(req.full_url).netloc.lower():
            raise HTTPError(newurl, code, "Redirect outside source host", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def registry_tls_context():
    context = ssl.create_default_context()
    # Require the chain to reach a trusted root, even with the issuer supplied here.
    context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(
        cafile=Path(__file__).with_name("globalsign-r6-alphassl-2025.pem")
    )
    return context


def fetch_registry(url):
    request = Request(url, headers={"User-Agent": "DomisRegistry/0.5.1"})
    opener = build_opener(SameHostRedirect(), HTTPSHandler(context=registry_tls_context()))
    with opener.open(request, timeout=12) as response:
        content_type = response.headers.get_content_type()
        body = response.read(MAX_BYTES + 1)
        if content_type != "text/html" or not body.strip() or len(body) > MAX_BYTES:
            raise ValueError(f"Неожиданный ответ: {content_type}, {len(body)} байт")
        if response.geturl() != url:
            raise ValueError("Реестр перенаправил запрос на другой адрес")
        return response.status, body


def save_file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def telegram_destination():
    token = str(OPTIONS.get('registry_telegram_token') or '').strip()
    chat = str(OPTIONS.get('registry_telegram_chat') or '').strip()
    topic = OPTIONS.get('registry_telegram_topic_id')
    if not token or not chat or topic is None:
        return None
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]{20,}', token) or not re.fullmatch(r'-\d{1,20}', chat):
        raise ValueError('Проверьте параметры бота и ID группы Telegram')
    if type(topic) is not int or topic <= 0:
        raise ValueError('ID темы Telegram должен быть положительным числом')
    return token, chat, topic


def send_telegram(token, chat, topic, message):
    payload = {'chat_id': chat, 'text': message, 'link_preview_options': {'is_disabled': True}}
    if topic is not None:
        payload['message_thread_id'] = topic
    request = Request(f'https://api.telegram.org/bot{token}/sendMessage',
                      data=json.dumps(payload).encode('utf-8'),
                      headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with build_opener(SameHostRedirect()).open(request, timeout=15) as response:
            if not json.loads(response.read(65536)).get('ok'):
                raise ValueError('Telegram не подтвердил отправку')
    except HTTPError as error:
        error.close()
        raise ValueError(f'Telegram вернул HTTP {error.code}. Проверьте параметры чата и права бота.') from None
    except (OSError, ValueError, AttributeError):
        raise ValueError('Не удалось подтвердить отправку в Telegram') from None


def test_telegram():
    destination = telegram_destination()
    if destination is None:
        raise ValueError('Заполните токен бота, ID группы и ID темы в настройках приложения')
    send_telegram(*destination, 'Domis Registry · тестовое уведомление. Проверка темы Telegram.')
    return f'Тестовое уведомление отправлено в тему {destination[2]}.'


def deliver_pending(send=None):
    destination = telegram_destination()
    if destination is None:
        return 0
    if not DELIVERY_LOCK.acquire(blocking=False):
        return 0
    count = 0
    try:
        with registry_store.database(DATABASE) as db:
            queued = registry_store.pending(db)
        for entry in queued:
            record = json.loads(entry['payload'])
            message = ('Новая запись в реестре продукции\n' + str(record['title'])[:2000] +
                       '\nМера: ' + str(record.get('measure') or 'не указана')[:800] + '\n' + str(record['url'])[:800])
            (send or send_telegram)(*destination, message)
            with registry_store.database(DATABASE) as db:
                registry_store.mark_sent(db, entry['record'])
            count += 1
        return count
    finally:
        DELIVERY_LOCK.release()


def operation_error(source, message=None):
    try:
        with registry_store.database(DATABASE) as db:
            if message:
                registry_store.set_error(db, source, message)
            else:
                registry_store.clear_error(db, source)
    except sqlite3.Error:
        logging.exception("Не удалось сохранить статус операции")


def retry_registry_notifications():
    try:
        count = deliver_pending()
    except (OSError, ValueError, sqlite3.Error) as error:
        operation_error("Уведомления в тему", str(error))
        raise
    if count:
        operation_error("Уведомления в тему")
    return count


def format_time(seconds):
    return datetime.fromtimestamp(seconds, MINSK).strftime("%d.%m.%Y %H:%M (UTC+3)")


def deliver_error_alerts():
    chat = str(OPTIONS.get('registry_telegram_error_chat') or '').strip()
    if not chat:
        return
    token = str(OPTIONS.get('registry_telegram_token') or '').strip()
    if not re.fullmatch(r'[1-9]\d{0,19}', chat) or not re.fullmatch(r'\d+:[A-Za-z0-9_-]{20,}', token):
        raise ValueError('Для личных уведомлений укажите токен бота и положительный ID личного чата')
    with registry_store.database(DATABASE) as db:
        pending = registry_store.pending_errors(db)
    for event in pending:
        message = (f"Domis Registry · {event['source']}\n"
                   f"{format_time(event['occurred'] / 1e9)}\n{event['message'][:3000]}")
        send_telegram(token, chat, None, message)
        with registry_store.database(DATABASE) as db:
            registry_store.mark_error_notified(db, event['source'], event['occurred'])
    if pending:
        operation_error("Личные уведомления")


def export_public_records():
    with registry_store.database(DATABASE) as db:
        rows = registry_store.records(db)
    payload = json.dumps({'version': 1, 'records': rows}, ensure_ascii=False).encode('utf-8')
    save_file(PUBLIC_DATA, payload)


def read_filters():
    if FILTERS.exists():
        return json.loads(FILTERS.read_text(encoding="utf-8"))
    return DEFAULT_FILTERS


def save_filters(fields):
    filters = {}
    for field in DEFAULT_FILTERS:
        lines = fields.get(field, [""])[0].splitlines()
        values = list(dict.fromkeys(line.strip() for line in lines if line.strip()))
        if len(values) > 30 or any(len(value) > 100 for value in values):
            raise ValueError("Можно сохранить до 30 значений каждого вида, до 100 символов на строку")
        if field == "tnved" and any(not re.fullmatch(r"[0-9]{4,10}", value) for value in values):
            raise ValueError("Каждый код ТН ВЭД должен содержать от 4 до 10 цифр")
        filters[field] = values
    save_file(FILTERS, json.dumps(filters, ensure_ascii=False).encode("utf-8"))
    return f"Сохранено ключевых слов: {len(filters['name'])}. Кодов ТН ВЭД: {len(filters['tnved'])}."


def probe():
    status, body = fetch_registry(URL)
    save_file(SNAPSHOT, body)
    return f"HTTP {status}. Получен HTML, {len(body)} байт."


def fetch_rows(field, value, *, all_pages=False):
    last_response = None

    def fetch_page(url):
        nonlocal last_response
        if all_pages:
            time.sleep(0.5)
        last_response = None
        _, last_response = fetch_registry(url)
        return last_response.decode("utf-8")

    try:
        if all_pages:
            return collect(fetch_page, URL, field, value, page_limit=None)
        return collect(fetch_page, URL, field, value)
    except ValueError as error:
        if last_response is not None:
            save_file(EXPORT_DIAGNOSTIC, last_response)
            raise ValueError(f"{error}. Ответ для диагностики сохранён") from error
        raise


def export_registry(field, value):
    rows, total = fetch_rows(field, value)
    save_file(EXPORT, csv_bytes(rows))
    if total == 0:
        return f"По фильтру «{value}» реестр не нашёл записей."
    summary = f"Фильтр «{value}». Выгружено {len(rows)} из {total} записей."
    if len(rows) < total:
        summary += " В CSV сохранены первые две страницы."
    return summary


def compare_with_catalog():
    request = Request(CATALOG_URL, headers={"User-Agent": "DomisRegistry/0.5.1"})
    with build_opener(SameHostRedirect()).open(request, timeout=20) as response:
        payload = response.read(MAX_BYTES + 1)
        if len(payload) > MAX_BYTES:
            raise ValueError("Каталог domis.by превышает допустимый размер")
    registry = BATCH_EXPORT.read_text(encoding="utf-8-sig")
    report, products, matches = compare(registry, payload)
    save_file(MATCH_REPORT, report)
    return f"Товаров в каталоге: {products}. Возможных совпадений: {matches}."


def run_batch(filters=None):
    global batch_running, batch_status
    unique = {}
    phase = "Сверка с каталогом"
    source = "Проверка реестра" if filters is not None else phase
    summary = ""
    try:
        if filters is not None:
            for index, (field, value) in enumerate(filters, 1):
                phase = f"Выгрузка по фильтру «{value}»"
                batch_status = f"Проверяется фильтр {index} из {len(filters)} · {value}"
                rows, total = fetch_rows(field, value, all_pages=True)
                if total is None or len(rows) != total:
                    raise ValueError(f"Фильтр «{value}»: получена неполная выгрузка")
                for row in rows:
                    unique.setdefault(row["record"], row)
            phase = "Сохранение общего CSV"
            save_file(BATCH_EXPORT, csv_bytes(unique.values()))
            phase = "Сохранение базы реестра"
            with registry_store.database(DATABASE) as db:
                result = registry_store.store_complete(db, unique.values())
            phase = "Обновление данных рабочего места"
            export_public_records()
            operation_error(source)
            summary = (f"Проверено фильтров: {len(filters)}. Уникальных записей: {len(unique)}. "
                       + ("Начальная база сохранена без уведомлений. " if result['baseline'] else
                          f"Новых записей: {result['new']}. "))
            try:
                delivered = retry_registry_notifications()
                if delivered:
                    summary += f"Отправлено уведомлений: {delivered}. "
            except ValueError as exc:
                summary += f"{exc}. "
        phase = "Сверка с каталогом"
        source = phase
        batch_status = summary + "Загружается каталог domis.by."
        batch_status = summary + compare_with_catalog()
        operation_error(source)
    except (OSError, ValueError, csv.Error, sqlite3.Error) as error:
        batch_status = f"{summary}Ошибка на этапе «{phase}» · {error}"
        operation_error(source, f"{phase} · {error}")
    finally:
        with RUN_LOCK:
            batch_running = False
        logging.info("%s", batch_status)


def start_batch(*, compare_only=False):
    global batch_running, batch_status
    filters = None
    if compare_only:
        if not BATCH_EXPORT.exists():
            raise ValueError("Сначала создайте общую выгрузку реестра")
    else:
        filters = [(field, value) for field, values in read_filters().items() for value in values]
        if not filters:
            raise ValueError("Добавьте хотя бы один ключевой запрос или код ТН ВЭД")
    with RUN_LOCK:
        if batch_running:
            return "Общая выгрузка уже выполняется."
        batch_running = True
        batch_status = "Сверка запущена." if compare_only else "Общая выгрузка запущена."
    threading.Thread(target=run_batch, args=(filters,), daemon=True).start()
    return ""


def scheduler():
    """Periodically check the registry and retry previously failed notifications."""
    next_attempt = 0
    while True:
        now = time.time()
        try:
            with registry_store.database(DATABASE) as db:
                complete = db.execute("SELECT value FROM registry_state WHERE key='last_complete'").fetchone()
            interval = int(OPTIONS.get('registry_poll_hours') or 24) * 3600
            due = int(complete['value']) + interval if complete else 0
            if now >= max(due, next_attempt) and not batch_running:
                next_attempt = now + 900
                start_batch()
                operation_error("Планировщик")
        except (OSError, ValueError, sqlite3.Error) as exc:
            logging.warning('Проверка реестра: %s', exc)
            operation_error("Планировщик", str(exc))
        try:
            retry_registry_notifications()
        except (OSError, ValueError, sqlite3.Error) as exc:
            logging.warning('Очередь Telegram: %s', exc)
        try:
            deliver_error_alerts()
        except (OSError, ValueError, sqlite3.Error) as exc:
            logging.warning('Личные уведомления: %s', exc)
            operation_error("Личные уведомления", str(exc))
        time.sleep(300)


class Handler(BaseHTTPRequestHandler):
    def send_content(self, status, content, mime, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(content)

    def show_page(self, status_message="", action=""):
        result = f'<p role="status">{escape(status_message)}</p>' if status_message else ""
        download = '<p><a href="./snapshot">Скачать последний ответ HTML</a></p>' if SNAPSHOT.exists() else ""
        csv_download = '<p><a href="./csv">Скачать CSV последней успешной выгрузки</a></p>' if EXPORT.exists() else ""
        diagnostic_download = '<p><a href="./filter-response">Скачать HTML последней ошибки выгрузки</a></p>' if EXPORT_DIAGNOSTIC.exists() else ""
        filters = read_filters()
        batch_download = (
            '<p><a href="./batch-csv">Скачать последний общий CSV</a></p>'
            if BATCH_EXPORT.exists() else ""
        )
        match_download = (
            '<p><a href="./matches">Скачать последний отчёт сверки</a></p>'
            if MATCH_REPORT.exists() else ""
        )
        running = batch_running
        status = batch_status
        batch_result = f'<p role="status">{escape(status)}</p>' if status else ""
        batch_disabled = " disabled" if running else ""
        refresh = '<meta http-equiv="refresh" content="3;url=./">' if running else ""
        with registry_store.database(DATABASE) as db:
            record_count = db.execute('SELECT count(*) FROM registry_records').fetchone()[0]
            pending_count = db.execute('SELECT count(*) FROM registry_outbox WHERE sent IS NULL').fetchone()[0]
            baseline = bool(db.execute("SELECT 1 FROM registry_state WHERE key='baseline_complete'").fetchone())
            completed = db.execute("SELECT value FROM registry_state WHERE key='last_complete'").fetchone()
            errors = db.execute("SELECT * FROM registry_errors ORDER BY occurred DESC").fetchall()
        last_check = format_time(int(completed['value'])) if completed else "ожидается первая проверка"
        error_items = "".join(
            f"<li><strong>{escape(error['source'])}</strong> · "
            f"{format_time(error['occurred'] / 1e9)}"
            f"{' · устранена' if not error['active'] else ''}<br>{escape(error['message'])}</li>"
            for error in errors
        )
        error_status = f"<ul>{error_items}</ul>" if errors else "<p>Ошибок пока нет.</p>"
        database_status = (f'В базе записей: {record_count}. В очереди Telegram: {pending_count}.' if baseline else
                           'Начальная база ещё не создана; первая полная выгрузка пройдёт без уведомлений.')
        options = "".join(
            f'<option value="{escape(field + ":" + value)}">{escape(label + " · " + value)}</option>'
            for field, label in (("name", "Наименование"), ("tnved", "ТН ВЭД"))
            for value in filters[field]
        )
        saved_control = f"""
<form method="post" action="./export">
  <input type="hidden" name="token" value="{TOKEN}">
  <label>Сохранённый фильтр <select name="preset">{options}</select></label>
  <button>Выгрузить CSV</button>
</form>""" if options else ""
        names = escape("\n".join(filters["name"]))
        codes = escape("\n".join(filters["tnved"]))
        page = f"""<!doctype html>
<html lang="ru">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{refresh}
<title>Domis Registry</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 1rem/1.5 system-ui, sans-serif; margin: 0; }}
main {{ max-width: 84rem; margin: auto; padding: clamp(1rem, 3vw, 2.5rem); }}
h1 {{ margin: 0 0 1.4rem; line-height: 1.15; font-size: clamp(1.65rem, 4vw, 2.25rem); }}
h2 {{ margin: 0 0 .8rem; font-size: 1.18rem; }}
.blocks {{ display: grid; grid-template-columns: minmax(0, 1fr); gap: 1rem; align-items: start; }}
.block {{
  min-width: 0; padding: 1rem; border: 1px solid color-mix(in srgb, CanvasText 22%, Canvas);
  border-radius: .65rem; overflow-wrap: anywhere;
}}
@media (min-width: 44rem) {{ .blocks {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }} }}
@media (min-width: 68rem) {{ .blocks {{ grid-template-columns: 1fr 1.2fr .8fr; }} }}
button, select, input, textarea {{ font: inherit; max-width: 100%; box-sizing: border-box; }}
button {{ padding: .5rem .8rem; cursor: pointer; text-align: left; }}
form, details, p {{ margin: .75rem 0; }}
summary {{ cursor: pointer; }}
label {{ display: block; margin-bottom: .65rem; }}
select, input:not([type="hidden"]), textarea {{ display: block; width: 100%; margin-top: .25rem; }}
.block > :last-child {{ margin-bottom: 0; }}
</style>
<main>
<h1>Реестр опасной продукции</h1>
<div class="blocks">
<section class="block" aria-labelledby="batch-heading">
<h2 id="batch-heading">Общая выгрузка и сверка</h2>
<p>{escape(database_status)}</p>
<p>Последняя успешная проверка · {escape(last_check)}</p>
<p><a href="./registry">Открыть базу реестра</a> · <a href="./registry.xlsx">Скачать Excel</a></p>
<form method="post" action="./batch">
  <input type="hidden" name="token" value="{TOKEN}">
  <button{batch_disabled}>Выгрузить все фильтры</button>
</form>
<form method="post" action="./compare">
  <input type="hidden" name="token" value="{TOKEN}">
  <button{batch_disabled}>Сверить последний общий CSV с domis.by</button>
</form>
{batch_result}
{result if action in ("/batch", "/compare", "/retry", "/telegram-test") else ""}
<form method="post" action="./telegram-test">
  <input type="hidden" name="token" value="{TOKEN}">
  <button>Отправить тестовое уведомление</button>
</form>
<form method="post" action="./retry">
  <input type="hidden" name="token" value="{TOKEN}">
  <button>Повторить отправку ожидающих уведомлений</button>
</form>
<p><a href="./">Обновить статус</a></p>
{match_download}
{batch_download}
</section>
<section class="block" aria-labelledby="search-heading">
<h2 id="search-heading">Поиск по фильтру</h2>
<p>Выгрузка по одному фильтру сохраняет до двух страниц.</p>
{saved_control}
<details>
<summary>Разовый поиск</summary>
<form method="post" action="./export">
  <input type="hidden" name="token" value="{TOKEN}">
  <label>Фильтр
    <select name="field">
      <option value="name">Наименование</option>
      <option value="tnved">Код ТН ВЭД</option>
    </select>
  </label>
  <label>Значение <input name="value" required maxlength="100"></label>
  <button>Выгрузить CSV</button>
</form>
</details>
{result if action in ("/export", "/filters") else ""}
{csv_download}
<details>
<summary>Настройка сохранённых фильтров</summary>
<p>Введите по одному ключевому слову, фразе или коду на строку.</p>
<form method="post" action="./filters">
  <input type="hidden" name="token" value="{TOKEN}">
  <label>Ключевые слова<textarea name="name" rows="8" maxlength="3030">{names}</textarea></label>
  <label>Коды ТН ВЭД<textarea name="tnved" rows="4" maxlength="330">{codes}</textarea></label>
  <button>Сохранить фильтры</button>
</form>
</details>
</section>
<section class="block" aria-labelledby="diagnostics-heading">
<h2 id="diagnostics-heading">Диагностика</h2>
<h3>Последние ошибки</h3>
{error_status}
<form method="post" action="./probe">
  <input type="hidden" name="token" value="{TOKEN}">
  <button>Проверить соединение</button>
</form>
{result if action == "/probe" else ""}
{diagnostic_download}
{download}
</section>
</div>
</main>
</html>"""
        self.send_content(200, page.encode(), "text/html; charset=utf-8")

    def do_GET(self):
        if self.client_address[0] != INGRESS_IP:
            return self.send_error(403)
        if self.path == "/":
            return self.show_page()
        target = urlsplit(self.path)
        if target.path == "/registry":
            raw_page = parse_qs(target.query).get("page", ["1"])[0]
            page = max(1, int(raw_page)) if re.fullmatch(r"[0-9]{1,9}", raw_page) else 1
            with registry_store.database(DATABASE) as db:
                html = registry_view.table(db, page)
            return self.send_content(200, html.encode(), "text/html; charset=utf-8")
        if self.path == "/registry.xlsx":
            with registry_store.database(DATABASE) as db:
                workbook = registry_view.excel(db)
            return self.send_content(
                200, workbook, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "domis-registry.xlsx",
            )
        if self.path == "/snapshot" and SNAPSHOT.exists():
            return self.send_content(200, SNAPSHOT.read_bytes(), "application/octet-stream", SNAPSHOT.name)
        if self.path == "/csv" and EXPORT.exists():
            return self.send_content(200, EXPORT.read_bytes(), "text/csv; charset=utf-8", EXPORT.name)
        if self.path == "/batch-csv" and BATCH_EXPORT.exists():
            return self.send_content(200, BATCH_EXPORT.read_bytes(), "text/csv; charset=utf-8", BATCH_EXPORT.name)
        if self.path == "/matches" and MATCH_REPORT.exists():
            return self.send_content(200, MATCH_REPORT.read_bytes(), "text/csv; charset=utf-8", MATCH_REPORT.name)
        if self.path == "/filter-response" and EXPORT_DIAGNOSTIC.exists():
            return self.send_content(
                200, EXPORT_DIAGNOSTIC.read_bytes(), "application/octet-stream", EXPORT_DIAGNOSTIC.name
            )
        self.send_error(404)

    def do_POST(self):
        if self.client_address[0] != INGRESS_IP:
            return self.send_error(403)
        if self.path not in ("/probe", "/export", "/filters", "/batch", "/compare", "/retry", "/telegram-test"):
            return self.send_error(404)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                raise ValueError("Invalid request size")
            fields = parse_qs(self.rfile.read(length).decode("ascii"))
        except ValueError:
            return self.send_error(400)
        if fields.get("token") != [TOKEN]:
            return self.send_error(403)
        try:
            if self.path == "/batch":
                result = start_batch()
            elif self.path == "/retry":
                result = f"Отправлено уведомлений: {retry_registry_notifications()}."
            elif self.path == "/telegram-test":
                result = test_telegram()
            elif self.path == "/compare":
                result = start_batch(compare_only=True)
            elif self.path in ("/export", "/probe") and batch_running:
                result = "Дождитесь завершения общей выгрузки."
            elif self.path == "/export":
                if "preset" in fields:
                    field, _, value = fields["preset"][0].partition(":")
                    if value not in read_filters().get(field, []):
                        raise ValueError("Сохранённый фильтр не найден")
                else:
                    field = fields.get("field", [""])[0]
                    value = fields.get("value", [""])[0].strip()
                result = export_registry(field, value)
            elif self.path == "/filters":
                result = save_filters(fields)
            else:
                result = probe()
        except (OSError, ValueError, sqlite3.Error) as error:
            result = f"Ошибка: {error}"
        if result:
            logging.info("%s", result)
        self.show_page(result, self.path)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    options_path = Path('/data/options.json')
    if options_path.exists():
        OPTIONS = json.loads(options_path.read_text(encoding='utf-8'))
    threading.Thread(target=scheduler, daemon=True).start()
    logging.info("Domis Registry: ready on port 8099")
    HTTPServer(("0.0.0.0", 8099), Handler).serve_forever()
