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

    def test_end_date_source_states_and_conflicts(self):
        detail = '<response><certdecltr_ConformityDocDetails><DocStatusDetails><DocStatusCode>01</DocStatusCode><EndDate>01.01.2027</EndDate></DocStatusDetails></certdecltr_ConformityDocDetails></response>'
        listing = '<item><certdecltr_DocStatusDetails><EndDate>01.01.2027</EndDate></certdecltr_DocStatusDetails></item>'
        end = exp.status_end(detail, listing, False, 1798700000, 1798700010, 0, 0, '', '01', '01')
        self.assertEqual((end['state'],end['value'],end['source']),('known','2027-01-01','detail'))
        pending = exp.status_end(detail, listing, False, 1798700000, 1798700010, 1, 1798700010, '', '01','01')
        self.assertEqual((pending['state'],pending['value'],pending['raw_value']),('unknown',None,'01.01.2027'))
        conflict = exp.status_end(detail, listing.replace('01.01.2027','02.01.2027'), False, 1798700000,1798700010,0,0,'','01','01')
        self.assertEqual(conflict['reasons'],['source_conflict'])
        for raw in ('', '<response/>', detail.replace('01.01.2027',''), detail.replace('01.01.2027','bad')):
            self.assertEqual(exp.status_end(raw,None,False,1798700000,None,0,0,'','','')['state'],'unknown')
        json_list = '<item><certdecltr_DocStatusDetails>{"EndDate":"2027-01-01"}</certdecltr_DocStatusDetails></item>'
        self.assertEqual(exp.status_end(None,json_list,True,None,1798700000,1,0,'','','')['value'],'2027-01-01')
        self.assertEqual(exp.status_end(None,json_list,True,None,None,1,0,'','','')['state'],'unknown')

    def test_compact_evidence_and_multiword_models(self):
        for line, expected in [('модель KFN 4395 CD','KFN 4395 CD'), ('модель ICBNc 5623-20','ICBNc 5623-20'),
                               ('модели LI5 1080*, LI5 1480*','LI5 1080*')]:
            self.assertIn(expected, [x['raw'] for x in exp.mentions_for([('object.identifiers',[line])])])
        line = ', '.join('MODEL%04d'%i for i in range(400))
        entries = exp.mentions_for([('object.identifiers',[line])])
        self.assertEqual(len(entries),400)
        self.assertLess(len(exp.encode({'object':{'identifiers':[line]},'model_recognition':{'mentions':entries}})),exp.LINE_LIMIT)
        self.assertTrue(all(x['source_text'] in line for x in entries))

    def test_bad_nested_status_recovers_good_snapshot(self):
        expected = exp.publish(app.db, self.root)
        state_path = self.root/'export-status-v2.json'
        state = json.loads(state_path.read_text(encoding='utf-8'))
        state['last_success'] = 'broken'
        state_path.write_text(json.dumps(state),encoding='utf-8')
        recovered = exp.recover(self.root)
        self.assertTrue(exp.same(recovered, expected))
        status = json.loads(state_path.read_text(encoding='utf-8'))
        self.assertTrue(exp.same(status['last_success'],expected))

    def test_bad_attempt_and_timestamp_recovered(self):
        expected = exp.publish(app.db, self.root)
        state_path = self.root/'export-status-v2.json'
        for field in ('last_attempt','updated_at'):
            state = json.loads(state_path.read_text(encoding='utf-8'))
            state[field] = {} if field == 'last_attempt' else 'not-a-time'
            state_path.write_text(json.dumps(state),encoding='utf-8')
            self.assertTrue(exp.same(exp.recover(self.root), expected))
            state = json.loads(state_path.read_text(encoding='utf-8'))
            self.assertTrue(exp.valid_attempt(state['last_attempt']))
            self.assertTrue(exp.valid_time(state['updated_at']))

    def test_model_normalization_and_upgrade_preserves_source(self):
        from search import model_norm, query
        self.assertEqual(model_norm('ABC_123'),model_norm('ABC-123'))
        self.assertNotEqual(model_norm('MX-12'),model_norm('МХ-12'))
        url='https://tsouz.belgiss.by/#!/nsps/certifs/789/view'
        data={'fields':[{'section':'','label':'Идентификатор объекта оценки соответствия','value':'модель ABC_123'}],'headings':['','']}
        app.save(url,data)
        with app.db() as c:
            c.execute("DELETE FROM registry_migrations WHERE name='model_norm_v1'")
            c.execute("UPDATE registry_catalog SET model='abc_123' WHERE url=?",(url,))
        with app.db() as c:
            found = query(c,{'model':'ABC-123'},1,'2026-01-01')[3]
            self.assertIn(url,[r[0] for r in found])
            self.assertEqual(json.loads(c.execute('SELECT data FROM cert_registry_documents WHERE url=?',(url,)).fetchone()[0]),data)

    def test_reindex_preserves_raw_history_and_handles_bad_card(self):
        url='https://tsouz.belgiss.by/#!/nsps/certifs/123/view'
        raw='<response><certdecltr_ConformityDocDetails /></response>'
        with app.db() as c:
            c.execute('INSERT OR REPLACE INTO cert_registry_raw_xml VALUES (?,?)',(url,raw))
            c.execute("INSERT INTO registry_history(url,observed,source,diff) VALUES (?,1,'test','{}')",(url,))
            c.execute("UPDATE cert_registry_documents SET data='{broken' WHERE url=?",(url,))
            c.execute("DELETE FROM registry_migrations WHERE name='model_norm_v1'")
        with app.db() as c:
            self.assertEqual(c.execute('SELECT raw_xml FROM cert_registry_raw_xml WHERE url=?',(url,)).fetchone()[0],raw)
            self.assertEqual(c.execute('SELECT count(*) FROM registry_history WHERE url=?',(url,)).fetchone()[0],1)
            self.assertEqual(c.execute('SELECT count(*) FROM registry_model_reindex_errors WHERE url=?',(url,)).fetchone()[0],1)
        app.save(url,{'fields':[],'headings':['','']})
        with app.db() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM registry_model_reindex_errors WHERE url=?',(url,)).fetchone()[0],0)
            self.assertEqual(c.execute('SELECT raw_xml FROM cert_registry_raw_xml WHERE url=?',(url,)).fetchone()[0],raw)
            self.assertEqual(c.execute('SELECT count(*) FROM registry_history WHERE url=?',(url,)).fetchone()[0],1)

    def test_document_uses_separate_end_date_not_merged_expiry(self):
        url='https://tsouz.belgiss.by/#!/nsps/certifs/123/view'
        raw='<response><certdecltr_ConformityDocDetails><DocStatusDetails><DocStatusCode>01</DocStatusCode><EndDate>01.01.2027</EndDate></DocStatusDetails></certdecltr_ConformityDocDetails></response>'
        with app.db() as c:
            c.execute('INSERT OR REPLACE INTO cert_registry_raw_xml VALUES (?,?)',(url,raw))
            c.execute("INSERT OR REPLACE INTO registry_queue(url,checked,pending,seen,discovered) VALUES(?,1798700000,0,1798700000,1798700000)",(url,))
        exp.publish(app.db,self.root,1798700020)
        with gzip.open(self.root/'snapshot-v2.jsonl.gz','rt',encoding='utf-8') as f:
            doc = next(x for x in map(json.loads,f) if x.get('record_type')=='document')
        self.assertEqual(doc['status']['end_date']['value'],'2027-01-01')
        self.assertEqual(doc['dates']['valid_until'],'2030-01-01')
        self.assertIsNone(doc['dates']['registered'])

    def test_old_scan_is_unknown_and_new_scope_bound_scan_is_visible(self):
        with app.db() as c:
            state=registry_sync.load(c)
            state['last_complete']=1798700100
            registry_sync.store(c,state)
        exp.publish(app.db,self.root,1798700200)
        with gzip.open(self.root/'snapshot-v2.jsonl.gz','rt',encoding='utf-8') as f:
            header=json.loads(f.readline())
        self.assertEqual(header['scan']['state'],'unknown')
        self.assertIsNone(header['scan']['last_complete_at'])
        with app.db() as c:
            state=registry_sync.load(c)
            state.update(scan_terms=list(registry_sync.TERMS),scan_revision=1,scan_result='complete',
                         last_complete_id='scan-1',last_complete_scope=list(registry_sync.TERMS),
                         last_complete_revision=1,last_complete_start=1798700000)
            registry_sync.store(c,state)
            url='https://tsouz.belgiss.by/#!/nsps/certifs/123/view'
            c.execute('INSERT INTO registry_queue(url,checked,pending,seen,discovered) VALUES(?,1798690000,0,1798700150,1798690000)',(url,))
        exp.publish(app.db,self.root,1798700200)
        with gzip.open(self.root/'snapshot-v2.jsonl.gz','rt',encoding='utf-8') as f:
            header=json.loads(f.readline())
            doc=json.loads(f.readline())
        self.assertEqual((header['scan']['state'],header['scan']['last_complete_id']),('complete','scan-1'))
        self.assertEqual((doc['presence']['state'],doc['presence']['scan_id']),('seen',None))


if __name__ == '__main__':
    unittest.main()
