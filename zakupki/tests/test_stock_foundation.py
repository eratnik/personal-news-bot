import io
from email.message import EmailMessage
import sys
import sqlite3
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
import urllib.error
from http.server import ThreadingHTTPServer
from unittest.mock import patch
import time
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor
import inventory
import stock_norms
import stock_delivery
import stock_export
from openpyxl import load_workbook
from stock_import import LOCATIONS, aggregate, parse_stock_workbook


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

    def test_schedule_minsk_and_persistent_delivery_retries(self):
        before = int(datetime(2026, 12, 21, 5, 59, tzinfo=timezone.utc).timestamp())
        due = before + 60  # Monday 09:00 in Minsk.
        with monitor.database() as db:
            stock_delivery.save_settings(db, 'parts', True, [0], '09:00', '-123', 45, before)
            setting = dict(db.execute("SELECT * FROM stock_report_settings WHERE category='parts'").fetchone())
            self.assertIsNone(stock_delivery.next_due(setting, before))
            self.assertEqual(stock_delivery.next_due(setting, due), due)
            stock_delivery.queue(db, setting, due, 'test', b'xlsx', due)
            stock_delivery.queue(db, setting, due, 'test', b'xlsx', due)
            self.assertEqual(db.execute('SELECT count(*) FROM stock_report_outbox').fetchone()[0], 1)
        calls = []
        def rejected(*args):
            calls.append(args)
            raise stock_delivery.DefiniteDeliveryError('rejected')
        stock_delivery.attempt(monitor.database, rejected, 'token', due)
        self.assertFalse(stock_delivery.attempt(monitor.database, rejected, 'token', due + 299))
        stock_delivery.attempt(monitor.database, lambda *args: calls.append(args), 'token', due + 300)
        with monitor.database() as db:
            job = db.execute('SELECT * FROM stock_report_outbox').fetchone()
            self.assertEqual((job['status'], job['attempts']), ('sent', 2))
        self.assertEqual(len(calls), 2)

    def test_schedule_coalesces_weeks_missed_during_long_outage(self):
        now = int(datetime(2026, 12, 21, 6, 1, tzinfo=timezone.utc).timestamp())
        with monitor.database() as db:
            stock_delivery.save_settings(db, 'parts', True, [0], '09:00', '-123', None, now - 60 * 86400)
            setting = dict(db.execute("SELECT * FROM stock_report_settings WHERE category='parts'").fetchone())
            due = stock_delivery.next_due(setting, now)
            self.assertEqual(due, int(datetime(2026, 12, 21, 6, 0, tzinfo=timezone.utc).timestamp()))
            stock_delivery.queue(db, setting, due, 'test', None, now)
            setting = dict(db.execute("SELECT * FROM stock_report_settings WHERE category='parts'").fetchone())
            self.assertIsNone(stock_delivery.next_due(setting, now))

    def test_uncertain_delivery_requires_review_and_restart_preserves_it(self):
        with monitor.database() as db:
            setting = dict(db.execute("SELECT * FROM stock_report_settings WHERE category='parts'").fetchone())
            stock_delivery.queue(db, setting, 100, 'test', None, 100)
        def timeout(*args):
            raise TimeoutError()
        stock_delivery.attempt(monitor.database, timeout, 'token', 100)
        self.assertFalse(stock_delivery.attempt(monitor.database, timeout, 'token', 1000))
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT status FROM stock_report_outbox').fetchone()[0], 'uncertain')
            db.execute("UPDATE stock_report_outbox SET status='sending'")
        monitor.initialize()
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT status FROM stock_report_outbox').fetchone()[0], 'uncertain')

    def test_concurrent_workers_cannot_send_same_report_twice(self):
        with monitor.database() as db:
            setting = dict(db.execute("SELECT * FROM stock_report_settings WHERE category='parts'").fetchone())
            stock_delivery.queue(db, setting, 100, 'test', None, 100)
        started = threading.Event()
        release = threading.Event()
        calls = []
        errors = []
        def send(*args):
            calls.append(args)
            started.set()
            if not release.wait(5):
                raise TimeoutError('test worker did not resume')
        def worker():
            try:
                stock_delivery.attempt(monitor.database, send, 'test', 100)
            except Exception as exc:
                errors.append(exc)
        first = threading.Thread(target=worker)
        first.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertFalse(stock_delivery.attempt(monitor.database, send, 'test', 100))
        finally:
            release.set()
            first.join(5)
        self.assertFalse(first.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT status FROM stock_report_outbox').fetchone()[0], 'sent')

    def test_excel_uses_snapshot_and_groups_locations(self):
        rows = []
        for i, name in enumerate(LOCATIONS):
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Товар', 'R': '5' if i == 2 else '0'}])
        with monitor.database() as db:
            product_id = inventory.add_product(db, '=unsafe', 'parts', article='ABC123')
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            region = db.execute("SELECT id FROM stock_regions WHERE name='Минск'").fetchone()[0]
            store = db.execute("SELECT id FROM stock_locations WHERE region_id=? AND kind='store' ORDER BY id", (region,)).fetchone()[0]
            stock_norms.save_region(db, product_id, region, 'locations', '', {store: '3'})
            snapshot = stock_norms.stock_snapshot(db, 'parts')
        sheet = load_workbook(io.BytesIO(stock_export.workbook(snapshot, 'parts'))).active
        self.assertEqual(sheet.freeze_panes, 'C3')
        self.assertTrue(sheet.auto_filter.ref.startswith('A2:'))
        self.assertEqual(sheet['A3'].value, '=unsafe')
        self.assertEqual(sheet['A3'].data_type, 's')
        self.assertEqual(sheet['E3'].value, 3)
        self.assertEqual(sheet['F3'].value, 0)
        self.assertTrue(any(d.hidden and d.outlineLevel for d in sheet.column_dimensions.values()))
        sheet.parent.close()
        snapshot['products'][0]['article'] = '=1+2'
        snapshot['products'][0]['price'] = {'confirmed_supplier': '=3+4'}
        workbook_out = load_workbook(io.BytesIO(stock_export.workbook(snapshot, 'appliances')))
        try:
            sheet = workbook_out.active
            supplier_col = next(cell.column for cell in sheet[2] if cell.value == 'Поставщик и наличие')
            self.assertEqual((sheet['B3'].value, sheet['B3'].data_type), ('=1+2', 's'))
            supplier = sheet.cell(3, supplier_col)
            self.assertEqual((supplier.value, supplier.data_type), ('=3+4', 's'))
        finally:
            workbook_out.close()

    def test_unlinked_parts_do_not_claim_zero_and_report_explains_it(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Товар', 'R': '1'}])
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            product_id = inventory.add_product(db, 'Без связи', 'parts')
            region = db.execute('SELECT id FROM stock_regions ORDER BY id').fetchone()[0]
            stock_norms.save_region(db, product_id, region, 'region', '3', {})
            product = stock_norms.stock_snapshot(db, 'parts')['products'][0]
            self.assertIsNone(product['stock'])
            self.assertEqual(product['recommendation']['status'], 'Нет актуальных остатков')
            message, report = monitor.stock_report_payload(db, 'parts')
            self.assertIn('расчёт не выполнен', message)
            self.assertIsNone(report)

    def test_deficit_in_store_is_visible_when_total_stock_exceeds_norm(self):
        names = list(LOCATIONS)
        rows = []
        for i, name in enumerate(names):
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Товар', 'R': '10' if i == 1 else '0'}])
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            product_id = inventory.add_product(db, 'Товар', 'parts', article='ABC123')
            region = db.execute("SELECT id FROM stock_regions WHERE name='Минск'").fetchone()[0]
            store = db.execute('SELECT id FROM stock_locations WHERE name=?', (names[0],)).fetchone()[0]
            stock_norms.save_region(db, product_id, region, 'locations', '', {store: '3'})
            product = stock_norms.stock_snapshot(db, 'parts')['products'][0]
        self.assertEqual((product['stock'], product['norm'], product['deviation']), (10, 3, -3))
        self.assertEqual(product['recommendation']['status'], 'Требуется закупка')
        self.assertEqual(product['recommendation']['uncovered'], 3)
        page = monitor.page({'stock_view': ['parts'], 'stock_status': ['deficit']})
        self.assertIn('Товар', page)
        self.assertIn('Требуется закупка', page)

    def test_old_location_schema_migration_keeps_rows_and_marks_custom_type_unknown(self):
        with monitor.database() as db:
            db.execute("INSERT INTO stock_locations(name,region_id,kind) VALUES('Пользовательское место',1,'unknown')")
            db.execute("INSERT INTO stock_location_values VALUES('ABC',1,12)")
            db.execute('ALTER TABLE stock_locations DROP COLUMN kind')
        monitor.initialize()
        with monitor.database() as db:
            self.assertEqual(db.execute("SELECT quantity FROM stock_location_values WHERE article='ABC'").fetchone()[0], 12)
            self.assertEqual(db.execute("SELECT kind FROM stock_locations WHERE name='Пользовательское место'").fetchone()[0], 'unknown')
            types = {r['name']: r['kind'] for r in db.execute('SELECT name,kind FROM stock_locations')}
            self.assertEqual(types[next(name for name in LOCATIONS if name.startswith('Маг '))], 'store')
            self.assertEqual(types[next(name for name in LOCATIONS if name.startswith('Склад '))], 'warehouse')

    def test_migration_classifies_renamed_locations_from_original_alias(self):
        original = next(name for name in LOCATIONS if name.startswith('Маг '))
        with monitor.database() as db:
            db.execute("UPDATE stock_locations SET name='Короткое название', kind='unknown' WHERE name=?", (original,))
            db.execute("DELETE FROM state WHERE key='stock_kind_alias_migrated'")
            db.execute("INSERT INTO stock_locations(name,region_id,kind) VALUES('Неизвестный объект',1,'unknown')")
        monitor.initialize()
        with monitor.database() as db:
            self.assertEqual(db.execute("SELECT kind FROM stock_locations WHERE name='Короткое название'").fetchone()[0], 'store')
            self.assertEqual(db.execute("SELECT kind FROM stock_locations WHERE name='Неизвестный объект'").fetchone()[0], 'unknown')

    def test_repeat_initialization_preserves_synthetic_links_history_settings_and_alert_state(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            product_id = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            inventory.bind_article(db, 'ABC123', product_id)
            region = db.execute('SELECT id FROM stock_regions ORDER BY id').fetchone()[0]
            stock_norms.save_region(db, product_id, region, 'region', '7', {})
            db.execute("INSERT INTO snapshots(id,digest,captured,generated) VALUES(1,'fixture',1,'')")
            db.execute("INSERT INTO offers(snapshot,item,source,cost,stock) VALUES(1,'sku','fixture',5000,2)")
            db.execute("INSERT INTO settings VALUES('synthetic_password','not-a-real-secret')")
            db.execute("INSERT INTO goal_alerts VALUES('-1','sku','buy',5000)")
            db.execute("INSERT INTO stock_goal_alerts VALUES('-1','sku','buy',5000)")
            db.execute("INSERT INTO stock_deficit_alerts VALUES('-1',?)", (product_id,))
            tables = ('inventory_links', 'inventory_watch_history', 'inventory_region_norms', 'offers',
                      'settings', 'goal_alerts', 'stock_goal_alerts', 'stock_deficit_alerts')
            before = {name: [tuple(r) for r in db.execute('SELECT * FROM ' + name)] for name in tables}
        monitor.initialize()
        with monitor.database() as db:
            after = {name: [tuple(r) for r in db.execute('SELECT * FROM ' + name)] for name in tables}
        for name in tables:
            self.assertTrue(set(before[name]).issubset(after[name]), name)
        monitor.initialize()
        with monitor.database() as db:
            repeated = {name: [tuple(r) for r in db.execute('SELECT * FROM ' + name)] for name in tables}
        self.assertEqual(after, repeated)

    def test_supplier_prices_distinguish_confirmed_and_unknown_stock(self):
        now = int(time.time())
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель ABC123'}, 'add')
        with monitor.database() as db:
            db.execute("UPDATE watch SET target=6000,target_type='buy' WHERE item='sku'")
            db.executemany('INSERT INTO sources(id,name,role) VALUES(?,?,?)', [
                ('a', 'Доступный', 'supplier'), ('b', 'Без наличия', 'supplier'), ('c', 'Не подтверждено', 'supplier')])
            db.execute("INSERT INTO snapshots(id,digest,captured,generated) VALUES(1,'d',?,'')", (now - 100000,))
            db.executemany('INSERT INTO offers(snapshot,item,source,retail,cost,stock) VALUES(1,?,?,?,?,?)', [
                ('sku', 'a', 10000, 5000, 3), ('sku', 'b', 10000, 1000, 0), ('sku', 'c', 10000, 2000, None)])
            db.execute("INSERT OR REPLACE INTO state VALUES('checked',?)", (now,))
            snapshot = stock_norms.stock_snapshot(db, 'appliances')
            monitor.enrich_stock_prices(db, snapshot, now=now)
            price = snapshot['products'][0]['price']
            self.assertEqual(price['confirmed_price'], '50.00')
            self.assertIn('Доступный: 3', price['confirmed_supplier'])
            self.assertEqual(price['unconfirmed_price'], '20.00')
            self.assertIn('Цель достигнута', price['status'])
            monitor.enrich_stock_prices(db, snapshot, now=now + 13 * 3600)
            self.assertEqual(snapshot['products'][0]['price']['status'], 'Нет актуальных цен')

    def test_schedule_form_and_excel_download_over_http(self):
        with monitor.database() as db:
            inventory.add_product(db, 'Деталь', 'parts', article='ABC123')
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}/'
                with urllib.request.urlopen(base + '?stock_export=parts', timeout=5) as response:
                    self.assertEqual(response.headers.get_content_type(), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
                    sheet = load_workbook(io.BytesIO(response.read())).active
                    self.assertEqual(sheet['A3'].value, 'Деталь')
                payload = urllib.parse.urlencode([('token', monitor.TOKEN), ('action', 'stock_report_settings'),
                    ('category', 'parts'), ('enabled', '1'), ('day', '0'), ('day', '2'), ('time', '09:15'),
                    ('chat', '-123'), ('topic', '12')]).encode()
                with urllib.request.urlopen(base, data=payload, timeout=5) as response:
                    self.assertIn('Рассылка рекомендаций', response.read().decode())
            finally:
                server.shutdown()
                thread.join()
        with monitor.database() as db:
            saved = db.execute("SELECT * FROM stock_report_settings WHERE category='parts'").fetchone()
            self.assertEqual((saved['enabled'], saved['days'], saved['at_time'], saved['chat'], saved['topic']),
                             (1, '[0, 2]', '09:15', '-123', 12))

    def test_scheduled_report_sends_normal_message_without_file_and_reports_stale_import(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Товар', 'R': '1'}])
        monitor.import_stock(workbook(rows))
        before = int(datetime(2026, 12, 21, 5, 59, tzinfo=timezone.utc).timestamp())
        with monitor.database() as db:
            product = inventory.add_product(db, 'Товар', 'parts', article='ABC123')
            region = db.execute("SELECT id FROM stock_regions WHERE name='Минск'").fetchone()[0]
            stock_norms.save_region(db, product, region, 'region', '3', {})
            stock_delivery.save_settings(db, 'parts', True, [0], '09:00', '-123', None, before)
        with patch.dict(monitor.OPTIONS, {'goal_telegram_token': 'test'}, clear=True), \
             patch.object(monitor, 'send_stock_report') as send:
            monitor.process_stock_reports(before + 60)
            self.assertIn('Запасы в норме', send.call_args.args[3])
            self.assertIsNone(send.call_args.args[4])
            monitor.process_stock_reports(before + 61)
            self.assertEqual(send.call_count, 1)
        with monitor.database() as db:
            db.execute("UPDATE state SET value=? WHERE key='stock_checked'", (int(time.time()) - 73 * 3600,))
            message, report = monitor.stock_report_payload(db, 'parts')
            self.assertIn('Последний импорт:', message)
            self.assertIn('нет актуального', message)
            self.assertIsNone(report)

    def test_telegram_document_contains_topic_and_safe_failure_classification(self):
        class Response:
            def __enter__(self):
                return io.BytesIO(b'{"ok": true}')
            def __exit__(self, *args):
                pass
        with patch.object(monitor.urllib.request, 'urlopen', return_value=Response()) as urlopen:
            monitor.send_stock_report('test-token', '-123', 45, 'Отчёт', b'fake-xlsx', 'parts')
            request = urlopen.call_args.args[0]
            self.assertTrue(request.full_url.endswith('/sendDocument'))
            self.assertIn(b'name="message_thread_id"\r\n\r\n45', request.data)
            self.assertIn(b'fake-xlsx', request.data)
        error = urllib.error.HTTPError('https://example.test', 400, 'bad', {}, io.BytesIO())
        with patch.object(monitor.urllib.request, 'urlopen', side_effect=error):
            with self.assertRaises(stock_delivery.DefiniteDeliveryError):
                monitor.send_stock_report('test-token', '-123', None, 'Отчёт', None, 'parts')
        with patch.object(monitor.urllib.request, 'urlopen', side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError):
                monitor.send_stock_report('test-token', '-123', None, 'Отчёт', b'xlsx', 'parts')

    def test_grouping_keeps_individual_locations(self):
        locations = {'Магазин': 'Минск', 'Склад': 'Минск'}
        result = aggregate([{'A': 'Магазин'}, {'A': 'ABC123', 'D': 'Товар', 'R': '2'},
                            {'A': 'Склад'}, {'A': 'ABC123', 'D': 'Товар', 'R': '3'}], locations, True)
        self.assertEqual(result['ABC123']['locations'], {'Магазин': 2, 'Склад': 3})
        self.assertEqual(result['ABC123']['regions'], {'Минск': 5})

    def test_watch_comment_overlay_and_return_to_filtered_row(self):
        monitor.Handler.change(object(), {'item': 'ID-321', 'name': 'Тест'}, 'add')
        filters = {'watch_q': ['Тест'], 'order': ['cost'], 'stock': ['no_price']}
        html = monitor.page(filters, editor=True)
        row_id = monitor.watch_row_id('ID-321')
        self.assertIn(f'id="{row_id}"', html)
        self.assertIn(f'id="comment-{row_id}"', html)
        self.assertIn('role="dialog"', html)
        self.assertIn('name="action" value="watch_note_save"', html)
        self.assertIn('name="note"', html)
        return_filters = urllib.parse.urlencode({'watch_q': 'Тест', 'order': 'cost', 'stock': 'no_price'})
        card = monitor.page({'item': ['ID-321'], 'return': [return_filters]}, editor=True)
        self.assertIn(monitor.esc(monitor.watch_return_url(return_filters, 'ID-321')), card)
        self.assertNotIn('https://evil.example', monitor.watch_return_url('https://evil.example/', 'ID-321'))
        with monitor.database() as db:
            db.execute("UPDATE watch SET target=50000,target_type='buy' WHERE item='ID-321'")
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}/'
                fields = {'token': monitor.TOKEN, 'action': 'watch_note_save', 'item': 'ID-321',
                          'note': 'Нужен товар', 'return': return_filters, 'revision': monitor.note_revision('')}
                with urllib.request.urlopen(base, data=urllib.parse.urlencode(fields).encode(), timeout=5) as response:
                    result = response.read().decode()
                    self.assertIn('Нужен товар', result)
                    self.assertIn(f'id="{row_id}"', result)
                    self.assertIn('value="Тест"', result)
                    self.assertTrue(response.geturl().endswith('#' + row_id))
            finally:
                server.shutdown()
                thread.join()
        with monitor.database() as db:
            self.assertEqual(db.execute("SELECT target FROM watch WHERE item='ID-321'").fetchone()[0], 50000)
            self.assertEqual(db.execute("SELECT note FROM watch_notes WHERE item='ID-321'").fetchone()[0], 'Нужен товар')

    def test_manual_1c_id_survives_absent_then_present_reports(self):
        article = '000123456'
        with monitor.database() as db:
            product_id = inventory.add_product(db, 'Новая запчасть', 'parts', article=article)
            region = db.execute('SELECT id FROM stock_regions ORDER BY id').fetchone()[0]
            stock_norms.save_region(db, product_id, region, 'region', '4', {})
        monitor.import_stock(workbook([{'A': name} for name in LOCATIONS]))
        with monitor.database() as db:
            product = stock_norms.stock_snapshot(db, 'parts')['products'][0]
            self.assertEqual((product['article'], product['stock'], product['norm']), (article, 0, 4))
        awaiting = monitor.page({'manage_inventory': ['1'], 'stock_q': [article], 'inventory_added': [str(product_id)]})
        self.assertIn('Ожидает появления в отчёте 1С', awaiting)
        self.assertIn('сохранён, в том числе для будущих отчётов', awaiting)
        rows = []
        for i, name in enumerate(LOCATIONS):
            rows.append({'A': name})
            if i == 0:
                rows.append({'A': article, 'D': 'Новая запчасть', 'R': '3'})
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            product = stock_norms.stock_snapshot(db, 'parts')['products'][0]
            self.assertEqual((product['article'], product['stock'], product['norm']), (article, 3, 4))
        page = monitor.page({'manage_inventory': ['1'], 'stock_q': [article]})
        self.assertIn(article, page)
        self.assertIn(f'name="product_article_{product_id}"', page)
        self.assertNotIn('Ожидает появления в отчёте 1С', page)

    def test_explicit_manual_add_restores_previously_ignored_article(self):
        with monitor.database() as db:
            db.execute("INSERT INTO inventory_ignored VALUES('FUTURE-ID')")
            product_id = inventory.add_product(db, 'Товар', 'parts', article='FUTURE-ID')
            self.assertIsNone(db.execute("SELECT 1 FROM inventory_ignored WHERE article='FUTURE-ID'").fetchone())
            self.assertEqual(db.execute("SELECT product_id FROM inventory_links WHERE article='FUTURE-ID'").fetchone()[0], product_id)

    def test_new_stock_norm_defaults_to_locations_without_changing_saved_mode(self):
        with monitor.database() as db:
            appliance = inventory.add_product(db, 'Техника', 'appliances')
            part = inventory.add_product(db, 'Запчасть', 'parts')
            region = db.execute('SELECT id FROM stock_regions ORDER BY id').fetchone()[0]
            stock_norms.save_region(db, part, region, 'region', '7', {})
            for category, product_id in (('appliances', appliance), ('parts', part)):
                product = next(p for p in stock_norms.stock_snapshot(db, category)['products'] if p['id'] == product_id)
                for entry in product['regions']:
                    expected = 'region' if product_id == part and entry['id'] == region else 'locations'
                    self.assertEqual(entry['mode'], expected)
            db.execute("INSERT INTO stock_norms VALUES('test-watch',NULL,NULL,NULL)")
            db.execute("INSERT INTO inventory_watch_history(product_id,watch_item) VALUES(?, 'test-watch')", (appliance,))
            stock_norms.migrate_legacy(db)
            self.assertEqual(db.execute('SELECT count(*) FROM inventory_region_norms WHERE product_id=?', (appliance,)).fetchone()[0], 0)

    def test_save_all_locations_is_atomic_and_rejects_stale_form(self):
        html = monitor.page({'locations': ['1']}, editor=True)
        self.assertIn('Сохранить все изменения', html)
        self.assertEqual(html.count('value="stock_structure_save_all"'), 1)
        with monitor.database() as db:
            regions = db.execute('SELECT id,name,active FROM stock_regions ORDER BY id').fetchall()
            locations = db.execute('SELECT id,name,region_id,active,kind FROM stock_locations ORDER BY id').fetchall()
            db.execute("INSERT OR REPLACE INTO state VALUES ('stock_checked',1)")
        data = {'revision': monitor.stock_structure_revision(regions, locations)}
        for r in regions:
            data[f'region_name_{r["id"]}'] = r['name']
        for loc in locations:
            for key, value in (('name', loc['name']), ('region', loc['region_id']),
                               ('active', loc['active']), ('kind', loc['kind'])):
                data[f'location_{key}_{loc["id"]}'] = str(value)
        first, second = locations[:2]
        data[f'location_name_{first["id"]}'] = 'Новое короткое имя'
        data[f'location_kind_{second["id"]}'] = 'warehouse'
        invalid = dict(data, **{f'location_kind_{second["id"]}': 'invalid'})
        with self.assertRaises(monitor.FormError):
            monitor.stock_structure_save_all(invalid)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT name FROM stock_locations WHERE id=?', (first['id'],)).fetchone()[0], first['name'])
            self.assertEqual(monitor.state(db, 'stock_locations_stale'), 0)
        monitor.stock_structure_save_all(data)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT name FROM stock_locations WHERE id=?', (first['id'],)).fetchone()[0], 'Новое короткое имя')
            self.assertEqual(db.execute('SELECT kind FROM stock_locations WHERE id=?', (second['id'],)).fetchone()[0], 'warehouse')
            self.assertEqual(monitor.state(db, 'stock_locations_stale'), 1)
            self.assertIsNotNone(db.execute('SELECT 1 FROM stock_location_aliases WHERE source_name=? AND location_id=?', (first['name'], first['id'])).fetchone())
        with self.assertRaisesRegex(monitor.FormError, 'другом окне'):
            monitor.stock_structure_save_all(data)

    def test_change_only_location_type_does_not_invalidate_stock(self):
        with monitor.database() as db:
            regions = db.execute('SELECT id,name,active FROM stock_regions ORDER BY id').fetchall()
            locations = db.execute('SELECT id,name,region_id,active,kind FROM stock_locations ORDER BY id').fetchall()
            db.execute("INSERT OR REPLACE INTO state VALUES ('stock_checked',1)")
        data = {'revision': monitor.stock_structure_revision(regions, locations)}
        for r in regions:
            data[f'region_name_{r["id"]}'] = r['name']
        for loc in locations:
            for key, value in (('name', loc['name']), ('region', loc['region_id']),
                               ('active', loc['active']), ('kind', loc['kind'])):
                data[f'location_{key}_{loc["id"]}'] = str(value)
        data[f'location_kind_{locations[0]["id"]}'] = 'unknown'
        monitor.stock_structure_save_all(data)
        with monitor.database() as db:
            self.assertEqual(monitor.state(db, 'stock_locations_stale'), 0)

    def test_bulk_roles_and_competitor_shops_are_atomic(self):
        with monitor.database() as db:
            db.execute("INSERT INTO sources VALUES('a','A','unassigned')")
            db.execute("INSERT INTO sources VALUES('b','B','supplier')")
            db.execute("INSERT INTO market VALUES('x','shop1',100)")
            db.execute("INSERT INTO market VALUES('x','shop2',200)")
            sources = db.execute('SELECT * FROM sources ORDER BY name').fetchall()
            shops = db.execute('''SELECT m.shop,h.shop IS NOT NULL AS hidden FROM
                (SELECT shop FROM market UNION SELECT shop FROM hidden_market_shops) m
                LEFT JOIN hidden_market_shops h ON h.shop=m.shop ORDER BY m.shop COLLATE NOCASE''').fetchall()
        role_data = {'revision': monitor.rows_revision(sources, ('id', 'name', 'role')), 'role_a': 'ignored', 'role_b': 'bad'}
        with self.assertRaises(monitor.FormError):
            monitor.save_source_roles(role_data)
        with monitor.database() as db:
            self.assertEqual(db.execute("SELECT role FROM sources WHERE id='a'").fetchone()[0], 'unassigned')
        role_data['role_b'] = 'supplier'
        monitor.save_source_roles(role_data)
        shop_data = {'revision': monitor.rows_revision(shops, ('shop', 'hidden')), 'shop_0': '1', 'shop_1': '1'}
        monitor.save_market_shops(shop_data)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM hidden_market_shops').fetchone()[0], 2)
        with self.assertRaisesRegex(monitor.FormError, 'другом окне'):
            monitor.save_market_shops(shop_data)

    def test_bulk_schedule_changes_preserve_unchanged_cursor(self):
        with monitor.database() as db:
            db.execute("UPDATE stock_report_settings SET cursor=123 WHERE category='parts'")
            settings = db.execute('SELECT * FROM stock_report_settings ORDER BY category').fetchall()
        pairs = [('token', monitor.TOKEN), ('action', 'stock_reports_save_all'),
                 ('revision', monitor.rows_revision(settings, ('category', 'enabled', 'days', 'at_time', 'chat', 'topic')))]
        for setting in settings:
            cat = setting['category']
            pairs += [(f'day_{cat}', '0'), (f'time_{cat}', '10:00' if cat == 'appliances' else setting['at_time']),
                      (f'chat_{cat}', setting['chat']), (f'topic_{cat}', '')]
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/', data=urllib.parse.urlencode(pairs).encode(), timeout=5) as response:
                    self.assertEqual(response.status, 200)
            finally:
                server.shutdown()
                thread.join()
        with monitor.database() as db:
            self.assertEqual(db.execute("SELECT cursor FROM stock_report_settings WHERE category='parts'").fetchone()[0], 123)
            self.assertEqual(db.execute("SELECT at_time FROM stock_report_settings WHERE category='appliances'").fetchone()[0], '10:00')

    def test_bulk_product_edits_are_atomic(self):
        with monitor.database() as db:
            a = inventory.add_product(db, 'Первый', 'parts')
            b = inventory.add_product(db, 'Второй', 'parts')
            rows = db.execute('''SELECT p.id,p.name,p.category,p.watch_item,l.article FROM inventory_products p
                LEFT JOIN inventory_links l ON l.product_id=p.id ORDER BY p.name COLLATE NOCASE,p.id''').fetchall()
        fields = {'token': monitor.TOKEN, 'action': 'inventory_update_all', 'stock_q': '',
                  'revision': monitor.rows_revision(rows, ('id', 'name', 'category', 'watch_item', 'article'))}
        for row in rows:
            fields[f'product_name_{row["id"]}'] = 'Новое ' + row['name']
            fields[f'product_category_{row["id"]}'] = 'parts'
            fields[f'product_watch_{row["id"]}'] = ''
            fields[f'product_article_{row["id"]}'] = 'FUTURE-ID' if row['id'] == a else ''
        invalid = dict(fields)
        invalid[f'product_category_{b}'] = 'invalid'
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/'
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(url, data=urllib.parse.urlencode(invalid).encode(), timeout=5)
                self.assertIn('Новое Первый', error.exception.read().decode())
                with monitor.database() as db:
                    self.assertEqual(db.execute('SELECT name FROM inventory_products WHERE id=?', (a,)).fetchone()[0], 'Первый')
                with urllib.request.urlopen(url, data=urllib.parse.urlencode(fields).encode(), timeout=5) as response:
                    self.assertEqual(response.status, 200)
                with monitor.database() as db:
                    updated = db.execute('''SELECT p.id,p.name,p.category,p.watch_item,l.article FROM inventory_products p
                        LEFT JOIN inventory_links l ON l.product_id=p.id ORDER BY p.name COLLATE NOCASE,p.id''').fetchall()
                duplicate = {'token': monitor.TOKEN, 'action': 'inventory_update_all', 'stock_q': '',
                             'revision': monitor.rows_revision(updated, ('id', 'name', 'category', 'watch_item', 'article'))}
                for row in updated:
                    duplicate[f'product_name_{row["id"]}'] = row['name']
                    duplicate[f'product_category_{row["id"]}'] = row['category']
                    duplicate[f'product_watch_{row["id"]}'] = ''
                    duplicate[f'product_article_{row["id"]}'] = 'FUTURE-ID'
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(url, data=urllib.parse.urlencode(duplicate).encode(), timeout=5)
                self.assertIn('уже связан с другим товаром', error.exception.read().decode())
            finally:
                server.shutdown()
                thread.join()
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT name FROM inventory_products WHERE id=?', (a,)).fetchone()[0], 'Новое Первый')
            self.assertEqual(db.execute('SELECT name FROM inventory_products WHERE id=?', (b,)).fetchone()[0], 'Новое Второй')
            self.assertEqual(db.execute("SELECT product_id FROM inventory_links WHERE article='FUTURE-ID'").fetchone()[0], a)

    def test_inventory_state_filter_distinguishes_product_categories(self):
        with monitor.database() as db:
            db.execute("INSERT INTO stock_articles VALUES('APP1','Техника А',0,0,0)")
            db.execute("INSERT INTO stock_articles VALUES('PART1','Запчасть Б',0,0,0)")
            db.execute("INSERT INTO stock_articles VALUES('NEW1','Без связи В',0,0,0)")
            inventory.add_product(db, 'Техника А', 'appliances', article='APP1')
            inventory.add_product(db, 'Запчасть Б', 'parts', article='PART1')
        parts = monitor.page({'manage_inventory': ['1'], 'inventory_filter': ['parts']})
        appliance = monitor.page({'manage_inventory': ['1'], 'inventory_filter': ['appliances']})
        unmatched = monitor.page({'manage_inventory': ['1'], 'inventory_filter': ['unmatched']})
        # Restrict assertions to the imported-articles table; editors and suggestions
        # elsewhere on the page intentionally contain all products.
        def table(page):
            return page.split('<table class="mapping-table">', 1)[1].split('</table>', 1)[0]
        self.assertIn('PART1', table(parts))
        self.assertNotIn('APP1', table(parts))
        self.assertIn('APP1', table(appliance))
        self.assertNotIn('PART1', table(appliance))
        self.assertIn('NEW1', table(unmatched))
        self.assertIn('<th>Состояние</th>', table(parts))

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
        self.assertEqual(importer.call_count, 1)
        self.assertEqual(importer.call_args.args, (b'1',))
        self.assertEqual(importer.call_args.kwargs['received'], 200)

    def test_bad_latest_report_does_not_import_older_and_scans_beyond_100(self):
        class FakeMailbox:
            newest_good = False
            def login(self, *args): pass
            def select(self, *args, **kwargs): return 'OK', []
            def uid(self, operation, uid, query=None):
                if operation == 'search':
                    return 'OK', [b' '.join(str(i).encode() for i in range(1, 106))]
                if 'HEADER.FIELDS' in query:
                    subject = 'report' if uid in (b'1', b'105') else 'other'
                    return 'OK', [(uid + b' RFC822.SIZE 500', f'From: sender@example.test\r\nSubject: {subject}\r\n\r\n'.encode())]
                msg = EmailMessage()
                msg.set_content('report')
                if uid == b'1' or self.newest_good:
                    msg.add_attachment(uid, maintype='application', subtype='octet-stream', filename='stock.xlsx')
                return 'OK', [(b'body', msg.as_bytes())]
            def logout(self): pass
        mailbox = FakeMailbox()
        options = {'stock_imap_host':'example.test', 'stock_imap_user':'user', 'stock_imap_password':'test',
                   'stock_mail_sender':'sender@example.test', 'stock_mail_subject':'report'}
        with patch.dict(monitor.OPTIONS, options, clear=True), \
             patch.object(monitor.imaplib, 'IMAP4_SSL', return_value=mailbox), \
             patch.object(monitor.imaplib, 'Internaldate2tuple', side_effect=lambda record: time.localtime(int(record.split()[0]))), \
             patch.object(monitor.time, 'time', return_value=1000), \
             patch.object(monitor, 'import_stock', return_value=1) as importer:
            monitor.poll_stock_mail()
            importer.assert_not_called()
            self.assertIn('не обработан', monitor.MAIL_CHECK['status'])
            with monitor.database() as db:
                self.assertIn('более новый', db.execute("SELECT last_status FROM stock_mail_events WHERE uid='1'").fetchone()[0])
            mailbox.newest_good = True
            monitor.poll_stock_mail()
            self.assertEqual(importer.call_args.args[0], b'105')

    def test_large_mailbox_is_scanned_in_bounded_batches_before_import(self):
        class FakeMailbox:
            headers = 0
            def login(self, *args): pass
            def select(self, *args, **kwargs): return 'OK', []
            def response(self, key): return 'UIDVALIDITY', [b'42']
            def uid(self, operation, uid, query=None):
                if operation == 'search':
                    return 'OK', [b' '.join(str(i).encode() for i in range(1, 206))]
                if 'HEADER.FIELDS' in query:
                    self.headers += 1
                    return 'OK', [(uid + b' RFC822.SIZE 500', b'From: sender@example.test\r\nSubject: report\r\n\r\n')]
                msg = EmailMessage()
                msg.set_content('report')
                msg.add_attachment(uid, maintype='application', subtype='octet-stream', filename='stock.xlsx')
                return 'OK', [(b'body', msg.as_bytes())]
            def logout(self): pass
        mailbox = FakeMailbox()
        options = {'stock_imap_host':'example.test', 'stock_imap_user':'user', 'stock_imap_password':'test',
                   'stock_mail_sender':'sender@example.test', 'stock_mail_subject':'report'}
        monitor.MAIL_SCAN.clear()
        with patch.dict(monitor.OPTIONS, options, clear=True), \
             patch.object(monitor.imaplib, 'IMAP4_SSL', return_value=mailbox), \
             patch.object(monitor.imaplib, 'Internaldate2tuple', side_effect=lambda record: time.localtime(int(record.split()[0]))), \
             patch.object(monitor.time, 'time', return_value=1000), \
             patch.object(monitor, 'import_stock', return_value=1) as importer:
            monitor.poll_stock_mail()
            self.assertEqual(mailbox.headers, 200)
            importer.assert_not_called()
            monitor.poll_stock_mail()
            self.assertEqual(mailbox.headers, 205)
            self.assertEqual(importer.call_args.args[0], b'205')

    def test_mail_source_time_is_separate_from_import_time(self):
        rows = []
        for location in LOCATIONS:
            rows.extend([{'A': location}, {'A': 'ABC123', 'D': 'Товар', 'R': '1'}])
        report = workbook(rows)
        with patch.object(monitor.time, 'time', return_value=1000):
            self.assertEqual(monitor.import_stock(report, received=200), 1)
        with monitor.database() as db:
            self.assertEqual(monitor.state(db, 'stock_checked'), 1000)
            self.assertEqual(monitor.stock_source_time(db), 200)
            self.assertEqual(monitor.state(db, 'stock_import_source'), 'mail')
        with patch.object(monitor.time, 'time', return_value=1001):
            self.assertEqual(monitor.import_stock(report, received=300), 1)
            self.assertIsNone(monitor.import_stock(report, received=200))
        with patch.object(monitor.time, 'time', return_value=1002):
            self.assertEqual(monitor.import_stock(report), 1)
            self.assertIsNone(monitor.import_stock(report, received=1001))
        with monitor.database() as db:
            self.assertEqual(monitor.state(db, 'stock_import_source'), 'manual')

    def test_mail_import_identity_and_result_survive_initialization(self):
        rows = []
        for location in LOCATIONS:
            rows.extend([{'A': location}, {'A': 'ABC123', 'D': 'Товар', 'R': '1'}])
        event = {'scope': 'account', 'validity': '42', 'uid': '7', 'received': 200,
                 'sender': 'sender@example.test', 'subject': 'report', 'file': 'stock.xlsx', 'status': 'Подходит'}
        report = workbook(rows)
        with patch.object(monitor.time, 'time', return_value=1000):
            self.assertEqual(monitor.import_stock(report, received=200, mail_event=event), 1)
            with monitor.database() as db:
                monitor.record_mail_event(db, dict(event, status='Уже загружено', file=''))
            monitor.initialize()
        with monitor.database() as db:
            row = db.execute('SELECT * FROM stock_mail_events WHERE scope=? AND validity=? AND uid=?',
                             ('account', '42', '7')).fetchone()
            self.assertEqual((row['filename'], row['status'], row['imported']),
                             ('stock.xlsx', 'Импортировано артикулов: 1', 1))

    def test_mail_rescan_keeps_import_result_and_distinguishes_uidvalidity(self):
        rows = []
        for location in LOCATIONS:
            rows.extend([{'A': location}, {'A': 'ABC123', 'D': 'Товар', 'R': '1'}])
        message = EmailMessage()
        message['From'] = 'sender@example.test'
        message['Subject'] = 'report'
        message.set_content('report')
        message.add_attachment(workbook(rows), maintype='application', subtype='octet-stream', filename='stock.xlsx')
        raw = message.as_bytes()
        class FakeMailbox:
            validity = b'10'
            body_reads = 0
            def login(self, *args): pass
            def select(self, *args, **kwargs): return 'OK', []
            def response(self, name): return 'UIDVALIDITY', [self.validity]
            def uid(self, operation, uid, query=None):
                if operation == 'search': return 'OK', [b'7']
                if 'HEADER.FIELDS' in query:
                    return 'OK', [(f'RFC822.SIZE {len(raw)}'.encode(), b'From: sender@example.test\r\nSubject: report\r\n\r\n')]
                self.body_reads += 1
                return 'OK', [(b'body', raw)]
            def logout(self): pass
        mailbox = FakeMailbox()
        received = int(time.time()) - 20
        options = {'stock_imap_host': 'example.test', 'stock_imap_user': 'user',
                   'stock_imap_password': 'test', 'stock_mail_sender': 'sender@example.test'}
        with patch.dict(monitor.OPTIONS, options, clear=True), \
             patch.object(monitor.imaplib, 'IMAP4_SSL', return_value=mailbox), \
             patch.object(monitor.imaplib, 'Internaldate2tuple', return_value=time.localtime(received)):
            monitor.poll_stock_mail()
            monitor.initialize()
            monitor.poll_stock_mail()
            self.assertEqual(mailbox.body_reads, 1)
            self.assertEqual(monitor.MAIL_CHECK['messages'][0]['status'], 'Уже загружено')
            page = monitor.page({'stocks':['1'], 'mail_result':['imported']})
            self.assertIn('Уже загружено · Импортировано артикулов: 1', page)
            self.assertIn('stock.xlsx', page)
            mailbox.validity = b'11'
            monitor.poll_stock_mail()
        with monitor.database() as db:
            events = db.execute('SELECT validity,imported,filename FROM stock_mail_events ORDER BY validity').fetchall()
            self.assertEqual([(r['validity'], r['imported']) for r in events], [('10', 1), ('11', 0)])
            self.assertEqual(events[0]['filename'], 'stock.xlsx')

    def test_mail_log_migration_preserves_imported_result_and_filename(self):
        with monitor.database() as db:
            db.execute('DROP TABLE stock_mail_events')
            db.execute('''CREATE TABLE stock_mail_events (
                scope TEXT NOT NULL,validity TEXT NOT NULL,uid TEXT NOT NULL,received INTEGER NOT NULL,
                sender TEXT NOT NULL,subject TEXT NOT NULL,filename TEXT NOT NULL,status TEXT NOT NULL,
                imported INTEGER NOT NULL DEFAULT 0,updated INTEGER NOT NULL,PRIMARY KEY(scope,validity,uid))''')
            db.execute("INSERT INTO stock_mail_events VALUES('scope','42','7',200,'sender','report','stock.xlsx','Импортировано артикулов: 1',1,300)")
        monitor.initialize()
        with monitor.database() as db:
            row = db.execute('SELECT status,last_status,filename,imported FROM stock_mail_events').fetchone()
            self.assertEqual(tuple(row), ('Импортировано артикулов: 1', 'Импортировано артикулов: 1', 'stock.xlsx', 1))

    def test_mail_log_keeps_all_inspected_messages_and_rejected_older_attachment(self):
        invalid = EmailMessage()
        invalid['From'] = 'sender@example.test'
        invalid['Subject'] = 'report'
        invalid.set_content('Нет вложения')
        raw = invalid.as_bytes()
        class FakeMailbox:
            def login(self, *args): pass
            def select(self, *args, **kwargs): return 'OK', []
            def response(self, name): return 'UIDVALIDITY', [b'42']
            def uid(self, operation, uid, query=None):
                if operation == 'search': return 'OK', [' '.join(map(str, range(1, 26))).encode()]
                if 'HEADER.FIELDS' in query:
                    sender = b'sender@example.test' if uid == b'1' else b'other@example.test'
                    return 'OK', [(f'RFC822.SIZE {len(raw)}'.encode(), b'From: ' + sender + b'\r\nSubject: report\r\n\r\n')]
                return 'OK', [(b'body', raw)]
            def logout(self): pass
        options = {'stock_imap_host':'example.test', 'stock_imap_user':'user',
                   'stock_imap_password':'test', 'stock_mail_sender':'sender@example.test'}
        with patch.dict(monitor.OPTIONS, options, clear=True), \
             patch.object(monitor.imaplib, 'IMAP4_SSL', return_value=FakeMailbox()), \
             patch.object(monitor.imaplib, 'Internaldate2tuple', return_value=time.localtime(time.time()-20)):
            monitor.poll_stock_mail()
            page = monitor.page({'stocks':['1'], 'mail_sender':['sender@example.test'], 'mail_result':['rejected']})
            self.assertIn('Писем: 1', page)
            self.assertIn('Нужен один файл XLSX', page)
            all_mail = monitor.page({'stocks':['1'], 'mail_page':['2']})
            self.assertIn('Писем: 25 · Страница 2 из 2', all_mail)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM stock_mail_events').fetchone()[0], 25)
            row = db.execute("SELECT status FROM stock_mail_events WHERE uid='1'").fetchone()
            self.assertIn('Нужен один файл XLSX', row['status'])

    def test_mail_log_keeps_inspected_headers_after_connection_error(self):
        class FakeMailbox:
            def login(self, *args): pass
            def select(self, *args, **kwargs): return 'OK', []
            def response(self, name): return 'UIDVALIDITY', [b'42']
            def uid(self, operation, uid, query=None):
                if operation == 'search': return 'OK', [b'1 2']
                if uid == b'1': raise OSError('connection lost')
                return 'OK', [(b'RFC822.SIZE 500', b'From: other@example.test\r\nSubject: report\r\n\r\n')]
            def logout(self): pass
        options = {'stock_imap_host':'example.test', 'stock_imap_user':'user',
                   'stock_imap_password':'test', 'stock_mail_sender':'sender@example.test'}
        with patch.dict(monitor.OPTIONS, options, clear=True), \
             patch.object(monitor.imaplib, 'IMAP4_SSL', return_value=FakeMailbox()), \
             patch.object(monitor.imaplib, 'Internaldate2tuple', return_value=time.localtime(time.time()-20)):
            with self.assertRaises(OSError):
                monitor.poll_stock_mail()
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT uid FROM stock_mail_events').fetchone()[0], '2')

    def test_mail_review_mode_does_not_read_or_import_attachment(self):
        class FakeMailbox:
            def login(self, *args): pass
            def select(self, *args, **kwargs): return 'OK', []
            def response(self, name): return 'UIDVALIDITY', [b'42']
            def uid(self, operation, uid, query=None):
                if operation == 'search': return 'OK', [b'1']
                if 'HEADER.FIELDS' in query:
                    return 'OK', [(b'RFC822.SIZE 500', b'From: sender@example.test\r\nSubject: report\r\n\r\n')]
                raise AssertionError('review mode must not download the message')
            def logout(self): pass
        options = {'stock_imap_host':'example.test', 'stock_imap_user':'user', 'stock_imap_password':'test',
                   'stock_mail_sender':'sender@example.test', 'stock_mail_review_only':'1'}
        with patch.dict(monitor.OPTIONS, options, clear=True), \
             patch.object(monitor.imaplib, 'IMAP4_SSL', return_value=FakeMailbox()), \
             patch.object(monitor.imaplib, 'Internaldate2tuple', return_value=time.localtime(time.time()-20)), \
             patch.object(monitor, 'import_stock') as importer:
            monitor.poll_stock_mail()
            importer.assert_not_called()
            self.assertIn('ручная проверка', monitor.MAIL_CHECK['status'])
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT status FROM stock_mail_events').fetchone()[0], 'Ожидает ручной проверки')
            self.assertEqual(monitor.state(db, 'stock_checked'), 0)

    def test_large_zeroing_is_visible_without_rejecting_full_report(self):
        rows = []
        for location in LOCATIONS:
            rows.append({'A': location})
            rows.extend({'A': f'ART{i}', 'D': f'Товар {i}', 'R': '1'} for i in range(12))
        self.assertEqual(monitor.import_stock(workbook(rows)), 12)
        empty_rows = []
        for location in LOCATIONS:
            empty_rows.extend([{'A': location}, {'A': 'NEW', 'D': 'Новый товар', 'R': '1'}])
        self.assertEqual(monitor.import_stock(workbook(empty_rows)), 1)
        with monitor.database() as db:
            self.assertEqual(monitor.state(db, 'stock_zeroed_warning'), 12)
            self.assertEqual(db.execute('SELECT count(*) FROM stock_articles').fetchone()[0], 1)
        for query in ({}, {'stock_view':['parts']}, {'stock_view':['appliances']}, {'stocks':['1']}):
            page = monitor.page(query)
            self.assertIn('остаток стал нулевым у 12 ранее ненулевых артикулов', page)
            self.assertEqual(page.count('остаток стал нулевым у 12 ранее ненулевых артикулов'), 1)
        self.assertIn('href="?stocks=1"', monitor.page({}))
        monitor.import_stock(workbook(rows))
        self.assertNotIn('остаток стал нулевым у', monitor.page({}))

    def test_stock_import_rejects_doctype_in_utf16_sheet(self):
        output = io.BytesIO()
        with ZipFile(output, 'w') as archive:
            archive.writestr('xl/worksheets/sheet1.xml',
                             '<?xml version="1.0"?><!DOCTYPE worksheet><worksheet/>'.encode('utf-16'))
        with self.assertRaisesRegex(ValueError, 'неподдерживаемое объявление XML'):
            parse_stock_workbook(output.getvalue())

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
            self.assertEqual(before['stock_deviation'], -4)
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
            self.assertEqual(value['stock_norm_total'], 3)
            self.assertEqual(value['stock_deviation'], 0)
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
            self.assertEqual(product['stock_deviation'], 0)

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
            self.assertEqual((missing['norm'], missing['deviation']), (None, None))
            inventory.set_ignored(db, ['ABC123'])
            self.assertEqual(stock_norms.stock_snapshot(db, 'appliances')['products'], [])

    def test_all_regions_save_atomically_and_preserve_both_modes(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'Товар', 'parts', article='ABC123')
            regions = [r['id'] for r in db.execute('SELECT id FROM stock_regions WHERE active=1')]
            places = {region: [r['id'] for r in db.execute(
                'SELECT id FROM stock_locations WHERE region_id=? AND active=1', (region,))] for region in regions}
            settings = {region: {'mode': 'locations', 'value': '7',
                                 'locations': {place: '2' for place in places[region]}} for region in regions}
            stock_norms.save_all_regions(db, product, settings)
            settings[regions[0]]['mode'] = 'region'
            settings[regions[-1]]['value'] = '-1'
            with self.assertRaises(ValueError):
                stock_norms.save_all_regions(db, product, settings)
            self.assertTrue(all(r['mode'] == 'locations' for r in db.execute(
                'SELECT mode FROM inventory_region_norms WHERE product_id=?', (product,))))
            settings[regions[-1]]['value'] = '7'
            stock_norms.save_all_regions(db, product, settings)
            self.assertEqual(db.execute('SELECT value FROM inventory_location_norms WHERE product_id=? AND location_id=?',
                                        (product, places[regions[0]][0])).fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT value FROM inventory_region_norms WHERE product_id=? AND region_id=?',
                                        (product, regions[0])).fetchone()[0], 7)

    def test_partial_location_norms_are_summed_and_zero_is_not_controlled(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'Деталь', 'parts', article='ABC123')
            region = db.execute('SELECT id FROM stock_regions ORDER BY id').fetchone()[0]
            places = [r['id'] for r in db.execute('SELECT id FROM stock_locations WHERE region_id=? ORDER BY id', (region,))]
            stock_norms.save_region(db, product, region, 'locations', '', {places[0]: '4', places[1]: '0'})
            snap = stock_norms.stock_snapshot(db, 'parts')['products'][0]
            group = next(r for r in snap['regions'] if r['id'] == region)
            self.assertEqual(group['norm'], 4)
            self.assertEqual(snap['norm'], 4)
            self.assertEqual(group['places'][0]['norm'], 4)
            self.assertIsNone(group['places'][1]['norm'])

    def test_all_regions_form_is_single_and_saves_over_http(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'Деталь', 'parts', article='ABC123')
            regions = [r['id'] for r in db.execute('SELECT id FROM stock_regions WHERE active=1')]
            snapshot_product = stock_norms.stock_snapshot(db, 'parts')['products'][0]
        html = monitor.page({'stock_view': ['parts'], 'stock_item': [str(product)]}, csrf_token='test')
        self.assertIn('inventory_norm_save_all', html)
        self.assertEqual(html.count('Сохранить все регионы'), 1)
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                fields = {'token': monitor.TOKEN, 'action': 'inventory_norm_save_all',
                          'product_id': str(product), 'category': 'parts',
                          'revision': stock_norms.norm_revision(snapshot_product)}
                for region in regions:
                    fields[f'mode_{region}'] = 'region'
                    fields[f'region_value_{region}'] = str(region + 1)
                for region in snapshot_product['regions']:
                    for place in region['places']:
                        fields[f'loc_{place["id"]}'] = ''
                payload = urllib.parse.urlencode(fields).encode()
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/', data=payload, timeout=5) as response:
                    self.assertEqual(response.status, 200)
            finally:
                server.shutdown()
                thread.join()
        with monitor.database() as db:
            values = {r['region_id']: r['value'] for r in db.execute(
                'SELECT region_id,value FROM inventory_region_norms WHERE product_id=?', (product,))}
            self.assertEqual(values, {r: r + 1 for r in regions})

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

    def test_old_detailed_import_is_not_presented_as_current(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Прибор', 'R': '1'}])
        with monitor.database() as db:
            inventory.add_product(db, 'Прибор', 'parts', article='ABC123')
        monitor.import_stock(workbook(rows))
        with monitor.database() as db:
            checked = monitor.state(db, 'stock_checked')
            db.execute("UPDATE state SET value=? WHERE key='stock_locations_checked'", (checked - 73 * 3600,))
            snapshot = stock_norms.stock_snapshot(db, 'parts', now=checked)
            self.assertFalse(snapshot['detailed'])
            self.assertTrue(snapshot['location_expired'])
            self.assertTrue(all(place['stock'] is None for region in snapshot['products'][0]['regions'] for place in region['places']))

    def test_goal_alert_does_not_require_stock_or_full_norm(self):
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
            self.assertEqual(send.call_count, 1)
            self.assertNotIn('Отклонение от нормы', send.call_args.args[2])
            with monitor.database() as db:
                inventory.bind_article(db, 'ABC123', product_id)
                db.execute("UPDATE state SET value=? WHERE key='stock_checked'", (int(time.time()) - 73 * 3600,))
                db.execute('DELETE FROM stock_goal_alerts')
            send.reset_mock()
            monitor.send_goal_alerts()
            self.assertEqual(send.call_count, 1)
            self.assertNotIn('Отклонение от нормы', send.call_args.args[2])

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
            db.execute("INSERT OR REPLACE INTO state VALUES ('checked', 1735689600)")
            db.execute("INSERT OR REPLACE INTO state VALUES ('market_checked', 1735689600)")
            db.execute("INSERT INTO established_price_imports(received,imported,filename,item_count,unmatched) VALUES(1735689000,1735689600,'test.xlsx',1,0)")
        home = monitor.page({}, editor=True)
        self.assertNotIn('Остатки 1С · 01.01.2025 03:00', home)
        self.assertNotIn('ShopManager · 01.01.2025 03:00', home)
        self.assertNotIn(' UTC', home)
        self.assertNotIn('(Минск)', home)
        with patch.dict(monitor.OPTIONS, {'competitor_url': 'https://example.test'}, clear=True):
            settings = monitor.page({'settings':['1']}, editor=True)
            for label in ('ShopManager', 'Конкуренты', 'Остатки 1С', 'Установленные цены 1С'):
                self.assertIn(f'{label} · 01.01.2025 03:00', settings)
            self.assertNotIn(' UTC', settings)
        self.assertIn('Настроить магазины конкурентов', monitor.page({'settings':['1']}, editor=False))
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

    def test_manual_match_saves_future_article_and_rejects_conflicts(self):
        monitor.Handler.change(object(), {'item': 'sku', 'name': 'Модель'}, 'add')
        monitor.Handler.change(object(), {'item': 'other', 'name': 'Другой товар'}, 'add')
        with monitor.database() as db:
            target = db.execute("SELECT id FROM inventory_products WHERE watch_item='sku'").fetchone()[0]
            other = db.execute("SELECT id FROM inventory_products WHERE watch_item='other'").fetchone()[0]
            inventory.bind_article(db, 'TAKEN', other)
            db.execute("INSERT INTO inventory_ignored VALUES ('IGNORED')")
        page = monitor.page({'match_item': [str(target)]}, editor=True)
        self.assertIn('Ввести ID 1С вручную', page)
        self.assertIn('name="action" value="match_manual"', page)
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}/'
                fields = {'token': monitor.TOKEN, 'action': 'match_manual', 'product_id': str(target)}
                for article in ('TAKEN', 'IGNORED'):
                    fields['article'] = article
                    with self.assertRaises(urllib.error.HTTPError) as failed:
                        urllib.request.urlopen(base, data=urllib.parse.urlencode(fields).encode(), timeout=5)
                    self.assertEqual(failed.exception.code, 400)
                    self.assertIn(article, failed.exception.read().decode())
                fields['article'] = 'FUTURE-123'
                with urllib.request.urlopen(base, data=urllib.parse.urlencode(fields).encode(), timeout=5) as response:
                    self.assertEqual(response.status, 200)
                with monitor.database() as db:
                    self.assertEqual(db.execute("SELECT product_id FROM inventory_links WHERE article='FUTURE-123'").fetchone()[0], target)
                    self.assertIsNone(db.execute("SELECT 1 FROM stock_articles WHERE article='FUTURE-123'").fetchone())
                    self.assertEqual(db.execute("SELECT product_id FROM inventory_links WHERE article='TAKEN'").fetchone()[0], other)
                    self.assertIsNotNone(db.execute("SELECT 1 FROM inventory_ignored WHERE article='IGNORED'").fetchone())
                rows = []
                for location in LOCATIONS:
                    rows.extend([{'A': location}, {'A': 'FUTURE-123', 'D': 'Модель', 'R': '2'}])
                monitor.import_stock(workbook(rows))
                with monitor.database() as db:
                    product = next(p for p in stock_norms.stock_snapshot(db, 'appliances')['products'] if p['id'] == target)
                    self.assertEqual(product['stock'], 2 * len(LOCATIONS))
                    self.assertEqual(product['article'], 'FUTURE-123')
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
        options = {'stock_alerts_enabled': True, 'goal_telegram_token': 'test', 'goal_telegram_chat': '-1',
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
            product = inventory.add_product(db, 'Деталь', 'parts', article='ABSENT')
            for region in db.execute('SELECT id FROM stock_regions').fetchall():
                stock_norms.save_region(db, product, region['id'], 'region', '1', {})
        monitor.import_stock(workbook(rows))
        opts = {'stock_alerts_enabled': True, 'goal_telegram_token': 'test', 'goal_telegram_chat': '-1', 'goal_app_url': 'https://example.test/'}
        with patch.dict(monitor.OPTIONS, opts, clear=True):
            with patch.object(monitor, 'send_telegram', side_effect=monitor.TelegramDeliveryError('отклонено')):
                with self.assertRaises(monitor.TelegramDeliveryError):
                    monitor.send_stock_alerts()
            with monitor.database() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM stock_deficit_alerts').fetchone()[0], 0)
            with patch.object(monitor, 'send_telegram') as send:
                monitor.send_stock_alerts()
                self.assertEqual(send.call_count, 1)

    def test_ambiguous_alert_is_not_repeated_until_manually_resolved(self):
        self.assertEqual(monitor.reserve_alerts('goal', '-1:2', [('SKU', 'buy', 123)]), ['SKU'])
        monitor.initialize()
        self.assertEqual(monitor.reserve_alerts('goal', '-1:2', [('SKU', 'buy', 123)]), [])
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT status FROM alert_delivery_attempts').fetchone()[0], 'uncertain')
        monitor.finish_alerts('goal', '-1:2', ['SKU'], 'sent')
        with monitor.database() as db:
            self.assertEqual(tuple(db.execute('SELECT chat,item,target_type,target FROM stock_goal_alerts').fetchone()),
                             ('-1:2', 'SKU', 'buy', 123))
            self.assertEqual(db.execute('SELECT count(*) FROM alert_delivery_attempts').fetchone()[0], 0)

    def test_stock_alert_timeout_needs_explicit_resolution(self):
        rows = []
        for name in LOCATIONS:
            rows.extend([{'A': name}, {'A': 'ABC123', 'D': 'Прибор', 'R': '1'}])
        with monitor.database() as db:
            product = inventory.add_product(db, 'Деталь', 'parts', article='ABSENT')
            region = db.execute('SELECT id FROM stock_regions LIMIT 1').fetchone()[0]
            stock_norms.save_region(db, product, region, 'region', '1', {})
        monitor.import_stock(workbook(rows))
        opts = {'stock_alerts_enabled': True, 'goal_telegram_token': 'test', 'goal_telegram_chat': '-1', 'goal_app_url': 'https://example.test/'}
        with patch.dict(monitor.OPTIONS, opts, clear=True):
            with patch.object(monitor, 'send_telegram', side_effect=TimeoutError()):
                with self.assertRaises(monitor.TelegramDeliveryError):
                    monitor.send_stock_alerts()
            with patch.object(monitor, 'send_telegram') as send:
                monitor.send_stock_alerts()
                send.assert_not_called()
                monitor.finish_alerts('stock', '-1', [product], 'retry')
                monitor.send_stock_alerts()
                send.assert_called_once()


if __name__ == '__main__':
    unittest.main()
