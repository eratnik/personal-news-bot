import hashlib
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor


class AuditSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data, self.old_options = monitor.DATA, monitor.OPTIONS
        monitor.DATA, monitor.OPTIONS = Path(self.tmp.name), {}
        monitor.initialize()

    def tearDown(self):
        monitor.DATA, monitor.OPTIONS = self.old_data, self.old_options
        self.tmp.cleanup()

    def test_account_rate_limit_survives_restart_and_not_shared_by_colleagues(self):
        good = hashlib.sha256(b'alice:correct').digest()
        wrong = hashlib.sha256(b'alice:wrong').digest()
        now = 1760000000
        for i in range(5):
            self.assertEqual(monitor.check_editor_login('alice', wrong, (good,), now+i), 'invalid')
        monitor.initialize()
        self.assertEqual(monitor.check_editor_login('alice', good, (good,), now+10), 'blocked')
        bob = hashlib.sha256(b'bob:correct').digest()
        self.assertEqual(monitor.check_editor_login('bob', bob, (good, bob), now+10), 'ok')
        self.assertEqual(monitor.check_editor_login('alice', good, (good,), now+305), 'ok')
        with monitor.database() as db:
            self.assertIsNone(db.execute('SELECT * FROM editor_login_failures').fetchone())
            events = {r['result']: r['count'] for r in db.execute('SELECT result,count FROM editor_login_events')}
            self.assertEqual(events, {'invalid': 5, 'blocked': 1})

    def test_redirect_is_checked_before_request(self):
        handler = monitor.FeedRedirectHandler()
        req = urllib.request.Request('https://supplier.example/feed')
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, 'Found', {}, 'http://example.test/data')
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, 'Found', {}, 'https://user:pass@example.test/data')
        result = handler.redirect_request(req, None, 302, 'Found', {}, 'https://other.example/data')
        self.assertEqual(result.full_url, 'https://other.example/data')

    def test_initial_feed_url_is_checked_before_open(self):
        with patch.object(monitor.urllib.request, 'build_opener') as opener:
            with self.assertRaises(ValueError):
                monitor.download('http://example.test/feed')
            opener.assert_not_called()


if __name__ == '__main__':
    unittest.main()
