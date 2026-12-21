"""Atomic registry baselines and durable Telegram notification queue."""

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def database(path):
    db = sqlite3.connect(Path(path), timeout=30)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute('''CREATE TABLE IF NOT EXISTS registry_records (
                record TEXT PRIMARY KEY, payload TEXT NOT NULL, first_seen INTEGER NOT NULL,
                last_seen INTEGER NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS registry_state (
                key TEXT PRIMARY KEY, value TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS registry_outbox (
                record TEXT PRIMARY KEY, created INTEGER NOT NULL, sent INTEGER,
                FOREIGN KEY(record) REFERENCES registry_records(record))''')
            db.execute('''CREATE TABLE IF NOT EXISTS registry_errors (
                source TEXT PRIMARY KEY, message TEXT NOT NULL, occurred INTEGER NOT NULL,
                active INTEGER NOT NULL, notified INTEGER NOT NULL
            )''')
            yield db
    finally:
        db.close()


def store_complete(db, records, now=None):
    """Apply one fully collected filter run; first complete run is silent."""
    now = int(time.time()) if now is None else int(now)
    records = list(records)
    ids = set()
    for row in records:
        record = row.get('record', '')
        if not isinstance(record, str) or not record.strip() or record in ids:
            raise ValueError('В полной выгрузке отсутствует или повторяется номер записи')
        if not row.get('title') or not row.get('measure') or not row.get('url'):
            raise ValueError('В полной выгрузке есть неполная запись')
        ids.add(record)
    baseline = db.execute("SELECT 1 FROM registry_state WHERE key='baseline_complete'").fetchone() is not None
    existing = {r['record'] for r in db.execute('SELECT record FROM registry_records')}
    new = []
    for row in records:
        record = row['record']
        data = json.dumps(row, ensure_ascii=False, separators=(',', ':'))
        db.execute('''INSERT INTO registry_records VALUES(?,?,?,?)
            ON CONFLICT(record) DO UPDATE SET payload=excluded.payload,last_seen=excluded.last_seen''',
            (record, data, now, now))
        if record not in existing:
            new.append(record)
            if baseline:
                db.execute('INSERT OR IGNORE INTO registry_outbox(record,created) VALUES(?,?)', (record, now))
    db.execute("INSERT OR REPLACE INTO registry_state VALUES('baseline_complete','1')")
    db.execute("INSERT OR REPLACE INTO registry_state VALUES('last_complete',?)", (str(now),))
    return {'baseline': not baseline, 'seen': len(records), 'new': 0 if not baseline else len(new)}


def pending(db, limit=100):
    return [dict(row) for row in db.execute('''SELECT o.record,r.payload FROM registry_outbox o
        JOIN registry_records r ON r.record=o.record WHERE o.sent IS NULL ORDER BY o.created,o.record LIMIT ?''', (limit,))]


def mark_sent(db, record, now=None):
    db.execute('UPDATE registry_outbox SET sent=? WHERE record=? AND sent IS NULL',
               (int(time.time()) if now is None else int(now), record))


def records(db):
    return [json.loads(row['payload']) for row in db.execute('SELECT payload FROM registry_records ORDER BY record')]


def set_error(db, source, message):
    db.execute('''INSERT INTO registry_errors VALUES (?, ?, ?, 1, 0)
        ON CONFLICT(source) DO UPDATE SET message=excluded.message, occurred=excluded.occurred,
        active=1, notified=0 WHERE registry_errors.active=0 OR registry_errors.message!=excluded.message''',
        (source, message, time.time_ns()))


def clear_error(db, source):
    db.execute('UPDATE registry_errors SET active=0 WHERE source=? AND active=1', (source,))


def pending_errors(db):
    return db.execute('''SELECT source, message, occurred FROM registry_errors
        WHERE notified=0 AND source!='Личные уведомления' ORDER BY occurred''').fetchall()


def mark_error_notified(db, source, occurred):
    db.execute('UPDATE registry_errors SET notified=1 WHERE source=? AND occurred=?', (source, occurred))
