"""Forward only registry API traffic using a verified TLS chain."""
import ssl
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

API_HOST = 'api.belgiss.by'
MAX_BYTES = 32 * 1024 * 1024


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


def forward(route):
    request = route.request
    if not allowed_url(request.url) or request.method not in ('GET', 'POST', 'OPTIONS'):
        route.abort()
        return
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
            content = response.read(MAX_BYTES + 1)
            if len(content) > MAX_BYTES:
                raise ValueError('Ответ API превышает допустимый размер')
            response_headers = {key: value for key, value in response.headers.items()
                                if key.lower() not in ('transfer-encoding', 'connection', 'content-length')}
            route.fulfill(status=response.status, headers=response_headers, body=content)
    except Exception:
        route.abort('failed')
