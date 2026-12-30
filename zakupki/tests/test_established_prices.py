import io
import tempfile
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch
import sys
import urllib.request
import urllib.parse
import threading
from http.server import ThreadingHTTPServer

from openpyxl import Workbook
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import established_prices as ep
import inventory
import monitor


def workbook(rows):
    wb = Workbook()
    ws = wb.active
    ws.append(['Прайс-лист'])
    ws.append(['Артикул', 'Номенклатура', 'Оптовая цена Gefest', 'РРЦ для оптового прайса', 'Сразу'])
    ws.append(['', 'Группа товаров'])
    for row in rows:
        ws.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


class EstablishedPricesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data, self.old_options = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = Path(self.tmp.name), {}
        monitor.initialize()

    def tearDown(self):
        monitor.DATA, monitor.OPTIONS = self.old_data, self.old_options
        self.tmp.cleanup()

    def test_skip_do_not_use_before_checking_duplicates_and_prices(self):
        products = ep.parse(workbook([
            ['A', 'Уплотнение (НЕ   ИСПОЛЬЗОВАТЬ)', 0, None, 0],
            ['A', 'Уплотнение', 7.77, None, 27],
            ['B', 'Не использовать товар', 3, None, 4],
        ]))
        self.assertEqual(list(products), ['A'])
        self.assertEqual(products['A']['wholesale'], 777)
        with self.assertRaisesRegex(ValueError, 'повторяется'):
            ep.parse(workbook([['A', 'Уплотнение', 1, None, 2], ['A', 'Другая позиция', 3, None, 4]]))

    def test_manual_purchase_price_markup_date_and_history(self):
        now = int(time.time())
        with monitor.database() as db:
            product = inventory.add_product(db, 'Деталь', 'parts', article='P')
            ep.apply(db, ep.parse(workbook([['P', 'Деталь', 120, None, 150]])), now)
            monitor.save_manual_purchase(db, str(product), 'parts', '100,00', 'Коллега', now)
            monitor.save_manual_purchase(db, str(product), 'parts', '100', 'Коллега', now+10)
            history = db.execute('SELECT * FROM manual_purchase_history').fetchall()
            self.assertEqual(len(history), 1)
            self.assertEqual(db.execute('SELECT updated FROM manual_purchase_prices').fetchone()[0], now+10)
            html = monitor.established_monitor(db, {'set_prices':['1'], 'set_stock':['all']}, [], monitor.form)
            self.assertIn('Наценка +20.0%', html)
            self.assertIn('Наценка +50.0%', html)
            self.assertIn('Вручную ·', html)
            monitor.save_manual_purchase(db, str(product), 'parts', '110', 'Коллега', now+20)
            self.assertEqual(db.execute('SELECT count(*) FROM manual_purchase_history').fetchone()[0], 2)
            monitor.save_manual_purchase(db, str(product), 'parts', '', 'Коллега', now+30)
            self.assertEqual(db.execute('SELECT count(*) FROM manual_purchase_history').fetchone()[0], 3)
            self.assertIsNone(db.execute('SELECT * FROM manual_purchase_prices').fetchone())
            with self.assertRaises(monitor.FormError):
                monitor.save_manual_purchase(db, str(product), 'parts', 'not a price', 'Коллега')
        page = monitor.page({'stock_view':['parts'], 'stock_item':[str(product)]})
        self.assertIn('История ручной закупочной цены', page)
        self.assertIn('Коллега', page)

    def test_manual_purchase_card_saves_over_http(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'Деталь', 'parts', article='P')
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                payload = urllib.parse.urlencode({'token':monitor.TOKEN, 'action':'manual_purchase_save',
                    'category':'parts', 'product_id':str(product), 'manual_price':'120.50'}).encode()
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/', payload) as response:
                    self.assertIn('120.50', response.read().decode())
                with monitor.database() as db:
                    self.assertEqual(db.execute('SELECT price FROM manual_purchase_prices').fetchone()[0], 12050)
            finally:
                server.shutdown()
                thread.join()

    def test_markup_filters_include_boundaries_and_exclude_missing(self):
        now = int(time.time())
        with monitor.database() as db:
            a = inventory.add_product(db, 'Деталь A', 'parts', article='A')
            inventory.add_product(db, 'Деталь B', 'parts', article='B')
            monitor.save_manual_purchase(db, str(a), 'parts', '100', 'Коллега', now)
            ep.apply(db, ep.parse(workbook([['A', 'Деталь A', 120, None, 150],
                                           ['B', 'Деталь B', 120, None, 150]])), now)
            def view(**kw):
                return monitor.established_monitor(db, {'set_prices':['1'], 'set_stock':['all'],
                    **{k:[v] for k,v in kw.items()}}, [], monitor.form)
            html = view(set_wholesale_min='20', set_wholesale_max='20', set_shop_min='50,0', set_shop_max='50')
            self.assertIn('Деталь A', html)
            self.assertNotIn('Деталь B', html)
            self.assertIn('aria-label="Цена опт: фильтр"', html)
            self.assertIn('aria-label="Цена магазины: фильтр"', html)
            self.assertIn('Все · ≥ 20% · ≤ 20%', html)
            self.assertIn('name="set_wholesale_min"', html)
            self.assertIn('name="set_shop_max"', html)
            self.assertNotIn('Фильтр по наценке, %</summary>', html)
            self.assertNotIn('Деталь A', view(set_shop_min='50.1'))
            self.assertNotIn('Деталь A', view(set_wholesale_max='19.9'))
            self.assertIn('Нижняя граница', view(set_shop_min='51', set_shop_max='50'))
            self.assertIn('Укажите корректные границы', view(set_shop_min='abc'))

    def test_import_history_empty_price_missing_product_and_duplicates(self):
        first = ep.parse(workbook([['A', 'Холодильник', 90, 150, 100], ['B', 'Деталь', 20, None, 25]]))
        with monitor.database() as db:
            inventory.add_product(db, 'Холодильник', 'appliances', article='A')
            result = ep.apply(db, first, 100, 'prices.xlsx')
            self.assertEqual((result['count'], result['unmatched']), (2, 1))
            second = ep.parse(workbook([['A', 'Холодильник', 91, None, None]]))
            ep.apply(db, second, 200, 'new.xlsx')
            a = db.execute("SELECT * FROM established_prices WHERE article='A'").fetchone()
            b = db.execute("SELECT * FROM established_prices WHERE article='B'").fetchone()
            self.assertEqual((a['wholesale'], a['shop'], a['rrp']), (9100, None, None))
            self.assertEqual((b['shop'], b['received']), (2500, 100))
            self.assertLess(b['import_id'], a['import_id'])
            self.assertIsNotNone(db.execute("SELECT 1 FROM established_price_history WHERE article='A' AND field='shop' AND old_value=10000 AND new_value IS NULL AND received=200").fetchone())
            self.assertIsNone(ep.apply(db, first, 199))
        with self.assertRaisesRegex(ValueError, 'повторяется'):
            ep.parse(workbook([['A', 'Товар', 1, None, 1], ['A', 'Другой', 2, None, 2]]))
        for invalid in (0, -1, '#N/A', '=1+2'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                ep.parse(workbook([['A', 'Товар', invalid, None, 1]]))
        with monitor.database() as db:
            self.assertEqual(db.execute("SELECT wholesale FROM established_prices WHERE article='A'").fetchone()[0], 9100)

    def test_exact_five_percent_boundaries_and_staleness(self):
        for price, expected in [(9499, 'Есть запас для повышения'), (9500, 'Около рынка'), (10500, 'Около рынка'), (10501, 'Выше рынка')]:
            self.assertEqual(ep.market_comparison(price, 10000)[0], expected)
        self.assertIsNone(ep.market_comparison(10000, None)[1])
        self.assertIsNone(ep.market_comparison(10000, 10000, missing=True)[1])
        self.assertIsNone(ep.market_comparison(None, 10000)[1])

    def test_independent_mail_import_and_unknown_articles_screen(self):
        m = EmailMessage()
        m['From'], m['Subject'] = 'sender@example.test', 'Цена отчет импорт 28.12'
        m.set_content('Данные')
        m.add_attachment(workbook([['PART1', 'Деталь', None, None, 7]]), maintype='application', subtype='octet-stream', filename='p.xlsx')
        raw = m.as_bytes()
        class Mailbox:
            reads = 0
            def login(self, *args): pass
            def select(self, *args, **kwargs): return 'OK', []
            def response(self, name): return 'UIDVALIDITY', [b'42']
            def uid(self, operation, uid, query=None):
                if operation == 'search': return 'OK', [b'7']
                if 'HEADER.FIELDS' in query:
                    return 'OK', [(f'RFC822.SIZE {len(raw)}'.encode(), b'From: sender@example.test\r\nSubject: Price report\r\n\r\n')]
                self.reads += 1
                return 'OK', [(b'body', raw)]
            def logout(self): pass
        box = Mailbox()
        opts = {'stock_imap_host':'example.test', 'stock_imap_user':'user', 'stock_imap_password':'test',
                'stock_mail_sender':'sender@example.test', 'price_mail_subject':'price report'}
        with patch.dict(monitor.OPTIONS, opts, clear=True), patch.object(monitor.imaplib, 'IMAP4_SSL', return_value=box), \
             patch.object(monitor.imaplib, 'Internaldate2tuple', return_value=time.localtime(time.time()-10)):
            monitor.poll_stock_mail()
            monitor.poll_price_mail()
            monitor.poll_price_mail()
            self.assertEqual(box.reads, 1)
            with monitor.database() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM stock_articles').fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT count(*) FROM established_prices').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT imported FROM established_price_mail').fetchone()[0], 1)
            self.assertIn('PART1', monitor.page({'manage_inventory':['1'], 'inventory_filter':['unmatched']}))
            self.assertIn('PART1', monitor.page({'set_prices':['1'], 'set_stock':['all'], 'set_mapping':['unmatched']}))

    def test_ui_both_categories_and_price_history(self):
        now = int(time.time())
        with monitor.database() as db:
            appliance = inventory.add_product(db, 'Холодильник', 'appliances', article='FRIDGE')
            part = inventory.add_product(db, 'Запчасть', 'parts', article='PART')
            ep.apply(db, ep.parse(workbook([['FRIDGE', 'Холодильник', 90, 150, 100],
                                           ['PART', 'Запчасть', 5, None, 10]])), now-60)
            loc = db.execute('SELECT id FROM stock_locations WHERE active=1 LIMIT 1').fetchone()[0]
            for article in ('FRIDGE', 'PART'):
                db.execute('INSERT INTO stock_location_values VALUES(?,?,?)', (article, loc, 2))
            db.execute("INSERT OR REPLACE INTO state VALUES ('stock_checked',?)", (now,))
            db.execute("INSERT OR REPLACE INTO state VALUES ('stock_locations_checked',?)", (now,))
            page = monitor.established_monitor(db, {'set_prices':['1']}, [], monitor.form)
            self.assertIn('Холодильник', page)
            self.assertIn('Запчасть', page)
            self.assertIn('Нет цены конкурента', page)
            page = monitor.established_monitor(db, {'set_prices':['1'], 'set_q':['FRIDGE']}, [], monitor.form)
            self.assertIn('Холодильник', page)
            self.assertNotIn('Запчасть', page)
            card = monitor.established_card(db, 'FRIDGE')
            self.assertIn('История установленных цен', card)
            self.assertIn('100.00', card)
            ep.apply(db, ep.parse(workbook([['PART', 'Запчасть', 5, None, 10]])), now-30)
            self.assertIn('Нет в последнем прайсе', monitor.established_card(db, 'FRIDGE'))
        self.assertIn('История установленных цен', monitor.page({'stock_view':['parts'], 'stock_item':[str(part)]}))

    def test_comparison_and_unconfirmed_supplier_price_in_view(self):
        now = int(time.time())
        with monitor.database() as db:
            db.execute("INSERT INTO watch(item,name) VALUES('sku','Товар')")
            inventory.add_product(db, 'Товар', 'appliances', watch_item='sku', article='A')
            ep.apply(db, ep.parse(workbook([['A', 'Товар', None, None, 110]])), now-60)
            watch = {'item':'sku', 'market':10000, 'market_shops':['shop.example'], 'buy':None,
                     'unavailable_buy':8000, 'buy_supplier':'Поставщик', 'price_fresh':True, 'low_90':7000}
            html = monitor.established_monitor(db, {'set_prices':['1'], 'set_stock':['all']}, [watch], monitor.form)
            self.assertIn('Выше рынка', html)
            self.assertIn('10.00 BYN (+10.0%)', html)
            self.assertIn('80.00<span class="sub">Остаток не подтверждён · Поставщик</span>', html)
            self.assertIn('100.00<span class="sub">shop.example</span>', html)
            self.assertIn('class="established-table"', html)
            self.assertIn('aria-label="Установленные цены" tabindex="0"', html)
            self.assertIn('70.00', html)
            watch['market'] = None
            html = monitor.established_monitor(db, {'set_prices':['1'], 'set_stock':['all']}, [watch], monitor.form)
            self.assertIn('Нет актуальной цены конкурента', html)
            self.assertNotIn('Выше рынка ·', html)

    def test_price_presence_filters_and_markup(self):
        now = int(time.time())
        with monitor.database() as db:
            db.execute("INSERT INTO watch(item,name) VALUES('sku','Товар A')")
            inventory.add_product(db, 'Товар A', 'appliances', watch_item='sku', article='A')
            inventory.add_product(db, 'Товар B', 'parts', article='B')
            ep.apply(db, ep.parse(workbook([['A', 'Товар A', 120, None, 150],
                                           ['B', 'Товар B', None, None, 10]])), now)
            watch = {'item':'sku', 'market':20000, 'market_shops':['shop.example'], 'buy':10000,
                     'unavailable_buy':None, 'buy_supplier':'Поставщик', 'price_fresh':True, 'low_90':10000}
            def view(**filters):
                return monitor.established_monitor(db, {'set_prices':['1'], 'set_stock':['all'],
                    **{k:[v] for k,v in filters.items()}}, [watch], monitor.form)
            html = view()
            self.assertIn('Наценка +20.0%', html)
            self.assertIn('Наценка +50.0%', html)
            self.assertNotIn('Товар A', view(set_market='missing'))
            self.assertIn('Товар B', view(set_market='missing'))
            self.assertNotIn('Товар A', view(set_wholesale='missing'))
            self.assertIn('Товар B', view(set_wholesale='missing'))
            self.assertIn('Товар A', view(set_shop='present'))
            watch['price_fresh'] = False
            self.assertNotIn('Наценка +50.0%', view())
            watch['price_fresh'] = True
            ep.apply(db, ep.parse(workbook([['B', 'Товар B', None, None, 10]])), now+1)
            self.assertIn('Товар A', view(set_shop='missing'))
            self.assertNotIn('Наценка +50.0%', view())

    def test_invalid_newer_price_does_not_replace_old_values(self):
        with monitor.database() as db:
            ep.apply(db, ep.parse(workbook([['A', 'Товар', 1, None, 2]])), 100)
        with self.assertRaises(ValueError):
            ep.parse(workbook([['A', 'Товар', 1, None, 0]]))
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT shop FROM established_prices').fetchone()[0], 200)
            self.assertEqual(db.execute('SELECT count(*) FROM established_price_imports').fetchone()[0], 1)

    def test_mail_rule_user_interface_and_persistence(self):
        self.assertIn('price_mail_rule_save', monitor.EDITOR_ACTIONS)
        self.assertIn('check_price_mail', monitor.EDITOR_ACTIONS)
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                fields = {'token': monitor.TOKEN, 'action': 'price_mail_rule_save',
                          'price_mail_sender': 'sender@example.test', 'price_mail_subject': 'price report'}
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/',
                                            data=urllib.parse.urlencode(fields).encode(), timeout=5) as response:
                    page = response.read().decode()
                    self.assertIn('Загрузка цен и журнал', page)
                    self.assertIn('price report', page)
                with monitor.database() as db:
                    self.assertEqual(db.execute("SELECT value FROM settings WHERE key='price_mail_subject'").fetchone()[0], 'price report')
                self.assertTrue(monitor.price_mail_matches('sender@example.test', 'PRICE REPORT 28.12'))
                self.assertFalse(monitor.price_mail_matches('other@example.test', 'PRICE REPORT'))
                self.assertFalse(monitor.price_mail_matches('sender@example.test', 'stock report'))
            finally:
                server.shutdown()
                thread.join()

    def test_unmatched_price_article_can_be_bound_or_ignored(self):
        with monitor.database() as db:
            ep.apply(db, ep.parse(workbook([['A', 'Товар А', None, None, 2],
                                           ['B', 'Товар Б', None, None, 3]])), 100)
            product_id = inventory.add_product(db, 'Товар А', 'parts')
            inventory.bind_article(db, 'A', product_id)
            inventory.set_ignored(db, ['B'])
            self.assertEqual(db.execute("SELECT product_id FROM inventory_links WHERE article='A'").fetchone()[0], product_id)
            self.assertIsNotNone(db.execute("SELECT 1 FROM inventory_ignored WHERE article='B'").fetchone())
        self.assertIn('Товар А', monitor.page({'set_prices':['1'], 'set_stock':['all']}))

    def test_stock_and_price_reports_import_separately_from_same_sender(self):
        from tests.test_stock_foundation import workbook as stock_workbook
        stock_rows = []
        for loc in monitor.LOCATIONS:
            stock_rows.extend([{'A': loc}, {'A': 'A', 'D': 'Товар А', 'R': 1}])
        def email(subject, attachment):
            m = EmailMessage()
            m['From'], m['Subject'] = 'sender@example.test', subject
            m.set_content('report')
            m.add_attachment(attachment, maintype='application', subtype='octet-stream', filename='report.xlsx')
            return m.as_bytes()
        mail = {b'1': ('stock report', email('stock report', stock_workbook(stock_rows))),
                b'2': ('price report', email('price report', workbook([['A', 'Товар А', 10, None, 20]])))}
        class Mailbox:
            def login(self, *args): pass
            def select(self, *args, **kwargs): return 'OK', []
            def response(self, name): return 'UIDVALIDITY', [b'42']
            def uid(self, operation, uid, query=None):
                if operation == 'search': return 'OK', [b'1 2']
                subject, body = mail[uid]
                if 'HEADER.FIELDS' in query:
                    return 'OK', [(f'RFC822.SIZE {len(body)}'.encode(),
                                   f'From: sender@example.test\r\nSubject: {subject}\r\n\r\n'.encode())]
                return 'OK', [(b'body', body)]
            def logout(self): pass
        opts = {'stock_imap_host':'example.test', 'stock_imap_user':'user', 'stock_imap_password':'test',
                'stock_mail_sender':'sender@example.test', 'stock_mail_subject':'', 'price_mail_subject':'price report'}
        with patch.dict(monitor.OPTIONS, opts, clear=True), patch.object(monitor.imaplib, 'IMAP4_SSL', side_effect=lambda *a, **k: Mailbox()), \
             patch.object(monitor.imaplib, 'Internaldate2tuple', return_value=time.localtime(time.time()-10)):
            monitor.poll_stock_mail()
            monitor.poll_price_mail()
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM stock_articles').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT shop FROM established_prices WHERE article=?', ('A',)).fetchone()[0], 2000)
            self.assertIsNone(db.execute("SELECT 1 FROM stock_mail_events WHERE subject='price report'").fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM established_price_mail WHERE subject='stock report' AND imported=0").fetchone())

    def test_newest_bad_mail_does_not_apply_older_attachment(self):
        now = int(time.time())
        with monitor.database() as db:
            ep.apply(db, ep.parse(workbook([['A', 'Товар', 1, None, 2]])), now-100)
        older = EmailMessage()
        older['From'], older['Subject'] = 'sender@example.test', 'price report'
        older.set_content('data')
        older.add_attachment(workbook([['A', 'Товар', 3, None, 4]]), maintype='application', subtype='octet-stream', filename='p.xlsx')
        broken = EmailMessage()
        broken['From'], broken['Subject'] = 'sender@example.test', 'price report'
        broken.set_content('missing attachment')
        bodies = {b'1': older.as_bytes(), b'2': broken.as_bytes()}
        class Mailbox:
            def login(self, *args): pass
            def select(self, *args, **kwargs): return 'OK', []
            def response(self, name): return 'UIDVALIDITY', [b'42']
            def uid(self, operation, uid, query=None):
                if operation == 'search': return 'OK', [b'1 2']
                if 'HEADER.FIELDS' in query:
                    return 'OK', [(uid + f' RFC822.SIZE {len(bodies[uid])}'.encode(),
                                   b'From: sender@example.test\r\nSubject: price report\r\n\r\n')]
                return 'OK', [(b'body', bodies[uid])]
            def logout(self): pass
        opts = {'stock_imap_host':'example.test', 'stock_imap_user':'user', 'stock_imap_password':'test',
                'stock_mail_sender':'sender@example.test', 'price_mail_subject':'price report'}
        with patch.dict(monitor.OPTIONS, opts, clear=True), patch.object(monitor.imaplib, 'IMAP4_SSL', return_value=Mailbox()), \
             patch.object(monitor.imaplib, 'Internaldate2tuple', side_effect=lambda rec: time.localtime(now-(10 if rec.startswith(b'2 ') else 20))):
            monitor.poll_price_mail()
        with monitor.database() as db:
            self.assertEqual(db.execute("SELECT shop FROM established_prices WHERE article='A'").fetchone()[0], 200)
            self.assertEqual(db.execute('SELECT count(*) FROM established_price_imports').fetchone()[0], 1)
            self.assertIn('более новый', db.execute("SELECT status FROM established_price_mail WHERE uid='1'").fetchone()[0])

