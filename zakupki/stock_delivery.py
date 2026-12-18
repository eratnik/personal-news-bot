"""Persistent schedule and outbox for recommendation reports."""

import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

MINSK = ZoneInfo('Europe/Minsk')
CATEGORIES = ('appliances', 'parts')


def initialize(db, now):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS stock_report_settings (
            category TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0,
            days TEXT NOT NULL DEFAULT '[0]', at_time TEXT NOT NULL DEFAULT '09:00',
            chat TEXT NOT NULL DEFAULT '', topic INTEGER, cursor INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS stock_report_outbox (
            id INTEGER PRIMARY KEY, category TEXT NOT NULL, scheduled INTEGER NOT NULL,
            chat TEXT NOT NULL, topic INTEGER, message TEXT NOT NULL, workbook BLOB,
            status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
            updated INTEGER NOT NULL, UNIQUE(category,scheduled)
        );
    ''')
    for category in CATEGORIES:
        db.execute('INSERT OR IGNORE INTO stock_report_settings(category,cursor) VALUES(?,?)', (category, int(now)))


def save_settings(db, category, enabled, days, at_time, chat, topic, now):
    if category not in CATEGORIES or not days or any(not isinstance(d, int) or d not in range(7) for d in days):
        raise ValueError('Выберите раздел и хотя бы один день недели.')
    if len(at_time) != 5 or at_time[2] != ':' or not (at_time[:2] + at_time[3:]).isascii() or not (at_time[:2] + at_time[3:]).isdigit():
        raise ValueError('Укажите время в формате ЧЧ:ММ.')
    hour, minute = map(int, at_time.split(':'))
    if hour > 23 or minute > 59:
        raise ValueError('Укажите корректное время.')
    chat = chat.strip()
    if len(chat) > 80 or (enabled and not chat):
        raise ValueError('Укажите группу Telegram.')
    if chat and not re.fullmatch(r'-?[0-9]{1,20}|@[A-Za-z0-9_]{5,32}', chat):
        raise ValueError('Укажите числовой ID группы или её @имя.')
    if topic is not None and (not isinstance(topic, int) or topic <= 0):
        raise ValueError('Укажите положительный номер темы.')
    db.execute('''UPDATE stock_report_settings SET enabled=?,days=?,at_time=?,chat=?,topic=?,cursor=?
                  WHERE category=?''', (int(enabled), json.dumps(sorted(set(days))), at_time, chat, topic, int(now), category))


def next_due(settings, now):
    if not settings['enabled']:
        return None
    days = set(json.loads(settings['days']))
    hour, minute = map(int, settings['at_time'].split(':'))
    cursor = int(settings['cursor'])
    latest = datetime.fromtimestamp(now, MINSK).date()
    # A long outage must not replay several obsolete weekly recommendations.
    for offset in range(8):
        day = latest - timedelta(days=offset)
        if day.weekday() in days:
            candidate = int(datetime(day.year, day.month, day.day, hour, minute, tzinfo=MINSK).timestamp())
            if cursor < candidate <= now:
                return candidate
    return None


def queue(db, settings, scheduled, message, workbook, now):
    db.execute('''INSERT OR IGNORE INTO stock_report_outbox
                  (category,scheduled,chat,topic,message,workbook,updated) VALUES(?,?,?,?,?,?,?)''',
               (settings['category'], scheduled, settings['chat'], settings['topic'], message, workbook, int(now)))
    db.execute('UPDATE stock_report_settings SET cursor=? WHERE category=? AND cursor<?',
               (scheduled, settings['category'], scheduled))


def recover_interrupted(db, now):
    # Telegram may have accepted the request before the process was interrupted.
    db.execute("UPDATE stock_report_outbox SET status='uncertain',error=?,updated=? WHERE status='sending'",
               ('Результат неизвестен после перезапуска; проверьте группу перед повтором.', int(now)))


def attempt(db_factory, send, token, now):
    """Claim and send one due item; ambiguous errors need an explicit retry."""
    with db_factory() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT * FROM stock_report_outbox WHERE status IN ('pending','failed')
            AND next_attempt<=? ORDER BY scheduled,id LIMIT 1""", (int(now),)).fetchone()
        if not row:
            return False
        item = dict(row)
        db.execute("UPDATE stock_report_outbox SET status='sending',attempts=attempts+1,updated=? WHERE id=?", (int(now), item['id']))
    try:
        send(token, item['chat'], item['topic'], item['message'], item['workbook'], item['category'])
    except DefiniteDeliveryError as exc:
        status, error, retry = 'failed', str(exc)[:300], int(now) + 300
    except Exception:
        status, error, retry = 'uncertain', 'Результат неизвестен: проверьте группу перед повтором.', 0
    else:
        status, error, retry = 'sent', '', 0
    with db_factory() as db:
        db.execute('UPDATE stock_report_outbox SET status=?,error=?,next_attempt=?,updated=? WHERE id=?',
                   (status, error, retry, int(now), item['id']))
    return True


class DefiniteDeliveryError(Exception):
    """Telegram definitely rejected the request, so retrying is safe."""
