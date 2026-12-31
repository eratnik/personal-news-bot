"""Persistent listing scan and priority queue. Each tick issues at most one HTTP request."""
import json
import quality
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlencode

from collector import API, BASE, TERMS, text, parse_detail, RateLimited
from api_bridge import blocked_until
from preview import migrate, index_preview
from throttle import record, counters, estimate, maintenance

DAY = 86400
MINSK = ZoneInfo('Europe/Minsk')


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
    if details is None:
        details = node.find('certdecltr_DocStatusDetails')
    starts = [valid_date(start),valid_date(text(details,'StartDate'))]
    ends = [valid_date(end),valid_date(text(details,'EndDate'))]
    return code, max(starts), min(filter(None,ends),default='')


def initialize(c):
    c.execute("""CREATE TABLE IF NOT EXISTS registry_queue(
        url TEXT PRIMARY KEY, listing TEXT, code TEXT, begins TEXT, expires TEXT,
        checked REAL DEFAULT 0, pending INTEGER DEFAULT 1, retry REAL DEFAULT 0,
        discovered REAL, changed REAL, seen REAL, error TEXT DEFAULT '')""")
    c.execute('CREATE TABLE IF NOT EXISTS registry_control(id INTEGER PRIMARY KEY, data TEXT)')
    c.execute('CREATE INDEX IF NOT EXISTS queue_retry ON registry_queue(retry) WHERE pending=1')
    migrate(c)
    quality.initialize(c)
    c.execute('CREATE INDEX IF NOT EXISTS queue_priority ON registry_queue(urgent,retry,url) WHERE pending=1 AND urgent>0')
    c.execute('CREATE INDEX IF NOT EXISTS queue_ready ON registry_queue(retry,checked,changed,code,begins,expires,discovered,url) WHERE pending=1')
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
    store(c, dict(term=0, page=1, count=0, scan_due=0, interval=90, successes=0,
                  strikes=0, next_request=0, last_scan=0, last_ok=0, last_complete=0,
                  warning='', message='Подготовка списка', started=time.time(), downloaded=0))


def store(c, state):
    c.execute('INSERT OR REPLACE INTO registry_control VALUES(1,?)', (json.dumps(state, ensure_ascii=False),))


def load(c):
    initialize(c)
    state = json.loads(c.execute('SELECT data FROM registry_control WHERE id=1').fetchone()[0])
    if 'adaptive' not in state:
        state.update(adaptive=True,interval=max(90,state['interval']),successes=0,
                     next_request=max(state['next_request'],state['last_ok']+90 if state['last_ok'] else 0))
        store(c,state)
    return state


def recheck(c,now):
    c.execute("""UPDATE registry_queue SET pending=1 WHERE checked>0 AND pending=0 AND
        checked<=? - 86400 * CASE WHEN expires<>'' AND expires<? THEN 365
                            WHEN code='03' OR (expires<>'' AND expires<?) THEN 180
                            ELSE 60 END""",(now,stamp_iso(now-365*DAY),stamp_iso(now)))


def scan(c, s, root, now, limit, hours, quick=False):
    cursor = s['quick'] if quick else s
    previous = False
    pages = text(root, '_meta/pageCount')
    current = text(root, '_meta/currentPage')
    entries = root.findall('items/item')
    if (root.find('items') is None or not pages.isdecimal() or
            (current and current != str(cursor['page'])) or
            (entries and int(pages) < cursor['page']) or (not entries and int(pages) >= cursor['page'])):
        raise ValueError('Некорректная страница списка')
    if not quick and s['term'] == 0 and s['page'] == 1:
        s.update(skipped=0,suspect=False,force_all=s.pop('force_next',False) or now-s.get('last_complete',0)>=30*DAY)
        s.update(scan_in_progress=True,scan_result='partial',scan_terms=list(TERMS),scan_revision=1)
        s['warning'] = ''
        s['scan_start'] = now
        s['scan_errors'] = 0
    quality.validate_list(c,s,now,root,entries,cursor['term'],cursor['page'])
    info, same, digests = [], [], []
    if entries:
        s['tags'] = ', '.join(sorted({n.tag for n in entries[0].iter()}))[:650]
    for entry in entries[:max(0, limit - cursor['count'])]:
        identifier = text(entry, 'documents_id')
        if not identifier.isdecimal() or text(entry, 'nsps') not in ('', '1'):
            cursor['scan_errors'] = cursor.get('scan_errors',0)+1
            continue
        url = BASE + identifier + '/view'
        # Compare all fields, including any newly introduced by the registry.
        xml = ET.canonicalize(ET.tostring(entry, encoding='unicode'), strip_text=True)
        code, start, end = status(entry)
        info.append((code,start,end))
        digest=quality.checksum(xml)
        old=c.execute('SELECT checked,checksum FROM registry_queue LEFT JOIN registry_digest USING(url) WHERE url=?',(url,)).fetchone()
        if old:
            previous=True
            if old[1]==digest:
                same.append((now,url))
                continue
        digests.append((url,digest))
        if old:
            before=c.execute('SELECT listing FROM registry_queue WHERE url=?',(url,)).fetchone()[0]
            if before and before!=xml:
                quality.listing_history(c,url,now,before,entry,status)
            if before==xml:
                same.append((now,url))
                continue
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
        if not old or not old[0]:
            index_preview(c,url,now,entry,(code,start,end))
    c.executemany('UPDATE registry_queue SET seen=? WHERE url=?',same)
    c.executemany('INSERT OR REPLACE INTO registry_digest VALUES(?,?)',digests)
    cursor['count'] += len(entries)
    if quick:
        s['message'] = f"Проверка новых записей «{TERMS[cursor['term']]}», страница {cursor['page']}"
        if (cursor['page'] < int(pages) and cursor['count']<limit and not cursor.get('overlap')
                and (s['last_scan'] or cursor['page']<2)):
            cursor.update(page=cursor['page']+1,overlap=previous)
        else:
            cursor.update(term=cursor['term']+1,page=1,count=0,overlap=False)
        if cursor['term']==len(TERMS):
            if cursor.get('scan_errors'):
                s['message']='Быстрая сверка неполная. Повтор при полном обходе.'
            else:
                s['last_quick']=now
            s.update(quick_due=now+6*3600,quick=None)
        return
    c.execute('INSERT OR REPLACE INTO registry_pages VALUES(?,?,?)',
              (s['term'],s['page'],quality.page_due(info,now)))
    s['message'] = f"Список «{TERMS[s['term']]}», страница {s['page']} из {pages}"
    if s['page'] < int(pages) and s['count'] < limit:
        s['page']=quality.next_page(c,s,now,s['term'],s['page']+1,int(pages),limit)
        return
    if s['count'] > limit or s['page'] < int(pages):
        s['warning'] += f" Достигнут лимит {limit} для «{TERMS[s['term']]}»."
    s.update(page=1, term=s['term']+1, count=0)
    if s['term'] == len(TERMS):
        s.update(term=0, scan_due=now+hours*3600, last_scan=now, quick_due=now+6*3600,quick=None)
        s['scan_in_progress'] = False
        if s['scan_errors']:
            s['warning'] += f" Пропущено строк без корректного идентификатора НСПС: {s['scan_errors']}."
        if s.get('suspect'):
            s['warning']+=' Требуется контрольная сверка объёма.'
            s['force_next']=True
        if not s['warning'] and not s.get('skipped'):
            s['last_complete'] = now
            s.update(scan_result='complete',last_complete_id=str(uuid.uuid4()),
                     last_complete_scope=list(TERMS),last_complete_revision=1,
                     last_complete_start=s['scan_start'])
            # A missing row is not proof of revocation. Verify it directly.
            c.execute("""UPDATE registry_queue SET pending=1 WHERE (seen IS NULL OR seen<?)
                         AND checked<?""", (s['scan_start'], now-7*DAY))
        s.setdefault('first_scan',now)
        recheck(c,now)


def work(c, s, now):
    row = c.execute("""SELECT url FROM registry_queue WHERE pending=1 AND retry<=? AND urgent>0
                       ORDER BY urgent LIMIT 1""",(now,)).fetchone()
    if not row:
        if s.get('list_retry',0)>now:
            cursor=None
        elif s['quick_due']<=now and (s['scan_due']==0 or s['scan_due']>now):
            if not s.get('quick'):
                s['quick'] = dict(term=0,page=1,count=0)
            cursor = s['quick']
        elif s['scan_due']<=now:
            cursor = s
        else:
            cursor = None
        slot='D'
        if cursor is s and not s['last_scan']:
            cycle='LLLDLDLDLR'
            slot=cycle[s.get('slot',0)]
            s['slot']=(s.get('slot',0)+1)%len(cycle)
            if slot!='L' and c.execute('SELECT 1 FROM registry_queue WHERE pending=1 AND retry<=? LIMIT 1',(now,)).fetchone():
                cursor=None
        if cursor is not None:
            query = urlencode([('page', cursor['page']), ('per-page', 100), ('sort', '-certdecltr_id'),
                               ('filter[ProductName][like][]', TERMS[cursor['term']]), ('query[nsps]', '1')])
            return API + 'tsouz-certifs-light?' + query, None, cursor is not s
        today = stamp_iso(now)
        row = c.execute("""SELECT q.url FROM registry_queue q LEFT JOIN registry_catalog a USING(url)
            WHERE pending=1 AND retry<=:now
            ORDER BY CASE WHEN :slot='R' AND (checked>0 OR q.failures>0) THEN -1 WHEN q.changed>checked AND checked>0 THEN 0
                          WHEN checked>0 THEN 7
                          WHEN q.expires<>'' AND q.expires<:today THEN 6
                          WHEN q.code='01' AND q.begins<=:today THEN
                            CASE WHEN a.registered>=:recent OR (q.discovered>=:since AND q.discovered>:first) THEN 1
                                 WHEN a.kind LIKE '%серийн%' THEN 2
                                 WHEN a.kind LIKE '%парти%' THEN 3 ELSE 4 END
                          WHEN q.code='03' THEN 6 ELSE 5 END,
                     a.registered DESC, checked, q.discovered, q.rowid LIMIT 1""",
                        dict(slot=slot,now=now,today=today,recent=stamp_iso(now-7*DAY),since=now-DAY,
                             first=s.get('first_scan',now))).fetchone()
    if row:
        identifier = row[0].split('/')[-2]
        if not identifier.isdecimal():
            raise ValueError('Неверная ссылка карточки')
        return API+'tsouz-certifs/'+identifier, row[0], False
    return None, None, False


def stamp_iso(now):
    return datetime.fromtimestamp(now, MINSK).date().isoformat()


def next_time(c, s, now):
    retry = c.execute('SELECT min(retry) FROM registry_queue WHERE pending=1').fetchone()[0]
    lists = max(s.get('list_retry',0),min(s['scan_due'],s.get('quick_due',s['scan_due'])))
    return max(now,min(lists,retry) if retry is not None else lists,s['next_request'],blocked_until())


def detail(c, url, root, now, save):
    if text(root, 'documents_id') != url.split('/')[-2] or text(root, 'nsps') != '1':
        raise ValueError('Идентификатор или тип карточки не совпадает')
    data = parse_detail(root)
    if not any(f['label'] in ('Наименование объекта оценки соответствия','Идентификатор объекта оценки соответствия','Наименование единицы объекта оценки соответствия') for f in data['fields']):
        raise ValueError('Пустая карточка без объекта или идентификатора. Исходная запись сохранена')
    old = c.execute('SELECT data FROM cert_registry_documents WHERE url=?', (url,)).fetchone()
    try:
        different = old and json.loads(old[0]) != {k:v for k,v in data.items() if k!='raw_xml'}
    except ValueError:
        different = True
    if different:
        try:
            quality.history(c,url,now,'Карточка',json.loads(old[0]),data)
        except (ValueError,TypeError,AttributeError,KeyError):
            quality.event(c,now,'Восстановлена повреждённая карточка')
    if not old or different:
        save(c,url,data,now)
    else:
        c.execute('UPDATE cert_registry_documents SET updated=? WHERE url=?',(datetime.fromtimestamp(now,timezone.utc).isoformat(),url))
        c.execute('UPDATE cert_registry_raw_xml SET raw_xml=? WHERE url=? AND raw_xml<>?',(data['raw_xml'],url,data['raw_xml']))
    c.execute("""UPDATE registry_queue SET checked=?, code=?, begins=?, expires=?, pending=0,
                 retry=0, urgent=0, failures=0, error='', changed=CASE WHEN ? THEN ? ELSE changed END WHERE url=?""",
              (now, *status(root.find('certdecltr_ConformityDocDetails')), bool(different), now, url))
    return not old


def tick(db, save, fetch, hours, limit, manual=False, clock=time.time):
    now = clock()
    with db() as c:
        s = load(c)
        if 'quick_due' not in s:
            s['quick_due']=now+6*3600
            if s.get('last_scan'):
                s['first_scan']=s['last_scan']
            store(c,s)
        if not maintenance(c,s,now):
            store(c,s)
            return s['next_request'],s['message']
        store(c,s)
        quality.sample_size(c,now)
        if manual:
            if s['scan_due']>now:
                s['force_next']=True
            else:
                s['force_all']=True
                store(c,s)
        if manual and s['scan_due'] > now:
            s['scan_due'] = 0
            store(c, s)
        due = next_time(c, s, now)
        if due > now:
            return due, s['message']
        previous_slot=s.get('slot',0)
        endpoint, url, quick = work(c, s, now)
        op = "detail" if url else ("quick" if quick else "list")
        if not endpoint:
            return next_time(c, s, now), s['message']
        # Reserve the slot before network I/O, even if the process is restarted.
        s['next_request'] = now+s['interval']
        store(c, s)
    try:
        root = fetch(endpoint)
        now = clock()
        with db() as c:
            headers = root.attrib.pop('_observed',None)
            if headers:
                s['headers_'+('detail' if url else 'list')] = headers
            if url:
                if detail(c, url, root, now, save):
                    op='first'
                    s['downloaded'] += 1
                s['message'] = 'Карточка сохранена'
            else:
                scan(c, s, root, now, limit, hours, quick)
                s.update(list_retry=0,list_errors=0,list_fault='')
            if not quick and not s.get('list_fault') and s['scan_due'] > now and not c.execute(
                    'SELECT 1 FROM registry_queue WHERE pending=1 LIMIT 1').fetchone():
                if not s['warning']:
                    s['last_sync'] = now
                    s['message'] = 'Синхронизация завершена'
                else:
                    s['message'] = 'Синхронизация частичная'
            s['last_ok'] = now
            record(c,s,now,'ok',op)
            store(c, s)
    except RateLimited:
        with db() as c:
            s = load(c)
            s['slot']=previous_slot
            record(c,s,clock(),'429',op)
            quality.event(c,clock(),'HTTP 429 · '+op)
            pause = max(blocked_until(),clock()+900*2**(s['strikes']-1))
            s.update(next_request=pause,message='HTTP 429. Автоматическая пауза до '+stamp(pause))
            store(c,s)
    except Exception as exc:
        with db() as c:
            s = load(c)
            record(c,s,clock(),'error',op)
            s['message'] = f'Ошибка {type(exc).__name__}: {str(exc)[:180]}'
            quality.event(c,clock(),(url or op)+' · '+s['message'])
            if url:
                is_missing = 'HTTP Error 404' in str(exc)
                delay = 7*DAY if is_missing else 3600
                c.execute('UPDATE registry_queue SET retry=?+min(82800,3600*failures*failures),failures=failures+1,error=? WHERE url=?',
                          (clock()+delay, ('Источник вернул HTTP 404. Документ недоступен; отмена не установлена.' if is_missing else s['message']),url))
            else:
                errors = min(5,s.get('list_errors',0)+1)
                s.update(list_errors=errors,list_retry=clock()+min(3600,300*2**(errors-1)),
                         list_fault=s['message'])
            if not isinstance(exc, ValueError):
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
    eta = estimate(c,now,due,missing,s,stamp)
    extra = counters(c,now)+quality.metrics(c,s,now,stamp)
    if eta.startswith('около '):
        from datetime import datetime as DateTime
        target=DateTime.strptime(eta[6:],'%d.%m.%Y %H:%M:%S').replace(tzinfo=MINSK)
        extra.append(('Осталось дней',round(max(0,target.timestamp()-now)/DAY,1)))
    if s.get('list_fault'):
        extra.append(('Повтор страницы '+stamp(s['list_retry']),s['list_fault']))
    if (pending or s['scan_due']<=now) and now-max(s['last_ok'],s['started'])>6*3600:
        extra.append(('Нет прогресса более 6 часов','Проверьте доступность реестра'))
    extra.extend([('Проверка новых записей',stamp(s.get('last_quick'))),
                  ('SQLite · проверка целостности',s.get('integrity','ожидается')),
                  ('Заголовки списка / карточки',s.get('headers_list','—')+' / '+s.get('headers_detail','—')),
                  ('Поля списка БелГИСС',s.get('tags','ожидается'))])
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
    ] + extra, s['warning'], s['message']
