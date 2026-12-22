import tempfile
import io
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor
from openpyxl import Workbook


class NameHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.previous = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = Path(self.tmp.name), {}
        monitor.AUDIT_CONTEXT.actor = ''
        monitor.initialize()
        monitor.Handler.change(object(), {'item': '1', 'name': 'ATLANT MX-2822-80'}, 'add')

    def tearDown(self):
        monitor.AUDIT_CONTEXT.actor = ''
        monitor.DATA, monitor.OPTIONS = self.previous
        self.tmp.cleanup()

    def test_comparison_ignores_formatting_but_not_model(self):
        self.assertFalse(monitor.different_name('ATLANT МХ-2822-80', 'atlant MX 2822 80'))
        self.assertTrue(monitor.different_name('BEKO WSPE7612W', 'ATLANT MX-2822-80'))
        self.assertFalse(monitor.different_name('BEKO WSPE7612W', ''))

    def test_filter_and_catalog_discrepancy(self):
        with monitor.database() as db:
            db.execute("INSERT INTO imported_catalog_names VALUES('1','Другой товар',1)")
        page = monitor.page({'name_filter': ['different']})
        self.assertIn('Список наблюдения · 1 из 1', page)
        self.assertIn('ShopManager: Другой товар', page)
        with monitor.database() as db:
            db.execute('DELETE FROM imported_catalog_names')
        self.assertIn('Список наблюдения · 0 из 1', monitor.page({'name_filter': ['different']}))

    def test_card_edit_is_recorded_and_conflict_is_not(self):
        handler = object()
        revision = monitor.watch_revision('1', 'ATLANT MX-2822-80', None, 'buy', '')
        data = {'item': '1', 'revision': revision, 'name': 'BEKO WSPE7612W', 'target_type': 'buy', 'target': ''}
        monitor.Handler.change(handler, data, 'watch')
        with self.assertRaises(monitor.FormError):
            monitor.Handler.change(handler, data, 'watch')
        with monitor.database() as db:
            rows = db.execute('SELECT * FROM watch_changes').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['field'], rows[0]['old_value'], rows[0]['new_value']),
                         ('name', 'ATLANT MX-2822-80', 'BEKO WSPE7612W'))
        body = monitor.page({'item': ['1']})
        self.assertIn('Вернуть прежнее название', body)
        self.assertIn('data-original-name', body)

    def test_import_saves_catalog_reference_without_overwriting_custom_name(self):
        book = Workbook()
        book.active.append(['Идентификатор', 'Название товара'])
        book.active.append(['1', 'Другой товар'])
        out = io.BytesIO()
        book.save(out)
        monitor.import_xlsx(out.getvalue())
        with monitor.database() as db:
            self.assertEqual(db.execute("SELECT name FROM watch WHERE item='1'").fetchone()[0], 'ATLANT MX-2822-80')
            self.assertEqual(db.execute("SELECT name FROM imported_catalog_names WHERE item='1'").fetchone()[0], 'Другой товар')
        self.assertIn('Список наблюдения · 1 из 1', monitor.page({'name_filter': ['different']}))

    def test_norm_and_article_changes_are_atomic_and_attributed(self):
        monitor.AUDIT_CONTEXT.actor = 'colleague'
        with monitor.database() as db:
            product = db.execute("SELECT id FROM inventory_products WHERE watch_item='1'").fetchone()['id']
            location = db.execute('SELECT id FROM stock_locations LIMIT 1').fetchone()['id']
            db.execute('INSERT INTO inventory_links VALUES(?,?)', ('123', product))
            db.execute('INSERT INTO inventory_location_norms VALUES(?,?,?)', (product, location, 5))
            db.execute('UPDATE inventory_location_norms SET value=7 WHERE product_id=? AND location_id=?', (product, location))
            rows = db.execute("SELECT * FROM watch_changes WHERE item='1' ORDER BY id").fetchall()
            self.assertEqual([r['actor'] for r in rows], ['colleague'] * 3)
            self.assertEqual((rows[-1]['old_value'], rows[-1]['new_value']), ('5', '7'))
        body = monitor.page({'stock_view': ['appliances'], 'stock_item': [str(product)]})
        self.assertIn('colleague', body)
        self.assertIn('123', body)


if __name__ == '__main__':
    unittest.main()
