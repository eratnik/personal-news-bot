import hashlib
import sqlite3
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
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor


class AuditSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data, self.old_options = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = Path(self.tmp.name), {}
        monitor.initialize()

    def tearDown(self):
        monitor.DATA, monitor.OPTIONS = self.old_data, self.old_options
        self.tmp.cleanup()

    def test_account_rate_limit_survives_restart_and_not_shared_by_colleagues(self):
        good = hashlib.sha256(b'alice:correct').digest()
        wrong = hashlib.sha256(b'alice:wrong').digest()
        now = 1760000000
        for i in range(5):
            self.assertEqual(monitor.check_editor_login('alice', wrong, (good,), now+i), 'invalid')
        monitor.initialize()
        self.assertEqual(monitor.check_editor_login('alice', good, (good,), now+10), 'blocked')
        bob = hashlib.sha256(b'bob:correct').digest()
        self.assertEqual(monitor.check_editor_login('bob', bob, (good, bob), now+10), 'ok')
        self.assertEqual(monitor.check_editor_login('alice', good, (good,), now+305), 'ok')
        with monitor.database() as db:
            self.assertIsNone(db.execute('SELECT * FROM editor_login_failures').fetchone())
            events = {r['result']: r['count'] for r in db.execute('SELECT result,count FROM editor_login_events')}
            self.assertEqual(events, {'invalid': 5, 'blocked': 1})

    def test_redirect_is_checked_before_request(self):
        handler = monitor.FeedRedirectHandler()
        req = urllib.request.Request('https://supplier.example/feed')
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, 'Found', {}, 'http://example.test/data')
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, 'Found', {}, 'https://user:pass@example.test/data')
        result = handler.redirect_request(req, None, 302, 'Found', {}, 'https://other.example/data')
        self.assertEqual(result.full_url, 'https://other.example/data')

    def test_initial_feed_url_is_checked_before_open(self):
        with patch.object(monitor.urllib.request, 'build_opener') as opener:
            with self.assertRaises(ValueError):
                monitor.download('http://example.test/feed')
            opener.assert_not_called()

    def test_feed_download_size_and_timeout_limits(self):
        class FakeResponse:
            url = 'https://other.example/feed'
            def __init__(self, content):
                self.content = content
                self.read_limit = None
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self, size):
                self.read_limit = size
                return self.content[:size]

        with patch.object(monitor, 'LIMIT', 4), patch.object(monitor.urllib.request, 'build_opener') as build:
            good = FakeResponse(b'1234')
            build.return_value.open.return_value = good
            self.assertEqual(monitor.download('https://supplier.example/feed'), b'1234')
            build.return_value.open.assert_called_with('https://supplier.example/feed', timeout=30)
            self.assertEqual(good.read_limit, 5)
            oversized = FakeResponse(b'12345more')
            build.return_value.open.return_value = oversized
            with self.assertRaisesRegex(ValueError, 'Feed too large'):
                monitor.download('https://supplier.example/feed')
            self.assertEqual(oversized.read_limit, 5)
            build.return_value.open.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                monitor.download('https://supplier.example/feed')

    def test_every_redirect_is_checked_in_a_chain(self):
        handler = monitor.FeedRedirectHandler()
        initial = urllib.request.Request('https://supplier.example/feed')
        redirected = handler.redirect_request(initial, None, 302, 'Found', {}, 'https://other.example/feed')
        self.assertEqual(redirected.full_url, 'https://other.example/feed')
        with self.assertRaises(ValueError):
            handler.redirect_request(redirected, None, 302, 'Found', {}, 'http://third.example/feed')

    def test_parts_stock_page_does_not_query_price_history(self):
        with monitor.database() as db:
            db.execute("INSERT INTO inventory_products(name,category) VALUES('Тестовая запчасть','parts')")
        with patch.object(monitor, 'results', side_effect=AssertionError('unexpected price query')):
            page = monitor.page({'stock_view':['parts']})
        self.assertIn('Тестовая запчасть', page)
        self.assertIn('Запас запчастей', page)

    def test_maintenance_and_wal_backup_preserve_essential_data(self):
        now = 1760000000
        old = now - 100 * 86400
        with monitor.database() as db:
            db.execute("INSERT INTO watch VALUES('SKU','Товар',NULL,'buy')")
            db.execute("INSERT INTO settings VALUES('test_setting','value')")
            product = db.execute("INSERT INTO inventory_products(name,category,watch_item) VALUES('Товар','appliances','SKU')").lastrowid
            db.execute("INSERT INTO inventory_links VALUES('ARTICLE',?)", (product,))
            region = db.execute('SELECT id FROM stock_regions LIMIT 1').fetchone()[0]
            db.execute("INSERT INTO inventory_region_norms VALUES(?,?,'region',5)", (product, region))
            db.execute("INSERT INTO snapshots VALUES(1,'digest',?,'')", (now,))
            db.execute("INSERT INTO price_observations VALUES('2025-10-09',1,?)", (now,))
            db.execute("INSERT INTO norm_excel_templates VALUES('old','parts','{}',?)", (old,))
            db.execute("INSERT INTO norm_excel_templates VALUES('new','parts','{}',?)", (now,))
            db.execute("INSERT INTO alert_delivery_log(kind,destination,item,event,happened) VALUES('goal','-1','SKU','sent',?)", (old,))
            db.execute("INSERT INTO alert_delivery_log(kind,destination,item,event,happened) VALUES('goal','-1','SKU','sent',?)", (now,))
            for i, status in enumerate(('sent', 'pending', 'failed', 'uncertain', 'sending')):
                db.execute('''INSERT INTO stock_report_outbox
                    (category,scheduled,chat,message,workbook,status,updated)
                    VALUES('parts',?,'-1','text',?,?,?)''', (i, b'file', status, old))
        monitor.maintain_database(now)
        with monitor.database() as db:
            rows = {r['status']: r['workbook'] for r in db.execute('SELECT status,workbook FROM stock_report_outbox')}
            self.assertIsNone(rows.pop('sent'))
            self.assertTrue(all(v == b'file' for v in rows.values()))
            self.assertEqual([r[0] for r in db.execute('SELECT id FROM norm_excel_templates')], ['new'])
            self.assertEqual(db.execute('SELECT count(*) FROM alert_delivery_log').fetchone()[0], 1)
            # Keep committed data in the WAL while producing the backup, as on
            # a running server; copying only the main file is insufficient.
            db.execute('PRAGMA wal_autocheckpoint=0')
            db.execute("INSERT INTO settings VALUES('wal_setting','committed')")
            db.commit()
            self.assertTrue((Path(self.tmp.name) / 'prices.sqlite3-wal').exists())
            restored_dir = Path(self.tmp.name) / 'restored'
            restored_dir.mkdir()
            target = sqlite3.connect(restored_dir / 'prices.sqlite3')
            try:
                db.backup(target)
                self.assertEqual(target.execute('SELECT name FROM watch WHERE item=?', ('SKU',)).fetchone()[0], 'Товар')
                self.assertEqual(target.execute('SELECT count(*) FROM stock_report_outbox').fetchone()[0], 5)
                self.assertEqual(target.execute("SELECT value FROM settings WHERE key='test_setting'").fetchone()[0], 'value')
                self.assertEqual(target.execute('SELECT article FROM inventory_links').fetchone()[0], 'ARTICLE')
                self.assertEqual(target.execute('SELECT value FROM inventory_region_norms').fetchone()[0], 5)
                self.assertEqual(target.execute('SELECT snapshot FROM price_observations').fetchone()[0], 1)
                self.assertEqual(target.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            finally:
                target.close()
        # Start the application on the restored copy, including migrations,
        # then exercise both its pricing and inventory read paths.
        monitor.DATA = restored_dir
        monitor.initialize()
        with monitor.database() as restored:
            self.assertEqual(restored.execute("SELECT value FROM settings WHERE key='wal_setting'").fetchone()[0], 'committed')
            self.assertEqual([r['item'] for r in monitor.results(restored)], ['SKU'])
            product = monitor.inventory_norms.stock_snapshot(restored, 'appliances')['products'][0]
            self.assertEqual(product['article'], 'ARTICLE')
            self.assertEqual(next(r['norm'] for r in product['regions'] if r['norm'] is not None), 5)
            self.assertEqual(restored.execute('SELECT count(*) FROM stock_report_outbox').fetchone()[0], 5)

    def test_digest_timeout_is_not_resent_without_review(self):
        now = int(time.time())
        with monitor.database() as db:
            db.execute("INSERT OR REPLACE INTO state VALUES('digest',?)", (now - 4*86400,))
            db.execute("INSERT OR REPLACE INTO state VALUES('checked',?)", (now,))
        row = {'item':'SKU', 'name':'Товар', 'buy':100, 'market':None, 'target':None,
               'target_type':'buy', 'buy_supplier':'supplier', 'previous_buy':None, 'low_90':None}
        with patch.dict(monitor.OPTIONS, {'telegram_token':'test', 'telegram_chat':'-1'}, clear=True), \
             patch.object(monitor, 'results', return_value=[row]), \
             patch.object(monitor, 'decision', return_value=('Сигнал', 1)):
            with patch.object(monitor, 'deliver', side_effect=TimeoutError()):
                with self.assertRaises(TimeoutError):
                    monitor.send_due()
            with patch.object(monitor, 'deliver') as send:
                monitor.send_due()
                send.assert_not_called()
                monitor.finish_alerts('digest', 'configured', ['digest'], 'retry')
                monitor.send_due()
                send.assert_called_once()

    def test_goal_changes_and_recovery_notify_each_distinct_topic_once(self):
        now = int(time.time())
        with monitor.database() as db:
            db.execute("INSERT OR REPLACE INTO state VALUES('checked',?)", (now,))
        row = {'item':'SKU', 'name':'Товар', 'buy':9000, 'market':None,
               'target':10000, 'target_type':'buy', 'buy_supplier':'Поставщик',
               'stock_article':'ART', 'stock_deviation':-1, 'note':'Комментарий'}
        options = {'goal_telegram_token':'test', 'goal_telegram_chat':'-1',
                   'goal_telegram_topic_id':2, 'goal_app_url':'https://example.test/',
                   'goal_telegram_destinations':[{'chat':'-1','topic_id':2},
                                                 {'chat':'-1','topic_id':3}]}
        with patch.dict(monitor.OPTIONS, options, clear=True), \
             patch.object(monitor, 'results', return_value=[row]), \
             patch.object(monitor, 'decision', return_value=('Цель достигнута', 1)) as decision, \
             patch.object(monitor, 'send_telegram') as send:
            monitor.send_goal_alerts()
            self.assertEqual([call.args[3] for call in send.call_args_list], [2, 3])
            self.assertTrue(all('Комментарий' in call.args[2] for call in send.call_args_list))
            monitor.send_goal_alerts()
            self.assertEqual(send.call_count, 2)
            row['target'] = 11000
            monitor.send_goal_alerts()
            self.assertEqual(send.call_count, 4)
            decision.return_value = ('', 0)
            monitor.send_goal_alerts()
            self.assertEqual(send.call_count, 4)
            decision.return_value = ('Цель достигнута', 1)
            monitor.send_goal_alerts()
            self.assertEqual(send.call_count, 6)

    def test_future_feed_timestamp_does_not_clear_alert_or_advance_digest(self):
        now = int(time.time())
        old_digest = now - 4 * 86400
        with monitor.database() as db:
            db.execute("INSERT OR REPLACE INTO state VALUES('digest',?)", (old_digest,))
            db.execute("INSERT OR REPLACE INTO state VALUES('checked',?)", (now + 3600,))
            db.execute("INSERT INTO stock_goal_alerts VALUES('-1','SKU','buy',100)")
        row = {'item':'SKU', 'name':'Товар', 'buy':100, 'market':None, 'target':100,
               'target_type':'buy', 'buy_supplier':'supplier', 'stock_article':'ART',
               'stock_deviation':-1, 'note':''}
        opts = {'telegram_token':'test', 'telegram_chat':'-1', 'goal_telegram_token':'test',
                'goal_telegram_chat':'-1', 'goal_app_url':'https://example.test/'}
        with patch.dict(monitor.OPTIONS, opts, clear=True), \
             patch.object(monitor, 'results', return_value=[row]), \
             patch.object(monitor, 'decision', return_value=('Цель', 0)), \
             patch.object(monitor, 'deliver') as deliver, \
             patch.object(monitor, 'send_telegram') as send:
            monitor.send_goal_alerts()
            monitor.send_due()
            deliver.assert_not_called()
            send.assert_not_called()
            with monitor.database() as db:
                self.assertEqual(monitor.state(db, 'digest'), old_digest)
                self.assertEqual(db.execute('SELECT count(*) FROM stock_goal_alerts').fetchone()[0], 1)
                db.execute("UPDATE state SET value=? WHERE key='checked'", (now,))
            with patch.object(monitor, 'decision', return_value=('Цель', 1)):
                monitor.send_goal_alerts()
            send.assert_not_called()

    def test_clock_rollback_triggers_a_fresh_source_check_without_future_freeze(self):
        self.assertTrue(monitor.poll_due([1001, 999], 1000, 60))
        self.assertTrue(monitor.poll_due([0], 1000, 60))
        self.assertFalse(monitor.poll_due([999], 1000, 60))
        self.assertFalse(monitor.poll_due([], 1000, 60))
        self.assertTrue(monitor.elapsed_or_clock_reset(1000, 1001, 300))
        self.assertFalse(monitor.timestamp_fresh(1001, 1000, 60))
        self.assertTrue(monitor.timestamp_fresh(1000, 1000, 60))

    def test_notification_settings_are_independent_and_conflict_checked(self):
        monitor.OPTIONS['stock_alerts_enabled'] = True
        revision = monitor.rows_revision([{'goal':1, 'stock':1}], ('goal', 'stock'))
        fields = {'token':monitor.TOKEN, 'action':'notification_types_save', 'revision':revision, 'goal':'1'}
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/'
                with urllib.request.urlopen(url, data=urllib.parse.urlencode(fields).encode(), timeout=5) as response:
                    self.assertEqual(response.status, 200)
                self.assertTrue(monitor.notification_enabled('goal_alerts_enabled'))
                self.assertFalse(monitor.notification_enabled('stock_alerts_enabled'))
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(url, data=urllib.parse.urlencode(fields).encode(), timeout=5)
                self.assertIn('изменились в другом окне', error.exception.read().decode())
            finally:
                server.shutdown()
                thread.join()

    def test_editor_sees_report_schedules_without_admin_secrets(self):
        page = monitor.page({'settings': ['1']}, editor=True)
        self.assertIn('Рассылка рекомендаций', page)
        self.assertIn('name="action" value="stock_reports_save_all"', page)
        self.assertIn('name="day_appliances"', page)
        self.assertIn('name="day_parts"', page)
        self.assertNotIn('Попытки внешнего входа', page)

    def test_old_alert_review_cannot_resolve_a_new_attempt(self):
        monitor.reserve_alerts('goal', '-1', [('SKU', 'buy', 123)])
        monitor.finish_alerts('goal', '-1', ['SKU'], 'uncertain')
        with monitor.database() as db:
            old_id = db.execute('SELECT attempt_id FROM alert_delivery_attempts').fetchone()[0]
        self.assertEqual(monitor.finish_alerts('goal', '-1', ['SKU'], 'retry',
                                             expected_attempt=old_id, required_status='uncertain'), 1)
        monitor.reserve_alerts('goal', '-1', [('SKU', 'buy', 456)])
        monitor.finish_alerts('goal', '-1', ['SKU'], 'uncertain')
        with monitor.database() as db:
            new_id = db.execute('SELECT attempt_id FROM alert_delivery_attempts').fetchone()[0]
        self.assertNotEqual(old_id, new_id)
        self.assertEqual(monitor.finish_alerts('goal', '-1', ['SKU'], 'sent',
                                             expected_attempt=old_id, required_status='uncertain'), 0)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT target FROM alert_delivery_attempts').fetchone()[0], 456)
            self.assertEqual(db.execute('SELECT count(*) FROM stock_goal_alerts').fetchone()[0], 0)
        self.assertEqual(monitor.finish_alerts('goal', '-1', ['SKU'], 'sent',
                                             expected_attempt=new_id, required_status='uncertain'), 1)
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT target FROM stock_goal_alerts').fetchone()[0], 456)
            self.assertEqual([r[0] for r in db.execute('SELECT event FROM alert_delivery_log ORDER BY id')],
                             ['uncertain', 'review_retry', 'uncertain', 'review_sent'])

    def test_upgrade_gives_existing_unresolved_alert_an_identifier(self):
        with monitor.database() as db:
            db.execute('DROP TABLE alert_delivery_attempts')
            db.execute('''CREATE TABLE alert_delivery_attempts (
                kind TEXT NOT NULL,destination TEXT NOT NULL,item TEXT NOT NULL,status TEXT NOT NULL,
                target_type TEXT NOT NULL DEFAULT '',target INTEGER,updated INTEGER NOT NULL,
                PRIMARY KEY(kind,destination,item))''')
            db.execute("INSERT INTO alert_delivery_attempts VALUES('goal','-1','SKU','sending','buy',123,1)")
        monitor.initialize()
        with monitor.database() as db:
            row = db.execute('SELECT status,attempt_id,target FROM alert_delivery_attempts').fetchone()
            self.assertEqual((row['status'], row['target']), ('uncertain',123))
            self.assertEqual(len(row['attempt_id']), 32)
            self.assertEqual(db.execute('SELECT event FROM alert_delivery_log').fetchone()[0], 'uncertain')

    def test_alert_review_form_rejects_stale_identifier(self):
        monitor.reserve_alerts('goal', '-1', [('SKU', 'buy', 123)])
        monitor.finish_alerts('goal', '-1', ['SKU'], 'uncertain')
        with monitor.database() as db:
            old_id = db.execute('SELECT attempt_id FROM alert_delivery_attempts').fetchone()[0]
        self.assertIn(f'name="attempt_id" value="{old_id}"', monitor.page({'settings':['1']}))
        monitor.finish_alerts('goal', '-1', ['SKU'], 'retry', expected_attempt=old_id, required_status='uncertain')
        monitor.reserve_alerts('goal', '-1', [('SKU', 'buy', 456)])
        monitor.finish_alerts('goal', '-1', ['SKU'], 'uncertain')
        data = {'token':monitor.TOKEN, 'action':'alert_resolve', 'kind':'goal', 'destination':'-1',
                'item':'SKU', 'outcome':'sent', 'attempt_id':old_id}
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/'
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(url, data=urllib.parse.urlencode(data).encode(), timeout=5)
                self.assertIn('уже обработано', error.exception.read().decode())
            finally:
                server.shutdown()
                thread.join()
        with monitor.database() as db:
            self.assertEqual(db.execute('SELECT target FROM alert_delivery_attempts').fetchone()[0], 456)

    def test_mail_review_setting_is_opt_in_and_conflict_checked(self):
        self.assertFalse(monitor.stock_mail_review_only())
        revision = monitor.rows_revision([{'review':0}], ('review',))
        data = {'token':monitor.TOKEN, 'action':'stock_mail_review_save', 'revision':revision, 'review':'1'}
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/'
                with urllib.request.urlopen(url, data=urllib.parse.urlencode(data).encode(), timeout=5) as response:
                    self.assertEqual(response.status, 200)
                self.assertTrue(monitor.stock_mail_review_only())
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(url, data=urllib.parse.urlencode(data).encode(), timeout=5)
                self.assertIn('изменился в другом окне', error.exception.read().decode())
            finally:
                server.shutdown()
                thread.join()
        with monitor.database() as db:
            self.assertEqual(db.execute("SELECT value FROM settings WHERE key='stock_mail_review_only'").fetchone()[0], '1')
            saved = dict(db.execute('SELECT key,value FROM settings'))
        monitor.OPTIONS.clear()
        monitor.OPTIONS.update(saved)
        self.assertTrue(monitor.stock_mail_review_only())


if __name__ == '__main__':
    unittest.main()
