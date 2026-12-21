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
            target = sqlite3.connect(Path(self.tmp.name) / 'restore-test.sqlite3')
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

    def test_notification_settings_are_independent_and_conflict_checked(self):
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


if __name__ == '__main__':
    unittest.main()
