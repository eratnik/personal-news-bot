"""Import the same XML resources used by the public NСPS registry interface."""
import time
import json
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, Request, build_opener

from api_bridge import ApiRedirects, MAX_BYTES, blocked_until, remember_limit, registry_tls_context

API = 'https://api.belgiss.by/tsouz/'
BASE = 'https://tsouz.belgiss.by/#!/nsps/certifs/'
TERMS = ('холодиль', 'морозиль', 'стираль')
CURSOR_FILE = Path(os.environ.get('CERT_REGISTRY_CURSOR_FILE', '/data/cert-registry-cursor.json'))
_last_request = 0.0


class RateLimited(Exception):
    pass


def get_xml(url, metadata=None):
    global _last_request
    if blocked_until() > time.time():
        raise RateLimited('Сохраняется пауза после HTTP 429')
    delay = 8.0 - (time.monotonic() - _last_request)
    if delay > 0:
        time.sleep(delay)
    _last_request = time.monotonic()
    request = Request(url, headers={'Accept': 'application/xml, text/xml;q=0.9', 'User-Agent': 'CertRegistry/0.6.0'})
    opener = build_opener(ApiRedirects(), HTTPSHandler(context=registry_tls_context()))
    try:
        with opener.open(request, timeout=60) as response:
            if metadata is not None:
                metadata.extend(k for k in ('ETag','Last-Modified','X-RateLimit-Limit','X-RateLimit-Remaining')
                                if response.headers.get(k))
            data = response.read(MAX_BYTES + 1)
    except HTTPError as exc:
        if exc.code == 429:
            when = remember_limit(exc.headers.get('Retry-After'))
            raise RateLimited(f'Реестр ограничил запросы (HTTP 429); повтор не ранее {when}.') from exc
        raise
    if len(data) > MAX_BYTES:
        raise ValueError('Ответ реестра слишком велик')
    root = ET.fromstring(data)
    if root.tag != 'response':
        raise ValueError('Неожиданный формат ответа реестра')
    return root


def text(node, path):
    if node is None:
        return ''
    part = node.find(path)
    return ' '.join(' '.join(part.itertext()).split()) if part is not None else ''


def parse_detail(root):
    doc = root.find('certdecltr_ConformityDocDetails')
    if doc is None or not text(doc, 'DocId'):
        raise ValueError('В карточке отсутствует номер документа')
    fields = []
    def add(section, label, value):
        if value:
            fields.append({'section': section, 'label': label, 'value': value})
    info = 'Сведения о документе'
    add(info, 'Регистрационный номер', text(doc, 'DocId'))
    add(info, 'Вид документа об оценке соответствия', text(doc, 'ConformityDocKindCode'))
    add(info, 'Иная дополнительная информация', text(doc, 'AdditionalInfoText'))
    status = doc.find('DocStatusDetails')
    code = text(status, 'DocStatusCode')
    status_name = {'01': 'действует', '03': 'прекращён'}.get(code, 'статус указан кодом')
    status_value = f'({code}) {status_name}' if code else ''
    for label, path in [('с', 'StartDate'), ('по', 'EndDate'), ('примечание', 'NoteText')]:
        value = text(status, path)
        if value:
            status_value += f', {label} {value}'
    add(info, 'Статус действия сертификата (декларации)', status_value)
    obj = doc.find('TechnicalRegulationObjectDetails')
    section = 'Сведения об объекте оценки соответствия'
    add(section, 'Наименованиe вида объекта оценки соответствия', text(obj, 'TechnicalRegulationObjectKindName'))
    for manufacturer in ([] if obj is None else obj.findall('ManufacturerDetails/item')):
        add('Изготовитель', 'Наименование хозяйствующего субъекта', text(manufacturer, 'BusinessEntityName'))
        for address in manufacturer.findall('AddressV4Details/item'):
            add('Изготовитель', 'Адрес изготовителя', text(address, 'AddressText'))
    for product in ([] if obj is None else obj.findall('ProductDetails/item')):
        add(section, 'Наименование объекта оценки соответствия', text(product, 'ProductName'))
        for item in product.findall('ProductId/item'):
            add(section, 'Идентификатор объекта оценки соответствия', ' '.join(' '.join(item.itertext()).split()))
        add(section, 'Иные сведения об объекте оценки соответствия, обеспечивающие его идентификацию', text(product, 'AdditionalInfoText'))
        add(section, 'Иные сведения об объекте оценки соответствия, обеспечивающие его идентификацию', text(product, 'ProductText'))
        add(section, 'Размер партии', text(product, 'BatchSizeText'))
        for unit in product.findall('ProductInstanceDetails/item'):
            add(section, 'Наименование единицы объекта оценки соответствия', text(unit, 'ProductName'))
            add(section, 'Заводской номер единичного изделия или обозначение у группы одинаковых единиц продукции', text(unit, 'ProductInstanceId'))
            add(section, 'Иные сведения о единице объекта оценки соответствия, обеспечивающие ее идентификацию', text(unit, 'ProductText'))
    for supporting in doc.findall('ComplianceDocDetails/item'):
        add('Испытания', 'Документ, подтверждающий соответствие', ' / '.join(filter(None, [text(supporting, 'DocName'), text(supporting, 'DocId'), text(supporting, 'DocCreationDate')])))
    headings = [text(doc, 'DocStartDate'), text(doc, 'DocValidityDate')]
    return {'fields': fields, 'headings': headings, 'raw_xml': ET.tostring(root, encoding='unicode')}


def read_cursor(refresh_hours=24):
    try:
        cursor = json.loads(CURSOR_FILE.read_text(encoding='utf-8'))
        if not (0 <= int(cursor['term']) < len(TERMS) and int(cursor['page']) >= 1 and int(cursor['processed']) >= 0):
            raise ValueError('invalid cursor')
        datetime.fromisoformat(cursor['started'])
        return cursor
    except FileNotFoundError:
        threshold = datetime.now(timezone.utc) - timedelta(hours=refresh_hours)
        return {'term': 0, 'page': 1, 'processed': 0, 'started': threshold.isoformat()}
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError('Не удалось прочитать положение предыдущей загрузки') from exc


def write_cursor(cursor):
    CURSOR_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = CURSOR_FILE.with_suffix('.tmp')
    temp.write_text(json.dumps(cursor), encoding='utf-8')
    temp.replace(CURSOR_FILE)


def collect(save, limit, progress, fetch=get_xml, already_saved=None, refresh_hours=24):
    found, visited, errors = set(), set(), []
    cursor = read_cursor(refresh_hours)
    write_cursor(cursor)
    for term_index in range(int(cursor['term']), len(TERMS)):
        term = TERMS[term_index]
        page = int(cursor['page'])
        term_count = int(cursor['processed'])
        try:
            while True:
                if blocked_until() > time.time():
                    when = datetime.fromtimestamp(blocked_until(), timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
                    raise RateLimited(f'Реестр ограничил запросы (HTTP 429); повтор не ранее {when}.')
                progress(f'Поиск в реестре: {term}, страница {page}; сохранено {len(found)}')
                query = urlencode([('page', page), ('per-page', 100), ('sort', '-certdecltr_id'),
                                   ('filter[ProductName][like][]', term), ('query[nsps]', '1')])
                listing = fetch(API + 'tsouz-certifs-light?' + query)
                if listing.find('items') is None or listing.find('_meta') is None:
                    raise ValueError('В ответе списка отсутствуют записи или сведения о страницах')
                entries = listing.findall('items/item')
                page_count_text = text(listing, '_meta/pageCount')
                if not page_count_text.isdecimal():
                    raise ValueError('В ответе списка отсутствует число страниц')
                page_count = int(page_count_text)
                if entries and page_count < page:
                    raise ValueError('Некорректное число страниц результатов')
                if not entries:
                    if page_count and page <= page_count:
                        raise ValueError('Неожиданно пустая страница результатов')
                    break
                for entry in entries:
                    if term_count >= limit:
                        errors.append(f'{term}: достигнут лимит {limit}; результаты обработаны не полностью')
                        break
                    term_count += 1
                    identifier = text(entry, 'documents_id')
                    if not identifier.isdecimal():
                        errors.append('Пропущена запись без корректного идентификатора')
                        continue
                    if identifier in visited:
                        continue
                    visited.add(identifier)
                    try:
                        if already_saved and already_saved(BASE + identifier + '/view', cursor['started']):
                            found.add(identifier)
                            continue
                        detail = fetch(API + 'tsouz-certifs/' + identifier)
                        if text(detail, 'documents_id') != identifier or text(detail, 'nsps') != '1':
                            raise ValueError('Идентификатор или тип карточки не совпадает')
                        save(BASE + identifier + '/view', parse_detail(detail))
                        found.add(identifier)
                        progress(f'Загружено документов: {len(found)}')
                    except RateLimited:
                        raise
                    except Exception as exc:
                        errors.append(f'Карточка {identifier}: {type(exc).__name__}: {exc}')
                if page >= page_count:
                    break
                if term_count >= limit:
                    errors.append(f'{term}: достигнут лимит {limit}; результаты обработаны не полностью')
                    break
                page += 1
                cursor.update(term=term_index, page=page, processed=term_count)
                write_cursor(cursor)
        except RateLimited as exc:
            errors.append(str(exc))
            return found, errors
        except Exception as exc:
            errors.append(f'{term}, страница {page}: {type(exc).__name__}: {exc}')
        if term_index + 1 < len(TERMS):
            cursor.update(term=term_index + 1, page=1, processed=0)
            write_cursor(cursor)
    CURSOR_FILE.unlink(missing_ok=True)
    return found, errors


if __name__ == '__main__':
    import sys
    from api_bridge import allowed_url
    url = sys.argv[1]
    if not allowed_url(url) or not url.startswith(API+'tsouz-certifs'):
        raise SystemExit(2)
    headers = []
    try:
        root = get_xml(url, headers)
    except RateLimited:
        raise SystemExit(29)
    except Exception as exc:
        print(type(exc).__name__,str(exc)[:120],file=sys.stderr)
        raise SystemExit(1)
    sys.stdout.buffer.write((', '.join(headers) or 'none').encode('ascii')+b'\n')
    ET.ElementTree(root).write(sys.stdout.buffer,encoding='utf-8')
