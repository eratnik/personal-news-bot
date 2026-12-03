"""Bounded HTTPS retrieval pinned to a verified public address on each hop."""
import http.client
import ipaddress
import socket
import ssl
import time
from urllib.parse import urljoin, urlsplit

MAX_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 3


def checked_target(url, allowed_hosts):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError('Разрешены только HTTPS-адреса без учётных данных')
    if parsed.port not in (None, 443):
        raise ValueError('Разрешён только HTTPS-порт 443')
    host = parsed.hostname.rstrip('.').lower()
    if host not in {x.rstrip('.').lower() for x in allowed_hosts}:
        raise ValueError('Хост не входит в разрешённый список')
    addresses = {info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    if not addresses or any(not ipaddress.ip_address(a).is_global for a in addresses):
        raise ValueError('Адрес хоста не является публичным')
    return parsed, sorted(addresses)[0]


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, ip):
        super().__init__(host, 443, timeout=15, context=ssl.create_default_context())
        self.ip = ip

    def connect(self):
        sock = socket.create_connection((self.ip, 443), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def download_https(url, allowed_hosts):
    deadline = time.monotonic() + 60
    for redirects in range(MAX_REDIRECTS + 1):
        if time.monotonic() > deadline:
            raise ValueError('Превышено время загрузки')
        parsed, ip = checked_target(url, allowed_hosts)
        conn = PinnedHTTPSConnection(parsed.hostname, ip)
        try:
            path = parsed.path or '/'
            if parsed.query:
                path += '?' + parsed.query
            conn.request('GET', path, headers={'Accept': 'application/octet-stream', 'User-Agent': 'B2B-Price-Portal/1'})
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader('Location')
                if not location or redirects == MAX_REDIRECTS:
                    raise ValueError('Некорректное перенаправление')
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise ValueError(f'Источник ответил HTTP {response.status}')
            size = response.getheader('Content-Length')
            try:
                expected_size = int(size) if size is not None else None
            except ValueError as exc:
                raise ValueError('Некорректный размер ответа') from exc
            if expected_size is not None and (expected_size < 0 or expected_size > MAX_BYTES):
                raise ValueError('Некорректный размер файла или превышен лимит')
            chunks, length = [], 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError('Превышено время загрузки')
                if conn.sock is not None:
                    conn.sock.settimeout(min(15, remaining))
                # read() may wait to fill the whole buffer while a server trickles
                # bytes indefinitely; read1() returns after one underlying read.
                chunk = response.read1(min(65536, MAX_BYTES + 1 - length))
                if not chunk:
                    break
                length += len(chunk)
                if length > MAX_BYTES:
                    raise ValueError('Файл превышает лимит размера')
                chunks.append(chunk)
            if not length:
                raise ValueError('Получен пустой файл')
            if expected_size is not None and length != expected_size:
                raise ValueError('Файл получен не полностью')
            return b''.join(chunks)
        finally:
            conn.close()
    raise ValueError('Превышено число перенаправлений')
