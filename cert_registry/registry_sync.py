"""Persistent listing scan and priority queue. Each tick issues at most one HTTP request."""
import json
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from collector import API, BASE, TERMS, text, parse_detail, RateLimited
from api_bridge import blocked_until

DAY = 86400
MINSK = timezone(timedelta(hours=3))


def stamp(ts):
    return datetime.fromtimestamp(ts, MINSK).strftime('%d.%m.%Y %H:%M:%S') if ts else '—'


def valid_date(value):
    for fmt in ('%d.%m.%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(value[:10], fmt).date().isoformat()
        except ValueError:
            pass
    return ''


def status(node):
    # The light list can be flat or contain nested DocStatusDetails.
    fields = {}
    for part in node.iter():
        key = part.tag.split('}')[-1].replace('_', '').lower()
        if part.text and part.text.strip():
            fields.setdefault(key, part.text.strip())
    def field(name):
        return next((v for k, v in fields.items() if k.endswith(name)), '')
    code = field('docstatuscode') or field('statuscode')
    if not code and fields.get('docstatusdetails','').startswith('{'):
        try:
            contents = json.loads(fields['docstatusdetails'])
            if isinstance(contents, dict):
                code = str(contents.get('DocStatusCode',''))
        except ValueError:
            pass
    if code.isdecimal():
        code = code.zfill(2)
    end = field('docvaliditydate')
    start = field('docstartdate')
    details = node.find('.//DocStatusDetails')
    if details is not None:
        end = text(details, 'EndDate') or end
        start = text(details, 'StartDate') or start
    return code, valid_date(start), valid_date(end)


def initialize(c):
    c.execute("""CREATE TABLE IF NOT EXISTS registry_queue(
        url TEXT PRIMARY KEY, listing TEXT, code TEXT, begins TEXT, expires TEXT,
        checked REAL DEFAULT 0, pending INTEGER DEFAULT 1, retry REAL DEFAULT 0,
        discovered REAL, changed REAL, seen REAL, error TEXT DEFAULT '')""")
    c.execute('CREATE TABLE IF NOT EXISTS registry_control(id INTEGER PRIMARY KEY, data TEXT)')
    c.execute('CREATE INDEX IF NOT EXISTS queue_retry ON registry_queue(retry) WHERE pending=1')
    if c.execute('SELECT 1 FROM registry_control WHERE id=1').fetchone():
        return
    # Adopt existing cards without touching the old document and XML tables.
    rows = c.connection.execute("""SELECT d.url,d.updated,x.raw_xml FROM cert_registry_documents d
                        LEFT JOIN cert_registry_raw_xml x USING(url)""")
    for url, updated, raw in rows:
        try:
            info = status(ET.fromstring(raw)) if raw else ('', '', '')
        except ET.ParseError:
            info = ('', '', '')
        c.execute('INSERT OR IGNORE INTO registry_queue(url,checked,pending,code,begins,expires) VALUES(?,?,0,?,?,?)',
                  (url, datetime.fromisoformat(updated).timestamp(), *info))
    store(c, dict(term=0, page=1, count=0, scan_due=0, interval=8, successes=0,
                  strikes=0, next_request=0, last_scan=0, last_ok=0, last_complete=0,
                  warning='', message='Подготовка списка', started=time.time(), downloaded=0))


def store(c, state):
    c.execute('INSERT OR REPLACE INTO registry_control VALUES(1,?)', (json.dumps(state, ensure_ascii=False),))


def load(c):
    initialize(c)
    return json.loads(c.execute('SELECT data FROM registry_control WHERE id=1').fetchone()[0])


def scan(c, s, root, now, limit, hours):
    pages = text(root, '_meta/pageCount')
    current = text(root, '_meta/currentPage')
    entries = root.findall('items/item')
    if (root.find('items') is None or not pages.isdecimal() or
            (current and current != str(s['page'])) or
            (entries and int(pages) < s['page']) or (not entries and int(pages) >= s['page'])):
        raise ValueError('Некорректная страница списка')
    if s['term'] == 0 and s['page'] == 1:
        s['warning'] = ''
        s['scan_start'] = now
        s['scan_errors'] = 0
    for entry in entries[:max(0, limit - s['count'])]:
        identifier = text(entry, 'documents_id')
        if not identifier.isdecimal() or text(entry, 'nsps') not in ('', '1'):
            s['scan_errors'] += 1
            continue
        url = BASE + identifier + '/view'
        # Compare all fields, including any newly introduced by the registry.
        xml = ET.canonicalize(ET.tostring(entry, encoding='unicode'), strip_text=True)
        code, start, end = status(entry)
        c.execute("""INSERT INTO registry_queue(url,listing,code,begins,expires,discovered,seen)
                     VALUES(?,?,?,?,?,?,?)
                     ON CONFLICT(url) DO UPDATE SET
                     pending=CASE WHEN listing IS NOT NULL AND listing<>excluded.listing THEN 1
                                  WHEN listing IS NULL AND (checked<? OR
                                    (excluded.code<>'' AND excluded.code<>code)) THEN 1 ELSE pending END,
                     changed=CASE WHEN listing IS NOT NULL AND listing<>excluded.listing THEN excluded.seen ELSE changed END,
                     listing=excluded.listing, seen=excluded.seen,
                     code=COALESCE(NULLIF(excluded.code,''),code),
                     begins=COALESCE(NULLIF(excluded.begins,''),begins),
                     expires=COALESCE(NULLIF(excluded.expires,''),expires)""",
                  (url, xml, code, start, end, now, now, now-hours*3600))
    s['count'] += len(entries)
    s['message'] = f"Список «{TERMS[s['term']]}», страница {s['page']} из {pages}"
    if s['page'] < int(pages) and s['count'] < limit:
        s['page'] += 1
        return
    if s['count'] > limit or s['page'] < int(pages):
        s['warning'] += f" Достигнут лимит {limit} для «{TERMS[s['term']]}»."
    s.update(page=1, term=s['term']+1, count=0)
    if s['term'] == len(TERMS):
        s.update(term=0, scan_due=now+hours*3600, last_scan=now)
        if s['scan_errors']:
            s['warning'] += f" Пропущено строк без корректного идентификатора НСПС: {s['scan_errors']}."
        if not s['warning']:
            s['last_complete'] = now
            # A missing row is not proof of revocation. Verify it directly.
            c.execute("""UPDATE registry_queue SET pending=1 WHERE (seen IS NULL OR seen<?)
                         AND checked<?""", (s['scan_start'], now-7*DAY))
        c.execute('UPDATE registry_queue SET pending=1 WHERE checked<?', (now-30*DAY,))


def work(c, s, now):
    if s['scan_due'] <= now:
        query = urlencode([('page', s['page']), ('per-page', 100), ('sort', '-certdecltr_id'),
                           ('filter[ProductName][like][]', TERMS[s['term']]), ('query[nsps]', '1')])
        return API + 'tsouz-certifs-light?' + query, None
    today = stamp_iso(now)
    row = c.execute("""SELECT url FROM registry_queue WHERE pending=1 AND retry<=?
        ORDER BY CASE WHEN changed>checked AND checked>0 THEN 0
                      WHEN checked>0 THEN 4
                      WHEN expires<>'' AND expires<? THEN 3
                      WHEN code='01' AND begins<=? THEN 1
                      WHEN code='' THEN 2 ELSE 3 END, checked, discovered, rowid LIMIT 1""",
                    (now, today, today)).fetchone()
    if row:
        identifier = row[0].split('/')[-2]
        if not identifier.isdecimal():
            raise ValueError('Неверная ссылка карточки')
        return API+'tsouz-certifs/'+identifier, row[0]
    return None, None


def stamp_iso(now):
    return datetime.fromtimestamp(now, MINSK).date().isoformat()


def next_time(c, s, now):
    retry = c.execute('SELECT min(retry) FROM registry_queue WHERE pending=1').fetchone()[0]
    due = min(s['scan_due'], retry) if retry is not None else s['scan_due']
    return max(now, due, s['next_request'], blocked_until())


def detail(c, url, root, now, save):
    if text(root, 'documents_id') != url.split('/')[-2] or text(root, 'nsps') != '1':
        raise ValueError('Идентификатор или тип карточки не совпадает')
    data = parse_detail(root)
    old = c.execute('SELECT data FROM cert_registry_documents WHERE url=?', (url,)).fetchone()
    try:
        different = old and json.loads(old[0]) != {k:v for k,v in data.items() if k!='raw_xml'}
    except ValueError:
        different = True
    save(c, url, data, now)
    c.execute("""UPDATE registry_queue SET checked=?, code=?, begins=?, expires=?, pending=0,
                 retry=0, error='', changed=CASE WHEN ? THEN ? ELSE changed END WHERE url=?""",
              (now, *status(root.find('certdecltr_ConformityDocDetails')), bool(different), now, url))
    return not old


def tick(db, save, fetch, hours, limit, manual=False, clock=time.time):
    now = clock()
    with db() as c:
        s = load(c)
        if manual and s['scan_due'] > now:
            s['scan_due'] = 0
            store(c, s)
        due = next_time(c, s, now)
        if due > now:
            return due, s['message']
        endpoint, url = work(c, s, now)
        if not endpoint:
            return next_time(c, s, now), s['message']
        # Reserve the slot before network I/O, even if the process is restarted.
        s['next_request'] = now+s['interval']
        store(c, s)
    try:
        root = fetch(endpoint)
        now = clock()
        with db() as c:
            if url:
                s['downloaded'] += int(detail(c, url, root, now, save))
                s['message'] = 'Карточка сохранена'
            else:
                scan(c, s, root, now, limit, hours)
            if s['scan_due'] > now and not c.execute(
                    'SELECT 1 FROM registry_queue WHERE pending=1 LIMIT 1').fetchone():
                if not s['warning']:
                    s['last_sync'] = now
                    s['message'] = 'Синхронизация завершена'
                else:
                    s['message'] = 'Синхронизация частичная'
            s['last_ok'] = now
            s['successes'] += 1
            if s['successes'] >= 60:
                s.update(successes=0, strikes=0, interval=max(8, int(s['interval']*.9)))
            store(c, s)
    except RateLimited:
        with db() as c:
            s = load(c)
            strikes = min(4, s['strikes']+1)
            pause = max(blocked_until(), clock()+900*2**(strikes-1))
            s.update(strikes=strikes, interval=min(180,s['interval']*2), successes=0,
                     next_request=pause, message='HTTP 429. Автоматическая пауза до '+stamp(pause))
            store(c, s)
    except Exception as exc:
        with db() as c:
            s = load(c)
            s['message'] = f'Ошибка {type(exc).__name__}: {str(exc)[:180]}'
            if url:
                c.execute('UPDATE registry_queue SET retry=?,error=? WHERE url=?',
                          (clock()+3600, s['message'],url))
            if not url or not isinstance(exc, ValueError):
                s['next_request'] = max(s['next_request'], clock()+300)
            store(c, s)
    with db() as c:
        return next_time(c, s, clock()), s['message']


def stats(c, now):
    s = load(c)
    today = stamp_iso(now)
    count, loaded, missing, active, added, changed, pending, errors = c.execute("""
        SELECT count(*), count(CASE WHEN checked>0 THEN 1 END),
        count(CASE WHEN checked=0 THEN 1 END),
        count(CASE WHEN code='01' AND begins<=? AND (expires='' OR expires>=?)
                   AND (checked=0 OR pending=0 OR changed IS NULL OR changed<=checked) THEN 1 END),
        count(CASE WHEN discovered>=? THEN 1 END),
        count(CASE WHEN changed>=? THEN 1 END), count(CASE WHEN pending=1 THEN 1 END),
        count(CASE WHEN error<>'' THEN 1 END) FROM registry_queue""",
        (today,today,now-DAY,now-DAY)).fetchone()
    due = next_time(c,s,now)
    eta = 'сбор статистики'
    if s['warning']:
        eta = 'неполный список'
    elif s['last_scan'] and not missing:
        eta = 'карточки загружены'
    elif s['last_scan'] and s['downloaded'] >= 5:
        pace = max(s['interval'], (now-s['started'])/s['downloaded'])
        eta = 'около ' + stamp(due+missing*pace)
    return [
        ('Найдено уникальных документов', count), ('Загружено карточек', loaded),
        ('Осталось загрузить', missing), ('В очереди с учётом перепроверок', pending),
        ('Действуют по известному статусу и датам (01)', active),
        ('Впервые найдены за 24 ч', added), ('Изменились за 24 ч', changed),
        ('Ошибок карточек в очереди', errors),
        ('Последняя полная сверка списков', stamp(s['last_complete'])),
        ('Последняя успешная синхронизация', stamp(s.get('last_sync'))),
        ('Последний успешный запрос',stamp(s['last_ok'])),
        ('Следующий запрос не ранее',stamp(due)),
        ('Интервал между запросами',str(s['interval'])+' с'),
        ('Прогноз первичной загрузки',eta)
    ], s['warning'], s['message']
