import sys
import json
import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor


class PriceObservationsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data, self.old_options = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = Path(self.tmp.name), {'history_days': 90, 'poll_hours': 6, 'competitor_url': 'https://example.test'}
        monitor.initialize()

    def tearDown(self):
        monitor.DATA, monitor.OPTIONS = self.old_data, self.old_options
        self.tmp.cleanup()

    def test_positive_numeric_stock_overrides_unavailable_status(self):
        raw = json.dumps({'products': [
            {'id': 'SKU', 'name': 'Товар', 'priceId': 'a', 'origPriceWRate': 90,
             'stock': 3, 'inStock': 0,
             'extraPrices': [{'priceId': 'b', 'origPriceWRate': 80, 'stock': 0, 'inStock': 0},
                             {'priceId': 'c', 'origPriceWRate': 70, 'inStock': 0}]}]}).encode()
        with monitor.database() as db:
            db.execute("INSERT INTO watch VALUES('SKU','Товар',10000,'buy')")
        monitor.ingest(raw)
        with monitor.database() as db:
            row = monitor.results(db)[0]
            self.assertEqual((row['buy'], row['low_90']), (9000, 9000))
            self.assertEqual(row['buy_suppliers'], ['a'])
            self.assertEqual(monitor.decision(row)[0], 'Цель достигнута')
            self.assertEqual(sorted(x['stock'] for x in db.execute('SELECT stock FROM offers')), [0, 0, 3])

    def test_existing_feed_is_reprocessed_after_rule_change(self):
        raw = json.dumps({'products': [{'id': 'SKU', 'priceId': 'a',
            'origPriceWRate': 90, 'stock': 3, 'inStock': 0}]}).encode()
        with monitor.database() as db:
            db.execute("INSERT INTO watch VALUES('SKU','Товар',NULL,'buy')")
            db.execute("INSERT INTO snapshots VALUES(1,?,?,'')", (hashlib.sha256(b'supplier-stock-v2\0' + raw).hexdigest(), int(time.time())))
            db.execute("INSERT INTO sources VALUES('a','a','supplier')")
            db.execute("INSERT INTO offers VALUES(1,'SKU','a',NULL,9000,0)")
        monitor.ingest(raw)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM snapshots').fetchone()[0], 2)
            self.assertEqual(monitor.results(db)[0]['buy'], 9000)
        monitor.ingest(raw)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM snapshots').fetchone()[0], 2)

    def test_original_supplier_stock_is_used_and_label_is_preserved(self):
        raw = json.dumps({'products': [{'id': 'SKU', 'priceId': 'a',
            'origPriceWRate': 1359.59, 'stock': 0, 'origStock': '>10', 'inStock': 2,
            'extraPrices': [{'priceId': 'b', 'origPriceWRate': 1465, 'stock': 5, 'inStock': 1}]}]}).encode()
        with monitor.database() as db:
            db.execute("INSERT INTO watch VALUES('SKU','Товар',140000,'buy')")
        monitor.ingest(raw)
        with monitor.database() as db:
            row = monitor.results(db)[0]
            self.assertEqual((row['buy'], row['buy_suppliers']), (135959, ['a']))
            self.assertEqual(monitor.decision(row)[0], 'Цель достигнута')
            history = monitor.purchase_history(db, 'SKU', time.time()-86400)
            self.assertIn('&gt;10', monitor.purchase_history_view(history))
            snapshot = {'products': [{'watch_item': 'SKU'}]}
            monitor.enrich_stock_prices(db, snapshot, [row])
            self.assertIn('a: >10 шт.', snapshot['products'][0]['price']['confirmed_supplier'])
        self.assertEqual(monitor.supplier_stock(0, '0', 2)[0], 0)
        self.assertEqual(monitor.supplier_stock(0, 'под заказ', 2)[0], 0)
        self.assertEqual(monitor.supplier_stock(0, '1', 2)[0], 1)
    def test_unchanged_feed_observations_keep_minimum_and_actual_days(self):
        now = int(time.time())
        parsed = ('', {'src': ('Поставщик', False)}, [('SKU','src',20000,9000,1)], {'SKU':'Товар'})
        with monitor.database() as db:
            db.execute("INSERT INTO watch VALUES('SKU','Товар',10000,'buy')")
        with patch.object(monitor, 'parse', return_value=parsed):
            for when in (now - 100 * 86400, now - 2 * 86400, now):
                with patch.object(monitor.time, 'time', return_value=when):
                    monitor.ingest(b'identical')
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM snapshots').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM price_observations').fetchone()[0], 2)
            row = monitor.results(db)[0]
            self.assertEqual((row['buy'], row['low_90']), (9000, 9000))
            history = monitor.purchase_history(db, 'SKU', now - 90 * 86400)
            self.assertEqual(len(history), 2)
            self.assertTrue(all(day['price'] == 9000 for day in history))

    def test_unchanged_competitor_feed_is_observed_once_per_day(self):
        now = int(time.time())
        raw = 'title;shop\nМодель;100\n'.encode()
        with patch.object(monitor, 'download', return_value=raw):
            for when in (now - 2 * 86400, now, now):
                with patch.object(monitor.time, 'time', return_value=when):
                    monitor.sync_market()
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM market_history').fetchone()[0], 2)

    def test_changed_price_and_failed_check_do_not_invent_observations(self):
        now = int(time.time())
        with monitor.database() as db:
            db.execute("INSERT INTO watch VALUES('SKU','Товар',NULL,'buy')")
        def parsed(cost):
            return ('', {'src': ('Поставщик', False)}, [('SKU','src',20000,cost,1)], {'SKU':'Товар'})
        with patch.object(monitor, 'parse', return_value=parsed(9000)), patch.object(monitor.time, 'time', return_value=now-2*86400):
            monitor.ingest(b'first')
        with patch.object(monitor, 'parse', side_effect=ValueError('bad feed')), patch.object(monitor.time, 'time', return_value=now-86400):
            with self.assertRaises(ValueError):
                monitor.ingest(b'bad')
        with patch.object(monitor, 'parse', return_value=parsed(11000)), patch.object(monitor.time, 'time', return_value=now):
            monitor.ingest(b'second')
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM price_observations').fetchone()[0], 2)
            self.assertEqual(monitor.results(db)[0]['low_90'], 9000)
            days = monitor.purchase_history(db, 'SKU', now-90*86400)
            self.assertEqual(sorted(day['price'] for day in days), [9000, 11000])

    def test_upgrade_only_records_known_last_successful_check(self):
        now = int(time.time())
        with monitor.database() as db:
            db.execute("INSERT INTO snapshots VALUES(1,'old',?,'')", (now-100*86400,))
            db.execute("INSERT OR REPLACE INTO state VALUES('checked',?)", (now-86400,))
        monitor.initialize()
        with monitor.database() as db:
            observations = db.execute('SELECT snapshot,observed FROM price_observations').fetchall()
            self.assertEqual([(x['snapshot'], x['observed']) for x in observations], [(1, now-86400)])
        monitor.initialize()
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM price_observations').fetchone()[0], 1)

    def test_future_observations_are_not_shown_as_90_day_history(self):
        now = int(time.time())
        with monitor.database() as db:
            db.execute("INSERT INTO watch VALUES('SKU','Товар',NULL,'buy')")
            db.execute("INSERT INTO sources VALUES('src','Поставщик','supplier')")
            db.execute("INSERT INTO snapshots VALUES(1,'old',?,'')", (now-3600,))
            db.execute("INSERT INTO snapshots VALUES(2,'future',?,'')", (now+86400,))
            db.execute("INSERT INTO offers VALUES(1,'SKU','src',20000,9000,1)")
            db.execute("INSERT INTO offers VALUES(2,'SKU','src',20000,1000,1)")
            db.execute("INSERT INTO market_history VALUES(?,'Модель','Магазин',12000)", (now-3600,))
            db.execute("INSERT INTO market_history VALUES(?,'Модель','Магазин',1000)", (now+86400,))
            with patch.object(monitor.time, 'time', return_value=now):
                self.assertEqual(monitor.results(db)[0]['low_90'], 9000)
                history = monitor.purchase_history(db, 'SKU', now-90*86400)
                self.assertEqual([d['price'] for d in history], [9000])
                with patch.object(monitor, 'price_chart', return_value='') as chart:
                    monitor.price_charts(db, history, 'Модель', now-90*86400)
                market_points = chart.call_args_list[1].args[0]
                self.assertEqual([p['price'] for p in market_points], [12000])
