import gzip
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import export_v2 as exp
import registry_sync


class Crash(BaseException):
    pass


class ExportV2Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.old_db = app.DB
        app.DB = str(self.root / 'db.sqlite')
        with app.db() as c:
            registry_sync.initialize(c)
        app.save('https://tsouz.belgiss.by/#!/nsps/certifs/123/view', {
            'fields': [
                {'section':'Сведения о документе','label':'Регистрационный номер','value':'CERT-123'},
                {'section':'Сведения о документе','label':'Статус действия сертификата (декларации)','value':'(01) действует'},
                {'section':'Сведения об объекте оценки соответствия','label':'Идентификатор объекта оценки соответствия','value':'марка «Example» модели AB-12*, DEF?34'},
                {'section':'Изготовитель','label':'Наименование хозяйствующего субъекта','value':'Завод А'},
                {'section':'Изготовитель','label':'Наименование хозяйствующего субъекта','value':'Завод Б'}],
            'headings':['2025-01-01','2030-01-01']})

    def tearDown(self):
        app.DB = self.old_db
        self.temp.cleanup()

    def test_roundtrip_masks_and_evidence(self):
        result = exp.publish(app.db, self.root)
        path = self.root/'snapshot-v2.jsonl.gz'
        self.assertTrue(exp.same(exp.validate(path), result))
        with gzip.open(path, 'rt', encoding='utf-8') as f:
            header, record, footer = [json.loads(line) for line in f]
        self.assertEqual(header['scan']['state'], 'unknown')
        self.assertEqual(record['document_id'], 'nsps:certifs:123')
        self.assertEqual(record['object']['manufacturers'], ['Завод А', 'Завод Б'])
        entries = {x['raw']:x for x in record['model_recognition']['mentions']}
        self.assertEqual(entries['AB-12*']['kind'], 'asterisk_pattern')
        self.assertEqual(entries['DEF?34']['kind'], 'other_or_unclear')
        self.assertNotIn('AB-12', entries)
        self.assertIsNone(entries['AB-12*']['association']['manufacturer'])
        self.assertEqual(footer['document_count'], 1)
        status = json.loads((self.root/'export-status-v2.json').read_text(encoding='utf-8'))
        self.assertTrue(exp.same(status['last_success'], result))

    def test_crash_after_rename_reconciles(self):
        old = exp.publish(app.db, self.root)
        original = exp.os.replace
        def crash_after_replace(src, dst):
            original(src, dst)
            if Path(dst).name == 'snapshot-v2.jsonl.gz':
                raise Crash()
        with patch.object(exp.os, 'replace', side_effect=crash_after_replace):
            with self.assertRaises(Crash):
                exp.publish(app.db, self.root)
        stale = json.loads((self.root/'export-status-v2.json').read_text(encoding='utf-8'))
        self.assertTrue(exp.same(stale['last_success'], old))
        recovered = exp.recover(self.root)
        self.assertNotEqual(recovered['snapshot_id'], old['snapshot_id'])
        self.assertTrue(exp.same(recovered, exp.validate(self.root/'snapshot-v2.jsonl.gz')))
        self.assertTrue(exp.same(json.loads((self.root/'export-status-v2.json').read_text(encoding='utf-8'))['last_success'], recovered))

    def test_corrupted_new_snapshot_restores_previous(self):
        old = exp.publish(app.db, self.root)
        original = exp.os.replace
        def crash_after_replace(src, dst):
            original(src, dst)
            if Path(dst).name == 'snapshot-v2.jsonl.gz':
                raise Crash()
        with patch.object(exp.os, 'replace', side_effect=crash_after_replace):
            with self.assertRaises(Crash):
                exp.publish(app.db, self.root)
        (self.root/'snapshot-v2.jsonl.gz').write_bytes(b'broken')
        self.assertTrue(exp.same(exp.recover(self.root), old))
        self.assertTrue(exp.same(exp.validate(self.root/'snapshot-v2.jsonl.gz'), old))

    def test_error_preserves_snapshot_and_reports_failure(self):
        old = exp.publish(app.db, self.root)
        with patch.object(exp, 'build', side_effect=exp.ExportError('line_size_limit')):
            with self.assertRaises(exp.ExportError):
                exp.publish(app.db, self.root)
        self.assertTrue(exp.same(exp.validate(self.root/'snapshot-v2.jsonl.gz'), old))
        state = json.loads((self.root/'export-status-v2.json').read_text(encoding='utf-8'))
        self.assertEqual(state['last_attempt']['state'], 'failed')
        self.assertIn('line_size_limit', state['last_attempt']['reason_codes'])
        self.assertTrue(exp.same(state['last_success'], old))

    def test_first_export_failure_reports_failure_without_claiming_success(self):
        with patch.object(exp, 'build', side_effect=exp.ExportError('line_size_limit')):
            with self.assertRaises(exp.ExportError):
                exp.publish(app.db, self.root)
        state = json.loads((self.root/'export-status-v2.json').read_text(encoding='utf-8'))
        self.assertEqual(state['last_attempt']['state'], 'failed')
        self.assertIn('line_size_limit', state['last_attempt']['reason_codes'])
        self.assertIsNone(state['last_success']['snapshot_id'])

    def test_extra_gzip_member_rejected(self):
        exp.publish(app.db, self.root)
        path = self.root/'snapshot-v2.jsonl.gz'
        with path.open('ab') as f:
            f.write(gzip.compress(b'extra'))
        with self.assertRaises(exp.ExportError):
            exp.validate(path)

    def test_interrupted_before_rename_preserves_previous(self):
        old = exp.publish(app.db, self.root)
        with patch.object(exp, 'build', side_effect=Crash()):
            with self.assertRaises(Crash):
                exp.publish(app.db, self.root)
        self.assertTrue(exp.same(exp.recover(self.root), old))
        state = json.loads((self.root/'export-status-v2.json').read_text(encoding='utf-8'))
        self.assertEqual(state['last_attempt']['state'], 'unknown')
        self.assertTrue(exp.same(state['last_success'], old))

    def test_lost_status_recovers_verified_snapshot(self):
        expected = exp.publish(app.db, self.root)
        (self.root/'export-status-v2.json').unlink()
        recovered = exp.recover(self.root)
        self.assertTrue(exp.same(recovered, expected))
        self.assertIsNone(recovered['published_at'])

    def test_preliminary_cards_are_included(self):
        from search import index_card
        data = {'fields':[{'section':'','label':'Наименование объекта оценки соответствия',
                           'value':'Холодильник модель ZZ-45*'}], 'headings':['',''], 'period':['','']}
        url = 'https://tsouz.belgiss.by/#!/nsps/certifs/456/view'
        with app.db() as c:
            index_card(c, url, '2026-01-01', data, preview=True)
        exp.publish(app.db, self.root)
        with gzip.open(self.root/'snapshot-v2.jsonl.gz', 'rt', encoding='utf-8') as f:
            records = [json.loads(line) for line in f]
        preview = next(x for x in records if x.get('source_id') == '456')
        self.assertEqual(preview['record']['detail_state'], 'preliminary')
        self.assertEqual(preview['status']['value'], 'unknown')
        self.assertEqual(preview['model_recognition']['mentions'][0]['raw'], 'ZZ-45*')

    def test_wildcard_explanation_does_not_match_every_product(self):
        line = 'Холодильник LG модель G*-B22****L, где вместо "*" может быть буква; где * — пробел.'
        mentions = exp.mentions_for([('object.identifiers', [line])])
        self.assertIn('G*-B22****L', [item['raw'] for item in mentions])
        self.assertNotIn('*', [item['raw'] for item in mentions])
        self.assertTrue(all(any(ch.isalnum() for ch in item['raw']) for item in mentions))


if __name__ == '__main__':
    unittest.main()
