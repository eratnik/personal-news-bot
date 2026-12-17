import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor
import registry_match


class RegistryMatchTests(unittest.TestCase):
    def test_exact_model_code_and_host_restriction(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'records.json'
            self.assertIsNone(registry_match.lookup('BEKO WSPE6H612W', path))
            path.write_text(json.dumps({'version': 1, 'records': [
                {'title': 'Запись 1. Стиральная машина BEKO WSPE6H612W', 'measure': 'Запрет',
                 'url': 'https://danger.gskp.by/products-registry?year_number=1'},
                {'title': 'Запись 2. Стиральная машина BEKO WSPE6H612W', 'measure': 'Запрет',
                 'url': 'https://evil.example/products-registry?year_number=2'},
                {'title': 'Запись 3. Стиральная машина BEKO WSPE6H612X', 'measure': 'Запрет',
                 'url': 'https://danger.gskp.by/products-registry?year_number=3'}]}, ensure_ascii=False), encoding='utf8')
            matches = registry_match.lookup('BEKO WSPE6H612W', path)
            self.assertEqual(len(matches), 1)
            self.assertIn('year_number=1', matches[0]['url'])
            self.assertEqual(registry_match.lookup('BEKO NONEXIST123', path), [])

    def test_unavailable_registry_is_not_reported_as_no_matches(self):
        with patch.object(monitor.registry_match, 'lookup', return_value=None):
            self.assertIn('Данные реестра пока недоступны', monitor.registry_matches_view('Товар'))
        with patch.object(monitor.registry_match, 'lookup', return_value=[]):
            self.assertIn('не найдены', monitor.registry_matches_view('Товар'))

    def test_external_registry_text_is_escaped_in_card(self):
        value = [{'title': '<script>WSPE6H612W</script>', 'measure': '<b>', 'codes': 'WSPE6H612W',
                  'url': 'https://danger.gskp.by/products-registry?year_number=1'}]
        with patch.object(monitor.registry_match, 'lookup', return_value=value):
            markup = monitor.registry_matches_view('BEKO WSPE6H612W')
        self.assertNotIn('<script>', markup)
        self.assertIn('&lt;script&gt;', markup)

    def test_spaced_and_cyrillic_model_codes_are_compared(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'records.json'
            path.write_text(json.dumps({'version': 1, 'records': [
                {'title': '1. Морозильник ATLANT MX 2822-80', 'measure': 'Запрет',
                 'url': 'https://danger.gskp.by/products-registry?year_number=1'}]}, ensure_ascii=False), encoding='utf8')
            self.assertEqual(len(registry_match.lookup('ATLANT МХ-2822-80', path)), 1)


if __name__ == '__main__':
    unittest.main()
