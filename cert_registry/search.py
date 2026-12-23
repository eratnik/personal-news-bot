"""Compact, transactional search projection for complete certificates."""
import json
import re
from registry_sync import valid_date

SIZE = 20
STEMS = {'fridge':'холодиль', 'freezer':'морозиль', 'washer':'стираль'}
KIND = 'Наименование вида объекта оценки соответствия'
STATUS = 'Статус действия сертификата (декларации)'
NAME = 'Наименование объекта оценки соответствия'
EXTRA = 'Иные сведения об объекте оценки соответствия, обеспечивающие его идентификацию'


def values(data, label, section=None):
    key = label.casefold().replace('e','е')
    return [x['value'] for x in data.get('fields', [])
            if x.get('label','').strip().casefold().replace('e','е') == key
            and x.get('value') and (section is None or x.get('section','').strip() == section)]


def norm(s):
    return re.sub(r'[^\w]+', '', s.casefold())


def fold(s):
    return ' '.join(s.casefold().split()).replace('ё','е')


def project(data):
    ids = (values(data,'Идентификатор объекта оценки соответствия')
           + values(data,'Заводской номер единичного изделия или обозначение у группы одинаковых единиц продукции')
           + values(data,EXTRA)
           + values(data,'Иные сведения о единице объекта оценки соответствия, обеспечивающие ее идентификацию'))
    makers = values(data,'Наименование хозяйствующего субъекта','Изготовитель')
    products = values(data,NAME) + values(data,'Наименование единицы объекта оценки соответствия') + values(data,EXTRA)
    return dict(model='\n'.join(map(norm,ids)), manufacturer='\n'.join(map(norm,makers)),
                category=' '.join(k for k,v in STEMS.items() if any(v in fold(p) for p in products)),
                kind=fold(' '.join(values(data,KIND))), name='\n'.join(map(fold,values(data,NAME))))


def matches(data, model='', category='', manufacturer=''):
    p = project(data)
    return (norm(model) in p['model'] and norm(manufacturer) in p['manufacturer']
            and (not category or category in p['category'].split()))


def dates(data):
    raw = (values(data,STATUS) or [''])[0].split(', примечание')[0]
    code = re.match(r'\((\d+)\)',raw)
    start, end = (list(data.get('headings') or [])+['',''])[:2]
    starts, ends = [start], [end]
    for key, val in re.findall(r', (с|по) ([^,]+)',raw):
        (starts if key=='с' else ends).append(val)
    starts = [valid_date(x) for x in starts if x]
    ends = [valid_date(x) for x in ends if x]
    if '' in starts+ends:
        return '', '', ''
    if 'прекращён' in raw.casefold() or 'приостановлен' in raw.casefold():
        return 'inactive', '', ''
    return code[1].zfill(2) if code else '', max(starts,default=''), min(ends,default='')


def index_card(c,url,updated,data):
    p = project(data)
    c.execute('INSERT OR REPLACE INTO registry_search VALUES(?,?,?,?,?,?,?,?,?,?)',
              (url,updated,p['model'],p['manufacturer'],p['category'],p['kind'],p['name'],*dates(data)))


def prepare(c):
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='registry_search'").fetchone():
        return
    c.execute('BEGIN IMMEDIATE')
    c.execute("""CREATE TABLE IF NOT EXISTS registry_search(
        url TEXT PRIMARY KEY REFERENCES cert_registry_documents(url) ON DELETE CASCADE,
        updated TEXT, model TEXT, manufacturer TEXT, category TEXT, kind TEXT, name TEXT,
        code TEXT, begins TEXT, expires TEXT)""")
    for url,updated,raw in c.connection.execute('SELECT url,updated,data FROM cert_registry_documents'):
        try:
            index_card(c,url,updated,json.loads(raw))
        except (ValueError,TypeError,AttributeError,KeyError):
            print('Ошибка индексации карточки',url,flush=True)
    c.execute('CREATE INDEX IF NOT EXISTS search_order ON registry_search(updated DESC,url)')
    c.execute('CREATE INDEX IF NOT EXISTS search_kind ON registry_search(kind)')
    c.connection.commit()


STATE = """CASE
 WHEN q.pending=1 AND (q.changed>q.checked OR q.error<>'' OR (q.code<>'' AND q.code<>s.code)) THEN 'unknown'
 WHEN s.code IN ('03','inactive') OR s.begins>:today OR (s.expires<>'' AND s.expires<:today) THEN 'inactive'
 WHEN s.code='01' THEN 'active' ELSE 'unknown' END"""


def query(c, filters, page, today):
    args = {'today':today}
    clauses = []
    for key in ('model','manufacturer','kind','name','category'):
        value = filters.get(key,'')
        if value:
            args[key] = norm(value) if key in ('model','manufacturer') else fold(value)
            if not args[key] or (key=='category' and value not in STEMS):
                clauses.append('0')
            else:
                clauses.append(f'instr(s.{key}, :{key})>0')
    source = ' FROM registry_search s'
    if filters.get('status'):
        source += ' LEFT JOIN registry_queue q USING(url)'
        clauses.append(STATE+'=:status')
        args['status'] = filters['status']
    where = ' WHERE '+' AND '.join(clauses) if clauses else ''
    total = c.execute('SELECT count(*)'+source+where,args).fetchone()[0]
    pages = max(1,(total+SIZE-1)//SIZE)
    page = min(pages,max(1,page))
    args.update(skip=(page-1)*SIZE, size=SIZE)
    sql = f"""WITH chosen AS (
        SELECT s.url {source}{where} ORDER BY s.updated DESC,s.url LIMIT :size OFFSET :skip)
        SELECT d.url,d.updated,d.data,q.pending,{STATE}
        FROM chosen JOIN cert_registry_documents d USING(url)
        JOIN registry_search s USING(url) LEFT JOIN registry_queue q USING(url)
        ORDER BY d.updated DESC,d.url"""
    return total,pages,page,c.execute(sql,args).fetchall()
