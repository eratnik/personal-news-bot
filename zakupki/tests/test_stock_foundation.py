import io
from email.message import EmailMessage
import sys
import sqlite3
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch
import time
from pathlib import Path
from zipfile import ZipFile
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor
import inventory
import stock_norms
from stock_import import LOCATIONS, aggregate


def workbook(rows):
    def row_xml(number, values):
        return '<row r="%d">%s</row>' % (number, ''.join(
            '<c r="%s%d" t="inlineStr"><is><t>%s</t></is></c>' % (col, number, escape(str(value)))
            for col, value in values.items()))
    values = [{'A': 'Артикул', 'D': 'Номенклатура, Характеристика', 'R': 'Излишек'}] + rows
    sheet = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + ''.join(
        row_xml(i, row) for i, row in enumerate(values, 1)) + '</sheetData></worksheet>'
    out = io.BytesIO()
    with ZipFile(out, 'w') as archive:
        archive.writestr('xl/worksheets/sheet1.xml', sheet)
    return out.getvalue()


class StockFoundationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data = monitor.DATA
        monitor.DATA = Path(self.tmp.name)
        monitor.initialize()

    def tearDown(self):
        monitor.DATA = self.old_data
        self.tmp.cleanup()

    def test_grouping_keeps_individual_locations(self):
        locations = {'Магазин': 'Минск', 'Склад': 'Минск'}
        result = aggregate([{'A': 'Магазин'}, {'A': 'ABC123', 'D': 'Товар', 'R': '2'},
                            {'A': 'Склад'}, {'A': 'ABC123', 'D': 'Товар', 'R': '3'}], locations, True)
        self.assertEqual(result['ABC123']['locations'], {'Магазин': 2, 'Склад': 3})
        self.assertEqual(result['ABC123']['regions'], {'Минск': 5})

    def test_confirmed_1c_name_variants_combine_but_other_conflicts_fail(self):
        locations = {'Магазин': 'Минск', 'Склад': 'Минск'}
        article = 'PN-K2-09А-L'
        rows = [{'A': 'Назначение'}, {'A': 'Магазин'},
                {'A': article, 'D': 'Телескопич. направляющая левая PN-K2-09А-L,', 'R': '2'},
                {'A': 'Склад'},
                {'A': article, 'D': 'Телескопическая напр. левая PN-K2-09А-L,', 'R': '3'}, {'A': 'Итого'}]
        unknown = set()
        product = aggregate(rows, locations, True, unknown=unknown)[article]
        self.assertEqual(product['regions']['Минск'], 5)
        self.assertEqual(unknown, set())
        rows[4]['D'] = 'Правая направляющая PN-K2-09А-L'
        with self.assertRaisesRegex(ValueError, 'разные названия'):
            aggregate(rows, locations, True)

    def test_mail_uses_newest_received_report_when_uid_order_differs(self):
        class FakeMailbox:
            def login(self, *args):
                pass
            def select(self, *args, **kwargs):
                return 'OK', []
            def uid(self, operation, uid, query=None):
                if operation == 'search':
                    return 'OK', [b'1 2']
                if 'HEADER.FIELDS' in query:
                    marker = b'new' if uid == b'1' else b'old'
                    return 'OK', [(marker + b' RFC822.SIZE 500', b'From: sender@example.test\r\nSubject: report\r\n\r\n')]
                message = EmailMessage()
                message.set_content('report')
                message.add_attachment(uid, maintype='application', subtype='octet-stream', filename='stock.xlsx')
                return 'OK', [(b'body', message.as_bytes())]
            def logout(self):
                pass
        options = {'stock_imap_host': 'example.test', 'stock_imap_user': 'user',
                   'stock_imap_password': 'test', 'stock_mail_sender': 'sender@example.test'}
        with patch.dict(monitor.OPTIONS, options, clear=True), \
             patch.object(monitor.imaplib, 'IMAP4_SSL', return_value=FakeMailbox()), \
             patch.object(monitor.imaplib, 'Internaldate2tuple',
                          side_effect=lambda record: time.localtime(200 if b'new' in record else 100)), \
             patch.object(monitor.time, 'time', return_value=1000), \
             patch.object(monitor, 'import_stock', return_value=1) as importer:
            monitor.poll_stock_mail()
        importer.assert_called_once_with(b'1', received=200)

    def test_full_import_and_incomplete_file_preserves_existing_data(self):
        locations = list(LOCATIONS)
        rows = []
        for i, location in enumerate(locations):
            rows.extend([{'A': location}, {'A': 'ABC123', 'D': 'Товар', 'R': str(i + 1)}])
        self.assertEqual(monitor.import_stock(workbook(rows)), 1)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT sum(quantity) FROM stock_location_values').fetchone()[0], 45)
            before = tuple(db.execute('SELECT * FROM stock_articles').fetchone())
        with self.assertRaisesRegex(monitor.FormError, 'отсутствуют включённые'):
            monitor.import_stock(workbook(rows[:-2]))
        with monitor.database() as db:
            self.assertEqual(tuple(db.execute('SELECT * FROM stock_articles').fetchone()), before)
            self.assertEqual(db.execute('SELECT sum(quantity) FROM stock_location_values').fetchone()[0], 45)

    def test_complete_report_with_no_products_sets_stock_to_zero(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Товар', 'R': '1'}])
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            product_id = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            inventory.bind_article(db, 'ABC123', product_id)
        monitor.import_stock(workbook(rows))
        self.assertEqual(monitor.import_stock(workbook([{'A': name} for name in LOCATIONS])), 0)
        with monitor.database() as db:
            self.assertEqual(monitor.results(db)[0]['stock_total'], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM stock_location_values').fetchone()[0], 0)

    def test_rejected_report_keeps_unknown_location_for_mapping_and_old_stock(self):
        names = list(LOCATIONS)
        rows = []
        for name in names:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Товар', 'R': '1'}])
        monitor.import_stock(workbook(rows))
        renamed = 'Новое название склада'
        rows[0] = {'A': renamed}
        with self.assertRaisesRegex(monitor.FormError, 'отсутствуют включённые'):
            monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT sum(quantity) FROM stock_location_values').fetchone()[0], 9)
            self.assertEqual(db.execute('SELECT count(*) FROM stock_unknown_locations WHERE source_name=?', (renamed,)).fetchone()[0], 1)
            location_id = db.execute('SELECT id FROM stock_locations WHERE name=?', (names[0],)).fetchone()[0]
        monitor.stock_structure_change({'name': renamed, 'location': str(location_id)}, 'stock_location_alias')
        self.assertEqual(monitor.import_stock(workbook(rows)), 1)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT sum(quantity) FROM stock_location_values').fetchone()[0], 9)
            self.assertEqual(db.execute('SELECT count(*) FROM stock_unknown_locations WHERE source_name=?', (renamed,)).fetchone()[0], 0)

    def test_initialization_preserves_legacy_data_and_can_repeat(self):
        with tempfile.TemporaryDirectory() as old_dir:
            monitor.DATA = Path(old_dir)
            with sqlite3.connect(monitor.DATA / 'prices.sqlite3') as db:
                db.execute('CREATE TABLE stock_articles(article TEXT PRIMARY KEY, name TEXT NOT NULL, minsk INTEGER NOT NULL, gomel INTEGER NOT NULL, mogilev INTEGER NOT NULL)')
                db.execute('CREATE TABLE stock_norms(item TEXT PRIMARY KEY, minsk INTEGER, gomel INTEGER, mogilev INTEGER)')
                db.execute("INSERT INTO stock_articles VALUES ('ABC123','Товар',1,2,3)")
                db.execute("INSERT INTO stock_norms VALUES ('item',4,5,6)")
            db.close()
            monitor.initialize()
            monitor.initialize()
            with monitor.database() as db:
                self.assertEqual(tuple(db.execute('SELECT minsk,gomel,mogilev FROM stock_articles').fetchone()), (1, 2, 3))
                self.assertEqual(tuple(db.execute('SELECT minsk,gomel,mogilev FROM stock_norms').fetchone()), (4, 5, 6))
                self.assertEqual(db.execute('SELECT count(*) FROM stock_locations').fetchone()[0], 9)
            monitor.DATA = Path(self.tmp.name)

    def test_upgrade_preserves_price_history_goals_notes_and_notification_state(self):
        with tempfile.TemporaryDirectory() as old_dir:
            monitor.DATA = Path(old_dir)
            with sqlite3.connect(monitor.DATA / 'prices.sqlite3') as db:
                db.executescript('''
                    CREATE TABLE watch (item TEXT PRIMARY KEY, name TEXT NOT NULL, target INTEGER);
                    INSERT INTO watch VALUES ('sku','Модель',75000);
                    CREATE TABLE sources (id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL);
                    INSERT INTO sources VALUES ('s','Поставщик','supplier');
                    CREATE TABLE snapshots (id INTEGER PRIMARY KEY,digest TEXT NOT NULL,captured INTEGER NOT NULL,generated TEXT NOT NULL);
                    INSERT INTO snapshots VALUES (1,'digest',123,'date');
                    CREATE TABLE offers (snapshot INTEGER NOT NULL,item TEXT NOT NULL,source TEXT NOT NULL,retail INTEGER,cost INTEGER,stock INTEGER,PRIMARY KEY(snapshot,item,source)) WITHOUT ROWID;
                    INSERT INTO offers VALUES (1,'sku','s',99000,73000,2);
                    CREATE TABLE market_history (observed INTEGER NOT NULL,title TEXT NOT NULL,shop TEXT NOT NULL,price INTEGER NOT NULL,PRIMARY KEY(title,observed,shop));
                    INSERT INTO market_history VALUES (123,'Модель','Магазин',100000);
                    CREATE TABLE watch_notes (item TEXT PRIMARY KEY,note TEXT NOT NULL);
                    INSERT INTO watch_notes VALUES ('sku','Сохранить комментарий');
                    CREATE TABLE goal_alerts (chat TEXT NOT NULL,item TEXT NOT NULL,target_type TEXT NOT NULL,target INTEGER NOT NULL,PRIMARY KEY(chat,item));
                    INSERT INTO goal_alerts VALUES ('-1','sku','buy',75000);
                    CREATE TABLE stock_bindings (article TEXT PRIMARY KEY,item TEXT NOT NULL UNIQUE);
                    INSERT INTO stock_bindings VALUES ('ABC123','sku');
                    CREATE TABLE stock_norms (item TEXT PRIMARY KEY,minsk INTEGER,gomel INTEGER,mogilev INTEGER);
                    INSERT INTO stock_norms VALUES ('sku',3,2,1);
                ''')
            db.close()
            monitor.initialize()
            monitor.initialize()
            with monitor.database() as db:
                self.assertEqual(tuple(db.execute('SELECT item,name,target,target_type FROM watch').fetchone()), ('sku','Модель',75000,'buy'))
                self.assertEqual(tuple(db.execute('SELECT snapshot,item,source,retail,cost,stock FROM offers').fetchone()), (1,'sku','s',99000,73000,2))
                self.assertEqual(tuple(db.execute('SELECT observed,title,shop,price FROM market_history').fetchone()), (123,'Модель','Магазин',100000))
                self.assertEqual(db.execute('SELECT note FROM watch_notes').fetchone()[0], 'Сохранить комментарий')
                self.assertEqual(tuple(db.execute('SELECT chat,item,target_type,target FROM goal_alerts').fetchone()), ('-1','sku','buy',75000))
                self.assertEqual(db.execute('SELECT count(*) FROM inventory_products WHERE watch_item=?', ('sku',)).fetchone()[0], 1)
                self.assertEqual(tuple(db.execute('SELECT article,item FROM stock_bindings').fetchone()), ('ABC123','sku'))
                norms = [r[0] for r in db.execute('SELECT value FROM inventory_region_norms ORDER BY region_id')]
                self.assertEqual(norms, [3,2,1])
            monitor.DATA = Path(self.tmp.name)

    def test_move_location_requires_refresh_and_preserves_old_data(self):
        names = list(LOCATIONS)
        rows = []
        for i, name in enumerate(names):
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Товар', 'R': str(i + 1)}])
        with monitor.database() as db:
            db.execute("INSERT INTO watch(item,name,target) VALUES('sku','ABC123',NULL)")
            db.execute("INSERT INTO stock_bindings VALUES('ABC123','sku')")
            db.execute("INSERT INTO stock_norms VALUES('sku',10,10,10)")
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            before = monitor.results(db)[0]
            location = db.execute('SELECT id,name,region_id FROM stock_locations WHERE name=?', (names[0],)).fetchone()
            dest = db.execute("SELECT id FROM stock_regions WHERE name='Гомель'").fetchone()[0]
            self.assertEqual(before['stock_total'], 45)
            self.assertEqual(before['stock_deviation'], 15)
        monitor.stock_structure_change({'id': str(location['id']), 'name': names[0],
                                        'region': str(dest), 'active': '1'}, 'stock_location_save')
        with monitor.database() as db:
            stale = monitor.results(db)[0]
            self.assertIsNone(stale['stock_total'])
            self.assertIsNone(stale['stock_deviation'])
            self.assertEqual(db.execute('SELECT sum(quantity) FROM stock_location_values').fetchone()[0], 45)
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            after = monitor.results(db)[0]
            self.assertEqual(after['stock_total'], 45)
            self.assertEqual(after['stock_regions'][0], before['stock_regions'][0] - 1)
            self.assertEqual(after['stock_regions'][1], before['stock_regions'][1] + 1)

    def test_alias_and_new_region_keep_norm_incomplete(self):
        names = list(LOCATIONS)
        rows = []
        for name in names:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Товар', 'R': '1'}])
        with monitor.database() as db:
            db.execute("INSERT INTO watch(item,name,target) VALUES('sku','ABC123',NULL)")
            db.execute("INSERT INTO stock_bindings VALUES('ABC123','sku')")
            db.execute("INSERT INTO stock_norms VALUES('sku',1,1,1)")
            ident = db.execute('SELECT id FROM stock_locations WHERE name=?', (names[0],)).fetchone()[0]
        monitor.import_stock(workbook(rows))
        monitor.stock_structure_change({'name': 'Переименованный склад', 'location': str(ident)}, 'stock_location_alias')
        rows[0]['A'] = 'Переименованный склад'
        monitor.stock_structure_change({'name': 'Новый регион'}, 'stock_region_save')
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            value = monitor.results(db)[0]
            self.assertEqual(value['stock_total'], 9)
            self.assertIsNone(value['stock_norm_total'])
            self.assertIsNone(value['stock_deviation'])
            self.assertEqual(monitor.state(db, 'stock_locations_stale'), 0)

    def test_locations_ui_and_alias_collision_do_not_mutate_configuration(self):
        html = monitor.page({'locations': ['1']}, csrf_token='test')
        self.assertIn('Регионы и места хранения', html)
        self.assertIn('Название из файла 1С', html)
        with monitor.database() as db:
            locations = db.execute('SELECT id,name FROM stock_locations ORDER BY id LIMIT 2').fetchall()
        with self.assertRaisesRegex(monitor.FormError, 'уже связано'):
            monitor.stock_structure_change({'name': locations[0]['name'], 'location': str(locations[1]['id'])},
                                           'stock_location_alias')
        with monitor.database() as db:
            row = db.execute('SELECT location_id FROM stock_location_aliases WHERE source_name=?',
                             (locations[0]['name'],)).fetchone()
            self.assertEqual(row['location_id'], locations[0]['id'])

    def test_excluded_location_is_not_required_and_old_values_survive(self):
        names = list(LOCATIONS)
        rows = []
        for name in names:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Товар', 'R': '1'}])
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            place = db.execute('SELECT id,name,region_id FROM stock_locations WHERE name=?', (names[0],)).fetchone()
        monitor.stock_structure_change({'id': str(place['id']), 'name': place['name'],
                                        'region': str(place['region_id']), 'active': '0'}, 'stock_location_save')
        monitor.import_stock(workbook(rows[2:]))
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT quantity FROM stock_location_values WHERE location_id=?',
                                        (place['id'],)).fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM stock_unknown_locations WHERE source_name=?',
                                        (place['name'],)).fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT sum(minsk+gomel+mogilev) FROM stock_articles').fetchone()[0], 8)

    def test_renamed_region_preserves_legacy_norm_and_total(self):
        names = list(LOCATIONS)
        rows = []
        for name in names:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Товар', 'R': '1'}])
        with monitor.database() as db:
            db.execute("INSERT INTO watch(item,name,target) VALUES('sku','ABC123',NULL)")
            db.execute("INSERT INTO stock_bindings VALUES('ABC123','sku')")
            db.execute("INSERT INTO stock_norms VALUES('sku',1,1,1)")
            region = db.execute("SELECT id FROM stock_regions WHERE name='Минск'").fetchone()[0]
        monitor.import_stock(workbook(rows))
        monitor.stock_structure_change({'name': 'Минский регион', 'id': str(region)}, 'stock_region_save')
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            product = monitor.results(db)[0]
            self.assertEqual(product['stock_region_names'][0], 'Минский регион')
            self.assertEqual(product['stock_norms'], [1, 1, 1])
            self.assertEqual(product['stock_total'], 9)
            self.assertEqual(product['stock_deviation'], 6)

    def test_inventory_page_and_removing_monitor_does_not_remove_norm(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            db.execute("INSERT INTO stock_norms VALUES('sku',1,2,3)")
            product = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            inventory.bind_article(db, 'ABC123', product)
        monitor.Handler.change(object(), {'item': 'sku'}, 'remove')
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM stock_norms').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM inventory_links WHERE article='ABC123'").fetchone()[0], 1)
        html = monitor.page({'manage_inventory': ['1']}, csrf_token='test')
        self.assertIn('Товары и сопоставления', html)
        self.assertIn('ABC123', html)
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inventory_products').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT item FROM stock_bindings WHERE article='ABC123'").fetchone()[0], 'sku')

    def test_batch_ignore_through_http_and_restore_missing_from_new_report(self):
        with monitor.database() as db:
            db.execute("INSERT INTO stock_articles VALUES('A1','Товар 1',0,0,0)")
            db.execute("INSERT INTO stock_articles VALUES('A2','Товар 2',0,0,0)")
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/'
                data = urllib.parse.urlencode([('token', monitor.TOKEN), ('action', 'inventory_ignore'),
                                               ('article', 'A1'), ('article', 'A2')]).encode()
                with urllib.request.urlopen(url, data=data, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn('Товары и сопоставления', response.read().decode())
                add_data = urllib.parse.urlencode({'token': monitor.TOKEN, 'action': 'inventory_add',
                                                  'name': 'Ручка', 'category': 'parts'}).encode()
                with urllib.request.urlopen(url, data=add_data, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                with monitor.database() as db:
                    product_id = db.execute("SELECT id FROM inventory_products WHERE name='Ручка'").fetchone()[0]
                bind_data = urllib.parse.urlencode({'token': monitor.TOKEN, 'action': 'inventory_bind',
                    'article': 'A2', 'product': f'Ручка · #{product_id}'}).encode()
                with urllib.request.urlopen(url, data=bind_data, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                with monitor.database() as db:
                    # Selecting a product for an ignored article explicitly returns it to work.
                    self.assertEqual(db.execute('SELECT count(*) FROM inventory_ignored').fetchone()[0], 1)
                    self.assertEqual(db.execute("SELECT product_id FROM inventory_links WHERE article='A2'").fetchone()[0], product_id)
                    db.execute("DELETE FROM stock_articles WHERE article='A1'")
                html = monitor.page({'manage_inventory': ['1'], 'inventory_filter': ['ignored']})
                self.assertIn('A1', html)
                with monitor.database() as db:
                    inventory.set_ignored(db, ['A1'], ignored=False)
                    self.assertEqual(db.execute('SELECT count(*) FROM inventory_ignored').fetchone()[0], 0)
            finally:
                server.shutdown()
                thread.join()

    def test_ignored_article_stays_ignored_after_full_import(self):
        names = list(LOCATIONS)
        rows = []
        for name in names:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Модель ABC123', 'R': '1'}])
        with monitor.database() as db:
            db.execute("INSERT INTO stock_articles VALUES('ABC123','Модель ABC123',1,1,1)")
            inventory.set_ignored(db, ['ABC123'])
            db.execute("INSERT INTO watch(item,name,target) VALUES('sku','Модель ABC123',NULL)")
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM inventory_ignored WHERE article='ABC123'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM stock_bindings WHERE article='ABC123'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM inventory_links WHERE article='ABC123'").fetchone()[0], 0)

    def test_ignoring_linked_item_hides_it_but_keeps_binding_and_norms(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Модель ABC123', 'R': '1'}])
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            product_id = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            inventory.bind_article(db, 'ABC123', product_id)
            for region in db.execute('SELECT id FROM stock_regions').fetchall():
                stock_norms.save_region(db, product_id, region['id'], 'region', '10', {})
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            self.assertEqual(stock_norms.stock_snapshot(db, 'appliances')['products'][0]['deviation'], -21)
            inventory.set_ignored(db, ['ABC123'])
            self.assertEqual(stock_norms.stock_snapshot(db, 'appliances')['products'], [])
            self.assertIsNone(monitor.results(db)[0]['stock_deviation'])
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            self.assertEqual(stock_norms.stock_snapshot(db, 'appliances')['products'], [])
            inventory.set_ignored(db, ['ABC123'], ignored=False)
            product = stock_norms.stock_snapshot(db, 'appliances')['products'][0]
            self.assertEqual((product['id'], product['stock'], product['norm'], product['deviation']),
                             (product_id, 9, 30, -21))
            self.assertEqual(db.execute("SELECT article FROM inventory_links WHERE product_id=?", (product_id,)).fetchone()[0], 'ABC123')

    def test_norm_modes_preserve_values_and_incomplete_is_not_zero(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            product = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            region = db.execute("SELECT id FROM stock_regions WHERE name='Минск'").fetchone()[0]
            places = [r[0] for r in db.execute('SELECT id FROM stock_locations WHERE region_id=? AND active=1', (region,))]
            stock_norms.save_region(db, product, region, 'region', '7', {})
            stock_norms.save_region(db, product, region, 'locations', '7', {places[0]: '0'})
            current = db.execute("SELECT minsk FROM stock_norms WHERE item='sku'").fetchone()[0]
            self.assertIsNone(current)
            stock_norms.save_region(db, product, region, 'locations', '7', {p: str(i) for i, p in enumerate(places)})
            self.assertEqual(db.execute("SELECT minsk FROM stock_norms WHERE item='sku'").fetchone()[0], sum(range(len(places))))
            stock_norms.save_region(db, product, region, 'region', '7', {})
            self.assertEqual(db.execute("SELECT minsk FROM stock_norms WHERE item='sku'").fetchone()[0], 7)
            self.assertEqual(db.execute('SELECT count(*) FROM inventory_location_norms WHERE product_id=?', (product,)).fetchone()[0], len(places))
            with self.assertRaises(ValueError):
                stock_norms.save_region(db, product, region, 'region', '-1', {})

    def test_inventory_snapshot_zero_missing_and_ignore(self):
        with monitor.database() as db:
            part = inventory.add_product(db, 'Новая деталь', 'parts', article='ABSENT')
            appliance = inventory.add_product(db, 'Прибор', 'appliances', article='ABC123')
            before = stock_norms.stock_snapshot(db, 'parts')['products'][0]
            self.assertIsNone(before['stock'])
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Прибор', 'R': '1'}])
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            found = stock_norms.stock_snapshot(db, 'appliances')['products'][0]
            self.assertEqual(found['stock'], 9)
            self.assertIsNone(found['norm'])
            self.assertIsNone(found['deviation'])
            missing = stock_norms.stock_snapshot(db, 'parts')['products'][0]
            self.assertEqual(missing['stock'], 0)
            for region in db.execute('SELECT id FROM stock_regions').fetchall():
                stock_norms.save_region(db, part, region['id'], 'region', '0', {})
            missing = stock_norms.stock_snapshot(db, 'parts')['products'][0]
            self.assertEqual((missing['norm'], missing['deviation']), (0, 0))
            inventory.set_ignored(db, ['ABC123'])
            self.assertEqual(stock_norms.stock_snapshot(db, 'appliances')['products'], [])

    def test_watched_item_without_article_does_not_claim_zero_stock(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'OTHER123', 'D': 'Другая модель', 'R': '1'}])
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            product = stock_norms.stock_snapshot(db, 'appliances')['products'][0]
            self.assertIsNone(product['article'])
            self.assertIsNone(product['stock'])
            self.assertTrue(all(place['stock'] is None for region in product['regions'] for place in region['places']))
            self.assertIsNone(monitor.results(db)[0]['stock_total'])

    def test_attach_manual_stock_to_monitor_merges_placeholder_and_preserves_norm(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            product = inventory.add_product(db, 'Модель ABC123', 'appliances', article='ABC123')
            region = db.execute("SELECT id FROM stock_regions WHERE name='Минск'").fetchone()[0]
            stock_norms.save_region(db, product, region, 'region', '7', {})
            inventory.attach_watch(db, product, 'sku')
            stock_norms.sync_legacy(db, product)
            self.assertEqual(db.execute('SELECT count(*) FROM inventory_products').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT item FROM stock_bindings WHERE article='ABC123'").fetchone()[0], 'sku')
            self.assertEqual(db.execute("SELECT minsk FROM stock_norms WHERE item='sku'").fetchone()[0], 7)

    def test_attach_preserves_location_mode_against_empty_legacy_norm(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            db.execute("INSERT INTO stock_norms VALUES('sku',NULL,NULL,NULL)")
            stock_norms.migrate_legacy(db)
            product = inventory.add_product(db, 'Модель ABC123', 'appliances', article='ABC123')
            region = db.execute("SELECT id FROM stock_regions WHERE name='Минск'").fetchone()[0]
            places = [r[0] for r in db.execute('SELECT id FROM stock_locations WHERE region_id=?', (region,))]
            stock_norms.save_region(db, product, region, 'locations', '', {p: '1' for p in places})
            inventory.attach_watch(db, product, 'sku')
            stock_norms.sync_legacy(db, product)
            self.assertEqual(db.execute('SELECT mode FROM inventory_region_norms WHERE product_id=? AND region_id=?',
                                        (product, region)).fetchone()[0], 'locations')
            self.assertEqual(db.execute("SELECT minsk FROM stock_norms WHERE item='sku'").fetchone()[0], len(places))

    def test_manual_add_can_link_existing_monitor_via_http(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                payload = urllib.parse.urlencode({'token': monitor.TOKEN, 'action': 'inventory_add',
                    'category': 'appliances', 'name': 'Модель ABC123', 'article': 'ABC123',
                    'watch_item': 'sku'}).encode()
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/', data=payload, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                with monitor.database() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM inventory_products').fetchone()[0], 1)
                    self.assertEqual(db.execute("SELECT item FROM stock_bindings WHERE article='ABC123'").fetchone()[0], 'sku')
            finally:
                server.shutdown()
                thread.join()

    def test_attach_monitor_with_conflicting_norms_is_rolled_back(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            other = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            product = inventory.add_product(db, 'Модель ABC123', 'appliances', article='ABC123')
            region = db.execute("SELECT id FROM stock_regions WHERE name='Минск'").fetchone()[0]
            stock_norms.save_region(db, product, region, 'region', '7', {})
            stock_norms.save_region(db, other, region, 'region', '8', {})
        with self.assertRaises(inventory.InventoryError):
            with monitor.database() as db:
                inventory.attach_watch(db, product, 'sku')
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inventory_products').fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT watch_item FROM inventory_products WHERE id=?", (other,)).fetchone()[0], 'sku')

    def test_summary_filters_region_expansion_and_norm_save_through_http(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Прибор', 'R': '1'}])
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            product = inventory.add_product(db, 'Новая деталь', 'parts', article='ABSENT')
            regions = db.execute('SELECT id FROM stock_regions ORDER BY id').fetchall()
            for region in regions:
                stock_norms.save_region(db, product, region['id'], 'region', '1', {})
            region_id = regions[0]['id']
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}/'
                with urllib.request.urlopen(base + '?stock_view=parts&stock_status=deficit', timeout=5) as response:
                    summary = response.read().decode()
                    self.assertIn('Новая деталь', summary)
                    self.assertIn('−3', summary.replace('-3', '−3'))
                    self.assertIn('Раскрыть Минск', summary)
                with urllib.request.urlopen(base + f'?stock_view=parts&open_regions={region_id}', timeout=5) as response:
                    self.assertIn('Свернуть Минск', response.read().decode())
                with urllib.request.urlopen(base + f'?stock_view=parts&stock_region={region_id}', timeout=5) as response:
                    filtered = response.read().decode()
                    self.assertIn('Раскрыть Минск', filtered)
                    self.assertNotIn('Раскрыть Гомель', filtered)
                with urllib.request.urlopen(base + f'?stock_view=parts&stock_item={product}', timeout=5) as response:
                    detail = response.read().decode()
                    self.assertIn('Нормативы мест хранения', detail)
                payload = urllib.parse.urlencode({'token': monitor.TOKEN, 'action': 'inventory_norm_save',
                    'category': 'parts', 'product_id': str(product), 'region_id': str(region_id),
                    'mode': 'region', 'region_value': '0'}).encode()
                with urllib.request.urlopen(base, data=payload, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                with monitor.database() as db:
                    snapshot = stock_norms.stock_snapshot(db, 'parts')['products'][0]
                    self.assertEqual(snapshot['norm'], 2)
                    self.assertEqual(snapshot['deviation'], -2)
            finally:
                server.shutdown()
                thread.join()

    def test_monitor_uses_full_dynamic_region_norms_and_links_to_stock(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Модель ABC123', 'R': '1'}])
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            product_id = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            inventory.bind_article(db, 'ABC123', product_id)
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            regions = db.execute('SELECT id FROM stock_regions ORDER BY id').fetchall()
            for r in regions:
                stock_norms.save_region(db, product_id, r['id'], 'region', '4', {})
            current = monitor.results(db)[0]
            self.assertEqual((current['stock_total'], current['stock_norm_total'], current['stock_deviation']), (9, 12, -3))
            self.assertEqual(current['inventory_product_id'], product_id)
        dashboard = monitor.page({})
        self.assertIn(f'stock_view=appliances&amp;stock_item={product_id}', dashboard)

    def test_legacy_card_unchanged_save_preserves_location_mode(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            product = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            region = db.execute("SELECT id FROM stock_regions WHERE name='Минск'").fetchone()[0]
            places = [r[0] for r in db.execute('SELECT id FROM stock_locations WHERE region_id=?', (region,))]
            stock_norms.save_region(db, product, region, 'locations', '5', {p: '1' for p in places})
        monitor.Handler.change(object(), {'item': 'sku', 'minsk': str(len(places)), 'gomel': '', 'mogilev': ''}, 'stock_norms')
        with monitor.database() as db:
            row = db.execute('SELECT mode FROM inventory_region_norms WHERE product_id=? AND region_id=?',
                             (product, region)).fetchone()
            self.assertEqual(row['mode'], 'locations')

    def test_expired_import_does_not_claim_available_stock_or_trigger_deficit(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Прибор', 'R': '1'}])
        with monitor.database() as db:
            inventory.add_product(db, 'Прибор', 'parts', article='ABC123')
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            checked = monitor.state(db, 'stock_checked')
            fresh = stock_norms.stock_snapshot(db, 'parts', max_age_hours=72, now=checked + 3600)
            expired = stock_norms.stock_snapshot(db, 'parts', max_age_hours=72, now=checked + 73 * 3600)
            self.assertEqual(fresh['products'][0]['stock'], 9)
            self.assertTrue(expired['expired'])
            self.assertIsNone(expired['products'][0]['stock'])
            self.assertIsNone(expired['products'][0]['deviation'])

    def test_goal_alert_requires_fresh_stock_and_full_norm(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Модель ABC123', 'R': '1'}])
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            product_id = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            inventory.bind_article(db, 'ABC123', product_id)
            db.execute("UPDATE watch SET target=10000,target_type='buy' WHERE item='sku'")
            db.execute("INSERT INTO sources(id,name,role) VALUES('s','Поставщик','supplier')")
            db.execute("INSERT INTO snapshots(id,digest,captured,generated) VALUES(1,'d',?,'')", (int(time.time()),))
            db.execute("INSERT INTO offers(snapshot,item,source,retail,cost,stock) VALUES(1,'sku','s',12000,5000,1)")
            db.execute("REPLACE INTO state VALUES('checked',?)", (int(time.time()),))
            for region in db.execute('SELECT id FROM stock_regions').fetchall():
                stock_norms.save_region(db, product_id, region['id'], 'region', '10', {})
        monitor.import_stock(workbook(rows))
        settings = {'goal_telegram_token': 'test', 'goal_telegram_chat': '-1',
                    'goal_app_url': 'https://example.test/', 'poll_hours': 6}
        with patch.dict(monitor.OPTIONS, settings, clear=True), patch.object(monitor, 'send_telegram') as send:
            monitor.send_goal_alerts()
            self.assertEqual(send.call_count, 1)
            self.assertIn('Отклонение от нормы: -21', send.call_args.args[2])
            with monitor.database() as db:
                db.execute('DELETE FROM stock_goal_alerts')
                inventory.unbind_article(db, 'ABC123')
            send.reset_mock()
            monitor.send_goal_alerts()
            send.assert_not_called()
            with monitor.database() as db:
                inventory.bind_article(db, 'ABC123', product_id)
                db.execute("UPDATE state SET value=? WHERE key='stock_checked'", (int(time.time()) - 73 * 3600,))
            send.reset_mock()
            monitor.send_goal_alerts()
            send.assert_not_called()

    def test_goal_signals_describe_deficit_and_critical_stock(self):
        row = {'buy': 5000, 'target': 6000, 'target_type': 'buy', 'low_90': 5000,
               'market': None, 'stock_stale': False, 'stock_total': 7,
               'stock_norm_total': 10, 'stock_deviation': -3, 'stock_summary_regions': []}
        self.assertEqual(monitor.decision(row)[0], 'Цель достигнута, требуется пополнение')
        row.update(stock_total=5, stock_deviation=-5)
        self.assertEqual(monitor.decision(row)[0], 'Цель достигнута, критичные остатки')
        row.update(stock_total=8, stock_deviation=-2, stock_summary_regions=[{'places': [{'stock': 0, 'norm': 1}]}])
        self.assertEqual(monitor.decision(row)[0], 'Цель достигнута, критичные остатки')
        row['stock_stale'] = True
        self.assertEqual(monitor.decision(row)[0], 'Цель достигнута')

    def test_workspace_navigation_and_settings_are_separate(self):
        with patch.dict(monitor.OPTIONS, {'registry_app_url': 'https://registry.example.test/'}, clear=True):
            home = monitor.page({})
            self.assertIn('aria-label="Загрузка и настройки"', home)
            self.assertIn('Запас техники', home)
            self.assertIn('Запас запчастей', home)
            self.assertIn('https://registry.example.test/', home)
            self.assertNotIn('<h2>Источники данных</h2>', home)
            settings = monitor.page({'settings': ['1']})
            self.assertIn('<h2>Загрузка и настройки</h2>', settings)
            self.assertIn('<h2>Источники данных</h2>', settings)
            editor = monitor.page({'settings': ['1']}, editor=True)
            self.assertNotIn('<h2>Источники данных</h2>', editor)
            self.assertIn('Товары и сопоставления', editor)

    def test_editor_can_find_locations_and_mail_without_duplicate_mapping_list(self):
        settings = monitor.page({'settings': ['1']}, editor=True)
        self.assertIn('Регионы, магазины и склады', settings)
        locations = monitor.page({'locations': ['1']}, editor=True)
        self.assertIn('Короткое название', locations)
        stocks = monitor.page({'stocks': ['1']}, editor=True)
        self.assertIn('Проверить почту сейчас', stocks)
        self.assertNotIn('Несопоставленные артикулы', stocks)
        self.assertIn('stock_location_save', monitor.EDITOR_ACTIONS)

    def test_batch_removal_and_restore_preserve_stock_norm_and_watch(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            appliance = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            part = inventory.add_product(db, 'Деталь', 'parts', article='PART1')
            region = db.execute('SELECT id FROM stock_regions ORDER BY id').fetchone()[0]
            stock_norms.save_region(db, part, region, 'region', '7', {})
            with self.assertRaises(inventory.InventoryError):
                inventory.archive_products(db, [part, appliance], 'parts')
            self.assertEqual(db.execute('SELECT count(*) FROM inventory_archived').fetchone()[0], 0)
            inventory.archive_products(db, [part], 'parts')
            inventory.archive_products(db, [appliance], 'appliances')
            self.assertFalse(stock_norms.stock_snapshot(db, 'parts')['products'])
            self.assertEqual(len(stock_norms.stock_snapshot(db, 'parts', archived=True)['products']), 1)
            self.assertIsNotNone(db.execute("SELECT 1 FROM watch WHERE item='sku'").fetchone())
            inventory.synchronize_legacy(db)
            self.assertFalse(stock_norms.stock_snapshot(db, 'appliances')['products'])
            inventory.archive_products(db, [part], 'parts', archived=False)
            restored = stock_norms.stock_snapshot(db, 'parts')['products'][0]
            self.assertEqual(restored['regions'][0]['norm'], 7)
            self.assertEqual(restored['article'], 'PART1')

    def test_last_added_category_is_kept_in_browser_cookie(self):
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}/'
                payload = urllib.parse.urlencode({'token': monitor.TOKEN, 'action': 'inventory_add',
                                                 'name': 'Деталь', 'category': 'parts'}).encode()
                with urllib.request.urlopen(base, data=payload, timeout=5) as response:
                    cookie = response.headers['Set-Cookie'].split(';', 1)[0]
                    self.assertIn('value="parts" selected', response.read().decode())
                request = urllib.request.Request(base + '?manage_inventory=1', headers={'Cookie': cookie})
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertIn('value="parts" selected', response.read().decode())
            finally:
                server.shutdown()
                thread.join()

    def test_batch_remove_and_restore_through_stock_interface(self):
        with monitor.database() as db:
            a = inventory.add_product(db, 'Деталь A', 'parts', article='A1')
            b = inventory.add_product(db, 'Деталь B', 'parts', article='B1')
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}/'
                fields = [('token', monitor.TOKEN), ('action', 'inventory_archive_products'),
                          ('category', 'parts'), ('product_id', str(a)), ('product_id', str(b))]
                with urllib.request.urlopen(base, data=urllib.parse.urlencode(fields).encode(), timeout=5) as response:
                    self.assertNotIn('Деталь A', response.read().decode())
                with urllib.request.urlopen(base + '?stock_view=parts&archived=1', timeout=5) as response:
                    html = response.read().decode()
                    self.assertIn('Деталь A', html)
                    self.assertIn('Деталь B', html)
                fields[1] = ('action', 'inventory_restore_products')
                with urllib.request.urlopen(base, data=urllib.parse.urlencode(fields).encode(), timeout=5) as response:
                    self.assertEqual(response.status, 200)
                with monitor.database() as db:
                    self.assertEqual(len(stock_norms.stock_snapshot(db, 'parts')['products']), 2)
            finally:
                server.shutdown()
                thread.join()

    def test_header_stock_time_and_product_mapping_navigation(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            db.execute("INSERT OR REPLACE INTO state VALUES ('stock_checked', 1735689600)")
        home = monitor.page({}, editor=True)
        self.assertIn('Остатки 1С · 01.01.2025 03:00 (Минск)', home)
        self.assertNotIn('Конкуренты · источник не настроен · BYN', home)
        self.assertNotIn('href="?add=1">Добавить товар</a>', home)
        card = monitor.page({'item': ['sku']}, editor=True)
        self.assertIn('?match_item=', card)
        inventory_page = monitor.page({'manage_inventory': ['1']}, editor=True)
        self.assertIn('Добавить товар из ShopManager или импортировать избранное', inventory_page)

    def test_direct_matching_search_and_conflicting_binding(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        monitor.Handler.change(object(), {'item': 'sku2', 'name': 'Вторая модель'}, 'add')
        with monitor.database() as db:
            target = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            other = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku2'").fetchone()[0]
            db.execute("INSERT INTO stock_articles VALUES('FREE1','Холодильник ABC123',1,0,0)")
            db.execute("INSERT INTO stock_articles VALUES('TAKEN1','Холодильник Занят',1,0,0)")
            inventory.bind_article(db, 'TAKEN1', other)
            db.execute("INSERT OR REPLACE INTO state VALUES ('stock_checked',?)", (int(time.time()),))
        home = monitor.page({}, editor=True)
        self.assertIn(f'?match_item={target}', home)
        page = monitor.page({'match_item': [str(target)], 'match_q': ['ХОЛОДИЛЬНИК']}, editor=True)
        self.assertIn('FREE1', page)
        self.assertIn('Уже связан: Вторая модель', page)
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}/'
                fields = {'token': monitor.TOKEN, 'action': 'match_bind', 'product_id': str(target), 'article': 'TAKEN1'}
                with self.assertRaises(urllib.error.HTTPError) as failed:
                    urllib.request.urlopen(base, data=urllib.parse.urlencode(fields).encode(), timeout=5)
                self.assertEqual(failed.exception.code, 400)
                fields['article'] = 'FREE1'
                with urllib.request.urlopen(base, data=urllib.parse.urlencode(fields).encode(), timeout=5) as response:
                    self.assertEqual(response.status, 200)
                with monitor.database() as db:
                    self.assertEqual(db.execute("SELECT product_id FROM inventory_links WHERE article='FREE1'").fetchone()[0], target)
                    self.assertEqual(db.execute("SELECT product_id FROM inventory_links WHERE article='TAKEN1'").fetchone()[0], other)
            finally:
                server.shutdown()
                thread.join()

    def test_watch_filter_shows_only_items_without_1c_mapping(self):
        monitor.Handler.change(object(), {'item': 'linked', 'name': 'Связанный'}, 'add')
        monitor.Handler.change(object(), {'item': 'unlinked', 'name': 'Без связи'}, 'add')
        with monitor.database() as db:
            product_id = db.execute("SELECT id FROM inventory_products WHERE watch_item='linked'").fetchone()[0]
            inventory.bind_article(db, 'ABC123', product_id)
            db.execute("INSERT OR REPLACE INTO state VALUES ('stock_checked',?)", (int(time.time()),))
            rows = monitor.results(db)
        visible, filters = monitor.watch_view(rows, {'stock': ['unmatched_1c']})
        self.assertEqual([row['item'] for row in visible], ['unlinked'])
        self.assertEqual(filters['stock'], 'unmatched_1c')
        html = monitor.page({'stock': ['unmatched_1c']}, editor=True)
        self.assertIn('Нет сопоставления', html)
        self.assertIn('Без связи', html)
        self.assertNotIn('Связанный', html)

    def test_rename_location_keeps_original_1c_alias(self):
        original = next(iter(LOCATIONS))
        with monitor.database() as db:
            location = db.execute('SELECT id,region_id FROM stock_locations WHERE name=?', (original,)).fetchone()
            ident, region = location['id'], location['region_id']
        monitor.stock_structure_change({'id': str(ident), 'name': 'Магазин 1',
                                        'region': str(region), 'active': '1'}, 'stock_location_save')
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Товар', 'R': '1'}])
        self.assertEqual(monitor.import_stock(workbook(rows)), 1)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT quantity FROM stock_location_values WHERE article=? AND location_id=?', ('ABC123', ident)).fetchone()[0], 1)

    def test_stock_alert_once_per_deficit_episode_and_no_price_dependency(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Модель ABC123', 'R': '1'}])
        with monitor.database() as db:
            part = inventory.add_product(db, 'Деталь', 'parts', article='ABSENT')
            regions = db.execute('SELECT id FROM stock_regions ORDER BY id').fetchall()
            for region in regions:
                stock_norms.save_region(db, part, region['id'], 'region', '1', {})
        monitor.import_stock(workbook(rows))
        options = {'goal_telegram_token': 'test', 'goal_telegram_chat': '-1',
                   'goal_app_url': 'https://example.test/', 'poll_hours': 6}
        with patch.dict(monitor.OPTIONS, options, clear=True), patch.object(monitor, 'send_telegram') as send:
            monitor.send_stock_alerts()
            self.assertEqual(send.call_count, 1)
            self.assertIn('Деталь · -3 шт.', send.call_args.args[2])
            self.assertIn('stock_view=parts', send.call_args.args[2])
            monitor.send_stock_alerts()
            self.assertEqual(send.call_count, 1)
            with monitor.database() as db:
                for region in regions:
                    stock_norms.save_region(db, part, region['id'], 'region', '0', {})
            monitor.send_stock_alerts()
            with monitor.database() as db:
                stock_norms.save_region(db, part, regions[0]['id'], 'region', '1', {})
            monitor.send_stock_alerts()
            self.assertEqual(send.call_count, 2)
            with monitor.database() as db:
                db.execute("UPDATE state SET value=? WHERE key='stock_checked'", (int(time.time()) - 73 * 3600,))
                db.execute('DELETE FROM stock_deficit_alerts')
            monitor.send_stock_alerts()
            self.assertEqual(send.call_count, 2)

    def test_stock_alert_send_failure_is_retried(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Прибор', 'R': '1'}])
        with monitor.database() as db:
            product = inventory.add_product(db, 'Деталь', 'parts')
            for region in db.execute('SELECT id FROM stock_regions').fetchall():
                stock_norms.save_region(db, product, region['id'], 'region', '1', {})
        monitor.import_stock(workbook(rows))
        opts = {'goal_telegram_token': 'test', 'goal_telegram_chat': '-1', 'goal_app_url': 'https://example.test/'}
        with patch.dict(monitor.OPTIONS, opts, clear=True):
            with patch.object(monitor, 'send_telegram', side_effect=OSError('offline')):
                with self.assertRaises(monitor.TelegramDeliveryError):
                    monitor.send_stock_alerts()
            with monitor.database() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM stock_deficit_alerts').fetchone()[0], 0)
            with patch.object(monitor, 'send_telegram') as send:
                monitor.send_stock_alerts()
                self.assertEqual(send.call_count, 1)


if __name__ == '__main__':
    unittest.main()
