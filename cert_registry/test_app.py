import json
import os
import ssl
import tempfile
import unittest

tmp = tempfile.TemporaryDirectory()
os.environ['CERT_REGISTRY_DB'] = os.path.join(tmp.name, 'test.sqlite3')
import app


def item(section, label, value):
    return {'section': section, 'label': label, 'value': value}


class RegistryTest(unittest.TestCase):
    def test_tls_verifies_hostname_and_complete_chain(self):
        context = app.registry_tls_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        if hasattr(ssl, 'VERIFY_X509_PARTIAL_CHAIN'):
            self.assertFalse(context.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN)

    def setUp(self):
        with app.db() as c:
            c.execute('DELETE FROM cert_registry_documents')
        self.data = {'headings': ['22.12.2026', '21.12.2031'], 'fields': [
            item('Сведения о документе', 'Регистрационный номер', 'BY/112 123'),
            item('Сведения о документе', 'Статус действия сертификата (декларации)', '(01) действует'),
            item('Изготовитель', 'Наименование хозяйствующего субъекта', 'Factory One'),
            item('Изготовитель', 'Наименование хозяйствующего субъекта', 'Factory Two'),
            item('Сведения об объекте оценки соответствия', 'Наименование объекта оценки соответствия', 'Приборы холодильные бытовые'),
            item('Сведения об объекте оценки соответствия', 'Идентификатор объекта оценки соответствия', 'торговой марки KRAÚFEN\nмодель RF-488W\nмодель RF-488B'),
            item('Сведения об объекте оценки соответствия', 'Иные сведения об объекте оценки соответствия, обеспечивающие его идентификацию', 'Испытания A+'),
        ]}

    def test_partial_combined_and_multiple_manufacturers(self):
        self.assertTrue(app.matches(self.data, '488 b', 'fridge', 'factory two'))
        self.assertTrue(app.matches(self.data, 'RF-488W', '', 'Factory One'))
        self.assertFalse(app.matches(self.data, '488B', 'washer', 'Factory Two'))
        self.assertFalse(app.matches(self.data, '488B', '', 'Factory Three'))

    def test_upsert_and_render_preserve_source(self):
        app.save('https://tsouz.belgiss.by/#!/nsps/certifs/1/view', self.data)
        self.data['fields'][1]['value'] = '(02) прекращён'
        app.save('https://tsouz.belgiss.by/#!/nsps/certifs/1/view', self.data)
        page = app.render({'model': ['488'], 'manufacturer': ['Two'], 'category': ['fridge']})
        self.assertIn('(02) прекращён', page)
        self.assertIn('RF-488W', page)
        self.assertIn('RF-488B', page)
        self.assertIn('Factory One', page)
        self.assertIn('Factory Two', page)
        self.assertIn('Испытания A+', page)
        with app.db() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM cert_registry_documents').fetchone()[0], 1)

    def test_html_escapes_source(self):
        self.data['fields'][2]['value'] = '<script>alert(1)</script>'
        app.save('https://tsouz.belgiss.by/#!/nsps/certifs/1/view', self.data)
        self.assertNotIn('<script>alert(1)</script>', app.render({}))


if __name__ == '__main__':
    unittest.main()
