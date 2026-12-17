import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import inventory


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            CREATE TABLE watch (item TEXT PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE product_names (item TEXT PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE stock_bindings (article TEXT PRIMARY KEY, item TEXT NOT NULL UNIQUE);
            CREATE TABLE stock_articles (article TEXT PRIMARY KEY);
            CREATE TABLE stock_norms (item TEXT PRIMARY KEY, minsk INTEGER, gomel INTEGER, mogilev INTEGER);
            INSERT INTO watch VALUES('123','Холодильник');
            INSERT INTO stock_bindings VALUES('MODEL123','123');
            INSERT INTO stock_articles VALUES('MODEL123');
            INSERT INTO stock_articles VALUES('PART123');
            INSERT INTO stock_norms VALUES('123',1,2,3);
        ''')
        inventory.initialize(self.db)

    def tearDown(self):
        self.db.close()

    def test_existing_bindings_migrate_idempotently(self):
        inventory.initialize(self.db)
        self.assertEqual(self.db.execute('SELECT count(*) FROM inventory_products').fetchone()[0], 1)
        row = self.db.execute('SELECT article FROM inventory_links').fetchone()
        self.assertEqual(row['article'], 'MODEL123')

    def test_manual_part_without_stock_and_later_binding(self):
        product = inventory.add_product(self.db, 'Ручка двери', 'parts', article='NEW123')
        self.assertEqual(self.db.execute('SELECT article FROM inventory_links WHERE product_id=?', (product,)).fetchone()[0], 'NEW123')
        self.assertEqual(self.db.execute('SELECT count(*) FROM watch').fetchone()[0], 1)

    def test_rebinding_requires_explicit_replace_and_preserves_norm(self):
        product = self.db.execute('SELECT id FROM inventory_products WHERE watch_item=?', ('123',)).fetchone()[0]
        with self.assertRaises(inventory.InventoryError):
            inventory.bind_article(self.db, 'PART123', product)
        inventory.bind_article(self.db, 'PART123', product, replace=True)
        self.assertEqual(self.db.execute('SELECT article FROM stock_bindings WHERE item=?', ('123',)).fetchone()[0], 'PART123')
        self.assertEqual(tuple(self.db.execute('SELECT minsk,gomel,mogilev FROM stock_norms WHERE item=?', ('123',)).fetchone()), (1, 2, 3))
        inventory.unbind_article(self.db, 'PART123')
        self.assertEqual(self.db.execute('SELECT count(*) FROM stock_norms').fetchone()[0], 1)

    def test_batch_ignore_validation_is_atomic(self):
        with self.assertRaises(inventory.InventoryError):
            inventory.set_ignored(self.db, ['MODEL123', 'missing'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM inventory_ignored').fetchone()[0], 0)
        inventory.set_ignored(self.db, ['MODEL123', 'PART123'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM inventory_ignored').fetchone()[0], 2)
        inventory.set_ignored(self.db, ['MODEL123'], ignored=False)
        self.assertEqual(self.db.execute('SELECT article FROM inventory_ignored').fetchone()[0], 'PART123')

    def test_edit_category_and_watch_link_rules(self):
        product = inventory.add_product(self.db, 'Ручка', 'parts')
        inventory.update_product(self.db, product, 'Новая ручка', 'parts')
        self.assertEqual(self.db.execute('SELECT name FROM inventory_products WHERE id=?', (product,)).fetchone()[0], 'Новая ручка')
        tracked = self.db.execute("SELECT id FROM inventory_products WHERE watch_item='123'").fetchone()[0]
        with self.assertRaises(inventory.InventoryError):
            inventory.update_product(self.db, tracked, 'Запчасть', 'parts')
        self.assertEqual(self.db.execute('SELECT category FROM inventory_products WHERE id=?', (tracked,)).fetchone()[0], 'appliances')


if __name__ == '__main__':
    unittest.main()
