import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import certificates_v2 as v2
import inventory
import monitor
from test_certificates_v2 import fixture, publish


class CertificateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_data, self.old_options = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = self.root, {}
        monitor.initialize()
        header, self.doc = fixture()
        stamp = datetime.now(timezone.utc).isoformat()
        header['generated_at'] = stamp
        self.doc['status']['observed_at'] = stamp
        self.doc['status']['end_date'] = dict(state='known', value='2035-01-01', source='detail',
                                             observed_at=stamp, raw_value='2035-01-01', reasons=[])
        self.doc['record']['detail_checked_at'] = stamp
        self.doc['record']['listing_seen_at'] = stamp
        publish(self.root, header, [self.doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        self.root_patch = patch.object(v2, 'ROOT', self.root)
        self.root_patch.start()

    def tearDown(self):
        self.root_patch.stop()
        monitor.DATA, monitor.OPTIONS = self.old_data, self.old_options
        self.tmp.cleanup()

    def test_confirm_appliance_and_preserve_across_merge(self):
        monitor.Handler.change(object(), {'item':'123', 'name':'Модель AB-1234'}, 'add')
        with monitor.database() as db:
            old = db.execute("SELECT id FROM inventory_products WHERE watch_item='123'").fetchone()[0]
            local = inventory.add_product(db, 'Модель AB-1234', 'appliances', article='AB-1234')
            parts = inventory.add_product(db, 'Модель AB-1234', 'parts')
            snapshot, current = v2.load_view(db, self.root)
            with self.assertRaises(monitor.FormError):
                monitor.change_certificate(db, str(parts), self.doc['url'], 'certificate_confirm', 'User', snapshot, current)
            with self.assertRaises(monitor.FormError):
                monitor.change_certificate(db, str(old), self.doc['url'], 'certificate_confirm', 'User', {'integrity_ok':False}, False)
            monitor.change_certificate(db, str(old), self.doc['url'], 'certificate_confirm', 'User', snapshot, current)
            with self.assertRaisesRegex(monitor.FormError, 'уже есть'):
                monitor.change_certificate(db, str(old), self.doc['url'], 'certificate_confirm', 'User', snapshot, current)
            revision = monitor.watch_attachment_revision(db, local, '123')
            monitor.attach_product_watch(db, str(local), '123', revision, 'User')
            row = db.execute('SELECT * FROM inventory_certificates WHERE product_id=?', (local,)).fetchone()
            self.assertEqual(row['document_id'], 'nsps:certifs:123')
            self.assertEqual(row['actor'], 'User')
        card = monitor.page({'item':['123']})
        self.assertIn('CERT-123', card)
        self.assertIn('не доказывает отсутствие документа', card)
        self.assertIn('Есть подтверждённый действующий документ', monitor.page({}))

    def test_confirmed_appliance_cannot_be_moved_to_parts(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'AB-1234', 'appliances', article='AB-1234')
            snapshot, current = v2.load_view(db, self.root)
            monitor.change_certificate(db, str(product), self.doc['url'], 'certificate_confirm', 'User', snapshot, current)
            with self.assertRaisesRegex(inventory.InventoryError, 'сертификаты'):
                inventory.update_product(db, product, 'AB-1234', 'parts')

    def test_confirmation_from_card_via_http(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'AB-1234', 'appliances', article='AB-1234')
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                payload = urllib.parse.urlencode({'token':monitor.TOKEN, 'action':'certificate_confirm',
                    'product_id':product, 'url':self.doc['url']}).encode()
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/', payload) as response:
                    card = response.read().decode()
                self.assertIn('CERT-123', card)
                self.assertIn('Снять подтверждение', card)
            finally:
                server.shutdown()
                thread.join()
