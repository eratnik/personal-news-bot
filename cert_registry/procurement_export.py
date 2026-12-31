"""Versioned, atomic, read-only snapshot for the procurement add-on."""
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from registry_sync import stamp_iso
from search import STATE
import models

DESTINATION = Path('/share/cert_registry/procurement-v1.json')
WILDCARD = re.compile(r'(?<![\w*?])([\w./‐‑–-]*[*?][\w*?./‐‑–-]*)(?![\w*?])', re.UNICODE)


def wildcard_patterns(evidence):
    """Export possible patterns as evidence, never as confirmed applicability."""
    patterns = set()
    for match in WILDCARD.finditer(evidence or ''):
        value = match.group(1).strip('.-/‐‑–')
        concrete = ''.join(ch for ch in value if ch.isalnum())
        if len(concrete) >= 3:
            patterns.add(value)
    return sorted(patterns)


def publish(cursor, now, destination=DESTINATION):
    # Read a coherent point-in-time view even while the collector is running.
    cursor.execute('BEGIN')
    rows = cursor.execute(f"""SELECT m.url,m.model,m.brand,m.maker,m.serial,m.evidence,
        o.kind,o.reason,o.tests,o.number,s.registered,s.valid_to,s.preview IS NOT NULL,
        {STATE},q.checked,q.seen,s.updated
        FROM model_links m JOIN object_scope o USING(url)
        JOIN registry_catalog s USING(url) LEFT JOIN registry_queue q USING(url)
        ORDER BY m.url,m.model,m.brand,m.maker,m.serial""", {'today': stamp_iso(now)})
    keys = ('url','model','brand','manufacturer','serial','evidence','type','basis',
            'tests','number','registered','valid_to','preliminary','status','checked','seen','updated')
    items = []
    for row in rows:
        item = dict(zip(keys, row))
        item['preliminary'] = bool(item['preliminary'])
        item['patterns'] = wildcard_patterns(item['evidence'])
        items.append(item)
    # A pattern such as AB* can be the only model in the source and need not
    # produce an entry in the ordinary (literal) model index.
    known = {(item['url'], p) for item in items for p in item['patterns']}
    documents = cursor.execute(f"""SELECT d.url,d.data,o.kind,o.reason,o.tests,o.number,
        s.registered,s.valid_to,s.preview IS NOT NULL,{STATE},q.checked,q.seen,s.updated
        FROM cert_registry_documents d JOIN object_scope o USING(url)
        JOIN registry_catalog s USING(url) LEFT JOIN registry_queue q USING(url)
        ORDER BY d.url""", {'today': stamp_iso(now)})
    for row in documents:
        url, raw, kind, basis, tests, number, registered, valid_to, preliminary, status, checked, seen, updated = row
        try:
            data = json.loads(raw)
            for lines, parent, _ in models.groups(data, None):
                for line in lines:
                    for pattern in wildcard_patterns(line):
                        if (url, pattern) in known:
                            continue
                        known.add((url, pattern))
                        items.append(dict(url=url, model=pattern,
                            brand=models.only(models.brands(line)) or parent, manufacturer='', serial='',
                            evidence=line, type=kind, basis=basis, tests=tests, number=number,
                            registered=registered, valid_to=valid_to, preliminary=bool(preliminary),
                            status=status, checked=checked, seen=seen, updated=updated, patterns=[pattern]))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError('Некорректная запись реестра при формировании выгрузки') from None
    cursor.connection.rollback()
    payload = {'schema': 1, 'generated_at': datetime.fromtimestamp(now, timezone.utc).isoformat(),
               'items': items}
    directory = Path(destination).parent
    directory.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory,
                                         prefix='.procurement-', suffix='.tmp', delete=False) as handle:
            tmp = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, separators=(',', ':'))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, destination)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
