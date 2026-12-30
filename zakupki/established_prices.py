"""Import and display prices set in 1C independently of stock reports."""
import io
import time
from decimal import Decimal, InvalidOperation
from zipfile import ZipFile, BadZipFile

from openpyxl import load_workbook
from stock_import import reject_xml_doctype

HEADINGS = {'article': 'артикул', 'name': 'номенклатура', 'wholesale': 'оптовая цена gefest',
            'rrp': 'ррц для оптового прайса', 'shop': 'сразу'}
FIELDS = ('wholesale', 'shop', 'rrp')


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS established_price_imports (
            id INTEGER PRIMARY KEY, received INTEGER NOT NULL, imported INTEGER NOT NULL,
            filename TEXT NOT NULL, item_count INTEGER NOT NULL, unmatched INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS established_prices (
            article TEXT PRIMARY KEY, name TEXT NOT NULL, wholesale INTEGER, shop INTEGER, rrp INTEGER,
            received INTEGER NOT NULL, import_id INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS established_price_history (
            id INTEGER PRIMARY KEY, article TEXT NOT NULL, field TEXT NOT NULL,
            old_value INTEGER, new_value INTEGER, received INTEGER NOT NULL, import_id INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS established_price_history_article ON established_price_history(article,id DESC);
        CREATE TABLE IF NOT EXISTS established_price_mail (
            scope TEXT NOT NULL, validity TEXT NOT NULL, uid TEXT NOT NULL,
            received INTEGER NOT NULL, sender TEXT NOT NULL, subject TEXT NOT NULL,
            filename TEXT NOT NULL, status TEXT NOT NULL, imported INTEGER NOT NULL DEFAULT 0,
            updated INTEGER NOT NULL, PRIMARY KEY(scope,validity,uid)
        );
        CREATE TABLE IF NOT EXISTS manual_purchase_prices (
            product_id INTEGER PRIMARY KEY, price INTEGER NOT NULL, updated INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS manual_purchase_history (
            id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL, changed INTEGER NOT NULL,
            actor TEXT NOT NULL, old_price INTEGER, new_price INTEGER
        );
        CREATE INDEX IF NOT EXISTS manual_purchase_history_product ON manual_purchase_history(product_id,id DESC);
        CREATE TRIGGER IF NOT EXISTS manual_purchase_prices_cleanup AFTER DELETE ON inventory_products
        BEGIN DELETE FROM manual_purchase_prices WHERE product_id=OLD.id;
              DELETE FROM manual_purchase_history WHERE product_id=OLD.id; END;
    ''')


def parse(raw):
    """Reject unsuitable or ambiguous files before changing any data."""
    if not raw or len(raw) > 5 * 1024 * 1024:
        raise ValueError('Размер файла должен быть не больше 5 МБ.')
    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) > 1000 or len({m.filename for m in members}) != len(members) or sum(m.file_size for m in members) > 40 * 1024 * 1024:
                raise ValueError('Файл Excel имеет недопустимую структуру или размер.')
            for entry in members:
                if not entry.is_dir():
                    with archive.open(entry) as stream:
                        reject_xml_doctype(stream)
        book = load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
        try:
            found = []
            for sheet in book.worksheets:
                if (sheet.max_row or 0) > 50000 or (sheet.max_column or 0) > 256:
                    raise ValueError('Лист Excel слишком большой.')
                for row_index, row in enumerate(sheet.iter_rows(min_row=1, max_row=min(30, sheet.max_row or 30)), 1):
                    names = {}
                    for cell in row:
                        if isinstance(cell.value, str):
                            key = ' '.join(cell.value.casefold().split())
                            if key in HEADINGS.values():
                                if key in names:
                                    raise ValueError('Повторяющийся заголовок цен.')
                                names[key] = cell.column - 1
                    if all(name in names for name in HEADINGS.values()):
                        found.append((sheet, row_index, {k: names[v] for k, v in HEADINGS.items()}))
            if len(found) != 1:
                raise ValueError('Не найдена единственная таблица с нужными заголовками цен.')
            sheet, header, cols = found[0]
            products = {}
            for row_index, row in enumerate(sheet.iter_rows(min_row=header + 1, max_row=sheet.max_row or 50001,
                                                            max_col=max(cols.values()) + 1), header + 1):
                cell = row[cols['article']]
                name_cell = row[cols['name']]
                if row_index > 50000:
                    raise ValueError('Лист Excel слишком большой.')
                if (name_cell.data_type not in ('f', 'e') and isinstance(name_cell.value, str)
                        and 'не использовать' in ' '.join(name_cell.value.casefold().split())):
                    continue
                if cell.value is None or str(cell.value).strip() == '':
                    continue
                if cell.data_type in ('f', 'e') or isinstance(cell.value, bool):
                    raise ValueError(f'Строка {cell.row}: некорректный артикул.')
                article = str(cell.value).strip()
                if len(article) > 250 or name_cell.data_type in ('f', 'e') or not isinstance(name_cell.value, str) or not name_cell.value.strip():
                    raise ValueError(f'Строка {cell.row}: проверьте артикул и наименование.')
                if article in products:
                    raise ValueError(f'Строка {cell.row}: повторяется артикул {article}.')
                values = {}
                for field in FIELDS:
                    price_cell = row[cols[field]]
                    val = price_cell.value
                    if val is None or val == '':
                        values[field] = None
                        continue
                    if price_cell.data_type in ('f', 'e') or isinstance(val, bool):
                        raise ValueError(f'Строка {cell.row}: проверьте цену, формулы и ошибки не поддерживаются.')
                    try:
                        dec = Decimal(str(val).strip().replace(',', '.'))
                        if not dec.is_finite() or dec <= 0 or dec > Decimal('1000000000') or dec.as_tuple().exponent < -2:
                            raise ValueError()
                        values[field] = int(dec * 100)
                    except (InvalidOperation, ValueError):
                        raise ValueError(f'Строка {cell.row}: цена должна быть положительным числом с точностью до копеек.') from None
                products[article] = {'name': name_cell.value.strip()[:500], **values}
            if not products:
                raise ValueError('В файле нет товаров с артикулами.')
            return products
        finally:
            book.close()
    except (BadZipFile, OSError, KeyError) as exc:
        raise ValueError('Не удалось прочитать файл XLSX.') from exc


def apply(db, products, received, filename=''):
    """Apply a complete file under the caller's write transaction."""
    latest = db.execute('SELECT max(received) FROM established_price_imports').fetchone()[0]
    if latest is not None and received <= latest:
        return None
    matched = {r[0] for r in db.execute('SELECT article FROM inventory_links')}
    unmatched = sum(a not in matched for a in products)
    cursor = db.execute('INSERT INTO established_price_imports(received,imported,filename,item_count,unmatched) VALUES(?,?,?,?,?)',
                        (int(received), int(time.time()), filename[:200], len(products), unmatched))
    import_id = cursor.lastrowid
    for article, product in products.items():
        old = db.execute('SELECT * FROM established_prices WHERE article=?', (article,)).fetchone()
        for field in FIELDS:
            previous = old[field] if old else None
            current = product[field]
            if previous != current:
                db.execute('INSERT INTO established_price_history(article,field,old_value,new_value,received,import_id) VALUES(?,?,?,?,?,?)',
                           (article, field, previous, current, int(received), import_id))
        db.execute('''INSERT INTO established_prices(article,name,wholesale,shop,rrp,received,import_id) VALUES(?,?,?,?,?,?,?)
                      ON CONFLICT(article) DO UPDATE SET name=excluded.name,wholesale=excluded.wholesale,
                      shop=excluded.shop,rrp=excluded.rrp,received=excluded.received,import_id=excluded.import_id''',
                   (article, product['name'], product['wholesale'], product['shop'], product['rrp'], int(received), import_id))
    return {'id': import_id, 'count': len(products), 'unmatched': unmatched}


def market_comparison(price, market, fresh=True, missing=False):
    if missing:
        return 'Нет в последнем прайсе', None, None
    if price is None:
        return 'Цена магазины не указана', None, None
    if not fresh or not market or market <= 0:
        return 'Нет актуальной цены конкурента', None, None
    difference = price - market
    ratio = Decimal(difference) * 100 / Decimal(market)
    label = 'Выше рынка' if ratio > 5 else 'Есть запас для повышения' if ratio < -5 else 'Около рынка'
    return label, difference, ratio
