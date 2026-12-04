"""Probe a disposable simulated Supervisor network, never a real HA instance."""
import http.client
import re
import sys
from urllib.parse import urlencode, urlsplit

PREFIX = '/api/hassio_ingress/synthetic_token'


def request(method, path, body=None, headers=None):
    connection = http.client.HTTPConnection('172.30.32.10', 8099, timeout=10)
    # Supervisor can use its internal upstream hostname, not the public HA host.
    default_headers = {'Host': 'supervisor', 'X-Ingress-Path': PREFIX}
    default_headers.update(headers or {})
    connection.request(method, path, body=body, headers=default_headers)
    response = connection.getresponse()
    content = response.read().decode('utf-8', 'replace')
    result = response.status, response.getheaders(), content
    connection.close()
    return result


def header(headers, name):
    return next(value for key, value in headers if key.lower() == name.lower())


def stripped_location(headers):
    path = urlsplit(header(headers, 'Location')).path
    query = urlsplit(header(headers, 'Location')).query
    assert path.startswith(PREFIX + '/'), path
    return path[len(PREFIX):] + ('?' + query if query else '')


def main():
    status, headers, _ = request('GET', '/')
    if sys.argv[1] == 'untrusted':
        assert status == 403, status
        print('Untrusted ingress source blocked.')
        return
    assert status == 302, status
    login_path = stripped_location(headers)
    status, headers, content = request('GET', login_path)
    assert status == 200, status
    csrf = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', content)
    assert csrf, 'CSRF input missing'
    cookie = header(headers, 'Set-Cookie').split(';', 1)[0]
    body = urlencode({'username': 'smoke-admin', 'password': 'synthetic-only-password',
                      'csrfmiddlewaretoken': csrf.group(1), 'next': PREFIX + '/'})
    assert cookie.startswith('sessionid='), 'Session-bound CSRF cookie missing'
    bad_body = urlencode({'username': 'smoke-admin', 'password': 'synthetic-only-password',
                          'csrfmiddlewaretoken': 'a' * 32})
    status, _, _ = request('POST', login_path, bad_body, {'Content-Type': 'application/x-www-form-urlencoded',
                            'Cookie': cookie})
    assert status == 403, 'Invalid CSRF token must be rejected'
    status, _, _ = request('POST', login_path, body, {'Content-Type': 'application/x-www-form-urlencoded',
                            'Cookie': cookie, 'Origin': 'https://untrusted.example.test'})
    assert status == 403, 'Untrusted Origin must be rejected'
    status, _, _ = request('POST', login_path, body, {'Content-Type': 'application/x-www-form-urlencoded',
                            'Cookie': cookie, 'Referer': 'https://untrusted.example.test/login/'})
    assert status == 403, 'Untrusted Referer must be rejected'
    status, headers, _ = request('POST', login_path, body, {'Content-Type': 'application/x-www-form-urlencoded',
                                  'Cookie': cookie})
    assert status == 302, status
    location = stripped_location(headers)
    cookies = [value.split(';', 1)[0] for key, value in headers if key.lower() == 'set-cookie']
    assert any(value.startswith('sessionid=') for value in cookies), 'Session cookie missing'
    status, _, content = request('GET', location, headers={'Cookie': '; '.join(cookies)})
    assert status == 200 and 'B2B' in content, status
    assert PREFIX + '/static/admin/css/base.css' in content, 'Ingress static URL missing'
    status, _, _ = request('GET', '/static/admin/css/base.css')
    assert status == 200, status
    print('Trusted ingress login, prefixed URLs and static assets passed.')


if __name__ == '__main__':
    main()
