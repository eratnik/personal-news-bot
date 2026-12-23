"""Packaging tracker: initial API foundation. Not yet production ready."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager, closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from decimal import Decimal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Body, Depends, FastAPI, HTTPException, UploadFile, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from swagger_ui_bundle import swagger_ui_path

DATA = Path(os.environ.get("PACKAGING_DATA", "/data"))
DATA.mkdir(parents=True, exist_ok=True)
DB = DATA / "packaging.sqlite3"
KEY_PATH = DATA / "jwt.key"
if not KEY_PATH.exists():
    fd = os.open(KEY_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_urlsafe(48))
KEY = KEY_PATH.read_text()
passwords = PasswordHasher()
dummy_password_hash = passwords.hash(secrets.token_urlsafe(24))
login_lock = threading.Lock()
login_failures = {}
bearer = HTTPBearer()
app = FastAPI(title="Учёт упаковки", version="0.1.45",openapi_url=None)
app.mount('/static',StaticFiles(directory=Path(__file__).parent / 'static'),name='static')
app.mount('/swagger-ui',StaticFiles(directory=swagger_ui_path),name='swagger-ui')

ROLE_PERMISSIONS = {
    'view': 'Просмотр обзора, заявок, приходов, архива и истории остатков и планов',
    'price_history': 'Просмотр истории цен',
    'finance': 'Просмотр взаиморасчётов',
    'stocktake': 'Ввод и исправление остатков',
    'delivery': 'Оформление и исправление приходов',
    'delivery_delete': 'Удаление приходов',
    'orders_create': 'Создание заявок',
    'orders_edit': 'Изменение и отмена заявок',
    'packaging': 'Изменение упаковки и товаров',
    'archive': 'Перенос упаковки в архив',
    'archive_restore': 'Восстановление упаковки из архива',
    'prices': 'Ввод цен по счёту',
    'plans': 'Обновление планов маркетплейсов',
    'processing_view': 'Просмотр раздела «Требует обработки»',
    'processing_edit': 'Сопоставление товаров и упаковки',
    'payments': 'Добавление и изменение оплат',
    'payments_delete': 'Удаление оплат',
    'import_sales': 'Импорт расхода и справочника товаров',
    'audit': 'Просмотр журнала изменений',
}
DEFAULT_ROLES = (
    ('warehouse','Кладовщик',['view','price_history','finance','stocktake','delivery','processing_view','processing_edit']),
    ('buyer','Закупщик',['view','price_history','finance','delivery','orders_create','archive','payments']),
    ('marketplaces','Маркетплейсы',['view','processing_view']),
)


@app.get('/',include_in_schema=False)
def index():
    html=(Path(__file__).parent / 'static' / 'index.html').read_text(encoding='utf-8')
    return HTMLResponse(html.replace('__APP_VERSION__',app.version),headers={'Cache-Control':'no-store'})


@app.get('/docs',include_in_schema=False)
def documentation(request: Request):
    root = getattr(request.state,'ingress_path','').rstrip('/')
    return get_swagger_ui_html(openapi_url=root+'/openapi.json',title='Учёт упаковки — API',
        swagger_js_url=root+'/swagger-ui/swagger-ui-bundle.js',swagger_css_url=root+'/swagger-ui/swagger-ui.css',swagger_favicon_url='data:,')


@app.get('/openapi.json',include_in_schema=False)
def openapi_document(request: Request):
    return {**app.openapi(),'servers':[{'url':getattr(request.state,'ingress_path','').rstrip('/') or '/'}]}


@contextmanager
def database():
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


SCHEMA_VERSION = 1


def backup_before_migration(source_tables, old_version):
    """Create and verify an independent snapshot before any schema change."""
    import tempfile
    backup_dir=DATA/'backups'/'migrations'
    backup_dir.mkdir(parents=True,exist_ok=True)
    prefix=f'before-v{old_version}-to-v{SCHEMA_VERSION}-'
    fd,tmp_name=tempfile.mkstemp(prefix=prefix,suffix='.tmp',dir=backup_dir)
    os.close(fd)
    temporary=Path(tmp_name)
    target=temporary.with_suffix('.sqlite3')
    try:
        source_uri=DB.resolve().as_uri()+'?mode=ro'
        with closing(sqlite3.connect(source_uri,uri=True)) as source,closing(sqlite3.connect(temporary)) as destination:
            source.backup(destination)
            if [r[0] for r in destination.execute('PRAGMA integrity_check')] != ['ok']:
                raise sqlite3.DatabaseError('Проверка резервной копии перед миграцией не пройдена')
            copied={r[0] for r in destination.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if copied != source_tables:
                raise sqlite3.DatabaseError('Резервная копия перед миграцией неполная')
        if target.exists():
            raise FileExistsError('Имя копии перед миграцией уже занято')
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def execute_schema(db, script):
    statement=''
    for line in script.splitlines(keepends=True):
        statement+=line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement=''
    if statement.strip():
        raise sqlite3.OperationalError('Неполный SQL в миграции схемы')


def initialize():
    with database() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute('BEGIN IMMEDIATE')
        schema_version=db.execute('PRAGMA user_version').fetchone()[0]
        if schema_version>SCHEMA_VERSION:
            raise RuntimeError('База создана более новой версией приложения; восстановите совместимую версию')
        tables={r['name'] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        required={'users','access_roles','audit_log','packaging','products','orders','deliveries','delivery_requests','delivery_items','stocktakes','stocktake_items','payments','settings','mp_plans','notification_state','revoked_tokens','price_history','price_invoices'}
        required_columns={'users':{'active','token_version','access_role_id'},'packaging':{'migration_price'},
                          'products':{'note','no_packaging'},'deliveries':{'note','created_at','total_override'},
                          'stocktakes':{'source_author','note','created_at'},'mp_plans':{'plan_day'},'price_history':{'invoice_id'}}
        missing=not required.issubset(tables)
        for table,columns in required_columns.items():
            if table in tables and not columns.issubset({r['name'] for r in db.execute(f'PRAGMA table_info({table})')}):
                missing=True
        if 'products' in tables:
            product_columns={r['name']:r for r in db.execute('PRAGMA table_info(products)')}
            if 'packaging_id' not in product_columns or product_columns['packaging_id']['notnull']:
                missing=True
            indexes={r['name'] for r in db.execute('PRAGMA index_list(products)')}
            if not {'products_sku','products_sku_nocase'}.issubset(indexes):
                missing=True
        if tables and (schema_version<SCHEMA_VERSION or missing):
            backup_before_migration(tables,schema_version)
        execute_schema(db,"""
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, login TEXT NOT NULL UNIQUE,
          password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','warehouse')));
        CREATE TABLE IF NOT EXISTS access_roles(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
          permissions TEXT NOT NULL DEFAULT '[]', system_key TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS packaging(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
          status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
          category TEXT NOT NULL DEFAULT 'normal' CHECK(category IN ('hot_reserve','new','normal')),
          note TEXT NOT NULL DEFAULT '', moq TEXT NOT NULL DEFAULT '0', initial_price TEXT NOT NULL DEFAULT '0',
          monthly_consumption TEXT NOT NULL DEFAULT '0');
        CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id),
          occurred_at TEXT NOT NULL, entity TEXT NOT NULL, entity_id INTEGER, action TEXT NOT NULL,
          old_value TEXT, new_value TEXT);
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, name TEXT NOT NULL, sku TEXT,
          packaging_id INTEGER NOT NULL REFERENCES packaging(id));
        CREATE UNIQUE INDEX IF NOT EXISTS products_sku ON products(sku) WHERE sku IS NOT NULL AND sku <> '';
        CREATE UNIQUE INDEX IF NOT EXISTS products_sku_nocase ON products(sku COLLATE NOCASE) WHERE sku IS NOT NULL AND sku <> '';
        CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, packaging_id INTEGER NOT NULL REFERENCES packaging(id),
          quantity TEXT NOT NULL, day TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', cancelled INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS deliveries(id INTEGER PRIMARY KEY, day TEXT NOT NULL, author INTEGER NOT NULL REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS delivery_requests(user_id INTEGER NOT NULL REFERENCES users(id), request_id TEXT NOT NULL,
          payload TEXT NOT NULL, delivery_id INTEGER NOT NULL, audit_id INTEGER NOT NULL, result TEXT NOT NULL,
          PRIMARY KEY(user_id,request_id));
        CREATE TABLE IF NOT EXISTS delivery_items(id INTEGER PRIMARY KEY, delivery_id INTEGER NOT NULL REFERENCES deliveries(id) ON DELETE CASCADE,
          packaging_id INTEGER NOT NULL REFERENCES packaging(id), order_id INTEGER REFERENCES orders(id),
          quantity TEXT NOT NULL, price TEXT NOT NULL, force_closed INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS stocktakes(id INTEGER PRIMARY KEY, day TEXT NOT NULL, author INTEGER NOT NULL REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS stocktake_items(id INTEGER PRIMARY KEY, stocktake_id INTEGER NOT NULL REFERENCES stocktakes(id) ON DELETE CASCADE,
          packaging_id INTEGER NOT NULL REFERENCES packaging(id), quantity TEXT NOT NULL, UNIQUE(stocktake_id,packaging_id));
        CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, day TEXT NOT NULL, amount TEXT NOT NULL,
          note TEXT NOT NULL DEFAULT '', author INTEGER NOT NULL REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT OR IGNORE INTO settings(key,value) VALUES ('opening_debt','0');
        CREATE TABLE IF NOT EXISTS mp_plans(id INTEGER PRIMARY KEY, imported_at TEXT NOT NULL,
          packaging_id INTEGER NOT NULL REFERENCES packaging(id), ozon TEXT NOT NULL, wb TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS notification_state(packaging_id INTEGER PRIMARY KEY REFERENCES packaging(id),
          critical INTEGER NOT NULL DEFAULT 0, last_sent_day TEXT);
        CREATE TABLE IF NOT EXISTS revoked_tokens(jti TEXT PRIMARY KEY, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS price_history(id INTEGER PRIMARY KEY, packaging_id INTEGER NOT NULL REFERENCES packaging(id),
          occurred_at TEXT NOT NULL, event_day TEXT, delivery_id INTEGER, action TEXT NOT NULL,
          old_price TEXT, new_price TEXT, quantity TEXT, author INTEGER NOT NULL REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS price_invoices(id INTEGER PRIMARY KEY, day TEXT NOT NULL,
          author INTEGER NOT NULL REFERENCES users(id), created_at TEXT NOT NULL);
        """)
        additions = {
            'users': [('active', 'INTEGER NOT NULL DEFAULT 1'), ('token_version', 'INTEGER NOT NULL DEFAULT 0'),
                      ('access_role_id', 'INTEGER REFERENCES access_roles(id)')],
            'packaging': [('migration_price', 'TEXT')],
            'products': [('note', "TEXT NOT NULL DEFAULT ''"), ('no_packaging', 'INTEGER NOT NULL DEFAULT 0')],
            'deliveries': [('note', "TEXT NOT NULL DEFAULT ''"), ('created_at', 'TEXT'), ('total_override', 'TEXT')],
            'stocktakes': [('source_author', "TEXT NOT NULL DEFAULT ''"), ('note', "TEXT NOT NULL DEFAULT ''"), ('created_at', 'TEXT')],
            'mp_plans': [('plan_day', 'TEXT')],
            'price_history': [('invoice_id', 'INTEGER REFERENCES price_invoices(id)')],
        }
        for table, columns in additions.items():
            existing = {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
            for name, kind in columns:
                if name not in existing:
                    db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {kind}')
        # Older installations required every product to have a package. Keep
        # product identities and details while allowing a detached product.
        if next(r for r in db.execute('PRAGMA table_info(products)') if r['name']=='packaging_id')['notnull']:
            db.execute('ALTER TABLE products RENAME TO products_before_detach')
            db.execute("CREATE TABLE products(id INTEGER PRIMARY KEY, name TEXT NOT NULL, sku TEXT, packaging_id INTEGER REFERENCES packaging(id), note TEXT NOT NULL DEFAULT '', no_packaging INTEGER NOT NULL DEFAULT 0)")
            db.execute('INSERT INTO products(id,name,sku,packaging_id,note,no_packaging) SELECT id,name,sku,packaging_id,note,no_packaging FROM products_before_detach')
            db.execute('DROP TABLE products_before_detach')
            db.execute("CREATE UNIQUE INDEX products_sku ON products(sku) WHERE sku IS NOT NULL AND sku <> ''")
            db.execute("CREATE UNIQUE INDEX products_sku_nocase ON products(sku COLLATE NOCASE) WHERE sku IS NOT NULL AND sku <> ''")
        # Preserve the existing warehouse role when an installation is upgraded.
        for system_key, name, permissions in DEFAULT_ROLES:
            db.execute("INSERT OR IGNORE INTO access_roles(name,permissions,system_key) VALUES(?,?,?)",
                       (name,json.dumps(permissions,ensure_ascii=False),system_key))
        db.execute("UPDATE users SET access_role_id=(SELECT id FROM access_roles WHERE system_key='warehouse') WHERE role='warehouse' AND access_role_id IS NULL")
        db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')


initialize()


def bootstrap_admin():
    options_path = Path(os.environ.get('HA_OPTIONS_PATH', '/data/options.json'))
    if not options_path.exists():
        return
    options = json.loads(options_path.read_text(encoding='utf-8'))
    login = str(options.get('admin_login', '')).strip()
    password = str(options.get('admin_password', ''))
    if not login or len(password) < 12:
        with database() as db:
            if not db.execute('SELECT 1 FROM users LIMIT 1').fetchone():
                logging.getLogger('packaging_tracker').warning('Задайте логин и пароль администратора не короче 12 символов в настройках Home Assistant')
        return
    with database() as db:
        if db.execute('SELECT 1 FROM users LIMIT 1').fetchone():
            return
        cursor = db.execute('INSERT INTO users(login,password_hash,role) VALUES(?,?,?)',(login,passwords.hash(password),'admin'))
        db.execute('INSERT INTO audit_log(user_id,occurred_at,entity,entity_id,action,new_value) VALUES(?,?,?,?,?,?)',
                   (cursor.lastrowid,datetime.now(timezone.utc).isoformat(),'users',cursor.lastrowid,'create',json.dumps({'login':login,'role':'admin'})))


bootstrap_admin()


class Credentials(BaseModel):
    login: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=4, max_length=200)


class Package(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    status: Literal['active', 'archived'] = 'active'
    category: Literal['hot_reserve', 'new', 'normal'] = 'normal'
    note: str = ''
    moq: Decimal = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    initial_price: Decimal = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    monthly_consumption: Decimal = Field(default=Decimal(0), ge=0, allow_inf_nan=False)


def audit(db, user_id, entity, entity_id, action, old=None, new=None):
    db.execute('INSERT INTO audit_log(user_id,occurred_at,entity,entity_id,action,old_value,new_value) VALUES(?,?,?,?,?,?,?)',
        (user_id, datetime.now(timezone.utc).isoformat(), entity, entity_id, action,
         json.dumps(old, ensure_ascii=False) if old is not None else None,
         json.dumps(new, ensure_ascii=False) if new is not None else None))


def price_event(db, user_id, package_id, action, *, day=None, delivery_id=None, invoice_id=None, old=None, new=None, quantity=None):
    db.execute('INSERT INTO price_history(packaging_id,occurred_at,event_day,delivery_id,invoice_id,action,old_price,new_price,quantity,author) VALUES(?,?,?,?,?,?,?,?,?,?)',
               (package_id,datetime.now(timezone.utc).isoformat(),day,delivery_id,invoice_id,action,
                str(old) if old is not None else None,str(new) if new is not None else None,
                str(quantity) if quantity is not None else None,user_id))


def current_user(credentials: HTTPAuthorizationCredentials = Depends(bearer)):
    try:
        payload = jwt.decode(credentials.credentials, KEY, algorithms=['HS256'], options={'require': ['sub', 'exp', 'jti']})
        with database() as db:
            user = db.execute('''SELECT u.id,u.login,u.role,u.token_version,u.access_role_id,
                COALESCE(r.name,'Кладовщик') AS role_name,COALESCE(r.permissions,'[]') AS permissions
                FROM users u LEFT JOIN access_roles r ON r.id=COALESCE(u.access_role_id,
                    (SELECT id FROM access_roles WHERE system_key='warehouse'))
                WHERE u.id=? AND u.active=1''', (int(payload['sub']),)).fetchone()
            revoked = db.execute('SELECT 1 FROM revoked_tokens WHERE jti=?',(payload['jti'],)).fetchone()
        if user is None or revoked or payload.get('ver',0) != user['token_version']:
            raise ValueError()
        result=dict(user)
        result['permissions']=list(ROLE_PERMISSIONS) if result['role']=='admin' else json.loads(result['permissions'])
        if result['role']=='admin': result['role_name']='Администратор'
        return result
    except (jwt.PyJWTError, ValueError, KeyError):
        raise HTTPException(401, 'Недействительный или просроченный токен')


def admin(user=Depends(current_user)):
    if user['role'] != 'admin':
        raise HTTPException(403, 'Требуются права администратора')
    return user


def require(*permissions):
    def dependency(user=Depends(current_user)):
        if user['role'] != 'admin' and not any(p in user['permissions'] for p in permissions):
            raise HTTPException(403,'Недостаточно прав для этого действия')
        return user
    return dependency


@app.get('/api/me')
def me(user=Depends(current_user)):
    return user


@app.post('/api/login')
def login(data: Credentials, request: Request):
    now = time.monotonic()
    key = ((request.client.host if request.client else ''),data.login.casefold())
    with login_lock:
        attempts = [stamp for stamp in login_failures.get(key,[]) if now-stamp < 300]
        if len(attempts)>=10:
            raise HTTPException(429,'Слишком много попыток входа. Повторите через несколько минут')
        if len(login_failures)>10000:
            login_failures.clear()
        login_failures[key] = attempts
    with database() as db:
        user = db.execute('SELECT * FROM users WHERE login=? AND active=1', (data.login,)).fetchone()
    try:
        if not passwords.verify(user['password_hash'] if user else dummy_password_hash, data.password) or not user:
            raise ValueError()
    except (VerifyMismatchError, ValueError):
        with login_lock:
            login_failures.setdefault(key,[]).append(time.monotonic())
        raise HTTPException(401, 'Неверный логин или пароль')
    with login_lock:
        login_failures.pop(key,None)
    token = jwt.encode({'sub': str(user['id']), 'ver':user['token_version'], 'jti':secrets.token_urlsafe(24), 'exp': datetime.now(timezone.utc) + timedelta(days=30)}, KEY, algorithm='HS256')
    return {'access_token': token, 'token_type': 'bearer', 'role': user['role']}


@app.post('/api/logout')
def logout(credentials: HTTPAuthorizationCredentials = Depends(bearer), user=Depends(current_user)):
    payload = jwt.decode(credentials.credentials,KEY,algorithms=['HS256'],options={'require':['sub','exp','jti']})
    with database() as db:
        db.execute('DELETE FROM revoked_tokens WHERE expires<?',(int(time.time()),))
        db.execute('INSERT OR IGNORE INTO revoked_tokens(jti,expires) VALUES(?,?)',(payload['jti'],int(payload['exp'])))
        audit(db,user['id'],'sessions',None,'logout')
    return {'ok':True}


@app.get('/api/packaging')
def packages(status: Literal['active', 'archived'] = 'active', user=Depends(require('view'))):
    with database() as db:
        return [dict(row) for row in db.execute('SELECT * FROM packaging WHERE status=? ORDER BY name', (status,))]


@app.post('/api/packaging', status_code=201)
def create_package(item: Package, user=Depends(require('packaging'))):
    data = item.model_dump(mode='json')
    if item.status=='archived' and user['role'] != 'admin' and 'archive' not in user['permissions']:
        raise HTTPException(403,'Недостаточно прав для переноса в архив')
    with database() as db:
        try:
            cursor = db.execute('INSERT INTO packaging(name,status,category,note,moq,initial_price,monthly_consumption) VALUES(?,?,?,?,?,?,?)', tuple(data.values()))
            audit(db, user['id'], 'packaging', cursor.lastrowid, 'create', new=data)
            price_event(db,user['id'],cursor.lastrowid,'initial',new=data['initial_price'])
            return {'id': cursor.lastrowid}
        except sqlite3.IntegrityError:
            raise HTTPException(409, 'Позиция с таким наименованием уже существует')


@app.put('/api/packaging/{package_id}')
def update_package(package_id: int, item: Package, user=Depends(require('packaging','archive','archive_restore'))):
    data = item.model_dump(mode='json')
    with database() as db:
        old = db.execute('SELECT * FROM packaging WHERE id=?', (package_id,)).fetchone()
        if not old:
            raise HTTPException(404, 'Позиция не найдена')
        if user['role'] != 'admin' and 'packaging' not in user['permissions']:
            numeric={'moq','initial_price','monthly_consumption'}
            if any((decimal(data[k]) != decimal(old[k]) if k in numeric else data[k] != old[k]) for k in data if k != 'status'):
                raise HTTPException(403,'Разрешён только перенос упаковки в архив или восстановление')
        if user['role'] != 'admin' and data['status'] != old['status']:
            required = 'archive' if data['status']=='archived' else 'archive_restore'
            if required not in user['permissions']:
                raise HTTPException(403,'Недостаточно прав для изменения статуса упаковки')
        try:
            db.execute('UPDATE packaging SET name=?,status=?,category=?,note=?,moq=?,initial_price=?,monthly_consumption=? WHERE id=?', (*data.values(), package_id))
        except sqlite3.IntegrityError:
            raise HTTPException(409, 'Позиция с таким наименованием уже существует')
        audit(db, user['id'], 'packaging', package_id, 'update', old=dict(old), new=data)
        if decimal(old['initial_price']) != decimal(data['initial_price']):
            price_event(db,user['id'],package_id,'initial_change',old=old['initial_price'],new=data['initial_price'])
    return {'ok': True}


from datetime import date
from domain import Movement, decimal, delivery_total, allocated_delivery_totals, deviation, forecast, plan_forecast, stock_deadline, order_remaining, debt, daily_payment


class StockItem(BaseModel):
    packaging_id: int
    quantity: Decimal = Field(ge=0, allow_inf_nan=False)


class StocktakeInput(BaseModel):
    day: date
    items: list[StockItem] = Field(min_length=1)


class OrderInput(BaseModel):
    packaging_id: int
    quantity: Decimal = Field(gt=0, allow_inf_nan=False)
    day: date
    note: str = ''


class DeliveryItemInput(BaseModel):
    order_id: int | None = None
    packaging_id: int | None = None
    expected_remaining: Decimal | None = Field(default=None,ge=0,allow_inf_nan=False)
    quantity: Decimal = Field(gt=0, allow_inf_nan=False)
    price: Decimal = Field(ge=0, allow_inf_nan=False)
    force_closed: bool = False


class DeliveryInput(BaseModel):
    day: date
    items: list[DeliveryItemInput] = Field(min_length=1)
    total_override: Decimal | None = Field(default=None,ge=0,decimal_places=2,allow_inf_nan=False)
    request_id: str | None = Field(default=None,min_length=8,max_length=128,pattern=r'^[A-Za-z0-9_-]+$')


class DeliveryTotalInput(BaseModel):
    total_override: Decimal | None = Field(default=None,ge=0,decimal_places=2,allow_inf_nan=False)


@app.post('/api/deliveries/calculate-total')
def calculate_delivery_total(data: DeliveryInput, user=Depends(require('delivery'))):
    calculated=delivery_total((item.quantity,item.price) for item in data.items)
    final=data.total_override if data.total_override is not None else calculated
    return {'calculated_total':str(calculated),'total':str(final),'difference':str(final-calculated)}


class PaymentInput(BaseModel):
    day: date
    amount: Decimal = Field(gt=0, decimal_places=2, allow_inf_nan=False)
    note: str = ''


def remaining(db, order):
    rows = db.execute('SELECT di.quantity,di.force_closed FROM delivery_items di JOIN deliveries d ON d.id=di.delivery_id WHERE di.order_id=? ORDER BY d.day,d.id,di.id', (order['id'],)).fetchall()
    return order_remaining(decimal(order['quantity']), [(decimal(row['quantity']), bool(row['force_closed'])) for row in rows])


@app.get('/api/orders')
def get_orders(user=Depends(require('view'))):
    with database() as db:
        result = []
        for row in db.execute('SELECT o.*,p.name AS packaging_name FROM orders o JOIN packaging p ON p.id=o.packaging_id ORDER BY o.day DESC,o.id DESC').fetchall():
            item = dict(row)
            item['remaining'] = str(remaining(db, row))
            item['status'] = 'cancelled' if row['cancelled'] else ('active' if Decimal(item['remaining']) else 'completed')
            result.append(item)
        return result


@app.post('/api/orders', status_code=201)
def create_order(data: OrderInput, user=Depends(require('orders_create'))):
    with database() as db:
        if not db.execute("SELECT 1 FROM packaging WHERE id=? AND status='active'", (data.packaging_id,)).fetchone():
            raise HTTPException(404, 'Активная упаковка не найдена')
        cursor = db.execute('INSERT INTO orders(packaging_id,quantity,day,note) VALUES(?,?,?,?)', (data.packaging_id, str(data.quantity), data.day.isoformat(), data.note))
        audit(db,user['id'],'orders',cursor.lastrowid,'create',new=data.model_dump(mode='json'))
        return {'id': cursor.lastrowid}


@app.put('/api/orders/{order_id}')
def update_order(order_id: int, data: OrderInput, user=Depends(require('orders_edit'))):
    with database() as db:
        old = db.execute('SELECT * FROM orders WHERE id=?',(order_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Заявка не найдена')
        if old['cancelled'] or remaining(db,old) <= 0:
            raise HTTPException(409,'Можно редактировать только активную заявку')
        if data.packaging_id != old['packaging_id']:
            raise HTTPException(422,'Упаковку существующей заявки менять нельзя')
        db.execute('UPDATE orders SET quantity=?,day=?,note=? WHERE id=?',(str(data.quantity),data.day.isoformat(),data.note,order_id))
        audit(db,user['id'],'orders',order_id,'update',old=dict(old),new=data.model_dump(mode='json'))
    return {'ok':True}


@app.delete('/api/orders/{order_id}')
def cancel_order(order_id: int, user=Depends(require('orders_edit'))):
    with database() as db:
        old = db.execute('SELECT * FROM orders WHERE id=?',(order_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Заявка не найдена')
        if old['cancelled'] or remaining(db,old) <= 0:
            raise HTTPException(409,'Можно отменить только активную заявку')
        db.execute('UPDATE orders SET cancelled=1 WHERE id=?',(order_id,))
        audit(db,user['id'],'orders',order_id,'cancel',old=dict(old),new={'cancelled':True})
    return {'ok':True}


@app.post('/api/stocktakes', status_code=201)
def create_stocktake(data: StocktakeInput, user=Depends(require('stocktake'))):
    if data.day > local_now().date():
        raise HTTPException(422, 'Дата замера не может быть в будущем')
    if len({item.packaging_id for item in data.items}) != len(data.items):
        raise HTTPException(422, 'Позиция указана несколько раз')
    with database() as db:
        cursor = db.execute('INSERT INTO stocktakes(day,author,created_at) VALUES(?,?,?)', (data.day.isoformat(),user['id'],datetime.now(timezone.utc).isoformat()))
        try:
            for item in data.items:
                db.execute('INSERT INTO stocktake_items(stocktake_id,packaging_id,quantity) VALUES(?,?,?)',(cursor.lastrowid,item.packaging_id,str(item.quantity)))
        except sqlite3.IntegrityError:
            raise HTTPException(422, 'Упаковка не найдена')
        audit(db,user['id'],'stocktakes',cursor.lastrowid,'create',new=data.model_dump(mode='json'))
        return {'id': cursor.lastrowid}


@app.post('/api/deliveries', status_code=201)
def create_delivery(data: DeliveryInput, user=Depends(require('delivery'))):
    if data.day > local_now().date():
        raise HTTPException(422,'Дата прихода не может быть в будущем')
    if any(item.order_id is None for item in data.items) or len({item.order_id for item in data.items}) != len(data.items):
        raise HTTPException(422, 'Заявка указана несколько раз')
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        request_payload=json.dumps(data.model_dump(mode='json',exclude={'request_id'}),ensure_ascii=False,sort_keys=True,separators=(',',':'))
        if data.request_id:
            previous=db.execute('SELECT * FROM delivery_requests WHERE user_id=? AND request_id=?',(user['id'],data.request_id)).fetchone()
            if previous:
                if previous['payload'] != request_payload:
                    raise HTTPException(409,'Этот запрос уже использован для другого прихода; проверьте историю приходов')
                changed=db.execute("SELECT 1 FROM audit_log WHERE entity='deliveries' AND entity_id=? AND id>? AND action IN ('update','update_total','delete') LIMIT 1",(previous['delivery_id'],previous['audit_id'])).fetchone()
                if changed or not db.execute('SELECT 1 FROM deliveries WHERE id=?',(previous['delivery_id'],)).fetchone():
                    raise HTTPException(409,'Ранее сохранённый приход был изменён или удалён; проверьте историю приходов')
                return json.loads(previous['result'])
        cursor = db.execute('INSERT INTO deliveries(day,author,created_at,total_override) VALUES(?,?,?,?)',(data.day.isoformat(),user['id'],datetime.now(timezone.utc).isoformat(),str(data.total_override) if data.total_override is not None else None))
        for item in data.items:
            order = db.execute('SELECT * FROM orders WHERE id=?',(item.order_id,)).fetchone()
            if not order or order['cancelled']:
                raise HTTPException(422, 'Активная заявка не найдена')
            current_remaining = remaining(db,order)
            if item.expected_remaining is not None and current_remaining != item.expected_remaining:
                raise HTTPException(409,'Заявка изменилась после предварительного просмотра; обновите данные')
            if current_remaining <= 0:
                raise HTTPException(422, 'Активная заявка не найдена')
            db.execute('INSERT INTO delivery_items(delivery_id,packaging_id,order_id,quantity,price,force_closed) VALUES(?,?,?,?,?,?)',
                       (cursor.lastrowid,order['packaging_id'],order['id'],str(item.quantity),str(item.price),int(item.force_closed)))
            price_event(db,user['id'],order['packaging_id'],'delivery',day=data.day.isoformat(),delivery_id=cursor.lastrowid,new=item.price,quantity=item.quantity)
        audit(db,user['id'],'deliveries',cursor.lastrowid,'create',new=data.model_dump(mode='json'))
        result={'id':cursor.lastrowid,'total':str(data.total_override if data.total_override is not None else delivery_total((i.quantity,i.price) for i in data.items))}
        if data.request_id:
            audit_id=db.execute('SELECT last_insert_rowid()').fetchone()[0]
            db.execute('INSERT INTO delivery_requests(user_id,request_id,payload,delivery_id,audit_id,result) VALUES(?,?,?,?,?,?)',
                       (user['id'],data.request_id,request_payload,cursor.lastrowid,audit_id,json.dumps(result)))
        return result


@app.delete('/api/deliveries/{delivery_id}')
def delete_delivery(delivery_id: int, user=Depends(require('delivery_delete'))):
    with database() as db:
        delivery = db.execute('SELECT * FROM deliveries WHERE id=?',(delivery_id,)).fetchone()
        if not delivery:
            raise HTTPException(404, 'Приход не найден')
        items = [dict(row) for row in db.execute('SELECT * FROM delivery_items WHERE delivery_id=?',(delivery_id,))]
        audit(db,user['id'],'deliveries',delivery_id,'delete',old={'delivery':dict(delivery),'items':items})
        for item in items:
            price_event(db,user['id'],item['packaging_id'],'delivery_delete',day=delivery['day'],delivery_id=delivery_id,old=item['price'],quantity=item['quantity'])
        db.execute('DELETE FROM deliveries WHERE id=?',(delivery_id,))
    return {'ok':True}


@app.put('/api/deliveries/{delivery_id}')
def update_delivery(delivery_id: int, data: DeliveryInput, user=Depends(require('delivery'))):
    if data.day > local_now().date():
        raise HTTPException(422,'Дата прихода не может быть в будущем')
    order_ids = [item.order_id for item in data.items if item.order_id is not None]
    if len(set(order_ids)) != len(order_ids):
        raise HTTPException(422,'Заявка указана несколько раз')
    with database() as db:
        old = db.execute('SELECT * FROM deliveries WHERE id=?',(delivery_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Приход не найден')
        old_items = [dict(row) for row in db.execute('SELECT * FROM delivery_items WHERE delivery_id=?',(delivery_id,))]
        previously_linked_orders = {item['order_id'] for item in old_items if item['order_id'] is not None}
        for item in old_items:
            price_event(db,user['id'],item['packaging_id'],'delivery_correction_old',day=old['day'],delivery_id=delivery_id,old=item['price'],quantity=item['quantity'])
        db.execute('DELETE FROM delivery_items WHERE delivery_id=?',(delivery_id,))
        override = (str(data.total_override) if data.total_override is not None else None) if 'total_override' in data.model_fields_set else old['total_override']
        db.execute('UPDATE deliveries SET day=?,total_override=? WHERE id=?',(data.day.isoformat(),override,delivery_id))
        for item in data.items:
            if item.order_id is not None:
                order = db.execute('SELECT * FROM orders WHERE id=?',(item.order_id,)).fetchone()
                if not order or (order['cancelled'] and item.order_id not in previously_linked_orders):
                    raise HTTPException(422,'Заявка не найдена или отменена')
                if item.order_id not in previously_linked_orders:
                    available = remaining(db,order)
                    if item.expected_remaining is not None and available != item.expected_remaining:
                        raise HTTPException(409,'Заявка изменилась после предварительного просмотра; обновите данные')
                    if available <= 0:
                        raise HTTPException(422,'Активная заявка не найдена')
                package_id = order['packaging_id']
            else:
                package_id = item.packaging_id
                if not package_id or not db.execute('SELECT 1 FROM packaging WHERE id=?',(package_id,)).fetchone():
                    raise HTTPException(422,'Упаковка не найдена')
            db.execute('INSERT INTO delivery_items(delivery_id,packaging_id,order_id,quantity,price,force_closed) VALUES(?,?,?,?,?,?)',
                       (delivery_id,package_id,item.order_id,str(item.quantity),str(item.price),int(item.force_closed)))
            price_event(db,user['id'],package_id,'delivery_correction_new',day=data.day.isoformat(),delivery_id=delivery_id,new=item.price,quantity=item.quantity)
        audit(db,user['id'],'deliveries',delivery_id,'update',old={'delivery':dict(old),'items':old_items},new={**data.model_dump(mode='json'),'total_override':override})
    return {'ok':True,'total':str(decimal(override) if override is not None else delivery_total((i.quantity,i.price) for i in data.items))}


@app.patch('/api/deliveries/{delivery_id}/total')
def update_delivery_total(delivery_id: int, data: DeliveryTotalInput, user=Depends(require('delivery'))):
    with database() as db:
        old=db.execute('SELECT * FROM deliveries WHERE id=?',(delivery_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Приход не найден')
        new_total=str(data.total_override) if data.total_override is not None else None
        db.execute('UPDATE deliveries SET total_override=? WHERE id=?',(new_total,delivery_id))
        audit(db,user['id'],'deliveries',delivery_id,'update_total',old={'total_override':old['total_override']},new={'total_override':new_total})
    return {'ok':True}


@app.put('/api/stocktakes/{stocktake_id}')
def update_stocktake(stocktake_id: int, data: StocktakeInput, user=Depends(require('stocktake'))):
    if data.day > local_now().date() or len({item.packaging_id for item in data.items}) != len(data.items):
        raise HTTPException(422,'Проверьте дату и повторяющиеся позиции')
    with database() as db:
        old = db.execute('SELECT * FROM stocktakes WHERE id=?',(stocktake_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Замер не найден')
        old_items = [dict(row) for row in db.execute('SELECT * FROM stocktake_items WHERE stocktake_id=?',(stocktake_id,))]
        db.execute('UPDATE stocktakes SET day=? WHERE id=?',(data.day.isoformat(),stocktake_id))
        try:
            for item in data.items:
                db.execute('INSERT INTO stocktake_items(stocktake_id,packaging_id,quantity) VALUES(?,?,?) ON CONFLICT(stocktake_id,packaging_id) DO UPDATE SET quantity=excluded.quantity',(stocktake_id,item.packaging_id,str(item.quantity)))
        except sqlite3.IntegrityError:
            raise HTTPException(422,'Упаковка не найдена')
        audit(db,user['id'],'stocktakes',stocktake_id,'update',old={'stocktake':dict(old),'items':old_items},new=data.model_dump(mode='json'))
    return {'ok':True}


class ProductInput(BaseModel):
    name: str = Field(min_length=1,max_length=255)
    sku: str | None = None
    packaging_id: int
    note: str = ''


class ProductAssignment(BaseModel):
    name: str = Field(min_length=1,max_length=255)
    sku: str | None = None
    packaging_id: int | None = None
    no_packaging: bool = False
    note: str = ''
    expected_packaging_id: int | None = None


class ProductMove(BaseModel):
    packaging_id: int
    expected_packaging_id: int | None


@app.get('/api/products/unassigned')
def unassigned_products(user=Depends(require('processing_edit','packaging'))):
    with database() as db:
        return [dict(row) for row in db.execute('SELECT * FROM products WHERE packaging_id IS NULL ORDER BY name,id')]


@app.post('/api/products/{product_id}/move')
def move_product(product_id: int, data: ProductMove, user=Depends(require('processing_edit','packaging'))):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        old = db.execute('SELECT * FROM products WHERE id=?',(product_id,)).fetchone()
        if not old or old['packaging_id'] != data.expected_packaging_id:
            raise HTTPException(409,'Привязка товара изменилась; обновите страницу и проверьте её снова')
        if not db.execute("SELECT 1 FROM packaging WHERE id=? AND status='active'",(data.packaging_id,)).fetchone():
            raise HTTPException(409,'Выбранная упаковка не найдена или находится в архиве')
        db.execute('UPDATE products SET packaging_id=?,no_packaging=0 WHERE id=?',(data.packaging_id,product_id))
        audit(db,user['id'],'products',product_id,'move',old={'packaging_id':old['packaging_id']},new={'packaging_id':data.packaging_id})
    return {'ok':True}


@app.post('/api/products', status_code=201)
def create_product(data: ProductInput, user=Depends(require('packaging'))):
    with database() as db:
        try:
            cursor = db.execute('INSERT INTO products(name,sku,packaging_id,note) VALUES(?,?,?,?)',(data.name,data.sku or None,data.packaging_id,data.note))
        except sqlite3.IntegrityError:
            raise HTTPException(409,'Артикул уже существует или упаковка не найдена')
        audit(db,user['id'],'products',cursor.lastrowid,'create',new=data.model_dump(mode='json'))
        return {'id':cursor.lastrowid}


@app.post('/api/products/assign-skus')
def assign_product_skus(items: list[ProductAssignment] = Body(...,min_length=1,max_length=1000), user=Depends(require('processing_edit','packaging'))):
    """Explicitly link unrecognized marketplace SKUs to selected packaging."""
    from importers import key
    selections = {}
    for item in items:
        sku = (item.sku or '').strip()
        if not sku or not item.name.strip():
            raise HTTPException(422,'Для каждой связи нужны артикул и наименование товара')
        if (item.packaging_id is None) != item.no_packaging:
            raise HTTPException(422,'Выберите упаковку или отметьте товар без упаковки')
        normalized = key(sku)
        if normalized in selections and (selections[normalized].packaging_id,selections[normalized].no_packaging) != (item.packaging_id,item.no_packaging):
            raise HTTPException(422,'Один и тот же артикул нельзя привязать к разным упаковкам')
        selections.setdefault(normalized,item)
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        changes = []
        try:
            for sku_key,item in selections.items():
                if not item.no_packaging and not db.execute("SELECT 1 FROM packaging WHERE id=? AND status='active'",(item.packaging_id,)).fetchone():
                    raise HTTPException(409,'Выбранная упаковка не найдена или перемещена в архив')
                existing = next((p for p in db.execute('SELECT * FROM products WHERE sku IS NOT NULL') if key(p['sku']) == sku_key),None)
                if existing:
                    if existing['packaging_id'] != item.packaging_id or bool(existing['no_packaging']) != item.no_packaging:
                        if item.expected_packaging_id != existing['packaging_id']:
                            raise HTTPException(409,'Артикул уже привязан к другой упаковке; проверьте справочник')
                        db.execute('UPDATE products SET packaging_id=?,no_packaging=? WHERE id=?',(item.packaging_id,int(item.no_packaging),existing['id']))
                        audit(db,user['id'],'products',existing['id'],'move_sku',old={'sku':existing['sku'],'packaging_id':existing['packaging_id'],'no_packaging':existing['no_packaging']},new={'sku':existing['sku'],'packaging_id':item.packaging_id,'no_packaging':item.no_packaging})
                        changes.append({'id':existing['id'],'sku':existing['sku']})
                    continue
                candidates = [p for p in db.execute('SELECT * FROM products WHERE packaging_id=? AND (sku IS NULL OR sku=\'\')',(item.packaging_id,)) if key(p['name']) == key(item.name)]
                if len(candidates) == 1:
                    old = candidates[0]
                    db.execute('UPDATE products SET sku=? WHERE id=?',((item.sku or '').strip(),old['id']))
                    audit(db,user['id'],'products',old['id'],'assign_sku',old={'sku':old['sku']},new={'sku':(item.sku or '').strip(),'packaging_id':item.packaging_id})
                    changes.append({'id':old['id'],'sku':(item.sku or '').strip()})
                else:
                    cursor = db.execute('INSERT INTO products(name,sku,packaging_id,note,no_packaging) VALUES(?,?,?,?,?)',
                                        (item.name.strip(),(item.sku or '').strip(),item.packaging_id,item.note,int(item.no_packaging)))
                    audit(db,user['id'],'products',cursor.lastrowid,'create',new=item.model_dump(mode='json'))
                    changes.append({'id':cursor.lastrowid,'sku':(item.sku or '').strip()})
        except sqlite3.IntegrityError:
            raise HTTPException(409,'Один из артикулов уже существует; обновите список и повторите')
        return {'created_or_updated':changes}


@app.put('/api/products/{product_id}')
def update_product(product_id: int, data: ProductInput, user=Depends(require('packaging'))):
    with database() as db:
        old = db.execute('SELECT * FROM products WHERE id=?',(product_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Товар не найден')
        try:
            db.execute('UPDATE products SET name=?,sku=?,packaging_id=?,note=? WHERE id=?',(data.name,data.sku or None,data.packaging_id,data.note,product_id))
        except sqlite3.IntegrityError:
            raise HTTPException(409,'Артикул уже существует или упаковка не найдена')
        audit(db,user['id'],'products',product_id,'update',old=dict(old),new=data.model_dump(mode='json'))
    return {'ok':True}


@app.delete('/api/products/{product_id}')
def delete_product(product_id: int, user=Depends(require('packaging'))):
    with database() as db:
        old = db.execute('SELECT * FROM products WHERE id=?',(product_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Товар не найден')
        db.execute('UPDATE products SET packaging_id=NULL,no_packaging=0 WHERE id=?',(product_id,))
        audit(db,user['id'],'products',product_id,'detach',old=dict(old),new={'packaging_id':None})
    return {'ok':True}


@app.get('/api/audit')
def get_audit(limit: int = 100, packaging_id: int | None = None, user=Depends(require('audit'))):
    with database() as db:
        limit = min(max(limit,1),1000)
        if packaging_id is None:
            return [dict(row) for row in db.execute('SELECT a.*,u.login FROM audit_log a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT ?', (limit,))]
        package = db.execute('SELECT name FROM packaging WHERE id=?',(packaging_id,)).fetchone()
        if not package:
            raise HTTPException(404,'Упаковка не найдена')
        order_ids = {row['id'] for row in db.execute('SELECT id FROM orders WHERE packaging_id=?',(packaging_id,))}
        def relates(value):
            if isinstance(value,dict):
                if value.get('packaging_id') == packaging_id or value.get('order_id') in order_ids:
                    return True
                if value.get('name') == package['name'] or value.get('package') == package['name']:
                    return True
                return any(relates(child) for child in value.values())
            return isinstance(value,list) and any(relates(child) for child in value)
        result = []
        for row in db.execute('SELECT a.*,u.login FROM audit_log a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC'):
            if row['entity'] in ('packaging','mp_plans') and row['entity_id'] == packaging_id:
                result.append(dict(row))
            elif any(relates(json.loads(row[column])) for column in ('old_value','new_value') if row[column]):
                result.append(dict(row))
            if len(result) >= limit:
                break
        return result


def reference_import_hash(db, raw, kind, options):
    import hashlib
    snapshot={'kind':kind,'options':options,
              'products':[tuple(r) for r in db.execute('SELECT id,name,sku,packaging_id,no_packaging FROM products ORDER BY id')],
              'packaging':[tuple(r) for r in db.execute('SELECT id,name,status,monthly_consumption FROM packaging ORDER BY id')]}
    return hashlib.sha256(raw + json.dumps(snapshot,ensure_ascii=False,sort_keys=True).encode('utf-8')).hexdigest()


@app.post('/api/import/sales')
async def import_sales(file: UploadFile, months: int = 12, apply: bool = False, source_hash: str | None = None, user=Depends(require('import_sales'))):
    from importers import key, parse_sales
    raw = await file.read(20 * 1024 * 1024 + 1)
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(413,'Файл превышает 20 МБ')
    try:
        as_of=local_now().date()
        items, issues = parse_sales(raw,months,as_of=as_of)
    except Exception as exc:
        raise HTTPException(422,'Не удалось прочитать отчёт 1С: ' + str(exc)) from exc
    with database() as db:
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        digest=reference_import_hash(db,raw,'sales',{'months':months,'date':as_of.isoformat()})
        if apply and not source_hash:
            raise HTTPException(422,'Сначала выполните предварительную проверку импорта')
        if apply and source_hash != digest:
            raise HTTPException(409,'Файл или данные изменились после предварительного просмотра; проверьте их заново')
        products = db.execute("SELECT products.* FROM products JOIN packaging ON packaging.id=products.packaging_id WHERE packaging.status='active'").fetchall()
        by_sku = {key(p['sku']):p for p in products if p['sku']}
        by_name = {}
        for product in products:
            by_name.setdefault(key(product['name']),[]).append(product)
        totals, unmatched, skipped = {}, [], []
        for item in items:
            product = by_sku.get(key(item.sku))
            if not product:
                names = by_name.get(key(item.name),[])
                packaging_ids = {candidate['packaging_id'] for candidate in names}
                product = names[0] if names and len(packaging_ids) == 1 else None
            if not product:
                unmatched.append({'row':item.row,'sku':item.sku,'name':item.name})
            elif item.norm is None:
                skipped.append({'row':item.row,'reason':'Нет заполненных месяцев'})
            else:
                totals[product['packaging_id']] = totals.get(product['packaging_id'],Decimal(0)) + item.norm
        if apply and issues:
            raise HTTPException(422, 'Исправьте ошибки в числовых полях перед импортом')
        changes = []
        for package_id, value in totals.items():
            row = db.execute('SELECT * FROM packaging WHERE id=?',(package_id,)).fetchone()
            changes.append({'id':package_id,'name':row['name'],'old':row['monthly_consumption'],'new':str(value)})
            if apply:
                db.execute('UPDATE packaging SET monthly_consumption=? WHERE id=?',(str(value),package_id))
                audit(db,user['id'],'packaging',package_id,'sales_import',old={'monthly_consumption':row['monthly_consumption']},new={'monthly_consumption':str(value)})
        return {'applied':apply,'changes':changes,'unmatched':unmatched,'skipped':skipped,'issues':issues,'source_hash':digest}


@app.post('/api/import/products')
async def import_product_reference(file: UploadFile, apply: bool = False, source_hash: str | None = None, user=Depends(require('import_sales'))):
    from importers import key, parse_product_reference
    raw = await file.read(20 * 1024 * 1024 + 1)
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(413,'Файл превышает 20 МБ')
    try:
        rows = parse_product_reference(raw)
    except Exception as exc:
        raise HTTPException(422,'Не удалось прочитать справочник: '+str(exc)) from exc
    with database() as db:
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        digest=reference_import_hash(db,raw,'products',{})
        if apply and not source_hash:
            raise HTTPException(422,'Сначала выполните предварительную проверку импорта')
        if apply and source_hash != digest:
            raise HTTPException(409,'Файл или данные изменились после предварительного просмотра; проверьте их заново')
        products = db.execute('SELECT * FROM products').fetchall()
        names, sku_owner = {}, {}
        for product in products:
            names.setdefault(key(product['name']),[]).append(product)
            if product['sku']:
                sku_owner[key(product['sku'])] = product
        sku_counts = {}
        for row in rows:
            normalized = key(row['sku'])
            sku_counts[normalized] = sku_counts.get(normalized,0) + 1
        changes, issues, selected = [], [], set()
        for row in rows:
            if sku_counts[key(row['sku'])] > 1:
                issues.append({**row,'message':'Артикул повторяется в справочнике'})
                continue
            owner = sku_owner.get(key(row['sku']))
            if owner:
                product = owner
            else:
                matches = [p for p in names.get(key(row['name']),[]) if not p['sku']]
                if len(matches) != 1:
                    issues.append({**row,'message':'Артикул не найден или товар без артикула не найден однозначно'})
                    continue
                product = matches[0]
            if product['id'] in selected:
                issues.append({**row,'message':'Товар повторяется в справочнике'})
                continue
            selected.add(product['id'])
            sku_owner[key(row['sku'])] = product
            if not product['sku']:
                changes.append({'id':product['id'],'name':product['name'],'field':'sku','old':product['sku'],'new':row['sku']})
            if owner and product['name'] != row['name']:
                changes.append({'id':product['id'],'name':product['name'],'field':'name','old':product['name'],'new':row['name']})
        if apply:
            for change in changes:
                field = change['field']
                db.execute(f'UPDATE products SET {field}=? WHERE id=?',(change['new'],change['id']))
                audit(db,user['id'],'products',change['id'],'import_reference',old={field:change['old']},new={field:change['new']})
        return {'applied':apply,'changes':changes,'issues':issues,'source_hash':digest}


@app.post('/api/import/migration')
async def import_migration(file: UploadFile, apply: bool = False, allow_issues: bool = False, user=Depends(admin)):
    from migration import prepare
    raw = await file.read(20 * 1024 * 1024 + 1)
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(413, 'Файл превышает 20 МБ')
    try:
        payload, issues = prepare(raw,as_of=local_now().date())
    except Exception as exc:
        raise HTTPException(422, 'Не удалось прочитать шаблон: ' + str(exc)) from exc
    result = {'applied': False, 'counts': {name:len(rows) for name,rows in payload.items()}, 'issues':issues}
    if not apply:
        return result
    if issues and not allow_issues:
        raise HTTPException(422, detail={'message':'Исправьте ошибки или подтвердите импорт с пропуском проблемных данных', 'issues':issues})
    with database() as db:
        if db.execute('SELECT 1 FROM packaging LIMIT 1').fetchone() or db.execute("SELECT 1 FROM settings WHERE key='migration_done'").fetchone():
            raise HTTPException(409, 'Первичная миграция разрешена только в пустую базу и выполняется один раз')
        ids = {}
        for item in payload['packaging']:
            cursor = db.execute('INSERT INTO packaging(name,category,note,moq,initial_price,monthly_consumption,migration_price) VALUES(?,?,?,?,?,?,?)',
                (item['name'],item['category'],item['note'],item['moq'],item['initial_price'],item['monthly_consumption'],item['current_price']))
            ids[item['name']] = cursor.lastrowid
            audit(db,user['id'],'packaging',cursor.lastrowid,'migration',new=item)
            price_event(db,user['id'],cursor.lastrowid,'initial',new=item['initial_price'])
            if item['current_price'] is not None:
                price_event(db,user['id'],cursor.lastrowid,'migration_current',new=item['current_price'])
        for item in payload['products']:
            cursor = db.execute('INSERT INTO products(name,sku,packaging_id,note) VALUES(?,?,?,?)',
                (item['name'],item['sku'],ids[item['package']],item['note']))
            audit(db,user['id'],'products',cursor.lastrowid,'migration',new=item)
        for item in payload['orders']:
            cursor = db.execute('INSERT INTO orders(packaging_id,quantity,day,note) VALUES(?,?,?,?)',
                (ids[item['name']],item['quantity'],item['day'],item['note']))
            audit(db,user['id'],'orders',cursor.lastrowid,'migration',new=item)
        for item in payload['stocktakes']:
            cursor = db.execute('INSERT INTO stocktakes(day,author,source_author,note) VALUES(?,?,?,?)',
                (item['day'],user['id'],item.get('source_author',''),item.get('note','')))
            db.execute('INSERT INTO stocktake_items(stocktake_id,packaging_id,quantity) VALUES(?,?,?)',
                (cursor.lastrowid,ids[item['name']],item['quantity']))
            audit(db,user['id'],'stocktakes',cursor.lastrowid,'migration',new=item)
        for item in payload['deliveries']:
            cursor = db.execute('INSERT INTO deliveries(day,author,note) VALUES(?,?,?)',(item['day'],user['id'],item['note']))
            db.execute('INSERT INTO delivery_items(delivery_id,packaging_id,quantity,price) VALUES(?,?,?,?)',
                (cursor.lastrowid,ids[item['name']],item['quantity'],item['price']))
            price_event(db,user['id'],ids[item['name']],'delivery',day=item['day'],delivery_id=cursor.lastrowid,new=item['price'],quantity=item['quantity'])
            audit(db,user['id'],'deliveries',cursor.lastrowid,'migration',new=item)
        for item in payload['payments']:
            cursor = db.execute('INSERT INTO payments(day,amount,note,author) VALUES(?,?,?,?)',
                (item['day'],item['amount'],item['note'],user['id']))
            audit(db,user['id'],'payments',cursor.lastrowid,'migration',new=item)
        db.execute("INSERT INTO settings(key,value) VALUES('migration_done',?)",(datetime.now(timezone.utc).isoformat(),))
        audit(db,user['id'],'settings',None,'migration_completed',new=result['counts'])
    result['applied'] = True
    return result


@app.post('/api/import/plans')
def import_plans(apply: bool = False, source_hash: str | None = None, include_all: bool = False, plan_day: date | None = None, user=Depends(require('plans','processing_view','processing_edit'))):
    if apply and user['role'] != 'admin' and 'plans' not in user['permissions']:
        raise HTTPException(403,'Нет прав на обновление планов')
    if apply and (plan_day is None or plan_day > local_now().date()):
        raise HTTPException(422,'Укажите дату плана не позднее сегодняшнего дня')
    if apply and not source_hash:
        raise HTTPException(422,'Сначала выполните предварительную проверку импорта')
    import hashlib
    import re
    from urllib.request import Request, urlopen
    from importers import key, parse_plan
    with database() as db:
        setting = db.execute("SELECT value FROM settings WHERE key='google_url'").fetchone()
    url = setting['value'] if setting else ''
    match = re.fullmatch(r'https://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]+)(?:/[^?#]*)?(?:\?[^#]*)?(?:#.*)?',url)
    if not match:
        raise HTTPException(422,'Укажите в настройках ссылку на таблицу Google')
    export_url = 'https://docs.google.com/spreadsheets/d/' + match.group(1) + '/export?format=xlsx'
    try:
        request = Request(export_url,headers={'User-Agent':'PackagingTracker/1.0'})
        with urlopen(request,timeout=45) as response:
            raw = response.read(30*1024*1024+1)
        if len(raw) > 30*1024*1024:
            raise ValueError('Таблица превышает 30 МБ')
        rows, issues = parse_plan(raw)
        canonical = json.dumps({'rows':rows,'issues':issues},ensure_ascii=False,sort_keys=True,default=str).encode('utf-8')
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422,'Не удалось загрузить публичную таблицу планов: '+str(exc)) from exc
    with database() as db:
        if apply:
            db.execute('BEGIN IMMEDIATE')
        products = db.execute('SELECT * FROM products ORDER BY id').fetchall()
        packages = db.execute("SELECT * FROM packaging WHERE status='active' ORDER BY id").fetchall()
        mapping_state = {'products':[(p['id'],p['sku'],p['name'],p['packaging_id'],p['no_packaging']) for p in products],
                         'packages':[(p['id'],p['name']) for p in packages],
                         'plan_revision':db.execute('SELECT MAX(id) AS revision FROM mp_plans').fetchone()['revision']}
        digest = hashlib.sha256(canonical+json.dumps(mapping_state,ensure_ascii=False,sort_keys=True).encode('utf-8')).hexdigest()
        if apply and source_hash and source_hash != digest:
            raise HTTPException(409,'Таблица или связи изменились после предварительного просмотра; проверьте их заново')
        by_sku = {key(p['sku']):p['packaging_id'] for p in products if p['sku']}
        no_packaging_skus = {key(p['sku']) for p in products if p['sku'] and p['no_packaging']}
        by_name = {}
        for product in products:
            by_name.setdefault(key(product['name']),set()).add(product['packaging_id'])
        by_package = {}
        for package in packages:
            by_package.setdefault(key(package['name']),set()).add(package['id'])
        totals = {p['id']:[Decimal(0),Decimal(0)] for p in packages}
        package_names = {p['id']:p['name'] for p in packages}
        unmatched = []
        conflicts = []
        matching = {'sku':0,'suggested_name':0,'suggested_packaging':0}
        for row in rows:
            if row['sku'] and key(row['sku']) in no_packaging_skus:
                continue
            package_id = by_sku.get(key(row['sku'])) if row['sku'] else None
            if package_id not in totals:
                if row['ozon'] or row['wb'] or include_all:
                    suggestion = None
                    suggestion_source = None
                    table_suggestion = None
                    if package_id is not None:
                        reason = 'Артикул найден, но упаковка находится в архиве'
                    elif row['sku'] and key(row['sku']) in by_sku:
                        reason = 'Товар найден, но не привязан к упаковке'
                    elif not row['sku']:
                        reason = 'В таблице не указан артикул'
                    elif not row['packaging'] or row['packaging'] == '#N/A':
                        reason = 'Артикул не найден, упаковка в таблице не указана'
                    else:
                        reason = 'Артикул не найден; такой упаковки нет среди активных'
                    if package_id is None and row['sku']:
                        names = {p for p in by_name.get(key(row['name']),set()) if p in totals}
                        matches = by_package.get(key(row['packaging']),set())
                        box_id = next(iter(matches)) if len(matches) == 1 else None
                        if names and box_id is not None and box_id not in names:
                            reason = 'Название товара и упаковка в таблице указывают на разные позиции'
                        elif len(names) == 1:
                            suggestion = next(iter(names))
                            suggestion_source = 'name'
                        elif box_id is not None:
                            suggestion = box_id
                            suggestion_source = 'packaging'
                        if suggestion is not None:
                            reason = 'Проверьте предложенную упаковку для товара'
                            matching['suggested_'+suggestion_source] += 1
                            if suggestion == box_id:
                                table_suggestion = box_id
                        elif len(matches) > 1:
                            reason = 'Несколько активных упаковок с таким названием; выберите упаковку вручную'
                    unmatched.append({'row':row['row'],'sku':row['sku'],'name':row['name'],'packaging':row['packaging'],
                                      'ozon':str(row['ozon']),'wb':str(row['wb']),'message':reason,
                                      'linkable':bool(row['sku'] and row['name'] and package_id is None),
                                      'suggested_packaging_id':suggestion,'suggestion_source':suggestion_source,
                                      'table_packaging_id':table_suggestion})
                continue
            if row['ozon'] or row['wb']:
                matching['sku'] += 1
                source_box = key(row['packaging'])
                if source_box and not source_box.startswith('#') and source_box not in ('-','нет данных') and source_box != key(package_names[package_id]):
                    conflicts.append({'row':row['row'],'sku':row['sku'],'name':row['name'],'packaging':row['packaging'],
                                      'packaging_current':package_names[package_id], 'expected_packaging_id':package_id,
                                      'ozon':str(row['ozon']),'wb':str(row['wb']),'linkable':True,'conflict':True,
                                      'message':'Артикул найден, но упаковка в таблице отличается; учтена упаковка из справочника'})
            totals[package_id][0] += row['ozon']
            totals[package_id][1] += row['wb']
        if apply and issues:
            raise HTTPException(422,detail={'message':'Исправьте ошибки в планах перед импортом','issues':issues})
        now = datetime.now(timezone.utc).isoformat()
        changes = [{'id':p['id'],'name':p['name'],'ozon':str(totals[p['id']][0]),'wb':str(totals[p['id']][1]),
                    'total':str(sum(totals[p['id']]))} for p in packages]
        if apply:
            for record in changes:
                previous = db.execute('SELECT ozon,wb FROM mp_plans WHERE packaging_id=? ORDER BY imported_at DESC,id DESC LIMIT 1',(record['id'],)).fetchone()
                db.execute('INSERT INTO mp_plans(imported_at,packaging_id,ozon,wb,plan_day) VALUES(?,?,?,?,?)',
                           (now,record['id'],record['ozon'],record['wb'],plan_day.isoformat() if plan_day else None))
                audit(db,user['id'],'mp_plans',record['id'],'import',old=dict(previous) if previous else None,new=record)
        return {'applied':apply,'changes':changes,'unmatched':unmatched,'conflicts':conflicts,'issues':issues,'matching':matching,'source_hash':digest}


@app.get('/api/plan-history')
def plan_history(user=Depends(require('view'))):
    with database() as db:
        return [dict(row) for row in db.execute('SELECT m.*,p.name FROM mp_plans m JOIN packaging p ON p.id=m.packaging_id ORDER BY m.imported_at DESC,m.id DESC')]


class OrderExportInput(BaseModel):
    order_ids: list[int] = Field(min_length=1, max_length=10000)
    fields: list[Literal['packaging','quantity','day','note','remaining','plan','forecast','deadline']] = Field(min_length=1, max_length=8)


@app.post('/api/export/orders-selected.xlsx')
def export_selected_orders(data: OrderExportInput, user=Depends(require('view'))):
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from fastapi.responses import Response
    if len(set(data.order_ids)) != len(data.order_ids) or len(set(data.fields)) != len(data.fields):
        raise HTTPException(422,'Заявки и столбцы не должны повторяться')
    orders = {o['id']:o for o in get_orders(user) if o['status']=='active'}
    if any(order_id not in orders for order_id in data.order_ids):
        raise HTTPException(409,'Одна из заявок больше не активна. Обновите список и повторите выгрузку')
    packages = {p['id']:p for p in dashboard(user)}
    titles = {'packaging':'Упаковка','quantity':'Кол-во заказа','day':'Дата заказа','note':'Примечание',
              'remaining':'Осталось к поставке','plan':'Планы · всего','forecast':'Расчётный остаток','deadline':'Хватит до'}
    book = Workbook(); sheet = book.active; sheet.title = 'Заявки'
    sheet.append([titles[field] for field in data.fields])
    for order_id in data.order_ids:
        order=orders[order_id]; package=packages.get(order['packaging_id']); deadline='Нет данных'
        forecast_value=package.get('forecast') if package else None
        if package:
            deadline=package.get('stock_deadline') or 'Нет данных'
        values={'packaging':order['packaging_name'],'quantity':float(decimal(order['quantity'])),
                'day':order['day'],'note':order['note'],'remaining':float(decimal(order['remaining'])),
                'plan':float(decimal(package['plan']['total'])) if package and package['plan'] else None,
                'forecast':float(decimal(forecast_value)) if forecast_value is not None else None,'deadline':deadline}
        sheet.append([values[field] for field in data.fields])
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value,str): cell.data_type='s'
    sheet.freeze_panes='A2'; sheet.auto_filter.ref=sheet.dimensions
    for cell in sheet[1]:
        cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='24576B')
    for column in sheet.columns:
        sheet.column_dimensions[column[0].column_letter].width=min(55,max(14,max(len(str(c.value or '')) for c in column)+2))
    output=BytesIO(); book.save(output)
    return Response(content=output.getvalue(),media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',headers={'Content-Disposition':'attachment; filename="orders.xlsx"'})


@app.get('/api/export/{kind}.xlsx')
def export_xlsx(kind: Literal['orders','deliveries','payments'], user=Depends(require('view'))):
    if kind=='payments' and user['role'] != 'admin' and 'finance' not in user['permissions']:
        raise HTTPException(403,'Нет прав на просмотр оплат')
    from io import BytesIO
    from collections import defaultdict
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from fastapi.responses import Response
    book = Workbook()
    sheet = book.active
    sheet.title = {'orders':'Текущие заявки','deliveries':'История приходов','payments':'История оплат'}[kind]
    totals_month = defaultdict(Decimal)
    totals_year = defaultdict(Decimal)
    delivery_groups = {}
    with database() as db:
        if kind == 'orders':
            sheet.append(['Упаковка','Осталось к поставке, шт','Дата заказа','Примечание'])
            for row in db.execute('SELECT o.*,p.name FROM orders o JOIN packaging p ON p.id=o.packaging_id WHERE o.cancelled=0 ORDER BY o.day,o.id').fetchall():
                quantity = remaining(db,row)
                if quantity > 0:
                    sheet.append([row['name'],float(quantity),row['day'],row['note']])
        elif kind == 'deliveries':
            sheet.append(['Дата','Упаковка','Количество','Цена без НДС, BYN','Сумма с НДС, BYN','Автор'])
            for row in db.execute('SELECT d.day,d.total_override,p.name,di.quantity,di.price,u.login,d.id AS delivery_id FROM delivery_items di JOIN deliveries d ON d.id=di.delivery_id JOIN packaging p ON p.id=di.packaging_id JOIN users u ON u.id=d.author ORDER BY d.day,d.id,di.id'):
                group = delivery_groups.setdefault(row['delivery_id'],{'day':row['day'],'total_override':row['total_override'],'lines':[],'rows':[]})
                group['lines'].append((decimal(row['quantity']),decimal(row['price'])))
                group['rows'].append(dict(row))
            for group in delivery_groups.values():
                calculated = delivery_total(group['lines'])
                amount = decimal(group['total_override']) if group['total_override'] is not None else calculated
                totals_month[group['day'][:7]] += amount
                totals_year[group['day'][:4]] += amount
                for row,line_total in zip(group['rows'],allocated_delivery_totals(group['lines'])):
                    sheet.append([row['day'],row['name'],float(decimal(row['quantity'])),float(decimal(row['price'])),float(line_total),row['login']])
                if amount != calculated:
                    sheet.append([group['day'],'Корректировка суммы по ТТН',None,None,float(amount-calculated),group['rows'][0]['login']])
        else:
            sheet.append(['Дата','Оплачено с НДС, BYN','Примечание','Автор'])
            for row in db.execute('SELECT p.*,u.login FROM payments p JOIN users u ON u.id=p.author ORDER BY p.day,p.id'):
                amount = decimal(row['amount'])
                sheet.append([row['day'],float(amount),row['note'],row['login']])
                totals_month[row['day'][:7]] += amount
                totals_year[row['day'][:4]] += amount
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.font = Font(bold=True,color='FFFFFF')
        cell.fill = PatternFill('solid',fgColor='24576B')
    for column in sheet.columns:
        sheet.column_dimensions[column[0].column_letter].width = min(55,max(14,max(len(str(c.value or '')) for c in column)+2))
    if kind != 'orders':
        summary = book.create_sheet('Итоги')
        summary.append(['Период','Сумма с НДС, BYN'])
        for period,total in sorted(totals_month.items()):
            summary.append([period,float(total)])
        summary.append(['Итого за год',None])
        for period,total in sorted(totals_year.items()):
            summary.append([period,float(total)])
        summary.column_dimensions['A'].width = 22
        summary.column_dimensions['B'].width = 24
        summary.freeze_panes = 'A2'
    # Text supplied by users must remain text, including values beginning with '='.
    for worksheet in book.worksheets:
        for row in worksheet.iter_rows():
            for cell in row:
                if isinstance(cell.value,str):
                    cell.data_type='s'
    output = BytesIO()
    book.save(output)
    return Response(content=output.getvalue(),media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',headers={'Content-Disposition':f'attachment; filename="{kind}.xlsx"'})


from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from starlette.background import BackgroundTasks

log = logging.getLogger('packaging_tracker')
notification_lock = threading.Lock()
backup_lock = threading.Lock()
stop_scheduler = threading.Event()


def local_now():
    try:
        return datetime.now(ZoneInfo(os.environ.get('TZ','Europe/Minsk')))
    except ZoneInfoNotFoundError:
        return datetime.now().astimezone()


def check_notifications(daily=False):
    with notification_lock:
        with database() as db:
            settings = {row['key']:row['value'] for row in db.execute('SELECT key,value FROM settings')}
            existing = {row['packaging_id']:dict(row) for row in db.execute('SELECT * FROM notification_state')}
        token, chat = settings.get('telegram_token',''), settings.get('telegram_chat','')
        topic_id = settings.get('telegram_topic_id','')
        if not token or not chat:
            with database() as db:
                db.execute('UPDATE notification_state SET critical=0 WHERE critical<>0')
            return
        today = local_now().date().isoformat()
        items = dashboard(user=None)
        send, clear = [], []
        for item in items:
            state = existing.get(item['id'],{})
            eligible = item['critical'] or (not item['orders'] and item.get('coverage') == 'shortage')
            if not eligible:
                clear.append(item['id'])
            elif not state.get('critical') or (daily and state.get('last_sent_day') != today):
                send.append(item)
        batches, batch, size = [], [], 50
        for item in send:
            name=' '.join(item['name'].split())
            line = f"• {name}\r\nПрогноз: {notification_number(item['forecast'])} шт. · расход: {notification_number(item['monthly_consumption'])} шт./мес."
            if item.get('coverage') == 'shortage':
                line += f"\r\nРасчётный остаток на сегодня: {notification_number(item['forecast_current'])} шт. · потребность до конца плана: {notification_number(item['remaining_demand'])} шт."
            if item['orders']:
                details=[f"{notification_number(o['remaining'])} шт. от {o['day']}" for o in item['orders'][:5]]
                if len(item['orders'])>5:
                    details.append(f"ещё {len(item['orders'])-5}")
                line += '\r\nЗаявка: '+ '; '.join(details) + '. Проверьте поставку.'
            else:
                line += '\r\nЗаявка: нет.'
            if batch and size + len(line) + 2 > 3800:
                batches.append(batch)
                batch, size = [], 50
            batch.append((item,line))
            size += len(line) + 2
        if batch:
            batches.append(batch)
        sent = []
        for batch in batches:
            lines = ['⚠ Нехватка упаковки:'] + [line for _,line in batch]
            try:
                send_telegram_message(token,chat,topic_id,'\r\n\r\n'.join(lines))
                sent.extend(item for item,_ in batch)
            except TelegramError as exc:
                log.warning('Не удалось отправить уведомление Telegram: %s; повтор при следующей проверке',exc)
                break
        with database() as db:
            for package_id in clear:
                db.execute('INSERT INTO notification_state(packaging_id,critical) VALUES(?,0) ON CONFLICT(packaging_id) DO UPDATE SET critical=0',(package_id,))
            for item in sent:
                db.execute('INSERT INTO notification_state(packaging_id,critical,last_sent_day) VALUES(?,1,?) ON CONFLICT(packaging_id) DO UPDATE SET critical=1,last_sent_day=excluded.last_sent_day',(item['id'],today))


def notification_number(value):
    from decimal import ROUND_HALF_UP
    rounded=decimal(value).quantize(Decimal('1'),rounding=ROUND_HALF_UP)
    return f"{int(rounded):,}".replace(',', ' ')


class TelegramError(Exception):
    pass


def send_telegram_message(token,chat,topic_id,message_text):
    import urllib.parse
    import urllib.request
    import urllib.error
    message={'chat_id':chat,'text':message_text}
    if topic_id:
        message['message_thread_id']=topic_id
    payload=urllib.parse.urlencode(message).encode('utf-8')
    request=urllib.request.Request('https://api.telegram.org/bot'+token+'/sendMessage',data=payload,method='POST')
    try:
        with urllib.request.urlopen(request,timeout=15) as response:
            result=json.loads(response.read(65536))
            if not isinstance(result,dict) or not result.get('ok'):
                raise TelegramError('Telegram не принял сообщение')
    except urllib.error.HTTPError as exc:
        raise TelegramError(f'Telegram вернул код {exc.code}; проверьте токен, ID группы, ID темы и права бота') from None
    except (OSError,ValueError) as exc:
        raise TelegramError('Не удалось связаться с Telegram или прочитать ответ') from None


@app.post('/api/notifications/test')
def test_telegram_notification(user=Depends(admin)):
    with database() as db:
        settings={row['key']:row['value'] for row in db.execute('SELECT key,value FROM settings')}
    token,chat=settings.get('telegram_token',''),settings.get('telegram_chat','')
    if not token or not chat:
        raise HTTPException(422,'Сначала сохраните токен и ID чата Telegram в настройках')
    try:
        send_telegram_message(token,chat,settings.get('telegram_topic_id',''),'Проверка уведомлений приложения «Учёт упаковки».')
    except TelegramError as exc:
        raise HTTPException(502,str(exc)) from None
    return {'ok':True}


def read_backup_status():
    try:
        value=json.loads((DATA / 'backup-status.json').read_text(encoding='utf-8'))
        if not isinstance(value,dict):
            return {}
        day=value.get('backup_day','')
        filename=value.get('backup_file') or (f'packaging-{day}.sqlite3' if isinstance(day,str) else '')
        value['available']=bool(isinstance(filename,str) and re.fullmatch(r'packaging-\d{4}-\d{2}-\d{2}(?:-(?:00|12))?\.sqlite3',filename) and (DATA/'backups'/filename).is_file())
        try:
            verified=datetime.fromisoformat(value['last_verified_at'])
            value['stale']=datetime.now(timezone.utc)-verified>timedelta(hours=24)
        except (KeyError,ValueError,TypeError):
            value['stale']=True
        return value
    except (OSError,ValueError):
        return {}


def write_backup_status(success, target=None):
    status=read_backup_status()
    now=datetime.now(timezone.utc).isoformat()
    if success:
        status.update({'last_verified_at':now,'backup_day':target.stem.removeprefix('packaging-')[:10],
                       'backup_file':target.name,'size_bytes':target.stat().st_size,'last_error_at':None})
    else:
        status['last_error_at']=now
    temporary=DATA / ('backup-status-'+secrets.token_hex(8)+'.tmp')
    try:
        with os.fdopen(os.open(temporary,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'w',encoding='utf-8') as output:
            json.dump(status,output,ensure_ascii=False)
        temporary.replace(DATA / 'backup-status.json')
    except OSError:
        log.exception('Не удалось сохранить состояние резервной копии')
    finally:
        try: temporary.unlink(missing_ok=True)
        except OSError: pass


def verify_backup(db):
    rows=[row[0] for row in db.execute('PRAGMA integrity_check')]
    if rows != ['ok']:
        raise sqlite3.DatabaseError('Проверка целостности резервной копии не пройдена')
    tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'users','access_roles','audit_log','packaging','products','orders','deliveries','delivery_items','delivery_requests','stocktakes','stocktake_items','payments','settings','mp_plans','price_history','price_invoices'}.issubset(tables):
        raise sqlite3.DatabaseError('В резервной копии отсутствуют таблицы приложения')


def backup_database():
    # Avoid concurrent attempts in this process; each attempt has its own temp file.
    if not backup_lock.acquire(blocking=False):
        return
    try:
        return create_scheduled_backup()
    finally:
        backup_lock.release()


def create_scheduled_backup():
    target_dir=DATA / 'backups'
    now=local_now()
    slot='00' if now.hour<12 else '12'
    target=target_dir / ('packaging-'+now.date().isoformat()+'-'+slot+'.sqlite3')
    temporary=target.with_name(target.stem+'-'+secrets.token_hex(8)+'.tmp')
    try:
        target_dir.mkdir(exist_ok=True)
        if target.exists():
            return
        source_uri=DB.resolve().as_uri()+'?mode=ro'
        with closing(sqlite3.connect(source_uri,uri=True)) as source, closing(sqlite3.connect(temporary)) as destination:
            source.backup(destination)
            verify_backup(destination)
        temporary.replace(target)
        write_backup_status(True,target)
        owned=[path for path in target_dir.glob('packaging-*.sqlite3') if re.fullmatch(r'packaging-\d{4}-\d{2}-\d{2}(?:-(?:00|12))?\.sqlite3',path.name)]
        for old in sorted((path for path in owned if path != target),reverse=True)[13:]:
            try: old.unlink()
            except OSError: log.exception('Не удалось удалить старую резервную копию')
    except Exception:
        write_backup_status(False)
        raise
    finally:
        try: temporary.unlink(missing_ok=True)
        except OSError: log.exception('Не удалось удалить временный файл копии')


def scheduler_loop():
    retry_at=0
    def try_backup():
        nonlocal retry_at
        if time.monotonic()<retry_at:
            return
        try:
            backup_database()
            retry_at=0
        except Exception:
            retry_at=time.monotonic()+900
            log.exception('Ошибка создания резервной копии; следующая попытка не ранее чем через 15 минут')
    try_backup()
    try:
        check_notifications()
    except Exception:
        log.exception('Ошибка проверки уведомлений при запуске')
    while not stop_scheduler.wait(60):
        try:
            now = local_now()
        except Exception:
            log.exception('Ошибка определения времени фоновых задач')
            continue
        try_backup()
        try:
            with database() as db:
                row = db.execute("SELECT value FROM settings WHERE key='telegram_time'").fetchone()
            check_notifications(daily=now.strftime('%H:%M') >= (row['value'] if row else '09:00'))
        except Exception:
            log.exception('Ошибка фоновой проверки уведомлений')


@app.on_event('startup')
def start_scheduler():
    stop_scheduler.clear()
    threading.Thread(target=scheduler_loop,daemon=True,name='packaging-scheduler').start()


@app.on_event('shutdown')
def shutdown_scheduler():
    stop_scheduler.set()


@app.middleware('http')
async def notify_after_mutation(request, call_next):
    ingress = request.headers.get('x-ingress-path','')
    if re.fullmatch(r'/api/hassio_ingress/[A-Za-z0-9_-]+/?',ingress):
        request.state.ingress_path = ingress.rstrip('/')
    response = await call_next(request)
    if request.method == 'GET' and request.scope['path'].startswith('/static/'):
        response.headers['Cache-Control'] = 'no-cache'
    prefixes = ('/api/packaging','/api/orders','/api/stocktakes','/api/deliveries','/api/import','/api/settings')
    if request.method in ('POST','PUT','DELETE') and request.scope['path'].startswith(prefixes) and 200 <= response.status_code < 300:
        if response.background is None:
            response.background = BackgroundTasks()
        response.background.add_task(check_notifications)
    return response


@app.post('/api/payments', status_code=201)
def create_payment(data: PaymentInput, user=Depends(require('payments'))):
    if data.day > local_now().date():
        raise HTTPException(422,'Дата оплаты не может быть в будущем')
    with database() as db:
        cursor = db.execute('INSERT INTO payments(day,amount,note,author) VALUES(?,?,?,?)',(data.day.isoformat(),str(data.amount),data.note,user['id']))
        audit(db,user['id'],'payments',cursor.lastrowid,'create',new=data.model_dump(mode='json'))
        return {'id':cursor.lastrowid}


@app.put('/api/payments/{payment_id}')
def update_payment(payment_id: int, data: PaymentInput, user=Depends(require('payments'))):
    if data.day > local_now().date():
        raise HTTPException(422,'Дата оплаты не может быть в будущем')
    with database() as db:
        old=db.execute('SELECT * FROM payments WHERE id=?',(payment_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Оплата не найдена')
        db.execute('UPDATE payments SET day=?,amount=?,note=? WHERE id=?',(data.day.isoformat(),str(data.amount),data.note,payment_id))
        audit(db,user['id'],'payments',payment_id,'update',old=dict(old),new=data.model_dump(mode='json'))
    return {'ok':True}


@app.delete('/api/payments/{payment_id}')
def delete_payment(payment_id: int, user=Depends(require('payments_delete'))):
    with database() as db:
        old=db.execute('SELECT * FROM payments WHERE id=?',(payment_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Оплата не найдена')
        db.execute('DELETE FROM payments WHERE id=?',(payment_id,))
        audit(db,user['id'],'payments',payment_id,'delete',old=dict(old))
    return {'ok':True}


@app.get('/api/dashboard')
def dashboard(user=Depends(require('view'))):
    from collections import defaultdict
    today=local_now().date()
    today_text=today.isoformat()
    with database() as db:
        # A single read transaction makes all sections reflect the same snapshot.
        db.execute('BEGIN')
        packages=db.execute("SELECT * FROM packaging WHERE status='active' ORDER BY name").fetchall()
        stocks={}; samples=defaultdict(list)
        for r in db.execute("""SELECT * FROM (
            SELECT si.packaging_id,s.day,s.created_at,si.quantity,
                   ROW_NUMBER() OVER (PARTITION BY si.packaging_id ORDER BY s.day DESC,s.id DESC) AS position
            FROM stocktake_items si JOIN stocktakes s ON s.id=si.stocktake_id
            JOIN packaging p ON p.id=si.packaging_id AND p.status='active' WHERE s.day<=?
            ) WHERE position=1""",(today_text,)):
            stocks[r['packaging_id']]={'day':r['day'],'created_at':r['created_at'],'quantity':r['quantity']}
        sample_start=(today-timedelta(days=90)).isoformat()
        for r in db.execute("""SELECT si.packaging_id,s.day,si.quantity
            FROM stocktake_items si JOIN stocktakes s ON s.id=si.stocktake_id
            JOIN packaging p ON p.id=si.packaging_id AND p.status='active'
            WHERE s.day BETWEEN ? AND ? ORDER BY si.packaging_id,s.day,s.id""",(sample_start,today_text)):
            samples[r['packaging_id']].append(Movement(date.fromisoformat(r['day']),decimal(r['quantity'])))
        movements=defaultdict(list); last_deliveries={}
        for r in db.execute("""SELECT * FROM (
            SELECT di.packaging_id,d.day,di.quantity,ROW_NUMBER() OVER
                (PARTITION BY di.packaging_id ORDER BY d.day DESC,d.id DESC,di.id DESC) AS position
            FROM delivery_items di JOIN deliveries d ON d.id=di.delivery_id
            JOIN packaging p ON p.id=di.packaging_id AND p.status='active' WHERE d.day<=?
            ) WHERE position=1""",(today_text,)):
            last_deliveries[r['packaging_id']]={'day':r['day'],'quantity':r['quantity']}
        movement_start=min([sample_start]+[stock['day'] for stock in stocks.values()])
        for r in db.execute("""SELECT di.packaging_id,d.day,d.created_at,di.quantity,d.id AS delivery_id,di.id AS item_id
            FROM delivery_items di JOIN deliveries d ON d.id=di.delivery_id
            JOIN packaging p ON p.id=di.packaging_id AND p.status='active'
            WHERE d.day BETWEEN ? AND ? ORDER BY di.id""",(movement_start,today_text)):
            pid=r['packaging_id']
            movements[pid].append(Movement(date.fromisoformat(r['day']),decimal(r['quantity']),datetime.fromisoformat(r['created_at']) if r['created_at'] else None))
        prices={};price_finished=set()
        for r in db.execute("""SELECT * FROM (
            SELECT di.packaging_id,di.price AS price,d.day AS day,COALESCE(d.created_at,'') AS recorded,
                   di.id AS sequence,'delivery' AS kind,d.id AS document_id,NULL AS history_id
            FROM delivery_items di JOIN deliveries d ON d.id=di.delivery_id
            JOIN packaging p ON p.id=di.packaging_id AND p.status='active'
            UNION ALL
            SELECT ph.packaging_id,ph.new_price,ph.event_day,ph.occurred_at,ph.id,'invoice',ph.invoice_id,ph.id
            FROM price_history ph JOIN packaging p ON p.id=ph.packaging_id AND p.status='active'
            WHERE ph.action='invoice' AND ph.new_price IS NOT NULL
            ) WHERE day<=? ORDER BY packaging_id,day DESC,recorded DESC,sequence DESC""",(today_text,)):
            pid=r['packaging_id']
            if pid not in prices:
                prices[pid]={'current':r['price'],'source':{key:r[key] for key in ('day','kind','document_id','history_id')}}
            elif pid not in price_finished:
                if decimal(r['price']) != decimal(prices[pid]['current']):
                    price_finished.add(pid)
                else:
                    prices[pid]['source']={key:r[key] for key in ('day','kind','document_id','history_id')}
        plans={}
        for r in db.execute("""SELECT * FROM (
            SELECT m.packaging_id,m.ozon,m.wb,m.imported_at,m.plan_day,ROW_NUMBER() OVER
                (PARTITION BY m.packaging_id ORDER BY m.imported_at DESC,m.id DESC) AS position
            FROM mp_plans m JOIN packaging p ON p.id=m.packaging_id AND p.status='active'
            ) WHERE position=1"""):
            plans[r['packaging_id']]={'ozon':r['ozon'],'wb':r['wb'],'imported_at':r['imported_at'],'plan_day':r['plan_day']}
        order_lines=defaultdict(list)
        for r in db.execute("""SELECT di.order_id,di.quantity,di.force_closed FROM delivery_items di
            JOIN deliveries d ON d.id=di.delivery_id JOIN orders o ON o.id=di.order_id AND o.cancelled=0
            JOIN packaging p ON p.id=o.packaging_id AND p.status='active'
            ORDER BY d.day,d.id,di.id"""):
            order_lines[r['order_id']].append((decimal(r['quantity']),bool(r['force_closed'])))
        orders=defaultdict(list)
        for r in db.execute("""SELECT o.* FROM orders o JOIN packaging p ON p.id=o.packaging_id AND p.status='active'
            WHERE o.cancelled=0 ORDER BY o.day,o.id"""):
            outstanding=order_remaining(decimal(r['quantity']),order_lines[r['id']])
            if outstanding>0: orders[r['packaging_id']].append({**dict(r),'remaining':str(outstanding)})
        products=defaultdict(list)
        for r in db.execute("""SELECT pr.packaging_id,pr.id,pr.name,pr.sku,pr.note FROM products pr
            JOIN packaging p ON p.id=pr.packaging_id AND p.status='active' ORDER BY pr.name"""):
            products[r['packaging_id']].append({'id':r['id'],'name':r['name'],'sku':r['sku'],'note':r['note']})
        result=[]
        for package in packages:
            pid=package['id'];item=dict(package);stock=stocks.get(pid)
            item['stock']=stock;item['forecast']=None;item['deviation_percent']=None
            item['critical']=False;item['deviation_alert']=False
            if stock:
                monthly=decimal(package['monthly_consumption'])
                recorded=datetime.fromisoformat(stock['created_at']) if stock['created_at'] else None
                calculated=forecast(decimal(stock['quantity']),date.fromisoformat(stock['day']),movements[pid],monthly,today,recorded)
                item['forecast']=str(calculated)
                item['critical']=calculated < monthly * Decimal(20) / Decimal(30)
                difference=deviation(samples[pid],movements[pid],monthly,today)
                if difference is not None:
                    item['deviation_percent']=str(difference);item['deviation_alert']=abs(difference)>=20
            price=prices.get(pid)
            item['current_price']=price['current'] if price else (package['migration_price'] or package['initial_price'])
            item['price_source']=price['source'] if price else None
            plan=plans.get(pid)
            item['plan']=dict(plan) if plan else None
            if plan: item['plan']['total']=str(decimal(plan['ozon'])+decimal(plan['wb']))
            item['orders']=orders[pid]
            item['forecast_before_plans']=item['forecast'];item['coverage']=None;item['stock_deadline']=None
            if stock:
                plan_date=date.fromisoformat(plan['plan_day']) if plan and plan['plan_day'] else None
                total=decimal(item['plan']['total']) if plan else Decimal(0)
                projection=plan_forecast(decimal(stock['quantity']),date.fromisoformat(stock['day']),movements[pid],monthly,today,plan_date,total,recorded)
                item['forecast_current']=str(projection['current']);item['forecast']=str(projection['forecast'])
                item['forecast_date']=projection['target'].isoformat()
                item['critical']=projection['forecast'] < projection['daily_rate'] * Decimal(20) or projection['forecast'] < 0
                item['stock_deadline']=stock_deadline(projection['current'],today,projection['daily_rate'],projection['plan_end'],monthly)
                demand=projection['future_usage'];item['remaining_demand']=str(demand)
                measured=projection['current'];ordered=sum((decimal(o['remaining']) for o in item['orders']),Decimal(0))
                if plan_date and projection['plan_end'] and today < projection['plan_end']:
                    item['coverage']='stock' if measured>=demand else ('order' if measured+ordered>=demand else 'shortage')
            item['products']=products[pid];item['last_delivery']=last_deliveries.get(pid)
            result.append(item)
        return result


@app.get('/api/packaging/{packaging_id}/forecast-details')
def forecast_details(packaging_id: int, user=Depends(require('view'))):
    """Explain one freshly calculated forecast using one consistent database snapshot."""
    today=local_now().date()
    with database() as db:
        db.execute('BEGIN')
        package=db.execute("SELECT id,name,monthly_consumption FROM packaging WHERE id=? AND status='active'",(packaging_id,)).fetchone()
        if not package:
            raise HTTPException(status_code=404,detail='Активная упаковка не найдена')
        stock=db.execute('''SELECT s.id,s.day,s.created_at,si.quantity FROM stocktake_items si
            JOIN stocktakes s ON s.id=si.stocktake_id WHERE si.packaging_id=? AND s.day<=?
            ORDER BY s.day DESC,s.id DESC LIMIT 1''',(packaging_id,today.isoformat())).fetchone()
        plan=db.execute('''SELECT ozon,wb,imported_at,plan_day FROM mp_plans WHERE packaging_id=?
            ORDER BY imported_at DESC,id DESC LIMIT 1''',(packaging_id,)).fetchone()
        plan=dict(plan) if plan else None
        if plan:
            plan['total']=str(decimal(plan['ozon'])+decimal(plan['wb']))
        result={'packaging_id':package['id'],'name':package['name'],'calculation_date':today.isoformat(),
                'monthly_consumption':package['monthly_consumption'],'stock':dict(stock) if stock else None,'plan':plan}
        if not stock:
            return {**result,'calculation':None}
        movements=[]
        for r in db.execute('''SELECT d.id AS delivery_id,di.id AS item_id,d.day,d.created_at,di.quantity
            FROM delivery_items di JOIN deliveries d ON d.id=di.delivery_id
            WHERE di.packaging_id=? AND d.day BETWEEN ? AND ? ORDER BY d.day,d.id,di.id''',
                            (packaging_id,stock['day'],today.isoformat())):
            movements.append(Movement(date.fromisoformat(r['day']),decimal(r['quantity']),
                datetime.fromisoformat(r['created_at']) if r['created_at'] else None,r['delivery_id'],r['item_id']))
        recorded=datetime.fromisoformat(stock['created_at']) if stock['created_at'] else None
        plan_date=date.fromisoformat(plan['plan_day']) if plan and plan['plan_day'] else None
        projection=plan_forecast(decimal(stock['quantity']),date.fromisoformat(stock['day']),movements,
            decimal(package['monthly_consumption']),today,plan_date,decimal(plan['total']) if plan else Decimal(0),recorded,include_details=True)
        details=projection['details']
        included_ids={x.item_id for x in details['included']}
        def movement_json(movement):
            return {'delivery_id':movement.document_id,'item_id':movement.item_id,'day':movement.day.isoformat(),
                    'quantity':str(movement.quantity),'recorded_at':movement.recorded_at.isoformat() if movement.recorded_at else None}
        def period_json(period):
            return {key:(value.isoformat() if isinstance(value,date) else str(value) if isinstance(value,Decimal) else value)
                    for key,value in period.items()}
        result['calculation']={'current':str(projection['current']),'forecast':str(projection['forecast']),
            'forecast_date':projection['target'].isoformat(),'plan_end':projection['plan_end'].isoformat() if projection['plan_end'] else None,
            'baseline_rate':str(details['baseline_rate']),'plan_daily_rate':str(details['plan_daily_rate']) if details['plan_daily_rate'] is not None else None,
            'plan_rate':str(details['plan_rate']) if details['plan_rate'] is not None else None,
            'incoming_total':str(details['incoming']),'past_usage':str(details['past_usage']),'future_usage':str(projection['future_usage']),
            'past':period_json(details['past']),'future':period_json(details['future']),
            'included_deliveries':[movement_json(x) for x in details['included']],
            'excluded_same_day':[movement_json(x) for x in movements if x.day.isoformat()==stock['day'] and x.item_id not in included_ids]}
        return result


def current_package_price(db, package):
    row=db.execute('''SELECT price FROM (
        SELECT di.price AS price,d.day AS day,COALESCE(d.created_at,'') AS recorded,di.id AS sequence
        FROM delivery_items di JOIN deliveries d ON d.id=di.delivery_id WHERE di.packaging_id=?
        UNION ALL
        SELECT new_price AS price,event_day AS day,occurred_at AS recorded,id AS sequence
        FROM price_history WHERE packaging_id=? AND action='invoice' AND new_price IS NOT NULL
        ) WHERE day<=? ORDER BY day DESC,recorded DESC,sequence DESC LIMIT 1''',
        (package['id'],package['id'],local_now().date().isoformat())).fetchone()
    return row['price'] if row else (package['migration_price'] or package['initial_price'])


def current_price_source(db, package):
    # Use the same ordering as current_package_price; repeated equal prices do
    # not make a later document the date of the last price *change*.
    rows = db.execute('''SELECT * FROM (
        SELECT di.price AS price,d.day AS day,COALESCE(d.created_at,'') AS recorded,
               di.id AS sequence,'delivery' AS kind,d.id AS document_id,NULL AS history_id
        FROM delivery_items di JOIN deliveries d ON d.id=di.delivery_id WHERE di.packaging_id=?
        UNION ALL
        SELECT new_price,event_day,occurred_at,id,'invoice',invoice_id,id
        FROM price_history WHERE packaging_id=? AND action='invoice' AND new_price IS NOT NULL
        ) WHERE day<=? ORDER BY day DESC,recorded DESC,sequence DESC''',
        (package['id'],package['id'],local_now().date().isoformat())).fetchall()
    if not rows:
        return None
    latest = rows[0]
    source = latest
    for row in rows[1:]:
        if decimal(row['price']) != decimal(latest['price']):
            break
        source = row
    return {'day':source['day'],'kind':source['kind'],'document_id':source['document_id'],
            'history_id':source['history_id']}


@app.get('/api/finance')
def get_finance(user=Depends(require('view'))):
    with database() as db:
        opening = decimal(db.execute("SELECT value FROM settings WHERE key='opening_debt'").fetchone()['value'])
        deliveries = []
        for row in db.execute('SELECT d.*,u.login FROM deliveries d JOIN users u ON u.id=d.author ORDER BY d.day DESC,d.id DESC').fetchall():
            record = dict(row)
            items = [dict(x) for x in db.execute('SELECT di.*,p.name AS packaging_name,o.day AS order_day FROM delivery_items di JOIN packaging p ON p.id=di.packaging_id LEFT JOIN orders o ON o.id=di.order_id WHERE di.delivery_id=?',(row['id'],))]
            record['items'] = items
            calculated = delivery_total((decimal(x['quantity']),decimal(x['price'])) for x in items)
            record['calculated_total'] = str(calculated)
            record['total'] = str(decimal(row['total_override']) if row['total_override'] is not None else calculated)
            deliveries.append(record)
        if user['role'] != 'admin' and 'finance' not in user['permissions']:
            return {'opening_debt':None,'debt':None,'deliveries':deliveries,'payments':[]}
        payments = [dict(row) for row in db.execute('SELECT p.*,u.login FROM payments p JOIN users u ON u.id=p.author ORDER BY p.day DESC,p.id DESC')]
        today = local_now().date()
        overdue, suggested = daily_payment(opening, ((date.fromisoformat(x['day']),decimal(x['total'])) for x in deliveries), ((date.fromisoformat(x['day']),decimal(x['amount'])) for x in payments), today)
        return {'opening_debt':str(opening), 'debt':str(debt(opening,(decimal(x['total']) for x in deliveries if date.fromisoformat(x['day']) <= today),(decimal(x['amount']) for x in payments if date.fromisoformat(x['day']) <= today))), 'overdue':str(overdue), 'daily_payment':str(suggested + overdue), 'payment_calculation_date':today.isoformat(), 'deliveries':deliveries, 'payments':payments}


@app.get('/api/stocktakes')
def get_stocktakes(user=Depends(require('view'))):
    with database() as db:
        rows = [dict(row) for row in db.execute('SELECT s.*,u.login FROM stocktakes s JOIN users u ON u.id=s.author ORDER BY s.day DESC,s.id DESC')]
        for row in rows:
            row['items'] = [dict(item) for item in db.execute('SELECT si.*,p.name FROM stocktake_items si JOIN packaging p ON p.id=si.packaging_id WHERE si.stocktake_id=?',(row['id'],))]
        return rows


@app.get('/api/prices')
def get_prices(user=Depends(require('price_history','prices'))):
    with database() as db:
        return [dict(row) for row in db.execute('SELECT ph.*,p.name,u.login FROM price_history ph JOIN packaging p ON p.id=ph.packaging_id JOIN users u ON u.id=ph.author ORDER BY ph.id DESC')]


class InvoicePrice(BaseModel):
    packaging_id: int
    day: date
    price: Decimal = Field(ge=0, allow_inf_nan=False)
    expected_price: Decimal = Field(ge=0, allow_inf_nan=False)


class InvoiceLine(BaseModel):
    packaging_id: int
    price: Decimal = Field(ge=0, allow_inf_nan=False)
    expected_price: Decimal = Field(ge=0, allow_inf_nan=False)


class InvoiceBatch(BaseModel):
    day: date
    items: list[InvoiceLine] = Field(min_length=1)


@app.post('/api/prices/invoices',status_code=201)
def invoice_prices(data: InvoiceBatch,user=Depends(require('prices'))):
    ids = [item.packaging_id for item in data.items]
    if len(set(ids)) != len(ids):
        raise HTTPException(422,'Упаковка повторяется в счёте')
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        checked = []
        for item in data.items:
            package = db.execute("SELECT * FROM packaging WHERE id=? AND status='active'",(item.packaging_id,)).fetchone()
            if not package:
                raise HTTPException(404,'Активная упаковка не найдена')
            old = current_package_price(db,package)
            if decimal(old) != item.expected_price:
                raise HTTPException(409,f'Текущая цена изменилась: {package["name"]}; обновите данные и проверьте цены заново')
            checked.append((item,package,old))
        cursor = db.execute('INSERT INTO price_invoices(day,author,created_at) VALUES(?,?,?)',
                            (data.day.isoformat(),user['id'],datetime.now(timezone.utc).isoformat()))
        invoice_id = cursor.lastrowid
        for item,package,old in checked:
            price_event(db,user['id'],package['id'],'invoice',day=data.day.isoformat(),invoice_id=invoice_id,old=old,new=item.price)
            audit(db,user['id'],'price_history',package['id'],'invoice',old={'price':old},
                  new={'invoice_id':invoice_id,'day':data.day.isoformat(),'price':str(item.price)})
    return {'id':invoice_id}


@app.post('/api/prices/invoice',status_code=201)
def invoice_price(data: InvoicePrice,user=Depends(require('prices'))):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        package=db.execute("SELECT * FROM packaging WHERE id=? AND status='active'",(data.packaging_id,)).fetchone()
        if not package:
            raise HTTPException(404,'Активная упаковка не найдена')
        old=current_package_price(db,package)
        if decimal(old)!=data.expected_price:
            raise HTTPException(409,'Текущая цена изменилась; обновите данные и проверьте цену заново')
        price_event(db,user['id'],package['id'],'invoice',day=data.day.isoformat(),old=old,new=data.price)
        audit(db,user['id'],'price_history',package['id'],'invoice',old={'price':old},new=data.model_dump(mode='json'))
    return {'ok':True}


class RoleInput(BaseModel):
    name: str = Field(min_length=1,max_length=100)
    permissions: list[str] = Field(default_factory=list)


def checked_role_input(data):
    name=data.name.strip()
    if not name or name.casefold()=='администратор':
        raise HTTPException(422,'Укажите другое название роли')
    permissions=list(dict.fromkeys(data.permissions))
    if set(permissions)-set(ROLE_PERMISSIONS):
        raise HTTPException(422,'Неизвестное разрешение')
    if 'view' not in permissions:
        raise HTTPException(422,'Для работы приложения требуется основной просмотр')
    for action,required in [('processing_edit','processing_view'),('prices','price_history'),('payments','finance'),('payments_delete','finance')]:
        if action in permissions and required not in permissions:
            raise HTTPException(422,f'Для разрешения «{ROLE_PERMISSIONS[action]}» необходимо «{ROLE_PERMISSIONS[required]}»')
    return name,permissions


@app.get('/api/roles')
def list_roles(user=Depends(admin)):
    with database() as db:
        roles=[{**dict(row),'permissions':json.loads(row['permissions'])} for row in db.execute('SELECT * FROM access_roles ORDER BY name')]
    return {'roles':roles,'permissions':ROLE_PERMISSIONS}


@app.post('/api/roles',status_code=201)
def create_role(data: RoleInput,user=Depends(admin)):
    name,permissions=checked_role_input(data)
    with database() as db:
        try:
            role_id=db.execute('INSERT INTO access_roles(name,permissions) VALUES(?,?)',(name,json.dumps(permissions))).lastrowid
        except sqlite3.IntegrityError:
            raise HTTPException(409,'Роль с таким названием уже существует')
        audit(db,user['id'],'roles',role_id,'create',new={'name':name,'permissions':permissions})
    return {'id':role_id}


@app.put('/api/roles/{role_id}')
def update_role(role_id:int,data: RoleInput,user=Depends(admin)):
    name,permissions=checked_role_input(data)
    with database() as db:
        old=db.execute('SELECT * FROM access_roles WHERE id=?',(role_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Роль не найдена')
        try:
            db.execute('UPDATE access_roles SET name=?,permissions=? WHERE id=?',(name,json.dumps(permissions),role_id))
        except sqlite3.IntegrityError:
            raise HTTPException(409,'Роль с таким названием уже существует')
        db.execute('UPDATE users SET token_version=token_version+1 WHERE role=? AND access_role_id=?',('warehouse',role_id))
        audit(db,user['id'],'roles',role_id,'update',old={'name':old['name'],'permissions':json.loads(old['permissions'])},new={'name':name,'permissions':permissions})
    return {'ok':True}


class UserInput(Credentials):
    role: str


def resolve_user_role(db, value):
    if value == 'admin':
        return 'admin',None
    if value == 'warehouse':
        role=db.execute("SELECT id FROM access_roles WHERE system_key='warehouse'").fetchone()
    elif re.fullmatch(r'role:[1-9][0-9]*',value):
        role=db.execute('SELECT id FROM access_roles WHERE id=?',(int(value[5:]),)).fetchone()
    else:
        role=None
    if not role:
        raise HTTPException(422,'Выберите существующую роль')
    return 'warehouse',role['id']


@app.get('/api/users')
def list_users(user=Depends(admin)):
    with database() as db:
        return [dict(row) for row in db.execute('''SELECT u.id,u.login,u.role,u.access_role_id,
          CASE WHEN u.role='admin' THEN 'Администратор' ELSE COALESCE(r.name,'Кладовщик') END AS role_name
          FROM users u LEFT JOIN access_roles r ON r.id=COALESCE(u.access_role_id,
            (SELECT id FROM access_roles WHERE system_key='warehouse')) WHERE u.active=1 ORDER BY u.login''')]


@app.post('/api/users', status_code=201)
def create_user(data: UserInput, user=Depends(admin)):
    if data.role == 'admin' and len(data.password) < 12:
        raise HTTPException(422,'Пароль администратора должен содержать не менее 12 символов')
    with database() as db:
        legacy_role,role_id=resolve_user_role(db,data.role)
        try:
            cursor = db.execute('INSERT INTO users(login,password_hash,role,access_role_id) VALUES(?,?,?,?)',(data.login,passwords.hash(data.password),legacy_role,role_id))
        except sqlite3.IntegrityError:
            raise HTTPException(409,'Логин уже занят')
        audit(db,user['id'],'users',cursor.lastrowid,'create',new={'login':data.login,'role':data.role})
        return {'id':cursor.lastrowid}


class UserUpdate(BaseModel):
    role: str
    password: str | None = Field(default=None,min_length=4,max_length=200)


@app.put('/api/users/{user_id}')
def update_user(user_id: int, data: UserUpdate, user=Depends(admin)):
    if data.role == 'admin' and data.password is not None and len(data.password)<12:
        raise HTTPException(422,'Пароль администратора должен содержать не менее 12 символов')
    with database() as db:
        legacy_role,role_id=resolve_user_role(db,data.role)
        old = db.execute('SELECT * FROM users WHERE id=? AND active=1',(user_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Пользователь не найден')
        if old['role'] != 'admin' and legacy_role == 'admin' and not data.password:
            raise HTTPException(422,'Для назначения администратором задайте новый пароль')
        if old['role']=='admin' and legacy_role!='admin' and db.execute("SELECT count(*) FROM users WHERE active=1 AND role='admin'").fetchone()[0] <= 1:
            raise HTTPException(409,'Нельзя изменить роль последнего администратора')
        password_hash = passwords.hash(data.password) if data.password else old['password_hash']
        changed = bool(data.password) or old['role'] != legacy_role or old['access_role_id'] != role_id
        db.execute('UPDATE users SET role=?,access_role_id=?,password_hash=?,token_version=token_version+? WHERE id=?',
                   (legacy_role,role_id,password_hash,int(changed),user_id))
        audit(db,user['id'],'users',user_id,'update',old={'login':old['login'],'role':old['role']},new={'role':data.role,'password_changed':bool(data.password)})
    return {'ok':True}


@app.delete('/api/users/{user_id}')
def deactivate_user(user_id: int, user=Depends(admin)):
    if user_id == user['id']:
        raise HTTPException(409,'Нельзя отключить свою учётную запись')
    with database() as db:
        old = db.execute('SELECT * FROM users WHERE id=? AND active=1',(user_id,)).fetchone()
        if not old:
            raise HTTPException(404,'Пользователь не найден')
        if old['role']=='admin' and db.execute("SELECT count(*) FROM users WHERE active=1 AND role='admin'").fetchone()[0] <= 1:
            raise HTTPException(409,'Нельзя отключить последнего администратора')
        db.execute('UPDATE users SET active=0,token_version=token_version+1 WHERE id=?',(user_id,))
        audit(db,user['id'],'users',user_id,'deactivate',old={'login':old['login'],'role':old['role']},new={'active':False})
    return {'ok':True}


class SettingsInput(BaseModel):
    opening_debt: Decimal = Field(decimal_places=2, allow_inf_nan=False)
    telegram_token: str | None = None
    clear_telegram_token: bool = False
    telegram_chat: str = ''
    telegram_topic_id: str | None = None
    telegram_time: str = '09:00'
    google_url: str = ''
    delivery_tolerance: Decimal | None = Field(default=None,ge=0,le=100,allow_inf_nan=False)


@app.get('/api/delivery-options')
def delivery_options(user=Depends(require('delivery'))):
    with database() as db:
        value=db.execute("SELECT value FROM settings WHERE key='delivery_tolerance'").fetchone()
    return {'delivery_tolerance':value['value'] if value else '5'}


@app.get('/api/settings')
def read_settings(user=Depends(admin)):
    with database() as db:
        values = {row['key']:row['value'] for row in db.execute('SELECT key,value FROM settings')}
        schema_version=db.execute('PRAGMA user_version').fetchone()[0]
    try:
        migration_backups=len(list((DATA/'backups'/'migrations').glob('before-v*-to-v*-*.sqlite3')))
    except OSError:
        migration_backups=None
    return {'opening_debt':values.get('opening_debt','0'), 'telegram_configured':bool(values.get('telegram_token')),
            'telegram_chat':values.get('telegram_chat',''), 'telegram_topic_id':values.get('telegram_topic_id',''), 'telegram_time':values.get('telegram_time','09:00'),
            'google_url':values.get('google_url',''), 'delivery_tolerance':values.get('delivery_tolerance','5'),
            'backup_status':read_backup_status(),'app_version':app.version,'schema_version':schema_version,'migration_backups':migration_backups}


@app.put('/api/settings')
def update_settings(data: SettingsInput, user=Depends(admin)):
    import re
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',data.telegram_time):
        raise HTTPException(422,'Время указывается в формате ЧЧ:ММ')
    if data.telegram_topic_id is not None:
        topic = data.telegram_topic_id.strip()
        if topic and (not re.fullmatch(r'[0-9]{1,19}',topic) or not topic.lstrip('0')):
            raise HTTPException(422,'ID темы Telegram должен быть положительным целым числом')
    entries = {'opening_debt':str(data.opening_debt),'telegram_chat':data.telegram_chat.strip(),
               'telegram_time':data.telegram_time,'google_url':data.google_url.strip()}
    if data.delivery_tolerance is not None:
        entries['delivery_tolerance']=str(data.delivery_tolerance)
    if data.telegram_topic_id is not None:
        entries['telegram_topic_id'] = topic
    if data.clear_telegram_token:
        entries['telegram_token'] = ''
    elif data.telegram_token is not None:
        entries['telegram_token'] = data.telegram_token.strip()
    with database() as db:
        destination_changed = False
        for key,value in entries.items():
            existing = db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
            old = existing['value'] if existing else None
            if old == value:
                continue
            if key in ('telegram_token','telegram_chat','telegram_topic_id') and (old or '') != value:
                destination_changed = True
            db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,value))
            audit(db,user['id'],'settings',None,'update',old={key:'[скрыто]' if key=='telegram_token' and old else old},new={key:'[скрыто]' if key=='telegram_token' and value else value})
        if destination_changed:
            db.execute('UPDATE notification_state SET critical=0 WHERE critical<>0')
    return {'ok':True}
