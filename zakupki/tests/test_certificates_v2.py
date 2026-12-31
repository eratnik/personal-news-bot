import gzip
import hashlib
import json
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import certificates_v2 as v2
import inventory
import monitor


def fixture(url='https://tsouz.belgiss.by/#!/nsps/certifs/123/view', alias=None):
    stamp = '2026-12-31T12:00:00Z'
    header = dict(record_type='header', schema_version=2, snapshot_id=str(uuid.uuid4()),
        generated_at=stamp, producer_version='0.5.3', scope=dict(source='nsps', terms=['холодиль'], revision=1),
        collection=dict(state='unknown', reasons=['unknown'], last_successful_request_at=None, pending_details=0, failed_details=0),
        scan=dict(state='unknown', reasons=['no_completed_scan'], last_complete_at=None, last_complete_id=None),
        models=dict(state='partial', reasons=['heuristic_extraction']))
    doc = dict(record_type='document', document_id='nsps:certifs:123', source_id='123', url=url,
        legacy_urls=[alias] if alias else [], number='CERT-123', document_type=dict(code=None, label=None),
        status=dict(value='active', source='detail', source_code='01', source_text='действует', observed_at=stamp, reasons=[]),
        dates=dict(registered=None, valid_from=None, valid_until='2035-01-01'),
        record=dict(detail_state='full', incomplete=None, reasons=['unknown'], detail_checked_at=stamp, listing_seen_at=stamp, update_pending=False),
        presence=dict(state='unknown', scan_id=None, evaluated_at=None),
        object=dict(kind=[], names=[], identifiers=['AB-12*'], additional_information=[], brands=[], manufacturers=[]),
        model_recognition=dict(state='partial', reasons=['heuristic_extraction'], mentions=[
            dict(raw='AB-12*', kind='asterisk_pattern', source_field='object.identifiers', source_text='модель AB-12*',
                 association=dict(state='unknown', brand=None, manufacturer=None, basis=None))]))
    return header, doc


def publish(root, header, docs):
    encode = lambda obj: (json.dumps(obj, ensure_ascii=False, separators=(',', ':'))+'\n').encode('utf-8')
    lines = encode(header) + b''.join(encode(d) for d in docs)
    digest = hashlib.sha256(lines).hexdigest()
    footer = dict(record_type='footer', document_count=len(docs), content_sha256=digest)
    (root/'snapshot-v2.jsonl.gz').write_bytes(gzip.compress(lines + encode(footer)))
    status = dict(schema_version=1, updated_at=header['generated_at'],
        last_attempt=dict(id=str(uuid.uuid4()), state='succeeded', started_at=header['generated_at'],
                          finished_at=header['generated_at'], reason_codes=[], candidate_snapshot_id=header['snapshot_id']),
        last_success=dict(snapshot_id=header['snapshot_id'], published_at=None, document_count=len(docs), content_sha256=digest))
    (root/'export-status-v2.json').write_text(json.dumps(status), encoding='utf-8')
    return status


class CertificatesV2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_data, self.old_options = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = self.root, {}
        monitor.initialize()

    def tearDown(self):
        monitor.DATA, monitor.OPTIONS = self.old_data, self.old_options
        self.tmp.cleanup()

    def test_end_date_status_and_minsk_midnight(self):
        header, doc = fixture()
        stamp = '2027-01-03T18:00:00Z'
        doc['status']['observed_at'] = stamp
        doc['record']['detail_checked_at'] = stamp
        doc['record']['listing_seen_at'] = stamp
        doc['status']['end_date'] = dict(state='known', value='2027-01-03', source='detail',
                                         observed_at=stamp, raw_value='2027-01-03', reasons=[])
        rec = v2.project(doc)
        before = datetime.fromisoformat('2027-01-03T23:59:59+03:00')
        after = datetime.fromisoformat('2027-01-04T00:00:00+03:00')
        self.assertEqual(v2.status_info(rec, now=before)[0], 'active')
        self.assertEqual(v2.status_info(rec, now=after)[0], 'unknown')
        del doc['status']['end_date']
        self.assertEqual(v2.status_info(v2.project(doc), now=before)[0], 'unknown')
        doc['status']['end_date'] = dict(state='known', value='2027-01-03', source='unknown',
                                         observed_at=stamp, raw_value='2027-01-03', reasons=[])
        self.assertEqual(v2.status_info(v2.project(doc), now=before)[0], 'unknown')
        doc['status']['value'] = 'inactive'
        self.assertEqual(v2.status_info(v2.project(doc), now=before)[0], 'inactive')

    def test_unknown_dates_conflicts_and_stale_list_never_confirm_active(self):
        header, doc = fixture()
        stamp = '2027-01-03T18:00:00Z'
        now = datetime.fromisoformat('2027-01-03T23:59:59+03:00')
        doc['status']['observed_at'] = stamp
        doc['record'].update(detail_checked_at=stamp, listing_seen_at=stamp)
        end = dict(state='known', value='2028-01-01', source='detail', observed_at=stamp,
                   raw_value='2028-01-01', reasons=[])
        doc['status']['end_date'] = end
        self.assertEqual(v2.status_info(v2.project(doc), now=now)[0], 'active')
        for field, value in [('state', 'unknown'), ('state', 'absent'), ('state', 'future_state'),
                             ('source', 'unknown'), ('observed_at', None), ('reasons', ['conflicting_sources'])]:
            previous = end[field]
            end[field] = value
            self.assertEqual(v2.status_info(v2.project(doc), now=now)[0], 'unknown', field)
            end[field] = previous
        doc['record']['listing_seen_at'] = '2026-12-01T00:00:00Z'
        self.assertEqual(v2.status_info(v2.project(doc), now=now)[0], 'unknown')
        doc['record']['listing_seen_at'] = stamp
        doc['dates']['valid_until'] = None
        self.assertEqual(v2.status_info(v2.project(doc), now=now)[0], 'unknown')

    def test_new_end_date_validation_and_same_snapshot_preserves_links(self):
        header, doc = fixture()
        doc['status']['end_date'] = dict(state='known', value='2030-01-01', source='detail',
                                         observed_at=header['generated_at'], raw_value='2030-01-01', reasons=[])
        publish(self.root, header, [doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            product = inventory.add_product(db, 'AB-1234', 'appliances')
            db.execute('INSERT INTO inventory_certificates(product_id,url,number,confirmed,actor) VALUES(?,?,?,?,?)',
                       (product, doc['url'], 'CERT-123', 123, 'User'))
            db.execute("INSERT INTO watch_changes(item,changed,actor,field,old_value,new_value) VALUES(?,123,'User','Сертификат','','CERT-123')", ('inventory:'+str(product),))
            before = tuple(db.execute('SELECT * FROM inventory_certificates').fetchone())
            history = [tuple(row) for row in db.execute('SELECT * FROM watch_changes')]
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            self.assertEqual(tuple(db.execute('SELECT * FROM inventory_certificates').fetchone()), before)
            self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM watch_changes')], history)
        for state, value in [('known', None), ('unknown', '2030-01-01'), ('new_state', 'bad-date')]:
            new_header, new_doc = fixture()
            new_doc['status']['end_date'] = dict(state=state, value=value, source='detail',
                                                observed_at=header['generated_at'], raw_value=None, reasons=[])
            publish(self.root, new_header, [new_doc])
            with self.assertRaises(v2.ImportErrorV2):
                v2.import_snapshot(self.root/'prices.sqlite3', self.root)
            with monitor.database() as db:
                self.assertEqual(tuple(db.execute('SELECT * FROM inventory_certificates').fetchone()), before)
                self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM watch_changes')], history)
                self.assertEqual(json.loads(db.execute("SELECT value FROM cert_v2_meta WHERE key='header'").fetchone()[0])['snapshot_id'], header['snapshot_id'])

    def test_old_index_requires_revalidation_and_missing_pair_preserves_confirmation(self):
        header, doc = fixture()
        publish(self.root, header, [doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            product = inventory.add_product(db, 'AB-1234', 'appliances')
            db.execute('INSERT INTO inventory_certificates(product_id,url,number,confirmed,actor,document_id,migration_state) VALUES(?,?,?,?,?,?,?)',
                       (product, doc['url'], 'CERT-123', 123, 'User', doc['document_id'], 'linked'))
            db.execute("DELETE FROM cert_v2_meta WHERE key='validation_version'")
            before = tuple(db.execute('SELECT * FROM inventory_certificates').fetchone())
            view, current = v2.load_view(db, self.root)
            self.assertFalse(current)
            self.assertFalse(view['integrity_ok'])
        (self.root/'snapshot-v2.jsonl.gz').unlink()
        with self.assertRaises(OSError):
            v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            self.assertEqual(tuple(db.execute('SELECT * FROM inventory_certificates').fetchone()), before)
        publish(self.root, header, [doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            self.assertEqual(tuple(db.execute('SELECT * FROM inventory_certificates').fetchone()), before)
            self.assertEqual(json.loads(db.execute("SELECT value FROM cert_v2_meta WHERE key='validation_version'").fetchone()[0]), v2.INDEX_VALIDATION_VERSION)

    def test_worker_recovers_deleted_index_without_changing_confirmation(self):
        header, doc = fixture()
        publish(self.root, header, [doc])
        with monitor.database() as db:
            product = inventory.add_product(db, 'AB-1234', 'appliances')
            db.execute('INSERT INTO inventory_certificates(product_id,url,number,confirmed,actor,document_id,migration_state) VALUES(?,?,?,?,?,?,?)',
                       (product, doc['url'], 'CERT-123', 123, 'User', doc['document_id'], 'linked'))
            before = tuple(db.execute('SELECT * FROM inventory_certificates').fetchone())
        calls = []
        def sleep(_):
            calls.append(1)
            if len(calls) == 1:
                with monitor.database() as db:
                    v2._index_path(db).unlink()
            else:
                raise StopIteration()
        with patch.object(v2, 'ROOT', self.root), patch.object(v2, 'import_snapshot', wraps=v2.import_snapshot) as importer, \
             patch.object(monitor.time, 'sleep', side_effect=sleep):
            with self.assertRaises(StopIteration):
                monitor.certificate_import_worker()
            self.assertEqual(importer.call_count, 2)
        with monitor.database() as db, closing(v2._open_index(db)) as index:
            self.assertEqual(tuple(db.execute('SELECT * FROM inventory_certificates').fetchone()), before)
            self.assertEqual(index.execute('SELECT count(*) FROM documents').fetchone()[0], 1)

    def test_import_migrates_exact_legacy_url_and_preserves_audit(self):
        old = 'https://example.test/old'
        with monitor.database() as db:
            product = inventory.add_product(db, 'AB-1234', 'appliances')
            db.execute('INSERT INTO inventory_certificates(product_id,url,number,confirmed,actor) VALUES(?,?,?,?,?)', (product, old, 'CERT-123', 123, 'User'))
            db.execute("INSERT INTO watch_changes(item,changed,actor,field,old_value,new_value) VALUES(?,123,'User','Сертификат','','CERT-123')", ('inventory:'+str(product),))
        header, doc = fixture(alias=old)
        publish(self.root, header, [doc])
        self.assertEqual(v2.import_snapshot(self.root/'prices.sqlite3', self.root), header['snapshot_id'])
        with monitor.database() as db:
            row = db.execute('SELECT * FROM inventory_certificates').fetchone()
            self.assertEqual((row['url'],row['document_id'],row['migration_state'],row['confirmed'],row['actor']),
                             (old,'nsps:certifs:123','linked',123,'User'))
            self.assertEqual(db.execute('SELECT count(*) FROM watch_changes').fetchone()[0], 1)
            with closing(v2._open_index(db)) as index:
                self.assertEqual(index.execute('SELECT count(*) FROM documents').fetchone()[0], 1)
        monitor.initialize()
        with monitor.database() as db:
            self.assertEqual(v2.candidates(db, 'AB 1234')[0][0]['document_id'], 'nsps:certifs:123')

    def test_bad_file_or_state_never_replaces_previous_index(self):
        header, doc = fixture()
        publish(self.root, header, [doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        bad_header, bad_doc = fixture()
        publish(self.root, bad_header, [bad_doc])
        with (self.root/'snapshot-v2.jsonl.gz').open('ab') as stream:
            stream.write(gzip.compress(b'extra'))
        with self.assertRaises(v2.ImportErrorV2):
            v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            self.assertEqual(json.loads(db.execute("SELECT value FROM cert_v2_meta WHERE key='header'").fetchone()[0])['snapshot_id'], header['snapshot_id'])

    def test_alias_collision_keeps_original_unmatched_for_review(self):
        old = 'https://example.test/old'
        with monitor.database() as db:
            product = inventory.add_product(db, 'AB-1234', 'appliances')
            db.execute('INSERT INTO inventory_certificates(product_id,url,number,confirmed,actor) VALUES(?,?,?,?,?)', (product, old, '', 123, 'User'))
        header, a = fixture(alias=old)
        _, b = fixture(url='https://example.test/new', alias=old)
        b['document_id'], b['source_id'] = 'nsps:certifs:456', '456'
        publish(self.root, header, [a,b])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            row = db.execute('SELECT * FROM inventory_certificates').fetchone()
            self.assertEqual((row['url'],row['document_id'],row['migration_state']), (old,None,'ambiguous'))
            monitor.resolve_certificate(db, str(product), old, a['document_id'], 'Editor', {'integrity_ok':True}, True)
            row = db.execute('SELECT * FROM inventory_certificates').fetchone()
            self.assertEqual((row['document_id'],row['confirmed'],row['actor']), (a['document_id'],123,'User'))
            self.assertTrue(db.execute("SELECT 1 FROM watch_changes WHERE field='Сопоставление сертификата'").fetchone())

    def test_normalization_and_masks(self):
        self.assertEqual(v2.normalize('МХ‑2822/80'), 'мх282280')
        self.assertTrue(v2.pattern_matches('AB-12*', 'ab12'))
        self.assertTrue(v2.pattern_matches('AB-12*', 'ab1234'))
        self.assertFalse(v2.pattern_matches('AB-12*', 'xab1234'))
        self.assertEqual(v2.normalize('AB?12'), 'ab?12')
        self.assertTrue(v2.pattern_matches('AB**12*', 'ab12'))
        self.assertFalse(v2.pattern_matches('AB*12*Z', 'ab12'))
        for value in ('*', '**', '- * /'):
            self.assertFalse(v2.pattern_matches(value, 'мх282280'))
        self.assertTrue(v2.pattern_matches('МХ-2822*', 'мх282280'))

    def test_reused_snapshot_id_rejected_without_overwriting_index(self):
        header, doc = fixture()
        publish(self.root, header, [doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        doc['number'] = 'MODIFIED'
        publish(self.root, header, [doc])
        with self.assertRaisesRegex(v2.ImportErrorV2, 'повторён'):
            v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db, closing(v2._open_index(db)) as index:
            self.assertEqual(json.loads(index.execute('SELECT data FROM documents').fetchone()[0])['number'], 'CERT-123')

    def test_mismatch_and_changed_state_keep_last_index(self):
        header, doc = fixture()
        publish(self.root, header, [doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        new_header, new_doc = fixture()
        state = publish(self.root, new_header, [new_doc])
        state['last_success']['document_count'] = 999
        (self.root/'export-status-v2.json').write_text(json.dumps(state), encoding='utf-8')
        with self.assertRaises(v2.ImportErrorV2):
            v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        publish(self.root, new_header, [new_doc])
        original = v2._read_status
        calls = []
        def changed(path):
            raw, value = original(path)
            calls.append(1)
            return (raw if len(calls) == 1 else raw + b' ', value)
        with patch.object(v2, '_read_status', side_effect=changed):
            with self.assertRaisesRegex(v2.ImportErrorV2, 'обновилось'):
                v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            self.assertEqual(json.loads(db.execute("SELECT value FROM cert_v2_meta WHERE key='header'").fetchone()[0])['snapshot_id'], header['snapshot_id'])

    def test_migration_failure_rolls_back_index_and_link(self):
        header, doc = fixture()
        publish(self.root, header, [doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            product = inventory.add_product(db, 'AB-1234', 'appliances')
            db.execute('INSERT INTO inventory_certificates(product_id,url,number,confirmed,actor) VALUES(?,?,?,?,?)', (product, 'https://example.test/old', 'OLD', 123, 'User'))
            db.execute("CREATE TRIGGER test_fail_migration BEFORE UPDATE ON inventory_certificates BEGIN SELECT RAISE(ABORT,'test failure'); END")
        new_header, new_doc = fixture(alias='https://example.test/old')
        publish(self.root, new_header, [new_doc])
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            self.assertEqual(json.loads(db.execute("SELECT value FROM cert_v2_meta WHERE key='header'").fetchone()[0])['snapshot_id'], header['snapshot_id'])
            self.assertIsNone(db.execute('SELECT document_id FROM inventory_certificates').fetchone()[0])

    def test_failed_attempt_does_not_invalidate_matching_success(self):
        header, doc = fixture()
        state = publish(self.root, header, [doc])
        state['last_attempt']['state'] = 'failed'
        state['last_attempt']['reason_codes'] = ['disk_full']
        (self.root/'export-status-v2.json').write_text(json.dumps(state), encoding='utf-8')
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            snapshot, _ = v2.load_view(db, self.root, {'cert_snapshot_stale_hours':8760})
            self.assertTrue(any('disk_full' in msg for msg in snapshot['notices']))

    def test_unknown_reason_is_visible_and_not_treated_as_full(self):
        header, doc = fixture()
        header['collection']['state'] = 'future_state'
        header['collection']['reasons'] = ['future_reason']
        header['models']['state'] = 'complete'
        header['models']['reasons'] = ['future_model_reason']
        publish(self.root, header, [doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            snapshot, _ = v2.load_view(db, self.root, {'cert_snapshot_stale_hours':8760})
            joined = ' '.join(snapshot['notices'])
            self.assertIn('future_state', joined)
            self.assertIn('future_reason', joined)
            self.assertIn('future_model_reason', joined)
            self.assertIn('не доказывает отсутствие', joined)

    def test_unknown_mask_is_retained_without_automatic_interpretation(self):
        header, doc = fixture()
        mention = doc['model_recognition']['mentions'][0]
        mention['raw'], mention['kind'] = 'AB?12', 'other_or_unclear'
        publish(self.root, header, [doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            self.assertEqual(v2.candidates(db, 'ABX12'), [])
            count, rows = v2.unclear_mentions(db)
            self.assertEqual((count, rows[0][0]), (1, 'AB?12'))

    def test_bare_star_is_not_a_candidate_even_in_a_preexisting_index(self):
        header, doc = fixture()
        mention = doc['model_recognition']['mentions'][0]
        mention['raw'] = '*'
        publish(self.root, header, [doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            product = inventory.add_product(db, 'ATLANT МХ-2822-80', 'appliances')
            db.execute('INSERT INTO inventory_certificates(product_id,url,number,confirmed,actor,document_id,migration_state) VALUES(?,?,?,?,?,?,?)',
                       (product, doc['url'], 'CERT-123', 123, 'User', doc['document_id'], 'linked'))
            path = v2._index_path(db)
        import sqlite3
        with closing(sqlite3.connect(path)) as index:
            index.execute("UPDATE mentions SET kind='pattern',token='' WHERE raw='*'")
            index.commit()
        with monitor.database() as db:
            self.assertEqual(v2.candidates(db, 'ATLANT МХ-2822-80'), [])
            self.assertEqual(db.execute('SELECT confirmed,actor,document_id FROM inventory_certificates').fetchone()[:],
                             (123, 'User', doc['document_id']))
            with closing(v2._open_index(db)) as index:
                original = json.loads(index.execute('SELECT data FROM documents').fetchone()[0])
                self.assertEqual(original['model_recognition']['mentions'][0]['raw'], '*')

    def test_explicit_document_lookup_can_resolve_unmatched_without_losing_confirmation(self):
        old = 'https://example.test/no-longer-present'
        with monitor.database() as db:
            product = inventory.add_product(db, 'Другая модель', 'appliances')
            db.execute('INSERT INTO inventory_certificates(product_id,url,number,confirmed,actor) VALUES(?,?,?,?,?)', (product, old, 'OLD', 123, 'User'))
        header, doc = fixture()
        publish(self.root, header, [doc])
        v2.import_snapshot(self.root/'prices.sqlite3', self.root)
        with monitor.database() as db:
            self.assertEqual(v2.candidates(db, 'Другая модель'), [])
            self.assertEqual(v2.find_document(db, 'CERT-123')[0][0]['document_id'], doc['document_id'])
            monitor.resolve_certificate(db, str(product), old, doc['document_id'], 'Editor', {'integrity_ok':True}, True, 'CERT-123')
            row = db.execute('SELECT * FROM inventory_certificates').fetchone()
            self.assertEqual((row['document_id'], row['url'], row['confirmed'], row['actor']), (doc['document_id'], old, 123, 'User'))
