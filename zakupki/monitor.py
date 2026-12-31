import base64
import csv
import hashlib
import hmac
import imaplib
import html
import io
import ipaddress
import json
import math
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import contextmanager, closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import default as email_policy
from email.utils import parseaddr
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile
from stock_import import LOCATIONS, parse_stock_workbook
import inventory
import certificates
import certificates_v2
import stock_norms as inventory_norms
import inventory_views
import registry_match
import stock_export
import norm_excel
import stock_delivery
import established_prices

LIMIT = 32 * 1024 * 1024
DATA = Path(os.getenv("DATA_DIR", "/data"))
TOKEN = secrets.token_urlsafe(32)
EDITOR_PORT = 8100
EDITOR_SESSION = "__Host-purchase_session"
EDITOR_LOGIN = "__Host-purchase_login"
EDITOR_SESSION_SECONDS = 7 * 86400
EDITOR_ACTIONS = frozenset({"add", "watch", "remove", "model_bind", "model_clear", "model_missing",
                            "stock_bind", "stock_unbind", "stock_norms", "inventory_add", "inventory_bind",
                            "inventory_ignore", "inventory_restore", "inventory_unbind", "inventory_update",
                            "inventory_norm_save", "inventory_norm_save_all", "inventory_archive_products", "inventory_restore_products", "match_bind", "match_manual", "check_stock_mail", "stock_region_save",
                            "stock_location_save", "stock_location_alias", "stock_structure_save_all", "inventory_update_all", "stock_aliases_save_all", "norm_import_apply", "watch_note_save", "stock_reports_save_all", "stock_report_retry", "price_mail_rule_save", "check_price_mail", "manual_purchase_save", "inventory_watch_attach", "certificate_confirm", "certificate_unlink", "certificate_resolve"})
IMPORT_LIMIT = 5 * 1024 * 1024
XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
LOCK = threading.Lock()
NOTIFICATION_SETTINGS_LOCK = threading.Lock()
OPTIONS = {}
TARGET_TYPES = {"buy": "Лимит закупки", "gap_amount": "Разница с конкурентом, BYN",
                "gap_percent": "Разница с конкурентом, %"}
LAST_ERROR = ""
MAIL_CHECK = {"checked": 0, "status": "Проверка ещё не проводилась.", "messages": []}
MAIL_SCAN = {}  # In-memory cursor; an interrupted scan restarts safely after a process restart.
CERT_IMPORT = {'message': 'Проверка выгрузки ещё не проводилась.', 'last_checked': 0}
PRICE_MAIL_CHECK = {"checked": 0, "status": "Проверка ещё не проводилась."}
URL_KEYS = ("competitor_url", "catalog_url")
MODEL_LETTERS = str.maketrans("авексмнортху", "abekcmhoptxy")
COMMENT_SCRIPT = r'''(() => {
  let openDialog = null;
  function syncDialog() {
    const target = document.getElementById(location.hash.slice(1));
    const dialog = (target && target.classList.contains('comment-overlay'))
      ? target : document.querySelector('.comment-overlay.visible');
    if (dialog) {
      openDialog = dialog;
      const field = dialog.querySelector('textarea');
      if (field) field.focus({preventScroll: true});
      return;
    }
    openDialog = null;
    if (target && target.matches('tr[id]')) {
      const link = target.querySelector('a');
      if (link) link.focus({preventScroll: true});
    }
  }
  function restoreAfterNavigation() {
    const expectedHash = location.hash;
    window.requestAnimationFrame(() => {
      if (location.hash === expectedHash && (document.activeElement === document.body || document.activeElement === document.documentElement)) syncDialog();
    });
  }
  window.addEventListener('hashchange', () => {
    syncDialog();
    restoreAfterNavigation();
  });
  window.addEventListener('load', restoreAfterNavigation);
  document.addEventListener('keydown', (event) => {
    if (!openDialog) return;
    if (event.key === 'Escape') {
      const cancel = openDialog.querySelector('[data-comment-cancel]');
      if (cancel) { event.preventDefault(); cancel.click(); }
      return;
    }
    if (event.key !== 'Tab') return;
    const controls = Array.from(openDialog.querySelectorAll('textarea:not([disabled]), button:not([disabled]), a[href]'));
    if (!controls.length) return;
    const index = controls.indexOf(document.activeElement);
    if ((!event.shiftKey && (index < 0 || index === controls.length - 1)) ||
        (event.shiftKey && (index <= 0))) {
      event.preventDefault();
      controls[event.shiftKey ? controls.length - 1 : 0].focus();
    }
  });
  syncDialog();
})();'''
COMMENT_SCRIPT_HASH = base64.b64encode(hashlib.sha256(COMMENT_SCRIPT.encode('utf-8')).digest()).decode('ascii')

WATCH_SCRIPT = r'''(() => {
  const form = document.getElementById('watch-filters');
  if (!form || !window.fetch || !window.AbortController || !window.DOMParser) return;
  const status = document.getElementById('watch-filter-status');
  const topButton = document.getElementById('watch-top');
  const mobileFilters = document.getElementById('watch-mobile-filters');
  let timer = null, pending = null, serial = 0, dirty = false;
  if (window.matchMedia('(max-width: 600px)').matches) mobileFilters.open = false;
  document.documentElement.classList.add('watch-js');

  function badge() {
    let count = 0;
    for (const field of form.querySelectorAll('select, input')) {
      if (field.name === 'watch_q') continue;
      if (field.value && !(field.name === 'order' && field.value === 'signal')) count++;
    }
    document.getElementById('watch-filter-count').textContent = count ? ` (${count})` : '';
  }
  function updateTop() {
    const table = document.querySelector('.watch-scroll');
    topButton.hidden = !(window.scrollY > 300 || (table && table.scrollTop > 250));
  }
  window.addEventListener('scroll', updateTop, {passive: true});
  document.addEventListener('scroll', updateTop, true);
  topButton.addEventListener('click', () => {
    const table = document.querySelector('.watch-scroll');
    if (table) table.scrollTo({top: 0, behavior: 'smooth'});
    window.scrollTo({top: 0, behavior: 'smooth'});
  });
  function invalidate() {
    serial++;
    dirty = true;
    if (timer !== null) clearTimeout(timer);
    if (pending) pending.abort();
    pending = null;
    badge();
    form.setAttribute('aria-busy', 'true');
    status.textContent = 'Обновление списка…';
    const link = document.getElementById('watch-export');
    if (link) link.setAttribute('aria-disabled', 'true');
  }
  async function apply() {
    const requestId = serial;
    const controller = new AbortController();
    pending = controller;
    const url = new URL(form.action, window.location.href);
    url.search = new URLSearchParams(new FormData(form)).toString();
    url.hash = 'watchlist';
    try {
      const response = await fetch(url.href, {credentials: 'same-origin', signal: controller.signal});
      if (!response.ok) throw new Error('request failed');
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (requestId !== serial) return;
      if (document.querySelector('.comment-overlay:target, .comment-overlay.visible')) {
        status.textContent = 'Список обновится после закрытия комментария.';
        return;
      }
      const result = doc.getElementById('watch-results');
      const modals = doc.getElementById('watch-modals');
      const counter = doc.getElementById('watch-count');
      const exportLink = doc.getElementById('watch-export');
      if (!result || !modals || !counter || !exportLink) throw new Error('invalid response');
      document.getElementById('watch-results').replaceWith(result);
      document.getElementById('watch-modals').replaceWith(modals);
      document.getElementById('watch-count').textContent = counter.textContent;
      document.getElementById('watch-export').setAttribute('href', exportLink.getAttribute('href'));
      document.getElementById('watch-export').removeAttribute('aria-disabled');
      history.replaceState(null, '', url.href);
      dirty = false;
      status.textContent = '';
      form.removeAttribute('aria-busy');
      updateTop();
    } catch (error) {
      if (requestId !== serial || error.name === 'AbortError') return;
      document.documentElement.classList.remove('watch-js');
      document.getElementById('watch-export').removeAttribute('aria-disabled');
      form.removeAttribute('aria-busy');
      status.textContent = 'Не удалось обновить список. Нажмите «Применить».';
    }
  }
  form.addEventListener('input', event => {
    if (!document.documentElement.classList.contains('watch-js') || event.target.tagName !== 'INPUT') return;
    invalidate();
    timer = setTimeout(apply, 400);
  });
  form.addEventListener('change', event => {
    if (!document.documentElement.classList.contains('watch-js') || event.target.tagName !== 'SELECT') return;
    invalidate();
    apply();
  });
  form.addEventListener('submit', event => {
    if (!document.documentElement.classList.contains('watch-js')) return;
    event.preventDefault();
    invalidate();
    apply();
  });
  document.getElementById('watch-reset').addEventListener('click', event => {
    if (!document.documentElement.classList.contains('watch-js')) return;
    event.preventDefault();
    for (const field of form.querySelectorAll('select, input')) {
      field.value = field.name === 'order' ? 'signal' : '';
    }
    invalidate();
    apply();
  });
  document.getElementById('watch-export').addEventListener('click', event => {
    if (event.currentTarget.getAttribute('aria-disabled') === 'true') event.preventDefault();
  });
  window.addEventListener('hashchange', () => {
    if (dirty && document.documentElement.classList.contains('watch-js') && !document.querySelector('.comment-overlay:target, .comment-overlay.visible')) {
      invalidate();
      apply();
    }
  });
  badge();
  updateTop();
})();'''
WATCH_SCRIPT_HASH = base64.b64encode(hashlib.sha256(WATCH_SCRIPT.encode('utf-8')).digest()).decode('ascii')
AUDIT_CONTEXT = threading.local()

NAME_SCRIPT = r'''(() => {
  const field = document.querySelector('input[data-original-name]');
  if (!field) return;
  field.form.addEventListener('submit', event => {
    if (field.value.trim() !== field.dataset.originalName.trim() &&
        !window.confirm('Изменить название товара?\n\nБыло: ' + (field.dataset.originalName || 'не указано') + '\nСтанет: ' + (field.value.trim() || 'не указано'))) event.preventDefault();
  });
  document.querySelectorAll('[data-restore-name]').forEach(button => button.addEventListener('click', () => {
    field.value = button.dataset.restoreName;
    field.focus();
  }));
})();'''
NAME_SCRIPT_HASH = base64.b64encode(hashlib.sha256(NAME_SCRIPT.encode('utf-8')).digest()).decode('ascii')


class FormError(ValueError):
    pass


@contextmanager
def database():
    conn = sqlite3.connect(DATA / "prices.sqlite3")
    conn.row_factory = sqlite3.Row
    conn.create_function('casefold_text', 1, lambda value: (value or '').casefold(), deterministic=True)
    conn.create_function('audit_actor', 0, lambda: getattr(AUDIT_CONTEXT, 'actor', ''))
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def initialize():
    DATA.mkdir(parents=True, exist_ok=True)
    with database() as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS watch (
                item TEXT PRIMARY KEY, name TEXT NOT NULL, target INTEGER,
                target_type TEXT NOT NULL DEFAULT 'buy'
            );
            CREATE TABLE IF NOT EXISTS watch_changes (
                id INTEGER PRIMARY KEY, item TEXT NOT NULL, changed INTEGER NOT NULL,
                actor TEXT NOT NULL, field TEXT NOT NULL, old_value TEXT, new_value TEXT
            );
            CREATE INDEX IF NOT EXISTS watch_changes_item ON watch_changes(item,id DESC);
            CREATE TABLE IF NOT EXISTS imported_catalog_names (
                item TEXT PRIMARY KEY, name TEXT NOT NULL, imported INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS product_name_updated (item TEXT PRIMARY KEY, updated INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS sources (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'unassigned'
            );
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY, digest TEXT NOT NULL,
                captured INTEGER NOT NULL, generated TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS price_observations (
                day TEXT PRIMARY KEY, snapshot INTEGER NOT NULL, observed INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS market_observation_days (
                day TEXT PRIMARY KEY, observed INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS offers (
                snapshot INTEGER NOT NULL, item TEXT NOT NULL, source TEXT NOT NULL,
                retail INTEGER, cost INTEGER, stock INTEGER,
                PRIMARY KEY (snapshot, item, source)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS offers_item ON offers(item, snapshot);
            CREATE TABLE IF NOT EXISTS offer_stock_labels (
                snapshot INTEGER NOT NULL, item TEXT NOT NULL, source TEXT NOT NULL,
                label TEXT NOT NULL, PRIMARY KEY (snapshot,item,source)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value INTEGER);
            CREATE TABLE IF NOT EXISTS stock_articles (
                article TEXT PRIMARY KEY, name TEXT NOT NULL, minsk INTEGER NOT NULL,
                gomel INTEGER NOT NULL, mogilev INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS stock_mail_events (
                scope TEXT NOT NULL, validity TEXT NOT NULL, uid TEXT NOT NULL,
                received INTEGER NOT NULL, sender TEXT NOT NULL, subject TEXT NOT NULL,
                filename TEXT NOT NULL, status TEXT NOT NULL, imported INTEGER NOT NULL DEFAULT 0,
                updated INTEGER NOT NULL, last_status TEXT NOT NULL DEFAULT '', PRIMARY KEY(scope,validity,uid)
            );
            CREATE TABLE IF NOT EXISTS stock_regions (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS stock_legacy_regions (
                region_id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE,
                FOREIGN KEY(region_id) REFERENCES stock_regions(id)
            );
            CREATE TABLE IF NOT EXISTS stock_locations (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, region_id INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1, FOREIGN KEY(region_id) REFERENCES stock_regions(id)
            );
            CREATE TABLE IF NOT EXISTS stock_location_aliases (
                source_name TEXT PRIMARY KEY, location_id INTEGER NOT NULL,
                FOREIGN KEY(location_id) REFERENCES stock_locations(id)
            );
            CREATE TABLE IF NOT EXISTS stock_unknown_locations (source_name TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS stock_location_values (
                article TEXT NOT NULL, location_id INTEGER NOT NULL, quantity INTEGER NOT NULL,
                PRIMARY KEY(article, location_id), FOREIGN KEY(location_id) REFERENCES stock_locations(id)
            );
            CREATE TABLE IF NOT EXISTS stock_bindings (
                article TEXT PRIMARY KEY, item TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS stock_norms (
                item TEXT PRIMARY KEY, minsk INTEGER, gomel INTEGER, mogilev INTEGER
            );
            CREATE TABLE IF NOT EXISTS stock_goal_alerts (
                chat TEXT NOT NULL, item TEXT NOT NULL, target_type TEXT NOT NULL, target INTEGER NOT NULL,
                PRIMARY KEY(chat,item)
            );
            CREATE TABLE IF NOT EXISTS stock_deficit_alerts (
                destination TEXT NOT NULL, product_id INTEGER NOT NULL,
                PRIMARY KEY(destination,product_id)
            );
            CREATE TABLE IF NOT EXISTS alert_delivery_attempts (
                kind TEXT NOT NULL, destination TEXT NOT NULL, item TEXT NOT NULL,
                status TEXT NOT NULL, target_type TEXT NOT NULL DEFAULT '', target INTEGER,
                updated INTEGER NOT NULL, attempt_id TEXT NOT NULL DEFAULT '', PRIMARY KEY(kind,destination,item)
            );
            CREATE TABLE IF NOT EXISTS alert_delivery_log (
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, destination TEXT NOT NULL,
                item TEXT NOT NULL, event TEXT NOT NULL, happened INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS editor_sessions (
                id_hash TEXT PRIMARY KEY, expires INTEGER NOT NULL, csrf TEXT NOT NULL, account_tag BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS editor_login_failures (
                account_hash TEXT PRIMARY KEY, failures INTEGER NOT NULL,
                window_start INTEGER NOT NULL, blocked_until INTEGER NOT NULL, updated INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS editor_login_events (
                day TEXT NOT NULL, result TEXT NOT NULL, count INTEGER NOT NULL,
                PRIMARY KEY(day,result)
            );
            CREATE TABLE IF NOT EXISTS goal_alerts (
                chat TEXT NOT NULL, item TEXT NOT NULL, target_type TEXT NOT NULL, target INTEGER NOT NULL,
                PRIMARY KEY(chat,item)
            );
            CREATE TABLE IF NOT EXISTS market_links (item TEXT PRIMARY KEY, title TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS market_missing (item TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS market (
                title TEXT NOT NULL, shop TEXT NOT NULL, price INTEGER,
                PRIMARY KEY(title,shop)
            );
            CREATE TABLE IF NOT EXISTS market_history (
                observed INTEGER NOT NULL, title TEXT NOT NULL, shop TEXT NOT NULL,
                price INTEGER NOT NULL, PRIMARY KEY(title,observed,shop)
            );
            CREATE TABLE IF NOT EXISTS hidden_market_shops (shop TEXT PRIMARY KEY);
            CREATE VIEW IF NOT EXISTS visible_market AS
                SELECT m.title, m.shop, m.price FROM market m
                WHERE NOT EXISTS (SELECT 1 FROM hidden_market_shops h WHERE h.shop=m.shop);
            CREATE VIEW IF NOT EXISTS market_models AS
                SELECT m.title, min(CASE WHEN h.shop IS NULL THEN m.price END) AS price
                FROM market m LEFT JOIN hidden_market_shops h ON h.shop=m.shop
                GROUP BY m.title;
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS norm_excel_templates (
                id TEXT PRIMARY KEY, category TEXT NOT NULL, baseline TEXT NOT NULL, created INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS norm_excel_previews (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, category TEXT NOT NULL,
                baseline TEXT NOT NULL, changes TEXT NOT NULL, created INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS product_names (item TEXT PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS watch_notes (item TEXT PRIMARY KEY, note TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS watch_metadata (
                item TEXT PRIMARY KEY, brand TEXT NOT NULL, category TEXT NOT NULL
            );
        """)
        if not any(row["name"] == "target_type" for row in db.execute("PRAGMA table_info(watch)")):
            db.execute("ALTER TABLE watch ADD COLUMN target_type TEXT NOT NULL DEFAULT 'buy'")
        # A previous successful check is evidence only for that instant, not for
        # every day since the last changed snapshot.
        checked = state(db, 'checked')
        latest = db.execute('SELECT id,captured FROM snapshots ORDER BY id DESC LIMIT 1').fetchone()
        now = int(time.time())
        if latest and checked and latest['captured'] <= checked <= now:
            day = datetime.fromtimestamp(checked, stock_delivery.MINSK).strftime('%Y-%m-%d')
            db.execute('INSERT OR IGNORE INTO price_observations VALUES(?,?,?)', (day, latest['id'], checked))
        if 'last_status' not in {r['name'] for r in db.execute('PRAGMA table_info(stock_mail_events)')}:
            db.execute("ALTER TABLE stock_mail_events ADD COLUMN last_status TEXT NOT NULL DEFAULT ''")
            db.execute("UPDATE stock_mail_events SET last_status=status WHERE last_status=''")
        market_checked = state(db, 'market_checked')
        if market_checked and market_checked <= now:
            day = datetime.fromtimestamp(market_checked, stock_delivery.MINSK).strftime('%Y-%m-%d')
            if not db.execute('SELECT 1 FROM market_observation_days WHERE day=?', (day,)).fetchone():
                db.execute('''INSERT OR IGNORE INTO market_history(observed,title,shop,price)
                    SELECT ?,title,shop,price FROM market WHERE price IS NOT NULL''', (market_checked,))
                db.execute('INSERT INTO market_observation_days VALUES(?,?)', (day, market_checked))
        if not any(row["name"] == "kind" for row in db.execute("PRAGMA table_info(stock_locations)")):
            db.execute("ALTER TABLE stock_locations ADD COLUMN kind TEXT NOT NULL DEFAULT 'unknown' CHECK(kind IN ('unknown','store','warehouse'))")
            # Only the original, known locations can be classified automatically.
            for name in LOCATIONS:
                kind = 'store' if name.startswith('Маг ') else 'warehouse'
                db.execute("UPDATE stock_locations SET kind=? WHERE name=?", (kind, name))
        if not state(db, "stock_locations_seeded"):
            for name in ("Минск", "Гомель", "Могилёв"):
                db.execute("INSERT OR IGNORE INTO stock_regions(name) VALUES (?)", (name,))
            for name, region in LOCATIONS.items():
                kind = 'store' if name.startswith('Маг ') else 'warehouse'
                db.execute("INSERT OR IGNORE INTO stock_locations(name,region_id,kind) "
                           "SELECT ?,id,? FROM stock_regions WHERE name=?", (name, kind, region))
            db.execute("INSERT OR REPLACE INTO state VALUES ('stock_locations_seeded',1)")
        db.execute("INSERT OR IGNORE INTO stock_location_aliases(source_name,location_id) "
                   "SELECT name,id FROM stock_locations")
        if not state(db, 'stock_kind_alias_migrated'):
            known_types = {name: ('store' if name.startswith('Маг ') else 'warehouse') for name in LOCATIONS}
            for loc in db.execute("SELECT id,name FROM stock_locations WHERE kind='unknown'").fetchall():
                names = [loc['name']] + [r['source_name'] for r in db.execute(
                    'SELECT source_name FROM stock_location_aliases WHERE location_id=?', (loc['id'],))]
                kinds = {known_types[name] for name in names if name in known_types}
                if len(kinds) == 1:
                    db.execute('UPDATE stock_locations SET kind=? WHERE id=? AND kind=\'unknown\'', (kinds.pop(), loc['id']))
            db.execute("INSERT OR REPLACE INTO state VALUES ('stock_kind_alias_migrated',1)")
        for name, code in (("Минск", "minsk"), ("Гомель", "gomel"), ("Могилёв", "mogilev")):
            db.execute("INSERT OR IGNORE INTO stock_legacy_regions(region_id,code) "
                       "SELECT id,? FROM stock_regions WHERE name=?", (code, name))
        inventory.initialize(db)
        certificates_v2.initialize(db)
        inventory_norms.initialize(db)
        established_prices.initialize(db)
        initialize_inventory_audit(db)
        stock_delivery.initialize(db, time.time())
        stock_delivery.recover_interrupted(db, time.time())
        if 'attempt_id' not in {r['name'] for r in db.execute('PRAGMA table_info(alert_delivery_attempts)')}:
            db.execute("ALTER TABLE alert_delivery_attempts ADD COLUMN attempt_id TEXT NOT NULL DEFAULT ''")
        for row in db.execute("SELECT kind,destination,item FROM alert_delivery_attempts WHERE attempt_id=''").fetchall():
            db.execute('UPDATE alert_delivery_attempts SET attempt_id=? WHERE kind=? AND destination=? AND item=?',
                       (secrets.token_hex(16), row['kind'], row['destination'], row['item']))
        db.execute("INSERT INTO alert_delivery_log(kind,destination,item,event,happened) "
                   "SELECT kind,destination,item,'uncertain',? FROM alert_delivery_attempts WHERE status='sending'", (int(time.time()),))
        db.execute("UPDATE alert_delivery_attempts SET status='uncertain' WHERE status='sending'")


def money(value):
    try:
        amount = Decimal(str(value).replace(",", "."))
        if not amount.is_finite() or not 0 < amount <= 100000000:
            return None
        return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) or None
    except InvalidOperation:
        return None


def supplier_stock(raw_stock, original_stock, available):
    """Use explicit quantities, preserving bounded supplier labels such as >10."""
    stock = int(raw_stock) if str(raw_stock).isdigit() else None
    original = str(original_stock or '').strip()
    match = re.fullmatch(r'(>\s*)?(\d+)', original)
    label = None
    if match:
        value = int(match.group(2))
        bounded = bool(match.group(1))
        lower_bound = value + int(bounded)
        if lower_bound <= 2147483647 and lower_bound > 0:
            if stock is None or stock <= 0:
                stock = lower_bound
                label = f'>{value}' if bounded else str(value)
            elif bounded:
                label = f'>{value}'
    if available is not None and str(available) != '1' and not (stock is not None and stock > 0):
        stock = 0
    return stock, label


def parse(raw, feed_role, currency):
    stripped = raw.decode("utf-8-sig").lstrip()
    if stripped.startswith("<"):
        if "<!DOCTYPE" in stripped.upper():
            raise ValueError("DTD is unsupported")
        root = ET.fromstring(stripped)
        products = []
        for offer in root.findall(".//offers/offer"):
            if offer.findtext("currencyId", currency) != currency:
                continue
            price = offer.findtext("price")
            products.append({
                "id": offer.attrib["id"], "price": price,
                "name": offer.findtext("name") or offer.findtext("model"),
                "origPriceWRate": price if feed_role == "supplier" else None,
                "stock": int(offer.get("available", "").lower() == "true"),
            })
        document = {"generated": root.get("date", ""), "products": products}
    elif stripped.startswith("{"):
        document = json.loads(stripped)
    else:
        import yaml
        document = yaml.safe_load(stripped)
    catalog = {}
    for price in document.get("prices", []):
        key = price.get("priceConfigId") or price["id"]
        name = str(price.get("priceConfigName") or key)
        filename = str(price.get("fileName") or "").replace(chr(92), "/").rsplit("/", 1)[-1]
        is_parser = filename.casefold() == "parse_prices.csv" or name.casefold().startswith("парсер")
        catalog[str(price["id"])] = (str(key), name, is_parser)
    sources = {}
    offers = {}
    names = {}
    for product in document["products"]:
        item = str(product["id"])
        name = product.get("name") or product.get("title")
        if isinstance(name, str) and name.strip():
            names[item] = name.strip()
        for offer in [product, *product.get("extraPrices", [])]:
            price_id = str(offer.get("priceId") or "feed")
            source, name, is_parser = catalog.get(price_id, (price_id, price_id, False))
            sources[source] = (name, is_parser)
            stock, stock_label = supplier_stock(offer.get("stock"), offer.get("origStock"), offer.get("inStock"))
            retail = money(offer.get("price"))
            cost = money(offer.get("origPriceWRate"))
            row = (item, source, retail, cost, stock, stock_label)
            existing = offers.get((item, source))
            if existing is None or offer_priority(row) < offer_priority(existing):
                offers[(item, source)] = row
    if not offers and not document.get("staledProductsIds"):
        raise ValueError("Empty feed")
    return str(document.get("generated") or ""), sources, list(offers.values()), names


def offer_priority(row):
    return (not bool(row[4]), row[3] is None, row[3] or row[2] or float("inf"))


def ingest(raw):
    # A parser version prefix forces one fresh snapshot after availability rules change.
    digest = hashlib.sha256(b"supplier-stock-v3\0" + raw).hexdigest()
    generated, sources, offers, names = parse(raw, OPTIONS.get("feed_role", "unassigned"),
                                              OPTIONS.get("currency", "BYN"))
    now = int(time.time())
    with database() as db:
        db.executemany("REPLACE INTO product_names VALUES(?,?)", names.items())
        db.executemany('INSERT OR REPLACE INTO product_name_updated VALUES(?,?)', ((item, now) for item in names))
        role = OPTIONS.get("feed_role", "unassigned") if list(sources) == ["feed"] else "unassigned"
        db.executemany("""INSERT INTO sources(id,name,role) VALUES(?,?,?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,
            role=CASE WHEN excluded.role='parser' THEN 'parser' ELSE sources.role END""",
            ((identifier, name, "parser" if is_parser else role)
             for identifier, (name, is_parser) in sources.items()))
        previous = db.execute("SELECT id,digest FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
        if previous is None or previous["digest"] != digest:
            cursor = db.execute(
                "INSERT INTO snapshots(digest,captured,generated) VALUES(?,?,?)",
                (digest, now, generated),
            )
            db.executemany("INSERT INTO offers VALUES(?,?,?,?,?,?)",
                           ((cursor.lastrowid, *row[:5]) for row in offers))
            db.executemany("INSERT INTO offer_stock_labels VALUES(?,?,?,?)",
                           ((cursor.lastrowid, row[0], row[1], row[5]) for row in offers
                            if len(row) > 5 and row[5]))
            snapshot_id = cursor.lastrowid
        else:
            snapshot_id = previous['id']
        day = datetime.fromtimestamp(now, stock_delivery.MINSK).strftime('%Y-%m-%d')
        db.execute('INSERT OR REPLACE INTO price_observations VALUES(?,?,?)', (day, snapshot_id, now))
        cutoff = now - max(7, int(OPTIONS.get("history_days", 90))) * 86400
        db.execute('DELETE FROM price_observations WHERE observed<?', (cutoff,))
        old = '''SELECT id FROM snapshots WHERE captured<? AND id<>?
                 AND id NOT IN (SELECT snapshot FROM price_observations)'''
        db.execute(f'DELETE FROM offer_stock_labels WHERE snapshot IN ({old})', (cutoff, snapshot_id))
        db.execute(f'DELETE FROM offers WHERE snapshot IN ({old})', (cutoff, snapshot_id))
        db.execute(f'DELETE FROM snapshots WHERE id IN ({old})', (cutoff, snapshot_id))
        db.execute("REPLACE INTO state VALUES('checked',?)", (now,))
    return len(offers)


def validate_feed_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != 'https' or not parts.hostname or parts.username is not None or parts.password is not None:
        raise ValueError('A valid HTTPS feed URL without embedded credentials is required')


class FeedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_feed_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url):
    validate_feed_url(url)
    opener = urllib.request.build_opener(FeedRedirectHandler())
    with opener.open(url, timeout=30) as response:
        validate_feed_url(response.url)
        raw = response.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("Feed too large")
    return raw


def parse_market(raw):
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = raw.decode("cp1251")
    reader = csv.DictReader(io.StringIO(content), delimiter=";")
    fields = reader.fieldnames or []
    if fields[:1] != ["title"] or len(fields) < 2 or len(set(fields)) != len(fields):
        raise ValueError("Invalid competitor CSV header")
    entries = {}
    for row in reader:
        title = (row.get("title") or "").strip()
        if not title:
            continue
        for shop in fields[1:]:
            price = money(row.get(shop))
            key = (title, shop)
            if key not in entries or (price is not None and
                    (entries[key] is None or price < entries[key])):
                entries[key] = price
    if not entries:
        raise ValueError("Empty competitor CSV")
    return entries


def sync_market():
    entries = parse_market(download(OPTIONS["competitor_url"]))
    now = int(time.time())
    with database() as db:
        old = {(row[0], row[1]): row[2] for row in db.execute("SELECT * FROM market")}
        changed = entries != old
        if changed:
            db.execute("DELETE FROM market")
            db.executemany("INSERT INTO market VALUES(?,?,?)",
                           ((title, shop, price) for (title, shop), price in entries.items()))
        day = datetime.fromtimestamp(now, stock_delivery.MINSK).strftime('%Y-%m-%d')
        observed_today = db.execute('SELECT 1 FROM market_observation_days WHERE day=?', (day,)).fetchone()
        if changed or not observed_today:
            db.executemany("INSERT OR REPLACE INTO market_history VALUES(?,?,?,?)",
                           ((now, title, shop, price) for (title, shop), price in entries.items()
                            if price is not None))
        db.execute('INSERT OR REPLACE INTO market_observation_days VALUES(?,?)', (day, now))
        db.execute("DELETE FROM market_history WHERE observed<?",
                   (now - int(OPTIONS.get("history_days", 90)) * 86400,))
        db.execute('DELETE FROM market_observation_days WHERE observed<?',
                   (now - int(OPTIONS.get("history_days", 90)) * 86400,))
        db.execute("REPLACE INTO state VALUES('market_checked',?)", (now,))


def sync_catalog():
    content = download(OPTIONS["catalog_url"]).decode("utf-8-sig").lstrip()
    if content.startswith("<"):
        if "<!DOCTYPE" in content.upper():
            raise ValueError("DTD is unsupported")
        offers = ET.fromstring(content).findall(".//offers/offer")
        pairs = ((offer.get("id"), offer.findtext("name") or offer.findtext("model"))
                 for offer in offers)
    else:
        document = json.loads(content)
        products = document if isinstance(document, list) else document["products"]
        pairs = ((product.get("id"), product.get("name") or product.get("title"))
                 for product in products)
    names = {str(item).strip(): name.strip() for item, name in pairs
             if item is not None and str(item).strip() and isinstance(name, str) and name.strip()}
    if not names:
        raise ValueError("Catalog contains no product names")
    with database() as db:
        db.executemany("REPLACE INTO product_names VALUES(?,?)", names.items())
        db.executemany('INSERT OR REPLACE INTO product_name_updated VALUES(?,?)', ((item, int(time.time())) for item in names))
        db.execute("REPLACE INTO state VALUES('catalog_checked',?)", (int(time.time()),))


def sync():
    errors = []
    if OPTIONS.get("feed_url"):
        try:
            ingest(download(OPTIONS["feed_url"]))
        except Exception as exc:
            errors.append(f"ShopManager · ошибка загрузки ({type(exc).__name__})")
    if OPTIONS.get("competitor_url"):
        try:
            sync_market()
        except Exception as exc:
            errors.append(f"Конкуренты · ошибка загрузки ({type(exc).__name__})")
    if OPTIONS.get("catalog_url"):
        try:
            sync_catalog()
        except Exception as exc:
            errors.append(f"Каталог товаров · ошибка загрузки ({type(exc).__name__})")
    return " · ".join(errors)


def model_key(name):
    return " ".join(re.findall(r"[^\W_]+", name.casefold().translate(MODEL_LETTERS)))


def different_name(name, catalog_name):
    # Ignore punctuation, spacing and visually equivalent Cyrillic letters.
    return bool(name and catalog_name and model_key(name).replace(' ', '') != model_key(catalog_name).replace(' ', ''))


def log_watch_changes(db, item, actor, before, after):
    for field in before.keys() & after.keys():
        old, new = before[field], after[field]
        if old != new:
            db.execute('INSERT INTO watch_changes(item,changed,actor,field,old_value,new_value) VALUES(?,?,?,?,?,?)',
                       (item, int(time.time()), actor, field, None if old is None else str(old), None if new is None else str(new)))


def initialize_inventory_audit(db):
    # Triggers cover individual edits and the Excel import in the same transaction.
    for table, field, key in (
            ('inventory_links', "'ID 1С'", 'article'),
            ('inventory_location_norms', "'Норматив · ' || coalesce((SELECT name FROM stock_locations WHERE id={row}.location_id),'место')", 'value'),
            ('inventory_region_norms', "'Норматив региона · ' || coalesce((SELECT name FROM stock_regions WHERE id={row}.region_id),'регион')", None)):
        def value(row):
            return (f"{row}.{key}" if key else f"{row}.mode || ': ' || coalesce({row}.value, '—')")
        for event, row, old, new in (('INSERT', 'NEW', 'NULL', value('NEW')),
                                      ('UPDATE', 'NEW', value('OLD'), value('NEW')),
                                      ('DELETE', 'OLD', value('OLD'), 'NULL')):
            trigger = f'audit_{table}_{event.lower()}'
            # Null values in newly-created location entries do not constitute a change.
            condition = f'audit_actor() <> \'\' AND ({old}) IS NOT ({new})'
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS {trigger} AFTER {event} ON {table}
                WHEN {condition} BEGIN
                INSERT INTO watch_changes(item,changed,actor,field,old_value,new_value)
                SELECT coalesce(watch_item, 'inventory:' || id), strftime('%s','now'), audit_actor(),
                       {field.format(row=row)}, {old}, {new} FROM inventory_products WHERE id={row}.product_id;
                END''')


def match_model(name, market):
    key = model_key(name)
    if not any(character.isdigit() for character in key) or len(key.split()) < 2:
        return None
    matches = [title for title, candidate, _ in market
               if candidate == key or candidate.endswith(" " + key)]
    return matches[0] if len(matches) == 1 else None


def timestamp_fresh(checked, now, max_age):
    return bool(checked and 0 <= now - checked <= max_age)


def poll_due(checked_times, now, interval):
    return bool(checked_times) and any(not value or value > now or now - value >= interval for value in checked_times)


def elapsed_or_clock_reset(now, previous, interval):
    return not previous or now < previous or now - previous >= interval


def results(db, include_local=False):
    now = time.time()
    threshold = 2 * int(OPTIONS.get("poll_hours", 6)) * 3600
    market_checked = state(db, 'market_checked')
    fresh = bool(OPTIONS.get("competitor_url")) and timestamp_fresh(market_checked, now, threshold)
    price_checked = state(db, 'checked')
    price_fresh = timestamp_fresh(price_checked, now, threshold)
    rows = db.execute("""
        WITH recent AS (SELECT max(id) AS id FROM snapshots),
        suppliers AS (
            SELECT id, name FROM sources
            WHERE role IN ('supplier','unassigned')
              AND name NOT LIKE 'Парсер%' AND name NOT LIKE 'парсер%'
        ), samples AS (
            SELECT id AS snapshot,captured AS observed FROM snapshots WHERE captured BETWEEN ? AND ?
            UNION SELECT snapshot,observed FROM price_observations WHERE observed BETWEEN ? AND ?
        ), historical AS (
            SELECT h.item, h.cost, t.observed AS captured, hs.name AS supplier,
                   row_number() OVER (
                       PARTITION BY h.item ORDER BY h.cost, t.observed DESC, t.snapshot DESC, hs.name, hs.id
                   ) AS rank
            FROM watch w JOIN offers h ON h.item=w.item
            JOIN samples t ON t.snapshot=h.snapshot
            JOIN suppliers hs ON hs.id=h.source
            WHERE h.stock>0 AND h.cost IS NOT NULL
        )
        SELECT w.item, w.target, w.target_type, w.name AS custom_name,
          CASE WHEN imported.name IS NOT NULL AND imported.imported > coalesce(updated.updated,0)
               THEN imported.name ELSE coalesce(p.name, imported.name, '') END AS catalog_name,
          coalesce(nullif(nullif(w.name,'ID ' || w.item),''), p.name, imported.name, ip.name, l.title,
                   'Название не указано') AS name,
          min(CASE WHEN s.id IS NOT NULL AND o.stock>0 THEN o.cost END) AS buy,
          min(CASE WHEN s.id IS NOT NULL AND coalesce(o.stock,0)<=0 THEN o.cost END) AS unavailable_buy,
          l.title AS manual_market_title, coalesce(n.note,'') AS note,
          coalesce(meta.brand,'') AS brand, coalesce(meta.category,'') AS category,
          missing.item IS NOT NULL AS market_marked_missing,
          low.cost AS low_90, low.captured AS low_captured, low.supplier AS low_supplier,
          (SELECT hs.name FROM offers h JOIN suppliers hs ON hs.id=h.source
           WHERE h.item=w.item AND h.snapshot=(SELECT id FROM recent) AND h.cost IS NOT NULL
           ORDER BY (coalesce(h.stock,0)>0) DESC, h.cost, hs.name, hs.id LIMIT 1) AS buy_supplier,
          (SELECT min(h.cost) FROM offers h JOIN suppliers hs ON hs.id=h.source
           WHERE h.item=w.item AND h.snapshot<(SELECT id FROM recent) AND h.stock>0
           AND h.cost IS NOT NULL
           GROUP BY h.snapshot ORDER BY h.snapshot DESC LIMIT 1) AS previous_buy
        FROM watch w
        LEFT JOIN offers o ON o.item=w.item AND o.snapshot=(SELECT id FROM recent)
        LEFT JOIN suppliers s ON s.id=o.source
        LEFT JOIN historical low ON low.item=w.item AND low.rank=1
        LEFT JOIN market_links l ON l.item=w.item
        LEFT JOIN market_missing missing ON missing.item=w.item
        LEFT JOIN product_names p ON p.item=w.item
        LEFT JOIN inventory_products ip ON ip.watch_item=w.item
        LEFT JOIN imported_catalog_names imported ON imported.item=w.item
        LEFT JOIN product_name_updated updated ON updated.item=w.item
        LEFT JOIN watch_notes n ON n.item=w.item
        LEFT JOIN watch_metadata meta ON meta.item=w.item
        GROUP BY w.item ORDER BY w.name COLLATE NOCASE
    """, (int(now) - 90 * 86400, int(now), int(now) - 90 * 86400, int(now))).fetchall()
    best_prices = {row['item']: row['buy'] for row in rows if row['buy'] is not None}
    buy_suppliers = {}
    if price_fresh and best_prices:
        for offer in db.execute('''SELECT o.item,o.cost,s.name FROM offers o JOIN sources s ON s.id=o.source
            JOIN watch w ON w.item=o.item WHERE o.snapshot=(SELECT max(id) FROM snapshots)
              AND o.stock>0 AND o.cost IS NOT NULL AND s.role IN ('supplier','unassigned')
              AND s.name NOT LIKE 'Парсер%' AND s.name NOT LIKE 'парсер%'
            ORDER BY s.name COLLATE NOCASE,s.id'''):
            if best_prices.get(offer['item']) == offer['cost']:
                names = buy_suppliers.setdefault(offer['item'], [])
                if offer['name'] not in names:
                    names.append(offer['name'])
    market = [(row["title"], model_key(row["title"]), row["price"]) for row in db.execute(
        "SELECT title,price FROM market_models")]
    prices = {title: price for title, _, price in market}
    cheapest_shops = {}
    if fresh:
        for offer in db.execute("SELECT title,shop,price FROM visible_market WHERE price IS NOT NULL ORDER BY shop"):
            if offer["price"] == prices[offer["title"]]:
                cheapest_shops.setdefault(offer["title"], []).append(offer["shop"])
    stock = {row["item"]: dict(row) for row in db.execute("""
        SELECT b.item, b.article, coalesce(a.minsk,0) AS minsk, coalesce(a.gomel,0) AS gomel,
               coalesce(a.mogilev,0) AS mogilev, n.minsk AS norm_minsk,
               n.gomel AS norm_gomel, n.mogilev AS norm_mogilev
        FROM stock_bindings b LEFT JOIN stock_articles a ON a.article=b.article
        LEFT JOIN stock_norms n ON n.item=b.item
    """)}
    norms = {row["item"]: dict(row) for row in db.execute("SELECT * FROM stock_norms")}
    stock_checked = state(db, "stock_checked")
    location_checked = state(db, "stock_locations_checked")
    location_stale = state(db, "stock_locations_stale")
    location_stock = {}
    extra_regions = False
    inventory_snapshot = inventory_norms.stock_snapshot(db, 'appliances', int(OPTIONS.get('stock_max_age_hours') or 72))
    inventory_stock = {p['watch_item']: p for p in inventory_snapshot['products']
                       if p['watch_item']}
    inventory_watch_items = {r['watch_item'] for r in db.execute(
        'SELECT watch_item FROM inventory_products WHERE watch_item IS NOT NULL')}
    region_names = {row["code"]: row["name"] for row in db.execute("""
        SELECT g.code,r.name FROM stock_legacy_regions g JOIN stock_regions r ON r.id=g.region_id""")}
    if location_checked and not location_stale:
        extra_regions = bool(db.execute("""SELECT 1 FROM stock_regions r
            LEFT JOIN stock_legacy_regions g ON g.region_id=r.id
            WHERE r.active=1 AND g.region_id IS NULL LIMIT 1""").fetchone())
        for value in db.execute("""SELECT b.item,g.code,r.name,coalesce(sum(v.quantity),0) AS quantity
            FROM stock_bindings b CROSS JOIN stock_regions r
            LEFT JOIN stock_legacy_regions g ON g.region_id=r.id
            LEFT JOIN stock_locations l ON l.region_id=r.id AND l.active=1
            LEFT JOIN stock_location_values v ON v.location_id=l.id AND v.article=b.article
            WHERE r.active=1 GROUP BY b.item,r.id,g.code,r.name"""):
            item_stock = location_stock.setdefault(value["item"], {"total": 0})
            item_stock["total"] += value["quantity"]
            if value["code"]:
                item_stock[value["code"]] = value["quantity"]
            else:
                item_stock.setdefault("extra", []).append((value["name"], value["quantity"]))
    results = []
    for row in rows:
        entry = dict(row)
        entry['buy_suppliers'] = buy_suppliers.get(row['item'], [])
        entry['price_checked'] = price_checked
        entry['price_fresh'] = price_fresh
        title = row["manual_market_title"] or match_model(row["name"], market)
        entry["market_title"] = title
        entry["market"] = prices.get(title) if fresh else None
        entry["market_shops"] = cheapest_shops.get(title, [])
        region = stock.get(row["item"])
        norm = norms.get(row["item"], {})
        entry["stock_article"] = region["article"] if region else None
        if region and stock_checked and not location_stale:
            values = location_stock.get(row["item"], {}) if location_checked else region
            entry["stock_regions"] = [values.get(key, 0) for key in ("minsk", "gomel", "mogilev")]
        else:
            entry["stock_regions"] = [None, None, None]
        entry["stock_norms"] = [norm.get("minsk"), norm.get("gomel"), norm.get("mogilev")]
        entry["stock_total"] = (sum(entry["stock_regions"])
                                if all(value is not None for value in entry["stock_regions"]) else None)
        if entry["stock_total"] is not None and location_checked:
            entry["stock_total"] = location_stock.get(row["item"], {}).get("total", 0)
        entry["stock_norm_total"] = (sum(entry["stock_norms"])
                                     if not extra_regions and all(value is not None for value in entry["stock_norms"]) else None)
        entry["stock_deviation"] = (entry["stock_total"] - entry["stock_norm_total"]
                                    if entry["stock_total"] is not None and entry["stock_norm_total"] is not None
                                    else None)
        entry["stock_checked"] = stock_checked
        entry["stock_stale"] = inventory_snapshot['stale']
        summary = inventory_stock.get(row["item"])
        entry["inventory_product_id"] = summary["id"] if summary else None
        entry['inventory_product'] = summary
        if summary:
            entry['stock_summary_regions'] = summary['regions']
            entry["stock_total"] = summary["stock"]
            entry["stock_norm_total"] = summary["norm"]
            entry["stock_deviation"] = summary["deviation"]
            summary_by_code = {r['code']: r for r in summary['regions'] if r['code']}
            entry['stock_norms'] = [summary_by_code.get(code, {}).get('norm')
                                    for code in ('minsk', 'gomel', 'mogilev')]
        elif row["item"] in inventory_watch_items:
            entry["stock_total"] = entry["stock_norm_total"] = entry["stock_deviation"] = None
        entry["stock_region_names"] = [region_names.get(key, label) for key, label in
                                       (("minsk", "Минск"), ("gomel", "Гомель"), ("mogilev", "Могилёв"))]
        entry["stock_extra_regions"] = location_stock.get(row["item"], {}).get("extra", []) if not location_stale else []
        results.append(entry)
    if include_local:
        manual_prices = {r['product_id']: dict(r) for r in db.execute('SELECT * FROM manual_purchase_prices')}
        for product in inventory_snapshot['products']:
            if product['watch_item']:
                continue
            manual = manual_prices.get(product['id'])
            results.append({
                'item': 'inventory:' + str(product['id']), 'local_product': True,
                'name': product['name'], 'custom_name': product['name'], 'catalog_name': '',
                'brand': '', 'category': '', 'target': None, 'target_type': 'buy', 'note': '',
                'buy': manual['price'] if manual else None, 'manual_purchase': manual,
                'unavailable_buy': None, 'buy_supplier': None, 'buy_suppliers': [],
                'price_fresh': True, 'price_checked': manual['updated'] if manual else None,
                'low_90': None, 'low_captured': None, 'low_supplier': None, 'previous_buy': None,
                'manual_market_title': None, 'market_title': None, 'market': None,
                'market_shops': [], 'market_marked_missing': False,
                'stock_article': product['article'], 'stock_checked': stock_checked,
                'stock_stale': inventory_snapshot['stale'], 'inventory_product_id': product['id'],
                'stock_total': product['stock'], 'stock_norm_total': product['norm'],
                'stock_deviation': product['deviation'], 'stock_summary_regions': product['regions'],
                'stock_regions': [None, None, None], 'stock_norms': [None, None, None],
                'stock_region_names': [], 'stock_extra_regions': [],
            })
    return results


def decision(row):
    if row["buy"] is None or not row.get('price_fresh', True):
        return "", 0
    target, mode = row["target"], row["target_type"]
    if target is not None:
        reached = "Цель достигнута"
        if row["low_90"] is not None and row["buy"] > row["low_90"]:
            reached = "Цель достигнута, за 90 дней было дешевле"
        if not row.get("stock_stale"):
            stock, norm = row.get("stock_total"), row.get("stock_norm_total")
            critical_place = any(place.get('stock') == 0 and (place.get('norm') or 0) > 0
                                 for region in row.get('stock_summary_regions', [])
                                 for place in region.get('places', []))
            if critical_place or (stock is not None and norm is not None and norm > 0 and stock * 2 <= norm):
                reached = 'Цель достигнута, критичные остатки'
            elif row.get('stock_deviation') is not None and row['stock_deviation'] < 0:
                reached = 'Цель достигнута, требуется пополнение'
        if (reached in {'Цель достигнута, критичные остатки', 'Цель достигнута, требуется пополнение'}
                and row['low_90'] is not None and row['buy'] > row['low_90']):
            reached += ' · за 90 дней было дешевле'
        if mode == "buy":
            if row["buy"] <= target:
                return reached, 1
            tolerance = int(OPTIONS.get("target_tolerance_percent", 5))
            if row["buy"] * 100 <= target * (100 + tolerance):
                return "Цена близка к цели", 2
        elif row["market"] and row["market"] > 0:
            gap = row["market"] - row["buy"]
            if (mode == "gap_amount" and gap >= target
                    or mode == "gap_percent" and gap * 10000 >= target * row["market"]):
                return reached, 1
    if row["market"] and 100 * (row["market"] - row["buy"]) >= int(
        OPTIONS.get("min_gap_percent", 15)
    ) * row["market"]:
        return "Потенциально хороший заработок", 3
    return "", 0


def amount(value):
    return "—" if value is None else f"{Decimal(value) / 100:.2f}"


def save_manual_purchase(db, product, category, raw, actor, now=None):
    if not product.isascii() or not product.isdigit() or len(product) > 10 or category not in {'appliances', 'parts'}:
        raise FormError('Выберите товар.')
    owner = db.execute('SELECT watch_item FROM inventory_products WHERE id=? AND category=?', (int(product), category)).fetchone()
    if not owner or owner['watch_item']:
        raise FormError('Ручная цена доступна только для товара без мониторинга цен.')
    raw = raw.strip()
    value = None
    if raw:
        if not re.fullmatch(r'\d{1,9}(?:[.,]\d{1,2})?', raw) or (value := money(raw)) is None:
            raise FormError('Укажите положительную цену с точностью до двух знаков после запятой.')
    old = db.execute('SELECT price FROM manual_purchase_prices WHERE product_id=?', (int(product),)).fetchone()
    previous = old['price'] if old else None
    now = int(time.time() if now is None else now)
    if value != previous:
        db.execute('INSERT INTO manual_purchase_history(product_id,changed,actor,old_price,new_price) VALUES(?,?,?,?,?)',
                   (int(product), now, str(actor or 'Пользователь')[:200], previous, value))
    if value is None:
        db.execute('DELETE FROM manual_purchase_prices WHERE product_id=?', (int(product),))
    else:
        db.execute('INSERT OR REPLACE INTO manual_purchase_prices(product_id,price,updated) VALUES(?,?,?)', (int(product), value, now))


def enrich_stock_prices(db, snapshot, watched=None, now=None):
    """Attach current supplier offers and target status without counting uncertain stock."""
    now = time.time() if now is None else now
    latest = db.execute('SELECT id,captured FROM snapshots ORDER BY id DESC LIMIT 1').fetchone()
    checked = state(db, 'checked')
    fresh = bool(latest) and timestamp_fresh(checked, now, 2 * int(OPTIONS.get('poll_hours', 6)) * 3600)
    offers = {}
    if fresh:
        for row in db.execute('''SELECT o.item,o.cost,o.stock,s.name,sl.label AS stock_label FROM offers o JOIN sources s ON s.id=o.source
            LEFT JOIN offer_stock_labels sl ON sl.snapshot=o.snapshot AND sl.item=o.item AND sl.source=o.source
            WHERE o.snapshot=? AND s.role IN ('supplier','unassigned') AND s.name NOT LIKE 'Парсер%'
              AND s.name NOT LIKE 'парсер%' AND o.cost IS NOT NULL AND o.cost>0
            ORDER BY o.cost,s.name,s.id''', (latest['id'],)):
            offers.setdefault(row['item'], []).append(row)
    watched = {r['item']: r for r in (watched if watched is not None else results(db))}
    for product in snapshot['products']:
        row = watched.get(product['watch_item'])
        price = {'status': 'Нет связи с мониторингом' if not row else 'Нет актуальных цен' if not fresh else ''}
        if row and fresh:
            items = offers.get(product['watch_item'], [])
            confirmed = next((x for x in items if x['stock'] is not None and x['stock'] > 0), None)
            unknown = next((x for x in items if x['stock'] is None), None)
            if confirmed:
                price['confirmed_price'] = amount(confirmed['cost'])
                price['confirmed_price_num'] = confirmed['cost'] / 100
                price['confirmed_supplier'] = '; '.join(f'{x["name"]}: {x["stock_label"] or x["stock"]} шт.' for x in items
                    if x['stock'] is not None and x['stock'] > 0 and x['cost'] == confirmed['cost'])
            if unknown:
                price['unconfirmed_price'] = amount(unknown['cost'])
                price['unconfirmed_price_num'] = unknown['cost'] / 100
                price['unconfirmed_supplier'] = '; '.join(x['name'] for x in items
                    if x['stock'] is None and x['cost'] == unknown['cost'])
            price['target'] = target_label(row)
            target_decision, rank = decision(row)
            price['status'] = ('Цель не задана' if row['target'] is None else
                               'Нет цены с подтверждённым наличием' if not confirmed else
                               'Нет актуальной цены конкурента' if row['target_type'] != 'buy' and row['market'] is None else
                               target_decision if rank in (1, 2) else 'Цель не достигнута')
        product['price'] = price


def target_label(row):
    if row["target"] is None:
        return "—"
    value = amount(row["target"])
    currency = OPTIONS.get("currency", "BYN")
    if row["target_type"] == "gap_percent":
        return f"Разница ≥ {value}%"
    if row["target_type"] == "gap_amount":
        return f"Разница ≥ {value} {currency}"
    return f"Закупка ≤ {value} {currency}"


def competitor_gap(row):
    buy, market = row["buy"], row["market"]
    if not row.get('price_fresh', True) or buy is None or market is None or market <= 0:
        return ""
    difference = market - buy
    if not difference:
        return "На уровне конкурента"
    currency = OPTIONS.get("currency", "BYN")
    percent = Decimal(abs(difference)) * 100 / market
    direction = "Дешевле" if difference > 0 else "Дороже"
    return f"{direction} на {amount(abs(difference))} {currency} ({percent:.1f}%)"


def low_price_date(row):
    return datetime.fromtimestamp(row["low_captured"] + 3 * 3600, timezone.utc).strftime("%d.%m.%Y")


def purchase_history(db, item, cutoff, as_of=None):
    as_of = int(time.time()) if as_of is None else int(as_of)
    rows = db.execute("""
        WITH samples AS (
            SELECT id AS snapshot,captured AS observed FROM snapshots WHERE captured BETWEEN ? AND ?
            UNION SELECT snapshot,observed FROM price_observations WHERE observed BETWEEN ? AND ?
        )
        SELECT date(t.observed,'unixepoch','+3 hours') AS day,
               time(t.observed,'unixepoch','+3 hours') AS stamp, s.name, o.retail, o.cost, o.stock, sl.label AS stock_label,
               (o.stock>0 AND o.cost IS NOT NULL AND s.role IN ('supplier','unassigned')
                AND s.name NOT LIKE 'Парсер%' AND s.name NOT LIKE 'парсер%') AS eligible
        FROM offers o JOIN samples t ON t.snapshot=o.snapshot JOIN sources s ON s.id=o.source
        LEFT JOIN offer_stock_labels sl ON sl.snapshot=o.snapshot AND sl.item=o.item AND sl.source=o.source
        WHERE o.item=?
        ORDER BY t.observed DESC, t.snapshot DESC, s.name, s.id
        """, (cutoff, as_of, cutoff, as_of, item))
    days = {}
    for row in rows:
        days.setdefault(row["day"], []).append(row)
    history = []
    for day, entries in days.items():
        minimum = min((row["cost"] for row in entries if row["eligible"]), default=None)
        sources = sorted({row["name"] for row in entries if row["eligible"] and row["cost"] == minimum})
        history.append({"day": day, "price": minimum, "sources": ", ".join(sources), "entries": entries})
    return history


def purchase_history_view(history):
    if not history:
        return '<h3>История поставщиков за 90 дней</h3><p class="sub">Подтверждённых наблюдений за этот период нет.</p>'
    currency = esc(OPTIONS.get("currency", "BYN"))
    groups = []
    for day in history:
        date = datetime.fromisoformat(day["day"]).strftime("%d.%m.%Y")
        minimum = (f'{amount(day["price"])} {currency} · {esc(day["sources"])}' if day["price"] is not None
                   else "Нет закупочной цены в наличии")
        entries = "".join(f'<tr><td>{esc(row["stamp"])}</td><td>{esc(row["name"])}</td>'
                          f'<td>{amount(row["retail"])}</td><td>{amount(row["cost"])}</td>'
                          f'<td>{esc(row["stock_label"] or (row["stock"] if row["stock"] is not None else "—"))}</td></tr>'
                          for row in day["entries"])
        groups.append((day["day"], f'<details class="supplier-day"><summary>{date} · {minimum}</summary>'
                      '<div class="table"><table><thead><tr><th>Время</th><th>Источник</th>'
                      '<th>Цена</th><th>Закупка</th><th>Остаток</th></tr></thead>'
                      f'<tbody>{entries}</tbody></table></div></details>'))
    first = datetime.fromisoformat(min(day['day'] for day in history)).strftime('%d.%m.%Y')
    return (f'<h3>История поставщиков за 90 дней</h3><p class="sub">Первая доступная запись: {first}. '
            'Показаны только даты успешных наблюдений.</p>' + history_periods(groups, open_current=True))


def history_periods(days, open_current=False):
    """Group day disclosures by calendar month and ISO week, newest first."""
    now = datetime.fromtimestamp(time.time() + 3 * 3600, timezone.utc).date()
    months = {}
    for day, content in sorted(days, key=lambda entry: entry[0], reverse=True):
        date = datetime.fromisoformat(day).date()
        iso_year, week, _ = date.isocalendar()
        months.setdefault((date.year, date.month), {}).setdefault((iso_year, week), []).append(content)
    month_names = ("", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль",
                   "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
    current_week = now.isocalendar()[:2]
    rendered = []
    for (year, month), weeks in months.items():
        month_open = open_current and (year, month) == (now.year, now.month)
        children = []
        for (week_year, week), entries in weeks.items():
            week_open = month_open and (week_year, week) == current_week
            label = f"{week:02d}{week_year % 100:02d}"
            children.append(f'<details class="history-period history-week"{" open" if week_open else ""}>'
                            f'<summary>Неделя {label}</summary>{"".join(entries)}</details>')
        rendered.append(f'<details class="history-period history-month"{" open" if month_open else ""}>'
                        f'<summary>{month_names[month]} {year}</summary>{"".join(children)}</details>')
    return "".join(rendered)


def market_history_view(rows):
    if not rows:
        return '<h2>История цен конкурентов за 90 дней</h2><p class="sub">Подтверждённых наблюдений за этот период нет.</p>'
    days = {}
    for row in rows:
        days.setdefault(row["stamp"][:10], []).append(row)
    currency = esc(OPTIONS.get("currency", "BYN"))
    groups = []
    for day, entries in days.items():
        minimum = min(row["price"] for row in entries)
        sources = ", ".join(sorted({row["shop"] for row in entries if row["price"] == minimum}))
        date = datetime.fromisoformat(day).strftime("%d.%m.%Y")
        details = "".join(f'<tr><td>{esc(row["stamp"][11:])}</td><td>{esc(row["shop"])}</td>'
                          f'<td>{amount(row["price"])}</td></tr>' for row in entries)
        groups.append((day, f'<details class="supplier-day"><summary>{date} · {amount(minimum)} '
                            f'{currency} · {esc(sources)}</summary><div class="table"><table>'
                            '<thead><tr><th>Время</th><th>Магазин</th><th>Цена</th></tr></thead>'
                            f'<tbody>{details}</tbody></table></div></details>'))
    first = datetime.fromisoformat(min(days)).strftime('%d.%m.%Y')
    return (f'<h2>История цен конкурентов за 90 дней</h2><p class="sub">Первая доступная запись: {first}. '
            'Показаны только даты успешных наблюдений.</p>' + history_periods(groups))


def price_charts(db, history, market_title, cutoff, as_of=None):
    as_of = int(time.time()) if as_of is None else int(as_of)
    purchase = [day for day in reversed(history) if day["price"] is not None]
    market = db.execute("""
        WITH prices AS (
        SELECT date(m.observed,'unixepoch','+3 hours') AS day, m.price, m.shop AS source
        FROM market_history m WHERE m.title=? AND m.observed BETWEEN ? AND ?
          AND NOT EXISTS (SELECT 1 FROM hidden_market_shops h WHERE h.shop=m.shop)
        ), ranked AS (
            SELECT *, min(price) OVER (PARTITION BY day) AS minimum FROM prices
        )
        SELECT day, price, group_concat(source, ', ') AS sources
        FROM (SELECT DISTINCT day, price, source FROM ranked WHERE price=minimum ORDER BY day, source)
        GROUP BY day, price ORDER BY day
        """, (market_title, cutoff, as_of)).fetchall() if market_title else []
    return ('<div class="price-charts">'
            + price_chart(purchase, "Минимальная закупка за 90 дней", "Лучшая цена в наличии за день",
                          "Пока нет цен с подтверждённым остатком.")
            + price_chart(market, "Минимальная цена конкурентов за 90 дней", "Лучшая цена магазинов за день",
                          "Пока нет истории цен выбранных магазинов." if market_title else
                          "Привяжите модель конкурента, чтобы увидеть её историю.")
            + '</div>')


def price_chart(rows, title, caption, empty):
    heading = f'<h3>{title}</h3>'
    if not rows:
        return f'<div>{heading}<p class="sub">{empty}</p></div>'
    currency = esc(OPTIONS.get("currency", "BYN"))
    low = min(row["price"] for row in rows)
    high = max(row["price"] for row in rows)
    first = datetime.fromisoformat(rows[0]["day"])
    last = datetime.fromisoformat(rows[-1]["day"])
    span = (last - first).days
    points = []
    labels = []
    for row in rows:
        day = datetime.fromisoformat(row["day"])
        price = amount(row["price"])
        x = 50 if not span else 100 * (day - first).days / span
        y = 50 if high == low else 100 * (high - row["price"]) / (high - low)
        points.append((x, y))
        date = day.strftime("%d.%m.%Y")
        label = f"{date} · {price} {currency}"
        sources = esc(row["sources"])
        edge = " chart-start" if x < 20 else " chart-end" if x > 80 else ""
        labels.append(f'<span class="chart-point{edge}" style="left:{x:.3f}%;top:{y:.3f}%" '
                      f'tabindex="0" role="img" aria-label="{label} · {sources}">'
                      f'<span class="chart-tooltip" aria-hidden="true">{label}<br>{sources}</span></span>')
    segments = []
    for (x, y), (next_x, next_y) in zip(points, points[1:]):
        dx, dy = next_x - x, (next_y - y) / 2  # The chart is twice as wide as it is tall.
        width = math.hypot(dx, dy)
        angle = math.degrees(math.atan2(dy, dx))
        gap = " chart-gap" if dx > 100 / max(span, 1) + 0.00001 else ""
        segments.append(f'<span class="chart-line{gap}" style="left:{x:.3f}%;top:{y:.3f}%;'
                        f'width:{width:.3f}%;transform:rotate({angle:.3f}deg)"></span>')
    limits = f'{amount(low)} {currency}' if low == high else f'{amount(low)}–{amount(high)} {currency}'
    return (f'<div>{heading}<p class="sub">{caption} · {limits}</p>'
            f'<div class="purchase-chart">{"".join(segments + labels)}</div>'
            f'<div class="chart-dates" aria-hidden="true"><span>{first:%d.%m.%Y}</span>'
            f'<span>{last.strftime("%d.%m.%Y") if span else ""}</span></div></div>')


def purchase_trend(current, previous):
    if current is None or previous is None or current == previous:
        return ""
    direction, arrow, description = (("down", "↓", "снизилась") if current < previous
                                     else ("up", "↑", "выросла"))
    label = f"Цена {description} на {amount(abs(current - previous))}. Предыдущая цена {amount(previous)}"
    return (f' <span class="price-trend {direction}" role="img" aria-label="{esc(label)}" '
            f'title="{esc(label)}">{arrow}</span>')


class TelegramDeliveryError(ValueError):
    def __init__(self, message, definite=True):
        super().__init__(message)
        self.definite = definite


def send_telegram(token, chat, message, topic_id=None):
    payload = {"chat_id": chat, "text": message, "link_preview_options": {"is_disabled": True}}
    if topic_id is not None:
        payload["message_thread_id"] = topic_id
    payload = json.dumps(payload).encode()
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            if not json.load(response).get("ok"):
                raise TelegramDeliveryError("Telegram отклонил сообщение.")
    except urllib.error.HTTPError as exc:
        with exc:
            try:
                body = json.loads(exc.read(8192))
                description = str(body.get("description", "")).lower()
                parameters = body.get("parameters") or {}
            except (ValueError, AttributeError):
                description, parameters = "", {}
        hint = ""
        if exc.code in (401, 404):
            hint = "Проверьте токен бота."
        elif isinstance(parameters, dict) and isinstance(parameters.get("migrate_to_chat_id"), int):
            hint = f'Группа стала супергруппой. Новый ID: {parameters["migrate_to_chat_id"]}.'
        elif "chat not found" in description:
            hint = "Проверьте ID группы и участие бота в ней."
        elif "thread not found" in description:
            hint = "Проверьте ID темы в этой группе."
        elif exc.code == 403 or "not enough rights" in description:
            hint = "Проверьте участие бота в группе и право отправлять сообщения."
        elif exc.code == 429:
            hint = "Telegram ограничил частоту отправки. Приложение повторит попытку позже."
        raise TelegramDeliveryError(f"HTTP {exc.code}. {hint}".strip(), definite=400 <= exc.code < 500 and exc.code != 408) from None


def deliver(message):
    if OPTIONS.get("telegram_token") and OPTIONS.get("telegram_chat"):
        send_telegram(OPTIONS["telegram_token"], OPTIONS["telegram_chat"], message)
    elif OPTIONS.get("smtp_host") and OPTIONS.get("email_to"):
        email = EmailMessage()
        email["Subject"] = "Сводка закупок"
        email["From"] = OPTIONS["email_from"]
        email["To"] = OPTIONS["email_to"]
        email.set_content(message)
        with smtplib.SMTP_SSL(OPTIONS["smtp_host"], int(OPTIONS.get("smtp_port", 465)),
                              timeout=20, context=ssl.create_default_context()) as client:
            if OPTIONS.get("smtp_user"):
                client.login(OPTIONS["smtp_user"], OPTIONS["smtp_password"])
            client.send_message(email)
    else:
        raise ValueError("Notification channel is missing")


def state(db, key):
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row[0] if row else 0


def notification_enabled(name):
    return enabled_value(OPTIONS.get(name, name != 'stock_alerts_enabled'))


def enabled_value(value):
    return value is not False and str(value).strip().lower() not in {'0', 'false', 'off', 'no'}


def stock_mail_review_only(value=None):
    value = OPTIONS.get('stock_mail_review_only', '0') if value is None else value
    return str(value).strip().lower() in {'1', 'true', 'on', 'yes'}


def reserve_alerts(kind, destination, items):
    """Reserve every item before a network request; unresolved attempts are never resent automatically."""
    now = int(time.time())
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        reserved = []
        for item, target_type, target in items:
            inserted = db.execute('''INSERT OR IGNORE INTO alert_delivery_attempts
                (kind,destination,item,status,target_type,target,updated,attempt_id) VALUES(?,?,?,'sending',?,?,?,?)''',
                (kind, destination, str(item), target_type or '', target, now, secrets.token_hex(16))).rowcount
            if inserted:
                reserved.append(str(item))
        return reserved


def finish_alerts(kind, destination, items, outcome, *, expected_attempt=None, required_status=None):
    processed = 0
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        for item in map(str, items):
            row = db.execute('SELECT * FROM alert_delivery_attempts WHERE kind=? AND destination=? AND item=?',
                             (kind, destination, item)).fetchone()
            if not row:
                continue
            if ((expected_attempt is not None and not hmac.compare_digest(row['attempt_id'], expected_attempt))
                    or (required_status is not None and row['status'] != required_status)):
                continue
            if outcome == 'sent':
                if kind == 'goal':
                    db.execute('REPLACE INTO stock_goal_alerts VALUES(?,?,?,?)',
                               (destination, item, row['target_type'], row['target']))
                elif kind == 'stock':
                    db.execute('INSERT OR IGNORE INTO stock_deficit_alerts VALUES(?,?)', (destination, int(item)))
                elif kind == 'digest':
                    db.execute("REPLACE INTO state VALUES('digest',?)", (row['target'],))
            if outcome in {'sent', 'retry'}:
                db.execute('DELETE FROM alert_delivery_attempts WHERE kind=? AND destination=? AND item=?',
                           (kind, destination, item))
            else:
                db.execute("UPDATE alert_delivery_attempts SET status='uncertain',updated=? WHERE kind=? AND destination=? AND item=?",
                           (int(time.time()), kind, destination, item))
            event = ('review_' + outcome) if expected_attempt is not None else outcome
            db.execute('INSERT INTO alert_delivery_log(kind,destination,item,event,happened) VALUES(?,?,?,?,?)',
                       (kind, destination, item, event, int(time.time())))
            processed += 1
    return processed


def alert_error_outcome(exc):
    return 'retry' if isinstance(exc, TelegramDeliveryError) and exc.definite else 'uncertain'


def send_goal_alerts():
    if not notification_enabled('goal_alerts_enabled'):
        return
    token = OPTIONS.get("goal_telegram_token")
    chat = str(OPTIONS.get("goal_telegram_chat") or "").strip()
    topic = OPTIONS.get("goal_telegram_topic_id")
    destinations = []
    if chat:
        destinations.append((chat, topic))
    for destination in OPTIONS.get("goal_telegram_destinations") or []:
        destination_chat = str(destination.get("chat") or "").strip()
        if destination_chat:
            destinations.append((destination_chat, destination.get("topic_id")))
    destinations = list(dict.fromkeys(destinations))
    url = (OPTIONS.get("goal_app_url") or "").strip()
    if not (token and destinations and url):
        return
    app = urllib.parse.urlsplit(url)
    if app.scheme != "https" or not app.hostname or app.username or app.password or app.query or app.fragment:
        raise ValueError("Invalid goal application URL")
    with database() as db:
        if not timestamp_fresh(state(db, "checked"), time.time(), 2 * int(OPTIONS.get("poll_hours", 6)) * 3600):
            return
        rows = results(db)
        sent = {(row["chat"], row["item"]): (row["target_type"], row["target"]) for row in db.execute(
            "SELECT chat,item,target_type,target FROM stock_goal_alerts")}
    failures = []
    for row in rows:
        item = row["item"]
        target_type, target = row["target_type"], row["target"]
        if target is not None and (row["buy"] is None or (target_type != "buy" and row["market"] is None)
                                   or not row.get('price_fresh', True)):
            continue
        reason, priority = decision(row)
        link = urllib.parse.urlunsplit(app._replace(query=urllib.parse.urlencode({"item": item})))
        currency = OPTIONS.get("currency", "BYN")
        lines = [reason, f'{row["name"]} · ID {item}', f'Цель · {target_label(row)}',
                 f'Закупка {amount(row["buy"])} {currency} · {row["buy_supplier"]}']
        if row["note"]:
            lines.append(f'Комментарий · {row["note"]}')
        if not row.get('stock_stale') and row["stock_deviation"] is not None:
            lines.append(f'Отклонение от нормы: {row["stock_deviation"]:+d} шт.')
        lines.append(link)
        for chat, topic in destinations:
            destination_key = f"{chat}:{topic}" if topic is not None else chat
            if priority != 1:
                if (destination_key, item) in sent:
                    with database() as db:
                        db.execute("DELETE FROM stock_goal_alerts WHERE chat=? AND item=?", (destination_key, item))
                continue
            if sent.get((destination_key, item)) == (target_type, target):
                continue
            if not reserve_alerts('goal', destination_key, [(item, target_type, target)]):
                continue
            try:
                send_telegram(token, chat, "\n".join(lines), topic)
            except Exception as exc:
                finish_alerts('goal', destination_key, [item], alert_error_outcome(exc))
                detail = str(exc) if isinstance(exc, TelegramDeliveryError) else type(exc).__name__
                failures.append(f"Группа {chat}, тема {topic or 'общая'}: {detail}")
                continue
            finish_alerts('goal', destination_key, [item], 'sent')
    if failures:
        raise TelegramDeliveryError("; ".join(dict.fromkeys(failures)))


def send_stock_alerts():
    """Send one stock alert per deficit episode; never repeat an unchanged deficit."""
    if not notification_enabled('stock_alerts_enabled'):
        return
    token = OPTIONS.get('goal_telegram_token')
    chat = str(OPTIONS.get('goal_telegram_chat') or '').strip()
    destinations = [(chat, OPTIONS.get('goal_telegram_topic_id'))] if chat else []
    for destination in OPTIONS.get('goal_telegram_destinations') or []:
        dest_chat = str(destination.get('chat') or '').strip()
        if dest_chat:
            destinations.append((dest_chat, destination.get('topic_id')))
    destinations = list(dict.fromkeys(destinations))
    url = (OPTIONS.get('goal_app_url') or '').strip()
    if not token or not destinations or not url:
        return
    app_url = urllib.parse.urlsplit(url)
    if app_url.scheme != 'https' or not app_url.hostname or app_url.username or app_url.password or app_url.query or app_url.fragment:
        raise ValueError('Invalid goal application URL')
    with database() as db:
        age = int(OPTIONS.get('stock_max_age_hours') or 72)
        snapshots = [inventory_norms.stock_snapshot(db, category, age) for category in ('appliances', 'parts')]
        if any(not snap['checked'] or snap['stale'] for snap in snapshots):
            return
        products = [item for snap in snapshots for item in snap['products']]
        sent = {(r['destination'], r['product_id']) for r in db.execute(
            'SELECT destination,product_id FROM stock_deficit_alerts')}
    errors = []
    for destination, topic in destinations:
        dest_key = f'{destination}:{topic}' if topic is not None else destination
        new = []
        for product in products:
            deviation = product['deviation']
            key = (dest_key, product['id'])
            if deviation is None:
                if product['norm'] is None and product['stock'] is not None and key in sent:
                    with database() as db:
                        db.execute('DELETE FROM stock_deficit_alerts WHERE destination=? AND product_id=?', key)
                continue
            if deviation >= 0:
                if key in sent:
                    with database() as db:
                        db.execute('DELETE FROM stock_deficit_alerts WHERE destination=? AND product_id=?', key)
                continue
            if key not in sent:
                query = urllib.parse.urlencode({'stock_view': product['category'], 'stock_item': product['id']})
                link = urllib.parse.urlunsplit(app_url._replace(query=query))
                line = f'{product["name"]} · {deviation:+d} шт.\n{link}'
                new.append((product['id'], line))
        batches, current, size = [], [], 40
        for product_id, line in new:
            if current and size + len(line) + 2 > 3500:
                batches.append(current)
                current, size = [], 40
            current.append((product_id, line))
            size += len(line) + 2
        if current:
            batches.append(current)
        for batch in batches:
            reserved = set(reserve_alerts('stock', dest_key, [(product_id, '', None) for product_id, _ in batch]))
            batch = [(product_id, line) for product_id, line in batch if str(product_id) in reserved]
            if not batch:
                continue
            message = 'Запас ниже норматива\n\n' + '\n\n'.join(line for _, line in batch)
            try:
                send_telegram(token, destination, message, topic)
            except Exception as exc:
                finish_alerts('stock', dest_key, [product_id for product_id, _ in batch], alert_error_outcome(exc))
                detail = str(exc) if isinstance(exc, TelegramDeliveryError) else type(exc).__name__
                errors.append(f'Группа {destination}, тема {topic or "общая"}: {detail}')
                break
            finish_alerts('stock', dest_key, [product_id for product_id, _ in batch], 'sent')
    if errors:
        raise TelegramDeliveryError('; '.join(dict.fromkeys(errors)))


def send_due():
    if not ((OPTIONS.get("telegram_token") and OPTIONS.get("telegram_chat"))
            or (OPTIONS.get("smtp_host") and OPTIONS.get("email_to"))):
        return
    now = int(time.time())
    with database() as db:
        last = state(db, "digest")
        if last > now:
            db.execute("REPLACE INTO state VALUES('digest',?)", (now,))
            return
        if last and now - last < int(OPTIONS.get("digest_days", 3)) * 86400:
            return
        if not last:
            db.execute("REPLACE INTO state VALUES('digest',?)", (now,))
            return
        checked = state(db, "checked")
        if not timestamp_fresh(checked, now, 2 * int(OPTIONS.get("poll_hours", 6)) * 3600):
            return
        candidates = [row for row in results(db) if decision(row)[1]]
    if candidates:
        candidates.sort(key=lambda row: (
            decision(row)[1],
            row["buy"] - (row["market"] or (row["target"] if row["target_type"] == "buy" else 0) or 0)
        ))
        lines = [f"К закупке · {OPTIONS.get('currency', 'BYN')}"]
        footer = f"Всего позиций: {len(candidates)}. Полный список в приложении."
        for row in candidates[:15]:
            details = [f"Закупка {amount(row['buy'])} · {row['buy_supplier'][:80]}", decision(row)[0]]
            if row["target"] is not None:
                details.append(f"Цель · {target_label(row)}")
            if row["previous_buy"] is not None and row["previous_buy"] != row["buy"]:
                change = Decimal(row["buy"] - row["previous_buy"]) / 100
                details.append(f"Изменение закупки {change:+.2f} (было {amount(row['previous_buy'])})")
            if row["market"] is not None:
                details.append(f"Конкуренты {amount(row['market'])} · {competitor_gap(row)}")
            if row["low_90"] is not None:
                details.append(f"Мин. за 90 дней {amount(row['low_90'])} · {low_price_date(row)}"
                               f" · {row['low_supplier'][:80]}")
            block = f"{row['name'][:80]} [{row['item'][:40]}]\n" + "\n".join(details)
            if len("\n\n".join([*lines, block, footer])) > 3900:
                break
            lines.append(block)
        if len(lines) - 1 < len(candidates):
            lines.append(footer)
        if not reserve_alerts('digest', 'configured', [('digest', '', now)]):
            return
        try:
            deliver("\n\n".join(lines))
        except Exception as exc:
            finish_alerts('digest', 'configured', ['digest'], alert_error_outcome(exc))
            raise
        finish_alerts('digest', 'configured', ['digest'], 'sent')
    with database() as db:
        db.execute("REPLACE INTO state VALUES('digest',?)", (now,))


def stock_report_payload(db, category):
    snapshot = inventory_norms.stock_snapshot(db, category, int(OPTIONS.get('stock_max_age_hours') or 72))
    label = 'Бытовая техника' if category == 'appliances' else 'Запчасти'
    stamp = (datetime.fromtimestamp(snapshot['checked'], stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M')
             if snapshot['checked'] else 'импорта ещё не было')
    if not snapshot['detailed']:
        return f'{label}: нет актуального детального импорта остатков. Последний импорт: {stamp}.', None
    if category == 'appliances':
        enrich_stock_prices(db, snapshot)
    products = snapshot['products']
    if not products:
        return f'{label}: в разделе нет товаров для расчёта. Последний импорт: {stamp}.', None
    unresolved = [p for p in products if p['recommendation']['status'] in ('Нет актуальных остатков', 'Нет расчёта')]
    needs = [p for p in products if p['recommendation']['total_need'] > 0]
    controlled = [p for p in products if p['recommendation']['status'] != 'Норматив не задан']
    unconfigured = len(products) - len(controlled)
    if not needs:
        if unresolved:
            return f'{label}: расчёт не выполнен для {len(unresolved)} товаров. Проверьте связи и типы мест хранения.', None
        if not controlled:
            return f'{label}: нормативы не заданы.', None
        return f'{label}: Запасы в норме для контролируемых товаров.' + (f' Без норматива: {unconfigured}.' if unconfigured else ''), None
    message = f'{label}: рекомендации по запасам. Последний импорт: {stamp}.'
    if unresolved:
        message += f' Не удалось рассчитать товаров: {len(unresolved)}; причины указаны в файле.'
    return message, stock_export.workbook(snapshot, category)


def send_stock_report(token, chat, topic, message, workbook, category):
    if not token:
        raise stock_delivery.DefiniteDeliveryError('Не настроен токен Telegram.')
    if workbook is None:
        payload = {'chat_id': chat, 'text': message}
        if topic is not None:
            payload['message_thread_id'] = topic
        request = urllib.request.Request(f'https://api.telegram.org/bot{token}/sendMessage',
            data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                if not json.load(response).get('ok'):
                    raise stock_delivery.DefiniteDeliveryError('Telegram отклонил сообщение. Проверьте группу и тему.')
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500:
                raise stock_delivery.DefiniteDeliveryError(f'Telegram отклонил сообщение (HTTP {exc.code}).') from None
            raise
        return
    boundary = 'zakupka' + secrets.token_hex(16)
    body = bytearray()
    def field(name, value):
        body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    field('chat_id', chat)
    if topic is not None:
        field('message_thread_id', topic)
    field('caption', message)
    body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="stock-{category}.xlsx"\r\n'
                'Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n'.encode())
    body.extend(workbook)
    body.extend(f'\r\n--{boundary}--\r\n'.encode())
    request = urllib.request.Request(f'https://api.telegram.org/bot{token}/sendDocument', data=bytes(body),
                                     headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if not json.load(response).get('ok'):
                raise stock_delivery.DefiniteDeliveryError('Telegram отклонил файл. Проверьте группу и тему.')
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500:
            raise stock_delivery.DefiniteDeliveryError(f'Telegram отклонил файл (HTTP {exc.code}).') from None
        raise


def process_stock_reports(now=None):
    now = time.time() if now is None else now
    with database() as db:
        settings = [dict(row) for row in db.execute('SELECT * FROM stock_report_settings WHERE enabled=1')]
        for setting in settings:
            due = stock_delivery.next_due(setting, now)
            if due is not None:
                message, workbook = stock_report_payload(db, setting['category'])
                stock_delivery.queue(db, setting, due, message, workbook, now)
    token = OPTIONS.get('goal_telegram_token') or OPTIONS.get('telegram_token') or ''
    stock_delivery.attempt(database, send_stock_report, token, now)


def maintain_database(now=None):
    now = int(time.time() if now is None else now)
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM norm_excel_previews WHERE created<?', (now - 3600,))
        db.execute('DELETE FROM norm_excel_templates WHERE created<?', (now - 90 * 86400,))
        db.execute("UPDATE stock_report_outbox SET workbook=NULL WHERE status='sent' AND updated<? AND workbook IS NOT NULL",
                   (now - 90 * 86400,))
        db.execute('DELETE FROM stock_mail_events WHERE updated<?', (now - 90 * 86400,))
        db.execute('DELETE FROM established_price_mail WHERE updated<?', (now - 90 * 86400,))
        db.execute('DELETE FROM alert_delivery_log WHERE happened<?', (now - 90 * 86400,))
        db.execute('DELETE FROM alert_delivery_log WHERE id IN (SELECT id FROM alert_delivery_log ORDER BY id DESC LIMIT -1 OFFSET 10000)')
        db.execute("REPLACE INTO state VALUES('maintenance_checked',?)", (now,))
        db.execute("REPLACE INTO state VALUES('maintenance_error',0)")


def certificate_import_worker():
    last_signature = None
    last_integrity_check = 0
    next_attempt = 0
    retry_delay = 60
    while True:
        try:
            root = certificates_v2.ROOT
            s = (root / 'snapshot-v2.jsonl.gz').stat()
            signature = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
            needs_import = signature != last_signature
            with database() as db:
                version = db.execute("SELECT value FROM cert_v2_meta WHERE key='validation_version'").fetchone()
                needs_import |= not version or json.loads(version[0]) != certificates_v2.INDEX_VALIDATION_VERSION
                if not needs_import:
                    try:
                        with closing(certificates_v2._open_index(db)) as index:
                            index.execute('SELECT id FROM documents LIMIT 1').fetchone()
                            if time.monotonic() - last_integrity_check >= 900:
                                if index.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                                    raise sqlite3.DatabaseError('Повреждён индекс реестра')
                                last_integrity_check = time.monotonic()
                    except (OSError, sqlite3.Error, certificates_v2.ImportErrorV2, ValueError):
                        needs_import = True
            if needs_import and time.monotonic() >= next_attempt:
                certificates_v2.import_snapshot(DATA / 'prices.sqlite3', root)
                last_signature = signature
                retry_delay = 60
                next_attempt = 0
            if not needs_import or (next_attempt == 0 and last_signature == signature):
                CERT_IMPORT.update(message='', last_checked=time.time())
        except (OSError, sqlite3.Error, certificates_v2.ImportErrorV2, ValueError) as exc:
            CERT_IMPORT.update(message='Импорт реестра: ' + (str(exc) if isinstance(exc, certificates_v2.ImportErrorV2) else type(exc).__name__),
                               last_checked=time.time())
            next_attempt = time.monotonic() + retry_delay
            retry_delay = min(retry_delay * 2, 900)
        time.sleep(60)


def worker():
    global LAST_ERROR
    last_attempt = 0
    last_alert_failure = 0
    last_stock_alert_failure = 0
    last_stock_mail_attempt = 0
    last_maintenance_attempt = 0
    while True:
        try:
            with LOCK:
                with database() as db:
                    checked = [state(db, key) for option, key in
                               (("feed_url", "checked"), ("competitor_url", "market_checked"),
                                ("catalog_url", "catalog_checked"))
                               if OPTIONS.get(option)]
                now = time.time()
                if elapsed_or_clock_reset(now, last_maintenance_attempt, 6 * 3600):
                    last_maintenance_attempt = now
                    try:
                        maintain_database(now)
                    except (sqlite3.Error, OSError) as exc:
                        print(f"{datetime.now(stock_delivery.MINSK):%d.%m.%Y %H:%M:%S} · Обслуживание базы: {type(exc).__name__}", flush=True)
                        try:
                            with database() as db:
                                db.execute("REPLACE INTO state VALUES('maintenance_error',1)")
                        except sqlite3.Error:
                            pass
                if (elapsed_or_clock_reset(now, last_attempt, 300)
                        and poll_due(checked, now, int(OPTIONS.get("poll_hours", 6)) * 3600)):
                    last_attempt = now
                    LAST_ERROR = sync()
                if elapsed_or_clock_reset(now, last_stock_mail_attempt, 300):
                    last_stock_mail_attempt = now
                    try:
                        poll_stock_mail()
                    except Exception as exc:
                        print(f"{datetime.now(stock_delivery.MINSK):%d.%m.%Y %H:%M:%S} · Остатки 1С · ошибка почты: {MAIL_CHECK['status']}", flush=True)
                    try:
                        poll_price_mail()
                    except Exception as exc:
                        print(f"{datetime.now(stock_delivery.MINSK):%d.%m.%Y %H:%M:%S} · Установленные цены · ошибка почты: {PRICE_MAIL_CHECK['status']}", flush=True)
                if elapsed_or_clock_reset(time.time(), last_alert_failure, 300):
                    try:
                        send_goal_alerts()
                    except Exception as exc:
                        detail = str(exc) if isinstance(exc, TelegramDeliveryError) else type(exc).__name__
                        print(f"{datetime.now(stock_delivery.MINSK):%d.%m.%Y %H:%M:%S} · Telegram alerts: {detail}", flush=True)
                        last_alert_failure = time.time()
                if elapsed_or_clock_reset(time.time(), last_stock_alert_failure, 300):
                    try:
                        send_stock_alerts()
                    except Exception as exc:
                        detail = str(exc) if isinstance(exc, TelegramDeliveryError) else type(exc).__name__
                        print(f"{datetime.now(stock_delivery.MINSK):%d.%m.%Y %H:%M:%S} · Stock alerts: {detail}", flush=True)
                        last_stock_alert_failure = time.time()
                process_stock_reports()
                send_due()
        except Exception as exc:
            LAST_ERROR = f"Ошибка фоновой задачи ({type(exc).__name__})"
            time.sleep(300)
        time.sleep(30)


def esc(value):
    return html.escape(str(value), quote=True)


def form(action, body, css="", *, token=TOKEN, multipart=False):
    enctype = ' enctype="multipart/form-data"' if multipart else ""
    return (f'<form method="post" class="{css}"{enctype}><input type="hidden" name="token" value="{token}">'
            f'<input type="hidden" name="action" value="{action}">{body}</form>')


def xlsx_products(raw):
    def xml(archive, path):
        if archive.getinfo(path).file_size > 24 * 1024 * 1024:
            raise FormError("Лист Excel слишком большой.")
        content = archive.read(path).decode("utf-8-sig")
        if "<!DOCTYPE" in content.upper():
            raise FormError("Не поддерживается этот формат листа Excel.")
        return ET.fromstring(content)

    def string(element):
        return "".join(node.text or "" for node in element.iter(XLSX_NS + "t"))

    def cells(row, strings):
        values = {}
        for cell in row.findall(XLSX_NS + "c"):
            column = re.match(r"[A-Z]+", cell.get("r", ""))
            if not column or cell.find(XLSX_NS + "f") is not None:
                continue
            value = cell.findtext(XLSX_NS + "v", "")
            kind = cell.get("t")
            if kind == "s":
                value = strings[int(value)]
            elif kind == "inlineStr":
                value = string(cell)
            values[column[0]] = value.strip()
        return values

    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            members = archive.namelist()
            strings = []
            if "xl/sharedStrings.xml" in members:
                strings = [string(entry) for entry in xml(archive, "xl/sharedStrings.xml")]
            sheets = [name for name in members if re.fullmatch(r"xl/worksheets/sheet[0-9]+\.xml", name)]
            for sheet in sheets[:10]:
                rows = iter(xml(archive, sheet).iter(XLSX_NS + "row"))
                for index, row in enumerate(rows):
                    if index >= 20:
                        break
                    headings = {value.casefold(): col for col, value in cells(row, strings).items()}
                    if {"идентификатор", "название товара"} <= headings.keys():
                        return read_product_rows(rows, strings, cells, headings)
    except (BadZipFile, ET.ParseError, OSError, ValueError, IndexError, KeyError, RuntimeError) as exc:
        if isinstance(exc, FormError):
            raise
        raise FormError("Не удалось прочитать Excel. Загрузите выгрузку «Сводный прайс» в формате .xlsx.") from None
    raise FormError("В файле нет колонок «Идентификатор» и «Название товара».")


def read_product_rows(rows, strings, cells, headings):
    products = {}
    invalid = duplicates = 0
    for row in rows:
        values = cells(row, strings)
        if not any(values.values()):
            continue
        item = values.get(headings["идентификатор"], "")
        name = values.get(headings["название товара"], "")
        match = re.fullmatch(r"#?([0-9]{1,120})(?:\.0+)?", item)
        if match:
            item = match[1]
        elif re.fullmatch(r"[0-9]{1,120}(?:\.[0-9]{1,120})?[Ee][+-]?[0-9]{1,3}", item):
            number = Decimal(item)
            item = str(int(number)) if number.adjusted() < 120 and number == number.to_integral_value() else ""
        else:
            item = ""
        if not item or not name or len(name) > 120:
            invalid += 1
            continue
        if item in products:
            duplicates += 1
        else:
            brand = values.get(headings.get("бренд"), "")[:120]
            category = values.get(headings.get("категория"), "")[:120]
            products[item] = (name, brand, category)
    return products, invalid, duplicates


def import_xlsx(raw):
    products, invalid, duplicates = xlsx_products(raw)
    with database() as db:
        db.executemany("INSERT OR IGNORE INTO watch(item,name,target) VALUES(?,?,NULL)",
                       ((item, name) for item, (name, _, _) in products.items()))
        inserted = db.total_changes
        db.executemany('INSERT OR REPLACE INTO imported_catalog_names VALUES(?,?,?)',
                       ((item, name, int(time.time())) for item, (name, _, _) in products.items()))
        db.executemany("""INSERT INTO watch_metadata VALUES(?,?,?) ON CONFLICT(item) DO UPDATE SET
            brand=coalesce(nullif(excluded.brand,''),watch_metadata.brand),
            category=coalesce(nullif(excluded.category,''),watch_metadata.category)""",
            ((item, brand, category) for item, (_, brand, category) in products.items() if brand or category))
        inventory.synchronize_legacy(db)
        inventory_norms.migrate_legacy(db)
    return inserted, len(products) - inserted, invalid, duplicates


def stock_source_time(db):
    # Older databases have only the completion timestamp; use it conservatively
    # until the first import that records the actual source time.
    return state(db, 'stock_source_received') or state(db, 'stock_checked')


def record_mail_event(db, entry, *, imported=False):
    db.execute('''INSERT INTO stock_mail_events(scope,validity,uid,received,sender,subject,filename,status,imported,updated,last_status)
        VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(scope,validity,uid) DO UPDATE SET
        sender=excluded.sender,subject=excluded.subject,
        filename=CASE WHEN stock_mail_events.imported=1 THEN stock_mail_events.filename ELSE excluded.filename END,
        status=CASE WHEN stock_mail_events.imported=1 THEN stock_mail_events.status ELSE excluded.status END,
        imported=max(stock_mail_events.imported,excluded.imported),updated=excluded.updated,last_status=excluded.last_status''',
        (entry['scope'], entry['validity'], entry['uid'], entry['received'], entry['sender'], entry['subject'],
         entry.get('file', ''), entry['status'], int(imported), int(time.time()), entry['status']))


def price_mail_rule():
    sender = str(OPTIONS.get('price_mail_sender', '') or OPTIONS.get('stock_mail_sender', '')).strip().casefold()
    subject = str(OPTIONS.get('price_mail_subject', 'Мониторинг установленных цен импорт')).strip().casefold()
    return sender, subject


def price_mail_matches(address, title):
    sender, subject = price_mail_rule()
    return bool(sender and subject and address.casefold() == sender and subject in title.casefold())


def save_price_mail_event(db, entry, imported=False):
    db.execute('''INSERT INTO established_price_mail(scope,validity,uid,received,sender,subject,filename,status,imported,updated)
        VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(scope,validity,uid) DO UPDATE SET
        filename=CASE WHEN established_price_mail.imported THEN established_price_mail.filename ELSE excluded.filename END,
        status=CASE WHEN established_price_mail.imported THEN established_price_mail.status ELSE excluded.status END,
        imported=max(established_price_mail.imported,excluded.imported),updated=excluded.updated''',
        (entry['scope'], entry['validity'], entry['uid'], entry['received'], entry['sender'][:200],
         entry['subject'][:300], entry.get('file','')[:200], entry['status'], int(imported), int(time.time())))


def poll_price_mail():
    host = str(OPTIONS.get('stock_imap_host') or '').strip()
    username = str(OPTIONS.get('stock_imap_user') or '').strip()
    password = OPTIONS.get('stock_imap_password') or ''
    sender, subject = price_mail_rule()
    if not all((host, username, password, sender, subject)):
        PRICE_MAIL_CHECK.update(checked=int(time.time()), status='Не настроены почта, отправитель или тема.')
        return
    scope = hashlib.sha256((host.casefold() + '\0' + username.casefold()).encode()).hexdigest()
    client = None
    try:
        client = imaplib.IMAP4_SSL(host, int(OPTIONS.get('stock_imap_port') or 993),
                                   ssl_context=ssl.create_default_context(), timeout=20)
        client.login(username, password)
        status, _ = client.select('INBOX', readonly=True)
        if status != 'OK':
            raise ValueError('Не удалось открыть входящие письма.')
        try:
            raw_validity = client.response('UIDVALIDITY')[1]
            validity = raw_validity[0].decode('ascii') if raw_validity and raw_validity[0] else ''
            if not validity.isdigit() or len(validity) > 30:
                validity = ''
        except (AttributeError, TypeError, UnicodeError, IndexError):
            validity = ''
        status, data = client.uid('search', None, 'ALL')
        if status != 'OK':
            raise ValueError('Не удалось получить список писем.')
        candidates = []
        with database() as db:
            known = {(r['validity'], r['uid']): dict(r) for r in db.execute(
                'SELECT * FROM established_price_mail WHERE scope=?', (scope,))}
            latest = db.execute('SELECT max(received) FROM established_price_imports').fetchone()[0] or 0
        for uid in reversed(data[0].split()[-100:]):
            status, details = client.uid('fetch', uid, '(INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])')
            record = next((p for p in details if isinstance(p, tuple)), None) if status == 'OK' else None
            if not record:
                raise ValueError('Не удалось получить заголовок письма.')
            stamp = imaplib.Internaldate2tuple(record[0])
            if stamp is None:
                raise ValueError('Не удалось проверить дату письма.')
            received = int(time.mktime(stamp))
            header = BytesParser(policy=email_policy).parsebytes(record[1])
            address, title = parseaddr(str(header.get('From', '')))[1], str(header.get('Subject', ''))
            sender_match = address.casefold() == sender
            subject_match = subject in title.casefold()
            if not sender_match and not subject_match:
                continue
            uid_text = uid.decode('ascii')
            if not uid_text.isdigit():
                raise ValueError('Некорректный UID письма.')
            event_validity = validity or ('unknown-' + hashlib.sha256(str(received).encode() + b'\0' + record[1]).hexdigest())
            prior = known.get((event_validity, uid_text))
            entry = {'scope': scope, 'validity': event_validity, 'uid': uid_text, 'received': received,
                     'sender': address, 'subject': title, 'file': prior['filename'] if prior else '', 'status': ''}
            if prior and prior['imported']:
                continue
            if not sender_match:
                entry['status'] = 'Не распознано: отправитель не совпадает'
            elif not subject_match:
                entry['status'] = 'Не распознано: тема не совпадает'
            elif received > int(time.time()):
                entry['status'] = 'Дата письма в будущем'
            elif received <= latest:
                entry['status'] = 'Получено не позже загруженного прайса'
            else:
                candidates.append((uid, record, entry))
                continue
            with database() as db:
                save_price_mail_event(db, entry)
        imported = False
        blocked_newer = False
        for uid, record, entry in sorted(candidates, key=lambda x: (x[2]['received'], int(x[2]['uid'])), reverse=True):
            if imported:
                entry['status'] = 'Пропущено: загружен более новый прайс'
            elif blocked_newer:
                entry['status'] = 'Пропущено: более новый прайс требует проверки'
            else:
                try:
                    size = re.search(rb'RFC822\.SIZE\s+(\d+)', record[0])
                    if not size or int(size.group(1)) > 12 * 1024 * 1024:
                        raise ValueError('Письмо слишком большое.')
                    status, body = client.uid('fetch', uid, '(BODY.PEEK[])')
                    content = next((p[1] for p in body if isinstance(p, tuple)), None) if status == 'OK' else None
                    if content is None:
                        raise ValueError('Не удалось получить письмо.')
                    message = BytesParser(policy=email_policy).parsebytes(content)
                    attachments = [p for p in message.walk() if p.get_filename()]
                    entry['file'] = ', '.join(p.get_filename() for p in attachments)[:200]
                    files = [p for p in attachments if p.get_filename().lower().endswith('.xlsx')]
                    if len(files) != 1:
                        raise ValueError('Нужно одно вложение XLSX.')
                    entry['file'] = files[0].get_filename() or ''
                    products = established_prices.parse(files[0].get_payload(decode=True))
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        result = established_prices.apply(db, products, entry['received'], entry['file'])
                        entry['status'] = (f'Загружено: {result["count"]}; без сопоставления: {result["unmatched"]}'
                                           if result else 'Получено не позже загруженного прайса')
                        save_price_mail_event(db, entry, imported=bool(result))
                    imported = bool(result)
                    continue
                except ValueError as exc:
                    entry['status'] = 'Не распознано: ' + str(exc)[:250]
                    blocked_newer = True
                except Exception as exc:
                    entry['status'] = f'Ошибка обработки ({type(exc).__name__})'
                    blocked_newer = True
            with database() as db:
                save_price_mail_event(db, entry)
        PRICE_MAIL_CHECK.update(checked=int(time.time()), status='Проверены последние 100 писем.')
    except Exception as exc:
        if isinstance(exc, imaplib.IMAP4.error):
            detail = 'Ошибка IMAP: проверьте доступ к почтовому ящику.'
        elif isinstance(exc, (OSError, ssl.SSLError)):
            detail = 'Не удалось подключиться к почтовому серверу. Проверьте соединение и настройки SSL/TLS.'
        elif isinstance(exc, ValueError):
            detail = str(exc)
        else:
            detail = f'Не удалось проверить почту ({type(exc).__name__}).'
        PRICE_MAIL_CHECK.update(checked=int(time.time()), status=detail)
        raise
    finally:
        if client:
            try:
                client.logout()
            except (OSError, imaplib.IMAP4.error):
                pass


def import_stock(raw, received=None, mail_event=None):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if received is not None and received <= stock_source_time(db):
            return None
        locations = db.execute("""SELECT l.id, l.name, r.name AS region FROM stock_locations l
            JOIN stock_regions r ON r.id=l.region_id WHERE l.active=1 AND r.active=1""").fetchall()
        aliases = {row["source_name"]: row["name"] for row in db.execute("""
            SELECT a.source_name,l.name FROM stock_location_aliases a JOIN stock_locations l ON l.id=a.location_id
            JOIN stock_regions r ON r.id=l.region_id WHERE l.active=1 AND r.active=1""")}
        excluded = {row["source_name"] for row in db.execute("""
            SELECT a.source_name FROM stock_location_aliases a JOIN stock_locations l ON l.id=a.location_id
            JOIN stock_regions r ON r.id=l.region_id WHERE l.active=0 OR r.active=0""")}
        unknown = set()
        try:
            products = parse_stock_workbook(raw, {row["name"]: row["region"] for row in locations},
                                            require_all=True, aliases=aliases, unknown=unknown, excluded=excluded)
        except ValueError as exc:
            if unknown:
                # Keep the rejected report's names available for manual mapping,
                # without applying any quantities from the rejected report.
                db.rollback()
                db.executemany("INSERT OR IGNORE INTO stock_unknown_locations(source_name) VALUES(?)",
                               ((name,) for name in sorted(unknown)))
                db.commit()
            extra = (" Неизвестные названия в файле: " + "; ".join(sorted(unknown))
                     if unknown and "отсутствуют включённые" in str(exc) else "")
            raise FormError(str(exc) + extra) from None
        location_ids = {row["name"]: row["id"] for row in locations}
        legacy_regions = {row["region_id"]: row["code"] for row in db.execute(
            "SELECT region_id,code FROM stock_legacy_regions")}
        location_regions = {row["id"]: row["region_id"] for row in db.execute(
            "SELECT id,region_id FROM stock_locations")}
        def legacy_totals(product):
            totals = {"minsk": 0, "gomel": 0, "mogilev": 0}
            for location, quantity in product["locations"].items():
                code = legacy_regions.get(location_regions[location_ids[location]])
                if code:
                    totals[code] += quantity
            return totals
        previous_nonzero = {row['article'] for row in db.execute('''SELECT v.article FROM stock_location_values v
            JOIN stock_locations l ON l.id=v.location_id JOIN stock_regions r ON r.id=l.region_id
            WHERE l.active=1 AND r.active=1 GROUP BY v.article HAVING sum(v.quantity)>0''')}
        now_nonzero = {article for article, product in products.items() if sum(product['locations'].values()) > 0}
        zeroed = len(previous_nonzero - now_nonzero)
        unusual_zeroing = zeroed if len(previous_nonzero) >= 10 and zeroed >= 10 and zeroed * 2 >= len(previous_nonzero) else 0
        db.execute("DELETE FROM stock_articles")
        db.execute("DELETE FROM stock_location_values WHERE location_id IN "
                   "(SELECT id FROM stock_locations WHERE active=1)")
        db.executemany("INSERT INTO stock_articles VALUES(?,?,?,?,?)", (
            (article, product["name"], legacy_totals(product)["minsk"],
             legacy_totals(product)["gomel"], legacy_totals(product)["mogilev"])
            for article, product in products.items()))
        db.executemany("INSERT INTO stock_location_values(article,location_id,quantity) VALUES(?,?,?)", (
            (article, location_ids[location], quantity)
            for article, product in products.items() for location, quantity in product["locations"].items()))
        db.execute("DELETE FROM stock_unknown_locations")
        db.executemany("INSERT INTO stock_unknown_locations(source_name) VALUES(?)", ((name,) for name in sorted(unknown)))
        db.execute("INSERT OR REPLACE INTO state VALUES ('stock_locations_checked',?)", (int(time.time()),))
        db.execute("DELETE FROM state WHERE key='stock_locations_stale'")
        inventory.synchronize_legacy(db)
        inventory_norms.migrate_legacy(db)
        existing_articles = {row["article"] for row in db.execute("SELECT article FROM stock_bindings")}
        existing_articles.update(row["article"] for row in db.execute("SELECT article FROM inventory_links"))
        existing_articles.update(row["article"] for row in db.execute("SELECT article FROM inventory_ignored"))
        existing_items = {row["item"] for row in db.execute("SELECT item FROM stock_bindings")}
        watched = results(db)
        candidates = {}
        for article in products:
            key = model_key(article)
            compact = key.replace(" ", "")
            if (article in existing_articles or len(compact) < 5
                    or not any(c.isdigit() for c in compact)
                    or not any(c.isalpha() for c in compact)):
                continue
            matches = [row["item"] for row in watched
                       if row["item"] not in existing_items
                       and re.search(r"(?<!\w)" + re.escape(key) + r"$", model_key(row["name"]))]
            if len(matches) == 1:
                candidates[article] = matches[0]
        for article, item in candidates.items():
            if list(candidates.values()).count(item) == 1:
                db.execute("INSERT INTO stock_bindings VALUES (?,?)", (article, item))
        inventory.synchronize_legacy(db)
        inventory_norms.migrate_legacy(db)
        imported_at = int(time.time())
        db.execute("REPLACE INTO state VALUES('stock_checked',?)", (imported_at,))
        db.execute("REPLACE INTO state VALUES('stock_source_received',?)", (received if received is not None else imported_at,))
        db.execute("REPLACE INTO state VALUES('stock_import_source',?)", ('mail' if received is not None else 'manual',))
        db.execute("REPLACE INTO state VALUES('stock_zeroed_warning',?)", (unusual_zeroing,))
        if mail_event is not None:
            mail_event['status'] = f'Импортировано артикулов: {len(products)}'
            record_mail_event(db, mail_event, imported=True)
    return len(products)


def stock_structure_revision(regions, locations):
    payload = [[(r['id'], r['name'], r['active']) for r in sorted(regions, key=lambda x: x['id'])],
               [(l['id'], l['name'], l['region_id'], l['active'], l['kind'])
                for l in sorted(locations, key=lambda x: x['id'])]]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def watch_attachment_revision(db, product_id, item):
    """Detect changes to either product before a user confirms a merge."""
    products = [tuple(row) for row in db.execute('''SELECT p.id,p.name,p.category,p.watch_item,l.article,
        m.price,m.updated,ar.product_id IS NOT NULL FROM inventory_products p
        LEFT JOIN inventory_links l ON l.product_id=p.id
        LEFT JOIN manual_purchase_prices m ON m.product_id=p.id
        LEFT JOIN inventory_archived ar ON ar.product_id=p.id
        WHERE p.id=? OR p.watch_item=? ORDER BY p.id''', (product_id, item))]
    ids = [row[0] for row in products]
    regions, locations = [], []
    if ids:
        placeholders = ','.join('?' for _ in ids)
        regions = [tuple(row) for row in db.execute(f'SELECT product_id,region_id,mode,value FROM inventory_region_norms WHERE product_id IN ({placeholders}) ORDER BY product_id,region_id', ids)]
        locations = [tuple(row) for row in db.execute(f'SELECT product_id,location_id,value FROM inventory_location_norms WHERE product_id IN ({placeholders}) ORDER BY product_id,location_id', ids)]
    watched = [tuple(row) for row in db.execute('''SELECT w.item,w.name,w.target,w.target_type,coalesce(n.note,'')
        FROM watch w LEFT JOIN watch_notes n ON n.item=w.item WHERE w.item=?''', (item,))]
    catalog = [tuple(row) for row in db.execute('''SELECT (SELECT name FROM product_names WHERE item=?),
        (SELECT name FROM imported_catalog_names WHERE item=?)''', (item, item))]
    payload = [product_id, item, products, regions, locations, watched, catalog]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def attach_product_watch(db, product_id, item, revision, actor):
    if not product_id.isascii() or not product_id.isdigit() or len(product_id) > 10:
        raise FormError('Выберите товар.')
    if not item.isascii() or not item.isdigit() or len(item) > 120:
        raise FormError('Укажите числовой ID ShopManager.')
    owner = db.execute('''SELECT p.name,p.watch_item,ar.product_id AS archived FROM inventory_products p
        LEFT JOIN inventory_archived ar ON ar.product_id=p.id WHERE p.id=? AND p.category='appliances' ''', (int(product_id),)).fetchone()
    if not owner or owner['archived'] is not None or owner['watch_item']:
        raise FormError('Товар уже связан или недоступен. Обновите карточку.')
    other_archived = db.execute('''SELECT 1 FROM inventory_products p JOIN inventory_archived ar ON ar.product_id=p.id
        WHERE p.watch_item=? AND p.id<>?''', (item, int(product_id))).fetchone()
    if other_archived:
        raise FormError('Карточка мониторинга находится в архиве. Сначала восстановите её.')
    actual = watch_attachment_revision(db, int(product_id), item)
    if not re.fullmatch(r'[0-9a-f]{64}', revision) or not hmac.compare_digest(revision, actual):
        raise FormError('Данные товаров изменились. Проверьте сопоставление заново.')
    if not db.execute('SELECT 1 FROM watch WHERE item=?', (item,)).fetchone():
        name = owner['name'] if len(owner['name']) <= 120 else ''
        db.execute('INSERT INTO watch(item,name,target,target_type) VALUES(?,?,NULL,?)', (item, name, 'buy'))
    try:
        inventory.attach_watch(db, int(product_id), item)
        inventory_norms.sync_legacy(db, int(product_id))
    except inventory.InventoryError as exc:
        raise FormError(str(exc)) from None
    log_watch_changes(db, item, actor, {'Связь с ShopManager': ''}, {'Связь с ShopManager': item})


def rows_revision(rows, keys):
    payload = [[row[key] for key in keys] for row in rows]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def inventory_product_rows(db):
    return db.execute('''SELECT p.id,coalesce(nullif(nullif(w.name,'ID ' || p.watch_item),''),
        pn.name,ic.name,p.name) AS name,p.category,p.watch_item,l.article
        FROM inventory_products p LEFT JOIN inventory_links l ON l.product_id=p.id
        LEFT JOIN watch w ON w.item=p.watch_item LEFT JOIN product_names pn ON pn.item=p.watch_item
        LEFT JOIN imported_catalog_names ic ON ic.item=p.watch_item
        ORDER BY name COLLATE NOCASE,p.id''').fetchall()


def update_inventory_product(db, product_id, name, category, actor):
    current = db.execute('''SELECT p.watch_item,w.name FROM inventory_products p
        LEFT JOIN watch w ON w.item=p.watch_item WHERE p.id=?''', (product_id,)).fetchone()
    inventory.update_product(db, product_id, name, category)
    if current and current['watch_item'] and current['name'] != name.strip():
        log_watch_changes(db, current['watch_item'], actor, {'name': current['name']}, {'name': name.strip()})


def norm_preview_view(preview_id, owner, category, token):
    if not re.fullmatch(r'[0-9a-f]{48}', preview_id):
        return '<section><p>Предпросмотр не найден.</p></section>'
    with database() as db:
        preview = db.execute('SELECT * FROM norm_excel_previews WHERE id=? AND owner=? AND category=? AND created>=?',
            (preview_id, hashlib.sha256(owner.encode()).hexdigest(), category, int(time.time()) - 3600)).fetchone()
    if not preview:
        return '<section><p>Предпросмотр истёк или недоступен. Загрузите файл ещё раз.</p></section>'
    baseline, changes = json.loads(preview['baseline']), json.loads(preview['changes'])
    regions = {r['id']: r for r in baseline['regions']}
    lines = []
    def display(value):
        return 'не задан' if value is None or value == 0 else str(value)
    for change in changes:
        old, new = change['old'], change['new']
        details = []
        if old['mode'] != new['mode']:
            details.append(f'Режим: {norm_excel.MODE_LABELS[old["mode"]]} → {norm_excel.MODE_LABELS[new["mode"]]}')
        if old['value'] != new['value']:
            details.append(f'Норматив региона: {display(old["value"])} → {display(new["value"])}')
        for place in regions[change['region_id']]['places']:
            key = str(place['id'])
            if old['locations'][key] != new['locations'][key]:
                details.append(f'{place["name"]}: {display(old["locations"][key])} → {display(new["locations"][key])}')
        lines.append(f'<tr><td>{esc(change["name"])}<span class="sub">ID 1С: {esc(change["article"] or "не указан")}</span></td>'
                     f'<td>{esc(change["region"])}</td><td>{"<br>".join(esc(d) for d in details)}</td></tr>')
    count = len({c['id'] for c in changes})
    buttons = (form('norm_import_apply', f'<input type="hidden" name="preview" value="{esc(preview_id)}">'
                    f'<input type="hidden" name="category" value="{category}"><button>Применить изменения</button>', token=token)
               if changes else '<p>Изменений нет.</p>')
    back = esc(inventory_views.stock_url(category))
    return (f'<section><h2>Проверка нормативов</h2><p>Товаров с изменениями: {count}; регионов: {len(changes)}. '
            'Данные будут проверены ещё раз перед сохранением.</p><div class="table"><table>'
            f'<thead><tr><th>Товар</th><th>Регион</th><th>Изменения</th></tr></thead><tbody>{"".join(lines)}</tbody></table></div>'
            f'{buttons}<p><a href="{back}">Отменить и вернуться</a></p></section>')


def save_source_roles(data):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        sources = db.execute('SELECT * FROM sources ORDER BY name').fetchall()
        revision = data.get('revision', '')
        if not re.fullmatch(r'[0-9a-f]{64}', revision) or not hmac.compare_digest(revision, rows_revision(sources, ('id', 'name', 'role'))):
            raise FormError('Список источников изменился в другом окне. Обновите страницу.')
        for source in sources:
            if source['role'] == 'parser':
                continue
            role = data.get(f'role_{source["id"]}', '')
            if role not in {'unassigned', 'supplier', 'ignored'}:
                raise FormError('Выберите роль каждого источника.')
            if source['role'] == 'competitor' and role == 'ignored':
                continue
            db.execute('UPDATE sources SET role=? WHERE id=?', (role, source['id']))


def save_market_shops(data):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        shops = db.execute('''SELECT m.shop, h.shop IS NOT NULL AS hidden
            FROM (SELECT shop FROM market UNION SELECT shop FROM hidden_market_shops) m
            LEFT JOIN hidden_market_shops h ON h.shop=m.shop ORDER BY m.shop COLLATE NOCASE''').fetchall()
        revision = data.get('revision', '')
        if not re.fullmatch(r'[0-9a-f]{64}', revision) or not hmac.compare_digest(revision, rows_revision(shops, ('shop', 'hidden'))):
            raise FormError('Список магазинов изменился в другом окне. Обновите страницу.')
        for i, shop in enumerate(shops):
            hidden = data.get(f'shop_{i}', '')
            if hidden not in {'0', '1'}:
                raise FormError('Выберите состояние каждого магазина.')
            if hidden == '1':
                db.execute('INSERT OR IGNORE INTO hidden_market_shops VALUES(?)', (shop['shop'],))
            else:
                db.execute('DELETE FROM hidden_market_shops WHERE shop=?', (shop['shop'],))


def stock_structure_save_all(data):
    """Validate the complete directory and commit all edits together."""
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        regions = db.execute('SELECT id,name,active FROM stock_regions ORDER BY id').fetchall()
        locations = db.execute('SELECT id,name,region_id,active,kind FROM stock_locations ORDER BY id').fetchall()
        revision = data.get('revision', '')
        if not re.fullmatch(r'[0-9a-f]{64}', revision) or not hmac.compare_digest(revision, stock_structure_revision(regions, locations)):
            raise FormError('Справочник изменился в другом окне. Обновите страницу и повторите изменения.')
        region_values, location_values = [], []
        active_regions = {r['id'] for r in regions if r['active']}
        for r in regions:
            name = data.get(f'region_name_{r["id"]}', '').strip()
            if not name or len(name) > 250:
                raise FormError('Укажите название каждого региона (до 250 символов).')
            region_values.append((r, name))
        if len({name for _, name in region_values}) != len(region_values):
            raise FormError('Названия регионов не должны повторяться.')
        for loc in locations:
            ident = loc['id']
            name = data.get(f'location_name_{ident}', '').strip()
            region = data.get(f'location_region_{ident}', '')
            kind = data.get(f'location_kind_{ident}', '')
            active = data.get(f'location_active_{ident}', '')
            if not name or len(name) > 250 or not region.isascii() or not region.isdigit() or len(region) > 10:
                raise FormError('Проверьте название и регион каждого места хранения.')
            if (int(region) not in active_regions and int(region) != loc['region_id']) or kind not in {'unknown', 'store', 'warehouse'} or active not in {'0', '1'}:
                raise FormError('Проверьте регион, тип и состояние каждого места хранения.')
            alias = db.execute('SELECT location_id FROM stock_location_aliases WHERE source_name=?', (name,)).fetchone()
            if alias and alias['location_id'] != ident:
                raise FormError('Название места уже связано с другим местом хранения.')
            location_values.append((loc, name, int(region), kind, int(active)))
        if len({item[1] for item in location_values}) != len(location_values):
            raise FormError('Названия мест хранения не должны повторяться.')
        changed = any(r['name'] != name for r, name in region_values)
        changed |= any((loc['name'], loc['region_id'], loc['active']) != (name, region, active)
                       for loc, name, region, kind, active in location_values)
        try:
            for r, name in region_values:
                db.execute('UPDATE stock_regions SET name=? WHERE id=?', (name, r['id']))
            for loc, name, region, kind, active in location_values:
                db.execute('UPDATE stock_locations SET name=?,region_id=?,kind=?,active=? WHERE id=?',
                           (name, region, kind, active, loc['id']))
                db.execute('INSERT OR IGNORE INTO stock_location_aliases VALUES (?,?)', (name, loc['id']))
        except sqlite3.IntegrityError:
            raise FormError('Название уже используется.') from None
        if changed and state(db, 'stock_checked'):
            db.execute("INSERT OR REPLACE INTO state VALUES ('stock_locations_stale',1)")


def stock_structure_change(data, action):
    """Change the location directory without deleting historical measurements."""
    name = data.get("name", "").strip()
    if not name or len(name) > 250:
        raise FormError("Введите название длиной до 250 символов.")
    def number(value):
        if not value.isascii() or not value.isdigit() or len(value) > 10:
            raise FormError("Выберите существующую запись.")
        return int(value)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        changed = False
        try:
            if action == "stock_region_save":
                ident = data.get("id", "")
                if ident:
                    ident = number(ident)
                    row = db.execute("SELECT name FROM stock_regions WHERE id=?", (ident,)).fetchone()
                    if not row:
                        raise FormError("Регион не найден.")
                    changed = row["name"] != name
                    db.execute("UPDATE stock_regions SET name=? WHERE id=?", (name, ident))
                else:
                    db.execute("INSERT INTO stock_regions(name) VALUES(?)", (name,))
                    changed = True
            elif action == "stock_location_save":
                region = number(data.get("region", ""))
                if not db.execute("SELECT 1 FROM stock_regions WHERE id=? AND active=1", (region,)).fetchone():
                    raise FormError("Выберите действующий регион.")
                active = data.get("active")
                if active not in {"0", "1"}:
                    raise FormError("Выберите состояние места хранения.")
                ident = data.get("id", "")
                if ident:
                    ident = number(ident)
                    row = db.execute("SELECT name,region_id,active,kind FROM stock_locations WHERE id=?", (ident,)).fetchone()
                    if not row:
                        raise FormError("Место хранения не найдено.")
                    kind = data.get("kind", row["kind"])
                    if kind not in {"unknown", "store", "warehouse"}:
                        raise FormError("Выберите тип места хранения.")
                    changed = (row["name"], row["region_id"], row["active"]) != (name, region, int(active))
                    db.execute("UPDATE stock_locations SET name=?,region_id=?,active=?,kind=? WHERE id=?",
                               (name, region, int(active), kind, ident))
                else:
                    kind = data.get("kind", "unknown")
                    if kind not in {"unknown", "store", "warehouse"}:
                        raise FormError("Выберите тип места хранения.")
                    ident = db.execute("INSERT INTO stock_locations(name,region_id,active,kind) VALUES(?,?,?,?)",
                                       (name, region, int(active), kind)).lastrowid
                    changed = True
                alias = db.execute("SELECT location_id FROM stock_location_aliases WHERE source_name=?", (name,)).fetchone()
                if alias and alias["location_id"] != ident:
                    raise FormError("Это название уже связано с другим местом хранения.")
                db.execute("INSERT OR IGNORE INTO stock_location_aliases VALUES (?,?)", (name, ident))
            elif action == "stock_location_alias":
                ident = number(data.get("location", ""))
                if not db.execute("SELECT 1 FROM stock_locations WHERE id=?", (ident,)).fetchone():
                    raise FormError("Выберите место хранения.")
                old = db.execute("SELECT location_id FROM stock_location_aliases WHERE source_name=?", (name,)).fetchone()
                if old and old["location_id"] != ident:
                    raise FormError("Название уже связано с другим местом хранения.")
                changed = not old
                db.execute("INSERT OR IGNORE INTO stock_location_aliases VALUES (?,?)", (name, ident))
                db.execute("DELETE FROM stock_unknown_locations WHERE source_name=?", (name,))
            else:
                raise FormError("Неизвестное действие.")
        except sqlite3.IntegrityError:
            raise FormError("Название уже используется.") from None
        if changed and state(db, "stock_checked"):
            db.execute("INSERT OR REPLACE INTO state VALUES ('stock_locations_stale',1)")


def poll_stock_mail():
    host = OPTIONS.get("stock_imap_host", "").strip()
    username = OPTIONS.get("stock_imap_user", "").strip()
    password = OPTIONS.get("stock_imap_password", "")
    sender = OPTIONS.get("stock_mail_sender", "").strip().casefold()
    subjects = [part.strip().casefold() for part in (OPTIONS.get("stock_mail_subject") or "").split(";") if part.strip()]
    review_only = stock_mail_review_only()
    if not all((host, username, password, sender)):
        MAIL_CHECK.update(checked=int(time.time()), status="Не заполнены все параметры почты и правила отбора.", messages=[])
        return
    with database() as db:
        latest = stock_source_time(db)
    scope = hashlib.sha256((host.casefold() + "\0" + username.casefold()).encode()).hexdigest()
    client = None
    messages = []
    observed = []
    candidates = []
    mail_phase = 'подключение'
    try:
        client = imaplib.IMAP4_SSL(host, int(OPTIONS.get("stock_imap_port") or 993),
                                   ssl_context=ssl.create_default_context(), timeout=20)
        mail_phase = 'авторизация'
        client.login(username, password)
        mail_phase = 'открытие папки'
        status, _ = client.select("INBOX", readonly=True)
        if status != "OK":
            raise ValueError("Не удалось открыть входящие письма")
        try:
            validity_data = client.response("UIDVALIDITY")[1]
            validity = validity_data[0].decode('ascii') if validity_data and validity_data[0] else ''
            if not validity.isdigit() or len(validity) > 30:
                validity = ''
        except (AttributeError, TypeError, UnicodeError, IndexError):
            validity = ''
        if not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+", sender):
            raise ValueError('Некорректный адрес отправителя')
        search_terms = ['FROM', '"' + sender + '"']
        if latest:
            since = datetime.fromtimestamp(max(0, latest - 86400), timezone.utc)
            months = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
            search_terms += ['SINCE', f'{since.day:02d}-{months[since.month - 1]}-{since.year}']
        mail_phase = 'поиск писем'
        status, data = client.uid("search", None, ' '.join(search_terms))
        if status != "OK":
            raise ValueError("Не удалось получить список писем")
        uid_list = data[0].split()
        if any(not uid.isdigit() for uid in uid_list):
            raise ValueError('Некорректный UID письма')
        uid_list.sort(key=int)
        scan_key = (scope, validity, latest, sender, int(OPTIONS.get("stock_imap_port") or 993), tuple(subjects), review_only)
        if MAIL_SCAN.get('key') != scan_key:
            MAIL_SCAN.clear()
        cursor = MAIL_SCAN.get('cursor', 0)
        remaining = [uid for uid in uid_list if int(uid) > cursor]
        paged = bool(MAIL_SCAN) or len(remaining) > 200
        if paged and not validity:
            raise FormError('Сервер не сообщил UIDVALIDITY для безопасного просмотра большого ящика')
        batch = remaining[:200] if paged else remaining
        more = paged and len(remaining) > len(batch)
        with database() as db:
            known = ({(r['validity'], r['uid']): dict(r) for r in db.execute(
                'SELECT * FROM stock_mail_events WHERE scope=? AND uid IN (' + ','.join('?' for _ in batch) + ')',
                (scope, *(uid.decode('ascii') for uid in batch)))} if batch else {})
        for uid in reversed(batch):
            status, details = client.uid("fetch", uid, "(INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
            if status != "OK":
                raise ValueError("Не удалось получить заголовок письма")
            record = next((part for part in details if isinstance(part, tuple)), None)
            if not record:
                raise ValueError("Не удалось получить дату письма")
            timestamp = imaplib.Internaldate2tuple(record[0])
            if timestamp is None:
                raise ValueError("Не удалось проверить дату письма")
            received = int(time.mktime(timestamp))
            uid_text = uid.decode('ascii')
            if not uid_text.isdigit():
                raise ValueError('Некорректный UID письма')
            event_validity = validity or ('unknown-' + hashlib.sha256(str(received).encode() + b'\0' + record[1]).hexdigest())
            prior = known.get((event_validity, uid_text))
            header = BytesParser(policy=email_policy).parsebytes(record[1])
            address = parseaddr(str(header.get("From", "")))[1]
            title = str(header.get("Subject", ""))
            if price_mail_matches(address, title):
                continue  # Price reports have their own journal and must never become stock reports.
            matched = address.casefold() == sender and (not subjects or any(part in title.casefold() for part in subjects))
            reason = ("Уже загружено" if prior and prior['imported'] else
                      "Не совпадает отправитель" if address.casefold() != sender else
                      "Не совпадает тема" if not matched else
                      "Дата письма в будущем" if received > int(time.time()) else
                      "Получено не позже загруженного отчёта" if received <= latest else
                      "Ожидает ручной проверки" if review_only else "Подходит по правилам")
            entry = {"received": received, "sender": address[:200], "subject": title[:300],
                     "status": reason, "file": prior['filename'] if prior else "",
                     "scope": scope, "validity": event_validity, "uid": uid_text}
            observed.append(entry)
            if len(messages) < 20:
                messages.append(entry)
            if not matched or (prior and prior['imported']) or received <= latest or received > int(time.time()) or review_only:
                continue
            candidates.append((uid, record, received, entry))
        if paged:
            previous_candidate = MAIL_SCAN.get('candidate')
            if previous_candidate:
                candidates.append(previous_candidate)
            winner = max(candidates, key=lambda item: (item[2], int(item[0]))) if candidates else None
            if more:
                for entry in observed:
                    if entry['status'] == 'Подходит по правилам':
                        entry['status'] = 'Ожидает завершения поиска писем'
                with database() as db:
                    for entry in observed:
                        record_mail_event(db, entry)
                MAIL_SCAN.update(key=scan_key, cursor=int(batch[-1]), candidate=winner)
                MAIL_CHECK.update(checked=int(time.time()), status='Поиск писем продолжается; остатки пока не изменены.', messages=messages)
                return
            for candidate in candidates:
                if candidate is not winner:
                    candidate[3]['status'] = 'Пропущено: найден более новый отчёт'
            with database() as db:
                db.execute("""UPDATE stock_mail_events SET status='Пропущено: найден более новый отчёт',
                    last_status='Пропущено: найден более новый отчёт' WHERE scope=? AND validity=? AND imported=0
                    AND last_status='Ожидает завершения поиска писем'""", (scope, validity))
            candidates = [winner] if winner else []
            if winner and all(entry is not winner[3] for entry in observed):
                observed.append(winner[3])
            MAIL_SCAN.clear()
        imported = None
        # UID order reflects insertion into the mailbox, not necessarily receipt time.
        blocked_newer = False
        for uid, record, received, entry in sorted(candidates, key=lambda item: (item[2], int(item[0])), reverse=True):
            if imported is not None:
                entry["status"] = "Пропущено: есть более новый отчёт"
                continue
            if blocked_newer:
                entry["status"] = "Пропущено: более новый отчёт требует проверки"
                continue
            try:
                mail_phase = 'обработка вложения'
                size_match = re.search(rb"RFC822\.SIZE\s+(\d+)", record[0])
                if not size_match or int(size_match.group(1)) > 12 * 1024 * 1024:
                    raise FormError("Письмо слишком большое")
                status, body = client.uid("fetch", uid, "(BODY.PEEK[])")
                if status != "OK":
                    raise ValueError("Не удалось получить письмо")
                content = next((part[1] for part in body if isinstance(part, tuple)), None)
                if content is None:
                    raise ValueError("Письмо не содержит данных")
                message = BytesParser(policy=email_policy).parsebytes(content)
                attachments = [part for part in message.walk()
                               if (part.get_filename() or "").lower().endswith(".xlsx")]
                if len(attachments) != 1:
                    raise FormError("Нужен один файл XLSX")
                entry["file"] = (attachments[0].get_filename() or "")[:200]
                raw = attachments[0].get_payload(decode=True)
                if not raw or len(raw) > IMPORT_LIMIT:
                    raise FormError("Некорректный размер вложения")
                count = import_stock(raw, received=received, mail_event=entry)
                entry["status"] = f"Импортировано артикулов: {count}" if count is not None else "Получено не позже загруженного отчёта"
                if count is not None:
                    imported = entry
            except FormError as exc:
                entry["status"] = f"Не распознано: {exc}"
                blocked_newer = True
            except Exception:
                entry["status"] = "Ошибка получения или обработки письма"
                raise
        with database() as db:
            for entry in observed:
                record_mail_event(db, entry)
            db.execute('DELETE FROM stock_mail_events WHERE updated<?', (int(time.time()) - 90 * 86400,))
        summary = "Подключение успешно. Проверены письма отправителя за доступный период."
        if blocked_newer:
            summary += " Последний подходящий отчёт не обработан; прежние остатки сохранены."
        if review_only:
            summary += ' Включена ручная проверка: остатки из писем не загружаются автоматически.'
        if imported:
            summary += " " + imported["status"] + "."
        MAIL_CHECK.update(checked=int(time.time()), status=summary, messages=messages)
    except Exception as exc:
        if observed:
            for entry in observed:
                if entry['status'] == 'Подходит по правилам':
                    entry['status'] = 'Не проверено: проверка почты прервана'
            try:
                with database() as db:
                    for entry in observed:
                        record_mail_event(db, entry)
            except sqlite3.Error:
                print('Остатки 1С · не удалось сохранить журнал почты.', flush=True)
        if isinstance(exc, FormError):
            detail = str(exc)
        elif isinstance(exc, imaplib.IMAP4.error):
            detail = f"Ошибка IMAP ({mail_phase}): проверьте доступ к ящику."
        elif isinstance(exc, TimeoutError):
            detail = f"Превышено время ожидания почтового сервера ({mail_phase})."
        elif isinstance(exc, (OSError, ssl.SSLError)):
            detail = f"Ошибка соединения с почтовым сервером ({mail_phase}). Проверьте адрес, порт и SSL/TLS."
        else:
            detail = f"Не удалось проверить почту ({mail_phase}, {type(exc).__name__})."
        MAIL_CHECK.update(checked=int(time.time()), status=detail, messages=messages)
        raise
    finally:
        if client:
            try:
                client.logout()
            except (OSError, imaplib.IMAP4.error):
                pass


def stock_table(row, form):
    cells = []
    region_names = row.get("stock_region_names", ["Минск", "Гомель", "Могилёв"])
    region_values = ([(r['name'], r['stock'], r['norm'], r['deviation']) for r in row['stock_summary_regions']]
                     if 'stock_summary_regions' in row else
                     [(label, stock, norm, stock - norm if stock is not None and norm is not None else None)
                      for label, stock, norm in zip(region_names, row['stock_regions'], row['stock_norms'])])
    for label, amount_stock, norm, diff in region_values:
        cells.append(f'<tr><th scope="row">{esc(label)}</th>'
                     f'<td>{esc(amount_stock if amount_stock is not None else "—")}</td>'
                     f'<td>{esc(norm if norm is not None else "—")}</td>'
                     f'<td>{f"{diff:+d}" if diff is not None else "—"}</td></tr>')
    match_url = ('?' + urllib.parse.urlencode({'match_item': row['inventory_product_id']})) if row.get('inventory_product_id') else '?manage_inventory=1&inventory_filter=unmatched'
    binding = (form("stock_unbind", f'<input type="hidden" name="item" value="{esc(row["item"])}">'
                    '<button class="quiet">Снять сопоставление</button>') if row["stock_article"] else
               f'<p><a href="{esc(match_url)}">Сопоставить ID 1С</a></p>')
    stamp = (datetime.fromtimestamp(row["stock_checked"] + 3 * 3600, timezone.utc).strftime("%d.%m.%Y %H:%M")
             if row["stock_checked"] else "файл ещё не загружен")
    if row.get("stock_stale"):
        stamp += " · данные неактуальны, загрузите полный отчёт заново"
    article = f'Артикул 1С · {esc(row["stock_article"])}' if row["stock_article"] else "Артикул 1С не сопоставлен"
    all_norms = (f'<p><a href="{esc("?" + urllib.parse.urlencode({"item": row["item"], "norm_edit": "1"}) + "#inventory-norms")}">'
                 'Нормативы по всем регионам и местам хранения</a></p>' if row.get('inventory_product_id') else '')
    return (f'<h3>Остатки и нормативы</h3><p class="sub">Загрузка 1С · {stamp}</p>'
            f'<p class="sub">{article}. Незаполненный норматив не участвует в общем отклонении.</p>'
            '<div class="table"><table><thead><tr><th>Город</th><th>Остаток</th>'
            '<th>Норматив</th><th>Отклонение</th></tr></thead>'
            f'<tbody>{"".join(cells)}</tbody></table></div>{all_norms}{binding}')


def model_chooser(selected, models, term, checked, form):
    item = esc(selected["item"])
    hidden = f'<input type="hidden" name="item" value="{item}">'
    current = selected["market_title"]
    if current:
        method = "Ручная привязка" if selected["manual_market_title"] else "Автоматическое совпадение"
        current_text = f"{method} · {current}"
    else:
        current_text = "Нет модели в CSV" if selected["market_marked_missing"] else "Модель не привязана"
    search = (f'<form method="get" class="search">{hidden}<input type="hidden" name="choose" value="1">'
              f'<label>Поиск по названию или коду<input name="model_q" value="{esc(term)}" maxlength="120"></label>'
              '<button>Найти модели</button></form>')
    key = model_key(term)
    choices = [row for row in models if key in model_key(row["title"])]
    if choices:
        options = []
        for row in choices:
            title = esc(row["title"])
            price = amount(row["price"]) if row["price"] is not None else "Цена не указана"
            options.append(f'<label class="model-option"><input type="radio" name="market_title" '
                           f'value="{title}" required><span>{title}</span><span>{price}</span></label>')
        binding = form("model_bind", hidden + f'<input type="hidden" name="model_q" value="{esc(term)}">'
                       f'<div class="model-options">{"".join(options)}</div>'
                       '<button>Привязать</button>')
    elif not checked:
        binding = '<p>CSV ещё не загружен. Проверьте источник и нажмите «Обновить цены».</p>'
    elif not models:
        binding = '<p>В загруженном CSV нет моделей.</p>'
    else:
        binding = '<p>По запросу ничего не найдено.</p>'
    status = ""
    if selected["manual_market_title"] or selected["market_marked_missing"]:
        status = form("model_clear", hidden + '<button class="quiet">Вернуть автоматический выбор</button>')
    missing = ""
    if checked and not current and not selected["market_marked_missing"]:
        missing = form("model_missing", hidden + '<button class="quiet">Отметить отсутствие в CSV</button>')
    return (f'<section id="market-model"><h2>Выбор модели · {esc(selected["name"])}</h2>'
            f'<p>ID {item} · {esc(current_text)}</p>{search}{binding}'
            f'<div class="model-actions">{status}{missing}</div><p><a href="?">Вернуться к списку</a></p></section>')


WATCH_STOCK = {"": "Любое", "available": "В наличии", "unconfirmed": "Остаток не подтверждён",
               "no_price": "Нет закупочной цены", "stale": "Цена неактуальна", "unmatched_1c": "Нет сопоставления"}
WATCH_MARKET = {"": "Любая", "priced": "Есть цена", "no_market": "Нет цены",
                "unlinked": "Модель не сопоставлена"}
WATCH_SIGNALS = {"": "Любой", "signal": "Есть сигнал", "none": "Без сигнала"}
WATCH_ORDERS = {
    "signal": "Сначала с сигналом", "cost": "Закупка по возрастанию",
    "gap": "Разница с конкурентом, BYN", "gap_percent": "Разница с конкурентом, %",
    "near_low": "Ближе к минимуму за 90 дней",
}

WATCH_FILTER_KEYS = ('watch_q', 'order', 'brand', 'category', 'stock', 'market_filter',
                     'signal_filter', 'name_filter', 'link_filter', 'supplier', 'price_from', 'price_to')


def watch_row_id(item):
    return 'watch-row-' + hashlib.sha256(item.encode('utf-8')).hexdigest()[:20]


def watch_revision(item, name, target, target_type, note):
    raw = json.dumps([item, name, target, target_type, note or ''], ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(raw.encode()).hexdigest()


def note_revision(note):
    return hashlib.sha256((note or '').encode()).hexdigest()


def watch_return_url(raw, item):
    """Rebuild an internal-only link from recognised filters, never redirect to a supplied URL."""
    try:
        if len(raw) > 5000:
            raise ValueError()
        pairs = urllib.parse.parse_qsl(raw, keep_blank_values=True, max_num_fields=30)
    except ValueError:
        pairs = []
    safe = {key: value[:120] for key, value in pairs if key in WATCH_FILTER_KEYS}
    query = urllib.parse.urlencode(safe)
    return ('?' + query if query else '?') + '#' + watch_row_id(item)


def watch_view(rows, query):
    keys = {"watch_q": "", "order": "signal", "brand": "", "category": "",
            "stock": "", "market_filter": "", "signal_filter": "", "name_filter": "", "link_filter": "", "supplier": "", "price_from": "", "price_to": ""}
    filters = {key: query.get(key, [value])[0].strip()[:120] for key, value in keys.items()}
    legacy = query.get("filter", [""])[0]
    if legacy in WATCH_STOCK and not filters["stock"]:
        filters["stock"] = legacy
    if legacy == "no_market" and not filters["market_filter"]:
        filters["market_filter"] = legacy
    if legacy == "signal" and not filters["signal_filter"]:
        filters["signal_filter"] = legacy
    for key, choices in (("stock", WATCH_STOCK), ("market_filter", WATCH_MARKET), ("signal_filter", WATCH_SIGNALS)):
        if filters[key] not in choices:
            filters[key] = ""
    if filters['name_filter'] not in ('', 'different'):
        filters['name_filter'] = ''
    if filters['link_filter'] not in ('', 'linked', 'unlinked'):
        filters['link_filter'] = ''
    if filters["order"] not in WATCH_ORDERS:
        filters["order"] = "signal"
    term = filters["watch_q"].casefold()
    model_term = model_key(term)
    price_from, price_to = (money(filters[key]) for key in ("price_from", "price_to"))
    visible = []
    for row in rows:
        if filters['link_filter'] and (filters['link_filter'] == 'unlinked') != bool(row.get('local_product')):
            continue
        if filters['supplier'] and filters['supplier'] not in row.get('buy_suppliers', []):
            continue
        if filters['name_filter'] == 'different' and not different_name(row['name'], row.get('catalog_name')):
            continue
        if filters["signal_filter"] and bool(decision(row)[1]) != (filters["signal_filter"] == "signal"):
            continue
        stock = filters["stock"]
        if stock in {'available', 'unconfirmed'} and not row.get('price_fresh', True):
            continue
        if stock == 'stale' and (row.get('price_fresh', True) or (row['buy'] is None and row['unavailable_buy'] is None)):
            continue
        if stock == "available" and (row["buy"] is None or row.get('local_product')):
            continue
        if stock == "unconfirmed" and (row["buy"] is not None or row["unavailable_buy"] is None):
            continue
        if stock == "no_price" and (row["buy"] is not None or row["unavailable_buy"] is not None):
            continue
        if stock == "unmatched_1c" and (not row["stock_checked"] or row["stock_article"]):
            continue
        market = filters["market_filter"]
        if market == "no_market" and row["market"] is not None:
            continue
        if market == "priced" and row["market"] is None:
            continue
        if market == "unlinked" and row["market_title"]:
            continue
        price = row["buy"] if row["buy"] is not None else row["unavailable_buy"]
        if price_from is not None and (price is None or price < price_from):
            continue
        if price_to is not None and (price is None or price > price_to):
            continue
        if any(filters[key] and row[key] != filters[key] for key in ("brand", "category")):
            continue
        if (term and term not in row["item"].casefold() and term not in row["name"].casefold()
                and term not in (row.get('stock_article') or '').casefold()
                and (not model_term or model_term not in model_key(row["name"]))):
            continue
        visible.append(row)

    def ranking(row):
        buy, market, low = row["buy"], row["market"], row["low_90"]
        match filters["order"]:
            case "cost":
                return buy if buy is not None else float("inf")
            case "gap" | "gap_percent":
                if buy is None or not market:
                    return float("inf")
                return (buy - market) / market if filters["order"] == "gap_percent" else buy - market
            case "near_low":
                return abs(buy - low) / low if buy is not None and low else float("inf")
            case _:
                return decision(row)[1] or 4

    return sorted(visible, key=lambda row: (ranking(row), row["name"].casefold(), row["item"])), filters


def watch_workbook(rows):
    headers = ("ID", "Товар", "Бренд", "Категория", "Закупка", "Поставщик",
               "Наличие", "Мин. за 90 дней", "Конкуренты", "Магазины",
               "Разница с конкурентом", "Цель", "Сигнал", "Комментарий",
               "Остаток", "Норматив", "Отклонение")

    def price(value):
        return None if value is None else Decimal(value) / 100

    def values(row):
        buy = row["buy"] if row["buy"] is not None else row["unavailable_buy"]
        stock = ("Ручная цена" if row.get('manual_purchase') else
                 "Цена неактуальна" if not row.get('price_fresh', True) and buy is not None else
                 "В наличии" if row["buy"] is not None else
                 "Остаток не подтверждён" if buy is not None else "Нет закупочной цены")
        return ('' if row.get('local_product') else row["item"], row["name"], row["brand"], row["category"], price(buy),
                row["buy_supplier"], stock, price(row["low_90"]), price(row["market"]),
                ", ".join(row["market_shops"]), competitor_gap(row), target_label(row),
                decision(row)[0], row["note"], row["stock_total"], row["stock_norm_total"],
                row["stock_deviation"])

    sheet = ET.Element("worksheet", xmlns=XLSX_NS[1:-1])
    columns = ET.SubElement(sheet, "cols")
    for index, width in enumerate((16, 36, 20, 24, 14, 24, 27, 16, 15, 26, 32, 24, 38, 40, 14, 14, 16), 1):
        ET.SubElement(columns, "col", min=str(index), max=str(index), width=str(width), customWidth="1")
    data = ET.SubElement(sheet, "sheetData")
    for index, record in enumerate([headers, *(values(row) for row in rows)], 1):
        line = ET.SubElement(data, "row", r=str(index))
        for column, value in zip("ABCDEFGHIJKLMNOPQ", record):
            if value is None:
                continue
            cell = ET.SubElement(line, "c", r=f"{column}{index}")
            if isinstance(value, (Decimal, int)):
                ET.SubElement(cell, "v").text = str(value)
            else:
                cell.set("t", "inlineStr")
                string = ET.SubElement(cell, "is")
                node = ET.SubElement(string, "t", {"xml:space": "preserve"})
                node.text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", str(value))

    office_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package_rel = "http://schemas.openxmlformats.org/package/2006/relationships"
    workbook = io.BytesIO()
    with ZipFile(workbook, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '</Types>')
        archive.writestr("_rels/.rels",
            f'<Relationships xmlns="{package_rel}"><Relationship Id="rId1" '
            f'Type="{office_rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        archive.writestr("xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{package_rel}"><Relationship Id="rId1" '
            f'Type="{office_rel}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        archive.writestr("xl/workbook.xml", f'<workbook xmlns="{XLSX_NS[1:-1]}" xmlns:r="{office_rel}">'
                         '<sheets><sheet name="Список наблюдения" sheetId="1" r:id="rId1"/></sheets></workbook>')
        archive.writestr("xl/worksheets/sheet1.xml", ET.tostring(sheet, encoding="utf-8"))
    return workbook.getvalue()


def watch_controls(rows, filters):
    def select(key, caption, choices):
        options = "".join(f'<option value="{esc(value)}" {"selected" if value == filters[key] else ""}>'
                          f'{esc(label)}</option>' for value, label in choices)
        return f'<label>{caption}<select name="{key}">{options}</select></label>'

    catalog = []
    for key, caption in (("brand", "Бренд"), ("category", "Категория")):
        values = sorted({row[key] for row in rows if row[key]} | ({filters[key]} if filters[key] else set()),
                        key=str.casefold)
        if values:
            catalog.append(select(key, caption, [("", "Все")] + [(value, value) for value in values]))
    suppliers = sorted({name for row in rows for name in row.get('buy_suppliers', [])}
                       | ({filters['supplier']} if filters['supplier'] else set()), key=str.casefold)
    supplier_filter = select('supplier', 'Поставщик (мин. цена)', [('', 'Все')] + [(name, name) for name in suppliers])
    extra = [
        f'<label>Закупка от<input name="price_from" type="number" step="0.01" min="0" value="{esc(filters["price_from"])}"></label>',
        f'<label>Закупка до<input name="price_to" type="number" step="0.01" min="0" value="{esc(filters["price_to"])}"></label>',
        select("order", "Сортировка", WATCH_ORDERS.items()),
        select('name_filter', 'Название ShopManager', [('', 'Любое'), ('different', 'Есть расхождение')]),
        select('link_filter', 'Связь с ShopManager', [('', 'Все'), ('linked', 'Связаны'), ('unlinked', 'Не связаны')]),
    ]
    opened = " open" if filters["price_from"] or filters["price_to"] or filters["order"] != "signal" or filters['name_filter'] or filters['link_filter'] else ""
    export_url = esc("?" + urllib.parse.urlencode({**filters, "export": "xlsx"}))
    return (f'<form id="watch-filters" method="get" action="?#watchlist">'
            f'<div class="watch-sticky"><div class="watch-search"><label>Поиск в списке<input name="watch_q" maxlength="120" '
            f'value="{esc(filters["watch_q"])}" placeholder="Название или ID"></label>'
            f'<details id="watch-mobile-filters" class="watch-mobile-filters" open><summary>Фильтры<span id="watch-filter-count"></span></summary>'
            f'<div class="fields watch-bar">{"".join(catalog)}{supplier_filter}{select("stock", "Наличие", WATCH_STOCK.items())}'
            f'{select("market_filter", "Цена конкурента", WATCH_MARKET.items())}'
            f'{select("signal_filter", "Сигнал", WATCH_SIGNALS.items())}</div>'
            f'<details class="watch-extra"{opened}><summary>Диапазон цен и сортировка</summary>'
             f'<div class="fields">{"".join(extra)}</div><p class="sub">Для сравнения используются доступные названия из каталога или последней загруженной выгрузки избранного ShopManager. Если название отсутствует, расхождение не определяется.</p></details></details></div>'
            '<div class="fields watch-submit"><button>Применить</button><a id="watch-reset" href="?#watchlist">Сбросить</a>'
            f'<a id="watch-export" href="{export_url}">Скачать Excel</a></div>'
            '<span id="watch-filter-status" class="sub" role="status" aria-live="polite"></span></div></form>')


def watch_metrics(row):
    reason, signal = decision(row)
    fresh = row.get('price_fresh', True)
    buy = amount(row["buy"]) + (purchase_trend(row["buy"], row["previous_buy"]) if fresh else '')
    if row["buy"] is None and row["unavailable_buy"] is not None:
        buy = amount(row["unavailable_buy"]) + '<span class="sub">Остаток не подтверждён</span>'
    elif row["buy"] is None:
        buy = '<span class="sub">Нет закупочной цены</span>'
    suppliers = row.get('buy_suppliers') or ([row['buy_supplier']] if row['buy_supplier'] else [])
    if row.get('manual_purchase'):
        stamp = datetime.fromtimestamp(row['manual_purchase']['updated'], stock_delivery.MINSK).strftime('%d.%m.%Y')
        buy += f'<span class="sub">Вручную · {stamp}</span>'
    if suppliers:
        buy += f'<span class="sub">{esc(", ".join(suppliers))}</span>'
    if not fresh and (row['buy'] is not None or row['unavailable_buy'] is not None):
        checked = row.get('price_checked')
        stamp = datetime.fromtimestamp(checked, stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M') if checked else 'неизвестно'
        buy += f'<span class="sub">Цена неактуальна · последняя проверка {stamp}</span>'
    low = amount(row["low_90"])
    if row["low_90"] is not None:
        context = f'{low_price_date(row)} · {row["low_supplier"]}'
        if fresh and row["buy"] == row["low_90"]:
            context = f'Сейчас на минимуме · {context}'
        elif fresh and row["buy"] is not None:
            context += f' · сейчас +{amount(row["buy"] - row["low_90"])}'
        low += f'<span class="sub">{esc(context)}</span>'
    if row["market"] is not None:
        shops = esc(", ".join(row["market_shops"]))
        market = f'{amount(row["market"])}<span class="sub market-shops">{shops}</span>'
        gap = competitor_gap(row)
        if gap:
            market += f'<span class="sub">{esc(gap)}</span>'
    elif row["market_title"]:
        market = '<span class="sub">Нет актуальной цены</span>'
    elif row["market_marked_missing"]:
        market = '<span class="sub">Нет модели в CSV</span>'
    else:
        market = '<span class="sub">Модель не привязана</span>'
    status = f'<span class="signal signal-{signal}">{esc(reason)}</span>' if signal else "—"
    return buy, low, market, esc(target_label(row)), status


def product_summary(row):
    labels = ("Закупка", "Мин. за 90 дней", "Конкуренты", "Цель", "Сигнал", "Комментарий")
    note = esc(row["note"] or "—")
    metrics = zip(labels, (*watch_metrics(row), note))
    return ('<dl class="product-summary">' + "".join(
        f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in metrics
    ) + '</dl>')


def certificate_view(db, product_id, name, article, snapshot, current, render_form, query=None):
    query = query or {}
    lookup = query.get('cert_find', [''])[0].strip()[:1024]
    return_filters = query.get('return', [''])[0][:2000]
    links = db.execute('SELECT url,number,confirmed,document_id,migration_state FROM inventory_certificates WHERE product_id=? ORDER BY confirmed DESC',
                       (product_id,)).fetchall()
    linked = {r['url'] for r in links}
    linked_ids = {r['document_id'] for r in links if r['document_id']}
    docs = snapshot['documents'] if snapshot else {}
    labels = {'active': 'Действует', 'inactive': 'Не действует', 'unknown': 'Статус требует проверки'}
    lines = []
    for link in links:
        doc = docs.get(link['url'])
        status = certificates_v2.status_info(doc, OPTIONS)[0] if doc and current else 'unknown'
        number = (doc.get('number') if doc else '') or link['number'] or 'Документ'
        fields = (f'<input type="hidden" name="product_id" value="{product_id}">'
                  f'<input type="hidden" name="url" value="{esc(link["url"])}">'
                  f'<input type="hidden" name="return" value="{esc(return_filters)}">'
                  '<button class="quiet">Снять подтверждение</button>')
        source_url = doc['url'] if doc else link['url']
        source = (f'<a href="{esc(source_url)}" target="_blank" rel="noopener noreferrer">'
                  f'{esc(number)}</a>') if certificates.safe_url(source_url) else esc(number)
        checks = ''
        if doc:
            state, detail_warning, list_warning, observed_warning = certificates_v2.status_info(doc, OPTIONS)
            def stamp(value):
                try:
                    return datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M') if isinstance(value, str) and value else 'неизвестна'
                except (ValueError, TypeError):
                    return 'неизвестна'
            source_label = {'active':'Действует', 'inactive':'Не действует', 'unknown':'Неизвестен'}.get(doc.get('status'), 'Неизвестен (' + str(doc.get('status')) + ')')
            checks = (f'<span class="sub">Последний известный статус: {esc(source_label)} · '
                      f'проверен: {esc(stamp(doc.get("observed_at")))} · карточка: {esc(stamp(doc.get("checked_at")))}'
                      f'{" · " + esc(detail_warning) if detail_warning else ""} · '
                      f'список: {esc(stamp(doc.get("listing_seen_at")))}'
                      f'{" · " + esc(list_warning) if list_warning else ""} · '
                      f'общая дата окончания: {esc(doc.get("valid_to") or "неизвестна")}</span>')
            end_date = doc.get('raw', {}).get('status', {}).get('end_date')
            end_label = (end_date.get('value') if isinstance(end_date, dict) and end_date.get('state') == 'known' else None)
            end_observed = end_date.get('observed_at') if isinstance(end_date, dict) else None
            end_source = end_date.get('source') if isinstance(end_date, dict) else None
            end_reasons = end_date.get('reasons', []) if isinstance(end_date, dict) else []
            end_reasons = [str(reason) for reason in end_reasons] if isinstance(end_reasons, list) else []
            checks += (f'<span class="sub">Окончание статуса: {esc(end_label or "неизвестно")}'
                       f' · источник: {esc(end_source or "неизвестен")} · проверено: {esc(stamp(end_observed))}'
                       f'{" · " + esc(", ".join(end_reasons)) if end_reasons else ""}</span>')
            reasons = list(dict.fromkeys(doc['raw']['status']['reasons'] + doc['raw']['record']['reasons'] + doc['raw']['model_recognition']['reasons']))
            if reasons:
                checks += f'<span class="sub">Причины ограничений: {esc(", ".join(reasons))}</span>'
            if doc.get('presence') == 'not_seen_in_complete_scan':
                checks += '<span class="sub">Документ не найден при последнем полном обходе; это не означает отмену.</span>'
        elif link['migration_state'] != 'linked':
            checks = '<span class="sub">Связь требует ручной проверки: документ не сопоставлен однозначно.</span>'
        else:
            checks = '<span class="sub">Документ отсутствует в текущем снимке; это не означает отмену.</span>'
        lines.append(f'<li>{source} · {labels[status]} {checks} {render_form("certificate_unlink", fields)}</li>')
    found = [(record, pattern) for record, pattern in certificates_v2.candidates(db, name, article)
             if record['url'] not in linked and record['document_id'] not in linked_ids] if snapshot else []
    unresolved = [link for link in links if not link['document_id']]
    found_ids = {record['document_id'] for record, _ in found}
    if snapshot and unresolved:
        for record, reason in certificates_v2.alias_candidates(db, [link['url'] for link in unresolved]):
            if record['document_id'] not in found_ids and record['document_id'] not in linked_ids:
                found.append((record, reason))
                found_ids.add(record['document_id'])
    if snapshot and lookup:
        for record, reason in certificates_v2.find_document(db, lookup):
            if record['document_id'] not in found_ids and record['document_id'] not in linked_ids:
                found.append((record, reason))
                found_ids.add(record['document_id'])
    suggestions = []
    for record, pattern in found[:50]:
        fields = (f'<input type="hidden" name="product_id" value="{product_id}">'
                  f'<input type="hidden" name="url" value="{esc(record["url"])}">'
                  f'<input type="hidden" name="lookup" value="{esc(lookup)}">'
                  f'<input type="hidden" name="return" value="{esc(return_filters)}">'
                  '<button>Подтвердить связь</button>')
        status = certificates_v2.status_info(record, OPTIONS)[0] if current else 'unknown'
        evidence = str(record.get('evidence') or '')[:500]
        scope = {'series':'Серийное производство', 'batch':'Партия', 'unit':'Единичное изделие',
                 'unknown':'Требуется уточнение'}.get(record.get('type'), 'Не определена')
        suggestion = (f'<li><a href="{esc(record["url"])}" target="_blank" rel="noopener noreferrer">'
                      f'{esc(record.get("number") or "Документ")}</a> · {labels[status]} · '
                      f'Модель: {esc(pattern)}'
                      f'<span class="sub">Бренд: {esc(record.get("brand") or "не указан")} · '
                      f'Изготовитель: {esc(record.get("manufacturer") or "не указан")} · '
                      f'Область: {esc(scope)}</span>'
                      f'<span class="sub">{esc(evidence)}</span>')
        if record.get('preliminary'):
            suggestion += '<span class="sub">Предварительные сведения: проверьте документ.</span>'
        if record.get('association') != 'established_from_source':
            suggestion += '<span class="sub">Связь модели с брендом и изготовителем требует проверки.</span>'
        if snapshot and snapshot.get('integrity_ok'):
            suggestion += render_form('certificate_confirm', fields)
            if unresolved:
                options = ''.join(f'<option value="{esc(link["url"])}">{esc(link["number"] or link["url"])}</option>' for link in unresolved)
                resolve_fields = (f'<input type="hidden" name="product_id" value="{product_id}">'
                    f'<input type="hidden" name="document_id" value="{esc(record["document_id"])}">'
                    f'<input type="hidden" name="lookup" value="{esc(lookup)}">'
                    f'<input type="hidden" name="return" value="{esc(return_filters)}">'
                    f'<label>Прежнее подтверждение<select name="old_url">{options}</select></label>'
                    '<button>Сопоставить прежнее подтверждение</button>')
                suggestion += render_form('certificate_resolve', resolve_fields)
        suggestions.append(suggestion + '</li>')
    warnings = list(snapshot.get('notices', [])) if snapshot else ['Данные реестра v2 ещё не импортированы.']
    if CERT_IMPORT['message']:
        warnings.append(CERT_IMPORT['message'])
    warning = ('<details><summary>Состояние данных реестра</summary><ul>'
               + ''.join(f'<li>{esc(text)}</li>' for text in warnings) + '</ul></details>') if warnings else ''
    extra = '<p class="sub">Показаны первые 50 вариантов.</p>' if len(found) > 50 else ''
    empty = ('<li>Совпадений не найдено в доступных данных.</li>' if snapshot and snapshot.get('index_available')
             else '<li>Проверенный индекс для поиска пока недоступен.</li>')
    unclear_count, unclear = certificates_v2.unclear_mentions(db) if snapshot else (0, [])
    unclear_items = ''.join(f'<li><a href="{esc(record["url"])}" target="_blank" rel="noopener noreferrer">'
                            f'{esc(record.get("number") or "Документ")}</a> · {esc(raw)}</li>'
                            for raw, record in unclear)
    unclear_view = (f'<details><summary>Неясные обозначения реестра · {unclear_count}</summary>'
                    '<p class="sub">Эти обозначения не сопоставляются автоматически; проверьте документ вручную. '
                    'Показаны первые 20 записей реестра, они могут относиться к другим товарам.</p>'
                    f'<ul>{unclear_items}</ul></details>') if unclear_count else ''
    watch = db.execute('SELECT watch_item FROM inventory_products WHERE id=?', (product_id,)).fetchone()
    context = (f'<input type="hidden" name="item" value="{esc(watch["watch_item"])}">' if watch and watch['watch_item']
               else f'<input type="hidden" name="stock_view" value="appliances"><input type="hidden" name="stock_item" value="{product_id}">')
    if return_filters:
        context += f'<input type="hidden" name="return" value="{esc(return_filters)}">'
    search_form = (f'<form method="get" class="fields" action="#certificates">{context}'
                   f'<label>Найти документ по номеру, ID или ссылке<input name="cert_find" value="{esc(lookup)}" maxlength="1024"></label>'
                   '<button>Найти</button></form>')
    return ('<section id="certificates"><h3>Сертификаты и декларации</h3>' + warning
            + '<p class="sub">Связь подтверждается вручную. Проверьте модель, изготовителя и область действия документа.</p>'
            + f'<ul>{"".join(lines) or "<li>Подтверждённых документов нет.</li>"}</ul>'
            + f'<details{" open" if lookup else ""}><summary>Возможные совпадения · {len(found)}</summary>'
            + f'<ul>{"".join(suggestions) or empty}</ul>{extra}{search_form}</details>{unclear_view}</section>')


def certificate_seal(links, snapshot, current, detail):
    if not links:
        return ''
    states = [certificates_v2.status_info(snapshot['documents'][r['url']], OPTIONS)[0]
              if snapshot and current and r['url'] in snapshot['documents'] else 'unknown' for r in links]
    text = ('Есть подтверждённый действующий документ' if 'active' in states else
            'Подтверждённый документ: статус требует проверки' if 'unknown' in states else
            'Подтверждённый документ не действует')
    color = '#147053' if 'active' in states else '#a36a00' if 'unknown' in states else '#a83232'
    icon = (f'<svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" '
            f'fill="none" stroke="{color}" stroke-width="2"><circle cx="12" cy="10" r="7"/>'
            '<path d="M8 16 7 22l5-3 5 3-1-6M9 10l2 2 4-4"/></svg>')
    return f' <a href="{esc(detail)}#certificates" title="{esc(text)}" aria-label="{esc(text)}">{icon}</a>'


def change_certificate(db, product, url, action, actor, snapshot, current, lookup=''):
    if not product.isascii() or not product.isdigit() or len(product) > 10 or len(url.encode('utf-8')) > certificates_v2.LINE_LIMIT:
        raise FormError('Проверьте товар и документ.')
    product_row = db.execute('''SELECT p.id,p.category,p.watch_item,
        coalesce(nullif(nullif(w.name,'ID ' || w.item),''),pn.name,ic.name,p.name) AS name,l.article FROM inventory_products p
        LEFT JOIN watch w ON w.item=p.watch_item LEFT JOIN inventory_links l ON l.product_id=p.id
        LEFT JOIN product_names pn ON pn.item=p.watch_item
        LEFT JOIN imported_catalog_names ic ON ic.item=p.watch_item
        LEFT JOIN inventory_archived a ON a.product_id=p.id
        WHERE p.id=? AND a.product_id IS NULL''', (int(product),)).fetchone()
    if not product_row or product_row['category'] != 'appliances':
        raise FormError('Подтверждать документы можно только для действующей карточки бытовой техники.')
    old = db.execute('SELECT number FROM inventory_certificates WHERE product_id=? AND url=?',
                     (int(product), url)).fetchone()
    if action == 'certificate_confirm':
        if not snapshot or not snapshot.get('integrity_ok', current):
            raise FormError('Актуальная выгрузка реестра недоступна. Повторите после её обновления.')
        if old:
            raise FormError('Связь с этой ссылкой уже есть. Для прежнего подтверждения выберите его сопоставление.')
        hits = certificates_v2.candidates(db, product_row['name'], product_row['article']) + certificates_v2.find_document(db, lookup)
        record = next((record for record, _ in hits if record['url'] == url), None)
        if not record or not certificates.safe_url(url):
            raise FormError('Совпадение изменилось. Обновите карточку и проверьте документ.')
        number = record.get('number') or ''
        if db.execute('SELECT 1 FROM inventory_certificates WHERE product_id=? AND document_id=?', (int(product), record['document_id'])).fetchone():
            raise FormError('Связь с этим документом уже подтверждена.')
        db.execute('''INSERT OR IGNORE INTO inventory_certificates(product_id,url,number,confirmed,actor,document_id,migration_state)
                   VALUES(?,?,?,?,?,?,?)''', (int(product), url, number, int(time.time()), actor, record['document_id'], 'linked'))
        if not old:
            log_watch_changes(db, 'inventory:' + product, actor, {'Сертификат': ''}, {'Сертификат': number or url})
    else:
        if old:
            db.execute('DELETE FROM inventory_certificates WHERE product_id=? AND url=?', (int(product), url))
            log_watch_changes(db, 'inventory:' + product, actor, {'Сертификат': old['number'] or url}, {'Сертификат': ''})
    return product_row['watch_item']


def resolve_certificate(db, product, old_url, document_id, actor, snapshot, current, lookup=''):
    if not product.isascii() or not product.isdigit() or len(product) > 10 or len(old_url.encode('utf-8')) > certificates_v2.LINE_LIMIT:
        raise FormError('Проверьте товар и прежнюю связь.')
    if not snapshot or not snapshot.get('integrity_ok', current):
        raise FormError('Актуальная выгрузка реестра недоступна.')
    row = db.execute('''SELECT coalesce(nullif(nullif(w.name,'ID ' || w.item),''),pn.name,ic.name,p.name) AS name,p.watch_item,l.article FROM inventory_products p
        LEFT JOIN watch w ON w.item=p.watch_item LEFT JOIN product_names pn ON pn.item=p.watch_item
        LEFT JOIN imported_catalog_names ic ON ic.item=p.watch_item
        LEFT JOIN inventory_links l ON l.product_id=p.id LEFT JOIN inventory_archived a ON a.product_id=p.id
        WHERE p.id=? AND p.category='appliances' AND a.product_id IS NULL''', (int(product),)).fetchone()
    link = db.execute('SELECT document_id FROM inventory_certificates WHERE product_id=? AND url=?', (int(product), old_url)).fetchone()
    if not row or not link or link['document_id']:
        raise FormError('Прежняя связь изменилась. Обновите карточку.')
    options = certificates_v2.candidates(db, row['name'], row['article']) + certificates_v2.alias_candidates(db, [old_url]) + certificates_v2.find_document(db, lookup)
    if not any(record['document_id'] == document_id for record, _ in options):
        raise FormError('Документ больше не найден среди вариантов. Обновите карточку.')
    db.execute("UPDATE inventory_certificates SET document_id=?,migration_state='linked' WHERE product_id=? AND url=?",
               (document_id, int(product), old_url))
    log_watch_changes(db, 'inventory:' + product, actor, {'Сопоставление сертификата': old_url}, {'Сопоставление сертификата': document_id})
    return row['watch_item']


def watch_link_view(db, product_id, product_name, query, render_form):
    term = query.get('watch_match_q', [''])[0].strip()[:120]
    choice = query.get('watch_choice', [''])[0].strip()
    base = {'stock_view': 'appliances', 'stock_item': str(product_id)}
    search_form = (f'<form method="get" class="fields"><input type="hidden" name="stock_view" value="appliances">'
                   f'<input type="hidden" name="stock_item" value="{product_id}">'
                   f'<label>Название, модель или ID ShopManager<input name="watch_match_q" value="{esc(term)}" maxlength="120"></label>'
                   '<button>Найти</button></form>')
    candidates = []
    if term:
        rows = db.execute('''SELECT item,name FROM (
            SELECT w.item,coalesce(nullif(w.name,''),p.name,'') AS name FROM watch w
              LEFT JOIN product_names p ON p.item=w.item
            UNION ALL SELECT item,name FROM product_names
            UNION ALL SELECT item,name FROM imported_catalog_names)
            WHERE instr(casefold_text(item),?)>0 OR instr(casefold_text(name),?)>0
            ORDER BY item LIMIT 80''', (term.casefold(), term.casefold())).fetchall()
        seen = set()
        for row in rows:
            ident = row['item']
            if ident in seen or not ident.isascii() or not ident.isdigit() or len(ident) > 120:
                continue
            seen.add(ident)
            url = '?' + urllib.parse.urlencode({**base, 'watch_match_q': term, 'watch_choice': ident}) + '#watch-link'
            candidates.append(f'<li>{esc(row["name"] or "Название не найдено")} · ID {esc(ident)} '
                              f'<a href="{esc(url)}">Проверить сопоставление</a></li>')
            if len(candidates) == 20:
                break
        if term.isascii() and term.isdigit() and len(term) <= 120 and term not in seen:
            url = '?' + urllib.parse.urlencode({**base, 'watch_match_q': term, 'watch_choice': term}) + '#watch-link'
            candidates.append(f'<li>ID {esc(term)} не найден в каталоге. <a href="{esc(url)}">Проверить ID вручную</a></li>')
    preview = ''
    if choice and choice.isascii() and choice.isdigit() and len(choice) <= 120:
        watch = db.execute('''SELECT w.name AS watch_name,coalesce(p.name,imp.name) AS catalog_name,other.id AS other_id,
            other.name AS other_name,l.article AS other_article FROM (SELECT ? AS item) x
            LEFT JOIN watch w ON w.item=x.item LEFT JOIN product_names p ON p.item=x.item
            LEFT JOIN imported_catalog_names imp ON imp.item=x.item
            LEFT JOIN inventory_products other ON other.watch_item=x.item AND other.id<>?
            LEFT JOIN inventory_links l ON l.product_id=other.id''', (choice, product_id)).fetchone()
        label = watch['watch_name'] or watch['catalog_name'] or 'Название в каталоге не найдено'
        existing_url = '?' + urllib.parse.urlencode({'item': choice}) + '#product-details'
        other = (f'<p>Уже есть <a href="{esc(existing_url)}" target="_blank" rel="noopener">карточка мониторинга</a>: {esc(watch["other_name"])} · ID 1С {esc(watch["other_article"] or "не указан")}. '
                 'После подтверждения связанные данные будут объединены; конфликты потребуется разрешить.</p>' if watch['other_id'] else '')
        revision = watch_attachment_revision(db, product_id, choice)
        fields = (f'<input type="hidden" name="product_id" value="{product_id}">'
                  f'<input type="hidden" name="watch_item" value="{esc(choice)}">'
                  f'<input type="hidden" name="revision" value="{revision}">'
                  '<button>Подтвердить сопоставление</button>')
        preview = (f'<div class="add-feedback"><strong>Проверьте перед объединением</strong>'
                   f'<p>Товар запаса: {esc(product_name)}<br>ShopManager: {esc(label)} · ID {esc(choice)}</p>'
                   f'{other}<p class="sub">Нормативы, остатки и ручная цена сохраняются. После связи в мониторинге используются цены ShopManager.</p>'
                   + render_form('inventory_watch_attach', fields) + '</div>')
    return (f'<section id="watch-link"><h3>Связь с ShopManager</h3>'
            '<p class="sub">Этот товар уже виден в мониторинге цен. Найдите его в каталоге или введите ID; связь применяется после подтверждения.</p>'
            + search_form + ('<ul>' + ''.join(candidates) + '</ul>' if candidates else
                             '<p class="sub">Совпадений не найдено.</p>' if term else '') + preview + '</section>')


def registry_matches_view(name):
    matches = registry_match.lookup(name)
    if matches is None:
        return ('<section><h3>Возможные совпадения с реестром</h3>'
                '<p class="sub">Данные реестра пока недоступны. Выполните полную выгрузку в Domis Registry.</p></section>')
    if not matches:
        return ('<section><h3>Возможные совпадения с реестром</h3>'
                '<p class="sub">Совпадения по обозначению модели не найдены.</p></section>')
    entries = ''.join(f'<li><a href="{esc(row["url"])}" target="_blank" rel="noopener noreferrer">'
                      f'{esc(row["title"])}</a> · {esc(row["measure"] or "Мера не указана")}'
                      f'<span class="sub">Совпавшее обозначение: {esc(row["codes"])}</span></li>'
                      for row in matches)
    return ('<section><h3>Возможные совпадения с реестром</h3>'
            '<p class="sub">Совпадение предварительное: проверьте запись и конкретную партию товара.</p>'
            f'<ul>{entries}</ul></section>')


def favicon_link():
    try:
        icon = Path(__file__).with_name('icon.png').read_bytes()
    except OSError:
        return ''
    return '<link rel="icon" type="image/png" href="data:image/png;base64,' + base64.b64encode(icon).decode('ascii') + '">'


def established_card(db, article):
    if not article:
        return ''
    price = db.execute('SELECT * FROM established_prices WHERE article=?', (article,)).fetchone()
    if not price:
        return '<p class="sub">Установленные цены: нет данных.</p>'
    latest = db.execute('SELECT max(id) FROM established_price_imports').fetchone()[0]
    stamp = datetime.fromtimestamp(price['received'], stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M')
    value = lambda v: 'Не указана' if v is None else amount(v)
    history = db.execute('SELECT * FROM established_price_history WHERE article=? ORDER BY id DESC LIMIT 100', (article,)).fetchall()
    labels = {'wholesale': 'Цена опт', 'shop': 'Цена магазины', 'rrp': 'РРЦ'}
    events = ''.join(f'<li>{datetime.fromtimestamp(h["received"], stock_delivery.MINSK):%d.%m.%Y %H:%M} · {esc(labels[h["field"]])}: '
                     f'{esc(value(h["old_value"]))} → {esc(value(h["new_value"]))}</li>' for h in history)
    missing = ' · Нет в последнем прайсе' if price['import_id'] != latest else ''
    return (f'<section><h3>Установленные цены</h3><p>Цена опт: {esc(value(price["wholesale"]))} · '
            f'Цена магазины: {esc(value(price["shop"]))} · РРЦ: {esc(value(price["rrp"]))}</p>'
            f'<p class="sub">Получены {stamp}{missing}</p><details><summary>История установленных цен</summary>'
            f'<ul>{events or "<li>Изменений нет</li>"}</ul></details></section>')


def established_monitor(db, query, watched, render_form, cert_snapshot=None, cert_current=False):
    latest = db.execute('SELECT * FROM established_price_imports ORDER BY id DESC LIMIT 1').fetchone()
    imports = {r['article']: dict(r) for r in db.execute('SELECT * FROM established_prices')}
    manual_prices = {r['product_id']: dict(r) for r in db.execute('SELECT * FROM manual_purchase_prices')}
    linked_articles = {r[0] for r in db.execute('SELECT article FROM inventory_links')}
    ignored = {r[0] for r in db.execute('SELECT article FROM inventory_ignored')}
    cert_links = {}
    for row in db.execute('SELECT product_id,url,number FROM inventory_certificates'):
        cert_links.setdefault(row['product_id'], []).append(row)
    products = []
    for category in ('appliances', 'parts'):
        products.extend(inventory_norms.stock_snapshot(db, category, int(OPTIONS.get('stock_max_age_hours') or 72))['products'])
    watches = {r['item']: r for r in watched}
    search = query.get('set_q', [''])[0].strip()[:120]
    available = query.get('set_stock', ['available'])[0]
    availability_options = {'available': 'Есть остаток', 'all': 'Все', 'zero': 'Нет остатка', 'unknown': 'Нет данных об остатке'}
    if available not in availability_options:
        available = 'available'
    status_filter = query.get('set_state', [''])[0]
    status_options = {'': 'Все', 'high': 'Выше рынка', 'low': 'Есть запас для повышения',
                      'near': 'Около рынка', 'unknown': 'Нет сравнения'}
    if status_filter not in status_options:
        status_filter = ''
    mapping = query.get('set_mapping', ['linked'])[0]
    if mapping not in ('linked', 'unmatched', 'all'):
        mapping = 'linked'
    presence_options = {'': 'Все', 'present': 'Есть цена', 'missing': 'Нет цены'}
    presence = {key: query.get('set_' + key, [''])[0] for key in ('market', 'wholesale', 'shop')}
    presence = {key: value if value in presence_options else '' for key, value in presence.items()}
    limits_raw = {f'{kind}_{bound}': query.get(f'set_{kind}_{bound}', [''])[0].strip()[:30]
                  for kind in ('wholesale', 'shop') for bound in ('min', 'max')}
    limits = {}
    filter_error = ''
    for key, value in limits_raw.items():
        if not value:
            limits[key] = None
            continue
        try:
            n = Decimal(value.replace(',', '.'))
            if not n.is_finite() or abs(n) > 1000000:
                raise ValueError()
            limits[key] = n
        except (InvalidOperation, ValueError):
            limits[key] = None
            filter_error = 'Укажите корректные границы наценки в процентах.'
    for kind in ('wholesale', 'shop'):
        lo, hi = limits[f'{kind}_min'], limits[f'{kind}_max']
        if lo is not None and hi is not None and lo > hi:
            filter_error = 'Нижняя граница наценки не может быть больше верхней.'
    candidates = []
    if mapping != 'unmatched':
        for product in products:
            if not product['article']:
                continue
            candidates.append((product['article'], product['name'], product['stock'], watches.get(product['watch_item']), product))
    if mapping != 'linked':
        for article, price in imports.items():
            if article not in linked_articles and article not in ignored:
                candidates.append((article, price['name'], None, None, None))
    html_rows = []
    state_map = {'Выше рынка': 'high', 'Есть запас для повышения': 'low', 'Около рынка': 'near'}
    for article, name, stock, watch, product in candidates:
        if search and search.casefold() not in (article + ' ' + name).casefold():
            continue
        if (available == 'available' and (stock is None or stock <= 0)) or (available == 'zero' and stock != 0) or (available == 'unknown' and stock is not None):
            continue
        price = imports.get(article)
        missing = bool(price and latest and price['import_id'] != latest['id'])
        market = watch['market'] if watch else None
        manual = manual_prices.get(product['id']) if product and not product['watch_item'] else None
        purchase = ((watch['buy'] if watch['buy'] is not None else watch['unavailable_buy'])
                    if watch and watch.get('price_fresh') else manual['price'] if manual else None)
        markups = {kind: ((Decimal(price[kind]) - Decimal(purchase)) * 100 / Decimal(purchase)).quantize(Decimal('0.1'))
                   if purchase and price and not missing and price[kind] is not None else None
                   for kind in ('wholesale', 'shop')}
        if filter_error or any(
            (limits[f'{kind}_min'] is not None or limits[f'{kind}_max'] is not None) and
            (markups[kind] is None or
             (limits[f'{kind}_min'] is not None and markups[kind] < limits[f'{kind}_min']) or
             (limits[f'{kind}_max'] is not None and markups[kind] > limits[f'{kind}_max']))
            for kind in ('wholesale', 'shop')):
            continue
        has_values = {'market': market is not None,
                      'wholesale': bool(price and not missing and price['wholesale'] is not None),
                      'shop': bool(price and not missing and price['shop'] is not None)}
        if any((value == 'present' and not has_values[key]) or (value == 'missing' and has_values[key])
               for key, value in presence.items()):
            continue
        status, diff, ratio = established_prices.market_comparison(price['shop'] if price else None, market, missing=missing)
        if not product:
            status = 'Нет сопоставления'
        elif not price:
            status = 'Нет данных о цене'
        if status_filter and state_map.get(status, 'unknown') != status_filter:
            continue
        price_value = lambda key: ('Нет данных' if not price else 'Не указана' if price[key] is None else amount(price[key]))
        market_text = amount(market) if market is not None else 'Нет цены конкурента'
        shops = ', '.join(watch['market_shops']) if watch and watch['market_shops'] else ''
        comparison_detail = f'{amount(diff)} BYN ({ratio:+.1f}%)' if diff is not None else ''
        date = datetime.fromtimestamp(price['received'], stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M') if price else '—'
        detail = ('?' + urllib.parse.urlencode({'item': product['watch_item']})) if product and product['watch_item'] else (
                 inventory_views.stock_url(product['category'], stock_item=product['id']) if product else '?manage_inventory=1&inventory_filter=unmatched')
        buy = 'Нет актуальной цены'
        buy_note = ''
        if watch and watch.get('price_fresh'):
            if watch['buy'] is not None:
                buy = amount(watch['buy'])
            elif watch['unavailable_buy'] is not None:
                buy = amount(watch['unavailable_buy'])
                buy_note = 'Остаток не подтверждён'
            else:
                buy = 'Нет закупочной цены'
        elif manual:
            buy = amount(manual['price'])
            buy_note = 'Вручную · ' + datetime.fromtimestamp(manual['updated'], stock_delivery.MINSK).strftime('%d.%m.%Y')
        low = amount(watch['low_90']) if watch else '—'
        supplier = watch.get('buy_supplier') if watch and watch.get('price_fresh') else None
        if supplier and (watch['buy'] is not None or watch['unavailable_buy'] is not None):
            buy_note = (buy_note + ' · ' if buy_note else '') + supplier
        def sub(value):
            return f'<span class="sub">{esc(value)}</span>' if value else ''
        def markup(key):
            return f'Наценка {markups[key]:+.1f}%' if markups[key] is not None else ''
        seal = (certificate_seal(cert_links.get(product['id'], []), cert_snapshot, cert_current, detail)
                if product and product['category'] == 'appliances' else '')
        html_rows.append(f'<tr><td><a href="{esc(detail)}">{esc(name)}</a>{seal}<span class="sub">{esc(article)}</span></td>'
            f'<td>{esc(stock if stock is not None else "Нет данных")}</td><td>{esc(buy)}{sub(buy_note)}</td><td>{esc(low)}</td>'
            f'<td>{esc(market_text)}{sub(shops)}</td><td>{esc(price_value("wholesale"))}{sub(markup("wholesale"))}</td><td>{esc(price_value("shop"))}{sub(markup("shop"))}</td>'
            f'<td>{esc(price_value("rrp"))}</td><td>{esc(status)}{sub(comparison_detail)}</td>'
            f'<td>{esc(date)}{sub("Нет в последнем прайсе" if missing else "")}</td></tr>')
    def options(choices, selected):
        return ''.join(f'<option value="{esc(k)}"{" selected" if k == selected else ""}>{esc(v)}</option>' for k,v in choices.items())
    def price_filter(kind, title):
        parts = [presence_options[presence[kind]]]
        if limits_raw[f'{kind}_min']:
            parts.append('≥ ' + limits_raw[f'{kind}_min'] + '%')
        if limits_raw[f'{kind}_max']:
            parts.append('≤ ' + limits_raw[f'{kind}_max'] + '%')
        inputs = ''.join(f'<label>{bound_label}<input name="set_{kind}_{bound}" '
            f'inputmode="decimal" maxlength="30" value="{esc(limits_raw[f"{kind}_{bound}"])}" placeholder="Не задано"></label>'
            for bound, bound_label in (('min', 'От (≥), %'), ('max', 'До (≤), %')))
        return (f'<div class="price-filter-group"><span class="price-filter-title">{esc(title)}</span>'
            f'<details class="price-filter"><summary aria-label="{esc(title)}: фильтр">{esc(" · ".join(parts))}</summary>'
            f'<div class="price-filter-panel"><label>Наличие цены<select name="set_{kind}">{options(presence_options, presence[kind])}</select></label>'
            f'<p>Наценка от закупки, %</p><div class="price-filter-bounds">{inputs}</div>'
            '<p class="sub">Сравнивается показанный процент; без закупочной цены наценка не рассчитывается.</p>'
            '<button type="submit">Применить</button></div></details></div>')
    filters = (f'<form method="get" class="fields established-filters"><input type="hidden" name="set_prices" value="1">'
        f'<label>Поиск<input name="set_q" maxlength="120" value="{esc(search)}" placeholder="Название или артикул 1С"></label>'
        f'<label>Остаток<select name="set_stock">{options(availability_options, available)}</select></label>'
        f'<label>Оценка<select name="set_state">{options(status_options, status_filter)}</select></label>'
        f'<label>Сопоставление<select name="set_mapping">{options({"linked":"Сопоставленные", "unmatched":"Без сопоставления", "all":"Все"}, mapping)}</select></label>'
        f'<label>Конкуренты<select name="set_market">{options(presence_options, presence["market"])}</select></label>'
        f'{price_filter("wholesale", "Цена опт")}{price_filter("shop", "Цена магазины")}'
        '<button>Показать</button> <a href="?set_prices=1">Сбросить</a>'
        f'{f"<p role=alert>{esc(filter_error)}</p>" if filter_error else ""}</form>')
    filter_hint = ('<p class="sub">Для несопоставленных товаров остаток неизвестен. Чтобы увидеть их, выберите «Все» или «Нет данных об остатке».</p>'
                   if mapping != 'linked' and available == 'available' else '')
    timestamp = datetime.fromtimestamp(latest['received'], stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M') if latest else 'ещё не загружены'
    posted_rule = query.get('_price_rule_data', {})
    rule_sender = posted_rule.get('price_mail_sender', str(OPTIONS.get('price_mail_sender', '') or ''))
    rule_subject = posted_rule.get('price_mail_subject', str(OPTIONS.get('price_mail_subject', 'Мониторинг установленных цен импорт')))
    rule_form = render_form('price_mail_rule_save',
        f'<label>Отправитель<input name="price_mail_sender" maxlength="254" value="{esc(rule_sender)}" placeholder="Как для остатков"></label>'
        f'<label>Часть темы письма<input name="price_mail_subject" maxlength="200" value="{esc(rule_subject)}" required></label>'
        '<button>Сохранить правило</button>', 'fields')
    check = render_form('check_price_mail', '<button class="quiet">Проверить почту</button>')
    rule_feedback = '<p role="status">Правило сохранено.</p>' if query.get('price_rule_saved') == ['1'] else ''
    log = db.execute('SELECT * FROM established_price_mail ORDER BY received DESC,uid DESC LIMIT 50').fetchall()
    events = ''.join(f'<tr><td>{datetime.fromtimestamp(r["received"], stock_delivery.MINSK):%d.%m.%Y %H:%M}</td>'
        f'<td>{esc(r["sender"])}</td><td>{esc(r["subject"])}</td><td>{esc(r["filename"] or "—")}</td><td>{esc(r["status"])}</td></tr>' for r in log)
    return (f'<section><h2>Мониторинг установленных цен · {len(html_rows)}</h2><p class="sub">Последний прайс: {esc(timestamp)}. '
        'Сравнение: разница от минимальной цены конкурента; ±5% включительно — около рынка. Наценка рассчитана от закупочной цены. '
        'Цены, отсутствующие в последнем прайсе, считаются незаполненными.</p>'
        f'{filters}{filter_hint}<div class="table watch-scroll" role="region" aria-label="Установленные цены" tabindex="0"><table class="established-table">'
        '<colgroup><col style="width:19%"><col style="width:5%"><col style="width:10%"><col style="width:8%">'
        '<col style="width:10%"><col style="width:7%"><col style="width:8%"><col style="width:6%"><col style="width:15%"><col style="width:12%"></colgroup>'
        '<thead><tr><th>Товар · ID 1С</th><th>Остаток</th><th>Закупка</th>'
        '<th>Мин. за 90 дней</th><th>Конкуренты</th><th>Цена опт</th><th>Цена магазины</th><th>РРЦ</th><th>Оценка</th><th>Дата цен</th></tr></thead>'
        f'<tbody>{"".join(html_rows)}</tbody></table></div>{"<p>По выбранным условиям товаров нет.</p>" if not html_rows else ""}</section>'
        f'<details id="price-mail"{" open" if query.get("price_settings") == ["1"] else ""}><summary>Загрузка цен и журнал</summary><p class="sub">Пустой отправитель — использовать отправителя отчётов об остатках. '
        f'Тема обязательна; регистр не учитывается. Письма цен и остатков обрабатываются отдельно.</p>{rule_feedback}{rule_form}{check}'
        f'<p class="sub">{esc(PRICE_MAIL_CHECK["status"])}</p><div class="table"><table><thead><tr><th>Получено</th><th>Отправитель</th>'
        f'<th>Тема</th><th>Файл</th><th>Результат</th></tr></thead><tbody>{events}</tbody></table></div></details>')


def page(query, error="", addition=None, *, editor=False, csrf_token=TOKEN):
    render_form = partial(form, token=csrf_token)
    source_stock = False
    requested_stock = query.get('stock_item', [''])[0]
    if (not query.get('item') and query.get('stock_view') == ['appliances'] and
            requested_stock.isascii() and requested_stock.isdigit() and len(requested_stock) <= 10):
        with database() as db:
            connected = db.execute('''SELECT p.watch_item FROM inventory_products p JOIN watch w ON w.item=p.watch_item
                WHERE p.id=? AND p.category='appliances' ''', (int(requested_stock),)).fetchone()
        if connected:
            query = {**query, 'item': [connected['watch_item']]}
            source_stock = True
    search = query.get("q", [""])[0].strip()[:120]
    item = query.get("item", [""])[0][:120]
    choosing = query.get("choose") == ["1"]
    managing_shops = not editor and not item and query.get("shops") == ["1"]
    managing_stock = not item and query.get("stocks") == ["1"]
    managing_locations = not item and query.get("locations") == ["1"]
    managing_inventory = not item and query.get("manage_inventory") == ["1"]
    managing_settings = not item and query.get("settings") == ["1"]
    managing_prices = not item and query.get('set_prices') == ['1']
    match_id = query.get('match_item', [''])[0]
    matching = bool(not item and match_id.isascii() and match_id.isdigit() and len(match_id) <= 10)
    stock_category = query.get("stock_view", [""])[0] if not item else ""
    if stock_category not in {"appliances", "parts"}:
        stock_category = ""
    stock_product = query.get("stock_item", [""])[0]
    stock_search = query.get("stock_q", [""])[0].strip()[:120]
    adding_product = not (item or managing_shops or managing_stock or managing_locations or managing_inventory or managing_settings or managing_prices or stock_category or matching) and (
        query.get("add") == ["1"] or "q" in query or addition is not None
        or "import_result" in query or "add_error" in query
    )
    model_term = query.get("model_q", [""])[0].strip()[:120]
    on_dashboard = not (item or managing_shops or adding_product or managing_stock or managing_locations or managing_inventory or managing_settings or managing_prices or stock_category or matching)
    cert_snapshot, cert_current = None, False
    as_of = int(time.time())
    cutoff = as_of - 90 * 86400
    with database() as db:
        if on_dashboard or item or managing_prices or managing_settings or stock_category == 'appliances':
            cert_snapshot, cert_current = certificates_v2.load_view(db, options=OPTIONS)
        checked = state(db, "checked")
        market_checked = state(db, "market_checked")
        stock_checked = state(db, "stock_checked")
        price_imported = (db.execute('SELECT imported FROM established_price_imports ORDER BY id DESC LIMIT 1').fetchone()
                          if managing_settings else None)
        stock_import_source = state(db, 'stock_import_source') if managing_stock else ''
        stock_source_received = state(db, 'stock_source_received') if managing_stock else 0
        stock_zeroed_warning = state(db, 'stock_zeroed_warning')
        latest = db.execute("SELECT max(id) FROM snapshots").fetchone()[0]
        # Parts have no link to price monitoring; avoid scanning price history
        # when rendering their stock page. Other views retain the full data.
        rows = [] if stock_category == 'parts' and addition is None else results(db, include_local=on_dashboard)
        unmatched = db.execute("""SELECT a.article,a.name FROM stock_articles a
            LEFT JOIN stock_bindings b ON b.article=a.article
            LEFT JOIN inventory_links l ON l.article=a.article
            LEFT JOIN inventory_ignored i ON i.article=a.article
            WHERE b.article IS NULL AND l.article IS NULL AND i.article IS NULL
            ORDER BY a.name COLLATE NOCASE""").fetchall() if managing_stock else []
        regions = db.execute("SELECT id,name,active FROM stock_regions ORDER BY id").fetchall() if managing_locations else []
        locations = db.execute("SELECT id,name,region_id,active,kind FROM stock_locations ORDER BY region_id,name").fetchall() if managing_locations else []
        unknown_locations = db.execute("SELECT source_name FROM stock_unknown_locations ORDER BY source_name").fetchall() if managing_locations else []
        location_stale = state(db, "stock_locations_stale") if managing_stock or managing_locations else 0
        stock_snapshot = inventory_norms.stock_snapshot(db, stock_category, int(OPTIONS.get('stock_max_age_hours') or 72),
            archived=query.get('archived') == ['1']) if stock_category else None
        if stock_category == 'appliances':
            enrich_stock_prices(db, stock_snapshot, rows)
        report_settings = [dict(r) for r in db.execute('SELECT * FROM stock_report_settings ORDER BY category')] if managing_settings else []
        login_events = [dict(r) for r in db.execute('SELECT day,result,count FROM editor_login_events ORDER BY day DESC,result LIMIT 14')] if managing_settings and not editor else []
        db_size = ((db.execute('PRAGMA page_count').fetchone()[0] * db.execute('PRAGMA page_size').fetchone()[0])
                   if managing_settings and not editor else 0)
        maintenance_error = state(db, 'maintenance_error') if managing_settings and not editor else 0
        report_jobs = [dict(r) for r in db.execute('''SELECT id,category,scheduled,status,error,updated FROM stock_report_outbox
            WHERE id IN (SELECT max(id) FROM stock_report_outbox GROUP BY category)
               OR status IN ('failed','uncertain','pending') ORDER BY id DESC LIMIT 50''')] if managing_settings else []
        uncertain_alerts = [dict(r) for r in db.execute('''SELECT a.*,coalesce(w.name,p.name,a.item) AS product_name
            FROM alert_delivery_attempts a LEFT JOIN watch w ON a.kind='goal' AND w.item=a.item
            LEFT JOIN inventory_products p ON a.kind='stock' AND p.id=CAST(a.item AS INTEGER)
            WHERE a.status='uncertain' ORDER BY a.updated DESC LIMIT 100''')] if managing_settings and not editor else []
        alert_log = [dict(r) for r in db.execute('''SELECT a.*,coalesce(w.name,p.name,a.item) AS product_name
            FROM alert_delivery_log a LEFT JOIN watch w ON a.kind='goal' AND w.item=a.item
            LEFT JOIN inventory_products p ON a.kind='stock' AND p.id=CAST(a.item AS INTEGER)
            ORDER BY a.id DESC LIMIT 50''')] if managing_settings and not editor else []
        inventory_products = inventory_product_rows(db) if managing_inventory else []
        match_product = db.execute('''SELECT p.id,p.name,p.watch_item,l.article FROM inventory_products p
            LEFT JOIN inventory_links l ON l.product_id=p.id
            LEFT JOIN inventory_archived ar ON ar.product_id=p.id
            WHERE p.id=? AND p.category='appliances' AND ar.product_id IS NULL''', (int(match_id),)).fetchone() if matching else None
        match_term = query.get('match_q', [''])[0].strip()[:120]
        match_rows = db.execute('''SELECT s.article,s.name,p.name AS linked,i.article IS NOT NULL AS ignored
            FROM stock_articles s LEFT JOIN inventory_links l ON l.article=s.article
            LEFT JOIN inventory_products p ON p.id=l.product_id LEFT JOIN inventory_ignored i ON i.article=s.article
            WHERE instr(casefold_text(s.article),?)>0 OR instr(casefold_text(s.name),?)>0
            ORDER BY s.name COLLATE NOCASE,s.article LIMIT 41''', (match_term.casefold(), match_term.casefold())).fetchall() if match_product else []
        imported_articles = db.execute("""WITH articles AS (
            SELECT article,name FROM stock_articles
            UNION SELECT l.article,coalesce(p.name,'') FROM inventory_links l
              JOIN inventory_products p ON p.id=l.product_id
              WHERE NOT EXISTS (SELECT 1 FROM stock_articles s WHERE s.article=l.article)
            UNION SELECT i.article,'' FROM inventory_ignored i
              WHERE NOT EXISTS (SELECT 1 FROM stock_articles s WHERE s.article=i.article)
              AND NOT EXISTS (SELECT 1 FROM inventory_links l WHERE l.article=i.article)
             UNION SELECT ep.article,ep.name FROM established_prices ep
               WHERE NOT EXISTS (SELECT 1 FROM stock_articles s WHERE s.article=ep.article)
               AND NOT EXISTS (SELECT 1 FROM inventory_links l WHERE l.article=ep.article)
               AND NOT EXISTS (SELECT 1 FROM inventory_ignored i WHERE i.article=ep.article)
            ) SELECT a.article,a.name,p.id AS product_id,p.name AS product_name,p.category,
              EXISTS(SELECT 1 FROM stock_articles s WHERE s.article=a.article) AS in_report,
              i.article IS NOT NULL AS ignored FROM articles a
            LEFT JOIN inventory_links l ON l.article=a.article
            LEFT JOIN inventory_products p ON p.id=l.product_id
            LEFT JOIN inventory_ignored i ON i.article=a.article
            ORDER BY a.name COLLATE NOCASE,a.article""").fetchall() if managing_inventory else []
        selected = next((row for row in rows if row["item"] == item), None)
        cert_links = {}
        if on_dashboard:
            for entry in db.execute('SELECT product_id,url,number FROM inventory_certificates'):
                cert_links.setdefault(entry['product_id'], []).append(entry)
        certificate_card = ''
        if selected and selected.get('inventory_product_id') and not choosing:
            certificate_card = certificate_view(db, selected['inventory_product_id'], selected['name'],
                selected.get('stock_article'), cert_snapshot, cert_current, render_form, query)
        price_section = established_monitor(db, query, rows, render_form, cert_snapshot, cert_current) if managing_prices else ''
        card_article = selected.get('stock_article') if selected else None
        price_card = established_card(db, card_article) if item else ''
        if selected and selected.get('inventory_product_id'):
            ident = selected['inventory_product_id']
            saved_manual = db.execute('SELECT price,updated FROM manual_purchase_prices WHERE product_id=?', (ident,)).fetchone()
            saved_history = db.execute('SELECT * FROM manual_purchase_history WHERE product_id=? ORDER BY id DESC LIMIT 100', (ident,)).fetchall()
            if saved_manual or saved_history:
                manual_text = (f'{amount(saved_manual["price"])} BYN · {datetime.fromtimestamp(saved_manual["updated"], stock_delivery.MINSK):%d.%m.%Y %H:%M}' if saved_manual else 'нет')
                manual_events = ''.join(f'<li>{datetime.fromtimestamp(c["changed"], stock_delivery.MINSK):%d.%m.%Y %H:%M} · {esc(c["actor"])}: {amount(c["old_price"])} → {amount(c["new_price"])} BYN</li>' for c in saved_history)
                price_card += (f'<details><summary>Ранее введённая закупочная цена</summary><p class="sub">{esc(manual_text)}. '
                               'Для мониторинга используются цены ShopManager.</p>'
                               f'<ul>{manual_events or "<li>Изменений нет</li>"}</ul></details>')
        inventory_price_card = ''
        if stock_category and stock_product.isascii() and stock_product.isdigit() and len(stock_product) <= 10:
            article_row = db.execute('SELECT article FROM inventory_links WHERE product_id=?', (int(stock_product),)).fetchone()
            inventory_price_card = established_card(db, article_row['article']) if article_row else ''
            manual_product = db.execute('SELECT name,watch_item FROM inventory_products WHERE id=? AND category=?', (int(stock_product), stock_category)).fetchone()
            if stock_category == 'appliances' and manual_product and not manual_product['watch_item']:
                inventory_price_card += certificate_view(db, int(stock_product), manual_product['name'],
                    article_row['article'] if article_row else '', cert_snapshot, cert_current, render_form, query)
            if manual_product and not manual_product['watch_item']:
                manual = db.execute('SELECT price,updated FROM manual_purchase_prices WHERE product_id=?', (int(stock_product),)).fetchone()
                manual_history = db.execute('SELECT * FROM manual_purchase_history WHERE product_id=? ORDER BY id DESC LIMIT 100', (int(stock_product),)).fetchall()
                value = amount(manual['price']) if manual else ''
                stamp = (datetime.fromtimestamp(manual['updated'], stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M') if manual else 'не задана')
                fields = (f'<input type="hidden" name="product_id" value="{esc(stock_product)}">'
                          f'<input type="hidden" name="category" value="{esc(stock_category)}">'
                          f'<label>Закупочная цена, BYN<input name="manual_price" inputmode="decimal" value="{esc(value)}" placeholder="Не задана"></label>'
                          '<button>Сохранить цену</button>')
                changes_html = ''.join(f'<li>{datetime.fromtimestamp(c["changed"], stock_delivery.MINSK):%d.%m.%Y %H:%M} · {esc(c["actor"])}: {amount(c["old_price"])} → {amount(c["new_price"])} BYN</li>' for c in manual_history)
                inventory_price_card += ('<section><h3>Закупочная цена для расчёта наценки</h3>'
                    f'<p class="sub">Вводится вручную. Обновлена: {esc(stamp)}. Чтобы удалить цену, очистите поле.</p>'
                    + render_form('manual_purchase_save', fields, 'fields')
                    + f'<details><summary>История ручной закупочной цены</summary><ul>{changes_html or "<li>Изменений нет</li>"}</ul></details></section>')
                if stock_category == 'appliances':
                    inventory_price_card += watch_link_view(db, int(stock_product), manual_product['name'], query, render_form)
        changes = db.execute('SELECT * FROM watch_changes WHERE item IN (?,?) ORDER BY id DESC LIMIT 100',
            (item, 'inventory:' + str(selected.get('inventory_product_id') or ''))) .fetchall() if selected else []
        stock_changes = []
        if stock_category and stock_product.isascii() and stock_product.isdigit() and len(stock_product) <= 10:
            stock_owner = db.execute('SELECT id,watch_item FROM inventory_products WHERE id=? AND category=?', (int(stock_product), stock_category)).fetchone()
            if stock_owner:
                stock_changes = db.execute('SELECT * FROM watch_changes WHERE item IN (?,?) ORDER BY id DESC LIMIT 100',
                    (stock_owner['watch_item'] or '', 'inventory:' + str(stock_owner['id']))).fetchall()
        market_models = db.execute("SELECT title, price FROM market_models ORDER BY title").fetchall() if selected and choosing else []
        market_rows = db.execute("""SELECT datetime(observed,'unixepoch','+3 hours') AS stamp,
            m.shop, m.price FROM market_history m WHERE title=? AND observed BETWEEN ? AND ? AND m.price IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM hidden_market_shops h WHERE h.shop=m.shop)
            ORDER BY observed DESC,m.shop""",
            (selected["market_title"], cutoff, as_of)).fetchall() if selected and selected["market_title"] else []
        shops = db.execute("""SELECT m.shop, h.shop IS NOT NULL AS hidden
            FROM (SELECT shop FROM market UNION SELECT shop FROM hidden_market_shops) m
            LEFT JOIN hidden_market_shops h ON h.shop=m.shop ORDER BY m.shop COLLATE NOCASE
            """).fetchall() if managing_shops else []
        found = db.execute("""WITH candidates AS (
            SELECT item FROM offers WHERE snapshot=? AND instr(item,?)>0
            UNION SELECT item FROM product_names WHERE instr(item,?)>0
            UNION SELECT item FROM watch WHERE instr(item,?)>0
            UNION SELECT item FROM offers WHERE item=?
        )
        SELECT c.item, p.name FROM candidates c LEFT JOIN product_names p ON p.item=c.item
        ORDER BY c.item<>?, c.item LIMIT 20
        """, (latest, search, search, search, search, search)).fetchall() if search else []
        known = db.execute("SELECT name FROM product_names WHERE item=?", (item,)).fetchone() if item else None
        sources = [] if editor else db.execute("SELECT * FROM sources ORDER BY name").fetchall()
        details = purchase_history(db, item, cutoff, as_of) if item and not choosing else []
        chart = price_charts(db, details, selected["market_title"] if selected else None, cutoff, as_of) if item and not choosing else ""
    refreshed = datetime.fromtimestamp(checked, stock_delivery.MINSK).strftime("%d.%m.%Y %H:%M") if checked else "ожидается"
    stock_time = (datetime.fromtimestamp(stock_checked, stock_delivery.MINSK).strftime("%d.%m.%Y %H:%M")
                  if stock_checked else "ещё не загружены")
    established_time = (datetime.fromtimestamp(price_imported['imported'], stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M')
                        if price_imported else 'ещё не загружены')
    market_time = "источник не настроен" if editor else "укажите ссылку в разделе «Источники данных»"
    if OPTIONS.get("competitor_url"):
        market_time = datetime.fromtimestamp(market_checked, stock_delivery.MINSK).strftime(
            "%d.%m.%Y %H:%M") if market_checked else "ожидается"
    currency = esc(OPTIONS.get("currency", "BYN"))
    add_feedback = ""
    import_result = query.get("import_result")
    if isinstance(import_result, tuple):
        inserted, already, invalid, duplicates = import_result
        add_feedback = (f'<p class="add-feedback" role="status">Добавлено: {inserted}. '
                        f'Уже отслеживаются: {already}. Дубли в файле: {duplicates}. '
                        f'Строки с пропусками или ошибками: {invalid}.</p>')
    if addition:
        added_item, created = addition
        added = next((row for row in rows if row["item"] == added_item), None)
        if added:
            label = "Добавлен в список наблюдения" if created else "Уже в списке наблюдения"
            link = "?" + urllib.parse.urlencode({"item": added_item}) + "#product-details"
            add_feedback = (f'<p class="add-feedback" role="status"><strong>{label}.</strong> '
                            f'<a href="{esc(link)}">{esc(added["name"])} · ID {esc(added_item)}</a></p>')
    cards = []
    comment_modals = []
    visible_rows, watch_filters = watch_view(rows, query) if on_dashboard else ([], {})
    controls = watch_controls(rows, watch_filters) if rows and watch_filters else ""
    comment_posted = query.get('_comment_data', {})
    for row in visible_rows:
        if row.get('local_product'):
            detail = inventory_views.stock_url('appliances', stock_item=row['inventory_product_id'])
            match_url = '?' + urllib.parse.urlencode({'match_item': row['inventory_product_id']})
            stock_link = match_url if row['stock_checked'] and not row['stock_article'] else detail
            stock_label = (row['stock_total'] if row['stock_total'] is not None else
                           'Нет сопоставления' if row['stock_checked'] and not row['stock_article'] else 'Нет данных')
            deviation = f'{row["stock_deviation"]:+d}' if row['stock_deviation'] is not None else '—'
            buy, low, market, target, status = watch_metrics(row)
            cards.append(f'<tr id="{watch_row_id(row["item"])}"><td><a href="{esc(detail)}">{esc(row["name"])}</a>'
                + certificate_seal(cert_links.get(row['inventory_product_id'], []), cert_snapshot, cert_current, detail)
                + '<span class="sub">Не связан с ShopManager</span></td>'
                f'<td>{buy}</td><td>{low}</td><td>{market}</td>'
                f'<td><a href="{esc(stock_link)}">{esc(stock_label)}</a></td>'
                f'<td>{esc(row["stock_norm_total"] if row["stock_norm_total"] is not None else "Не заполнен")}</td>'
                f'<td><a href="{esc(detail)}">{deviation}</a></td><td>{target}</td><td>{status}</td>'
                f'<td>—</td><td></td></tr>')
            continue
        action = render_form("remove", f'<input type="hidden" name="item" value="{esc(row["item"])}">'
                      f'<button class="remove-icon" title="Убрать из списка наблюдения" aria-label="Убрать из списка: {esc(row["name"])}">⊘</button>')
        return_filters = urllib.parse.urlencode(watch_filters)
        detail = "?" + urllib.parse.urlencode({"item": row["item"], "return": return_filters})
        row_id = watch_row_id(row['item'])
        modal_id = 'comment-' + row_id
        back_url = watch_return_url(return_filters, row['item'])
        identifier = f'ID {row["item"]}'
        catalog_note = (f'<span class="sub">ShopManager: {esc(row["catalog_name"])}</span>'
                        if different_name(row['name'], row.get('catalog_name')) else '')
        subtitle = f'<span class="sub">{esc(identifier)}</span>{catalog_note}'
        buy, low, market, target, status = watch_metrics(row)
        note = f'<a href="#{modal_id}">{esc(row["note"] or "Добавить комментарий")}</a>'
        note_is_posted = comment_posted.get('item') == row['item']
        note_version = comment_posted.get('revision', note_revision(row['note'])) if note_is_posted else note_revision(row['note'])
        note_text = comment_posted.get('note', row['note']) if note_is_posted else row['note']
        note_error = f'<p class="error" role="alert">{esc(error)}</p>' if note_is_posted and error else ''
        comment_form = render_form('watch_note_save',
            f'<input type="hidden" name="item" value="{esc(row["item"])}">'
            f'<input type="hidden" name="return" value="{esc(return_filters)}">'
            f'<input type="hidden" name="revision" value="{esc(note_version)}">'
            f'<label>Комментарий<textarea name="note" maxlength="500" rows="5">{esc(note_text)}</textarea></label>'
            f'<div class="modal-actions"><button>Сохранить</button><a href="{esc(back_url)}" data-comment-cancel>Отмена</a></div>')
        comment_modals.append(f'<div class="comment-overlay{" visible" if comment_posted.get("item") == row["item"] else ""}" id="{modal_id}" role="dialog" aria-modal="true" aria-labelledby="{modal_id}-title">'
            f'<div class="comment-dialog"><h2 id="{modal_id}-title">Комментарий · {esc(row["name"])}</h2>'
            f'{note_error}{comment_form}</div></div>')
        stock_link = (inventory_views.stock_url('appliances', stock_item=row['inventory_product_id'])
                      if row['inventory_product_id'] else '')
        stock_value = esc(row["stock_total"] if row["stock_total"] is not None else
                          "Нет сопоставления" if row["stock_checked"] and not row["stock_article"] else "Нет данных")
        deviation = f'{row["stock_deviation"]:+d}' if row["stock_deviation"] is not None else "—"
        if stock_link:
            value_link = ('?' + urllib.parse.urlencode({'match_item': row['inventory_product_id']})) if row['stock_checked'] and not row['stock_article'] else stock_link
            stock_value = f'<a href="{esc(value_link)}">{stock_value}</a>'
            deviation = f'<a href="{esc(stock_link)}">{deviation}</a>'
        cards.append(f'<tr id="{row_id}"><td><a href="{esc(detail)}#product-details">{esc(row["name"])}</a>'
                     + certificate_seal(cert_links.get(row['inventory_product_id'], []), cert_snapshot, cert_current, detail)
                     + f'{subtitle}</td>'
                     f'<td>{buy}</td><td>{low}</td><td>{market}</td>'
                     f'<td>{stock_value}</td>'
                     f'<td>{esc(row["stock_norm_total"] if row["stock_norm_total"] is not None else "Не заполнен")}</td>'
                     f'<td>{deviation}</td>'
                     f'<td>{target}</td><td>{status}</td><td class="note">{note}</td><td>{action}</td></tr>')
    roles = {"unassigned": "Автоматически", "supplier": "Поставщик", "ignored": "Не учитывать"}
    source_forms = []
    roles_posted = query.get('_roles_data', {})
    for source in sources:
        if source["role"] == "parser":
            source_forms.append(f'<p>{esc(source["name"])} <span class="sub">Парсер цен · исключён</span></p>')
            continue
        role = roles_posted.get(f'role_{source["id"]}', "ignored" if source["role"] == "competitor" else source["role"])
        choices = "".join(f'<option value="{key}" {"selected" if key == role else ""}>{label}</option>'
                          for key, label in roles.items())
        source_forms.append(
            '<div class="source">'
            f'<label>{esc(source["name"])}<span class="sub">ID {esc(source["id"])}</span></label>'
            f'<select name="role_{source["id"]}" aria-label="Роль источника">{choices}</select></div>')
    watched = {row["item"] for row in rows}
    name_input = '<label>Название товара<input name="name" maxlength="120"></label>'
    search_results = []
    for row in found:
        found_id = row["item"]
        link = "?" + urllib.parse.urlencode({"item": found_id})
        control = ('<span class="sub">В списке наблюдения</span>' if found_id in watched else render_form(
            "add", f'<input type="hidden" name="item" value="{esc(found_id)}">'
            f'<input type="hidden" name="q" value="{esc(search)}">'
            f'{"" if row["name"] else name_input}<button>Добавить к отслеживанию</button>', "fields"))
        caption = f'{row["name"]} · ID {found_id}' if row["name"] else f'ID {found_id}'
        search_results.append(f'<li><a href="{esc(link)}">{esc(caption)}</a>{control}</li>')
    input_name = esc(query.get("add_name", [""])[0])
    add = render_form("add", f'<label>ID товара<input name="item" required maxlength="120" autocomplete="off" value="{esc(query.get("add_id", [""])[0])}"></label>'
               f'<label>Название товара<input name="name" maxlength="120" value="{input_name}"></label>'
               '<button>Добавить по ID</button>', "fields")
    upload = render_form("import_xlsx",
        '<label>Выгрузка избранного ShopManager (.xlsx)<input type="file" name="workbook" '
        'accept=".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" required></label>'
        '<button>Импортировать избранное</button>', "fields search", multipart=True)
    settings = "" if editor else render_form("settings",
        f'<label>Ссылка на CSV конкурентов<input type="password" autocomplete="off" name="competitor_url" '
        f'value="{esc(OPTIONS.get("competitor_url") or "")}"></label>'
        f'<label>Ссылка на каталог названий (JSON или YML)<input type="password" autocomplete="off" name="catalog_url" '
        f'value="{esc(OPTIONS.get("catalog_url") or "")}"></label>'
        '<button>Сохранить источники</button>', "fields")
    edit = ""
    if selected:
        watch_posted = query.get('_watch_data', {})
        target = watch_posted.get('target', amount(selected["target"]) if selected["target"] is not None else "")
        selected_type = watch_posted.get('target_type', selected['target_type'])
        target_options = "".join(
            f'<option value="{mode}"{" selected" if mode == selected_type else ""}>{label}</option>'
            for mode, label in TARGET_TYPES.items())
        name = selected["custom_name"]
        if name == f"ID {item}":
            name = ""
        revision = watch_posted.get('revision', watch_revision(item, selected['custom_name'], selected['target'], selected['target_type'], selected['note']))
        name = watch_posted.get('name', name)
        edit = render_form("watch", f'<input type="hidden" name="item" value="{esc(item)}">'
                    f'<input type="hidden" name="revision" value="{esc(revision)}">'
                    f'<input type="hidden" name="return" value="{esc(query.get("return", [""])[0])}">'
                    f'<label>Название<input name="name" maxlength="120" autocomplete="off" value="{esc(name)}" data-original-name="{esc(selected["custom_name"])}"></label>'
                    f'<label>Тип цели<select name="target_type">{target_options}</select></label>'
                    f'<label>Значение цели<input name="target" inputmode="decimal" value="{esc(target)}"></label>'
                    f'<label>Комментарий<textarea name="note" maxlength="500" rows="2">{esc(watch_posted.get("note", selected["note"]))}</textarea></label>'
                    '<button>Сохранить изменения</button>', "fields")
        model_link = esc("?" + urllib.parse.urlencode({"item": item, "choose": "1"}) + "#market-model")
        model_title = selected["market_title"] or (
            "Нет модели в CSV" if selected["market_marked_missing"] else "Модель не привязана")
        model_action = "Изменить модель конкурента" if selected["market_title"] else "Выбрать модель конкурента"
        edit += ('<p class="sub">Процент считается от минимальной цены включённых конкурентов. '
                 'Чтобы убрать цель, оставьте значение пустым.</p>'
                 f'<p>Модель у конкурентов · {esc(model_title)} <a href="{model_link}">{model_action}</a></p>')
        if different_name(selected['name'], selected.get('catalog_name')):
            edit += f'<p class="sub">Название в ShopManager: {esc(selected["catalog_name"])}</p>'
    elif item:
        edit = render_form("add", f'<input type="hidden" name="item" value="{esc(item)}">'
                    f'{"" if known else name_input}<button>Добавить к отслеживанию</button>', "fields")
    history = ""
    if item:
        heading = selected["name"] if selected else (known["name"] if known else f"Товар {item}")
        summary = product_summary(selected) if selected else ""
        labels = {'name': 'Название', 'target': 'Значение цели', 'target_type': 'Тип цели', 'note': 'Комментарий'}
        change_rows = ''.join(f'<li>{esc(datetime.fromtimestamp(c["changed"], stock_delivery.MINSK).strftime("%d.%m.%Y %H:%M"))} · {esc(c["actor"])} · {esc(labels.get(c["field"], c["field"]))}: {esc(c["old_value"] or "—")} → {esc(c["new_value"] or "—")}' + (f' <button type="button" class="quiet" data-restore-name="{esc(c["old_value"] or "")}">Вернуть прежнее название</button>' if c['field'] == 'name' else '') + '</li>' for c in changes)
        changes_view = f'<details><summary>История изменений</summary><p class="sub">История ведётся с момента установки обновления. Показаны последние 100 изменений.</p><ul>{change_rows or "<li>Изменений пока нет</li>"}</ul></details>' if selected else ''
        inventory_detail = ''
        if selected and selected.get('inventory_product'):
            inventory_detail = (f'<details id="inventory-norms"{" open" if query.get("norm_edit") == ["1"] or query.get("_norm_submitted") else ""}>'
                '<summary>Нормативы и рекомендации по складам</summary>'
                + inventory_views.detail(selected['inventory_product'], 'appliances', render_form, query.get('_norm_submitted'), embedded=True)
                + '</details>')
        history = (f'<section id="product-details"><h2>{esc(heading)}</h2><p class="sub">ID {esc(item)}</p>'
                   f'{summary}{edit}{price_card}{certificate_card}{changes_view}{stock_table(selected, render_form) if selected else ""}{inventory_detail}{chart}{purchase_history_view(details)}</section>')
        history += '<section>' + market_history_view(market_rows) + '</section>'
    sync_context = (f'<input type="hidden" name="item" value="{esc(item)}">' if item else "")
    if choosing and item:
        sync_context += ('<input type="hidden" name="choose" value="1">'
                         f'<input type="hidden" name="model_q" value="{esc(model_term)}">')
    if managing_shops:
        sync_context += '<input type="hidden" name="shops" value="1">'
    if adding_product:
        sync_context += (f'<input type="hidden" name="add" value="1">'
                         f'<input type="hidden" name="q" value="{esc(search)}">')
    sync_button = (render_form("logout", '<button class="quiet">Выйти</button>') if editor
                   else render_form("sync", sync_context + '<button class="quiet">Обновить цены</button>'))
    chooser = model_chooser(selected, market_models, model_term, market_checked, render_form) if choosing and selected else ""
    roles_revision = roles_posted.get('revision', rows_revision(sources, ('id', 'name', 'role')))
    roles_form = render_form('roles_save_all', f'<input type="hidden" name="revision" value="{esc(roles_revision)}">'
                             + ''.join(source_forms) + '<p><button>Сохранить все роли</button></p>')
    administration = "" if editor else (
        f'<section><h2>Источники данных</h2>{settings}</section>'
        f'<details{" open" if roles_posted else ""}><summary>Роли источников · {len(sources)}</summary>'
        f'<p>Оптовые цены ShopManager учитываются автоматически. Ненужный прайс можно исключить.</p>'
        f'{roles_form}</details>')
    add_error = error if query.get("add_error") else ""
    problem_text = (error if not add_error else "") or LAST_ERROR
    problem = f'<p class="error" role="alert">{esc(problem_text)}</p>' if problem_text else ""
    zeroing_alert = (f'<p class="error" role="alert">В последнем отчёте остаток стал нулевым у '
                     f'{stock_zeroed_warning} ранее ненулевых артикулов. '
                     '<a href="?stocks=1">Проверьте полноту отчёта 1С</a>.</p>'
                     if stock_zeroed_warning and (on_dashboard or stock_category) else '')
    form_problem = f'<p class="error" role="alert">{esc(add_error)}</p>' if add_error else ""
    table = (f'<div class="table watch-scroll" role="region" aria-label="Список наблюдения" tabindex="0">'
             f'<table class="watch-table"><thead><tr><th>Товар</th><th>Закупка</th>'
             f'<th>Мин. за 90 дней</th><th>Конкуренты</th><th>Остаток</th><th>Норматив</th><th>Отклонение</th><th>Цель</th>'
             f'<th>Сигнал</th><th>Комментарий</th><th aria-label="Действия"></th></tr></thead><tbody>{"".join(cards)}</tbody></table></div>'
             if cards else ('<p>По выбранным фильтрам ничего не найдено.</p>' if rows else
                            '<p>Добавьте первый товар по ID из выгрузки.</p>'))
    shop_settings = ""
    if managing_shops:
        shop_forms = []
        shops_posted = query.get('_shops_data', {})
        for i, shop in enumerate(shops):
            hidden = shops_posted.get(f'shop_{i}', str(int(shop['hidden'])))
            shop_forms.append(f'<div class="source"><label>{esc(shop["shop"])}'
                f'<select name="shop_{i}"><option value="0"{" selected" if hidden == "0" else ""}>Учитывается</option>'
                f'<option value="1"{" selected" if hidden == "1" else ""}>Скрыт</option></select></label></div>')
        shop_revision = shops_posted.get('revision', rows_revision(shops, ('shop', 'hidden')))
        shop_form = render_form('shops_save_all', f'<input type="hidden" name="revision" value="{esc(shop_revision)}">'
                                + ''.join(shop_forms) + '<p><button>Сохранить все изменения</button></p>')
        shop_settings = ('<section><h2>Магазины конкурентов</h2>'
                         '<p>Скрытые магазины исключаются из сравнения, истории в карточках и сводок.</p>'
                         + (shop_form if shop_forms else "<p>Список появится после загрузки CSV конкурентов.</p>")
                         + "</section>")
    dashboard = (f'<section id="watchlist"><h2 id="watch-count">Список наблюдения · {len(visible_rows)} из {len(rows)}</h2>'
                 f'{controls}<div id="watch-results">{table}</div></section><div id="watch-modals">{"".join(comment_modals)}</div>'
                 '<button type="button" id="watch-top" class="watch-top" title="Наверх" aria-label="Вернуться наверх" hidden>↑</button>')
    location_settings = '<li><a href="?locations=1">Регионы, магазины и склады</a></li>'
    settings_page = ('<section><h2>Загрузка и настройки</h2>'
                     f'<p>Последнее успешное обновление<br>ShopManager · {esc(refreshed)}<br>'
                     f'Конкуренты · {esc(market_time)}<br>Остатки 1С · {esc(stock_time)}<br>'
                     f'Установленные цены 1С · {esc(established_time)}</p><ul>'
                     '<li><a href="?stocks=1">Загрузить остатки 1С и проверить почту</a></li>'
                     '<li><a href="?set_prices=1&price_settings=1#price-mail">Правило и журнал установленных цен</a></li>'
                     '<li><a href="?manage_inventory=1">Товары и сопоставления</a></li>'
                     '<li><a href="?add=1">Добавить товар и импортировать избранное</a></li>'
                     f'{location_settings}'
                     + ('' if editor else '<li><a href="?shops=1">Настроить магазины конкурентов</a></li>')
                     + f'</ul></section>{administration}')
    if managing_settings:
        cert_time = (datetime.fromtimestamp(cert_snapshot['imported_at'], stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M')
                     if cert_snapshot and cert_snapshot.get('imported_at') else 'ещё не импортированы')
        cert_notes = list(cert_snapshot.get('notices', [])) if cert_snapshot else ['Данные реестра v2 ещё не импортированы.']
        if CERT_IMPORT['message']:
            cert_notes.append(CERT_IMPORT['message'])
        settings_page += ('<section><h2>Реестр сертификатов</h2>'
            f'<p>Последний успешный импорт · {esc(cert_time)}</p>'
            + ''.join(f'<p class="sub">{esc(note)}</p>' for note in cert_notes) + '</section>')
    if managing_settings and not editor:
        event_rows = ''.join(f'<li>{esc(row["day"])} · {"ограничено" if row["result"] == "blocked" else "ошибка входа"}: {row["count"]}</li>' for row in login_events)
        settings_page += ('<section><h2>Попытки внешнего входа</h2><p class="sub">Счётчики за 7 дней без паролей и имён пользователей.</p>'
                          + (f'<ul>{event_rows}</ul>' if event_rows else '<p>Ошибок входа не зарегистрировано.</p>') + '</section>')
        warning = '<p class="error">Ошибка обслуживания базы. Проверьте журнал приложения.</p>' if maintenance_error else ''
        settings_page += (f'<section><h2>База данных</h2><p>Размер базы: {db_size / 1048576:.1f} МБ '
                          '(без временного журнала SQLite). Старые предпросмотры и отправленные файлы очищаются автоматически; '
                          'ожидающие отправки и история цен сохраняются.</p>{warning}</section>')
        goal_ready = bool(OPTIONS.get('goal_telegram_token') and OPTIONS.get('goal_app_url') and
                          (OPTIONS.get('goal_telegram_chat') or OPTIONS.get('goal_telegram_destinations')))
        goal_status = 'настроены' if goal_ready else 'не настроены'
        stock_status = ('выключены' if not notification_enabled('stock_alerts_enabled') else
                        'настроены' if goal_ready else 'не настроены')
        if not notification_enabled('goal_alerts_enabled'):
            goal_status = 'выключены'
        revision = rows_revision([{'goal': int(notification_enabled('goal_alerts_enabled')),
                                   'stock': int(notification_enabled('stock_alerts_enabled'))}], ('goal', 'stock'))
        notification_form = render_form('notification_types_save',
            f'<input type="hidden" name="revision" value="{esc(revision)}">'
            f'<label><input type="checkbox" name="goal" value="1"{" checked" if notification_enabled("goal_alerts_enabled") else ""}> Достижение цели ({goal_status})</label> '
            f'<label><input type="checkbox" name="stock" value="1"{" checked" if notification_enabled("stock_alerts_enabled") else ""}> Новый дефицит запаса ({stock_status})</label>'
            '<p><button>Сохранить уведомления</button></p>')
        settings_page += ('<section><h2>Разовые уведомления</h2><p>Группы и темы задаются в настройках приложения Home Assistant; '
                          'расписания еженедельных рекомендаций настраиваются отдельно ниже.</p>' + notification_form + '</section>')
        if uncertain_alerts:
            uncertain_rows = []
            for entry in uncertain_alerts:
                fields = (f'<input type="hidden" name="kind" value="{esc(entry["kind"])}">'
                          f'<input type="hidden" name="destination" value="{esc(entry["destination"])}">'
                          f'<input type="hidden" name="item" value="{esc(entry["item"])}">'
                          f'<input type="hidden" name="attempt_id" value="{esc(entry["attempt_id"])}">')
                buttons = (render_form('alert_resolve', fields + '<input type="hidden" name="outcome" value="sent"><button class="quiet">Отметить доставленным</button>')
                           + render_form('alert_resolve', fields + '<input type="hidden" name="outcome" value="retry"><button class="quiet">Повторить отправку</button>'))
                kind_label = {'goal': 'Цель', 'stock': 'Запас', 'digest': 'Периодическая сводка'}.get(entry['kind'], 'Уведомление')
                details = (f' · {esc(entry["product_name"])} · группа/тема {esc(entry["destination"])}'
                           if entry['kind'] != 'digest' else '')
                uncertain_rows.append(f'<li>{kind_label}{details} {buttons}</li>')
            settings_page += ('<section><h2>Неизвестный результат уведомлений</h2><p>Проверьте группу: сообщение могло прийти. '
                              'Только после проверки отметьте доставку или разрешите повтор.</p><ul>' + ''.join(uncertain_rows) + '</ul></section>')
        if alert_log:
            labels = {'sent': 'отправлено', 'retry': 'отклонено, будет повтор', 'uncertain': 'результат неизвестен',
                      'review_sent': 'отмечено доставленным', 'review_retry': 'повтор разрешён'}
            kinds = {'goal': 'Цель', 'stock': 'Запас', 'digest': 'Периодическая сводка'}
            log_rows = []
            for entry in alert_log:
                stamp = datetime.fromtimestamp(entry['happened'], stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M')
                product = f' · {esc(entry["product_name"])}' if entry['kind'] != 'digest' else ''
                destination = f' · группа/тема {esc(entry["destination"])}' if entry['kind'] != 'digest' else ''
                log_rows.append(f'<li>{stamp} · {esc(kinds.get(entry["kind"], "Уведомление"))}{product}{destination} · '
                                f'{esc(labels.get(entry["event"], entry["event"]))}</li>')
            settings_page += ('<section><h2>Журнал разовых уведомлений и сводок</h2>'
                              '<p class="sub">Последние 50 событий; хранятся до 90 дней, не более 10 000 событий.</p><ul>'
                              + ''.join(log_rows) + '</ul></section>')
    if report_settings:
        labels = ('Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс')
        forms = []
        reports_posted = query.get('_reports_data', {})
        report_pairs = query.get('_reports_pairs', [])
        for setting in report_settings:
            category = setting['category']
            selected = ({int(value) for key, value in report_pairs if key == f'day_{category}' and value in '0123456' and len(value) == 1}
                        if reports_posted else set(json.loads(setting['days'])))
            enabled = reports_posted.get(f'enabled_{category}') == '1' if reports_posted else setting['enabled']
            days = ''.join(f'<label><input type="checkbox" name="day_{category}" value="{i}"'
                           f'{" checked" if i in selected else ""}>{label}</label>' for i, label in enumerate(labels))
            title = 'Бытовая техника' if setting['category'] == 'appliances' else 'Запчасти'
            forms.append(f'<h3>{title}</h3><div class="fields">'
                f'<label><input type="checkbox" name="enabled_{category}" value="1"{" checked" if enabled else ""}> Включить</label>'
                f'{days}<label>Время<input type="time" name="time_{category}" value="{esc(reports_posted.get(f"time_{category}", setting["at_time"]))}" required></label>'
                f'<label>Группа Telegram<input name="chat_{category}" value="{esc(reports_posted.get(f"chat_{category}", setting["chat"]))}" maxlength="80"></label>'
                f'<label>Номер темы<input type="number" min="1" name="topic_{category}" value="{esc(reports_posted.get(f"topic_{category}", setting["topic"] or ""))}"></label></div>')
        schedule_revision = reports_posted.get('revision', rows_revision(report_settings, ('category', 'enabled', 'days', 'at_time', 'chat', 'topic')))
        schedule_form = render_form('stock_reports_save_all',
            f'<input type="hidden" name="revision" value="{esc(schedule_revision)}">' + ''.join(forms)
            + '<p><button>Сохранить все расписания</button></p>')
        job_rows = []
        statuses = {'pending': 'ожидает', 'sending': 'отправляется', 'sent': 'отправлено',
                    'failed': 'ошибка, будет повтор', 'uncertain': 'результат неизвестен'}
        for job in report_jobs:
            stamp = datetime.fromtimestamp(job['scheduled'], stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M')
            retry = (render_form('stock_report_retry', f'<input type="hidden" name="id" value="{job["id"]}">'
                     '<button>Повторить отправку</button>', 'fields') if job['status'] in ('failed', 'uncertain') else '')
            job_rows.append(f'<li>{"Техника" if job["category"] == "appliances" else "Запчасти"} · {stamp} · '
                            f'{esc(statuses.get(job["status"], job["status"]))} · {esc(job["error"])}{retry}</li>')
        settings_page += ('<section><h2>Рассылка рекомендаций</h2><p>Используется настроенный токен Telegram. '
                          'Если результат отправки неизвестен, проверьте группу до повтора: сообщение могло прийти.</p>'
                          + schedule_form + '<h3>Результаты отправки</h3><ul>' + ''.join(job_rows) + '</ul></section>')
    registry_url = (OPTIONS.get('registry_app_url') or '').strip()
    if registry_url:
        try:
            parsed_registry = urllib.parse.urlsplit(registry_url)
            if (parsed_registry.scheme != 'https' or not parsed_registry.hostname or parsed_registry.username
                    or parsed_registry.password or parsed_registry.fragment):
                registry_url = ''
        except ValueError:
            registry_url = ''
    elif not editor and os.getenv('HA_INGRESS') == '1':
        registry_url = '/app/7d565639_domis_registry'
    registry_link = (f'<a class="quiet primary-link" href="{esc(registry_url)}" target="_top">Реестр продукции</a>'
                     if registry_url else '')
    add_page = f"""
    <section><h2>Добавить товар</h2>{add_feedback}{form_problem}
    <p>Если название есть в каталоге, достаточно ID. Для остальных товаров укажите название при добавлении.</p>
    {add}
    <form method="get" class="search"><input type="hidden" name="add" value="1">
    <label>Поиск ID в последней выгрузке<input name="q" value="{esc(search)}"></label>
    <button class="quiet">Найти</button></form>
    {"<ul class='matches'>" + "".join(search_results) + "</ul>" if search_results else ("<p>Совпадений нет</p>" if search else "")}
    {upload}</section>"""
    location_page = ""
    if managing_locations:
        posted = query.get('_structure_data', {})
        def field(name, fallback):
            return posted.get(name, str(fallback))
        def region_value(loc):
            value = field(f'location_region_{loc["id"]}', loc['region_id'])
            return int(value) if value.isascii() and value.isdigit() and len(value) <= 10 else loc['region_id']
        region_forms = "".join(f'<div class="source"><label>Регион<input name="region_name_{region["id"]}" '
            f'required maxlength="250" value="{esc(field(f"region_name_{region["id"]}", region["name"]))}"></label></div>' for region in regions)
        region_add = render_form("stock_region_save",
            '<label>Новый регион<input name="name" required maxlength="250"></label>'
            '<button>Добавить регион</button>', "fields")
        def region_options(selected=None):
            return "".join(f'<option value="{region["id"]}"'
                           f'{" selected" if selected == region["id"] else ""}>{esc(region["name"])}'
                           f'{" (неактивен)" if not region["active"] else ""}</option>'
                           for region in regions if region["active"] or selected == region["id"])
        def location_options():
            return '<option value="">Выберите место хранения</option>' + "".join(
                f'<option value="{loc["id"]}">{esc(loc["name"])}</option>' for loc in locations)
        def kind_options(selected='unknown'):
            return ''.join(f'<option value="{key}"{" selected" if selected == key else ""}>{label}</option>'
                           for key, label in (('unknown', 'Не указан'), ('store', 'Магазин'), ('warehouse', 'Склад')))
        location_forms = "".join(
            f'<div class="source"><label>Короткое название<input name="location_name_{loc["id"]}" required maxlength="250" value="{esc(field(f"location_name_{loc["id"]}", loc["name"]))}"></label>'
            f'<label>Регион<select name="location_region_{loc["id"]}">{region_options(region_value(loc))}</select></label>'
            f'<label>Тип<select name="location_kind_{loc["id"]}">{kind_options(field(f"location_kind_{loc["id"]}", loc["kind"]))}</select></label>'
            f'<label>Состояние<select name="location_active_{loc["id"]}"><option value="1"{" selected" if field(f"location_active_{loc["id"]}", loc["active"]) == "1" else ""}>'
            f'Учитывается</option><option value="0"{" selected" if field(f"location_active_{loc["id"]}", loc["active"]) == "0" else ""}>'
            'Не учитывается</option></select></label></div>'
            for loc in locations)
        structure_fields = (f'<input type="hidden" name="revision" value="{esc(field("revision", stock_structure_revision(regions, locations)))}">'
                            f'<h3>Регионы</h3>{region_forms}<h3>Магазины и склады</h3>{location_forms}'
                            '<p><button>Сохранить все изменения</button></p>')
        location_add = render_form("stock_location_save",
            '<label>Новое место хранения<input name="name" required maxlength="250"></label>'
            f'<label>Регион<select name="region">{region_options()}</select></label>'
            f'<label>Тип<select name="kind">{kind_options()}</select></label>'
            '<input type="hidden" name="active" value="1"><button>Добавить место</button>', "fields")
        alias_rows = ''.join(f'<div class="source"><label>{esc(entry["source_name"])}'
            f'<select name="alias_{i}">{location_options()}</select></label></div>' for i, entry in enumerate(unknown_locations))
        alias_revision = rows_revision(unknown_locations, ('source_name',))
        aliases = render_form('stock_aliases_save_all', f'<input type="hidden" name="revision" value="{alias_revision}">'
                              + alias_rows + '<p><button>Связать выбранные названия</button></p>') if alias_rows else ''
        alias_add = render_form("stock_location_alias",
            '<label>Название из файла 1С<input name="name" required maxlength="250"></label>'
            f'<label>Место хранения<select name="location" required>{location_options()}</select></label>'
            '<button>Связать название</button>', "fields")
        location_page = ('<section><h2>Регионы и места хранения</h2>'
            '<p>Здесь можно добавить магазин или склад, изменить его регион и короткое название. '
            'Исходное название из 1С сохраняется для сопоставления. После изменения загрузите новый полный отчёт.</p>'
            f'{"<p class=error>Состав мест изменён. Требуется новый полный отчёт.</p>" if location_stale else ""}'
            f'{render_form("stock_structure_save_all", structure_fields)}'
            f'<h3>Добавить регион</h3>{region_add}<h3>Добавить место хранения</h3>{location_add}'
            '<h3>Неизвестные названия в отчёте</h3>'
            '<p>Свяжите название из 1С с существующим местом или добавьте новое выше. '
            'Неиспользуемые склады можно оставить без связи.</p>'
            f'{aliases or "<p>Новых названий нет.</p>"}{alias_add}</section>')
    inventory_page = ""
    match_page = ''
    if matching:
        if not match_product:
            match_page = '<section><h2>Сопоставление</h2><p>Товар не найден или удалён из запаса.</p></section>'
        else:
            items = []
            for candidate in match_rows[:40]:
                if candidate['linked'] or candidate['ignored']:
                    status = ('Уже связан: ' + candidate['linked']) if candidate['linked'] else 'В игноре'
                    action = esc(status)
                else:
                    action = render_form('match_bind',
                        f'<input type="hidden" name="product_id" value="{match_product["id"]}">'
                        f'<input type="hidden" name="article" value="{esc(candidate["article"])}">'
                        f'<input type="hidden" name="match_q" value="{esc(match_term)}">'
                        '<button class="quiet">Сопоставить</button>')
                items.append(f'<tr><td>{esc(candidate["article"])}</td><td>{esc(candidate["name"])}</td><td>{action}</td></tr>')
            manual_article = query.get('_match_article', '')
            manual_form = render_form('match_manual',
                f'<input type="hidden" name="product_id" value="{match_product["id"]}">'
                f'<input type="hidden" name="match_q" value="{esc(match_term)}">'
                f'<label>ID 1С<input name="article" required maxlength="250" autocomplete="off" value="{esc(manual_article)}"></label>'
                '<button>Сохранить сопоставление</button>', 'fields')
            match_page = (f'<section><h2>Сопоставление с 1С · {esc(match_product["name"])}</h2>'
                f'<p>ID ShopManager: {esc(match_product["watch_item"] or "не указан")}. Выберите товар из отчёта или введите ID 1С вручную.</p>'
                f'<h3>Ввести ID 1С вручную</h3><p class="sub">Можно указать ID товара, которого ещё не было в отчёте. Остатки появятся после его загрузки из 1С.</p>{manual_form}'
                f'<h3>Найти в отчёте 1С</h3>'
                f'<form method="get" class="search"><input type="hidden" name="match_item" value="{match_product["id"]}">'
                f'<label>Поиск по ID 1С или названию<input name="match_q" value="{esc(match_term)}" maxlength="120"></label>'
                '<button>Найти</button></form><div class="table"><table><thead><tr><th>ID 1С</th><th>Название из 1С</th><th>Действие</th></tr></thead>'
                f'<tbody>{"".join(items)}</tbody></table></div>'
                f'{"<p>Показаны первые 40 результатов. Уточните поиск.</p>" if len(match_rows) > 40 else ""}'
                f'{"<p>Совпадений нет. Проверьте поиск или введите ID 1С вручную выше.</p>" if not items else ""}</section>')
    if managing_inventory:
        product_posted = query.get('_inventory_data', {})
        added_id = query.get('inventory_added', [''])[0]
        added = next((p for p in inventory_products if str(p['id']) == added_id), None)
        feedback = (f'<p>Товар «{esc(added["name"])}» добавлен. '
                    f'{"ID 1С «" + esc(added["article"]) + "» сохранён, в том числе для будущих отчётов." if added["article"] else "ID 1С можно добавить позже."}</p>') if added else ''
        if query.get('inventory_saved') == ['1']:
            feedback = '<p>Изменения товаров сохранены.</p>'
        preferred_category = query.get('category_pref', ['appliances'])[0]
        if preferred_category not in {'appliances', 'parts'}:
            preferred_category = 'appliances'
        category_options = (f'<option value="appliances"{" selected" if preferred_category == "appliances" else ""}>Бытовая техника</option>'
                            f'<option value="parts"{" selected" if preferred_category == "parts" else ""}>Запчасти</option>')
        filter_kind = query.get("inventory_filter", [""])[0]
        if filter_kind not in {"", "unmatched", "linked", "ignored", "appliances", "parts"}:
            filter_kind = ""
        def matches_filter(row):
            if stock_search.casefold() not in (row["article"] + " " + row["name"] + " " + (row["product_name"] or "")).casefold():
                return False
            if filter_kind == "ignored":
                return bool(row["ignored"])
            if filter_kind and row["ignored"]:
                return False
            return (filter_kind == "" or (filter_kind == "unmatched" and row["product_id"] is None)
                    or (filter_kind == "linked" and row["product_id"] is not None)
                    or (filter_kind in {"appliances", "parts"} and row["product_id"] is not None
                        and row["category"] == filter_kind))
        selected_articles = [row for row in imported_articles if matches_filter(row)]
        page_input = query.get("stock_page", ["1"])[0]
        page_number = int(page_input) if page_input.isascii() and page_input.isdigit() and len(page_input) <= 6 else 1
        page_count = max(1, (len(selected_articles) + 39) // 40)
        page_number = min(max(1, page_number), page_count)
        displayed_articles = selected_articles[(page_number - 1) * 40:page_number * 40]
        product_options = "".join(f'<option value="{esc(p["name"])} · #{p["id"]}"></option>' for p in inventory_products)
        no_article = [p for p in inventory_products if not p["article"] and
                      stock_search.casefold() in (p["name"] + " " + (p["watch_item"] or "")).casefold()]
        unlinked_products = "".join(f'<li>{esc(p["name"])} · '
            f'{"Бытовая техника" if p["category"] == "appliances" else "Запчасти"}'
            f'{" · ID " + esc(p["watch_item"]) if p["watch_item"] else ""}</li>' for p in no_article)
        editable_products = [p for p in inventory_products if stock_search.casefold() in (p['name'] + ' ' + (p['article'] or '')).casefold()]
        product_editors = "".join(
            f'<div class="source"><label>Товар<input name="product_name_{p["id"]}" required maxlength="250" value="{esc(product_posted.get(f"product_name_{p["id"]}", p["name"]))}"></label>'
            f'<label>Раздел<select name="product_category_{p["id"]}"><option value="appliances"'
            f'{" selected" if product_posted.get(f"product_category_{p["id"]}", p["category"]) == "appliances" else ""}>Бытовая техника</option>'
            f'<option value="parts"{" selected" if product_posted.get(f"product_category_{p["id"]}", p["category"]) == "parts" else ""}>Запчасти</option></select></label>'
            f'<label>ID в мониторинге цен<input name="product_watch_{p["id"]}" maxlength="120" value="{esc(product_posted.get(f"product_watch_{p["id"]}", p["watch_item"] or ""))}" '
            f'{"readonly " if p["watch_item"] else ""}placeholder="Для связи с техникой"></label>'
            f'<label>ID 1С<input name="product_article_{p["id"]}" maxlength="250" value="{esc(product_posted.get(f"product_article_{p["id"]}", p["article"] or ""))}" placeholder="Можно указать заранее"></label>'
            '</div>' for p in editable_products)
        products_revision = rows_revision(editable_products, ('id', 'name', 'category', 'watch_item', 'article'))
        products_form = render_form('inventory_update_all',
            f'<input type="hidden" name="stock_q" value="{esc(stock_search)}">'
            f'<input type="hidden" name="revision" value="{esc(product_posted.get("revision", products_revision))}">{product_editors}'
            '<p class="sub">ID 1С можно указать до первого появления товара в отчёте. Чтобы снять существующую связь, используйте действие «Снять связь» в таблице.</p>'
            '<p><button>Сохранить все товары</button></p>') if product_editors else '<p>Товаров нет.</p>'
        manual_add = render_form("inventory_add",
            '<label>Название товара<input name="name" required maxlength="250"></label>'
            f'<label>Раздел<select name="category">{category_options}</select></label>'
            '<label>Артикул 1С, если известен<input name="article" maxlength="250"></label>'
            '<label>ID товара мониторинга, если связан<input name="watch_item" maxlength="120"></label>'
            '<button>Добавить товар</button>', "fields")
        row_html = []
        for article in displayed_articles:
            kind = ("Бытовая техника" if article["category"] == "appliances" else "Запчасти") if article["product_id"] else "Не сопоставлен"
            if article["ignored"]:
                kind = "В игноре" + (" · " + kind if article["product_id"] else "")
            product_label = " · " + esc(article["product_name"]) if article["product_name"] else ""
            expected = ('<span class="sub">Ожидает появления в отчёте 1С</span>'
                        if article['product_id'] and not article['in_report'] else '')
            bind = render_form("inventory_bind",
                f'<input type="hidden" name="article" value="{esc(article["article"])}">'
                f'<input type="hidden" name="stock_q" value="{esc(stock_search)}">'
                f'<input type="hidden" name="inventory_filter" value="{esc(filter_kind)}">'
                f'<input type="hidden" name="stock_page" value="{page_number}">'
                '<label>Найти товар в рабочем месте<input name="product" list="inventory-products" required '
                'placeholder="Название или #ID товара"></label>'
                '<label><input type="checkbox" name="replace" value="1"> Изменить существующие связи</label>'
                '<button class="quiet">Сопоставить</button>', "source")
            unbind = (render_form("inventory_unbind",
                f'<input type="hidden" name="article" value="{esc(article["article"])}">'
                f'<input type="hidden" name="stock_q" value="{esc(stock_search)}">'
                f'<input type="hidden" name="inventory_filter" value="{esc(filter_kind)}">'
                f'<input type="hidden" name="stock_page" value="{page_number}">'
                '<button class="quiet">Снять связь</button>') if article["product_id"] else "")
            create = (render_form("inventory_add",
                f'<input type="hidden" name="article" value="{esc(article["article"])}">'
                f'<input type="hidden" name="stock_q" value="{esc(stock_search)}">'
                f'<input type="hidden" name="inventory_filter" value="{esc(filter_kind)}">'
                f'<input type="hidden" name="stock_page" value="{page_number}">'
                f'<label>Новый товар<input name="name" required maxlength="250" value="{esc(article["name"])}"></label>'
                f'<label>Раздел<select name="category">{category_options}</select></label><button class="quiet">Добавить</button>', "source")
                if article["product_id"] is None and not article["ignored"] else "")
            row_html.append(f'<tr><td><input form="inventory-batch" type="checkbox" name="article" '
                f'value="{esc(article["article"])}" aria-label="Выбрать {esc(article["article"])}"></td>'
                f'<td>{esc(article["article"])}</td><td>{esc(article["name"] or "—")}</td>'
                f'<td>{esc(kind)}{product_label}{expected}</td>'
                f'<td><details class="mapping-actions"><summary>{"Изменить" if article["product_id"] else "Связать"}</summary>'
                f'{bind}{unbind}{create}</details></td></tr>')
        choices = (("", "Все"), ("unmatched", "Не сопоставлен"), ("linked", "Все сопоставленные"),
                   ("appliances", "Бытовая техника"), ("parts", "Запчасти"), ("ignored", "В игноре"))
        filter_options = "".join(f'<option value="{key}"{" selected" if filter_kind == key else ""}>{label}</option>' for key, label in choices)
        links = []
        for number, label in ((page_number - 1, "← Назад"), (page_number + 1, "Далее →")):
            if 1 <= number <= page_count:
                href = "?" + urllib.parse.urlencode({"manage_inventory": "1", "stock_q": stock_search,
                                                      "inventory_filter": filter_kind, "stock_page": number})
                links.append(f'<a href="{esc(href)}">{label}</a>')
        pagination = f'<p>Страница {page_number} из {page_count} · {" · ".join(links)}</p>'
        batch = (f'<form id="inventory-batch" method="post"><input type="hidden" name="token" value="{esc(csrf_token)}">'
                 f'<input type="hidden" name="stock_q" value="{esc(stock_search)}">'
                 f'<input type="hidden" name="inventory_filter" value="{esc(filter_kind)}">'
                 f'<input type="hidden" name="stock_page" value="{page_number}">'
                 '<button name="action" value="inventory_ignore">Добавить выбранные в игнор</button> '
                 '<button class="quiet" name="action" value="inventory_restore">Вернуть выбранные из игнора</button></form>')
        inventory_page = (f'<section><h2>Товары и сопоставления</h2>'
            f'{feedback}'
            '<p><a href="?add=1">Добавить товар из ShopManager или импортировать избранное</a></p>'
            f'<h3>Добавить товар вручную</h3>{manual_add}'
            '<p class="sub">Товар можно добавить без остатка и без связи с мониторингом цен.</p>'
            f'<details><summary>Товары без артикула · {len(no_article)}</summary>'
            f'<ul>{unlinked_products or "<li>Таких товаров нет.</li>"}</ul></details>'
            f'<details{" open" if product_posted else ""}><summary>Редактировать товары</summary>{products_form}</details>'
            f'<h3>Товары из 1С · {len(selected_articles)}</h3>'
            '<p class="sub">Свяжите ID 1С и название из отчёта с товаром рабочего места. '
            'Для техники товар рабочего места может быть связан с ID ShopManager; у запчастей такая связь не нужна.</p>'
            '<form method="get" class="search">'
            f'<input type="hidden" name="manage_inventory" value="1"><label>Поиск ID 1С или названия'
            f'<input name="stock_q" value="{esc(stock_search)}"></label><label>Состояние'
            f'<select name="inventory_filter">{filter_options}</select></label><button>Найти</button></form>'
            f'<datalist id="inventory-products">{product_options}</datalist>{pagination}{batch}'
            f'<div class="table"><table class="mapping-table"><thead><tr><th></th><th>ID 1С</th>'
            f'<th>Товар из 1С</th><th>Состояние</th><th>Связь</th></tr></thead>'
            f'<tbody>{"".join(row_html)}</tbody></table></div>'
            f'{"" if row_html else "<p>Позиций нет.</p>"}{pagination}</section>')
    stock_page = ""
    if managing_stock:
        upload_stock = render_form("import_stock",
            '<label>Полный отчёт 1С (.xlsx)<input type="file" name="workbook" accept=".xlsx" required></label>'
            '<button>Загрузить остатки</button>', "fields", multipart=True)
        options = "".join(
            f'<option value="{esc(row["name"])} · ID {esc(row["item"])}"></option>'
            for row in rows)
        displayed = [entry for entry in unmatched if stock_search.casefold() in
                     (entry["article"] + " " + entry["name"]).casefold()]
        page_input = query.get("stock_page", ["1"])[0]
        page_number = int(page_input) if page_input.isascii() and page_input.isdigit() and len(page_input) <= 6 else 1
        page_count = max(1, (len(displayed) + 39) // 40)
        page_number = min(max(1, page_number), page_count)
        entries = displayed[(page_number - 1) * 40:page_number * 40]
        forms = "".join(render_form("stock_bind",
            f'<input type="hidden" name="article" value="{esc(entry["article"])}">'
            f'<input type="hidden" name="stock_q" value="{esc(stock_search)}">'
            f'<input type="hidden" name="stock_page" value="{page_number}">'
            f'<label>{esc(entry["article"])} · {esc(entry["name"])}'
            '<input name="item" list="stock-products" required autocomplete="off" '
            'placeholder="Название или ID товара" aria-label="Найти товар для сопоставления"></label>'
            '<button>Сопоставить</button>', "source")
            for entry in entries)
        search_stock = (f'<form method="get" class="search"><input type="hidden" name="stocks" value="1">'
                        f'<label>Поиск артикула<input name="stock_q" value="{esc(stock_search)}"></label>'
                        '<button>Найти</button></form>')
        pagination = []
        for number, label in ((page_number - 1, "← Назад"), (page_number + 1, "Далее →")):
            if 1 <= number <= page_count:
                url = "?" + urllib.parse.urlencode({"stocks": "1", "stock_q": stock_search, "stock_page": number})
                pagination.append(f'<a href="{esc(url)}">{label}</a>')
        pages = f'<p>Страница {page_number} из {page_count} · {" · ".join(pagination)}</p>'
        imported = query.get("stock_imported", [""])[0]
        feedback = (f'<p class="add-feedback" role="status">Загружено артикулов: {esc(imported)}.</p>'
                    if imported.isdigit() else "")
        mail_panel = ""
        checked_at = MAIL_CHECK["checked"]
        checked_label = (datetime.fromtimestamp(checked_at + 3 * 3600, timezone.utc).strftime("%d.%m.%Y %H:%M:%S")
                         if checked_at else "ещё не проверялась")
        mail_host = OPTIONS.get('stock_imap_host', '').strip()
        mail_user = OPTIONS.get('stock_imap_user', '').strip()
        mail_scope = hashlib.sha256((mail_host.casefold() + '\0' + mail_user.casefold()).encode()).hexdigest()
        mail_sender = query.get('mail_sender', [''])[0].strip()[:200]
        mail_result = query.get('mail_result', ['all'])[0]
        if mail_result not in {'all', 'imported', 'rejected', 'other'}:
            mail_result = 'all'
        predicates = {'all': '', 'imported': ' AND imported=1',
                      'rejected': " AND imported=0 AND (status LIKE 'Не распознано:%' OR status LIKE 'Ошибка%')",
                      'other': " AND imported=0 AND status NOT LIKE 'Не распознано:%' AND status NOT LIKE 'Ошибка%'"}
        mail_where = ' WHERE scope=? AND instr(casefold_text(sender),?)>0' + predicates[mail_result]
        mail_page_input = query.get('mail_page', ['1'])[0]
        mail_page = int(mail_page_input) if mail_page_input.isascii() and mail_page_input.isdigit() and len(mail_page_input) <= 8 else 1
        with database() as db:
            total_mail = db.execute('SELECT count(*) FROM stock_mail_events' + mail_where,
                                    (mail_scope, mail_sender.casefold())).fetchone()[0]
            mail_pages = max(1, (total_mail + 19) // 20)
            mail_page = min(max(1, mail_page), mail_pages)
            saved_mail = [dict(r) for r in db.execute(
                'SELECT received,sender,subject,filename,status,imported,last_status FROM stock_mail_events' + mail_where
                + ' ORDER BY received DESC,updated DESC,validity DESC,uid DESC LIMIT 20 OFFSET ?',
                (mail_scope, mail_sender.casefold(), (mail_page - 1) * 20))]
        mail_rows = "".join(
            f'<tr><td>{datetime.fromtimestamp(row["received"] + 3 * 3600, timezone.utc):%d.%m.%Y %H:%M}</td>'
            f'<td>{esc(row["sender"])}</td><td>{esc(row["subject"])}</td>'
            f'<td>{esc(row["filename"] or "—")}</td><td>{esc(("Уже загружено · " + row["status"]) if row["imported"] and row["last_status"] == "Уже загружено" else row["status"])}</td></tr>'
            for row in saved_mail)
        check_button = render_form("check_stock_mail", '<button class="quiet">Проверить почту сейчас</button>')
        review_form = ''
        if not editor:
            review_on = stock_mail_review_only()
            revision = rows_revision([{'review': int(review_on)}], ('review',))
            review_form = render_form('stock_mail_review_save',
                f'<input type="hidden" name="revision" value="{esc(revision)}">'
                f'<label><input type="checkbox" name="review" value="1"{" checked" if review_on else ""}> '
                'Требовать ручной проверки писем с остатками</label> '
                '<button>Сохранить режим</button>')
            review_form += ('<p class="sub">В этом режиме проверьте письмо в почте и загрузите файл вручную. '
                            'При возврате к автоимпорту ожидавшие письма могут быть загружены автоматически. '
                            'Режим не проверяет подлинность отправителя.</p>')
        mail_options = ''.join(f'<option value="{key}"{" selected" if mail_result == key else ""}>{label}</option>' for key, label in
            (('all', 'Все письма'), ('imported', 'Загруженные'), ('rejected', 'Не распознаны / ошибка'), ('other', 'Остальные')))
        mail_filter = (f'<form method="get" class="fields"><input type="hidden" name="stocks" value="1">'
                       f'<label>Отправитель<input name="mail_sender" value="{esc(mail_sender)}" placeholder="Адрес или его часть"></label>'
                       f'<label>Результат<select name="mail_result">{mail_options}</select></label><button>Показать</button></form>')
        mail_navigation = []
        for number, label in ((mail_page - 1, '← Назад'), (mail_page + 1, 'Далее →')):
            if 1 <= number <= mail_pages:
                url = '?' + urllib.parse.urlencode({'stocks': '1', 'mail_sender': mail_sender,
                                                   'mail_result': mail_result, 'mail_page': number}) + '#mail-log'
                mail_navigation.append(f'<a href="{esc(url)}">{label}</a>')
        mail_pagination = f'<p>Писем: {total_mail} · Страница {mail_page} из {mail_pages}' + (f' · {" · ".join(mail_navigation)}' if mail_navigation else '') + '</p>'
        mail_panel = ('<h3>Почта: отчёты об остатках</h3>'
                      f'<p>Последняя проверка: {checked_label}. {esc(MAIL_CHECK["status"])}</p>'
                      '<p class="sub">Проверка может загрузить новый подходящий отчёт. '
                      'На странице показано до 20 писем; журнал хранится 90 дней. '
                      'Адрес отправителя и тема сами по себе не подтверждают подлинность письма.</p>'
                      f'{check_button}{review_form}<div id="mail-log">{mail_filter}{mail_pagination}</div><div class="table"><table><thead><tr><th>Получено</th>'
                      '<th>Отправитель</th><th>Тема</th><th>Файл отчёта</th><th>Результат</th></tr></thead>'
                      f'<tbody>{mail_rows}</tbody></table></div>')
        structure_link = ('<p><a href="?manage_inventory=1">Товары и сопоставления</a>'
                          ' · <a href="?locations=1">Регионы, магазины и склады</a></p>')
        stale_notice = ('<p class="error">Состав мест хранения изменён. Загрузите полный отчёт заново.</p>'
                        if location_stale else "")
        zero_notice = (f'<p class="error">В последнем отчёте остаток стал нулевым у {stock_zeroed_warning} ранее ненулевых артикулов. '
                       'Проверьте полноту отчёта 1С.</p>' if stock_zeroed_warning else '')
        source_label = {'mail': 'почта', 'manual': 'ручная загрузка'}.get(stock_import_source, 'источник не указан')
        source_info = ''
        if stock_checked:
            loaded_time = datetime.fromtimestamp(stock_checked, stock_delivery.MINSK).strftime('%d.%m.%Y %H:%M:%S')
            received_info = (f' · письмо получено {datetime.fromtimestamp(stock_source_received, stock_delivery.MINSK):%d.%m.%Y %H:%M:%S}'
                             if stock_import_source == 'mail' and stock_source_received else '')
            source_info = f'<p class="sub">Последний импорт: {loaded_time} · {source_label}{received_info}.</p>'
        stock_page = (f'<section><h2>Остатки 1С</h2>{feedback}{structure_link}{stale_notice}{zero_notice}{source_info}'
                      '<p>Загрузите полный отчёт. Для сопоставленных товаров, отсутствующих в нём, остаток считается нулевым.</p>'
                      f'{upload_stock}{mail_panel}</section>')
    back_url = watch_return_url(query.get('return', [''])[0], item) if item and 'return' in query else '?#watchlist'
    navigation = "" if on_dashboard else (f'<p><a href="{esc(inventory_views.stock_url("appliances"))}">← К сводному запасу</a></p>' if source_stock else f'<p><a href="{esc(back_url)}">← К списку наблюдения</a></p>')
    if choosing and selected:
        card_url = esc("?" + urllib.parse.urlencode({"item": item}) + "#product-details")
        navigation = f'<p><a href="{card_url}">← К карточке товара</a></p>'
    add_link = '<a class="quiet primary-link" href="?stocks=1">Остатки 1С</a>' if on_dashboard else ""
    content = dashboard
    if item:
        content = chooser or history
    elif managing_shops:
        content = shop_settings
    elif adding_product:
        content = add_page
    elif managing_stock:
        content = stock_page
    elif managing_locations:
        content = location_page
    elif managing_inventory:
        content = inventory_page
    elif managing_settings:
        content = settings_page
    elif managing_prices:
        content = price_section
    elif matching:
        content = match_page
    elif stock_category:
        selected_product = next((p for p in stock_snapshot['products'] if str(p['id']) == stock_product), None)
        preview_id = query.get('norm_preview', [''])[0]
        if preview_id:
            content = norm_preview_view(preview_id, csrf_token, stock_category, csrf_token)
        elif selected_product:
            stock_change_rows = ''.join(f'<li>{esc(datetime.fromtimestamp(c["changed"], stock_delivery.MINSK).strftime("%d.%m.%Y %H:%M"))} · {esc(c["actor"])} · {esc(c["field"])}: {esc(c["old_value"] or "—")} → {esc(c["new_value"] or "—")}</li>' for c in stock_changes)
            stock_change_view = f'<details><summary>История изменений</summary><p class="sub">История ведётся с момента установки обновления. Показаны последние 100 изменений.</p><ul>{stock_change_rows or "<li>Изменений пока нет</li>"}</ul></details>'
            content = inventory_views.detail(selected_product, stock_category, render_form, query.get('_norm_submitted')) + inventory_price_card + stock_change_view
        else:
            content = inventory_views.summary(stock_snapshot, stock_category, query, csrf_token)
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8">
    {favicon_link()}
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Монитор закупок</title><style>
    *{{box-sizing:border-box}} body{{margin:0;background:#f1f5f4;color:#182d28;font:16px system-ui,sans-serif}}
    main{{max-width:1840px;margin:auto;padding:clamp(12px,2vw,32px)}}
    header{{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap}}
    h1{{font-size:clamp(30px,5vw,48px);margin:0;letter-spacing:-.045em}} h2{{margin:0 0 16px;font-size:21px}}
    p{{line-height:1.5}} header p,.sub{{color:#526761}} .sub{{display:block;font-size:14px}}
    section,details{{background:white;border:1px solid #dce6e3;border-radius:16px;margin-top:18px;padding:20px}}
    .fields,.source,.search{{display:flex;flex-wrap:wrap;align-items:end;gap:12px}} .source{{padding:12px 0;border-bottom:1px solid #edf1ef}}
    .source label{{flex:1 1 210px}} .fields label{{flex:1 1 155px}} label{{display:block;font-size:14px}}
    .fields.established-filters label{{flex:1 1 125px;min-width:0}}
    .price-filter-group{{flex:1 1 125px;min-width:0;font-size:14px}}
    .price-filter-title{{display:block;margin-bottom:4px}}
    .price-filter{{position:relative;margin:0;padding:0;border:0;background:transparent}}
    .price-filter>summary{{display:block;cursor:pointer;font-weight:400;border:1px solid #a9bcb5;border-radius:8px;
      padding:10px 28px 10px 10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;position:relative}}
    .price-filter>summary::-webkit-details-marker{{display:none}}
    .price-filter>summary::after{{content:'▾';position:absolute;right:10px}}
    .price-filter-panel{{position:absolute;z-index:40;right:0;top:calc(100% + 4px);width:min(300px,calc(100vw - 32px));
      max-height:70vh;max-height:70dvh;overflow:auto;padding:14px;background:white;border:1px solid #a9bcb5;border-radius:8px;box-shadow:0 6px 20px #0002}}
    .price-filter-panel p{{margin:10px 0 6px}} .price-filter-bounds{{display:grid;grid-template-columns:1fr 1fr;gap:8px}}
    input,select,button,textarea{{font:inherit;padding:9px 12px;border:1px solid #a9bcb5;border-radius:8px}}
    textarea{{display:block;width:100%;margin-top:5px;resize:vertical}}
    input{{display:block;width:100%;margin-top:5px}} button{{background:#124c3c;color:white;border-color:#124c3c;cursor:pointer}}
    input[type=checkbox]{{display:inline-block;width:auto;margin:0 6px 0 0}}
    .quiet{{color:#124c3c;background:white;border-color:#a9bcb5}} a{{color:#075840;font-weight:600}}
    .product-summary{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,170px),1fr));
      gap:1px;margin:16px 0 20px;background:#dce6e3;border:1px solid #dce6e3;border-radius:8px;overflow:hidden}}
    .product-summary div{{padding:10px 12px;background:#f7faf9;overflow-wrap:anywhere}}
    .product-summary dt{{font-size:14px;font-weight:650;margin-bottom:5px}}
    .product-summary dd{{margin:0;white-space:pre-line}}
    .header-actions{{display:flex;align-items:center;gap:12px;flex-wrap:wrap}}
    .primary-link{{background:#124c3c;color:white;border:1px solid #124c3c;border-radius:8px;
      padding:9px 12px;text-decoration:none}}
    .primary-link:hover{{background:#075840}}
    .settings-link{{font-size:24px;line-height:1;text-decoration:none;padding:6px 10px}}
    .table{{overflow:auto}} table{{border-collapse:collapse;width:100%;text-align:left}}
    td,th{{border-bottom:1px solid #edf1ef;padding:11px;white-space:nowrap}} th{{font-size:14px}}
    summary{{cursor:pointer;font-weight:650}} .error{{color:#9b2828}}
    .matches{{list-style:none;padding:0}} .matches li{{display:flex;flex-wrap:wrap;gap:14px;align-items:center;margin:8px 0}}
    .search{{margin-top:16px}}
    .add-feedback{{padding:10px 12px;background:#e1f2e9;border-radius:8px}}
    .signal{{display:inline-block;padding:4px 8px;border-radius:6px;background:#e1f2e9;color:#164e38}}
    .signal-2{{background:#fff0cf;color:#704600}} .signal-3{{background:#e8eff9;color:#234566}}
    .watch-table{{min-width:1300px;table-layout:auto;font-variant-numeric:tabular-nums}}
    .watch-scroll{{max-height:70vh;max-height:70dvh}}
    .established-table{{width:100%;min-width:1150px;table-layout:fixed;font-variant-numeric:tabular-nums}}
    .established-table th,.established-table td{{padding:8px;white-space:normal;overflow-wrap:anywhere;vertical-align:middle}}
    .established-table thead th{{position:sticky;top:0;z-index:2;background:#f7faf9;box-shadow:inset 0 -1px #dce6e3}}
    .established-table tr:hover td{{background:#f7faf9}}
    .stock-summary{{width:max-content;min-width:100%;font-variant-numeric:tabular-nums}}
    .stock-summary th,.stock-summary td{{white-space:nowrap;min-width:0;vertical-align:middle;padding:6px 8px}}
    .stock-summary .location-heading{{text-align:center;white-space:nowrap;max-width:240px;overflow:hidden;text-overflow:ellipsis}}
    .stock-summary thead .stock-subheading{{top:32px}}
    .stock-summary thead th{{position:sticky;top:0;z-index:2;background:#f7faf9}}
    .stock-summary .fixed-product{{position:sticky;left:40px;z-index:1;min-width:200px;background:white}}
    .stock-summary thead .fixed-product{{z-index:3;background:#f7faf9}}
    .stock-summary .deficit{{color:#9b2828;font-weight:700}}
    .watch-table thead th{{position:sticky;top:0;z-index:1;background:#f7faf9;
      box-shadow:inset 0 -1px #dce6e3}}
    .watch-table th,.watch-table td{{padding:10px 8px;white-space:normal;overflow-wrap:anywhere;vertical-align:middle}}
    .watch-table th:first-child{{min-width:185px}}
    .watch-table tr:hover td{{background:#f7faf9}}
    .watch-table td.note{{white-space:pre-wrap}}
    .watch-table tr[id]{{scroll-margin-top:55px}}
    .comment-overlay{{display:none;position:fixed;inset:0;z-index:1000;background:rgba(0,0,0,.52);
      padding:20px;align-items:center;justify-content:center;overflow:auto}}
    .comment-overlay:target,.comment-overlay.visible{{display:flex}}
    .comment-dialog{{width:min(100%,560px);background:white;border-radius:14px;padding:24px;
      box-shadow:0 12px 40px rgba(0,0,0,.25)}}
    .comment-dialog textarea{{min-height:120px}}
    .modal-actions{{display:flex;align-items:center;gap:16px;margin-top:16px}}
    .watch-table td:last-child button{{padding:5px 6px;font-size:14px}}
    .watch-table td:last-child .remove-icon{{background:transparent;color:#aa2929;border:0;font-size:22px;line-height:1}}
    .mapping-table td,.mapping-table th{{padding:5px 8px;white-space:normal;vertical-align:middle}}
    .mapping-table td:first-child{{width:35px}} .mapping-table td:nth-child(2){{white-space:nowrap}}
    .mapping-actions{{margin:0;padding:4px 8px;border-radius:6px;min-width:100px}}
    .price-trend{{font-weight:750}} .price-trend.down{{color:#16724e}} .price-trend.up{{color:#a72932}}
    .watch-bar label{{min-width:0}}
    .watch-bar select{{display:block;width:100%;margin-top:5px}}
    #watch-filters{{position:sticky;top:0;z-index:20;background:white;padding:8px 0 1px}}
    .watch-search{{display:grid;grid-template-columns:minmax(160px,1fr) minmax(0,5fr);align-items:start;gap:8px 12px}}
    .watch-search>label{{min-width:0}}
    .watch-mobile-filters{{display:block;min-width:0;margin:0;padding:0;border:0}}
    .watch-mobile-filters>summary{{display:none}}
    .watch-bar{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,130px),1fr));gap:12px;align-items:end}}
    .watch-submit{{margin-bottom:12px;align-items:center}}
    .watch-extra{{padding:4px 0 0;border:0;margin:0}}
    .watch-extra .fields{{margin-top:10px}} .watch-extra select{{display:block;width:100%;margin-top:5px}}
    .watch-js .watch-submit button{{display:none}}
    #watch-export[aria-disabled=true]{{opacity:.45;cursor:wait}}
    .watch-top{{position:fixed;right:20px;bottom:20px;z-index:30;width:44px;height:44px;padding:0;
      border:0;border-radius:50%;font-size:26px;line-height:1;background:rgba(18,76,60,.72);color:white}}
    .watch-top:hover,.watch-top:focus-visible{{background:#124c3c}}
    @media(max-width:1000px){{.watch-bar{{grid-template-columns:repeat(3,minmax(0,1fr))}}}}
    @media(max-width:600px){{section,details{{padding:12px}}
      .price-filter{{padding:0}} .price-filter-panel{{position:fixed;top:25%;left:12px;right:12px;width:auto}}
      .watch-js #watch-filters{{max-height:60dvh;overflow-y:auto}}
      .watch-search{{display:flex;flex-wrap:wrap}}
      .watch-search>label{{flex:1 1 155px}}
      .watch-mobile-filters{{flex:1 0 100%}}
      .watch-js .watch-mobile-filters{{display:block;flex:0 0 auto;padding:0;border:0;margin:0}}
      .watch-js .watch-mobile-filters>summary{{display:block;padding:9px 12px;border:1px solid #a9bcb5;border-radius:8px}}
      .watch-js .watch-mobile-filters[open]{{flex:1 0 100%}}
      .watch-js .watch-mobile-filters[open]>.watch-bar{{margin-top:10px}}
      .watch-bar{{grid-template-columns:repeat(2,minmax(0,1fr))}}
      .watch-js .watch-extra{{margin-top:10px}}
    }}
    h1 a{{color:inherit;text-decoration:none;font-weight:inherit}} h1 a:hover{{text-decoration:underline}}
    .model-options{{margin:14px 0;max-height:24rem;overflow:auto;border:1px solid #dce6e3}}
    .model-option{{display:grid;grid-template-columns:auto 1fr auto;gap:12px;align-items:center;
      padding:10px;border-bottom:1px solid #edf1ef;cursor:pointer}}
    .model-option input{{width:auto;margin:0}} .model-actions{{display:flex;flex-wrap:wrap;gap:12px;margin-top:12px}}
    .price-charts{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,22rem),1fr));
      gap:24px;align-items:start}}
    .purchase-chart{{position:relative;aspect-ratio:2;max-width:36rem;
      margin:12px 4px 8px;background:repeating-linear-gradient(to bottom,#dce6e3 0 1px,transparent 1px 25%);
      box-shadow:inset 0 -1px #dce6e3}}
    .chart-line,.chart-point{{position:absolute;background:#126451}}
    .chart-line{{height:2px;transform-origin:left center;margin-top:-1px;pointer-events:none}}
    .chart-gap{{background:repeating-linear-gradient(to right,#126451 0 4px,transparent 4px 8px)}}
    .chart-point{{width:7px;height:7px;border-radius:50%;transform:translate(-50%,-50%)}}
    .chart-point::before{{content:"";position:absolute;inset:-5px}}
    .chart-point:hover,.chart-point:focus{{z-index:1;outline:2px solid #126451;outline-offset:2px}}
    .chart-tooltip{{display:none;position:absolute;bottom:calc(100% + 8px);left:50%;
      transform:translateX(-50%);width:max-content;max-width:min(16rem,70vw);overflow-wrap:anywhere;
      pointer-events:none;background:#182d28;
      color:white;border-radius:6px;padding:5px 8px;font-size:13px;font-variant-numeric:tabular-nums}}
    .chart-point:hover .chart-tooltip,.chart-point:focus .chart-tooltip{{display:block}}
    .chart-start .chart-tooltip{{left:0;transform:none}}
    .chart-end .chart-tooltip{{left:auto;right:0;transform:none}}
    .chart-dates{{display:flex;justify-content:space-between;max-width:36rem;color:#526761;font-size:14px}}
    .chart-values{{padding:10px 14px;margin-top:10px}}
    .supplier-day{{margin-top:8px;padding:10px 14px}}
    .supplier-day[open] .table{{margin-top:8px}}
    .history-period{{margin-top:8px;padding:10px 14px}}
    </style><main><header><div><h1><a href="?">Монитор закупок</a></h1></div>
    <div class="header-actions"><a class="quiet primary-link" href="?stock_view=appliances">Запас техники</a>
    <a class="quiet primary-link" href="?stock_view=parts">Запас запчастей</a><a class="quiet primary-link" href="?set_prices=1">Установленные цены</a>{registry_link}{add_link}{sync_button}
    <a href="?settings=1" class="quiet settings-link" aria-label="Загрузка и настройки" title="Загрузка и настройки">⚙</a></div></header>
    {navigation}{problem}{zeroing_alert}{form_problem if item else ""}
    {content}
    </main><script>{COMMENT_SCRIPT}</script><script>{WATCH_SCRIPT}</script><script>{NAME_SCRIPT}</script></html>"""


class Handler(BaseHTTPRequestHandler):
    editor = False
    csrf_token = TOKEN

    def handle(self):
        # A browser or proxy can disconnect while a response is being sent.
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def verify_request(self):
        if os.getenv("HA_INGRESS") == "1" and self.client_address[0] != "172.30.32.2":
            self.send_error(403)
            return False
        return True

    def log_message(self, *args):
        pass

    def render(self, query, error="", status=200, addition=None):
        try:
            pref = SimpleCookie(self.headers.get('Cookie', '')).get('inventory_category')
            pref = pref.value if pref else ''
        except CookieError:
            pref = ''
        chosen = getattr(self, 'inventory_category_choice', '')
        if chosen in {'appliances', 'parts'}:
            query['category_pref'] = [chosen]
        elif pref in {'appliances', 'parts'}:
            query.setdefault('category_pref', [pref])
        content = page(query, error, addition, editor=self.editor, csrf_token=self.csrf_token).encode("utf-8")
        self.send_response(status)
        if chosen in {'appliances', 'parts'}:
            self.send_header('Set-Cookie', f'inventory_category={chosen}; Max-Age=31536000; Path=/; SameSite=Lax' + ('; Secure' if self.editor else ''))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if self.editor:
            self.send_header("Content-Security-Policy", "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
                             f"script-src 'sha256-{COMMENT_SCRIPT_HASH}' 'sha256-{WATCH_SCRIPT_HASH}' 'sha256-{NAME_SCRIPT_HASH}'; connect-src 'self'; "
                             "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        if self.verify_request():
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if query.get('orderable_export') == ['appliances']:
                with database() as db:
                    snapshot = inventory_norms.stock_snapshot(db, 'appliances', int(OPTIONS.get('stock_max_age_hours') or 72))
                try:
                    content = stock_export.orderable_workbook(snapshot)
                except ValueError as exc:
                    self.render({'stock_view': ['appliances']}, str(exc), 400)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
                self.send_header('Content-Disposition', 'attachment; filename="appliances-to-order.xlsx"')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            if query.get('norm_template') in (['appliances'], ['parts']):
                category = query['norm_template'][0]
                template_id = secrets.token_hex(24)
                with database() as db:
                    db.execute('DELETE FROM norm_excel_templates WHERE created<?', (int(time.time()) - 90 * 86400,))
                    baseline = norm_excel.snapshot(db, category)
                    content = norm_excel.workbook(baseline, template_id)
                    db.execute('INSERT INTO norm_excel_templates VALUES(?,?,?,?)',
                        (template_id, category, json.dumps(baseline, ensure_ascii=False), int(time.time())))
                self.send_response(200)
                self.send_header('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
                self.send_header('Content-Disposition', f'attachment; filename="stock-norms-{category}.xlsx"')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            if query.get('stock_export') in (['appliances'], ['parts']):
                category = query['stock_export'][0]
                with database() as db:
                    snapshot = inventory_norms.stock_snapshot(db, category, int(OPTIONS.get('stock_max_age_hours') or 72))
                    if category == 'appliances':
                        enrich_stock_prices(db, snapshot)
                content = stock_export.workbook(snapshot, category)
                self.send_response(200)
                self.send_header('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
                self.send_header('Content-Disposition', f'attachment; filename="stock-{category}.xlsx"')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            if query.get("export") == ["xlsx"]:
                with database() as db:
                    rows, _ = watch_view(results(db, include_local=True), query)
                content = watch_workbook(rows)
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                self.send_header("Content-Disposition", 'attachment; filename="purchase-watchlist.xlsx"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            self.render(query)

    def do_POST(self):
        global LAST_ERROR
        if not self.verify_request():
            return
        AUDIT_CONTEXT.actor = getattr(self, 'actor', 'Home Assistant')
        data = {}
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if self.headers.get_content_type() == "multipart/form-data":
                self.upload_workbook(length)
                return
            if not 0 < length <= 2 * 1024 * 1024:
                self.send_error(413)
                return
            pairs = urllib.parse.parse_qsl(self.rfile.read(length).decode(),
                                          keep_blank_values=True, max_num_fields=10000)
            data = dict(pairs)
            token = data.get("token", "").encode("utf-8")
            if not secrets.compare_digest(token, self.csrf_token.encode("ascii")):
                self.send_error(403)
                return
            action = data.get("action")
            if self.editor and action == "logout":
                self.logout()
                return
            if self.editor and action not in EDITOR_ACTIONS:
                self.send_error(403)
                return
            if action in ('certificate_confirm', 'certificate_unlink', 'certificate_resolve'):
                product = data.get('product_id', '')
                with database() as db:
                    db.execute('BEGIN IMMEDIATE')
                    snapshot, current = certificates_v2.load_view(db, options=OPTIONS)
                    if action == 'certificate_resolve':
                        watch = resolve_certificate(db, product, data.get('old_url', ''), data.get('document_id', ''),
                                                    AUDIT_CONTEXT.actor, snapshot, current, data.get('lookup', ''))
                    else:
                        watch = change_certificate(db, product, data.get('url', ''), action,
                            AUDIT_CONTEXT.actor, snapshot, current, data.get('lookup', ''))
                query = {'item': watch} if watch else {'stock_view': 'appliances', 'stock_item': product}
                if watch and data.get('return'):
                    query['return'] = data['return'][:2000]
                self.send_response(303)
                self.send_header('Location', '?' + urllib.parse.urlencode(query) + '#certificates')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                return
            if action == 'inventory_watch_attach':
                product = data.get('product_id', '')
                item = data.get('watch_item', '').strip()
                with database() as db:
                    db.execute('BEGIN IMMEDIATE')
                    attach_product_watch(db, product, item, data.get('revision', ''), AUDIT_CONTEXT.actor)
                self.render({'item': [item]})
                return
            if action == 'manual_purchase_save':
                product = data.get('product_id', '')
                category = data.get('category', '')
                with database() as db:
                    db.execute('BEGIN IMMEDIATE')
                    save_manual_purchase(db, product, category, data.get('manual_price', ''), AUDIT_CONTEXT.actor)
                self.render({'stock_view': [category], 'stock_item': [product]})
                return
            if action == 'price_mail_rule_save':
                sender = data.get('price_mail_sender', '').strip()
                subject = data.get('price_mail_subject', '').strip()
                if len(sender) > 254 or (sender and (parseaddr(sender)[1] != sender or '@' not in sender)):
                    raise FormError('Укажите корректный адрес отправителя или оставьте поле пустым.')
                if not subject or len(subject) > 200:
                    raise FormError('Укажите часть темы письма длиной до 200 символов.')
                with database() as db:
                    db.executemany('INSERT OR REPLACE INTO settings VALUES(?,?)',
                                   [('price_mail_sender', sender), ('price_mail_subject', subject)])
                OPTIONS.update(price_mail_sender=sender, price_mail_subject=subject)
                self.render({'set_prices': ['1'], 'price_settings': ['1'], 'price_rule_saved': ['1']})
                return
            if action == 'check_price_mail':
                if not LOCK.acquire(blocking=False):
                    self.render({'set_prices': ['1'], 'price_settings': ['1']}, 'Уже выполняется фоновая задача.', 409)
                    return
                try:
                    try:
                        poll_price_mail()
                    except Exception:
                        pass
                finally:
                    LOCK.release()
                self.render({'set_prices': ['1'], 'price_settings': ['1']})
                return
            if action == 'watch_note_save':
                item_id = data.get('item', '').strip()
                note = data.get('note', '').strip()
                if not item_id or len(item_id) > 120 or len(note) > 500:
                    raise FormError('Проверьте товар и комментарий: не более 500 символов.')
                with database() as db:
                    db.execute('BEGIN IMMEDIATE')
                    current = db.execute('SELECT coalesce(n.note,\'\') AS note FROM watch w LEFT JOIN watch_notes n ON n.item=w.item WHERE w.item=?', (item_id,)).fetchone()
                    if not current:
                        raise FormError('Товар больше не находится в списке наблюдения.')
                    revision = data.get('revision', '')
                    if not re.fullmatch(r'[0-9a-f]{64}', revision) or not hmac.compare_digest(revision, note_revision(current['note'])):
                        raise FormError('Комментарий изменился в другом окне. Ваш текст сохранён в форме: скопируйте его, обновите страницу и сравните изменения.')
                    db.execute('REPLACE INTO watch_notes(item,note) VALUES(?,?)', (item_id, note))
                    log_watch_changes(db, item_id, getattr(self, 'actor', 'Home Assistant'), {'note': current['note']}, {'note': note})
                self.send_response(303)
                self.send_header('Location', watch_return_url(data.get('return', ''), item_id))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                return
            if action == 'norm_import_apply':
                category, preview_id = data.get('category', ''), data.get('preview', '')
                if category not in {'appliances', 'parts'} or not re.fullmatch(r'[0-9a-f]{48}', preview_id):
                    raise FormError('Предпросмотр не найден.')
                try:
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        preview = db.execute('SELECT * FROM norm_excel_previews WHERE id=? AND owner=? AND category=? AND created>=?',
                            (preview_id, hashlib.sha256(self.csrf_token.encode()).hexdigest(), category,
                             int(time.time()) - 3600)).fetchone()
                        if not preview:
                            raise FormError('Предпросмотр истёк или уже применён. Загрузите файл ещё раз.')
                        baseline, changes = json.loads(preview['baseline']), json.loads(preview['changes'])
                        norm_excel.apply(db, baseline, changes)
                        db.execute('DELETE FROM norm_excel_previews WHERE id=?', (preview_id,))
                except ValueError as exc:
                    raise FormError(str(exc)) from None
                self.render({'stock_view': [category], 'norm_imported': [str(len(changes))]})
                return
            if action == 'roles_save_all':
                save_source_roles(data)
                self.render({'settings': ['1']})
                return
            if action == 'stock_mail_review_save':
                if not LOCK.acquire(blocking=False):
                    raise FormError('Проверка почты или обновление уже выполняется. Попробуйте ещё раз.')
                try:
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        stored = db.execute("SELECT value FROM settings WHERE key='stock_mail_review_only'").fetchone()
                        current = stock_mail_review_only(stored['value']) if stored else stock_mail_review_only()
                        expected = rows_revision([{'review': int(current)}], ('review',))
                        if not hmac.compare_digest(data.get('revision', ''), expected):
                            raise FormError('Режим обработки почты изменился в другом окне. Обновите страницу.')
                        value = '1' if data.get('review') == '1' else '0'
                        db.execute("REPLACE INTO settings VALUES('stock_mail_review_only',?)", (value,))
                    OPTIONS['stock_mail_review_only'] = value
                finally:
                    LOCK.release()
                self.render({'stocks': ['1']})
                return
            if action == 'alert_resolve':
                kind, destination, alert_item, outcome, attempt_id = (data.get(key, '') for key in ('kind', 'destination', 'item', 'outcome', 'attempt_id'))
                if (kind not in {'goal', 'stock', 'digest'} or outcome not in {'sent', 'retry'} or not destination
                        or not alert_item or not re.fullmatch(r'[0-9a-f]{32}', attempt_id)):
                    raise FormError('Уведомление не найдено.')
                if not finish_alerts(kind, destination, [alert_item], outcome,
                                     expected_attempt=attempt_id, required_status='uncertain'):
                    raise FormError('Уведомление уже обработано.')
                self.render({'settings': ['1']})
                return
            if action == 'notification_types_save':
                with NOTIFICATION_SETTINGS_LOCK:
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        stored = dict(db.execute("SELECT key,value FROM settings WHERE key IN ('goal_alerts_enabled','stock_alerts_enabled')"))
                        current = [{'goal': int(enabled_value(stored.get('goal_alerts_enabled', OPTIONS.get('goal_alerts_enabled', True)))),
                                   'stock': int(enabled_value(stored.get('stock_alerts_enabled', OPTIONS.get('stock_alerts_enabled', False))))}]
                        expected = rows_revision(current, ('goal', 'stock'))
                        if not hmac.compare_digest(data.get('revision', ''), expected):
                            raise FormError('Настройки уведомлений изменились в другом окне. Обновите страницу.')
                        values = {'goal_alerts_enabled': '1' if data.get('goal') == '1' else '0',
                                  'stock_alerts_enabled': '1' if data.get('stock') == '1' else '0'}
                        db.executemany('REPLACE INTO settings VALUES(?,?)', values.items())
                    OPTIONS.update(values)
                self.render({'settings': ['1']})
                return
            if action == 'shops_save_all':
                save_market_shops(data)
                self.render({'shops': ['1']})
                return
            if action == 'stock_reports_save_all':
                try:
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        settings_rows = db.execute('SELECT * FROM stock_report_settings ORDER BY category').fetchall()
                        revision = data.get('revision', '')
                        keys = ('category', 'enabled', 'days', 'at_time', 'chat', 'topic')
                        if not re.fullmatch(r'[0-9a-f]{64}', revision) or not hmac.compare_digest(revision, rows_revision(settings_rows, keys)):
                            raise FormError('Расписания изменились в другом окне. Обновите страницу.')
                        for setting in settings_rows:
                            cat = setting['category']
                            raw_days = [v for k, v in pairs if k == f'day_{cat}']
                            topic = data.get(f'topic_{cat}', '').strip()
                            if any(not x.isascii() or not x.isdigit() or len(x) > 1 for x in raw_days) or (topic and (not topic.isascii() or not topic.isdigit() or len(topic) > 18)):
                                raise FormError('Проверьте дни недели и номер темы.')
                            days = sorted(set(int(x) for x in raw_days))
                            enabled = data.get(f'enabled_{cat}') == '1'
                            at_time, chat = data.get(f'time_{cat}', ''), data.get(f'chat_{cat}', '').strip()
                            topic_value = int(topic) if topic else None
                            old = (bool(setting['enabled']), json.loads(setting['days']), setting['at_time'], setting['chat'], setting['topic'])
                            if (enabled, days, at_time, chat, topic_value) != old:
                                stock_delivery.save_settings(db, cat, enabled, days, at_time, chat, topic_value, time.time())
                except ValueError as exc:
                    raise FormError(str(exc)) from None
                self.render({'settings': ['1']})
                return
            if action == 'stock_report_settings':
                raw_days = [v for k, v in pairs if k == 'day']
                topic = data.get('topic', '').strip()
                if any(not x.isascii() or not x.isdigit() or len(x) > 1 for x in raw_days) or (topic and (not topic.isascii() or not topic.isdigit() or len(topic) > 18)):
                    raise FormError('Проверьте дни недели и номер темы.')
                try:
                    with database() as db:
                        stock_delivery.save_settings(db, data.get('category'), data.get('enabled') == '1',
                            [int(x) for x in raw_days], data.get('time', ''), data.get('chat', ''),
                            int(topic) if topic else None, time.time())
                except ValueError as exc:
                    raise FormError(str(exc)) from None
                self.render({'settings': ['1']})
                return
            if action == 'stock_report_retry':
                ident = data.get('id', '')
                if not ident.isascii() or not ident.isdigit() or len(ident) > 18:
                    raise FormError('Выберите отправку.')
                with database() as db:
                    changed = db.execute("UPDATE stock_report_outbox SET status='pending',next_attempt=0,error='',updated=? WHERE id=? AND status IN ('failed','uncertain')", (int(time.time()), int(ident))).rowcount
                if not changed:
                    raise FormError('Отправка уже обработана или не найдена.')
                self.render({'settings': ['1']})
                return
            if action == "sync":
                query = {key: [data[key]] for key in ("item", "choose", "model_q", "shops", "add", "q")
                         if key in data}
                if not LOCK.acquire(blocking=False):
                    self.render(query, "Уже выполняется фоновая задача.", 409)
                    return
                try:
                    LAST_ERROR = sync()
                finally:
                    LOCK.release()
                self.render(query)
                return
            if action == "check_stock_mail":
                if not LOCK.acquire(blocking=False):
                    self.render({"stocks": ["1"]}, "Уже выполняется фоновая задача.", 409)
                    return
                try:
                    try:
                        poll_stock_mail()
                    except Exception:
                        pass  # The safe explanation is shown in MAIL_CHECK.
                finally:
                    LOCK.release()
                self.render({"stocks": ["1"]})
                return
            if action in {'match_bind', 'match_manual'}:
                product = data.get('product_id', '')
                article = data.get('article', '').strip()
                if not product.isascii() or not product.isdigit() or len(product) > 10 or not article or len(article) > 250:
                    raise FormError('Укажите ID 1С длиной до 250 символов.')
                try:
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        valid = db.execute('''SELECT p.watch_item FROM inventory_products p
                            LEFT JOIN inventory_archived ar ON ar.product_id=p.id
                            WHERE p.id=? AND p.category='appliances' AND ar.product_id IS NULL''', (int(product),)).fetchone()
                        candidate = db.execute('''SELECT 1 FROM stock_articles s
                            LEFT JOIN inventory_ignored i ON i.article=s.article
                            WHERE s.article=? AND i.article IS NULL''', (article,)).fetchone()
                        if not valid or (action == 'match_bind' and not candidate):
                            raise inventory.InventoryError('Товар или позиция 1С больше недоступны. Обновите страницу.')
                        if db.execute('SELECT 1 FROM inventory_ignored WHERE article=?', (article,)).fetchone():
                            raise inventory.InventoryError('Этот ID 1С находится в игноре. Сначала уберите его из игнора в разделе «Товары и сопоставления».')
                        old_stock = db.execute('SELECT item FROM stock_bindings WHERE article=?', (article,)).fetchone()
                        if old_stock and old_stock['item'] != valid['watch_item']:
                            raise inventory.InventoryError('Этот ID 1С уже связан с другим товаром.')
                        inventory.bind_article(db, article, int(product))
                except inventory.InventoryError as exc:
                    raise FormError(str(exc)) from None
                self.render({'stock_view': ['appliances'], 'stock_item': [product]})
                return
            if action in {'inventory_archive_products', 'inventory_restore_products'}:
                category = data.get('category', '')
                selected = [value for key, value in pairs if key == 'product_id']
                if any(not x.isascii() or not x.isdigit() or len(x) > 10 for x in selected):
                    raise FormError('Выберите товары.')
                try:
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        inventory.archive_products(db, [int(x) for x in selected], category,
                            archived=action == 'inventory_archive_products')
                except inventory.InventoryError as exc:
                    raise FormError(str(exc)) from None
                self.render({'stock_view': [category], 'archived': ['1'] if action == 'inventory_restore_products' else ['0']})
                return
            if action == 'stock_structure_save_all':
                stock_structure_save_all(data)
                self.render({'locations': ['1']})
                return
            if action == 'stock_aliases_save_all':
                with database() as db:
                    db.execute('BEGIN IMMEDIATE')
                    unknown = db.execute('SELECT source_name FROM stock_unknown_locations ORDER BY source_name').fetchall()
                    revision = data.get('revision', '')
                    if not re.fullmatch(r'[0-9a-f]{64}', revision) or not hmac.compare_digest(revision, rows_revision(unknown, ('source_name',))):
                        raise FormError('Список названий изменился в другом окне. Обновите страницу.')
                    changed = False
                    for i, entry in enumerate(unknown):
                        raw = data.get(f'alias_{i}', '')
                        if not raw:
                            continue
                        if not raw.isascii() or not raw.isdigit() or len(raw) > 10 or not db.execute('SELECT 1 FROM stock_locations WHERE id=?', (int(raw),)).fetchone():
                            raise FormError('Выберите существующее место хранения.')
                        name, ident = entry['source_name'], int(raw)
                        old = db.execute('SELECT location_id FROM stock_location_aliases WHERE source_name=?', (name,)).fetchone()
                        if old and old['location_id'] != ident:
                            raise FormError('Название уже связано с другим местом хранения.')
                        db.execute('INSERT OR IGNORE INTO stock_location_aliases VALUES (?,?)', (name, ident))
                        db.execute('DELETE FROM stock_unknown_locations WHERE source_name=?', (name,))
                        changed |= not bool(old)
                    if changed and state(db, 'stock_checked'):
                        db.execute("INSERT OR REPLACE INTO state VALUES ('stock_locations_stale',1)")
                self.render({'locations': ['1']})
                return
            if action == 'inventory_update_all':
                term = data.get('stock_q', '').strip()[:120]
                try:
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        all_products = inventory_product_rows(db)
                        products = [p for p in all_products if term.casefold() in (p['name'] + ' ' + (p['article'] or '')).casefold()]
                        revision = data.get('revision', '')
                        keys = ('id', 'name', 'category', 'watch_item', 'article')
                        if not re.fullmatch(r'[0-9a-f]{64}', revision) or not hmac.compare_digest(revision, rows_revision(products, keys)):
                            raise FormError('Список товаров изменился в другом окне. Обновите страницу.')
                        for p in products:
                            ident = p['id']
                            name = data.get(f'product_name_{ident}')
                            category = data.get(f'product_category_{ident}')
                            requested = data.get(f'product_watch_{ident}', '').strip()
                            article = data.get(f'product_article_{ident}', p['article'] or '').strip()
                            if name is None or category is None:
                                raise FormError('Не все товары переданы. Обновите страницу и повторите.')
                            if len(article) > 250:
                                raise FormError('ID 1С должен быть не длиннее 250 символов.')
                            if article and article != (p['article'] or ''):
                                existing = db.execute('SELECT product_id FROM inventory_links WHERE article=?', (article,)).fetchone()
                                stock_link = db.execute('SELECT item FROM stock_bindings WHERE article=?', (article,)).fetchone()
                                if (existing and existing['product_id'] != ident) or (stock_link and stock_link['item'] != p['watch_item']):
                                    raise FormError(f'ID 1С {article} уже связан с другим товаром.')
                                inventory.bind_article(db, article, ident, replace=True)
                            if name.strip() != p['name'] or category != p['category']:
                                update_inventory_product(db, ident, name, category, AUDIT_CONTEXT.actor)
                            if requested and requested != (p['watch_item'] or ''):
                                inventory.attach_watch(db, ident, requested)
                                inventory_norms.sync_legacy(db, ident)
                except inventory.InventoryError as exc:
                    raise FormError(str(exc)) from None
                self.render({'manage_inventory': ['1'], 'stock_q': [term], 'inventory_saved': ['1']})
                return
            if action in {"stock_region_save", "stock_location_save", "stock_location_alias"}:
                stock_structure_change(data, action)
                self.render({"locations": ["1"]})
                return
            if action == "inventory_norm_save_all":
                product = data.get('product_id', '')
                category = data.get('category', '')
                if not product.isascii() or not product.isdigit() or len(product) > 10 or category not in {'appliances', 'parts'}:
                    raise FormError('Выберите товар.')
                if len({key for key, _ in pairs}) != len(pairs):
                    raise FormError('Повторяющиеся поля формы.')
                try:
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        current_owner = db.execute('SELECT watch_item FROM inventory_products WHERE id=? AND category=?', (int(product), category)).fetchone()
                        if not current_owner:
                            raise ValueError('Товар не найден.')
                        return_item = data.get('return_item', '')
                        if return_item and current_owner['watch_item'] != return_item:
                            raise ValueError('Связь с мониторингом изменилась. Обновите карточку.')
                        current = next((p for p in inventory_norms.stock_snapshot(db, category, int(OPTIONS.get('stock_max_age_hours') or 72))['products']
                                        if p['id'] == int(product)), None)
                        revision = data.get('revision', '')
                        if current is None or not re.fullmatch(r'[0-9a-f]{64}', revision) or not hmac.compare_digest(revision, inventory_norms.norm_revision(current)):
                            raise ValueError('Нормативы или места хранения изменились в другом окне. Ваш ввод показан ниже: скопируйте его, обновите карточку и проверьте перед сохранением.')
                        regions = {}
                        for row in db.execute('SELECT id FROM stock_regions WHERE active=1'):
                            ident = row['id']
                            if f'mode_{ident}' not in data or f'region_value_{ident}' not in data:
                                raise ValueError('Список регионов изменился. Обновите карточку товара.')
                            locations = {r['id']: data[f'loc_{r["id"]}'] for r in db.execute(
                                'SELECT id FROM stock_locations WHERE region_id=? AND active=1', (ident,))
                                if f'loc_{r["id"]}' in data}
                            expected = {r['id'] for r in db.execute('SELECT id FROM stock_locations WHERE region_id=? AND active=1', (ident,))}
                            if set(locations) != expected:
                                raise ValueError('Список мест хранения изменился. Обновите карточку товара.')
                            regions[ident] = {'mode': data[f'mode_{ident}'], 'value': data[f'region_value_{ident}'], 'locations': locations}
                        inventory_norms.save_all_regions(db, int(product), regions)
                except ValueError as exc:
                    raise FormError(str(exc)) from None
                self.render({'item': [return_item], 'norm_edit': ['1']} if return_item else {'stock_view': [category], 'stock_item': [product]})
                return
            if action == "inventory_norm_save":
                product = data.get('product_id', '')
                region = data.get('region_id', '')
                category = data.get('category', '')
                if (not product.isascii() or not product.isdigit() or len(product) > 10 or
                        not region.isascii() or not region.isdigit() or len(region) > 10 or
                        category not in {'appliances', 'parts'}):
                    raise FormError('Выберите товар и регион.')
                values = {}
                for key, value in pairs:
                    if key.startswith('loc_'):
                        ident = key[4:]
                        if not ident.isascii() or not ident.isdigit() or len(ident) > 10 or int(ident) in values:
                            raise FormError('Некорректное место хранения.')
                        values[int(ident)] = value
                try:
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        if not db.execute('SELECT 1 FROM inventory_products WHERE id=? AND category=?',
                                          (int(product), category)).fetchone():
                            raise ValueError('Товар не найден.')
                        inventory_norms.save_region(db, int(product), int(region), data.get('mode'),
                                                    data.get('region_value'), values)
                except ValueError as exc:
                    raise FormError(str(exc)) from None
                self.render({'stock_view': [category], 'stock_item': [product]})
                return
            if action in {"inventory_add", "inventory_update", "inventory_bind", "inventory_unbind", "inventory_ignore", "inventory_restore"}:
                try:
                    with database() as db:
                        db.execute("BEGIN IMMEDIATE")
                        if action == "inventory_add":
                            requested = data.get('watch_item', '').strip()
                            product = inventory.add_product(db, data.get("name"), data.get("category"),
                                                            None, data.get("article"))
                            if requested:
                                inventory.attach_watch(db, product, requested)
                                inventory_norms.sync_legacy(db, product)
                            self.inventory_category_choice = data.get('category', '')
                        elif action == "inventory_update":
                            product = data.get("product_id", "")
                            if not product.isascii() or not product.isdigit() or len(product) > 10:
                                raise inventory.InventoryError("Выберите товар из списка.")
                            update_inventory_product(db, int(product), data.get("name"), data.get("category"), AUDIT_CONTEXT.actor)
                            requested = data.get('watch_item', '').strip()
                            current = db.execute('SELECT watch_item FROM inventory_products WHERE id=?', (int(product),)).fetchone()
                            if requested and requested != (current['watch_item'] or ''):
                                inventory.attach_watch(db, int(product), requested)
                                inventory_norms.sync_legacy(db, int(product))
                        elif action == "inventory_bind":
                            product = data.get("product", "").rsplit(" · #", 1)[-1].strip()
                            if not product.isascii() or not product.isdigit() or len(product) > 10:
                                raise inventory.InventoryError("Выберите товар из списка.")
                            inventory.bind_article(db, data.get("article"), int(product),
                                                   replace=data.get("replace") == "1")
                        elif action == "inventory_unbind":
                            inventory.unbind_article(db, data.get("article", ""))
                        else:
                            selected = [value for key, value in pairs if key == "article"]
                            inventory.set_ignored(db, selected, ignored=action == "inventory_ignore")
                except inventory.InventoryError as exc:
                    raise FormError(str(exc)) from None
                destination = {"manage_inventory": ["1"], "stock_q": [data.get("stock_q", "")],
                               "inventory_filter": [data.get("inventory_filter", "")],
                               "stock_page": [data.get("stock_page", "1")]}
                if action == 'inventory_add':
                    destination['inventory_added'] = [str(product)]
                self.render(destination)
                return
            else:
                created = self.change(data, action)
            if action == "add":
                query = {"q": [data["q"]]} if data.get("q") else {}
                self.render(query, addition=(data["item"].strip(), created))
            elif action == "watch":
                self.send_response(303)
                self.send_header("Location", watch_return_url(data.get('return', ''), data.get('item', '')) if data.get('return') else '?')
                self.end_headers()
            elif action in {"model_bind", "model_clear", "model_missing"}:
                self.render({"item": [data["item"].strip()], "choose": ["1"],
                             "model_q": [data.get("model_q", "")]})
            elif action == "market_shop":
                self.render({"shops": ["1"]})
            elif action == "stock_bind":
                self.render({"stocks": ["1"], "stock_q": [data.get("stock_q", "")],
                             "stock_page": [data.get("stock_page", "1")]})
            elif action in {"stock_norms", "stock_unbind"}:
                self.render({"item": [data["item"].strip()]})
            else:
                self.render({})
        except FormError as exc:
            query = {}
            if data.get('action') in {'price_mail_rule_save', 'check_price_mail'}:
                query['set_prices'] = ['1']
                query['price_settings'] = ['1']
                if data.get('action') == 'price_mail_rule_save':
                    query['_price_rule_data'] = data
            if data.get('action') == 'watch_note_save':
                safe = watch_return_url(data.get('return', ''), data.get('item', ''))
                query.update(urllib.parse.parse_qs(urllib.parse.urlsplit(safe).query, keep_blank_values=True))
                query['_comment_data'] = data
            if data.get('action') == 'watch':
                query['_watch_data'] = data
                query['return'] = [data.get('return', '')]
            if data.get('action') in {'stock_report_settings', 'stock_report_retry', 'stock_reports_save_all', 'notification_types_save', 'alert_resolve'}:
                query['settings'] = ['1']
                if data.get('action') == 'stock_reports_save_all':
                    query['_reports_data'] = data
                    query['_reports_pairs'] = pairs
            if data.get('action') == 'roles_save_all':
                query['settings'] = ['1']
                query['_roles_data'] = data
            if data.get('action') == 'shops_save_all':
                query['shops'] = ['1']
                query['_shops_data'] = data
            if data.get('action') in {'match_bind', 'match_manual'}:
                query['match_item'] = [data.get('product_id', '')]
                query['match_q'] = [data.get('match_q', '')]
                if data.get('action') == 'match_manual':
                    query['_match_article'] = data.get('article', '')
            if data.get("action") == "market_shop":
                query["shops"] = ["1"]
            if data.get("action") in {"stock_region_save", "stock_location_save", "stock_location_alias", "stock_structure_save_all", "stock_aliases_save_all"}:
                query["locations"] = ["1"]
                if data.get('action') == 'stock_structure_save_all':
                    query['_structure_data'] = data
            if data.get("action") in {"inventory_add", "inventory_update", "inventory_bind", "inventory_unbind", "inventory_ignore", "inventory_restore"}:
                query["manage_inventory"] = ["1"]
                query["stock_q"] = [data.get("stock_q", "")]
                query["inventory_filter"] = [data.get("inventory_filter", "")]
                query["stock_page"] = [data.get("stock_page", "1")]
            if data.get('action') == 'inventory_update_all':
                query['manage_inventory'] = ['1']
                query['stock_q'] = [data.get('stock_q', '')]
                query['_inventory_data'] = data
            if data.get('action') in {'inventory_norm_save', 'inventory_norm_save_all'}:
                query['stock_view'] = [data.get('category', '')]
                query['stock_item'] = [data.get('product_id', '')]
                if data.get('action') == 'inventory_norm_save_all':
                    query['_norm_submitted'] = data
            if data.get('action') == 'manual_purchase_save':
                query['stock_view'] = [data.get('category', '')]
                query['stock_item'] = [data.get('product_id', '')]
            if data.get('action') == 'inventory_watch_attach':
                query['stock_view'] = ['appliances']
                query['stock_item'] = [data.get('product_id', '')]
                query['watch_match_q'] = [data.get('watch_item', '')]
                query['watch_choice'] = [data.get('watch_item', '')]
            if data.get('action') in ('certificate_confirm', 'certificate_unlink', 'certificate_resolve'):
                query['stock_view'] = ['appliances']
                query['stock_item'] = [data.get('product_id', '')]
            if data.get('action') == 'norm_import_apply':
                query['stock_view'] = [data.get('category', '')]
            if data.get("action") == "stock_bind":
                query["stocks"] = ["1"]
                query["stock_q"] = [data.get("stock_q", "")]
                query["stock_page"] = [data.get("stock_page", "1")]
            if data.get('action') == 'stock_mail_review_save':
                query['stocks'] = ['1']
            if data.get("action") == "add":
                query["add_error"] = ["1"]
            if data.get("q"):
                query["q"] = [data["q"]]
            elif data.get("action") == "add":
                query["add_id"] = [data.get("item", "")]
                query["add_name"] = [data.get("name", "")]
            elif data.get("item") and data.get("action") not in {"stock_bind", "watch_note_save", "alert_resolve"}:
                query["item"] = [data["item"]]
                if data.get("action") in {"model_bind", "model_clear", "model_missing"}:
                    query["choose"] = ["1"]
                    query["model_q"] = [data.get("model_q", "")]
            self.render(query, str(exc), 400)
        except (ValueError, KeyError, sqlite3.Error, OSError) as exc:
            self.render({}, f"Операция не выполнена ({type(exc).__name__}).", 400)
        except Exception as exc:
            self.render({}, f"Данные не обработаны ({type(exc).__name__}).", 502)

    def upload_workbook(self, length):
        try:
            if not 0 < length <= IMPORT_LIMIT + 4096:
                raise FormError("Размер файла Excel должен быть не больше 5 МБ.")
            content_type = self.headers["Content-Type"].encode("ascii")
            message = BytesParser(policy=email_policy).parsebytes(
                b"Content-Type: " + content_type + b"\r\n\r\n" + self.rfile.read(length))
            if not message.is_multipart():
                raise FormError("Не удалось получить файл Excel.")
            fields = {part.get_param("name", header="content-disposition"): part
                      for part in message.iter_parts()
                      if part.get_content_disposition() == "form-data"}
            payload = {name: part.get_payload(decode=True) for name, part in fields.items()}
            if not secrets.compare_digest(payload.get("token") or b"", self.csrf_token.encode("ascii")):
                self.send_error(403)
                return
            action = payload.get("action")
            if action not in (b"import_xlsx", b"import_stock", b'norm_import_preview'):
                self.send_error(400)
                return
            entry = fields.get("workbook")
            raw = payload.get("workbook")
            if not entry or not (entry.get_filename() or "").lower().endswith(".xlsx") or not raw:
                raise FormError("Выберите выгрузку ShopManager в формате .xlsx.")
            if len(raw) > IMPORT_LIMIT:
                raise FormError("Размер файла Excel должен быть не больше 5 МБ.")
            if action == b'norm_import_preview':
                category = (payload.get('category') or b'').decode('utf-8', 'replace')
                if category not in {'appliances', 'parts'}:
                    raise FormError('Выберите раздел запаса.')
                try:
                    with database() as db:
                        def lookup(ident):
                            row = db.execute('SELECT baseline FROM norm_excel_templates WHERE id=? AND category=? AND created>=?',
                                (ident, category, int(time.time()) - 90 * 86400)).fetchone()
                            return json.loads(row['baseline']) if row else None
                        _, baseline, changes = norm_excel.parse(raw, lookup)
                        if baseline['category'] != category:
                            raise ValueError('Этот файл относится к другому разделу запаса.')
                        conflicts = norm_excel.check_current(db, baseline, changes)
                        if conflicts:
                            raise ValueError('Нормативы изменились после выгрузки: ' + '; '.join(conflicts[:20]) + '. Скачайте новый шаблон.')
                        db.execute('DELETE FROM norm_excel_previews WHERE created<?', (int(time.time()) - 3600,))
                        preview_id = secrets.token_hex(24)
                        db.execute('INSERT INTO norm_excel_previews VALUES(?,?,?,?,?,?)',
                            (preview_id, hashlib.sha256(self.csrf_token.encode()).hexdigest(), category,
                             json.dumps(baseline, ensure_ascii=False), json.dumps(changes, ensure_ascii=False), int(time.time())))
                except ValueError as exc:
                    raise FormError(str(exc)) from None
                self.render({'stock_view': [category], 'norm_preview': [preview_id]})
            elif action == b"import_stock":
                count = import_stock(raw)
                self.render({"stocks": ["1"], "stock_imported": [str(count)]})
            else:
                counts = import_xlsx(raw)
                self.render({"import_result": counts})
        except FormError as exc:
            view = ({'stock_view': [locals().get('category', 'parts')]} if locals().get('action') == b'norm_import_preview'
                    else {"stocks": ["1"]} if locals().get("action") == b"import_stock" else {"add_error": ["1"]})
            self.render(view, str(exc), 400)

    def change(self, data, action):
        if action == "settings":
            self.save_settings(data)
            return
        with database() as db:
            if action == "market_shop":
                shop, hidden = data.get("shop", ""), data.get("hidden")
                if hidden == "0":
                    db.execute("DELETE FROM hidden_market_shops WHERE shop=?", (shop,))
                elif hidden == "1" and db.execute(
                    "SELECT 1 FROM market WHERE shop=? LIMIT 1", (shop,)
                ).fetchone():
                    db.execute("INSERT OR IGNORE INTO hidden_market_shops VALUES(?)", (shop,))
                else:
                    raise FormError("Магазин отсутствует в текущей выгрузке.")
                return
            if action == "role" and data.get("role") in {"unassigned", "supplier", "ignored"}:
                db.execute("UPDATE sources SET role=? WHERE id=? AND role<>'parser'",
                           (data["role"], data["source"]))
                return
            item = data.get("item", "").strip()
            if action == "stock_bind" and " · ID " in item:
                item = item.rsplit(" · ID ", 1)[1].strip()
            if not 0 < len(item) <= 120:
                raise FormError("Введите ID товара длиной до 120 символов.")
            if action == "stock_bind":
                article = data.get("article", "")
                if not db.execute("SELECT 1 FROM stock_articles WHERE article=?", (article,)).fetchone():
                    raise FormError("Артикул отсутствует в текущем отчёте.")
                if not db.execute("SELECT 1 FROM watch WHERE item=?", (item,)).fetchone():
                    raise FormError("Выберите товар из списка наблюдения.")
                if db.execute("SELECT 1 FROM stock_bindings WHERE item=? AND article<>?", (item, article)).fetchone():
                    raise FormError("У товара уже есть сопоставленный артикул. Сначала снимите его в карточке.")
                inventory.synchronize_legacy(db)
                product = db.execute("SELECT id FROM inventory_products WHERE watch_item=?", (item,)).fetchone()
                try:
                    inventory.bind_article(db, article, product["id"])
                except inventory.InventoryError as exc:
                    raise FormError(str(exc)) from None
            elif action == "stock_unbind":
                linked = db.execute("SELECT article FROM stock_bindings WHERE item=?", (item,)).fetchone()
                if linked:
                    inventory.unbind_article(db, linked["article"])
            elif action == "stock_norms":
                if not db.execute("SELECT 1 FROM watch WHERE item=?", (item,)).fetchone():
                    raise FormError("Товар не найден.")
                values = [data.get(key, "").strip() for key in ("minsk", "gomel", "mogilev")]
                if any(value and (not value.isascii() or not value.isdigit() or int(value) > 100000000)
                       for value in values):
                    raise FormError("Нормативы должны быть целыми неотрицательными числами.")
                inventory.synchronize_legacy(db)
                inventory_norms.migrate_legacy(db)
                product = db.execute("SELECT id FROM inventory_products WHERE watch_item=?", (item,)).fetchone()
                current = next((p for p in inventory_norms.stock_snapshot(db, 'appliances')['products']
                                if p['id'] == product['id']), None)
                by_code = {r['code']: r['norm'] for r in current['regions'] if r['code']} if current else {}
                modes = {r['code']: r['mode'] for r in current['regions'] if r['code']} if current else {}
                previous = [by_code.get(code) for code in ('minsk', 'gomel', 'mogilev')]
                for code, value, old in zip(("minsk", "gomel", "mogilev"), values, previous):
                    if (int(value) if value else None) == old:
                        continue
                    if modes.get(code) == 'locations':
                        raise FormError('Для региона выбраны нормативы мест хранения. Откройте общий редактор нормативов и выберите режим явно.')
                    region = db.execute("SELECT region_id FROM stock_legacy_regions WHERE code=?", (code,)).fetchone()
                    if region:
                        inventory_norms.save_region(db, product["id"], region["region_id"], 'region', value, {})
            elif action == "remove":
                inventory.synchronize_legacy(db)
                db.execute("UPDATE inventory_products SET watch_item=NULL WHERE watch_item=?", (item,))
                db.execute("DELETE FROM watch WHERE item=?", (item,))
                db.execute("DELETE FROM goal_alerts WHERE item=?", (item,))
                db.execute("DELETE FROM stock_goal_alerts WHERE item=?", (item,))
                db.execute("DELETE FROM stock_bindings WHERE item=?", (item,))
                db.execute("DELETE FROM market_links WHERE item=?", (item,))
                db.execute("DELETE FROM market_missing WHERE item=?", (item,))
                db.execute("DELETE FROM watch_notes WHERE item=?", (item,))
                db.execute("DELETE FROM watch_metadata WHERE item=?", (item,))
            elif action == "add":
                existing = db.execute("SELECT name FROM watch WHERE item=?", (item,)).fetchone()
                if existing:
                    return False
                name = data.get("name", "").strip()
                if len(name) > 120:
                    raise FormError("Название должно быть не длиннее 120 символов.")
                if not name and not db.execute("SELECT 1 FROM product_names WHERE item=?", (item,)).fetchone():
                    raise FormError("Для этого ID нет названия в каталоге. Введите название товара.")
                created = db.execute("INSERT OR IGNORE INTO watch(item,name) VALUES(?,?)", (item, name)).rowcount == 1
                inventory.synchronize_legacy(db)
                inventory_norms.migrate_legacy(db)
                return created
            elif action in {"model_bind", "model_clear", "model_missing"}:
                if not db.execute("SELECT 1 FROM watch WHERE item=?", (item,)).fetchone():
                    raise FormError("Сначала добавьте товар к отслеживанию.")
                if action == "model_bind":
                    title = data.get("market_title", "")
                    if not db.execute("SELECT 1 FROM market WHERE title=?", (title,)).fetchone():
                        raise FormError("Выберите строку из текущей выгрузки CSV.")
                    db.execute("REPLACE INTO market_links VALUES(?,?)", (item, title))
                    db.execute("DELETE FROM market_missing WHERE item=?", (item,))
                else:
                    db.execute("DELETE FROM market_links WHERE item=?", (item,))
                    if action == "model_missing":
                        db.execute("INSERT OR IGNORE INTO market_missing VALUES(?)", (item,))
                    else:
                        db.execute("DELETE FROM market_missing WHERE item=?", (item,))
            elif action == "watch":
                db.execute('BEGIN IMMEDIATE')
                current = db.execute('''SELECT w.name,w.target,w.target_type,coalesce(n.note,'') AS note
                    FROM watch w LEFT JOIN watch_notes n ON n.item=w.item WHERE w.item=?''', (item,)).fetchone()
                revision = data.get('revision', '')
                if not current or not re.fullmatch(r'[0-9a-f]{64}', revision) or not hmac.compare_digest(
                        revision, watch_revision(item, current['name'], current['target'], current['target_type'], current['note'])):
                    raise FormError('Карточка изменилась в другом окне. Ваш ввод показан ниже: скопируйте его, обновите карточку и сравните изменения.')
                name = data.get("name", "").strip()
                target = data.get("target", "").strip()
                target_type = data.get("target_type", "buy")
                value = money(target)
                note = data.get("note")
                if note is not None and len(note.strip()) > 500:
                    raise FormError("Комментарий должен быть не длиннее 500 символов.")
                if len(name) > 120 or target_type not in TARGET_TYPES or (target and value is None):
                    raise FormError("Проверьте название, тип и значение цели.")
                if target_type == "gap_percent" and value is not None and value > 10000:
                    raise FormError("Процент цели должен быть не больше 100.")
                old_values = {key: current[key] for key in ('name', 'target', 'target_type', 'note')}
                new_values = {'name': name, 'target': value, 'target_type': target_type,
                              'note': note.strip() if note is not None else current['note']}
                log_watch_changes(db, item, getattr(self, 'actor', 'Home Assistant'), old_values, new_values)
                db.execute("REPLACE INTO watch(item,name,target,target_type) VALUES(?,?,?,?)",
                           (item, name, value, target_type))
                if name:
                    db.execute('UPDATE inventory_products SET name=? WHERE watch_item=?', (name, item))
                if note is not None:
                    db.execute("REPLACE INTO watch_notes VALUES(?,?)", (item, note.strip()))
            else:
                raise ValueError("Unknown action")

    def save_settings(self, data):
        values = {key: data.get(key, "").strip() for key in URL_KEYS}
        for value in values.values():
            if not value:
                continue
            try:
                url = urllib.parse.urlsplit(value)
                if url.scheme == "https" and url.hostname and not url.username and not url.password:
                    continue
            except ValueError:
                pass
            raise FormError("Укажите полную HTTPS-ссылку на источник.")
        with LOCK:
            with database() as db:
                for key, state_key in (("competitor_url", "market_checked"), ("catalog_url", "catalog_checked")):
                    if values[key] != OPTIONS.get(key, ""):
                        db.execute("DELETE FROM state WHERE key=?", (state_key,))
                db.executemany("REPLACE INTO settings VALUES(?,?)", values.items())
            OPTIONS.update(values)


def check_editor_login(name, digest, credentials, now=None):
    """Rate-limit each account independently, including across application restarts."""
    now = int(time.time()) if now is None else now
    key = hashlib.sha256(name.encode()).hexdigest()
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM editor_login_failures WHERE updated<?', (now - 7 * 86400,))
        today = datetime.fromtimestamp(now, stock_delivery.MINSK).strftime('%Y-%m-%d')
        oldest = datetime.fromtimestamp(now - 7 * 86400, stock_delivery.MINSK).strftime('%Y-%m-%d')
        db.execute('DELETE FROM editor_login_events WHERE day<?', (oldest,))
        row = db.execute('SELECT * FROM editor_login_failures WHERE account_hash=?', (key,)).fetchone()
        if row and row['blocked_until'] > now:
            db.execute("INSERT INTO editor_login_events VALUES(?, 'blocked', 1) ON CONFLICT(day,result) DO UPDATE SET count=count+1", (today,))
            return 'blocked'
        valid = any(secrets.compare_digest(digest, entry) for entry in credentials)
        if valid:
            db.execute('DELETE FROM editor_login_failures WHERE account_hash=?', (key,))
            return 'ok'
        count = row['failures'] + 1 if row and now - row['window_start'] < 900 else 1
        start = row['window_start'] if row and now - row['window_start'] < 900 else now
        blocked = now + 300 if count >= 5 else 0
        db.execute('INSERT OR REPLACE INTO editor_login_failures VALUES(?,?,?,?,?)', (key, count, start, blocked, now))
        db.execute("INSERT INTO editor_login_events VALUES(?, 'invalid', 1) ON CONFLICT(day,result) DO UPDATE SET count=count+1", (today,))
        db.execute('DELETE FROM editor_login_failures WHERE account_hash IN '
                   '(SELECT account_hash FROM editor_login_failures ORDER BY updated DESC LIMIT -1 OFFSET 5000)')
        return 'invalid'


class EditorHandler(Handler):
    editor = True
    proxy_ip = None
    credentials = ()

    def allowed_proxy(self):
        if self.client_address[0] != self.proxy_ip:
            self.send_error(403)
            return False
        return True

    def cookie(self, name):
        try:
            entry = SimpleCookie(self.headers.get("Cookie", "")).get(name)
        except CookieError:
            return ""
        return entry.value if entry else ""

    def set_cookie(self, name, value, age):
        self.send_header("Set-Cookie", f"{name}={value}; Max-Age={age}; Path=/; Secure; HttpOnly; SameSite=Strict")

    def verify_request(self):
        if not self.allowed_proxy():
            return False
        session_id = self.cookie(EDITOR_SESSION)
        if session_id:
            self.session_hash = hashlib.sha256(session_id.encode()).hexdigest()
            with database() as db:
                session = db.execute("SELECT csrf, account_tag FROM editor_sessions WHERE id_hash=? AND expires>?",
                                     (self.session_hash, int(time.time()))).fetchone()
            if session:
                matched = next((entry for entry in self.credentials if secrets.compare_digest(session['account_tag'],
                                hmac.digest(entry, self.session_hash.encode(), 'sha256'))), None)
                if matched is None:
                    matched = b''
                for account in OPTIONS.get('editor_accounts', []):
                    name, password = account.get('username', ''), account.get('password', '')
                    digest = hashlib.sha256(f'{name}:{password}'.encode('ascii')).digest()
                    if matched and secrets.compare_digest(digest, matched):
                        self.actor = name
                        break
                if matched:
                    self.csrf_token = session['csrf']
                    return True
        if self.command == "GET":
            self.login_page()
        else:
            self.send_error(403)
        return False

    def login_page(self, error="", status=200):
        token = secrets.token_urlsafe(32)
        alert = f'<p role="alert">{esc(error)}</p>' if error else ""
        content = f"""<!doctype html><html lang="ru"><meta charset="utf-8">
        {favicon_link()}
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Вход · Монитор закупок</title><style>
        body{{font:16px system-ui,sans-serif;background:#f1f5f4;color:#182d28;margin:0;padding:24px}}
        main{{max-width:380px;margin:8vh auto;background:white;padding:24px;border-radius:16px}}
        label{{display:block;margin:12px 0}} input,button{{box-sizing:border-box;font:inherit;padding:10px}}
        input{{display:block;width:100%;margin-top:5px}} button{{background:#124c3c;color:white;border:0;border-radius:8px}}
        </style><main><h1>Монитор закупок</h1>{alert}
        <form action="?login=1" method="post"><input type="hidden" name="token" value="{token}">
        <label>Логин<input name="username" autocomplete="username" required maxlength="254"></label>
        <label>Пароль<input type="password" name="password" autocomplete="current-password" required maxlength="128"></label>
        <button>Войти</button></form></main></html>""".encode("utf-8")
        self.send_response(status)
        self.set_cookie(EDITOR_LOGIN, token, 600)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Security-Policy", "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
                         "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        if urllib.parse.urlsplit(self.path).query != "login=1":
            super().do_POST()
            return
        if not self.allowed_proxy():
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError
            data = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode(), max_num_fields=3))
            token = data.get("token", "").encode()
            cookie = self.cookie(EDITOR_LOGIN).encode()
            if not cookie or not secrets.compare_digest(token, cookie):
                self.login_page("Откройте форму входа заново.", 403)
                return
            name = data.get("username", "").strip()
            password = data.get("password", "")
            digest = hashlib.sha256(f"{name}:{password}".encode()).digest()
        except (ValueError, OSError):
            self.login_page("Проверьте данные и попробуйте снова.", 400)
            return
        login_result = check_editor_login(name, digest, self.credentials)
        if login_result == 'blocked':
            self.login_page("Слишком много попыток для этого пользователя. Повторите через несколько минут.", 429)
            return
        if login_result != 'ok':
            self.login_page("Неверный логин или пароль.", 401)
            return
        session_id = secrets.token_urlsafe(32)
        now = int(time.time())
        session_hash = hashlib.sha256(session_id.encode()).hexdigest()
        old_session_id = self.cookie(EDITOR_SESSION)
        with database() as db:
            db.execute("DELETE FROM editor_sessions WHERE expires<=? OR id_hash=?",
                       (now, hashlib.sha256(old_session_id.encode()).hexdigest()))
            db.execute("INSERT INTO editor_sessions VALUES (?,?,?,?)",
                       (session_hash, now + EDITOR_SESSION_SECONDS, secrets.token_urlsafe(32),
                        hmac.digest(digest, session_hash.encode(), "sha256")))
        self.redirect_to_main(session_id, EDITOR_SESSION_SECONDS)

    def logout(self):
        with database() as db:
            db.execute("DELETE FROM editor_sessions WHERE id_hash=?", (self.session_hash,))
        self.redirect_to_main("", 0)

    def redirect_to_main(self, session_id, age):
        self.send_response(303)
        self.set_cookie(EDITOR_SESSION, session_id, age)
        self.set_cookie(EDITOR_LOGIN, "", 0)
        self.send_header("Location", "?")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()


class EditorConfigError(ValueError):
    pass


def editor_access(options):
    accounts = options.get("editor_accounts") or []
    proxy = options.get("editor_proxy_ip")
    if not accounts and not proxy:
        return None
    try:
        address = ipaddress.IPv4Address(proxy)
    except ValueError:
        raise EditorConfigError("editor_proxy_ip: укажите IPv4-адрес HTTPS-прокси.") from None
    if address.is_unspecified or address.is_multicast or not accounts:
        raise EditorConfigError("Укажите адрес прокси и хотя бы одну учётную запись редактора.")
    usernames = set()
    credentials = []
    for index, account in enumerate(accounts, 1):
        name, password = account.get("username"), account.get("password")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.@+\-]{1,254}", name):
            raise EditorConfigError(f"editor_accounts, запись {index}: укажите логин или email.")
        if name in usernames:
            raise EditorConfigError(f"editor_accounts, запись {index}: логин уже встречается в списке.")
        if (not isinstance(password, str) or not 15 <= len(password) <= 128
                or not password.isascii() or not password.isprintable()):
            raise EditorConfigError(f"editor_accounts, запись {index}: пароль должен содержать "
                                    "15–128 печатных ASCII-символов.")
        usernames.add(name)
        credentials.append(hashlib.sha256(f"{name}:{password}".encode("ascii")).digest())
    return str(address), tuple(credentials)


def main():
    global OPTIONS
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--import-file", type=Path)
    parser.add_argument("--bind", default=os.getenv("BIND", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=8099)
    args = parser.parse_args()
    config = Path(os.getenv("OPTIONS_FILE", str(DATA / "options.json")))
    if config.exists():
        OPTIONS = json.loads(config.read_text(encoding="utf-8"))
    initialize()
    with database() as db:
        OPTIONS.update({row["key"]: row["value"] for row in db.execute("SELECT key,value FROM settings")})
    if args.import_file:
        if args.import_file.stat().st_size > LIMIT:
            parser.error("Feed too large")
        print(f"Imported {ingest(args.import_file.read_bytes())} offers.")
        return
    if args.bind != "127.0.0.1" and os.getenv("HA_INGRESS") != "1":
        parser.error("Non-local binding is reserved for Home Assistant Ingress")
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=certificate_import_worker, daemon=True).start()
    with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
        if os.getenv("HA_INGRESS") == "1":
            try:
                access = editor_access(OPTIONS)
                if access:
                    EditorHandler.proxy_ip, EditorHandler.credentials = access
                    editors = ThreadingHTTPServer((args.bind, EDITOR_PORT), EditorHandler)
                    threading.Thread(target=editors.serve_forever, daemon=True).start()
            except EditorConfigError as exc:
                print(f"Вход для коллег отключён. {exc}", flush=True)
            except (ValueError, KeyError, TypeError, OSError) as exc:
                print(f"Editor access disabled: {type(exc).__name__}. Check app options and port.",
                      flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
