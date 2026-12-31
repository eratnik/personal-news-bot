import json
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import certificates
import inventory
import monitor


class CertificateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data, self.old_options = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = Path(self.tmp.name), {}
        monitor.initialize()
        self.path = Path(self.tmp.name) / 'certs.json'
        self.record = dict(url='https://registry.example/doc/1', model='B3RFNK*', brand='BEKO',
                           manufacturer='Factory', serial='', evidence='B3RFNK*', number='CERT-1',
                           type='series', valid_to='2035-01-01', status='active', patterns=['B3RFNK*'])
        self.path.write_text(json.dumps({'schema': 1, 'generated_at': datetime.now(timezone.utc).isoformat(),
                                         'items': [self.record]}), encoding='utf-8')
        self.snapshot, readable = certificates.read_snapshot(self.path)
        self.assertTrue(certificates.is_current(self.snapshot, readable))

    def tearDown(self):
        monitor.DATA, monitor.OPTIONS = self.old_data, self.old_options
        self.tmp.cleanup()

    def test_wildcard_requires_whole_model_and_one_character(self):
        self.assertEqual(len(certificates.candidates(self.snapshot, 'BEKO B3RFNK292G')), 1)
        self.assertFalse(certificates.candidates(self.snapshot, 'BEKO B3RFNK'))
        self.assertFalse(certificates.candidates(self.snapshot, 'BEKO X-B3RFNK292G'))
        pattern = certificates.model_pattern('ABC?123')
        self.assertTrue(certificates.pattern_matches(pattern, 'abcx123'))
        self.assertFalse(certificates.pattern_matches(pattern, 'abcxy123'))
        self.assertEqual(certificates.status({'status':'active', 'valid_to':'2020-01-01'}), 'inactive')
        self.assertEqual(certificates.status({'status':'active', 'preliminary':True}), 'unknown')

    def test_confirmation_only_for_matching_appliances_and_history_survives_merge(self):
        monitor.Handler.change(object(), {'item': '123', 'name': 'BEKO B3RFNK292G'}, 'add')
        with monitor.database() as db:
            old = db.execute("SELECT id FROM inventory_products WHERE watch_item='123'").fetchone()[0]
            local = inventory.add_product(db, 'BEKO B3RFNK292G', 'appliances', article='B3RFNK292G')
            parts = inventory.add_product(db, 'BEKO B3RFNK292G', 'parts')
            with self.assertRaises(monitor.FormError):
                monitor.change_certificate(db, str(parts), self.record['url'], 'certificate_confirm', 'User', self.snapshot, True)
            with self.assertRaises(monitor.FormError):
                monitor.change_certificate(db, str(local), self.record['url'], 'certificate_confirm', 'User', self.snapshot, False)
            monitor.change_certificate(db, str(old), self.record['url'], 'certificate_confirm', 'User', self.snapshot, True)
            revision = monitor.watch_attachment_revision(db, local, '123')
            monitor.attach_product_watch(db, str(local), '123', revision, 'User')
            self.assertEqual(db.execute('SELECT url FROM inventory_certificates WHERE product_id=?', (local,)).fetchone()[0], self.record['url'])
            self.assertTrue(db.execute("SELECT 1 FROM watch_changes WHERE item=? AND field='Сертификат'", ('inventory:' + str(local),)).fetchone())
        with patch.object(certificates, 'read_snapshot', return_value=(self.snapshot, True)):
            card = monitor.page({'item':['123']})
            dashboard = monitor.page({})
            self.assertIn('CERT-1', card)
            self.assertIn('Действует', card)
            self.assertIn('Есть подтверждённый действующий документ', dashboard)

    def test_bad_snapshot_preserves_cached_data_but_marks_unavailable(self):
        self.path.write_text('{broken', encoding='utf-8')
        snapshot, readable = certificates.read_snapshot(self.path)
        self.assertFalse(readable)
        self.assertEqual(snapshot['documents'][self.record['url']]['number'], 'CERT-1')
        self.assertFalse(certificates.is_current(snapshot, readable))
        self.assertFalse(certificates.is_current({'generated_at': (datetime.now(timezone.utc)-timedelta(days=9)).isoformat()}, True))

    def test_confirmed_appliance_cannot_be_moved_to_parts(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'BEKO B3RFNK292G', 'appliances', article='B3RFNK292G')
            monitor.change_certificate(db, str(product), self.record['url'], 'certificate_confirm', 'User', self.snapshot, True)
            with self.assertRaisesRegex(inventory.InventoryError, 'сертификаты'):
                inventory.update_product(db, product, 'BEKO B3RFNK292G', 'parts')
            self.assertEqual(db.execute('SELECT category FROM inventory_products WHERE id=?', (product,)).fetchone()[0], 'appliances')

    def test_confirmation_from_card_via_http(self):
        with monitor.database() as db:
            product = inventory.add_product(db, 'BEKO B3RFNK292G', 'appliances', article='B3RFNK292G')
        with patch.object(certificates, 'read_snapshot', return_value=(self.snapshot, True)), \
             ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                payload = urllib.parse.urlencode({'token':monitor.TOKEN, 'action':'certificate_confirm',
                    'product_id':product, 'url':self.record['url']}).encode()
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/', payload) as response:
                    card = response.read().decode()
                self.assertIn('CERT-1', card)
                self.assertIn('Снять подтверждение', card)
            finally:
                server.shutdown()
                thread.join()
