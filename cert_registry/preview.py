"""Convert only explicitly labelled listing values into a preliminary card."""
import json
import re
from datetime import datetime, timezone
from xml.etree import ElementTree as ET


def flat(node):
    def descend(value, key):
        if isinstance(value, dict):
            for name, child in value.items():
                yield from descend(child, key + name.casefold().replace('_',''))
        elif isinstance(value, list):
            for child in value:
                yield from descend(child, key)
        elif isinstance(value, ET.Element):
            for child in value:
                tag = child.tag.rsplit('}',1)[-1].casefold().replace('_','')
                yield from descend(child, key + (tag if tag != 'item' else ''))
            if value.text and value.text.strip():
                raw = value.text.strip()
                if raw.startswith(('[','{')):
                    try:
                        yield from descend(json.loads(raw),key)
                        return
                    except ValueError:
                        pass
                yield key, raw
        elif value is not None:
            yield key, str(value)
    yield from descend(node,'')


def listing_data(entry, code, start, end):
    fields = []
    dates = ['', '']
    def add(label,value,section='Сведения об объекте оценки соответствия'):
        field = dict(label=label,value=value,section=section)
        if field not in fields:
            fields.append(field)
    for key,value in flat(entry):
        if key in ('docid','certdecltrdocid','docnumber','registrationnumber','certdecltrregistrationnumber'):
            add('Регистрационный номер',value,'Сведения о документе')
        elif key.endswith(('productname','productnames')):
            add('Наименование объекта оценки соответствия',value)
        elif key.endswith(('technicalregulationobjectkindname','objectkindname')):
            add('Наименование вида объекта оценки соответствия',value)
        elif 'manufacturer' in key and key.endswith(('name','names','manufacturer','manufacturers')):
            add('Наименование хозяйствующего субъекта',value,'Изготовитель')
        elif key.endswith('docstartdate'):
            dates[0] = value
        elif key.endswith('docvaliditydate'):
            dates[1] = value
    if code:
        add('Статус действия сертификата (декларации)',f'({code})','Сведения о документе')
    return dict(fields=fields, headings=dates, period=[start,end])


def index_preview(c, url, seen, entry, info):
    from search import index_card
    from models import index_document
    data = listing_data(entry,*info)
    index_document(c,url,data)
    index_card(c,url,datetime.fromtimestamp(seen or 0,timezone.utc).isoformat(),data,preview=True)


def migrate(c):
    # The original XML, queue cursor and full cards are never replaced during migration.
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='registry_requests'").fetchone():
        return
    if not c.connection.in_transaction:
        c.execute('BEGIN IMMEDIATE')
    c.execute('ALTER TABLE registry_queue ADD COLUMN urgent REAL DEFAULT 0')
    c.execute('ALTER TABLE registry_queue ADD COLUMN failures INTEGER DEFAULT 0')
    c.execute('CREATE TABLE registry_requests(ts REAL, result TEXT, spacing INTEGER, operation TEXT)')
    c.execute('CREATE INDEX request_time ON registry_requests(ts)')
    rows = c.connection.execute("""SELECT url,seen,listing,code,begins,expires FROM registry_queue
                                   WHERE checked=0 AND listing IS NOT NULL""")
    for url,seen,xml,*info in rows:
        try:
            index_preview(c,url,seen,ET.fromstring(xml),info)
        except (ET.ParseError,ValueError,RecursionError):
            c.execute("UPDATE registry_queue SET error='Повреждена строка списка',pending=1 WHERE url=?",(url,))


def promote(c, identifier, now):
    from collector import BASE
    if not re.fullmatch('[0-9]{1,24}',identifier):
        return False
    c.execute("""UPDATE registry_queue SET urgent=CASE WHEN urgent=0 THEN ? ELSE urgent END
                 WHERE url=? AND checked=0 AND pending=1""",(now,BASE+identifier+'/view'))
    return c.rowcount == 1

