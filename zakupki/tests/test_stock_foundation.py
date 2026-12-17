import io
import sys
import sqlite3
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from zipfile import ZipFile
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor
import inventory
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


if __name__ == '__main__':
    unittest.main()
