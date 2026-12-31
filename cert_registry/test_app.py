import json
import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from email.message import Message
from types import SimpleNamespace

tmp = tempfile.TemporaryDirectory()
os.environ['CERT_REGISTRY_DB'] = os.path.join(tmp.name, 'test.sqlite3')
import app
import api_bridge


def item(section, label, value):
    return {'section': section, 'label': label, 'value': value}


class RegistryTest(unittest.TestCase):
    def test_v1_not_rewritten_after_each_collection_step(self):
        state={'last_attempt':0,'last_success':0,'error':''}
        with patch.object(app,'v1_export',state), patch.object(app,'options',return_value={'refresh_hours':24}), \
             patch.object(app,'tick',return_value=(2000,'ok')), patch.object(app.procurement_export,'publish') as publish, \
             patch.object(app.time,'monotonic',side_effect=[1000,1000,1001,22600,22600]):
            app.run_collection()
            app.run_collection()
            app.run_collection()
        self.assertEqual(publish.call_count,2)

    def test_scheduler_retries_after_rate_limit(self):
        class FakeEvent:
            calls = []
            def wait(self, delay=None):
                self.calls.append(delay)
                return delay is None
            def clear(self): pass
        event = FakeEvent()
        with patch.object(app, 'schedule_changed', event), \
             patch.object(app, 'options', return_value={'refresh_hours': 24}), \
             patch.object(app.time, 'time', return_value=1000), \
             patch.object(app, 'blocked_until', return_value=1900), \
             patch.object(app, 'start_collection', side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                app.scheduler()
        self.assertEqual(event.calls, [None, 905])

    def test_rate_limit_is_persisted_and_blocks_new_requests(self):
        class LimitedResponse:
            status = 429
            headers = Message()
            headers['Retry-After'] = '3600'
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self, _): return b'too many requests'
        class Route:
            request = SimpleNamespace(url='https://api.belgiss.by/nsps/example', method='GET',
                                      headers={}, post_data_buffer=None)
            def fulfill(self, **kwargs): self.result = kwargs
            def abort(self, *_): self.result = 'aborted'
        old_blocked = api_bridge._blocked_until
        old_last = api_bridge._last_request
        try:
            api_bridge._blocked_until = 0
            api_bridge._last_request = 0
            with tempfile.TemporaryDirectory() as tmpdir, \
                 patch.object(api_bridge, 'RATE_FILE', Path(tmpdir) / 'rate.json'), \
                 patch.object(api_bridge.time, 'time', return_value=1000000), \
                 patch.object(api_bridge.time, 'monotonic', return_value=100), \
                 patch.object(api_bridge, 'build_opener', return_value=SimpleNamespace(open=lambda *_a, **_kw: LimitedResponse())):
                first, second = Route(), Route()
                api_bridge.forward(first)
                self.assertEqual(first.result['status'], 429)
                api_bridge._blocked_until = 0
                self.assertEqual(api_bridge.blocked_until(), 1003600)
                api_bridge.forward(second)
                self.assertEqual(second.result, 'aborted')
        finally:
            api_bridge._blocked_until = old_blocked
            api_bridge._last_request = old_last

    def test_api_bridge_restricts_destinations_and_forwards_response(self):
        self.assertTrue(api_bridge.allowed_url('https://api.belgiss.by/nsps/example'))
        for url in ('http://api.belgiss.by/x', 'https://api.belgiss.by.evil.test/x',
                    'https://user@api.belgiss.by/x', 'https://api.belgiss.by:444/x'):
            self.assertFalse(api_bridge.allowed_url(url))
        with self.assertRaises(ValueError):
            api_bridge.ApiRedirects().redirect_request(None, None, 302, '', {}, 'https://evil.test/')
        class FakeResponse:
            status = 200
            headers = Message()
            headers['Content-Type'] = 'application/json'
            headers['Access-Control-Allow-Origin'] = 'https://tsouz.belgiss.by'
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self, _): return b'{"ok":true}'
        class Route:
            request = SimpleNamespace(url='https://api.belgiss.by/nsps/example', method='GET',
                                      headers={'accept': 'application/json'}, post_data_buffer=None)
            def fulfill(self, **kwargs): self.result = kwargs
            def abort(self, *_): self.result = 'aborted'
        route = Route()
        with patch.object(api_bridge, 'build_opener', return_value=SimpleNamespace(open=lambda *_a, **_kw: FakeResponse())):
            api_bridge.forward(route)
        self.assertEqual(route.result['status'], 200)
        self.assertEqual(route.result['body'], b'{"ok":true}')
        self.assertEqual(route.result['headers']['Access-Control-Allow-Origin'], 'https://tsouz.belgiss.by')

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

    def test_existing_card_is_skipped_only_while_fresh(self):
        url = 'https://tsouz.belgiss.by/#!/nsps/certifs/1/view'
        app.save(url, self.data)
        self.assertTrue(app.already_saved_since(url, '2000-01-01T00:00:00+00:00'))
        self.assertFalse(app.already_saved_since(url, '2999-01-01T00:00:00+00:00'))
        self.assertFalse(app.already_saved_since(url + 'missing', '2000-01-01T00:00:00+00:00'))

    def test_html_escapes_source(self):
        self.data['fields'][2]['value'] = '<script>alert(1)</script>'
        app.save('https://tsouz.belgiss.by/#!/nsps/certifs/1/view', self.data)
        self.assertNotIn('<script>alert(1)</script>', app.render({}))


    def test_six_filters_and_paging(self):
        self.data['headings'] = ['01.01.2010','31.12.2099']
        self.data['fields'].append(item('Объект','Наименованиe вида объекта оценки соответствия','Партия'))
        with app.db() as c:
            for n in range(21):
                self.data['fields'][0]['value'] = f'BY-{n:03}'
                app.persist(c,f'https://tsouz.belgiss.by/#!/nsps/certifs/{n}/view',self.data,1700000000+n)
        filters = dict(model=['488 B'],manufacturer=['Factory two'],category=['fridge'],
                       kind=['паРТ'],name=['ХОЛОДИЛЬНЫЕ'],status=['active'])
        first = app.render(filters)
        self.assertIn('<details class="status"><summary>',first)
        self.assertIn('Найдено: 21. Страница 1 из 2.', first)
        self.assertEqual(first.count('<article>'),20)
        self.assertNotIn('BY-000',first)
        for k,v in filters.items():
            self.assertIn(f'type="hidden" name="{k}" value="{v[0]}"',first)
        second = app.render(dict(filters,page=['999']))
        self.assertIn('BY-000',second)
        self.assertEqual(second.count('<article>'),1)
        for k in filters:
            self.assertIn('Найдено: 0', app.render(dict(filters, **{k:['не существует']})))
        self.assertNotIn('<script>',app.render({'kind':['"><script>']}))

    def test_status_dates_and_pending(self):
        url = 'https://tsouz.belgiss.by/#!/nsps/certifs/999/view'
        for status,end,expected in [('01','23.12.2026','active'),('01','','active'),
                                   ('01','22.12.2026','inactive'),('03','','inactive'),('88','','unknown')]:
            self.data['fields'][1]['value'] = f'({status})'
            self.data['headings'] = ['01.12.2026',end]
            app.save(url,self.data)
            with patch.object(app,'stamp_iso',return_value='2026-12-23'):
                self.assertIn('Найдено: 1',app.render({'status':[expected]}))
        with app.db() as c:
            c.execute("INSERT OR REPLACE INTO registry_queue(url,pending,checked,changed) VALUES(?,1,1,2)",(url,))
        self.data['fields'][1]['value']='(01) действует'
        app.save(url,self.data)
        self.assertIn('Найдено: 1',app.render({'status':['unknown']}))
        self.assertIn('Найдено: 0',app.render({'status':['active']}))

    def test_upgrade_and_rollback(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app,'DB',str(Path(folder)/'old.db')):
            with app.sqlite3.connect(app.DB) as conn:
                conn.execute('CREATE TABLE cert_registry_documents(url TEXT PRIMARY KEY, updated TEXT, data TEXT)')
                conn.execute('INSERT INTO cert_registry_documents VALUES(?,?,?)',('source','2026-12-01',json.dumps(self.data)))
            conn.close()
            with patch.object(app,'stats',side_effect=ValueError):
                self.assertIn('RF-488W',app.render({'name':['бытовые']}))
            with self.assertRaises(RuntimeError), app.db() as c:
                app.persist(c,'source',{'fields':[]},12345)
                raise RuntimeError('interrupted')
            self.assertIn('RF-488W',app.render({'name':['бытовые']}))


if __name__ == '__main__':
    unittest.main()
