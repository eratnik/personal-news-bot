"""Conservative model mentions. Never assert applicability from a textual hit."""
import html
import json
import re
from bisect import bisect_left
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

from collector import text
from search import KIND, NAME, STATE, values, norm, model_norm, fold
from registry_sync import stamp_iso, stamp

TYPES = {'series':'Серийное производство','batch':'Партия продукции',
         'unit':'Единичное изделие','unknown':'Требуется уточнение'}
BRAND = re.compile(r'(?<!\w)(?:торгов\w*\s+маро?к\w*|товарн\w*\s+знак\w*|бренд\w*|марки|марка|марок|тм|trademark|brand)\b\s*[:–-]?\s*',re.I)
LABEL = re.compile(r"""[«"“„']([^»"”“']{1,60})[»"”“']|([\w][\w.&+‐‑–-]{0,59})""")
MORE = re.compile(r'\s*(?:[,;/]|\bи\b)\s*')
IDENTIFIER = 'Идентификатор объекта оценки соответствия'
SERIAL = re.compile(r'(?:серийн\w*|заводск\w*)\s*(?:номер\w*|№|N)|\bS/N\b',re.I)
TOKEN = re.compile(r'(?<![\w/-])[\w]+(?:[./‐‑–-][\w]+)*(?![\w/-])')
MARKER = re.compile(r'\b(?:модел\w*|model|тип)\s*[:№]?\s*$',re.I)
MODEL_MARKER = re.compile(r'(?i)\b(?:модел(?:ь|и|ей|ях|я|ям|ями)?|models?)\s*[:№]?\s*')
MODEL_WORDS = re.compile(r'^[\w*?\[\]{}./_+‐‑‒–—−-]+(?:\s+[\w*?\[\]{}./_+‐‑‒–—−-]+){0,3}$', re.UNICODE)


def scope(data):
    kind=' '.join(values(data,KIND)).casefold()
    names=' '.join(values(data,NAME))
    kinds=set()
    if 'парти' in kind or values(data,'Размер партии'):
        kinds.add('batch')
    if 'серийн' in kind and not SERIAL.search(kind):
        kinds.add('series')
    if 'единичн' in kind:
        kinds.add('unit')
    if len(kinds)==1:
        return next(iter(kinds)),'Вид объекта или размер партии из карточки'
    if not kinds and not kind and len(serials(names))==1 and len(mentions(names))==1 and re.search(r'\b1\s*шт\b',names,re.I):
        return 'unit','Предположение по серийному номеру и количеству. Сверьте карточку'
    return 'unknown','Вид объекта не определён однозначно'


def brands(line):
    found={}
    for marker in BRAND.finditer(line):
        pos=marker.end()
        while True:
            match=LABEL.match(line,pos)
            if not match:
                break
            value=' '.join((match[1] or match[2]).split()).strip(' .')
            if not value or not any(x.isalpha() for x in value) or fold(value) in {
                    'модель','моделей','модели','и','продукции','марки','тип','артикул','товарный','торговой','тм'}:
                break
            found.setdefault(fold(value),value)
            sep=MORE.match(line,match.end())
            if not sep:
                break
            pos=sep.end()
            if line[pos:pos+1] not in ('«','"','“','„',"'"):
                if not re.search(r'марок|брендов|знаков|марки',marker[0],re.I) or not re.match(r'[A-ZА-ЯЁ][A-Za-zА-Яа-яЁё-]{1,39}(?=[,;/ ]|$)',line[pos:]):
                    break
    return set(found.values())


def index_facets(c,url,data):
    ids=values(data,IDENTIFIER)
    c.execute('INSERT OR REPLACE INTO object_ids VALUES(?,?)',(url,'\n'.join(map(norm,ids))))
    found={}
    for line in ids+values(data,NAME)+values(data,'Наименование единицы объекта оценки соответствия'):
        for label in sorted(brands(line)):
            found.setdefault(fold(label),label)
    c.execute('DELETE FROM document_brands WHERE url=?',(url,))
    c.executemany('INSERT INTO document_brands VALUES(?,?,?)',((url,k,v) for k,v in found.items()))


def suggestions(c):
    return [row[0] for row in c.execute('SELECT min(label) FROM document_brands GROUP BY token ORDER BY token')]


def brand_list(labels):
    return '<datalist id="brands">'+''.join(f'<option value="{html.escape(v)}"></option>' for v in labels)+'</datalist>'


def only(items):
    return next(iter(items)) if len(items)==1 else ''


def serials(line):
    found=[]
    for marker in SERIAL.finditer(line):
        match=re.match(r'[\s:№#-]*([\w./-]*\d[\w./-]*)',line[marker.end():],re.I)
        if match:
            found.append((marker.start(),match[1].rstrip('./-')))
    return found


def explicit_mentions(line):
    found = []
    for marker in MODEL_MARKER.finditer(line):
        tail = re.split(r'(?i)\s+(?:где|класс|серийн\w*|артикул\w*|тип|вместо)\b|[;\n]', line[marker.end():], maxsplit=1)[0]
        parts = []
        begin = 0
        for separator in re.finditer(r',|\s+и\s+', tail, re.I):
            parts.append((begin, tail[begin:separator.start()]))
            begin = separator.end()
        parts.append((begin, tail[begin:]))
        for start, part in parts:
            raw = part.strip(' \t:«»"\'')
            if (len(raw) <= 70 and MODEL_WORDS.fullmatch(raw) and any(ch.isdigit() for ch in raw)
                    and any(ch.isalpha() for ch in raw)):
                offset = marker.end() + start + len(part) - len(part.lstrip(' \t:«»"\''))
                found.append((offset, raw))
    return found


def overlap_test(spans):
    ordered = sorted((start,end) for start,end,*_ in spans)
    starts = [start for start,_ in ordered]
    maximums = []
    current = -1
    for _,end in ordered:
        current = max(current,end)
        maximums.append(current)
    def overlaps(start,end):
        index = bisect_left(starts,end)-1
        return index >= 0 and maximums[index] > start
    return overlaps


def mentions(line):
    found=explicit_mentions(line)
    overlaps_explicit=overlap_test((pos,pos+len(value)) for pos,value in found)
    for match in TOKEN.finditer(line):
        code=match[0]
        if not (3<=len(code)<=70 and any(ch.isdigit() for ch in code)):
            continue
        before=line[max(0,match.start()-50):match.start()]
        if re.search(r'(?:номер\w*|№|s/n|гост|стб|серийн\w*|EN|IEC|протокол\w*)\s*[:№#-]?\s*$',before,re.I):
            continue
        marked=bool(MARKER.search(before))
        if not marked and not (any(ch.isalpha() for ch in code) and len(code)>=4 and
                               sum(ch.isdigit() for ch in code)>=2):
            continue
        if re.fullmatch(r'\d+(?:л|кг|шт|вт|квт|мм|см|гц|в|квтч|дб|об|rpm|kg|w|v)',code,re.I):
            continue
        if re.search(r'(?:XXX|ХХХ)',code,re.I) or re.match(r'\d{1,2}\.\d{1,2}\.\d{4}$',code):
            continue
        if not overlaps_explicit(match.start(),match.end()):
            found.append((match.start(),code))
    return found


def groups(data,raw):
    """Keep unit identifiers with their own serial and product, never cross products."""
    if raw:
        try:
            root=ET.fromstring(raw)
            products=root.findall('certdecltr_ConformityDocDetails/TechnicalRegulationObjectDetails/ProductDetails/item')
        except ET.ParseError:
            products=[]
        if products:
            for product in products:
                lines=[text(product,'ProductName')]+[' '.join(x.itertext()) for x in product.findall('ProductId/item')]
                lines.extend(text(product,k) for k in ('ProductText','AdditionalInfoText'))
                product_brand=only(brands(' '.join(lines)))
                yield lines,product_brand,False
                for unit in product.findall('ProductInstanceDetails/item'):
                    unit_lines=[text(unit,k) for k in ('ProductName','ProductInstanceId','ProductText')]
                    yield unit_lines,only(brands(' '.join(unit_lines))|({product_brand} if product_brand else set())),True
            return
    for field in data.get('fields',[]):
        if field['label'] in (NAME,'Идентификатор объекта оценки соответствия',
                              'Заводской номер единичного изделия или обозначение у группы одинаковых единиц продукции'):
            yield [field['value']],'',False


def extract(data,raw):
    makers=set(values(data,'Наименование хозяйствующего субъекта','Изготовитель'))
    maker=only(makers)
    if re.search(r'[;\n]|(?:ltd\.?|s\.p\.a\.?|ооо|inc\.?|gmbh)\s*,\s*\S',maker,re.I):
        maker=''
    for lines,parent,unit in groups(data,raw):
        all_codes={norm(code) for line in lines for _,code in mentions(line)}
        unit_serials={v for line in lines for _,v in serials(line)}
        for line in lines:
            local=brands(line)
            brand=only(local) if local else parent
            for part in line.split(';'):
                part_brand=only(brands(part)) or brand
                hits=mentions(part)
                numbers=serials(part)
                for pos,code in hits:
                    serial=''
                    if len(hits)==1 and len(numbers)==1:
                        serial=numbers[0][1]
                    elif unit and len(all_codes)==1 and len(unit_serials)==1:
                        serial=only(unit_serials)
                    yield code,part_brand,maker,serial,part[max(0,pos-80):pos+len(code)+120]


def index_document(c,url,data,raw=None):
    index_facets(c,url,data)
    kind,reason=scope(data)
    tests=list(dict.fromkeys(f['value'] for f in data['fields'] if f.get('section')=='Испытания'
               or f['label'].startswith(('Иные сведения об объекте','Иная дополнительная информация'))))
    c.execute('INSERT OR REPLACE INTO object_scope VALUES(?,?,?,?,?)',
              (url,kind,reason,'\n'.join(tests),only(set(values(data,'Регистрационный номер')))))
    c.execute('DELETE FROM model_links WHERE url=?',(url,))
    c.executemany('INSERT OR IGNORE INTO model_links VALUES(?,?,?,?,?,?,?)',
                  ((url,model_norm(code),code,brand,maker,serial,evidence)
                   for code,brand,maker,serial,evidence in extract(data,raw)))


def prepare(c):
    if c.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('model_links','document_brands','object_ids')").fetchone()[0]==3:
        return
    if not c.connection.in_transaction:
        c.execute('BEGIN IMMEDIATE')
    c.execute('CREATE TABLE IF NOT EXISTS object_ids(url TEXT PRIMARY KEY, content TEXT NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS document_brands(url TEXT,token TEXT,label TEXT,PRIMARY KEY(url,token)) WITHOUT ROWID')
    c.execute('CREATE INDEX IF NOT EXISTS brand_lookup ON document_brands(token,label)')
    c.execute("""CREATE TRIGGER IF NOT EXISTS clear_facets AFTER DELETE ON cert_registry_documents
                 BEGIN DELETE FROM document_brands WHERE url=OLD.url; DELETE FROM object_ids WHERE url=OLD.url; END""")
    c.execute("""CREATE TABLE IF NOT EXISTS object_scope(url TEXT PRIMARY KEY,kind TEXT,reason TEXT,tests TEXT,number TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS model_links(
        url TEXT, token TEXT, model TEXT, brand TEXT, maker TEXT, serial TEXT, evidence TEXT,
        PRIMARY KEY(url,token,brand,maker,serial)) WITHOUT ROWID""")
    c.execute('CREATE INDEX IF NOT EXISTS model_token ON model_links(token,url)')
    c.execute('CREATE INDEX IF NOT EXISTS kind_url ON object_scope(kind,url)')
    c.execute("""CREATE TRIGGER IF NOT EXISTS clear_models AFTER DELETE ON cert_registry_documents
                 BEGIN DELETE FROM model_links WHERE url=OLD.url; DELETE FROM object_scope WHERE url=OLD.url; END""")
    rows=c.connection.execute("""SELECT s.url,coalesce(s.preview,d.data),x.raw_xml FROM registry_catalog s
        LEFT JOIN cert_registry_documents d USING(url) LEFT JOIN cert_registry_raw_xml x USING(url)""")
    for url,data,raw in rows:
        try:
            index_document(c,url,json.loads(data),raw)
        except (ValueError,TypeError,KeyError,AttributeError):
            print('Не удалось выделить модель',url,flush=True)


def directory(c,params,now):
    f={k:params.get(k,[''])[0].strip() for k in ('model','brand','manufacturer','serial','subject','type','exact')}
    c.connection.create_function('fold',1,fold)
    args=dict(today=stamp_iso(now),model=model_norm(f['model']),brand=fold(f['brand']),kind=f['type'])
    conditions=[]
    if f['model']:
        conditions.append(('m.token=:model' if f['exact']=='1' else 'instr(m.token,:model)>0') if args['model'] else '0')
    if f['brand']:
        conditions.append('instr(fold(m.brand),:brand)>0')
    if f['type']:
        conditions.append('o.kind=:kind')
    source=""" FROM model_links m JOIN object_scope o USING(url)
            JOIN registry_catalog s USING(url) LEFT JOIN registry_queue q USING(url)"""
    if conditions:
        source+=' WHERE '+' AND '.join(conditions)
    total=c.execute('SELECT count(*)'+source,args).fetchone()[0]
    pages=max(1,(total+19)//20)
    try:
        page=max(1,min(pages,int(params.get('page',['1'])[0])))
    except ValueError:
        page=1
    args['skip']=(page-1)*20
    rows=c.execute(f"""SELECT m.url,m.model,m.brand,m.maker,m.serial,m.evidence,o.kind,o.reason,
            o.tests,o.number,s.registered,s.valid_to,s.preview IS NOT NULL,{STATE},q.checked,q.seen
            {source} ORDER BY m.token,m.url,m.brand,m.maker,m.serial LIMIT 20 OFFSET :skip""",args)
    result=[]
    for row in rows:
        rec=dict(zip(('url','model','brand','manufacturer','serial','evidence','type','basis','tests','number',
                      'registered','valid_to','preliminary','status','checked','seen'),row))
        rec['preliminary']=bool(rec['preliminary'])
        checks={}
        for k in ('model','manufacturer','serial','brand','subject'):
            if not f[k]:
                continue
            actual=rec['tests'] if k=='subject' else rec[k]
            if not actual:
                checks[k]='unknown'
            elif k=='serial':
                checks[k]='match' if actual.casefold()==f[k].casefold() else 'different'
            elif k=='model':
                checks[k]='match' if model_norm(actual)==args['model'] else 'partial'
            else:
                checks[k]='found' if fold(f[k]) in fold(actual) else 'not_found'
        rec['checks']=checks
        rec['review_required']=True
        result.append(rec)
    return dict(version=1,filters=f,page=page,pages=pages,total=total,items=result)


def render(result,labels_available=()):
    e=html.escape
    f=result['filters']
    names={'model':'Модель','brand':'Бренд','manufacturer':'Изготовитель','serial':'Серийный номер','subject':'Предмет испытаний'}
    lists={'brand':'list="brands" autocomplete="off"'}
    inputs=''.join(f'<label>{label}<input name="{k}" value="{e(f[k])}" {lists.get(k,"")}></label>' for k,label in names.items())
    types=''.join(f'<option value="{k}" {"selected" if f["type"]==k else ""}>{v}</option>' for k,v in TYPES.items())
    cards=[]
    labels={'unknown':'нет данных','match':'совпадает','partial':'частичное совпадение','different':'другой номер',
            'found':'текст найден','not_found':'текст не найден'}
    statuses={'active':'Действует','inactive':'Не действует','unknown':'Статус требует проверки'}
    for r in result['items']:
        checks=''.join(f'<li>{names[k]} · {labels[v]}</li>' for k,v in r['checks'].items())
        cards.append(f"""<article><h2>{e(r['model'])} · {e(r['brand'] or 'бренд не установлен')}</h2>
        <a href="{e(r['url'])}" target="_blank" rel="noopener">{e(r['number'] or 'Источник')}</a> · {statuses[r['status']]} · {TYPES[r['type']]}
        <p>{'Предварительная запись. ' if r['preliminary'] else ''}{e(r['basis'])}</p>
        <p>Изготовитель · {e(r['manufacturer'] or 'связь не установлена')}<br>Серийный номер · {e(r['serial'] or 'не установлен')}</p>
        <ul>{checks}</ul><blockquote>{e(r['evidence'])}</blockquote>
        <details><summary>Испытания и дополнительные сведения по документу</summary>{e(r['tests'] or 'Нет данных')}</details>
        <small>Проверено {stamp(r['seen'] if r['preliminary'] else r['checked'])}</small></article>""")
    nav=' '.join(f'<a href="?{e(urlencode(dict(f,page=n)))}">{label}</a>' for n,label in
                 [(result['page']-1,'Назад'),(result['page']+1,'Вперёд')] if 1<=n<=result['pages'])
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Справочник моделей</title><style>body{{font:16px system-ui;margin:auto;max-width:980px;padding:14px;background:#f4f6f9;color:#203047}}
    form,article{{background:white;padding:16px;border-radius:12px;margin:12px 0;overflow-wrap:anywhere}}
    form{{display:flex;flex-wrap:wrap;gap:12px;align-items:end}}label{{display:grid;gap:5px}}input,button,select{{font:inherit;padding:8px;border:1px solid #aac;border-radius:6px}}
    button{{background:#275f97;color:white}}a{{color:#225d92}}h2{{font-size:19px}}blockquote{{margin:12px 0;padding:12px;background:#edf5ff}}li{{font-weight:bold}}</style>
    <a href="./">← К документам</a><h1>Справочник моделей</h1>
    <p>Модель, бренд и вид объекта отбирают записи. Остальные поля сравниваются отдельно, чтобы показать расхождения. Сверьте партию, изделие и испытания с оригиналом. Распознавание может быть неполным.</p>
    <form>{inputs}{brand_list(labels_available)}<label>Вид объекта<select name="type"><option value="">Все виды</option>{types}</select></label>
    <label><span><input type="checkbox" name="exact" value="1" {'checked' if f['exact']=='1' else ''}> Точная модель</span></label>
    <button>Проверить</button><a href="models">Сбросить</a></form>
    Найдено связей {result['total']} · Страница {result['page']} из {result['pages']} {nav}
    <a href="api/v1/models?{e(urlencode(dict(f,page=result['page'])))}">JSON</a>
    {''.join(cards) or '<p>Связей не найдено. Проверьте текстовый поиск в документах.</p>'}{nav}</html>"""

