"""Exercise session-bound CSRF through the disposable trusted proxy."""
import http.client
import re
from urllib.parse import urlencode


def request(method, path, body=None, headers=None):
    connection = http.client.HTTPConnection('172.30.32.10', 8098, timeout=10)
    values = {'Host': '192.168.1.90:8098'}
    values.update(headers or {})
    connection.request(method, path, body=body, headers=values)
    response = connection.getresponse()
    result = response.status, response.getheaders(), response.read().decode('utf-8', 'replace')
    connection.close()
    return result


for path in ('/login/', '/buyer/login/'):
    status, headers, content = request('GET', path)
    assert status == 200, (path, status)
    token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', content).group(1)
    cookie = next(value.split(';', 1)[0] for key, value in headers
                  if key.lower() == 'set-cookie' and value.startswith('sessionid='))
    common = {'Cookie': cookie, 'Content-Type': 'application/x-www-form-urlencoded'}
    def post(csrf, headers=None):
        return request('POST', path, urlencode({'csrfmiddlewaretoken': csrf, 'username': '', 'password': ''}),
                       {**common, **(headers or {})})[0]
    assert post('a' * 32) == 403, 'Invalid CSRF token accepted'
    assert post(token, {'Origin': 'https://attacker.example'}) == 403, 'Untrusted origin accepted'
    assert post(token, {'Referer': 'https://attacker.example/'}) == 403, 'Untrusted referer accepted'
    assert post(token) == 200, 'Valid session token rejected without provenance headers'
print('Staff and buyer proxy CSRF protections passed.')
