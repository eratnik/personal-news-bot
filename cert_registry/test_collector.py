import unittest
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
