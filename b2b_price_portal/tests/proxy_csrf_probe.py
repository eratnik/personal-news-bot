"""Exercise session-bound CSRF through the disposable trusted proxy."""
import http.client
import re
import time
from urllib.parse import urlencode


def request(method, path, body=None, headers=None):
    # nginx deliberately throttles login endpoints to ten requests/minute.
    # This probe makes multiple consecutive checks from one synthetic IP.
    time.sleep(6.1)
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
    for label, csrf, extra, expected in (
            ('invalid token', 'a' * 32, {}, 403),
            ('untrusted origin', token, {'Origin': 'https://attacker.example'}, 403),
            ('untrusted referer', token, {'Referer': 'https://attacker.example/'}, 403),
            ('valid session token', token, {}, 200)):
        result = post(csrf, extra)
        assert result == expected, (path, label, result, expected)
print('Staff and buyer proxy CSRF protections passed.')
