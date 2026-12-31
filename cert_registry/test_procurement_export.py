import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import procurement_export


class ProcurementExportTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.executescript('''
          CREATE TABLE model_links (url,model,brand,maker,serial,evidence);
          CREATE TABLE cert_registry_documents (url,data);
          CREATE TABLE object_scope (url,kind,reason,tests,number);
          CREATE TABLE registry_catalog (url,registered,valid_to,preview,code,begins,expires,updated);
          CREATE TABLE registry_queue (url,pending,changed,checked,error,code,seen);
          INSERT INTO model_links VALUES ('https://example.test/1','B3RFNK','BEKO','Factory','','Модель B3RFNK*');
          INSERT INTO object_scope VALUES ('https://example.test/1','series','','','CERT-1');
          INSERT INTO registry_catalog VALUES ('https://example.test/1','2025-01-01','2030-01-01',NULL,'01','','2030-01-01','2026-01-01');
        ''')

    def tearDown(self):
        self.db.close()

    def test_snapshot_and_wildcard_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'snapshot.json'
            procurement_export.publish(self.db.cursor(), 1767225600, path)
            data = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(data['schema'], 1)
            self.assertEqual(data['items'][0]['status'], 'active')
            self.assertEqual(data['items'][0]['patterns'], ['B3RFNK*'])
            self.assertFalse(data['items'][0]['preliminary'])

    def test_existing_file_survives_failed_replace(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'snapshot.json'
            path.write_text('old', encoding='utf-8')
            with patch('procurement_export.os.replace', side_effect=OSError('failure')):
                with self.assertRaises(OSError):
                    procurement_export.publish(self.db.cursor(), 1767225600, path)
            self.assertEqual(path.read_text(encoding='utf-8'), 'old')
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_wildcard_without_literal_model_index_is_exported(self):
        self.db.execute("DELETE FROM model_links")
        data = {'fields': [{'label':'Идентификатор объекта оценки соответствия',
                            'value':'модель WSPE*', 'section':''}]}
        self.db.execute('INSERT INTO cert_registry_documents VALUES (?,?)',
                        ('https://example.test/1', json.dumps(data, ensure_ascii=False)))
        self.db.commit()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'snapshot.json'
            procurement_export.publish(self.db.cursor(), 1767225600, path)
            records = json.loads(path.read_text(encoding='utf-8'))['items']
            self.assertEqual(records[0]['patterns'], ['WSPE*'])
