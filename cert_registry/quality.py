"""Local verification, observation history and adaptive page scheduling."""
import hashlib
import html
import json
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from xml.etree import ElementTree as ET

DAY = 86400


def initialize(c):
    c.execute("""CREATE TABLE IF NOT EXISTS registry_history(
        id INTEGER PRIMARY KEY, url TEXT, observed REAL, source TEXT, diff TEXT)""")
    c.execute('CREATE INDEX IF NOT EXISTS history_url ON registry_history(url,id DESC)')
    c.execute('CREATE TABLE IF NOT EXISTS registry_events(id INTEGER PRIMARY KEY, ts REAL, message TEXT)')
    c.execute('CREATE TABLE IF NOT EXISTS registry_pages(term INTEGER,page INTEGER,due REAL,PRIMARY KEY(term,page))')
    c.execute('CREATE TABLE IF NOT EXISTS registry_sizes(day INTEGER PRIMARY KEY, size INTEGER)')
    c.execute('CREATE TABLE IF NOT EXISTS registry_digest(url TEXT PRIMARY KEY, checksum BLOB)')
    c.execute('CREATE TABLE IF NOT EXISTS registry_alert(id INTEGER PRIMARY KEY, sent REAL, attempt REAL)')


def checksum(xml):
    return hashlib.sha256(xml.encode('utf8')).digest()


def event(c,now,message):
    c.execute('INSERT INTO registry_events(ts,message) VALUES(?,?)',(now,message[:360]))
    c.execute('DELETE FROM registry_events WHERE id<=(SELECT max(id)-100 FROM registry_events)')


def fields(data):
    out = {}
    for item in data.get('fields',[]):
        out.setdefault(item['label'],set()).add(item['value'])
    for k,v in zip(('Начало действия','Срок действия'),data.get('headings',[])):
        if v:
            out[k]={v}
    return out


def history(c,url,now,source,old,new):
    a,b=fields(old),fields(new)
    diff = {k:[sorted(a.get(k,set())-b.get(k,set())),sorted(b.get(k,set())-a.get(k,set()))]
            for k in sorted(a.keys()|b.keys()) if a.get(k)!=b.get(k)}
    if diff:
        c.execute('INSERT INTO registry_history(url,observed,source,diff) VALUES(?,?,?,?)',
                  (url,now,source,json.dumps(diff,ensure_ascii=False)))


def listing_history(c,url,now,raw,new,status):
    from preview import listing_data
    try:
        old=ET.fromstring(raw)
    except ET.ParseError:
        event(c,now,'Повреждён исходный XML списка. Строка восстановлена.')
        return
    history(c,url,now,'Список',listing_data(old,*status(old)),listing_data(new,*status(new)))


def render_history(c,url,stamp):
    e=html.escape
    rows=c.execute('SELECT observed,source,diff FROM registry_history WHERE url=? ORDER BY id DESC LIMIT 20',(url,))
    items=[]
    for ts,source,raw in rows:
        parts=[]
        for key,(removed,added) in json.loads(raw).items():
            parts.append('<p><b>'+e(key)+'</b><br>Было: '+e(' · '.join(removed) or '—')+
                         '<br>Стало: '+e(' · '.join(added) or '—')+'</p>')
        items.append('<h4>'+stamp(ts)+' · '+e(source)+'</h4>'+''.join(parts))
    if not items:
        return ''
    return '<details><summary>История изменений · последние 20 проверок с изменениями</summary>'+''.join(items)+'</details>'


def validate_list(c,s,now,root,entries,term,page):
    tags={x.tag for entry in entries for x in entry.iter()}
    if entries and 'documents_id' not in tags:
        raise ValueError('Изменилась структура списка. Отсутствует documents_id')
    if entries and not any(k.endswith(('ProductName','DocId','DocStatusCode')) for k in tags):
        if s.get('known_fields'):
            raise ValueError('Изменилась структура списка. Нет номера, названия и статуса')
    keys = [field for field in ('DocId','ProductName','DocStartDate','DocStatusCode','Manufacturer')
            if any(k.endswith(field) for k in tags)]
    if entries:
        lost=set(s.get('known_fields',[]))-set(keys)
        if lost:
            msg='В выдаче отсутствуют поля: '+', '.join(sorted(lost))
            if s.get('schema_warning')!=msg:
                event(c,now,msg)
            s['schema_warning']=msg
            if not keys or ('DocStatusCode' in lost and 'DocId' in lost):
                raise ValueError(msg)
        else:
            s['schema_warning']=''
        s['known_fields']=sorted(set(keys)|set(s.get('known_fields',[])))
    if page!=1:
        return
    total=root.findtext('_meta/totalCount')
    if not (total or '').isdecimal():
        return
    total=int(total)
    old=s.setdefault('totals',{}).get(str(term))
    if old!=total:
        c.execute('DELETE FROM registry_pages WHERE term=?',(term,))
    if old and total < old*.75:
        msg=f'Число результатов сократилось с {old} до {total}. Документы сохранены.'
        event(c,now,msg)
        s['drop_warning']=msg
        s['drop_until']=now+7*DAY
        s['suspect']=True
    s['totals'][str(term)]=total


def page_due(info,now):
    if not info:
        return now
    today=datetime.fromtimestamp(now,ZoneInfo('Europe/Minsk')).date()
    cutoff=(today-timedelta(days=365)).isoformat()
    recent=False
    for code,start,end in info:
        if not (end and end<today.isoformat()) and code!='03':
            return now
        if not end or end>=cutoff:
            recent=True
    return now+(7 if recent else 30)*DAY


def next_page(c,s,now,term,page,pages,limit):
    if s.get('force_all') or s.get('suspect') or not s.get('last_complete'):
        return page
    # Keep one page on each side of an active block, including unknown pages.
    due=dict(c.execute('SELECT page,due FROM registry_pages WHERE term=?',(term,)))
    while page<pages and s['count']+100<limit and all(due.get(n,0)>now for n in (page-1,page,page+1)):
        s['count']+=100
        s['skipped']=s.get('skipped',0)+1
        page+=1
    return page


def size(c):
    return c.execute('PRAGMA page_count').fetchone()[0]*c.execute('PRAGMA page_size').fetchone()[0]


def sample_size(c,now):
    day=int(now//DAY)
    c.execute('INSERT OR IGNORE INTO registry_sizes VALUES(?,?)',(day,size(c)))
    c.execute('DELETE FROM registry_sizes WHERE day<?',(day-30,))


def metrics(c,s,now,stamp):
    current=size(c)
    first=c.execute('SELECT day,size FROM registry_sizes ORDER BY day LIMIT 1').fetchone()
    out=[('Размер SQLite без WAL',f'{current/1048576:.2f} МБ'),
         ('История · сохранено изменений',c.execute('SELECT count(*) FROM registry_history').fetchone()[0]),
         ('Ошибки перестроения поиска',c.execute('SELECT count(*) FROM registry_model_reindex_errors').fetchone()[0]),
         ('Пропущено архивных страниц в проходе',s.get('skipped',0))]
    if first:
        out.append(('Рост за '+str(int(now//DAY)-first[0])+' дн.',f'{(current-first[1])/1048576:+.2f} МБ'))
    if s.get('drop_until',0)>now:
        out.append(('Проверка количества',s['drop_warning']))
    if s.get('schema_warning'):
        out.append(('Формат выдачи',s['schema_warning']))
    for ts,msg in c.execute('SELECT ts,message FROM registry_events ORDER BY id DESC LIMIT 5'):
        out.append((stamp(ts),msg))
    return out

