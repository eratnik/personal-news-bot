"""Read the registry's public snapshot; links are explicitly confirmed by a user."""
import json
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

SNAPSHOT = Path('/share/cert_registry/procurement-v1.json')
MAX_BYTES = 64 * 1024 * 1024
TOKEN = re.compile(r'[\w]+(?:[./‐‑–-][\w]+)*', re.UNICODE)
_lock = threading.Lock()
_cache_key = None
_cache = None


def normalize(value):
    return ''.join(ch for ch in str(value).casefold().replace('ё', 'е') if ch.isalnum())


def model_pattern(value):
    parts = re.split(r'([*?])', str(value))
    if len(parts) < 3 or len(parts) > 15:
        return None
    operations = [p if p in ('*', '?') else normalize(p) for p in parts]
    if sum(len(p) for p in operations if p not in ('*', '?')) < 3:
        return None
    return operations


def pattern_matches(parts, token):
    # Each asterisk stands for one or more characters. Bound the work even for
    # patterns with many asterisks: do not compile source text as a regex.
    positions = {0}
    for part in parts:
        if part == '*':
            positions = set(range(min(positions) + 1, len(token) + 1))
        elif part == '?':
            positions = {pos + 1 for pos in positions if pos < len(token)}
        else:
            positions = {pos + len(part) for pos in positions if token.startswith(part, pos)}
        if not positions:
            return False
    return len(token) in positions


def tokens(name, article=''):
    values = {normalize(part) for part in TOKEN.findall(str(name or ''))}
    if article:
        values.add(normalize(article))
    return {value for value in values if 4 <= len(value) <= 100}


def status(record, today=None):
    if record.get('preliminary'):
        return 'unknown'
    value = record.get('status')
    if value not in ('active', 'inactive'):
        return 'unknown'
    if value == 'active' and record.get('valid_to'):
        try:
            if date.fromisoformat(record['valid_to']) < (today or datetime.now(timezone(timedelta(hours=3))).date()):
                return 'inactive'
        except (TypeError, ValueError):
            return 'unknown'
    return value


def safe_url(url):
    try:
        parsed = urlparse(url)
        return parsed.scheme == 'https' and bool(parsed.hostname) and not parsed.username and not parsed.password
    except (TypeError, ValueError):
        return False


def is_current(snapshot, readable, now=None):
    if not snapshot or not readable:
        return False
    try:
        stamp = datetime.fromisoformat(snapshot['generated_at'])
        if stamp.tzinfo is None:
            return False
        age = (now or datetime.now(timezone.utc)) - stamp
        return timedelta(minutes=-5) <= age <= timedelta(days=8)
    except (KeyError, TypeError, ValueError):
        return False


def read_snapshot(path=SNAPSHOT):
    """Return the last good snapshot and a freshness flag; never expose partial writes."""
    global _cache_key, _cache
    path = Path(path)
    with _lock:
        try:
            stat = path.stat()
            if stat.st_size > MAX_BYTES:
                raise ValueError('snapshot too large')
            key = (str(path), stat.st_mtime_ns, stat.st_size)
            if _cache_key == key and _cache is not None:
                return _cache, True
            with path.open('rb') as f:
                raw = f.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError('snapshot too large')
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get('schema') != 1 or not isinstance(data.get('items'), list):
                raise ValueError('unsupported snapshot')
            exact, wildcard, documents = {}, {}, {}
            for record in data['items']:
                if not isinstance(record, dict) or not safe_url(record.get('url')):
                    raise ValueError('invalid document')
                for field in ('model', 'brand', 'manufacturer', 'serial', 'evidence', 'number', 'type', 'valid_to', 'status'):
                    if record.get(field) is not None and not isinstance(record[field], str):
                        raise ValueError('invalid field')
                if not isinstance(record.get('patterns', []), list) or not all(isinstance(p, str) and len(p) <= 150 for p in record.get('patterns', [])):
                    raise ValueError('invalid patterns')
                url = record['url']
                documents.setdefault(url, record)
                code = normalize(record.get('model') or '')
                if 4 <= len(code) <= 100 and not re.search(r'[*?]', record.get('model') or ''):
                    exact.setdefault(code, []).append(record)
                for pattern in record.get('patterns', []):
                    compiled = model_pattern(pattern)
                    if compiled:
                        prefix = normalize(re.split(r'[*?]', pattern, maxsplit=1)[0])[:3]
                        wildcard.setdefault(prefix, []).append((compiled, record, pattern))
            _cache = {'generated_at': data.get('generated_at', ''), 'documents': documents,
                      'exact': exact, 'wildcard': wildcard}
            _cache_key = key
            return _cache, True
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return (_cache if _cache_key and _cache_key[0] == str(path) else None), False


def candidates(snapshot, name, article=''):
    if not snapshot:
        return []
    found = {}
    for token in tokens(name, article):
        for record in snapshot['exact'].get(token, []):
            found.setdefault(record['url'], (record, record.get('model', '')))
        for prefix in ('', token[:1], token[:2], token[:3]):
            for parts, record, pattern in snapshot['wildcard'].get(prefix, []):
                if pattern_matches(parts, token):
                    found.setdefault(record['url'], (record, pattern))
    return list(found.values())
