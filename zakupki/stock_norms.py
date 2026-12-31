"""Per-product regional and location stock targets."""

import time
import hashlib
import json
import allocation


def norm_revision(product):
    """Version editable settings and their structure, independent of live stock."""
    data = [product['id'], product['category'], product['article'], [
        [r['id'], r['name'], r['mode'], r['region_value'],
         [[p['id'], p['name'], p['stored_norm']] for p in r['places']]]
        for r in product['regions']]]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS inventory_region_norms (
            product_id INTEGER NOT NULL, region_id INTEGER NOT NULL,
            mode TEXT NOT NULL DEFAULT 'locations' CHECK(mode IN ('region','locations')),
            value INTEGER CHECK(value IS NULL OR value >= 0),
            PRIMARY KEY(product_id,region_id)
        );
        CREATE TABLE IF NOT EXISTS inventory_location_norms (
            product_id INTEGER NOT NULL, location_id INTEGER NOT NULL,
            value INTEGER CHECK(value IS NULL OR value >= 0),
            PRIMARY KEY(product_id,location_id)
        );
    ''')
    migrate_legacy(db)


def migrate_legacy(db):
    db.execute('''INSERT OR IGNORE INTO inventory_region_norms(product_id,region_id,mode,value)
        SELECT h.product_id,g.region_id,'region',CASE g.code
            WHEN 'minsk' THEN n.minsk WHEN 'gomel' THEN n.gomel WHEN 'mogilev' THEN n.mogilev END
        FROM inventory_watch_history h JOIN stock_norms n ON n.item=h.watch_item
        CROSS JOIN stock_legacy_regions g
        WHERE (CASE g.code WHEN 'minsk' THEN n.minsk WHEN 'gomel' THEN n.gomel
               WHEN 'mogilev' THEN n.mogilev END) > 0''')


def parse_value(raw):
    raw = (raw or '').strip()
    if not raw:
        return None
    if not raw.isascii() or not raw.isdigit() or len(raw) > 9 or int(raw) > 100000000:
        raise ValueError('Норматив должен быть целым неотрицательным числом.')
    return int(raw)


def save_region(db, product_id, region_id, mode, region_value, values):
    if mode not in {'region', 'locations'}:
        raise ValueError('Выберите режим норматива.')
    if not db.execute('SELECT 1 FROM inventory_products WHERE id=?', (product_id,)).fetchone():
        raise ValueError('Товар не найден.')
    if not db.execute('SELECT 1 FROM stock_regions WHERE id=? AND active=1', (region_id,)).fetchone():
        raise ValueError('Регион не найден.')
    value = parse_value(region_value)
    allowed = {r['id'] for r in db.execute('SELECT id FROM stock_locations WHERE region_id=? AND active=1', (region_id,))}
    if not set(values).issubset(allowed):
        raise ValueError('Место хранения не относится к региону.')
    parsed = {key: parse_value(raw) for key, raw in values.items()}
    db.execute('''INSERT INTO inventory_region_norms(product_id,region_id,mode,value) VALUES(?,?,?,?)
        ON CONFLICT(product_id,region_id) DO UPDATE SET mode=excluded.mode,value=excluded.value''',
        (product_id, region_id, mode, value))
    db.executemany('''INSERT INTO inventory_location_norms(product_id,location_id,value) VALUES(?,?,?)
        ON CONFLICT(product_id,location_id) DO UPDATE SET value=excluded.value''',
        ((product_id, key, val) for key, val in parsed.items()))
    sync_legacy(db, product_id)


def save_all_regions(db, product_id, regions):
    """Save all active regions atomically, retaining both modes' values."""
    expected = {row['id'] for row in db.execute('SELECT id FROM stock_regions WHERE active=1')}
    if set(regions) != expected:
        raise ValueError('Список регионов изменился. Обновите карточку товара.')
    db.execute('SAVEPOINT inventory_all_norms')
    try:
        for region_id, region in regions.items():
            save_region(db, product_id, region_id, region['mode'], region['value'], region['locations'])
    except Exception:
        db.execute('ROLLBACK TO inventory_all_norms')
        db.execute('RELEASE inventory_all_norms')
        raise
    db.execute('RELEASE inventory_all_norms')


def sync_legacy(db, product_id):
    history = db.execute('SELECT watch_item FROM inventory_watch_history WHERE product_id=?', (product_id,)).fetchone()
    if not history:
        return
    values = {}
    for r in db.execute('''SELECT g.code,n.mode,n.value,n.region_id FROM stock_legacy_regions g
        LEFT JOIN inventory_region_norms n ON n.region_id=g.region_id AND n.product_id=?''', (product_id,)):
        value = r['value']
        if r['mode'] == 'locations':
            locations = db.execute('''SELECT n.value FROM stock_locations l LEFT JOIN inventory_location_norms n
                ON n.location_id=l.id AND n.product_id=? WHERE l.region_id=? AND l.active=1''',
                (product_id, r['region_id'])).fetchall()
            positive = [v['value'] for v in locations if (v['value'] or 0) > 0]
            value = sum(positive) if positive else None
        elif not value:
            value = None
        values[r['code']] = value
    db.execute('''INSERT INTO stock_norms(item,minsk,gomel,mogilev) VALUES(?,?,?,?)
        ON CONFLICT(item) DO UPDATE SET minsk=excluded.minsk,gomel=excluded.gomel,mogilev=excluded.mogilev''',
        (history['watch_item'], values.get('minsk'), values.get('gomel'), values.get('mogilev')))


def stock_snapshot(db, category, max_age_hours=72, now=None, archived=False):
    """Return stock and norm calculations using a bounded number of queries."""
    if category not in {'appliances', 'parts'}:
        raise ValueError('Неизвестный раздел товаров.')
    states = {row['key']: row['value'] for row in db.execute(
        "SELECT key,value FROM state WHERE key IN ('stock_checked','stock_locations_checked','stock_locations_stale')")}
    checked = states.get('stock_checked', 0)
    now = time.time() if now is None else now
    expired = bool(checked) and (checked > now or now - checked > max_age_hours * 3600)
    fresh = bool(checked) and not states.get('stock_locations_stale') and not expired
    location_checked = states.get('stock_locations_checked', 0)
    location_expired = bool(location_checked) and (location_checked > now or now - location_checked > max_age_hours * 3600)
    detailed = bool(location_checked) and not location_expired and fresh
    regions = [dict(r) for r in db.execute('''SELECT r.id,r.name,g.code FROM stock_regions r
        LEFT JOIN stock_legacy_regions g ON g.region_id=r.id WHERE r.active=1 ORDER BY r.id''')]
    locations = {}
    for row in db.execute('SELECT id,name,region_id,kind FROM stock_locations WHERE active=1 ORDER BY region_id,id'):
        locations.setdefault(row['region_id'], []).append(dict(row))
    norms = {(r['product_id'], r['region_id']): dict(r) for r in db.execute('SELECT * FROM inventory_region_norms')}
    location_norms = {(r['product_id'], r['location_id']): r['value'] for r in db.execute('SELECT * FROM inventory_location_norms')}
    quantities = {(r['article'], r['location_id']): r['quantity'] for r in db.execute('SELECT * FROM stock_location_values')}
    legacy = {r['article']: dict(r) for r in db.execute('SELECT * FROM stock_articles')} if fresh and not detailed else {}
    products = db.execute('''SELECT p.id,coalesce(nullif(nullif(w.name,'ID ' || p.watch_item),''),
            pn.name,ic.name,p.name) AS name,p.category,p.watch_item,l.article FROM inventory_products p
        LEFT JOIN watch w ON w.item=p.watch_item
        LEFT JOIN product_names pn ON pn.item=p.watch_item
        LEFT JOIN imported_catalog_names ic ON ic.item=p.watch_item
        LEFT JOIN inventory_links l ON l.product_id=p.id
        LEFT JOIN inventory_ignored i ON i.article=l.article
        LEFT JOIN inventory_archived ar ON ar.product_id=p.id
        WHERE p.category=? AND i.article IS NULL AND (ar.product_id IS NOT NULL)=? ORDER BY p.name COLLATE NOCASE,p.id''', (category, int(archived))).fetchall()
    result = []
    for row in products:
        product = dict(row)
        product_regions = []
        for region in regions:
            settings = norms.get((row['id'], region['id']), {})
            mode = settings.get('mode', 'locations')
            region_value = settings.get('value')
            places = []
            for loc in locations.get(region['id'], []):
                quantity = (quantities.get((row['article'], loc['id']), 0)
                            if detailed and row['article'] else None)
                target = location_norms.get((row['id'], loc['id']))
                places.append({**loc, 'stock': quantity, 'norm': target if mode == 'locations' and (target or 0) > 0 else None,
                               'stored_norm': target,
                               'deviation': quantity - target if quantity is not None and (target or 0) > 0 and mode == 'locations' else None})
            if not fresh or not row['article']:
                stock = None
            elif detailed:
                stock = sum(place['stock'] for place in places)
            elif row['article'] and region['code']:
                stock = legacy.get(row['article'], {}).get(region['code'], 0)
            else:
                stock = None
            positive = [place['norm'] for place in places if place['norm'] is not None]
            target = (region_value if (region_value or 0) > 0 else None) if mode == 'region' else (
                sum(positive) if positive else None)
            if target is None or stock is None:
                deviation = None
            elif mode == 'locations':
                controlled = [p for p in places if p['norm'] is not None]
                deviation = (-sum(max(0, p['norm'] - p['stock']) for p in controlled)
                             if all(p['stock'] is not None for p in controlled) else None)
            else:
                deviation = stock - target
            product_regions.append({**region, 'stock': stock, 'norm': target, 'mode': mode,
                'region_value': region_value, 'places': places,
                'deviation': deviation})
        product['regions'] = product_regions
        product['stock'] = sum(r['stock'] for r in product_regions) if fresh and all(r['stock'] is not None for r in product_regions) else None
        assigned = [r['norm'] for r in product_regions if r['norm'] is not None]
        product['norm'] = sum(assigned) if assigned else None
        controlled_regions = [r for r in product_regions if r['norm'] is not None]
        product['deviation'] = (sum(min(0, r['deviation']) for r in controlled_regions)
                                if controlled_regions and all(r['deviation'] is not None for r in controlled_regions) else None)
        product['recommendation'] = allocation.calculate(product, detailed=detailed)
        result.append(product)
    return {'products': result, 'regions': regions, 'checked': checked,
            'stale': bool(states.get('stock_locations_stale')) or expired,
            'structure_stale': bool(states.get('stock_locations_stale')), 'expired': expired,
            'max_age_hours': max_age_hours, 'detailed': detailed,
            'location_checked': location_checked, 'location_expired': location_expired}
