import socket
import unittest
from unittest.mock import patch
from inventory.fetch import checked_target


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
