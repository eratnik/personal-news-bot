import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import registry_store


def item(number, title='Холодильник A123'):
    return {'record': number, 'title': title, 'measure': 'Запрет',
            'url': 'https://danger.gskp.by/products-registry?year_number=' + number}


class RegistryStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'registry.sqlite3'

    def tearDown(self):
        self.tmp.cleanup()

    def test_baseline_silent_new_record_queued_once_and_retry(self):
        with registry_store.database(self.path) as db:
            first = registry_store.store_complete(db, [item('1'), item('2')], now=10)
            self.assertTrue(first['baseline'])
            self.assertEqual(registry_store.pending(db), [])
        with registry_store.database(self.path) as db:
            second = registry_store.store_complete(db, [item('1', 'Изменено A123'), item('2'), item('3')], now=20)
            self.assertEqual(second['new'], 1)
            self.assertEqual([x['record'] for x in registry_store.pending(db)], ['3'])
        # A failed send leaves the queue unchanged, including across restart.
        with registry_store.database(self.path) as db:
            self.assertEqual([x['record'] for x in registry_store.pending(db)], ['3'])
            registry_store.mark_sent(db, '3', now=21)
            registry_store.store_complete(db, [item('3')], now=30)
            self.assertEqual(registry_store.pending(db), [])
            self.assertEqual(len(registry_store.records(db)), 3)

    def test_invalid_full_run_neither_creates_baseline_nor_changes_records(self):
        with self.assertRaises(ValueError):
            with registry_store.database(self.path) as db:
                registry_store.store_complete(db, [item('1'), item('1')])
        with registry_store.database(self.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM registry_records').fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT 1 FROM registry_state WHERE key='baseline_complete'").fetchone())
            registry_store.store_complete(db, [item('1')], now=10)
        with self.assertRaises(ValueError):
            with registry_store.database(self.path) as db:
                registry_store.store_complete(db, [item('1'), {'record': '2'}])
        with registry_store.database(self.path) as db:
            self.assertEqual(len(registry_store.records(db)), 1)
            self.assertEqual(registry_store.pending(db), [])


if __name__ == '__main__':
    unittest.main()
