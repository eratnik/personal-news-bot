import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET

import app
import registry_sync as sync
from test_collector import detail, listing


def page(items, number=1, pages=1):
    rows = ''.join(f'<item><documents_id>{key}</documents_id><DocStatusCode>{value}</DocStatusCode>'
                   f'<DocValidityDate>31.12.2099</DocValidityDate></item>' for key,value in items.items())
    return ET.fromstring(f'<response><items>{rows}</items><_meta><currentPage>{number}</currentPage>'
                         f'<pageCount>{pages}</pageCount></_meta></response>')


class QueueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for obj, key, value in [(app,'DB',str(Path(tmp.name)/'test.db')), (sync,'blocked_until',lambda:0)]:
            p = patch.object(obj,key,value)
            p.start()
            self.addCleanup(p.stop)
        self.now = time.time()+1
        self.calls = []
        self.rows = {1:'03',2:'01'}
        self.limit = 10000

    def fetch(self, url):
        self.calls.append(url)
        if 'light?' in url:
            return page(self.rows)
        ident = int(url.split('/')[-1])
        root = detail(ident)
        root.find('.//DocStatusCode').text = self.rows[ident]
        return root

    def step(self, fetch=None, manual=False):
        due, message = sync.tick(app.db,app.persist,fetch or self.fetch,24,self.limit,manual,lambda:self.now)
        self.now = due
        return message

    def metrics(self):
        with app.db() as c:
            return dict(sync.stats(c,self.now-1)[0])

    def test_completed_scan_gets_scope_bound_id(self):
        for _ in range(3):
            self.step()
        with app.db() as c:
            state = sync.load(c)
            self.assertEqual(state['scan_result'],'complete')
            self.assertTrue(state['last_complete_id'])
            self.assertEqual(state['last_complete_scope'],list(sync.TERMS))
            self.assertFalse(state['scan_in_progress'])

    def test_404_is_not_revocation_and_can_recover(self):
        for _ in range(5):
            self.step()
        url=sync.BASE+'2/view'
        with app.db() as c:
            before=c.execute('SELECT data FROM cert_registry_documents WHERE url=?',(url,)).fetchone()[0]
            c.execute('UPDATE registry_queue SET pending=1,retry=0 WHERE url=?',(url,))
            state=sync.load(c)
            state.update(scan_due=self.now+sync.DAY,quick_due=self.now+sync.DAY,next_request=0)
            sync.store(c,state)
        start=self.now
        def not_found(_):
            raise OSError('HTTPError HTTP Error 404: Not Found')
        self.step(not_found)
        with app.db() as c:
            retry,error=c.execute('SELECT retry,error FROM registry_queue WHERE url=?',(url,)).fetchone()
            self.assertGreaterEqual(retry,start+7*sync.DAY)
            self.assertIn('404',error)
            self.assertEqual(c.execute('SELECT data FROM cert_registry_documents WHERE url=?',(url,)).fetchone()[0],before)
            self.assertIn('срок завершения неизвестен',dict(sync.stats(c,start)[0])['Прогноз первичной загрузки'])
        self.now=retry+1
        with app.db() as c:
            state=sync.load(c)
            state.update(scan_due=self.now+sync.DAY,quick_due=self.now+sync.DAY,next_request=0)
            sync.store(c,state)
        self.step()
        with app.db() as c:
            self.assertEqual(c.execute('SELECT error FROM registry_queue WHERE url=?',(url,)).fetchone()[0],'')

    def test_404_keeps_preliminary_record_and_retries(self):
        for _ in range(3):
            self.step()
        with app.db() as c:
            state=sync.load(c)
            state.update(scan_due=self.now+sync.DAY,quick_due=self.now+sync.DAY,next_request=0)
            sync.store(c,state)
        start=self.now
        def not_found(_):
            raise OSError('HTTPError HTTP Error 404: Not Found')
        self.step(not_found)
        url=sync.BASE+'2/view'
        with app.db() as c:
            retry,checked,error=c.execute('SELECT retry,checked,error FROM registry_queue WHERE url=?',(url,)).fetchone()
            self.assertGreaterEqual(retry,start+7*sync.DAY)
            self.assertEqual(checked,0)
            self.assertIn('404',error)
            self.assertIsNotNone(c.execute('SELECT preview FROM registry_catalog WHERE url=?',(url,)).fetchone()[0])

    def test_priority_dedup_incremental_change_and_background(self):
        for _ in range(3):
            self.step()
        self.assertEqual(self.metrics()['Осталось загрузить'],2)
        self.step()
        self.assertTrue(self.calls[-1].endswith('/2'))
        self.step()
        self.assertTrue(self.calls[-1].endswith('/1'))
        self.assertEqual(self.metrics()['Загружено карточек'],2)
        self.assertEqual(self.metrics()['Действуют по известному статусу и датам (01)'],1)
        for _ in range(3):
            self.step()
        self.assertEqual(self.metrics()['В очереди с учётом перепроверок'],0)
        self.rows[2] = '03'
        for _ in range(3):
            self.step()
        self.assertEqual(self.metrics()['В очереди с учётом перепроверок'],1)
        self.assertIn('Ожидается перепроверка',app.render({}))
        self.step()
        self.assertEqual([x[-1] for x in self.calls if 'light?' not in x],['2','1','2'])
        self.assertEqual(self.metrics()['Изменились за 24 ч'],1)
        self.now += 181*sync.DAY
        for _ in range(3):
            self.step()
        self.assertEqual(self.metrics()['В очереди с учётом перепроверок'],2)

    def test_migration_preserves_fresh_documents_and_xml(self):
        url = sync.BASE+'1/view'
        app.save(url,sync.parse_detail(detail(1)))
        for _ in range(4):
            self.step()
        self.assertEqual(len(self.calls),4)
        self.assertTrue(self.calls[-1].endswith('/2'))
        with app.db() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM cert_registry_raw_xml').fetchone()[0],2)
        self.assertIn('BY-1',app.render({}))

    def test_resume_page_after_limits_and_restart(self):
        self.step(lambda _:listing(1))
        start = self.now
        def fail(url):
            self.assertEqual(parse_qs(urlsplit(url).query)['page'],['2'])
            raise sync.RateLimited()
        self.assertIn('429',self.step(fail))
        self.assertEqual(self.now,start+900)
        self.now = start+1
        self.step(manual=True)
        self.assertFalse(self.calls)
        self.step(fail)
        self.assertEqual(self.now,start+2700)
        with app.db() as c:
            self.assertEqual(sync.load(c)['interval'],202)
        self.step(lambda _:listing(2))
        with app.db() as c:
            self.assertEqual(sync.load(c)['term'],1)
            self.assertEqual(c.execute('SELECT count(*) FROM registry_queue').fetchone()[0],2)

    def test_detail_429_retry_after_and_adaptation(self):
        for _ in range(3):
            self.step()
        stop = self.now+4000
        def fail(url):
            self.assertTrue(url.endswith('/2'))
            raise sync.RateLimited()
        with patch.object(sync,'blocked_until',side_effect=[0,stop,stop]):
            self.step(fail)
        self.assertEqual(self.now,stop)
        with app.db() as c:
            s = sync.load(c)
            s['successes']=59
            sync.store(c,s)
        self.step()
        self.assertTrue(self.calls[-1].endswith('/2'))
        with app.db() as c:
            self.assertEqual(sync.load(c)['interval'],128)

    def test_failed_card_does_not_block_others(self):
        for _ in range(3):
            self.step()
        self.assertIn('Ошибка',self.step(lambda _:detail(99)))
        self.step()
        self.assertTrue(self.calls[-1].endswith('/1'))
        self.assertEqual(self.metrics()['Ошибок карточек в очереди'],1)
        self.step()
        self.assertEqual(self.metrics()['Ошибок карточек в очереди'],0)

    def test_limit_is_visible_and_incomplete_scan_not_success(self):
        self.limit=1
        for _ in range(3):
            self.step()
        self.assertIn('Достигнут лимит',app.render({}))
        self.assertEqual(self.metrics()['Последняя полная сверка списков'],'—')
        self.assertEqual(self.metrics()['Осталось загрузить'],1)

    def test_bad_list_preserves_position(self):
        self.assertIn('Ошибка', self.step(lambda _: ET.fromstring('<response/>')))
        with app.db() as c:
            s=sync.load(c)
            self.assertEqual((s['term'],s['page'],s['last_scan']),(0,1,0))

    def scan_page(self,root):
        with app.db() as c:
            s=sync.load(c)
            sync.scan(c,s,root,self.now,10000,24)
            sync.store(c,s)
        self.now+=90

    def test_10000_cached_and_25_changed(self):
        for term, size in enumerate([5000,3000,2000]):
            for n in range(size//100):
                first = [0,5000,8000][term]+100*n
                self.scan_page(page({i:'01' for i in range(first,first+100)},n+1,size//100))
        self.assertEqual(self.metrics()['Осталось загрузить'],10000)
        with app.db() as c:
            c.execute('UPDATE registry_queue SET checked=?,pending=0',(self.now,))
        self.now += sync.DAY
        for term,size in enumerate([5000,3000,2000]):
            for n in range(size//100):
                first = [0,5000,8000][term]+100*n
                self.scan_page(page({i:'03' if i<25 else '01' for i in range(first,first+100)},n+1,size//100))
        self.assertEqual(self.metrics()['В очереди с учётом перепроверок'],25)

