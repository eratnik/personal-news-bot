"""Conservative model-code comparison with the public registry snapshot."""

import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

PUBLIC_DATA = Path('/share/procurement/registry-records.json')
TOKEN = re.compile(r'[\w]+(?:[-./][\w]+)*', re.UNICODE)
CONFUSABLES = str.maketrans('АВЕКМНОРСТУХ', 'ABEKMHOPCTYX')
DASHES = str.maketrans('‐‑‒–—−', '------')


def codes(title):
    text = unicodedata.normalize('NFKC', title).upper().translate(DASHES)
    words = TOKEN.findall(text)
    def key(token):
        return re.sub(r'[^\w]|_', '', token.translate(CONFUSABLES))
    def looks_like_model(token):
        k = key(token)
        return len(k) >= 4 and any(c.isalpha() for c in k) and any(c.isdigit() for c in k)
    result = {key(token) for token in words if looks_like_model(token)}
    for left, right in zip(words, words[1:]):
        if (left.isalpha() and len(left) <= 5 and re.fullmatch(r'\d[\w./-]*', right)
                and looks_like_model(left + right)):
            result.add(key(left + right))
    return result


def lookup(title, path=PUBLIC_DATA):
    try:
        if path.stat().st_size > 20 * 1024 * 1024:
            return None
        payload = json.loads(path.read_text(encoding='utf-8'))
        if payload.get('version') != 1 or not isinstance(payload.get('records'), list):
            return None
    except (OSError, ValueError, UnicodeError, AttributeError):
        return None
    wanted = codes(title)
    if not wanted:
        return []
    result = []
    for row in payload['records']:
        if not isinstance(row, dict) or not isinstance(row.get('title'), str) or not isinstance(row.get('url'), str):
            continue
        try:
            url = urlsplit(row['url'])
            if (url.scheme != 'https' or url.hostname != 'danger.gskp.by' or url.port not in (None, 443) or url.username or url.password
                    or url.path != '/products-registry'):
                continue
        except ValueError:
            continue
        common = wanted & codes(row['title'])
        if common:
            result.append({'title': row['title'][:500], 'measure': str(row.get('measure') or '')[:500],
                           'url': row['url'], 'codes': ', '.join(sorted(common))})
        if len(result) == 50:
            break
    return result
