"""Forward only registry API traffic using a verified TLS chain."""
import ssl
import json
import os
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

API_HOST = 'api.belgiss.by'
MAX_BYTES = 32 * 1024 * 1024
RATE_FILE = Path(os.environ.get('CERT_REGISTRY_RATE_FILE', '/data/cert-registry-rate.json'))
_blocked_until = 0.0
_last_request = 0.0


def blocked_until():
    global _blocked_until
    try:
        value = json.loads(RATE_FILE.read_text(encoding='utf-8'))
        _blocked_until = max(_blocked_until, float(value.get('until', 0)))
    except (OSError, ValueError, TypeError):
        pass
    return _blocked_until


def remember_limit(header):
    global _blocked_until
    now = time.time()
    until = now + 900
    if header:
        try:
            until = max(until, now + max(0, int(header.strip())))
        except ValueError:
            try:
                until = max(until, parsedate_to_datetime(header).timestamp())
            except (TypeError, ValueError, OverflowError):
                pass
    _blocked_until = max(_blocked_until, until)
    try:
        RATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp = RATE_FILE.with_suffix('.tmp')
        temp.write_text(json.dumps({'until': _blocked_until}), encoding='utf-8')
        temp.replace(RATE_FILE)
    except OSError:
        pass
    return datetime.fromtimestamp(_blocked_until, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')


def registry_tls_context():
    context = ssl.create_default_context()
    if hasattr(ssl, 'VERIFY_X509_PARTIAL_CHAIN'):
        context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cafile=str(Path(__file__).with_name('globalsign-r46-root.pem')))
    context.load_verify_locations(cafile=str(Path(__file__).with_name('globalsign-r46-intermediate.pem')))
    return context


def allowed_url(url):
    parsed = urlsplit(url)
    return (parsed.scheme == 'https' and parsed.hostname == API_HOST and
            parsed.port in (None, 443) and parsed.username is None and parsed.password is None)


class ApiRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed_url(newurl):
            raise ValueError('Redirect outside registry API')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def forward(route, progress=None):
    global _last_request
    request = route.request
    if not allowed_url(request.url) or request.method not in ('GET', 'POST', 'OPTIONS'):
        route.abort()
        return
    if blocked_until() > time.time():
        route.abort('failed')
        return
    delay = 1.0 - (time.monotonic() - _last_request)
    if delay > 0:
        time.sleep(delay)
    _last_request = time.monotonic()
    headers = {key: value for key, value in request.headers.items()
               if key.lower() not in ('host', 'connection', 'content-length', 'accept-encoding')}
    headers['Accept-Encoding'] = 'identity'
    outgoing = Request(request.url, data=request.post_data_buffer, headers=headers, method=request.method)
    opener = build_opener(ApiRedirects(), HTTPSHandler(context=registry_tls_context()))
    try:
        try:
            response = opener.open(outgoing, timeout=45)
        except HTTPError as exc:
            response = exc
        with response:
            if response.status == 429:
                when = remember_limit(response.headers.get('Retry-After'))
                if progress:
                    progress(f'Реестр ограничил запросы (HTTP 429). Повтор не ранее {when}.')
            content = response.read(MAX_BYTES + 1)
            if len(content) > MAX_BYTES:
                raise ValueError('Ответ API превышает допустимый размер')
            response_headers = {key: value for key, value in response.headers.items()
                                if key.lower() not in ('transfer-encoding', 'connection', 'content-length')}
            route.fulfill(status=response.status, headers=response_headers, body=content)
    except Exception:
        route.abort('failed')
