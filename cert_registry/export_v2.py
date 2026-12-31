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
from datetime import datetime, timezone
from pathlib import Path

import models
from collector import BASE, TERMS
from registry_sync import stamp_iso
from search import KIND, NAME, STATUS, EXTRA, STATE, values

VERSION = '0.5.4'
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
    return bool(a and b and all(a.get(k) == b.get(k) and a.get(k) is not None
                               for k in ('snapshot_id', 'document_count', 'content_sha256')))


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


def mentions_for(groups):
    mentions = []
    for field, texts in groups:
        for line in texts:
            patterns = [(m.start(1), m.end(1), m.group(1).strip('.-/‐‑–—−')) for m in PATTERN.finditer(line)]
            candidates = [(start, start+len(code), code) for start, code in models.mentions(line)]
            # Never export a partial literal taken from a wildcard expression.
            candidates = [x for x in candidates if not any(x[0] < end and x[1] > start for start, end, _ in patterns)]
            for start, end, code in patterns + candidates:
                # A standalone asterisk in explanatory text is a reference to
                # a wildcard, not an identifier for every possible product.
                # Keep the original text in the document fields.
                if not code or not any(ch.isalnum() for ch in code):
                    continue
                unclear = '?' in code or bool(re.search(r'[\[\]{}]', code))
                kind = 'other_or_unclear' if unclear else 'asterisk_pattern' if '*' in code else 'literal'
                item = dict(raw=code, kind=kind, source_field=field, source_text=line,
                            association=dict(state='unknown', brand=None, manufacturer=None, basis=None))
                if item not in mentions:
                    mentions.append(item)
    return mentions


def document(row, today):
    url, raw, preview, code, begins, expires, registered, valid_to, pending, changed, checked_at, error, qcode, seen, validity = row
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
    if updated and (error or (changed or 0) > (checked_at or 0) or (qcode and code and qcode != code)):
        status = 'unknown'
        reasons.append('detail_update_pending')
    if not source_text or not (seen if preliminary else checked_at):
        status = 'unknown'
        reasons.append('unknown')
    model_reasons = ['heuristic_extraction'] + (['preliminary_record'] if preliminary else [])
    if any(m['kind'] == 'other_or_unclear' for m in recognized):
        model_reasons.append('unsupported_notation')
    return dict(record_type='document', document_id='nsps:certifs:'+ident, source_id=ident, url=url,
        legacy_urls=[], number=number, document_type=dict(code=doc_type, label=None),
        status=dict(value=status, source=('listing' if preliminary else 'detail') if source_text else 'unknown',
                    source_code=(re.match(r'\((\d+)\)',source_text or '').group(1) if re.match(r'\((\d+)\)',source_text or '') else None),
                    source_text=source_text, observed_at=iso(seen if preliminary else checked_at), reasons=reasons),
        dates=dict(registered=None, valid_from=begins or registered or None, valid_until=valid_to or None),
        record=dict(detail_state='preliminary' if preliminary else 'full', incomplete=True if preliminary else None,
                    reasons=['preliminary_record'] if preliminary else ['unknown'], detail_checked_at=None if preliminary else iso(checked_at),
                    listing_seen_at=iso(seen), update_pending=updated),
        presence=dict(state='unknown', scan_id=None, evaluated_at=None),
        object=dict(kind=kind, names=names, identifiers=ids, additional_information=extra, brands=brands, manufacturers=makers),
        model_recognition=dict(state='partial', reasons=model_reasons, mentions=recognized))


def header(c, now, snapshot_id):
    row = c.execute('SELECT data FROM registry_control WHERE id=1').fetchone()
    try:
        state = json.loads(row[0]) if row else {}
    except (ValueError, TypeError):
        state = {}
    counts = c.execute("SELECT count(*) FILTER (WHERE pending=1), count(*) FILTER (WHERE error<>'') FROM registry_queue").fetchone()
    # Older databases do not record a scope-bound scan id; do not claim completeness.
    reasons = ['no_completed_scan'] if not state.get('last_complete') else ['unknown']
    collection_state = 'paused' if state.get('integrity') not in (None, '', 'ok') else 'unknown'
    document_count = c.execute('SELECT count(*) FROM registry_catalog').fetchone()[0]
    return dict(record_type='header', schema_version=2, snapshot_id=snapshot_id, generated_at=iso(now), producer_version=VERSION,
        scope=dict(source='nsps', terms=list(TERMS), revision=1),
        collection=dict(state=collection_state, reasons=['unknown'], last_successful_request_at=iso(state.get('last_ok')),
                        pending_details=counts[0], failed_details=counts[1]),
        scan=dict(state='unknown', reasons=reasons, last_complete_at=None, last_complete_id=None),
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
                rows = c.connection.execute(f'''SELECT s.url,coalesce(s.preview,d.data),s.preview IS NOT NULL,
                    s.code,s.begins,s.expires,s.registered,s.valid_to,q.pending,q.changed,q.checked,q.error,q.code,q.seen,{STATE}
                    FROM registry_catalog s LEFT JOIN cert_registry_documents d USING(url)
                    LEFT JOIN registry_queue q USING(url) ORDER BY s.url''', {'today': stamp_iso(now)})
                for row in rows:
                    count += 1
                    if count > DOCUMENT_LIMIT:
                        raise ExportError('document_count_limit')
                    emit(document(row, now))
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
