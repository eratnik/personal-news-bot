"""Inventory catalogue and article bindings, independent of price monitoring."""

import sqlite3


class InventoryError(ValueError):
    pass


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS inventory_products (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL
                CHECK(category IN ('appliances','parts')),
            watch_item TEXT UNIQUE
        );
        CREATE TABLE IF NOT EXISTS inventory_links (
            article TEXT PRIMARY KEY, product_id INTEGER NOT NULL UNIQUE,
            FOREIGN KEY(product_id) REFERENCES inventory_products(id)
        );
        CREATE TABLE IF NOT EXISTS inventory_watch_history (
            watch_item TEXT PRIMARY KEY, product_id INTEGER NOT NULL UNIQUE,
            FOREIGN KEY(product_id) REFERENCES inventory_products(id)
        );
        CREATE TABLE IF NOT EXISTS inventory_ignored (
            article TEXT PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS inventory_archived (
            product_id INTEGER PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS inventory_certificates (
            product_id INTEGER NOT NULL, url TEXT NOT NULL, number TEXT NOT NULL,
            confirmed INTEGER NOT NULL, actor TEXT NOT NULL,
            PRIMARY KEY(product_id,url),
            FOREIGN KEY(product_id) REFERENCES inventory_products(id)
        );
    ''')
    columns = {row[1] for row in db.execute('PRAGMA table_info(inventory_certificates)')}
    if 'document_id' not in columns:
        db.execute('ALTER TABLE inventory_certificates ADD COLUMN document_id TEXT')
    if 'migration_state' not in columns:
        db.execute("ALTER TABLE inventory_certificates ADD COLUMN migration_state TEXT NOT NULL DEFAULT 'pending'")
    synchronize_legacy(db)


def synchronize_legacy(db):
    """Import existing watch entries and bindings without replacing edited links."""
    db.execute('''UPDATE inventory_products SET watch_item=(
        SELECT h.watch_item FROM inventory_watch_history h JOIN watch w ON w.item=h.watch_item
        WHERE h.product_id=inventory_products.id)
        WHERE watch_item IS NULL AND EXISTS (
        SELECT 1 FROM inventory_watch_history h JOIN watch w ON w.item=h.watch_item
        WHERE h.product_id=inventory_products.id)''')
    db.execute('''INSERT INTO inventory_products(name,category,watch_item)
        SELECT CASE WHEN w.name='ID ' || w.item THEN coalesce(n.name,w.name) ELSE w.name END,
               'appliances',w.item FROM watch w LEFT JOIN product_names n ON n.item=w.item
        WHERE NOT EXISTS (SELECT 1 FROM inventory_products p WHERE p.watch_item=w.item)''')
    db.execute('''INSERT OR IGNORE INTO inventory_links(article,product_id)
        SELECT b.article,p.id FROM stock_bindings b
        JOIN inventory_products p ON p.watch_item=b.item''')
    db.execute('''INSERT OR IGNORE INTO inventory_watch_history(watch_item,product_id)
        SELECT watch_item,id FROM inventory_products WHERE watch_item IS NOT NULL''')
    db.execute('''INSERT OR IGNORE INTO stock_bindings(article,item)
        SELECT l.article,p.watch_item FROM inventory_links l JOIN inventory_products p ON p.id=l.product_id
        JOIN watch w ON w.item=p.watch_item''')


def add_product(db, name, category, watch_item=None, article=None):
    name = (name or '').strip()
    watch_item = (watch_item or '').strip() or None
    article = (article or '').strip() or None
    if not name or len(name) > 250:
        raise InventoryError('Введите название товара длиной до 250 символов.')
    if category not in {'appliances', 'parts'}:
        raise InventoryError('Выберите раздел товара.')
    if category == 'parts' and watch_item:
        raise InventoryError('Связь с мониторингом цен доступна для бытовой техники.')
    if watch_item and not db.execute('SELECT 1 FROM watch WHERE item=?', (watch_item,)).fetchone():
        raise InventoryError('Товар мониторинга цен не найден.')
    if article and len(article) > 250:
        raise InventoryError('Артикул слишком длинный.')
    try:
        product_id = db.execute('INSERT INTO inventory_products(name,category,watch_item) VALUES(?,?,?)',
                                (name, category, watch_item)).lastrowid
        if watch_item:
            db.execute('INSERT INTO inventory_watch_history(watch_item,product_id) VALUES(?,?)',
                       (watch_item, product_id))
        if article:
            bind_article(db, article, product_id)
        return product_id
    except sqlite3.IntegrityError:
        raise InventoryError('Товар мониторинга уже связан с другой позицией.') from None


def bind_article(db, article, product_id, replace=False):
    article = (article or '').strip()
    if not article or len(article) > 250:
        raise InventoryError('Укажите артикул длиной до 250 символов.')
    product = db.execute('SELECT id,watch_item FROM inventory_products WHERE id=?', (product_id,)).fetchone()
    if not product:
        raise InventoryError('Товар не найден.')
    old_article = db.execute('SELECT article FROM inventory_links WHERE product_id=?', (product_id,)).fetchone()
    old_product = db.execute('SELECT product_id FROM inventory_links WHERE article=?', (article,)).fetchone()
    if not replace and ((old_article and old_article['article'] != article)
                        or (old_product and old_product['product_id'] != product_id)):
        raise InventoryError('Уже есть связь. Сначала подтвердите её изменение.')
    previous = {article}
    if old_article:
        previous.add(old_article['article'])
    for existing_article in previous:
        db.execute('DELETE FROM stock_bindings WHERE article=?', (existing_article,))
    db.execute('DELETE FROM inventory_links WHERE article=? OR product_id=?', (article, product_id))
    db.execute('INSERT INTO inventory_links(article,product_id) VALUES(?,?)', (article, product_id))
    if product['watch_item']:
        db.execute('DELETE FROM stock_bindings WHERE item=?', (product['watch_item'],))
        db.execute('INSERT INTO stock_bindings(article,item) VALUES(?,?)', (article, product['watch_item']))
    db.execute('DELETE FROM inventory_ignored WHERE article=?', (article,))


def update_product(db, product_id, name, category):
    name = (name or '').strip()
    if not name or len(name) > 250:
        raise InventoryError('Введите название товара длиной до 250 символов.')
    if category not in {'appliances', 'parts'}:
        raise InventoryError('Выберите раздел товара.')
    product = db.execute('SELECT watch_item FROM inventory_products WHERE id=?', (product_id,)).fetchone()
    if not product:
        raise InventoryError('Товар не найден.')
    if category == 'parts' and product['watch_item']:
        raise InventoryError('Сначала уберите связь товара с мониторингом цен.')
    if category == 'parts' and db.execute('SELECT 1 FROM inventory_certificates WHERE product_id=? LIMIT 1', (product_id,)).fetchone():
        raise InventoryError('Сначала снимите подтверждённые сертификаты в карточке товара.')
    if product['watch_item'] and len(name) > 120:
        raise InventoryError('Для товара мониторинга название должно быть не длиннее 120 символов.')
    db.execute('UPDATE inventory_products SET name=?,category=? WHERE id=?', (name, category, product_id))
    if product['watch_item']:
        db.execute('UPDATE watch SET name=? WHERE item=?', (name, product['watch_item']))


def attach_watch(db, product_id, watch_item):
    """Merge a monitor placeholder into a stock product without dropping norms or bindings."""
    watch_item = (watch_item or '').strip()
    product = db.execute('SELECT id,category,watch_item FROM inventory_products WHERE id=?', (product_id,)).fetchone()
    if not product or product['category'] != 'appliances':
        raise InventoryError('Связь с мониторингом доступна только для бытовой техники.')
    if not watch_item or not db.execute('SELECT 1 FROM watch WHERE item=?', (watch_item,)).fetchone():
        raise InventoryError('Товар мониторинга с таким ID не найден.')
    if product['watch_item'] and product['watch_item'] != watch_item:
        raise InventoryError('У товара уже есть другая связь с мониторингом.')
    other = db.execute('SELECT id FROM inventory_products WHERE watch_item=? AND id<>?',
                       (watch_item, product_id)).fetchone()
    if other:
        other_id = other['id']
        conflict = db.execute('''SELECT 1 FROM inventory_certificates a JOIN inventory_certificates b ON a.url=b.url
            WHERE a.product_id=? AND b.product_id=? AND
              (a.number<>b.number OR a.confirmed<>b.confirmed OR a.actor<>b.actor OR
               coalesce(a.document_id,'')<>coalesce(b.document_id,'')) LIMIT 1''', (product_id, other_id)).fetchone()
        if conflict:
            raise InventoryError('В карточках разные подтверждения одного документа. Сначала проверьте связи с сертификатами.')
        new_article = db.execute('SELECT article FROM inventory_links WHERE product_id=?', (product_id,)).fetchone()
        old_article = db.execute('SELECT article FROM inventory_links WHERE product_id=?', (other_id,)).fetchone()
        if new_article and old_article and new_article['article'] != old_article['article']:
            raise InventoryError('У товаров разные артикулы 1С. Сначала снимите лишнюю связь.')
        has_manual = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_purchase_prices'").fetchone()
        if has_manual:
            own_manual = db.execute('SELECT price,updated FROM manual_purchase_prices WHERE product_id=?', (product_id,)).fetchone()
            other_manual = db.execute('SELECT price,updated FROM manual_purchase_prices WHERE product_id=?', (other_id,)).fetchone()
            if own_manual and other_manual and own_manual['price'] != other_manual['price']:
                raise InventoryError('У товаров разные ручные закупочные цены. Сначала согласуйте их.')
        def region_is_empty(ident, region_id, value):
            if value and value > 0:
                return False
            return not db.execute('''SELECT 1 FROM inventory_location_norms n
                JOIN stock_locations l ON l.id=n.location_id
                WHERE n.product_id=? AND l.region_id=? AND n.value>0 LIMIT 1''', (ident, region_id)).fetchone()
        for row in db.execute('SELECT region_id,mode,value FROM inventory_region_norms WHERE product_id=?', (other_id,)):
            current = db.execute('SELECT mode,value FROM inventory_region_norms WHERE product_id=? AND region_id=?',
                                 (product_id, row['region_id'])).fetchone()
            if current and (current['mode'], current['value']) != (row['mode'], row['value']):
                if region_is_empty(other_id, row['region_id'], row['value']):
                    pass  # An unset placeholder does not override the chosen product.
                elif region_is_empty(product_id, row['region_id'], current['value']):
                    db.execute('UPDATE inventory_region_norms SET mode=?,value=? WHERE product_id=? AND region_id=?',
                               (row['mode'], row['value'], product_id, row['region_id']))
                else:
                    raise InventoryError('У товаров разные региональные нормативы. Сначала согласуйте их.')
        for row in db.execute('SELECT location_id,value FROM inventory_location_norms WHERE product_id=?', (other_id,)):
            current = db.execute('SELECT value FROM inventory_location_norms WHERE product_id=? AND location_id=?',
                                 (product_id, row['location_id'])).fetchone()
            if current and current['value'] != row['value']:
                if not current['value']:
                    db.execute('UPDATE inventory_location_norms SET value=? WHERE product_id=? AND location_id=?',
                               (row['value'], product_id, row['location_id']))
                elif row['value']:
                    raise InventoryError('У товаров разные нормативы мест хранения. Сначала согласуйте их.')
        db.execute('''INSERT OR IGNORE INTO inventory_region_norms(product_id,region_id,mode,value)
            SELECT ?,region_id,mode,value FROM inventory_region_norms WHERE product_id=?''', (product_id, other_id))
        db.execute('''INSERT OR IGNORE INTO inventory_location_norms(product_id,location_id,value)
            SELECT ?,location_id,value FROM inventory_location_norms WHERE product_id=?''', (product_id, other_id))
        db.execute('''INSERT OR IGNORE INTO stock_deficit_alerts(destination,product_id)
            SELECT destination,? FROM stock_deficit_alerts WHERE product_id=?''', (product_id, other_id))
        db.execute('DELETE FROM stock_deficit_alerts WHERE product_id=?', (other_id,))
        db.execute('''INSERT OR IGNORE INTO inventory_certificates(product_id,url,number,confirmed,actor,document_id,migration_state)
            SELECT ?,url,number,confirmed,actor,document_id,migration_state FROM inventory_certificates WHERE product_id=?''', (product_id, other_id))
        db.execute('DELETE FROM inventory_certificates WHERE product_id=?', (other_id,))
        if has_manual:
            db.execute('UPDATE manual_purchase_history SET product_id=? WHERE product_id=?', (product_id, other_id))
            if other_manual and not own_manual:
                db.execute('UPDATE manual_purchase_prices SET product_id=? WHERE product_id=?', (product_id, other_id))
            elif other_manual and own_manual:
                db.execute('UPDATE manual_purchase_prices SET updated=max(updated,?) WHERE product_id=?', (other_manual['updated'], product_id))
                db.execute('DELETE FROM manual_purchase_prices WHERE product_id=?', (other_id,))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_changes'").fetchone():
            db.execute('UPDATE watch_changes SET item=? WHERE item=?', ('inventory:' + str(product_id), 'inventory:' + str(other_id)))
        if old_article:
            db.execute('UPDATE inventory_links SET product_id=? WHERE product_id=?', (product_id, other_id))
        db.execute('DELETE FROM inventory_region_norms WHERE product_id=?', (other_id,))
        db.execute('DELETE FROM inventory_location_norms WHERE product_id=?', (other_id,))
        db.execute('DELETE FROM inventory_watch_history WHERE product_id=?', (other_id,))
        db.execute('DELETE FROM inventory_products WHERE id=?', (other_id,))
    db.execute('UPDATE inventory_products SET watch_item=? WHERE id=?', (watch_item, product_id))
    db.execute('INSERT OR REPLACE INTO inventory_watch_history(watch_item,product_id) VALUES(?,?)',
               (watch_item, product_id))
    db.execute('DELETE FROM stock_bindings WHERE item=?', (watch_item,))
    linked = db.execute('SELECT article FROM inventory_links WHERE product_id=?', (product_id,)).fetchone()
    if linked:
        db.execute('INSERT INTO stock_bindings(article,item) VALUES(?,?)', (linked['article'], watch_item))


def unbind_article(db, article):
    db.execute('DELETE FROM stock_bindings WHERE article=?', (article,))
    db.execute('DELETE FROM inventory_links WHERE article=?', (article,))


def archive_products(db, ids, category, archived=True):
    ids = list(dict.fromkeys(ids))
    if category not in {'appliances', 'parts'} or not ids or any(not isinstance(i, int) or i <= 0 for i in ids):
        raise InventoryError('Выберите товары нужного раздела.')
    for product_id in ids:
        if not db.execute('SELECT 1 FROM inventory_products WHERE id=? AND category=?', (product_id, category)).fetchone():
            raise InventoryError('Товар не найден в выбранном разделе.')
    if archived:
        db.executemany('INSERT OR IGNORE INTO inventory_archived(product_id) VALUES(?)', ((i,) for i in ids))
        db.executemany('DELETE FROM stock_deficit_alerts WHERE product_id=?', ((i,) for i in ids))
    else:
        db.executemany('DELETE FROM inventory_archived WHERE product_id=?', ((i,) for i in ids))


def set_ignored(db, articles, ignored=True):
    articles = list(dict.fromkeys((article or '').strip() for article in articles))
    if not articles or any(not article or len(article) > 250 for article in articles):
        raise InventoryError('Выберите артикулы для обработки.')
    for article in articles:
        existing = db.execute('''SELECT 1 FROM stock_articles WHERE article=?
                             UNION SELECT 1 FROM inventory_links WHERE article=?
                             UNION SELECT 1 FROM inventory_ignored WHERE article=?''',
                          (article, article, article)).fetchone()
        if not existing and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='established_prices'").fetchone():
            existing = db.execute('SELECT 1 FROM established_prices WHERE article=?', (article,)).fetchone()
        if not existing:
            raise InventoryError('Артикул отсутствует в отчёте.')
    if ignored:
        db.executemany('INSERT OR IGNORE INTO inventory_ignored(article) VALUES(?)', ((a,) for a in articles))
    else:
        db.executemany('DELETE FROM inventory_ignored WHERE article=?', ((a,) for a in articles))
