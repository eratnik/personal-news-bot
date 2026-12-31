"""Bounded, recoverable v2 exchange for the procurement application."""
import errno
import gzip
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
import zlib
from xml.etree import ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import models
from collector import BASE, TERMS
from registry_sync import stamp_iso
from search import KIND, NAME, STATUS, EXTRA, STATE, values

VERSION = '0.6.0'
ROOT = Path(os.environ.get('CERT_REGISTRY_SHARE', '/share/cert_registry'))
COMPRESSED_LIMIT = 128 * 1024 * 1024
RAW_LIMIT = 512 * 1024 * 1024
LINE_LIMIT = 1024 * 1024
DOCUMENT_LIMIT = 250000
TIME_LIMIT = 300
INTERVAL = 6 * 3600
PATTERN = re.compile(r'(?<![\w*?\[\]{}])([\w./‐‑‒–—−*?\[\]{}-]*[*?\[\]{}][\w./‐‑‒–—−*?\[\]{}-]*)(?![\w*?\[\]{}])')


class ExportError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Budget:
    def __init__(self):
        self.started = time.monotonic()
        self.warned = False

    def check(self):
        elapsed = time.monotonic() - self.started
        if elapsed > TIME_LIMIT:
            raise ExportError('time_limit')
        if elapsed >= 60 and not self.warned:
            print('Обмен v2: выгрузка длится более 60 секунд', flush=True)
            self.warned = True


def iso(ts):
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).isoformat().replace('+00:00', 'Z')
    except (ValueError, OverflowError, TypeError, OSError):
        return None


def encode(value):
    return (json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')


def sync_dir(path):
    # Windows does not permit opening directories this way; HA runs on Linux.
    if os.name == 'nt':
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.cert-v2-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        sync_dir(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def write_json(path, obj):
    atomic_bytes(path, encode(obj))


def read_json(path):
    try:
        with open(path, encoding='utf-8') as f:
            value = json.load(f)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def empty_success():
    return dict(snapshot_id=None, published_at=None, document_count=None, content_sha256=None)


def make_status(attempt, success):
    return dict(schema_version=1, updated_at=iso(time.time()), last_attempt=attempt, last_success=success)


def attempt(state='unknown', reason=None, candidate=None, attempt_id=None, started=None, finished=None):
    return dict(id=attempt_id, state=state, started_at=started, finished_at=finished,
                reason_codes=[reason] if reason else [], candidate_snapshot_id=candidate)


def validate(path, budget=None):
    """Strictly verify a single gzip member and the complete uncompressed stream."""
    if path.stat().st_size > COMPRESSED_LIMIT:
        raise ExportError('compressed_size_limit')
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    buf = bytearray()
    digest = hashlib.sha256()
    total = count = 0
    header = footer = None
    ids = set()
    budget = budget or Budget()
    with path.open('rb') as f:
        while True:
            budget.check()
            chunk = f.read(65536)
            if not chunk:
                break
            while chunk:
                out = dec.decompress(chunk, 65536)
                chunk = dec.unconsumed_tail
                if dec.unused_data:
                    raise ExportError('validation_error')
                total += len(out)
                if total > RAW_LIMIT:
                    raise ExportError('uncompressed_size_limit')
                buf.extend(out)
                while b'\n' in buf:
                    line, _, rest = buf.partition(b'\n')
                    buf = bytearray(rest)
                    if len(line) + 1 > LINE_LIMIT:
                        raise ExportError('line_size_limit')
                    try:
                        obj = json.loads(line.decode('utf-8'))
                    except (ValueError, UnicodeError):
                        raise ExportError('validation_error') from None
                    if not isinstance(obj, dict) or footer is not None:
                        raise ExportError('validation_error')
                    kind = obj.get('record_type')
                    if header is None:
                        if kind != 'header' or obj.get('schema_version') != 2:
                            raise ExportError('validation_error')
                        header = obj
                        digest.update(line + b'\n')
                    elif kind == 'document':
                        ident = obj.get('document_id')
                        if not isinstance(ident, str) or ident in ids:
                            raise ExportError('duplicate_document_id')
                        ids.add(ident)
                        count += 1
                        if count > DOCUMENT_LIMIT:
                            raise ExportError('document_count_limit')
                        digest.update(line + b'\n')
                    elif kind == 'footer':
                        footer = obj
                    else:
                        raise ExportError('validation_error')
                if len(buf) >= LINE_LIMIT:
                    raise ExportError('line_size_limit')
    if not dec.eof or buf or not header or not footer:
        raise ExportError('validation_error')
    if footer.get('document_count') != count or footer.get('content_sha256') != digest.hexdigest():
        raise ExportError('validation_error')
    try:
        uuid.UUID(header['snapshot_id'])
    except (KeyError, ValueError, TypeError):
        raise ExportError('validation_error') from None
    return dict(snapshot_id=header['snapshot_id'], document_count=count, content_sha256=digest.hexdigest())


def same(a, b):
    return bool(isinstance(a,dict) and isinstance(b,dict) and all(a.get(k) == b.get(k) and a.get(k) is not None
                               for k in ('snapshot_id', 'document_count', 'content_sha256')))


def valid_time(value):
    try:
        return bool(isinstance(value,str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})',value)
                    and datetime.fromisoformat(value.replace('Z','+00:00')).tzinfo is not None)
    except ValueError:
        return False


def valid_success(value):
    if not isinstance(value, dict) or set(('snapshot_id','published_at','document_count','content_sha256')) - value.keys():
        return False
    ident, count, checksum = value['snapshot_id'], value['document_count'], value['content_sha256']
    if ident is count is checksum is None:
        return value['published_at'] is None
    try:
        if not isinstance(ident,str) or str(uuid.UUID(ident)) != ident.lower():
            return False
    except ValueError:
        return False
    if not isinstance(count,int) or isinstance(count,bool) or count < 0 or not isinstance(checksum,str) or not re.fullmatch(r'[0-9a-f]{64}',checksum):
        return False
    if value['published_at'] is not None and not valid_time(value['published_at']):
        return False
    return True


def valid_attempt(value):
    keys = ('id','state','started_at','finished_at','reason_codes','candidate_snapshot_id')
    if not isinstance(value,dict) or any(k not in value for k in keys) or not isinstance(value['state'],str):
        return False
    if not isinstance(value['reason_codes'],list) or not all(isinstance(x,str) for x in value['reason_codes']):
        return False
    if value['state']=='running' and value['finished_at'] is not None:
        return False
    if value['state']=='succeeded' and value['reason_codes']:
        return False
    for key in ('id','candidate_snapshot_id'):
        ident = value[key]
        if ident is not None:
            try:
                if not isinstance(ident,str) or str(uuid.UUID(ident)) != ident.lower():
                    return False
            except ValueError:
                return False
    for key in ('started_at','finished_at'):
        stamp = value[key]
        if stamp is not None:
            if not valid_time(stamp):
                return False
    return True


def checked(path, budget=None):
    try:
        return validate(path, budget)
    except ExportError as exc:
        if exc.code == 'time_limit':
            raise
        return None
    except (OSError, zlib.error, EOFError):
        return None


def copy_atomic(source, target, budget=None):
    fd, name = tempfile.mkstemp(prefix='.cert-v2-copy-', dir=target.parent)
    try:
        budget = budget or Budget()
        with os.fdopen(fd, 'wb') as dst, source.open('rb') as src:
            while True:
                budget.check()
                chunk = src.read(65536)
                if not chunk:
                    break
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(name, target)
        sync_dir(target.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def recover(root=ROOT, budget=None):
    budget = budget or Budget()
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    current, previous = root/'snapshot-v2.jsonl.gz', root/'snapshot-v2.previous.jsonl.gz'
    state_path, journal_path = root/'export-status-v2.json', root/'export-journal-v2.json'
    status, journal = read_json(state_path), read_json(journal_path)
    if status and (type(status.get('schema_version')) is not int or status['schema_version'] != 1 or not valid_time(status.get('updated_at')) or
                   not valid_success(status.get('last_success')) or not valid_attempt(status.get('last_attempt'))):
        status = None
    if journal and (journal.get('previous') is not None and not isinstance(journal.get('previous'), dict)
                    or journal.get('candidate') is not None and not isinstance(journal.get('candidate'), dict)):
        journal = None
    actual, backup = checked(current, budget), checked(previous, budget)
    success = (status or {}).get('last_success') or empty_success()
    if actual and same(actual, success):
        if (status or {}).get('last_attempt', {}).get('state') == 'running':
            old_attempt = status['last_attempt']
            info = attempt('unknown', 'unknown', old_attempt.get('candidate_snapshot_id'),
                           old_attempt.get('id'), old_attempt.get('started_at'), None)
            write_json(state_path, make_status(info, success))
        return success
    if journal:
        candidate, old = journal.get('candidate'), journal.get('previous')
        # A known ID must never be accepted with different content.
        if actual and candidate and same(actual, candidate) and not (success.get('snapshot_id') == actual['snapshot_id'] and not same(actual, success)):
            recovered = dict(actual, published_at=None)
            write_json(state_path, make_status(attempt(reason='unknown'), recovered))
            return recovered
        if backup and same(backup, old):
            copy_atomic(previous, current, budget)
            restored = dict(backup, published_at=(success.get('published_at') if same(backup, success) else None))
            write_json(state_path, make_status(attempt('failed', 'publish_error', (candidate or {}).get('snapshot_id')), restored))
            return restored
    if backup and same(backup, success):
        copy_atomic(previous, current, budget)
        write_json(state_path, make_status(attempt('failed', 'validation_error'), success))
        return success
    if actual and not success.get('snapshot_id'):
        recovered = dict(actual, published_at=None)
        write_json(state_path, make_status(attempt(reason='unknown'), recovered))
        return recovered
    if not actual and not success.get('snapshot_id') and (not journal or not journal.get('previous')):
        return empty_success()
    raise ExportError('validation_error')


def lines_for(data, labels):
    result = []
    for label in labels:
        result.extend(values(data, label))
    return list(dict.fromkeys(result))


def status_end(raw_xml, listing_xml, preliminary, checked_at, seen, pending, changed, error, qcode, code):
    """Use explicit status EndDate only, without interpreting a missing date."""
    def extract(raw, source, timestamp):
        result = dict(state='unknown', value=None, source=source, observed_at=iso(timestamp),
                      raw_value=None, reasons=['partial_source'])
        if not raw:
            result['source'] = 'unknown'
            result['reasons'] = ['legacy_unavailable']
            return result
        try:
            root = ET.fromstring(raw)
            if source == 'detail':
                parent = root.find('certdecltr_ConformityDocDetails/DocStatusDetails')
            else:
                parent = root.find('.//DocStatusDetails')
                if parent is None:
                    parent = root.find('certdecltr_DocStatusDetails')
            raw_value = None
            if parent is not None:
                node = parent.find('EndDate')
                if node is not None:
                    raw_value = ''.join(node.itertext())
                elif parent.text and parent.text.strip().startswith('{'):
                    value = json.loads(parent.text)
                    if isinstance(value, dict) and 'EndDate' in value:
                        if value['EndDate'] is not None and not isinstance(value['EndDate'], str):
                            result['reasons'] = ['invalid_date']
                            return result
                        raw_value = value['EndDate']
            result['raw_value'] = raw_value
            if raw_value is None:
                result['reasons'] = ['field_missing']
            elif not raw_value.strip():
                result['reasons'] = ['empty_value_unverified']
            else:
                value = None
                for fmt in ('%d.%m.%Y', '%Y-%m-%d'):
                    try:
                        value = datetime.strptime(raw_value.strip(), fmt).date().isoformat()
                        break
                    except ValueError:
                        pass
                if value and timestamp:
                    result.update(state='known', value=value, reasons=[])
                else:
                    result['reasons'] = ['invalid_date' if not value else 'unknown']
        except (ET.ParseError, ValueError, TypeError, AttributeError):
            result['reasons'] = ['partial_source']
        return result
    primary = extract(listing_xml if preliminary else raw_xml,
                      'listing' if preliminary else 'detail', seen if preliminary else checked_at)
    secondary = extract(listing_xml, 'listing', seen)
    if not preliminary and primary['state'] == secondary['state'] == 'known' and primary['value'] != secondary['value']:
        primary.update(state='unknown', value=None, reasons=['source_conflict'])
    elif not preliminary and (error or (qcode and code and qcode != code) or
                              (pending and (changed or 0) > (checked_at or 0))):
        primary.update(state='unknown', value=None, reasons=['detail_update_pending'])
    return primary


def mentions_for(groups):
    mentions = []
    keys = set()
    for field, texts in groups:
        for line in texts:
            explicit = [(pos,pos+len(raw),raw) for pos,raw in models.explicit_mentions(line)]
            patterns = [(m.start(1), m.end(1), m.group(1).strip('.-/‐‑–—−')) for m in PATTERN.finditer(line)]
            candidates = [(start, start+len(code), code) for start, code in models.mentions(line)]
            # Never export a partial literal taken from a wildcard expression.
            is_covered = models.overlap_test(explicit + patterns)
            is_explicit = models.overlap_test(explicit)
            candidates = [x for x in candidates if not is_covered(x[0],x[1])]
            patterns = [x for x in patterns if not is_explicit(x[0],x[1])]
            for start, end, code in explicit + patterns + candidates:
                # A standalone asterisk in explanatory text is a reference to
                # a wildcard, not an identifier for every possible product.
                # Keep the original text in the document fields.
                if not code or not any(ch.isalnum() for ch in code):
                    continue
                unclear = '?' in code or bool(re.search(r'[\[\]{}]', code))
                kind = 'other_or_unclear' if unclear else 'asterisk_pattern' if '*' in code else 'literal'
                evidence = line[max(0,start-80):min(len(line),end+120)]
                item = dict(raw=code, kind=kind, source_field=field, source_text=evidence,
                            association=dict(state='unknown', brand=None, manufacturer=None, basis=None))
                key = (field, code, evidence)
                if key not in keys:
                    keys.add(key)
                    mentions.append(item)
    return mentions


def document(row, today, scan=None):
    url, raw, preview, code, begins, expires, registered, valid_to, pending, changed, checked_at, error, qcode, seen, validity, raw_xml, listing_xml, discovered = row
    if not url.startswith(BASE) or not re.fullmatch(r'\d+/view', url[len(BASE):]):
        raise ExportError('invalid_document')
    ident = url[len(BASE):].split('/')[0]
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get('fields'), list):
            raise ValueError()
        names = lines_for(data, [NAME, 'Наименование единицы объекта оценки соответствия'])
        ids = lines_for(data, ['Идентификатор объекта оценки соответствия', 'Заводской номер единичного изделия или обозначение у группы одинаковых единиц продукции'])
        extra = lines_for(data, [EXTRA, 'Иные сведения о единице объекта оценки соответствия, обеспечивающие ее идентификацию', 'Документ, подтверждающий соответствие', 'Иная дополнительная информация'])
        makers = list(dict.fromkeys(values(data, 'Наименование хозяйствующего субъекта', 'Изготовитель')))
        brands = sorted(set(b for line in names + ids for b in models.brands(line)))
        kind = values(data, KIND)
        source_text = (values(data, STATUS) or [None])[0]
        number = (values(data, 'Регистрационный номер') or [None])[0]
        doc_type = (values(data, 'Вид документа об оценке соответствия') or [None])[0]
        groups = [('object.names', names), ('object.identifiers', ids), ('object.additional_information', extra)]
        recognized = mentions_for(groups)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ExportError('invalid_document') from None
    preliminary = bool(preview)
    updated = bool(pending) if pending is not None else None
    status = validity if validity in ('active', 'inactive') else 'unknown'
    reasons = []
    if preliminary:
        status = 'unknown'
        reasons.append('preliminary_record')
    if error or (qcode and code and qcode != code) or (updated and (changed or 0) > (checked_at or 0)):
        status = 'unknown'
        reasons.append('detail_update_pending')
    if not source_text or not (seen if preliminary else checked_at):
        status = 'unknown'
        reasons.append('unknown')
    model_reasons = ['heuristic_extraction'] + (['preliminary_record'] if preliminary else [])
    if any(m['kind'] == 'other_or_unclear' for m in recognized):
        model_reasons.append('unsupported_notation')
    end_date = status_end(raw_xml, listing_xml, preliminary, checked_at, seen, pending, changed, error, qcode, code)
    presence = dict(state='unknown', scan_id=None, evaluated_at=None)
    if scan and scan.get('id') and scan.get('start') and scan.get('completed'):
        if seen and seen > scan['completed']:
            presence = dict(state='seen', scan_id=None, evaluated_at=iso(seen))
        elif seen and scan['start'] <= seen <= scan['completed']:
            presence = dict(state='seen', scan_id=scan['id'], evaluated_at=iso(seen))
        elif discovered and discovered <= scan['start']:
            presence = dict(state='not_seen_in_complete_scan', scan_id=scan['id'], evaluated_at=iso(scan['completed']))
    return dict(record_type='document', document_id='nsps:certifs:'+ident, source_id=ident, url=url,
        legacy_urls=[], number=number, document_type=dict(code=doc_type, label=None),
        status=dict(value=status, source=('listing' if preliminary else 'detail') if source_text else 'unknown',
                    source_code=(re.match(r'\((\d+)\)',source_text or '').group(1) if re.match(r'\((\d+)\)',source_text or '') else None),
                    source_text=source_text, observed_at=iso(seen if preliminary else checked_at), reasons=reasons, end_date=end_date),
        dates=dict(registered=None, valid_from=begins or registered or None, valid_until=valid_to or None),
        record=dict(detail_state='preliminary' if preliminary else 'full', incomplete=True if preliminary else None,
                    reasons=['preliminary_record'] if preliminary else ['unknown'], detail_checked_at=None if preliminary else iso(checked_at),
                    listing_seen_at=iso(seen), update_pending=updated),
        presence=presence,
        object=dict(kind=kind, names=names, identifiers=ids, additional_information=extra, brands=brands, manufacturers=makers),
        model_recognition=dict(state='partial', reasons=model_reasons, mentions=recognized))


def header(c, now, snapshot_id):
    row = c.execute('SELECT data FROM registry_control WHERE id=1').fetchone()
    try:
        state = json.loads(row[0]) if row else {}
    except (ValueError, TypeError):
        state = {}
    counts = c.execute("SELECT count(*) FILTER (WHERE pending=1), count(*) FILTER (WHERE error<>'') FROM registry_queue").fetchone()
    # Older databases lack a scope-bound scan id and remain unknown.
    complete_scope = (state.get('last_complete_id') and state.get('last_complete_start') and
                      state.get('last_complete_scope') == list(TERMS) and state.get('last_complete_revision') == 1)
    current_scope = state.get('scan_terms') == list(TERMS) and state.get('scan_revision') == 1
    scan_state = state.get('scan_result') if current_scope and state.get('scan_result') in ('partial','complete') else 'unknown'
    if scan_state == 'complete' and not complete_scope:
        scan_state = 'unknown'
    scan_reasons = []
    if state.get('scan_in_progress'): scan_reasons.append('scan_in_progress')
    if state.get('list_fault'): scan_reasons.append('source_error')
    if state.get('skipped'): scan_reasons.append('pages_skipped')
    if state.get('scan_errors'): scan_reasons.append('invalid_source_entries')
    if state.get('suspect'): scan_reasons.append('suspected_incomplete_results')
    if 'лимит' in state.get('warning','').casefold(): scan_reasons.append('limit_reached')
    if scan_state != 'complete' and not scan_reasons: scan_reasons.append('unknown')
    collection_state = ('paused' if state.get('integrity') not in (None, '', 'ok') or '429' in state.get('message','') else
                        'error' if state.get('list_fault') else
                        'running' if counts[0] or state.get('scan_in_progress') else 'idle')
    collection_reasons = (['rate_limited'] if '429' in state.get('message','') else
                          ['source_error'] if state.get('list_fault') else
                          ['pending_detail_records'] if counts[0] else [])
    if counts[1]:
        collection_reasons.append('failed_detail_records')
    document_count = c.execute('SELECT count(*) FROM registry_catalog').fetchone()[0]
    return dict(record_type='header', schema_version=2, snapshot_id=snapshot_id, generated_at=iso(now), producer_version=VERSION,
        scope=dict(source='nsps', terms=list(TERMS), revision=1),
        collection=dict(state=collection_state, reasons=collection_reasons, last_successful_request_at=iso(state.get('last_ok')),
                        pending_details=counts[0], failed_details=counts[1]),
        scan=dict(state=scan_state, reasons=scan_reasons,
                  last_complete_at=iso(state.get('last_complete')) if complete_scope else None,
                  last_complete_id=state.get('last_complete_id') if complete_scope else None),
        models=dict(state='partial' if document_count else 'unknown', reasons=['heuristic_extraction'] if document_count else ['unknown']))


def build(c, filename, now, snapshot_id, budget=None):
    budget = budget or Budget()
    digest = hashlib.sha256()
    raw_size = count = 0
    c.execute('BEGIN')
    try:
        with open(filename, 'wb') as file:
            with gzip.GzipFile(fileobj=file, mode='wb', mtime=0) as zipped:
                def emit(obj, hashing=True):
                    nonlocal raw_size
                    budget.check()
                    line = encode(obj)
                    if len(line) > LINE_LIMIT:
                        raise ExportError('line_size_limit')
                    raw_size += len(line)
                    if raw_size > RAW_LIMIT:
                        raise ExportError('uncompressed_size_limit')
                    if hashing:
                        digest.update(line)
                    zipped.write(line)
                    if file.tell() > COMPRESSED_LIMIT:
                        raise ExportError('compressed_size_limit')
                emit(header(c, now, snapshot_id))
                control = c.execute('SELECT data FROM registry_control WHERE id=1').fetchone()
                try:
                    state = json.loads(control[0]) if control else {}
                except (ValueError,TypeError):
                    state = {}
                scan = dict(id=state.get('last_complete_id'),start=state.get('last_complete_start'),completed=state.get('last_complete')) if (state.get('last_complete_scope') == list(TERMS) and state.get('last_complete_revision') == 1) else None
                rows = c.connection.execute(f'''SELECT s.url,coalesce(s.preview,d.data),s.preview IS NOT NULL,
                    s.code,s.begins,s.expires,s.registered,s.valid_to,q.pending,q.changed,q.checked,q.error,q.code,q.seen,{STATE},x.raw_xml,q.listing,q.discovered
                    FROM registry_catalog s LEFT JOIN cert_registry_documents d USING(url)
                    LEFT JOIN registry_queue q USING(url) LEFT JOIN cert_registry_raw_xml x USING(url)
                    ORDER BY s.url''', {'today': stamp_iso(now)})
                for row in rows:
                    count += 1
                    if count > DOCUMENT_LIMIT:
                        raise ExportError('document_count_limit')
                    emit(document(row, now, scan))
                emit(dict(record_type='footer', document_count=count, content_sha256=digest.hexdigest()), False)
            file.flush()
            os.fsync(file.fileno())
        if os.path.getsize(filename) > COMPRESSED_LIMIT:
            raise ExportError('compressed_size_limit')
    finally:
        c.connection.rollback()
    return dict(snapshot_id=snapshot_id, document_count=count, content_sha256=digest.hexdigest())


def publish(db, root=ROOT, now=None):
    budget = Budget()
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    current, previous = root/'snapshot-v2.jsonl.gz', root/'snapshot-v2.previous.jsonl.gz'
    status_path, journal_path = root/'export-status-v2.json', root/'export-journal-v2.json'
    success = recover(root, budget)
    attempt_id, candidate = str(uuid.uuid4()), str(uuid.uuid4())
    start = iso(time.time())
    info = attempt('running', 'export_in_progress', candidate, attempt_id, start)
    write_json(status_path, make_status(info, success))
    filename = None
    try:
        old = checked(current, budget)
        if success.get('snapshot_id') and not same(old, success):
            raise ExportError('validation_error')
        if old:
            copy_atomic(current, previous, budget)
            if not same(checked(previous, budget), old):
                raise ExportError('validation_error')
        write_json(journal_path, dict(previous=old, candidate=None))
        fd, filename = tempfile.mkstemp(prefix='.snapshot-v2-', suffix='.tmp', dir=root)
        os.close(fd)
        with db() as c:
            expected = build(c, filename, now or time.time(), candidate, budget)
        if not same(checked(Path(filename), budget), expected):
            raise ExportError('validation_error')
        budget.check()
        write_json(journal_path, dict(previous=old, candidate=expected))
        os.replace(filename, current)
        filename = None
        sync_dir(root)
        success = dict(expected, published_at=iso(time.time()))
        write_json(status_path, make_status(attempt('succeeded', None, candidate, attempt_id, start, iso(time.time())), success))
        return success
    except Exception as exc:
        # If rename already happened, recover before publishing a failure status.
        try:
            success = recover(root)
            code = exc.code if isinstance(exc, ExportError) else 'disk_full' if isinstance(exc, OSError) and exc.errno == errno.ENOSPC else 'unexpected_error'
            write_json(status_path, make_status(attempt('failed', code, candidate, attempt_id, start, iso(time.time())), success))
        except Exception:
            pass
        raise
    finally:
        if filename and os.path.exists(filename):
            os.unlink(filename)
