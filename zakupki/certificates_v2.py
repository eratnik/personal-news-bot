"""Transactional, bounded importer for the registry's version 2 exchange."""
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
import unicodedata
import uuid
import zlib
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

ROOT = Path('/share/cert_registry')
COMPRESSED_LIMIT = 128 * 1024 * 1024
RAW_LIMIT = 512 * 1024 * 1024
LINE_LIMIT = 1024 * 1024
DOCUMENT_LIMIT = 250000
TIME_LIMIT = 300
STATUS_LIMIT = 1024 * 1024
REMOVED = frozenset('-‐‑‒–—−./_')
INDEX_VALIDATION_VERSION = 2


class ImportErrorV2(ValueError):
    pass


def normalize(value):
    return ''.join(c for c in unicodedata.normalize('NFKC', value).casefold()
                   if not c.isspace() and c not in REMOVED)


def pattern_matches(pattern, value):
    # Split before normalization: only the source ASCII asterisk is a mask.
    parts = [normalize(p) for p in re.sub(r'\*+', '*', pattern).split('*')]
    # A bare '*' (or only separators and '*') is not a model: it would match
    # every product. Keep the source record, but never offer it as a match.
    if not any(ch.isalnum() for part in parts for ch in part):
        return False
    if len(parts) == 1:
        return value == parts[0]
    if sum(map(len, parts)) > len(value) or not value.startswith(parts[0]) or not value.endswith(parts[-1]):
        return False
    position, end = len(parts[0]), len(value) - len(parts[-1])
    for part in parts[1:-1]:
        found = value.find(part, position, end)
        if found < 0:
            return False
        position = found + len(part)
    return position <= end


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ImportErrorV2('Повторяющийся ключ JSON')
        result[key] = value
    return result


def _json(raw):
    try:
        obj = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs,
                         parse_constant=lambda _: (_ for _ in ()).throw(ImportErrorV2('Недопустимое число JSON')))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ImportErrorV2('Некорректный JSON') from exc
    if not isinstance(obj, dict):
        raise ImportErrorV2('Запись должна быть объектом')
    return obj


def _field(obj, key, kind, nullable=False):
    if not isinstance(obj, dict) or key not in obj:
        raise ImportErrorV2('Нет обязательного поля: ' + key)
    value = obj[key]
    if value is None and nullable:
        return value
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ImportErrorV2('Неверный тип поля: ' + key)
    if kind is int and value < 0:
        raise ImportErrorV2('Отрицательное значение: ' + key)
    return value


def _time(obj, key, nullable=False):
    value = _field(obj, key, str, nullable)
    if value is None:
        return
    try:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})', value):
            raise ValueError()
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None or 'T' not in value:
            raise ValueError()
    except ValueError:
        raise ImportErrorV2('Неверное время: ' + key) from None


def _date(obj, key):
    value = _field(obj, key, str, True)
    if value is not None:
        try:
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
                raise ValueError()
            date.fromisoformat(value)
        except ValueError:
            raise ImportErrorV2('Неверная дата: ' + key) from None


def _uuid(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value.lower():
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ImportErrorV2('Неверный идентификатор снимка') from None


def _strings(obj, key):
    values = _field(obj, key, list)
    if not all(isinstance(item, str) for item in values):
        raise ImportErrorV2('Неверный массив: ' + key)
    return values


def _url(value):
    try:
        parsed = urlparse(value)
        return parsed.scheme == 'https' and bool(parsed.hostname) and not parsed.username and not parsed.password
    except (TypeError, ValueError):
        return False


def _header(obj):
    if obj.get('record_type') != 'header' or type(obj.get('schema_version')) is not int or obj['schema_version'] != 2:
        raise ImportErrorV2('Неизвестный формат снимка')
    _uuid(_field(obj, 'snapshot_id', str))
    _time(obj, 'generated_at')
    _field(obj, 'producer_version', str)
    scope = _field(obj, 'scope', dict)
    if _field(scope, 'source', str) != 'nsps' or _field(scope, 'revision', int) < 1:
        raise ImportErrorV2('Неизвестная область поиска')
    _strings(scope, 'terms')
    collection = _field(obj, 'collection', dict)
    _field(collection, 'state', str)
    _strings(collection, 'reasons')
    _time(collection, 'last_successful_request_at', True)
    _field(collection, 'pending_details', int, True)
    _field(collection, 'failed_details', int, True)
    scan = _field(obj, 'scan', dict)
    _field(scan, 'state', str)
    _strings(scan, 'reasons')
    _time(scan, 'last_complete_at', True)
    _field(scan, 'last_complete_id', str, True)
    models = _field(obj, 'models', dict)
    _field(models, 'state', str)
    _strings(models, 'reasons')


def _document(obj):
    source = _field(obj, 'source_id', str)
    ident = _field(obj, 'document_id', str)
    if not re.fullmatch(r'[0-9]+', source) or ident != 'nsps:certifs:' + source:
        raise ImportErrorV2('Неверный идентификатор документа')
    url = _field(obj, 'url', str)
    if not _url(url) or not all(_url(x) for x in _strings(obj, 'legacy_urls')):
        raise ImportErrorV2('Неверная ссылка документа')
    _field(obj, 'number', str, True)
    typ = _field(obj, 'document_type', dict)
    _field(typ, 'code', str, True)
    _field(typ, 'label', str, True)
    status = _field(obj, 'status', dict)
    for key in ('value', 'source'):
        _field(status, key, str)
    for key in ('source_code', 'source_text'):
        _field(status, key, str, True)
    _time(status, 'observed_at', True)
    _strings(status, 'reasons')
    if 'end_date' in status:
        end = _field(status, 'end_date', dict)
        end_state = _field(end, 'state', str)
        _date(end, 'value')
        _field(end, 'source', str)
        _time(end, 'observed_at', True)
        _field(end, 'raw_value', str, True)
        _strings(end, 'reasons')
        if ((end_state == 'known' and end['value'] is None)
                or (end_state in ('unknown', 'absent') and end['value'] is not None)):
            raise ImportErrorV2('Противоречивая дата окончания статуса')
    dates = _field(obj, 'dates', dict)
    for key in ('registered', 'valid_from', 'valid_until'):
        _date(dates, key)
    record = _field(obj, 'record', dict)
    _field(record, 'detail_state', str)
    for key in ('incomplete', 'update_pending'):
        _field(record, key, bool, True)
    _strings(record, 'reasons')
    for key in ('detail_checked_at', 'listing_seen_at'):
        _time(record, key, True)
    presence = _field(obj, 'presence', dict)
    _field(presence, 'state', str)
    _field(presence, 'scan_id', str, True)
    _time(presence, 'evaluated_at', True)
    data = _field(obj, 'object', dict)
    for key in ('kind', 'names', 'identifiers', 'additional_information', 'brands', 'manufacturers'):
        _strings(data, key)
    recognition = _field(obj, 'model_recognition', dict)
    _field(recognition, 'state', str)
    _strings(recognition, 'reasons')
    mentions = _field(recognition, 'mentions', list)
    for mention in mentions:
        raw = _field(mention, 'raw', str)
        kind = _field(mention, 'kind', str)
        if _field(mention, 'source_field', str) not in ('object.names', 'object.identifiers', 'object.additional_information'):
            raise ImportErrorV2('Неизвестное поле модели')
        _field(mention, 'source_text', str)
        association = _field(mention, 'association', dict)
        association_state = _field(association, 'state', str)
        for key in ('brand', 'manufacturer', 'basis'):
            _field(association, key, str, True)
        if association_state in ('ambiguous', 'unknown') and any(association[k] is not None for k in ('brand', 'manufacturer', 'basis')):
            raise ImportErrorV2('Противоречивое основание связи модели')
        # Contradictory or unrecognized kinds remain in the document for review.
        if kind == 'literal' and not any(x in raw for x in '*?'):
            yield ('literal', normalize(raw), raw, mention)
        elif (kind == 'asterisk_pattern' and '*' in raw and not any(x in raw for x in '?[]{}')
              and any(ch.isalnum() for ch in normalize(raw.replace('*', '')))):
            yield ('pattern', normalize(raw.split('*', 1)[0])[:3], raw, mention)
        else:
            yield ('unclear', '', raw, mention)


def initialize(db):
    db.executescript('''
      CREATE TABLE IF NOT EXISTS cert_v2_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS cert_v2_seen(snapshot_id TEXT PRIMARY KEY,document_count INTEGER NOT NULL,content_sha256 TEXT NOT NULL);
    ''')


def _status(raw):
    obj = _json(raw)
    if type(obj.get('schema_version')) is not int or obj['schema_version'] != 1:
        raise ImportErrorV2('Неизвестный формат состояния экспорта')
    _time(obj, 'updated_at')
    attempt = _field(obj, 'last_attempt', dict)
    for key in ('id', 'candidate_snapshot_id'):
        value = _field(attempt, key, str, True)
        if value is not None:
            _uuid(value)
    state = _field(attempt, 'state', str)
    _time(attempt, 'started_at', True)
    _time(attempt, 'finished_at', True)
    reasons = _strings(attempt, 'reason_codes')
    if state == 'running' and attempt['finished_at'] is not None:
        raise ImportErrorV2('Неверное состояние выполняющегося экспорта')
    if state == 'succeeded' and reasons:
        raise ImportErrorV2('Неверное состояние завершённого экспорта')
    success = _field(obj, 'last_success', dict)
    ident = _field(success, 'snapshot_id', str, True)
    count = _field(success, 'document_count', int, True)
    digest = _field(success, 'content_sha256', str, True)
    _time(success, 'published_at', True)
    if ident is not None:
        _uuid(ident)
    if digest is not None and not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ImportErrorV2('Неверная контрольная сумма состояния')
    if ident is None and (count is not None or digest is not None or success['published_at'] is not None):
        raise ImportErrorV2('Неполное состояние экспорта')
    return obj


def _read_status(path):
    with path.open('rb') as f:
        raw = f.read(STATUS_LIMIT + 1)
    if len(raw) > STATUS_LIMIT:
        raise ImportErrorV2('Файл состояния слишком велик')
    return raw, _status(raw)


def _budget(started, warned):
    elapsed = time.monotonic() - started
    if elapsed > TIME_LIMIT:
        raise ImportErrorV2('Превышено время импорта')
    if elapsed >= 60 and not warned[0]:
        warned[0] = True
        print('Реестр сертификатов: импорт длится более 60 секунд', flush=True)


def _lines(path, started, warned):
    """One gzip member, bounded output and lines, preserving exact hashed bytes."""
    if path.stat().st_size > COMPRESSED_LIMIT:
        raise ImportErrorV2('Сжатый снимок превышает предел')
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    buffer = bytearray()
    total = compressed = 0
    with path.open('rb') as f:
        initial = os.fstat(f.fileno())
        while True:
            _budget(started, warned)
            chunk = f.read(65536)
            if not chunk:
                break
            compressed += len(chunk)
            if compressed > COMPRESSED_LIMIT:
                raise ImportErrorV2('Сжатый снимок превышает предел')
            while chunk:
                try:
                    output = decoder.decompress(chunk, 65536)
                except zlib.error as exc:
                    raise ImportErrorV2('Повреждённый gzip') from exc
                chunk = decoder.unconsumed_tail
                if decoder.unused_data:
                    raise ImportErrorV2('Лишние данные после gzip')
                total += len(output)
                if total > RAW_LIMIT:
                    raise ImportErrorV2('Распакованный снимок превышает предел')
                buffer.extend(output)
                while True:
                    end = buffer.find(b'\n')
                    if end < 0:
                        break
                    if end + 1 > LINE_LIMIT:
                        raise ImportErrorV2('Строка снимка превышает предел')
                    line = bytes(buffer[:end + 1])
                    del buffer[:end + 1]
                    if line.endswith(b'\r\n'):
                        raise ImportErrorV2('В снимке требуется разделитель LF')
                    yield line
                if len(buffer) >= LINE_LIMIT:
                    raise ImportErrorV2('Строка снимка превышает предел')
        final = os.fstat(f.fileno())
    if not decoder.eof or buffer:
        raise ImportErrorV2('Неполный gzip или строка без LF')
    current = path.stat()
    ident = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
    if ident(initial) != ident(final) or ident(final) != ident(current):
        raise ImportErrorV2('Снимок обновился во время чтения')


def _stage(path, staging, started, warned):
    digest = hashlib.sha256()
    header = footer = None
    count = 0
    staging.executescript('''
      CREATE TABLE documents(id TEXT PRIMARY KEY,url TEXT NOT NULL,data TEXT NOT NULL);
      CREATE TABLE aliases(url TEXT NOT NULL,document_id TEXT NOT NULL,PRIMARY KEY(url,document_id));
      CREATE TABLE numbers(number TEXT NOT NULL,document_id TEXT NOT NULL,PRIMARY KEY(number,document_id));
      CREATE TABLE mentions(kind TEXT NOT NULL,token TEXT NOT NULL,document_id TEXT NOT NULL,raw TEXT NOT NULL,data TEXT NOT NULL);
    ''')
    for line in _lines(path, started, warned):
        _budget(started, warned)
        obj = _json(line)
        typ = obj.get('record_type')
        if header is None:
            _header(obj)
            header = obj
            digest.update(line)
        elif footer is not None:
            raise ImportErrorV2('Лишние записи после footer')
        elif typ == 'document':
            count += 1
            if count > DOCUMENT_LIMIT:
                raise ImportErrorV2('Число документов превышает предел')
            mentions = list(_document(obj))
            ident, url = obj['document_id'], obj['url']
            try:
                staging.execute('INSERT INTO documents VALUES(?,?,?)', (ident, url, json.dumps(obj, ensure_ascii=False)))
            except sqlite3.IntegrityError:
                raise ImportErrorV2('Повторяющийся идентификатор документа') from None
            staging.executemany('INSERT OR IGNORE INTO aliases VALUES(?,?)', ((alias, ident) for alias in [url] + obj['legacy_urls']))
            if obj['number']:
                staging.execute('INSERT OR IGNORE INTO numbers VALUES(?,?)', (obj['number'].strip().casefold(), ident))
            staging.executemany('INSERT INTO mentions VALUES(?,?,?,?,?)',
                ((kind, token, ident, raw, json.dumps(mention, ensure_ascii=False)) for kind, token, raw, mention in mentions))
            digest.update(line)
        elif typ == 'footer':
            footer = obj
            if _field(obj, 'document_count', int) != count or _field(obj, 'content_sha256', str) != digest.hexdigest():
                raise ImportErrorV2('Не совпадает количество документов или контрольная сумма')
        else:
            raise ImportErrorV2('Неизвестный тип записи снимка')
    if header is None or footer is None:
        raise ImportErrorV2('Снимок не завершён')
    staging.execute('CREATE INDEX mentions_lookup ON mentions(kind,token)')
    staging.commit()
    return header, footer


def import_snapshot(database_path, root=ROOT):
    """Stage all records, then atomically replace index and migrate unambiguous links."""
    started, warned = time.monotonic(), [False]
    root = Path(root)
    snapshot, status_path = root / 'snapshot-v2.jsonl.gz', root / 'export-status-v2.json'
    raw_status, status = _read_status(status_path)
    success = status['last_success']
    if any(success[k] is None for k in ('snapshot_id', 'document_count', 'content_sha256')):
        raise ImportErrorV2('Нет подтверждённого успешного снимка')
    st = snapshot.stat()
    initial_snapshot = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    directory = Path(database_path).parent
    fd, name = tempfile.mkstemp(prefix='.cert-stage-', suffix='.sqlite3', dir=directory)
    os.close(fd)
    index_name = 'cert-index-' + uuid.uuid4().hex + '.sqlite3'
    index_path = directory / index_name
    previous_index = None
    committed = False
    try:
        stage = sqlite3.connect(name)
        try:
            def progress():
                try:
                    _budget(started, warned)
                    return 0
                except ImportErrorV2:
                    return 1
            stage.set_progress_handler(progress, 10000)
            header, footer = _stage(snapshot, stage, started, warned)
        finally:
            stage.close()
        if (header['snapshot_id'] != success['snapshot_id'] or footer['document_count'] != success['document_count']
                or footer['content_sha256'] != success['content_sha256']):
            raise ImportErrorV2('Снимок не совпадает с состоянием экспорта')
        after_raw, _ = _read_status(status_path)
        if after_raw != raw_status:
            raise ImportErrorV2('Состояние экспорта обновилось во время чтения')
        _budget(started, warned)
        # The complete immutable index is published before its name is placed
        # in the main database. A crash here leaves only an unused file.
        with open(name, 'rb+') as index_file:
            os.fsync(index_file.fileno())
        os.replace(name, index_path)
        if os.name != 'nt':
            directory_fd = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        db = sqlite3.connect(database_path, timeout=30)
        try:
            db.execute('ATTACH DATABASE ? AS certstage', (str(index_path),))
            db.execute('BEGIN IMMEDIATE')
            db.set_progress_handler(lambda: int(time.monotonic() - started > TIME_LIMIT), 10000)
            canonical_id = str(uuid.UUID(header['snapshot_id']))
            seen = db.execute('SELECT document_count,content_sha256 FROM cert_v2_seen WHERE snapshot_id=?', (canonical_id,)).fetchone()
            if seen and tuple(seen) != (footer['document_count'], footer['content_sha256']):
                raise ImportErrorV2('Идентификатор снимка повторён с другим содержимым')
            previous = db.execute("SELECT value FROM cert_v2_meta WHERE key='index_file'").fetchone()
            previous_index = json.loads(previous[0]) if previous else None
            previous_header = db.execute("SELECT value FROM cert_v2_meta WHERE key='header'").fetchone()
            same_snapshot = bool(previous_header and json.loads(previous_header[0]).get('snapshot_id') == header['snapshot_id'] and seen)
            if not same_snapshot:
                db.execute('''UPDATE inventory_certificates SET
                document_id=(SELECT MIN(document_id) FROM certstage.aliases a WHERE a.url=inventory_certificates.url),
                migration_state=CASE WHEN (SELECT count(*) FROM certstage.aliases a WHERE a.url=inventory_certificates.url)=1
                  THEN 'linked' WHEN (SELECT count(*) FROM certstage.aliases a WHERE a.url=inventory_certificates.url)>1
                  THEN 'ambiguous' ELSE 'unmatched' END
                WHERE document_id IS NULL''')
                # Do not keep a key if the same URL maps to several documents.
                db.execute("UPDATE inventory_certificates SET document_id=NULL WHERE migration_state<>'linked'")
            db.execute('INSERT OR IGNORE INTO cert_v2_seen VALUES(?,?,?)', (canonical_id, footer['document_count'], footer['content_sha256']))
            for key, value in (('header', header), ('status', status), ('footer', footer), ('imported_at', time.time()),
                               ('index_file', index_name), ('validation_version', INDEX_VALIDATION_VERSION)):
                db.execute('INSERT OR REPLACE INTO cert_v2_meta VALUES(?,?)', (key, json.dumps(value, ensure_ascii=False)))
            _budget(started, warned)
            final_raw, _ = _read_status(status_path)
            last_st = snapshot.stat()
            if final_raw != raw_status or (last_st.st_dev, last_st.st_ino, last_st.st_size, last_st.st_mtime_ns) != initial_snapshot:
                raise ImportErrorV2('Файлы обновились во время импорта')
            db.execute('INSERT OR REPLACE INTO cert_v2_meta VALUES(?,?)', ('file_signature', json.dumps(initial_snapshot)))
            db.commit()
            committed = True
        finally:
            db.close()
        # Keep the current and previous indexes so existing readers can finish.
        keep = {index_name, previous_index}
        for candidate in directory.glob('cert-index-*.sqlite3'):
            if re.fullmatch(r'cert-index-[0-9a-f]{32}\.sqlite3', candidate.name) and candidate.name not in keep:
                try:
                    candidate.unlink()
                except OSError:
                    pass
        return header['snapshot_id']
    except sqlite3.OperationalError as exc:
        if time.monotonic() - started > TIME_LIMIT:
            raise ImportErrorV2('Превышено время импорта') from exc
        if 'full' in str(exc).casefold():
            raise ImportErrorV2('Недостаточно места для импорта реестра') from exc
        raise
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass
        if not committed:
            try:
                # A failure immediately after commit must not remove the now-active index.
                with closing(sqlite3.connect(database_path, timeout=1)) as verify:
                    active = verify.execute("SELECT value FROM cert_v2_meta WHERE key='index_file'").fetchone()
                if not active or json.loads(active[0]) != index_name:
                    index_path.unlink(missing_ok=True)
            except (OSError, sqlite3.Error, ValueError):
                pass


def _index_path(db):
    row = db.execute("SELECT value FROM cert_v2_meta WHERE key='index_file'").fetchone()
    name = json.loads(row[0]) if row else ''
    if not isinstance(name, str) or not re.fullmatch(r'cert-index-[0-9a-f]{32}\.sqlite3', name):
        raise ImportErrorV2('Индекс реестра недоступен')
    main = db.execute('PRAGMA database_list').fetchone()[2]
    return Path(main).parent / name


def _open_index(db):
    path = _index_path(db)
    return sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True)


def _age(value, limit, now=None):
    if not isinstance(value, str) or not value:
        return 'Дата проверки неизвестна'
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            raise ValueError()
        delta = (now or datetime.now(timezone.utc)) - stamp
        if delta < timedelta(minutes=-5):
            return 'Дата проверки в будущем'
        return 'Данные устарели' if delta > limit else ''
    except (ValueError, TypeError, OverflowError):
        return 'Дата проверки неизвестна'


def project(document, mention=None):
    """Display model compatible with the card; retain the complete source."""
    mention = mention or {}
    status = document['status']
    record = document['record']
    association = mention.get('association') or {}
    associated = association.get('state') == 'established_from_source'
    result = dict(document_id=document['document_id'], url=document['url'], number=document['number'],
        model=mention.get('raw', ''), evidence=mention.get('source_text', ''),
        brand=(association.get('brand') if associated else None) or ', '.join(document['object']['brands']),
        manufacturer=(association.get('manufacturer') if associated else None) or ', '.join(document['object']['manufacturers']),
        association=association.get('state', 'unknown'), type='unknown',
        preliminary=record['detail_state'] != 'full', status=status['value'],
        valid_to=document['dates']['valid_until'], observed_at=status['observed_at'],
        checked_at=record['detail_checked_at'], listing_seen_at=record['listing_seen_at'],
        source=status['source'], update_pending=record['update_pending'], presence=document['presence']['state'], raw=document)
    return result


def status_info(record, options=None, now=None):
    options = options or {}
    try:
        detail_days = max(1, min(3650, int(options.get('cert_detail_stale_days', 30))))
        list_hours = max(1, min(8760, int(options.get('cert_list_stale_hours', 48))))
    except (ValueError, TypeError):
        detail_days, list_hours = 30, 48
    detail_warning = _age(record.get('checked_at'), timedelta(days=detail_days), now)
    list_warning = _age(record.get('listing_seen_at'), timedelta(hours=list_hours), now)
    observed_warning = _age(record.get('observed_at'), timedelta(days=detail_days) if record.get('source') == 'detail'
                            else timedelta(hours=list_hours), now)
    state = record.get('status') if record.get('status') in ('active', 'inactive') else 'unknown'
    end = record.get('raw', {}).get('status', {}).get('end_date')
    end_valid = (isinstance(end, dict) and end.get('state') == 'known'
                 and end.get('source') in ('detail', 'listing') and end.get('observed_at')
                 and not end.get('reasons') and end.get('value'))
    end_warning = _age(end.get('observed_at') if isinstance(end, dict) else None,
                       timedelta(days=detail_days) if isinstance(end, dict) and end.get('source') == 'detail'
                       else timedelta(hours=list_hours), now)
    if state == 'active' and (not end_valid or end_warning or not record.get('valid_to') or list_warning):
        state = 'unknown'
    if state == 'active':
        try:
            today = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo('Europe/Minsk')).date()
            if min(date.fromisoformat(record['valid_to']), date.fromisoformat(end['value'])) < today:
                state = 'unknown'
        except (ValueError, TypeError):
            state = 'unknown'
    status_reasons = record.get('raw', {}).get('status', {}).get('reasons', [])
    if (record.get('preliminary') or record.get('update_pending') is not False or observed_warning or detail_warning
            or status_reasons or record.get('presence') == 'not_seen_in_complete_scan'):
        state = 'unknown'
    return state, detail_warning, list_warning, observed_warning


def load_view(db, root=None, options=None):
    """Read the last committed index; export state may fail independently."""
    root = ROOT if root is None else root
    values = {row[0]: json.loads(row[1]) for row in db.execute('SELECT key,value FROM cert_v2_meta')}
    if 'header' not in values:
        return None, False
    header, footer = values['header'], values['footer']
    info = {'header': header, 'footer': footer, 'generated_at': header['generated_at'],
            'documents': {}, 'v2': True, 'db': db, 'imported_at': values.get('imported_at'), 'integrity_ok': True,
            'index_available': True}
    notices = []
    current = True
    if values.get('validation_version') != INDEX_VALIDATION_VERSION:
        current = False
        info['integrity_ok'] = False
        notices.append('Индекс ожидает проверки по обновлённым правилам.')
    try:
        _, state = _read_status(Path(root) / 'export-status-v2.json')
        success = state['last_success']
        if (success['snapshot_id'] != header['snapshot_id'] or success['document_count'] != footer['document_count']
                or success['content_sha256'] != footer['content_sha256']):
            raise ImportErrorV2('Состояние не совпадает с импортированным снимком')
        st = (Path(root) / 'snapshot-v2.jsonl.gz').stat()
        if list((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)) != values.get('file_signature'):
            raise ImportErrorV2('Снимок обновлён и ожидает проверки')
        attempt = state['last_attempt']
        if attempt['state'] == 'failed':
            notices.append('Последняя попытка выгрузки завершилась ошибкой: ' + ', '.join(attempt['reason_codes']))
        elif attempt['state'] == 'running':
            age = _age(attempt['started_at'], timedelta(minutes=5))
            notices.append('Выгрузка выполняется' + (' · ' + age if age else ''))
            if attempt['reason_codes']:
                notices.append('Причины состояния выгрузки: ' + ', '.join(attempt['reason_codes']))
        elif attempt['state'] not in ('succeeded',):
            notices.append('Состояние последней выгрузки неизвестно: ' + attempt['state'])
            if attempt['reason_codes']:
                notices.append('Причины состояния выгрузки: ' + ', '.join(attempt['reason_codes']))
        info['export_state'] = state
    except (OSError, ImportErrorV2, TypeError, ValueError):
        current = False
        info['integrity_ok'] = False
        notices.append('Состояние экспорта неизвестно или снимок изменился; используется последний проверенный индекс')
    options = options or {}
    try:
        hours = max(1, min(8760, int(options.get('cert_snapshot_stale_hours', 24))))
        grace = max(0, min(168, int(options.get('cert_snapshot_grace_hours', 2))))
    except (ValueError, TypeError):
        hours, grace = 24, 2
    stale = _age(header['generated_at'], timedelta(hours=hours + grace))
    if stale:
        current = False
        notices.append('Снимок: ' + stale)
    if (header['scan']['state'] != 'complete' or header['models']['state'] != 'complete'
            or header['scan']['reasons'] or header['models']['reasons']):
        notices.append('Обход или распознавание моделей неполные либо неизвестны; отсутствие совпадений не доказывает отсутствие документа')
        notices.append('Состояние обхода: ' + header['scan']['state'] + ' · распознавание: ' + header['models']['state'])
        reasons = list(dict.fromkeys(header['scan']['reasons'] + header['models']['reasons']))
        if reasons:
            notices.append('Причины состояния реестра: ' + ', '.join(reasons))
    if header['collection']['state'] not in ('idle',):
        notices.append('Состояние сбора: ' + header['collection']['state'])
    if header['collection']['reasons']:
        notices.append('Причины состояния сбора: ' + ', '.join(header['collection']['reasons']))
    try:
        with closing(_open_index(db)) as index:
            for row in db.execute('SELECT url,document_id FROM inventory_certificates WHERE document_id IS NOT NULL'):
                document = index.execute('SELECT data FROM documents WHERE id=?', (row[1],)).fetchone()
                if document:
                    info['documents'][row[0]] = project(json.loads(document[0]))
    except (OSError, sqlite3.Error, ImportErrorV2, ValueError):
        current = False
        info['integrity_ok'] = False
        info['index_available'] = False
        notices.append('Проверенный индекс реестра недоступен')
    info['notices'] = notices
    return info, current


def candidates(db, name, article=''):
    # Search whole extracted model tokens, never arbitrary substrings.
    words = re.findall(r'[^\s,;()]+', name or '')
    tokens = {normalize(' '.join(words[start:end])) for start in range(len(words))
              for end in range(start + 1, min(len(words), start + 4) + 1)}
    if article:
        tokens.add(normalize(article))
    tokens = {token for token in tokens if token and len(token) <= 256}
    hits = {}
    try:
        with closing(_open_index(db)) as index:
            for token in tokens:
                prefixes = tuple(dict.fromkeys(('', token[:1], token[:2], token[:3])))
                rows = index.execute('''SELECT m.kind,m.raw,m.data,d.data FROM mentions m
                    JOIN documents d ON d.id=m.document_id
                    WHERE (m.kind='literal' AND m.token=?) OR (m.kind='pattern' AND m.token IN (?,?,?,?))''',
                    (token, *(prefixes + ('',) * (4-len(prefixes)))))
                for kind, raw, mention, document in rows:
                    if kind == 'literal' or pattern_matches(raw, token):
                        record = project(json.loads(document), json.loads(mention))
                        hits.setdefault(record['document_id'], (record, raw))
    except (OSError, sqlite3.Error, ImportErrorV2, ValueError):
        return []
    return list(hits.values())


def alias_candidates(db, urls):
    result = {}
    try:
        with closing(_open_index(db)) as index:
            for url in urls:
                for (data,) in index.execute('''SELECT d.data FROM aliases a JOIN documents d ON d.id=a.document_id
                                                WHERE a.url=?''', (url,)):
                    record = project(json.loads(data))
                    result.setdefault(record['document_id'], (record, 'Ссылка из прежнего подтверждения'))
    except (OSError, sqlite3.Error, ImportErrorV2, ValueError):
        return []
    return list(result.values())


def find_document(db, term):
    term = (term or '').strip()
    if not term or len(term) > 1024:
        return []
    try:
        with closing(_open_index(db)) as index:
            rows = index.execute('''SELECT data FROM documents WHERE id IN (
                SELECT id FROM documents WHERE id=?
                UNION SELECT document_id FROM aliases WHERE url=?
                UNION SELECT document_id FROM numbers WHERE number=?
            ) LIMIT 51''', (term, term, term.casefold()))
            return [(project(json.loads(row[0])), 'Поиск по документу') for row in rows]
    except (OSError, sqlite3.Error, ImportErrorV2, ValueError):
        return []


def unclear_mentions(db, limit=20):
    try:
        with closing(_open_index(db)) as index:
            count = index.execute("SELECT count(*) FROM mentions WHERE kind='unclear'").fetchone()[0]
            rows = index.execute('''SELECT m.raw,m.data,d.data FROM mentions m JOIN documents d ON d.id=m.document_id
                                    WHERE m.kind='unclear' LIMIT ?''', (limit,)).fetchall()
            return count, [(raw, project(json.loads(document), json.loads(mention))) for raw, mention, document in rows]
    except (OSError, sqlite3.Error, ImportErrorV2, ValueError):
        return 0, []
