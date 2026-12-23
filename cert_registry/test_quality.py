import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
import alerts
import app
import quality
import registry_sync as sync
import test_optimization as fixtures
from test_collector import detail
from test_sync import page


class Quality(unittest.TestCase):
    setUp=fixtures.Optimization.setUp
    step=fixtures.Optimization.step

    def test_interleave(self):
        for slot in 'LLLDLDLDLR':
            if slot=='L':
                self.step(page({n:'01' for n in range(1,10)},1+sum('light?' in u for u in self.calls),12))
            else:
                self.step(detail(1+sum('light?' not in u for u in self.calls)))
            self.assertEqual('light?' in self.calls[-1],slot=='L')
        with app.db() as c:
            self.assertEqual(sync.load(c)['page'],7)
            self.assertEqual(c.execute('SELECT count(*) FROM cert_registry_documents').fetchone()[0],4)

    def test_delta_and_protection(self):
        url=sync.BASE+'1/view'
        with app.db() as c:
            sync.initialize(c)
            c.execute('INSERT INTO registry_queue(url) VALUES(?)',(url,))
            sync.detail(c,url,detail(1),self.now,app.persist)
            with patch.object(app,'index_card',side_effect=AssertionError):
                sync.detail(c,url,detail(1),self.now+1,app.persist)
            changed=detail(1)
            changed.find('.//DocStatusCode').text='01'
            changed.find('.//ProductName').text='холодильник XM-122'
            sync.detail(c,url,changed,self.now+2,app.persist)
            bad=detail(1)
            bad.find('.//ProductName').text=''
            with self.assertRaises(ValueError):
                sync.detail(c,url,bad,self.now+3,app.persist)
        h=app.render({})
        self.assertIn('История изменений',h)
        self.assertIn('XM-122',h)
        self.assertIn('прекращён',h)

    def test_archive(self):
        now=self.now
        self.assertEqual(quality.page_due([('01','','')],now),now)
        self.assertEqual(quality.page_due([('03','','')],now),now+7*86400)
        due=quality.page_due([('03','','2010-01-01')],now)
        self.assertEqual(due,now+30*86400)
        with app.db() as c:
            sync.initialize(c)
            s=dict(count=100,last_complete=now)
            c.executemany('INSERT INTO registry_pages VALUES(0,?,?)',[(n,due) for n in range(1,5)])
            self.assertEqual(quality.next_page(c,s,now,0,2,5,10000),4)
            self.assertEqual(s['skipped'],2)
            self.assertEqual(quality.next_page(c,s,due,0,2,5,10000),2)

    def test_listing_quality_and_webhook(self):
        r=fixtures.listing(fixtures.sample())
        ET.SubElement(r.find('_meta'),'totalCount').text='100'
        self.step(r)
        with app.db() as c:
            s=sync.load(c)
            r.find('_meta/totalCount').text='50'
            quality.validate_list(c,s,self.now,r,r.findall('items/item'),0,1)
            self.assertTrue(s['suspect'])
            self.assertIn('сократилось',s['drop_warning'])
            bad=ET.fromstring('<response><items><item><documents_id>2</documents_id></item></items></response>')
            with self.assertRaises(ValueError):
                quality.validate_list(c,s,self.now,bad,bad.findall('items/item'),0,1)
            self.assertIn('local_only: true',alerts.automation(c))
        sent=[]
        alerts.check(app.db,self.now,sent.append)
        self.assertFalse(sent)
        alerts.check(app.db,self.now+22000,sent.append)
        alerts.check(app.db,self.now+28000,sent.append)
        self.assertEqual(len(sent),1)

