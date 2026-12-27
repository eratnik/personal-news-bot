import socket
import unittest
from unittest.mock import MagicMock, patch
from inventory.fetch import checked_target, download_https


class FetchTests(unittest.TestCase):
    @patch('inventory.fetch.socket.getaddrinfo')
    def test_blocks_private_and_mixed_resolution(self, resolver):
        resolver.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443)),
                                 (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))]
        with self.assertRaises(ValueError):
            checked_target('https://supplier.example/a', ['supplier.example'])

    def test_host_allowlist_and_http_are_required(self):
        with self.assertRaises(ValueError):
            checked_target('http://supplier.example/a', ['supplier.example'])
        with self.assertRaises(ValueError):
            checked_target('https://other.example/a', ['supplier.example'])

    @patch('inventory.fetch.time.monotonic', side_effect=[0, 0, 0, 61])
    @patch('inventory.fetch.PinnedHTTPSConnection')
    @patch('inventory.fetch.socket.getaddrinfo')
    def test_slow_trickle_hits_overall_deadline(self, resolver, connection, clock):
        resolver.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))]
        conn = connection.return_value
        response = MagicMock(status=200)
        response.getheader.return_value = None
        response.read1.return_value = b'x'
        conn.getresponse.return_value = response
        with self.assertRaisesRegex(ValueError, 'время загрузки'):
            download_https('https://supplier.example/a', ['supplier.example'])
        response.read1.assert_called_once()
        response.read.assert_not_called()
        conn.close.assert_called_once()

    @patch('inventory.fetch.PinnedHTTPSConnection')
    @patch('inventory.fetch.socket.getaddrinfo')
    def test_redirect_to_private_address_is_blocked_before_connect(self, resolver, connection):
        resolver.side_effect = [
            [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))],
            [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))],
        ]
        response = MagicMock(status=302)
        response.getheader.return_value = 'https://internal.example/secret'
        connection.return_value.getresponse.return_value = response
        with self.assertRaisesRegex(ValueError, 'публичным'):
            download_https('https://supplier.example/a', ['supplier.example', 'internal.example'])
        self.assertEqual(connection.call_count, 1)

    @patch('inventory.fetch.PinnedHTTPSConnection')
    @patch('inventory.fetch.socket.getaddrinfo')
    def test_incomplete_response_does_not_return_partial_csv(self, resolver, connection):
        resolver.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))]
        response = MagicMock(status=200)
        response.getheader.return_value = '100'
        response.read1.side_effect = [b'header\nvalid;partial\n', b'']
        connection.return_value.getresponse.return_value = response
        with self.assertRaisesRegex(ValueError, 'не полностью'):
            download_https('https://supplier.example/a', ['supplier.example'])
