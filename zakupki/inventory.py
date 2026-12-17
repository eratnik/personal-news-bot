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
    ''')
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
            if db.execute('SELECT 1 FROM inventory_links WHERE article=?', (article,)).fetchone():
                raise InventoryError('Артикул уже связан с другим товаром.')
            db.execute('INSERT INTO inventory_links(article,product_id) VALUES(?,?)', (article, product_id))
            if watch_item:
                db.execute('INSERT INTO stock_bindings(article,item) VALUES(?,?)', (article, watch_item))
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
    db.execute('UPDATE inventory_products SET name=?,category=? WHERE id=?', (name, category, product_id))


def unbind_article(db, article):
    db.execute('DELETE FROM stock_bindings WHERE article=?', (article,))
    db.execute('DELETE FROM inventory_links WHERE article=?', (article,))


def set_ignored(db, articles, ignored=True):
    articles = list(dict.fromkeys((article or '').strip() for article in articles))
    if not articles or any(not article or len(article) > 250 for article in articles):
        raise InventoryError('Выберите артикулы для обработки.')
    for article in articles:
        if not db.execute('''SELECT 1 FROM stock_articles WHERE article=?
                             UNION SELECT 1 FROM inventory_links WHERE article=?
                             UNION SELECT 1 FROM inventory_ignored WHERE article=?''',
                          (article, article, article)).fetchone():
            raise InventoryError('Артикул отсутствует в отчёте.')
    if ignored:
        db.executemany('INSERT OR IGNORE INTO inventory_ignored(article) VALUES(?)', ((a,) for a in articles))
    else:
        db.executemany('DELETE FROM inventory_ignored WHERE article=?', ((a,) for a in articles))
