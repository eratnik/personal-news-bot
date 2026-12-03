import sqlite3
import unittest
from catalog import bulk_assign_categories, resolve_category


class CategoryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.executescript('CREATE TABLE category (id INTEGER PRIMARY KEY);'
                              'CREATE TABLE product (id INTEGER PRIMARY KEY, category_id INTEGER);'
                              'INSERT INTO category VALUES (10);'
                              'INSERT INTO product VALUES (1, NULL), (2, NULL);')

    def tearDown(self): self.db.close()

    def test_bulk_assignment_is_atomic(self):
        with self.assertRaises(ValueError):
            bulk_assign_categories(self.db, [1, 999], 10)
        self.assertIsNone(self.db.execute('SELECT category_id FROM product WHERE id=1').fetchone()[0])
        self.assertEqual(bulk_assign_categories(self.db, [1, 2, 1], 10), 2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM product WHERE category_id=10').fetchone()[0], 2)

    def test_existing_category_precedes_source_mapping(self):
        self.assertEqual(resolve_category(5, ' Холодильники ', {'холодильники': 10}).category_id, 5)
        self.assertEqual(resolve_category(None, ' Холодильники ', {'холодильники': 10}).category_id, 10)
        self.assertEqual(resolve_category(None, 'Неизвестно', {}).origin, 'unassigned')


if __name__ == '__main__': unittest.main()
