"""Compact, transactional search projection for complete certificates."""
import json
import re
import unicodedata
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


def model_norm(s):
    value = unicodedata.normalize('NFKC', s).casefold()
    return ''.join(ch for ch in value if not ch.isspace() and ch not in '-‐‑‒–—−./_')


def fold(s):
    return ' '.join(s.casefold().split()).replace('ё','е')


def model_in_names(names):
    # Keep separate product names apart even when punctuation is ignored.
    return '\n'.join(model_norm(part) for part in re.split(r'[\n,;]+', names or ''))


def project(data):
    ids = (values(data,'Идентификатор объекта оценки соответствия')
           + values(data,'Заводской номер единичного изделия или обозначение у группы одинаковых единиц продукции')
           + values(data,EXTRA)
           + values(data,'Иные сведения о единице объекта оценки соответствия, обеспечивающие ее идентификацию'))
    makers = values(data,'Наименование хозяйствующего субъекта','Изготовитель')
    products = values(data,NAME) + values(data,'Наименование единицы объекта оценки соответствия') + values(data,EXTRA)
    return dict(model='\n'.join(map(model_norm,ids)), manufacturer='\n'.join(map(norm,makers)),
                category=' '.join(k for k,v in STEMS.items() if any(v in fold(p) for p in products)),
                kind=fold(' '.join(values(data,KIND))), name='\n'.join(map(fold,values(data,NAME))))


def matches(data, model='', category='', manufacturer=''):
    p = project(data)
    needle = model_norm(model)
    return ((not model or (bool(needle) and (needle in p['model'] or needle in model_in_names(p['name']))))
            and norm(manufacturer) in p['manufacturer']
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


def index_card(c,url,updated,data,preview=False):
    p = project(data)
    number = norm(' '.join(values(data,'Регистрационный номер')))
    registered, valid_to = (data.get('headings',[])+['',''])[:2]
    code,start,end = dates(data)
    if preview:
        starts,ends = data['period']
        start = max(start,starts or '')
        end = min(filter(None,[end,ends]),default='')
    c.execute('INSERT OR REPLACE INTO registry_catalog VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
              (url,updated,p['model'],p['manufacturer'],p['category'],p['kind'],p['name'],
               code,start,end,number,valid_date(registered),valid_date(valid_to),
               json.dumps(data,ensure_ascii=False) if preview else None,model_in_names(p['name'])))


def prepare(c):
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='registry_catalog'").fetchone():
        if not c.execute("SELECT 1 FROM pragma_table_info('registry_catalog') WHERE name='name_model'").fetchone():
            c.execute('BEGIN IMMEDIATE')
            if not c.execute("SELECT 1 FROM pragma_table_info('registry_catalog') WHERE name='name_model'").fetchone():
                c.execute("ALTER TABLE registry_catalog ADD COLUMN name_model TEXT NOT NULL DEFAULT ''")
                c.connection.create_function('model_in_names',1,model_in_names)
                c.execute("UPDATE registry_catalog SET name_model=model_in_names(name) WHERE name<>''")
            c.connection.commit()
        return
    c.execute('BEGIN IMMEDIATE')
    c.execute("""CREATE TABLE IF NOT EXISTS registry_catalog(
        url TEXT PRIMARY KEY, updated TEXT, model TEXT, manufacturer TEXT, category TEXT,
        kind TEXT, name TEXT, code TEXT, begins TEXT, expires TEXT, number TEXT,
        registered TEXT, valid_to TEXT, preview TEXT, name_model TEXT NOT NULL DEFAULT '')""")
    c.execute("""CREATE TRIGGER IF NOT EXISTS clear_catalog AFTER DELETE ON cert_registry_documents
                 BEGIN DELETE FROM registry_catalog WHERE url=OLD.url; END""")
    for url,updated,raw in c.connection.execute('SELECT url,updated,data FROM cert_registry_documents'):
        try:
            index_card(c,url,updated,json.loads(raw))
        except (ValueError,TypeError,AttributeError,KeyError):
            print('Ошибка индексации карточки',url,flush=True)
    c.execute('DROP TABLE IF EXISTS registry_search')
    c.execute('CREATE INDEX IF NOT EXISTS catalog_order ON registry_catalog(updated DESC,url)')
    c.execute('CREATE INDEX IF NOT EXISTS search_kind ON registry_catalog(kind)')
    c.execute('CREATE INDEX IF NOT EXISTS catalog_priority ON registry_catalog(url,registered,kind)')
    c.connection.commit()


STATE = """CASE
 WHEN s.preview IS NULL AND q.pending=1 AND (q.changed>q.checked OR q.error<>'' OR (q.code<>'' AND q.code<>s.code)) THEN 'unknown'
 WHEN s.code IN ('03','inactive') OR s.begins>:today OR (s.expires<>'' AND s.expires<:today) THEN 'inactive'
 WHEN s.code='01' THEN 'active' ELSE 'unknown' END"""


def query(c, filters, page, today):
    args = {'today':today, 'model':''}
    clauses = []
    for key in ('model','manufacturer','kind','name','category','number'):
        value = filters.get(key,'')
        if value:
            args[key] = model_norm(value) if key=='model' else norm(value) if key in ('manufacturer','number') else fold(value)
            if not args[key] or (key=='category' and value not in STEMS):
                clauses.append('0')
            elif key=='model':
                clauses.append('(instr(s.model,:model)>0 OR instr(s.name_model,:model)>0)')
            else:
                clauses.append(f'instr(s.{key}, :{key})>0')
    if filters.get('brand'):
        args['brand']=fold(filters['brand'])
        clauses.append('EXISTS (SELECT 1 FROM document_brands b WHERE b.url=s.url AND instr(b.token,:brand)>0)')
    if filters.get('identifier'):
        args['identifier']=norm(filters['identifier'])
        clauses.append('EXISTS (SELECT 1 FROM object_ids i WHERE i.url=s.url AND instr(i.content,:identifier)>0)' if args['identifier'] else '0')
    for key in ('registered','valid_to'):
        if filters.get(key):
            clauses.append(f's.{key}=:{key}')
            args[key] = valid_date(filters[key]) or '-'
    if filters.get('scope') in ('full','preview'):
        clauses.append('s.preview IS NULL' if filters['scope']=='full' else 's.preview IS NOT NULL')
    source = ' FROM registry_catalog s'
    if filters.get('status') or filters.get('scope')=='errors':
        source += ' LEFT JOIN registry_queue q USING(url)'
    if filters.get('scope')=='errors':
        clauses.append("q.error<>''")
    if filters.get('status'):
        clauses.append(STATE+'=:status')
        args['status'] = filters['status']
    where = ' WHERE '+' AND '.join(clauses) if clauses else ''
    total = c.execute('SELECT count(*)'+source+where,args).fetchone()[0]
    pages = max(1,(total+SIZE-1)//SIZE)
    page = min(pages,max(1,page))
    args.update(skip=(page-1)*SIZE, size=SIZE)
    sql = f"""WITH chosen AS (
        SELECT s.url {source}{where} ORDER BY s.updated DESC,s.url LIMIT :size OFFSET :skip)
        SELECT s.url,s.updated,coalesce(s.preview,d.data),q.pending,{STATE},s.preview IS NOT NULL,q.urgent,q.error,q.seen,q.retry,
               (:model<>'' AND instr(s.name_model,:model)>0)
        FROM chosen LEFT JOIN cert_registry_documents d USING(url)
        JOIN registry_catalog s USING(url) LEFT JOIN registry_queue q USING(url)
        ORDER BY s.updated DESC,s.url"""
    return total,pages,page,c.execute(sql,args).fetchall()
