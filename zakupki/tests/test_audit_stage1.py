import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import inventory
import monitor
import stock_norms


class AuditStageOneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data, self.old_options = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = Path(self.tmp.name), {}
        monitor.initialize()

    def tearDown(self):
        monitor.DATA, monitor.OPTIONS = self.old_data, self.old_options
        self.tmp.cleanup()

    def test_price_freshness_suppresses_signal_and_marks_historical(self):
        now = int(time.time())
        with monitor.database() as db:
            db.execute("INSERT INTO watch VALUES('SKU','Тест',10000,'buy')")
            db.execute("INSERT INTO sources VALUES('src','Поставщик','supplier')")
            db.execute('INSERT INTO snapshots VALUES(1,?,?,?)', ('hash', now-864000, ''))
            db.execute("INSERT INTO offers VALUES(1,'SKU','src',20000,9000,1)")
            db.execute("INSERT OR REPLACE INTO state VALUES('checked',?)", (now-864000,))
            row = monitor.results(db)[0]
            self.assertFalse(row['price_fresh'])
            self.assertEqual(monitor.decision(row), ('', 0))
            self.assertIn('Цена неактуальна', monitor.watch_metrics(row)[0])
            self.assertEqual(len(monitor.watch_view([row], {'stock':['available']})[0]), 0)
            db.execute("UPDATE state SET value=? WHERE key='checked'", (now+3600,))
            self.assertFalse(monitor.results(db)[0]['price_fresh'])
            db.execute("UPDATE state SET value=? WHERE key='checked'", (now,))
            self.assertEqual(monitor.decision(monitor.results(db)[0])[1], 1)

    def test_legacy_form_cannot_switch_location_mode(self):
        monitor.Handler.change(object(), {'item':'SKU', 'name':'Товар'}, 'add')
        with monitor.database() as db:
            product = db.execute("SELECT id FROM inventory_products WHERE watch_item='SKU'").fetchone()[0]
            region = db.execute("SELECT region_id FROM stock_legacy_regions WHERE code='minsk'").fetchone()[0]
            place = db.execute('SELECT id FROM stock_locations WHERE region_id=? LIMIT 1', (region,)).fetchone()[0]
            stock_norms.save_region(db, product, region, 'locations', '', {place:'3'})
        with self.assertRaisesRegex(monitor.FormError, 'нормативы мест'):
            monitor.Handler.change(object(), {'item':'SKU','minsk':'4','gomel':'','mogilev':''}, 'stock_norms')
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT mode FROM inventory_region_norms WHERE product_id=? AND region_id=?', (product,region)).fetchone()[0], 'locations')

    def test_card_uses_region_deviation_from_shared_result(self):
        row = {'item':'SKU', 'stock_summary_regions':[{'name':'Минск','stock':10,'norm':3,'deviation':-3}],
               'stock_norms':[3,None,None], 'stock_article':'X','stock_checked':1,'inventory_product_id':1}
        html = monitor.stock_table(row, monitor.form)
        self.assertIn('−3'.replace('−','-'), html)
        self.assertNotIn('+7', html)
        self.assertNotIn('name="action" value="stock_norms"', html)

    def test_empty_location_placeholder_can_merge_without_losing_norms(self):
        monitor.Handler.change(object(), {'item':'SKU', 'name':'Товар'}, 'add')
        with monitor.database() as db:
            placeholder = db.execute("SELECT id FROM inventory_products WHERE watch_item='SKU'").fetchone()[0]
            target = inventory.add_product(db, 'Товар из запаса', 'appliances')
            region = db.execute('SELECT id FROM stock_regions ORDER BY id').fetchone()[0]
            stock_norms.save_region(db, placeholder, region, 'locations', '', {})
            stock_norms.save_region(db, target, region, 'region', '5', {})
            inventory.attach_watch(db, target, 'SKU')
            record = db.execute('SELECT mode,value FROM inventory_region_norms WHERE product_id=? AND region_id=?', (target,region)).fetchone()
            self.assertEqual((record['mode'],record['value']), ('region',5))

    def test_two_editors_do_not_overwrite_stock_norms(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'Деталь', 'parts', article='ABC')
            snapshot = stock_norms.stock_snapshot(db, 'parts')['products'][0]
        fields = {'token':monitor.TOKEN, 'action':'inventory_norm_save_all', 'product_id':str(product),
                  'category':'parts', 'revision':stock_norms.norm_revision(snapshot)}
        for region in snapshot['regions']:
            fields[f'mode_{region["id"]}'] = 'locations'
            fields[f'region_value_{region["id"]}'] = ''
            for place in region['places']:
                fields[f'loc_{place["id"]}'] = ''
        places = snapshot['regions'][0]['places']
        first, second = dict(fields), dict(fields)
        first[f'loc_{places[0]["id"]}'] = '10'
        second[f'loc_{places[1]["id"]}'] = '20'
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/'
                with urllib.request.urlopen(url, data=urllib.parse.urlencode(first).encode(), timeout=5) as response:
                    self.assertEqual(response.status, 200)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(url, data=urllib.parse.urlencode(second).encode(), timeout=5)
                body = error.exception.read().decode()
                self.assertIn('изменились в другом окне', body)
                self.assertIn('value="20"', body)
            finally:
                server.shutdown()
                thread.join()
        with monitor.database() as db:
            value = db.execute('SELECT value FROM inventory_location_norms WHERE product_id=? AND location_id=?', (product, places[0]['id'])).fetchone()[0]
            self.assertEqual(value, 10)

    def test_conflicting_card_and_comment_preserve_newer_change_and_input(self):
        monitor.Handler.change(object(), {'item':'SKU', 'name':'Товар'}, 'add')
        revision = monitor.watch_revision('SKU', 'Товар', None, 'buy', '')
        old_note_revision = monitor.note_revision('')
        with monitor.database() as db:
            db.execute("INSERT INTO watch_notes VALUES('SKU','Комментарий коллеги')")
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/'
                fields = {'token':monitor.TOKEN, 'action':'watch', 'item':'SKU', 'name':'Моё название',
                          'target':'100', 'target_type':'buy', 'note':'Мой текст', 'revision':revision}
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(url, data=urllib.parse.urlencode(fields).encode(), timeout=5)
                body = error.exception.read().decode()
                self.assertIn('Карточка изменилась в другом окне', body)
                self.assertIn('Моё название', body)
                self.assertIn('Мой текст', body)
                fields = {'token':monitor.TOKEN, 'action':'watch_note_save', 'item':'SKU',
                          'note':'Мой комментарий', 'revision':old_note_revision}
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(url, data=urllib.parse.urlencode(fields).encode(), timeout=5)
                body = error.exception.read().decode()
                self.assertIn('Комментарий изменился в другом окне', body)
                self.assertIn('Мой комментарий', body)
                self.assertIn('<p class="error" role="alert">Комментарий изменился в другом окне',
                              body.split('class="comment-dialog"', 1)[1])
            finally:
                server.shutdown()
                thread.join()
        with monitor.database() as db:
            self.assertEqual(db.execute("SELECT note FROM watch_notes WHERE item='SKU'").fetchone()[0], 'Комментарий коллеги')
            self.assertEqual(db.execute("SELECT name FROM watch WHERE item='SKU'").fetchone()[0], 'Товар')
