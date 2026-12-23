import unittest
import tempfile
from pathlib import Path
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError
from email.message import Message
from types import SimpleNamespace
from unittest.mock import patch

import collector


def listing(page, total=2):
    return ET.fromstring(f'<response><items><item><documents_id>{page}</documents_id></item></items><_meta><pageCount>{total}</pageCount></_meta></response>')


def detail(identifier):
    return ET.fromstring(f'''<response><documents_id>{identifier}</documents_id><nsps>1</nsps><certdecltr_ConformityDocDetails>
    <DocId>BY-{identifier}</DocId><DocStatusDetails><DocStatusCode>03</DocStatusCode></DocStatusDetails>
    <TechnicalRegulationObjectDetails><ProductDetails><item><ProductName>холодильник</ProductName></item></ProductDetails></TechnicalRegulationObjectDetails>
    </certdecltr_ConformityDocDetails></response>''')


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(collector, 'CURSOR_FILE', Path(self.tmp.name) / 'cursor.json')
        p.start()
        self.addCleanup(p.stop)

    def test_resume_after_429_skips_already_saved_cards(self):
        calls, saved = [], {}
        listing_xml = ET.fromstring('<response><items><item><documents_id>1</documents_id></item><item><documents_id>2</documents_id></item></items><_meta><pageCount>1</pageCount></_meta></response>')
        fail_once = [True]
        def fetch(url):
            calls.append(url)
            if 'tsouz-certifs-light?' in url:
                return listing_xml
            identifier = url.rsplit('/', 1)[-1]
            if identifier == '2' and fail_once[0]:
                fail_once[0] = False
                raise collector.RateLimited('HTTP 429')
            return detail(identifier)
        def save(url, data): saved[url] = data
        def exists(url, _since): return url in saved
        with patch.object(collector, 'blocked_until', return_value=0):
            first, errors = collector.collect(save, 100, lambda _: None, fetch=fetch, already_saved=exists)
            self.assertEqual(first, {'1'})
            self.assertTrue(errors)
            self.assertTrue(collector.CURSOR_FILE.exists())
            second, errors = collector.collect(save, 100, lambda _: None, fetch=fetch, already_saved=exists)
        self.assertEqual(second, {'1', '2'})
        self.assertFalse(errors)
        self.assertFalse(collector.CURSOR_FILE.exists())
        self.assertEqual(sum(url.endswith('/tsouz-certifs/1') for url in calls), 1)
        self.assertEqual(sum(url.endswith('/tsouz-certifs/2') for url in calls), 2)

    def test_api_429_records_retry_after(self):
        headers = Message()
        headers['Retry-After'] = '1800'
        def fail(*_args, **_kwargs):
            raise HTTPError('https://api.belgiss.by/', 429, 'rate limit', headers, None)
        with patch.object(collector, 'blocked_until', return_value=0), \
             patch.object(collector, 'remember_limit', return_value='later') as remember, \
             patch.object(collector, 'build_opener', return_value=SimpleNamespace(open=fail)):
            with self.assertRaises(collector.RateLimited):
                collector.get_xml('https://api.belgiss.by/tsouz/tsouz-certifs-light')
        remember.assert_called_once_with('1800')

    def test_pagination_deduplication_and_status(self):
        calls, saved = [], {}
        def fetch(url):
            calls.append(url)
            if 'tsouz-certifs-light?' in url:
                return listing(int(parse_qs(urlsplit(url).query)['page'][0]))
            return detail(url.rsplit('/', 1)[-1])
        with patch.object(collector, 'blocked_until', return_value=0):
            found, errors = collector.collect(lambda url, obj: saved.update({url: obj}), 100, lambda _: None, fetch=fetch)
        self.assertEqual(found, {'1', '2'})
        self.assertFalse(errors)
        self.assertEqual(sum('tsouz-certifs/' in url for url in calls), 2)
        self.assertTrue(any('(03) прекращён' in field['value'] for data in saved.values() for field in data['fields']))

    def test_429_stops_all_queries(self):
        calls = []
        def fetch(url):
            calls.append(url)
            raise collector.RateLimited('HTTP 429')
        with patch.object(collector, 'blocked_until', return_value=0):
            found, errors = collector.collect(lambda *_: None, 100, lambda _: None, fetch=fetch)
        self.assertFalse(found)
        self.assertEqual(len(calls), 1)
        self.assertIn('429', errors[0])

    def test_invalid_listing_is_not_reported_as_empty_success(self):
        with patch.object(collector, 'blocked_until', return_value=0):
            found, errors = collector.collect(lambda *_: None, 100, lambda _: None, fetch=lambda _: ET.fromstring('<response/>'))
        self.assertFalse(found)
        self.assertEqual(len(errors), 3)


if __name__ == '__main__':
    unittest.main()
