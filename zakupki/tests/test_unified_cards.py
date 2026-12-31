import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import inventory
import monitor
import stock_norms


class UnifiedCardsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data, self.old_options = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = Path(self.tmp.name), {}
        monitor.initialize()

    def tearDown(self):
        monitor.DATA, monitor.OPTIONS = self.old_data, self.old_options
        self.tmp.cleanup()

    def test_existing_watch_is_merged_without_losing_manual_price_or_norm(self):
        monitor.Handler.change(object(), {'item': '123', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            old = db.execute("SELECT id FROM inventory_products WHERE watch_item='123'").fetchone()['id']
            new = inventory.add_product(db, 'Модель ABC123', 'appliances', article='ABC123')
            region = db.execute('SELECT id FROM stock_regions WHERE active=1 ORDER BY id').fetchone()['id']
            stock_norms.save_region(db, new, region, 'region', '5', {})
            monitor.save_manual_purchase(db, str(new), 'appliances', '100', 'User', 100)
            db.execute("INSERT INTO manual_purchase_history(product_id,changed,actor,old_price,new_price) VALUES(?,1,'User',NULL,8000)", (old,))
            revision = monitor.watch_attachment_revision(db, new, '123')
            monitor.attach_product_watch(db, str(new), '123', revision, 'User')
            self.assertEqual(db.execute('SELECT watch_item FROM inventory_products WHERE id=?', (new,)).fetchone()[0], '123')
            self.assertIsNone(db.execute('SELECT id FROM inventory_products WHERE id=?', (old,)).fetchone())
            self.assertEqual(db.execute('SELECT price FROM manual_purchase_prices WHERE product_id=?', (new,)).fetchone()[0], 10000)
            self.assertEqual(db.execute('SELECT count(*) FROM manual_purchase_history WHERE product_id=?', (new,)).fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT value FROM inventory_region_norms WHERE product_id=? AND region_id=?', (new, region)).fetchone()[0], 5)
            self.assertEqual(db.execute("SELECT article FROM stock_bindings WHERE item='123'").fetchone()[0], 'ABC123')
        card = monitor.page({'item':['123']})
        from_stock = monitor.page({'stock_view':['appliances'], 'stock_item':[str(new)]})
        self.assertIn('Нормативы и рекомендации по складам', card)
        self.assertIn('Ранее введённая закупочная цена', card)
        self.assertIn('100.00 BYN', card)
        self.assertIn('Нормативы и рекомендации по складам', from_stock)
        self.assertIn('Модель ABC123', from_stock)
        self.assertNotIn('Возможные совпадения с реестром', card)

    def test_stale_preview_and_conflict_do_not_change_either_product(self):
        monitor.Handler.change(object(), {'item': '321', 'name': 'Существующий'}, 'add')
        with monitor.database() as db:
            existing = db.execute("SELECT id FROM inventory_products WHERE watch_item='321'").fetchone()['id']
            inventory.bind_article(db, 'OTHER', existing)
            local = inventory.add_product(db, 'Товар', 'appliances', article='DIFFERENT')
            revision = monitor.watch_attachment_revision(db, local, '321')
            db.execute("UPDATE inventory_products SET name='Изменён' WHERE id=?", (local,))
            with self.assertRaisesRegex(monitor.FormError, 'изменились'):
                monitor.attach_product_watch(db, str(local), '321', revision, 'User')
            revision = monitor.watch_attachment_revision(db, local, '321')
            with self.assertRaisesRegex(monitor.FormError, 'разные артикулы'):
                monitor.attach_product_watch(db, str(local), '321', revision, 'User')
            self.assertEqual(db.execute('SELECT count(*) FROM inventory_products').fetchone()[0], 2)
            self.assertIsNone(db.execute('SELECT watch_item FROM inventory_products WHERE id=?', (local,)).fetchone()[0])

    def test_attach_new_id_and_update_name_consistently(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'Исходное название', 'appliances', article='MODEL')
            revision = monitor.watch_attachment_revision(db, product, '555')
            monitor.attach_product_watch(db, str(product), '555', revision, 'User')
            monitor.update_inventory_product(db, product, 'Новое название', 'appliances', 'User')
            self.assertEqual(db.execute("SELECT name FROM watch WHERE item='555'").fetchone()[0], 'Новое название')
            self.assertEqual(stock_norms.stock_snapshot(db, 'appliances')['products'][0]['name'], 'Новое название')
            self.assertTrue(db.execute("SELECT 1 FROM watch_changes WHERE item='555' AND field='name'").fetchone())
        self.assertIn('Новое название', monitor.page({'item':['555']}))

    def test_preview_and_confirm_via_http(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'Техника XYZ789', 'appliances', article='XYZ789')
            db.execute("INSERT INTO product_names VALUES('789','Техника XYZ789')")
            revision = monitor.watch_attachment_revision(db, product, '789')
        preview = monitor.page({'stock_view':['appliances'], 'stock_item':[str(product)],
                                'watch_match_q':['XYZ789'], 'watch_choice':['789']})
        self.assertIn('Проверьте перед объединением', preview)
        self.assertIn('Подтвердить сопоставление', preview)
        self.assertIn('Техника XYZ789', preview)
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                payload = urllib.parse.urlencode({'token':monitor.TOKEN, 'action':'inventory_watch_attach',
                    'product_id':str(product), 'watch_item':'789', 'revision':revision}).encode()
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/', payload) as response:
                    self.assertIn('Нормативы и рекомендации по складам', response.read().decode())
            finally:
                server.shutdown()
                thread.join()
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT watch_item FROM inventory_products WHERE id=?', (product,)).fetchone()[0], '789')
            self.assertEqual(db.execute('SELECT count(*) FROM inventory_products').fetchone()[0], 1)

    def test_edit_norms_from_linked_unified_card(self):
        monitor.Handler.change(object(), {'item': '501', 'name': 'Единая карточка'}, 'add')
        with monitor.database() as db:
            product = db.execute("SELECT id FROM inventory_products WHERE watch_item='501'").fetchone()[0]
            snap = stock_norms.stock_snapshot(db, 'appliances')['products'][0]
        fields = {'token':monitor.TOKEN, 'action':'inventory_norm_save_all', 'category':'appliances',
                  'product_id':str(product), 'return_item':'501', 'revision':stock_norms.norm_revision(snap)}
        for region in snap['regions']:
            fields[f'mode_{region["id"]}'] = 'region'
            fields[f'region_value_{region["id"]}'] = '2'
            for loc in region['places']:
                fields[f'loc_{loc["id"]}'] = ''
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/', urllib.parse.urlencode(fields).encode()) as response:
                    result = response.read().decode()
                    self.assertIn('Единая карточка', result)
                    self.assertIn('id="inventory-norms" open', result)
            finally:
                server.shutdown()
                thread.join()
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inventory_region_norms WHERE product_id=? AND value=2', (product,)).fetchone()[0], len(snap['regions']))


if __name__ == '__main__':
    unittest.main()
