import json
import sqlite3
import time
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import subprocess
from pathlib import Path
import tempfile

import app
import registry_sync as sync
import throttle
from preview import promote
from test_sync import page
from test_collector import detail


def sample(key=1, kind='партия', number='BY/112 03 456', code='01'):
    return f"""<item><documents_id>{key}</documents_id><certdecltr_DocId>{number}</certdecltr_DocId>
        <DocStatusDetails><DocStatusCode>{code}</DocStatusCode></DocStatusDetails>
        <DocStartDate>01.12.2022</DocStartDate><DocValidityDate>31.12.2099</DocValidityDate>
        <ManufacturerDetails><item><BusinessEntityName>Factory &amp; One</BusinessEntityName></item></ManufacturerDetails>
        <ProductName>Приборы холодильные бытовые</ProductName>
        <TechnicalRegulationObjectKindName>{kind}</TechnicalRegulationObjectKindName></item>"""


def listing(*items):
    return ET.fromstring('<response><items>'+''.join(items)+'</items><_meta><pageCount>1</pageCount></_meta></response>')


class Optimization(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for obj,key,value in [(app,'DB',str(Path(tmp.name)/'upgrade.db')),(sync,'blocked_until',lambda:0)]:
            p=patch.object(obj,key,value)
            p.start()
            self.addCleanup(p.stop)
        self.now=time.time()
        self.calls=[]

    def step(self,root):
        def fetch(url):
            self.calls.append(url)
            if isinstance(root,Exception):
                raise root
            return root
        self.now,msg=sync.tick(app.db,app.persist,fetch,24,10000,clock=lambda:self.now)
        return msg

    def test_preview_upgrade_preserves_rate_cursor_and_documents(self):
        url=sync.BASE+'1/view'
        with sqlite3.connect(app.DB) as conn:
            conn.execute('CREATE TABLE cert_registry_documents(url TEXT PRIMARY KEY, updated TEXT, data TEXT)')
            conn.execute('CREATE TABLE registry_search(url TEXT PRIMARY KEY)')
            conn.execute("""CREATE TABLE registry_queue(url TEXT PRIMARY KEY, listing TEXT, code TEXT,
                begins TEXT, expires TEXT, checked REAL DEFAULT 0, pending INTEGER DEFAULT 1,
                retry REAL DEFAULT 0,discovered REAL,changed REAL,seen REAL,error TEXT DEFAULT '')""")
            conn.execute('CREATE TABLE registry_control(id INTEGER PRIMARY KEY,data TEXT)')
            conn.execute("INSERT INTO registry_queue(url,listing,code,begins,expires,seen) VALUES(?,?,'01','','',?)",(url,sample(),self.now))
            conn.execute("INSERT INTO cert_registry_documents VALUES(?,?,?)",
                         (sync.BASE+'2/view','2026-12-01',json.dumps(sync.parse_detail(detail(2)))))
            old=dict(term=0,page=15,count=1400,scan_start=self.now-2000,scan_due=0,scan_errors=0,
                     strikes=2,interval=32,successes=0,next_request=self.now+1800,last_ok=self.now-200,
                     last_scan=0,last_complete=0,warning='',message='429',started=self.now-5000,downloaded=0)
            conn.execute('INSERT INTO registry_control VALUES(1,?)',(json.dumps(old),))
        conn.close()
        before=self.now
        self.step(None)
        self.assertFalse(self.calls)
        self.assertEqual(self.now,before+1800)
        h=app.render(dict(number=['03456'],registered=['2022-12-01'],valid_to=['2099-12-31'],
                          name=['холод'],kind=['Парт'],category=['fridge'],manufacturer=['Factory'],status=['active']))
        self.assertIn('Найдено: 1',h)
        self.assertIn('Предварительная запись',h)
        self.assertIn('Factory &amp; One',h)
        self.assertIn('Загрузить в первую очередь',h)
        self.assertIn('Найдено: 2',app.render({}))
        self.assertIn('Найдено: 0',app.render({'model':['456']}))
        self.step(page({3:'01'},15,24))
        self.assertIn('page=15&',self.calls[0])
        with app.db() as c:
            self.assertEqual(sync.load(c)['interval'],90)
            self.assertEqual(sync.load(c)['page'],16)

    def test_priority_survives_pause_and_upgrades_in_place(self):
        self.step(listing(sample(),sample(2)))
        with app.db() as c:
            self.assertFalse(promote(c,'../2',self.now))
            self.assertFalse(promote(c,'999',self.now))
            self.assertTrue(promote(c,'2',self.now))
        self.step(sync.RateLimited())
        self.step(detail(2))
        self.assertTrue(all(x.endswith('/2') for x in self.calls[-2:]))
        self.assertIn('Найдено: 1',app.render({'scope':['preview']}))
        self.assertIn('BY-2',app.render({'scope':['full']}))
        self.assertIn('Найдено: 2',app.render({}))
        with app.db() as c:
            self.assertFalse(promote(c,'2',self.now))
            self.assertEqual(sync.load(c)['term'],1)
            self.assertEqual(c.execute("SELECT count(*) FROM registry_requests WHERE result='429'").fetchone()[0],1)

    def test_overlap_six_hours_and_daily(self):
        for _ in range(3):
            self.step(listing(sample()))
        end=self.now-90
        self.step(detail(1))
        self.assertEqual(self.now,end+6*3600)
        for _ in range(3):
            self.step(page({1:'01'},1,4))
            self.step(page({2:'01'},2,4))
            self.assertIn('page=2&',self.calls[-1])
        with app.db() as c:
            s=sync.load(c)
            self.assertEqual(s['scan_due'],end+86400)
            self.assertEqual(s['term'],0)
            self.assertIsNone(s['quick'])
            self.assertGreater(s['last_quick'],end)

    def test_order_and_archive(self):
        for _ in range(3):
            self.step(listing(sample(1,code='03'),sample(2,code='02'),sample(3),sample(4,'серийное производство')))
        for ident in [4,3,2,1]:
            self.step(detail(ident))
            self.assertTrue(self.calls[-1].endswith('/'+str(ident)))

    def test_recheck_periods(self):
        with app.db() as c:
            sync.initialize(c)
            for i,(code,end,days) in enumerate([('01','',59),('01','',60),('03','',179),
                                                ('03','',180),('01','2000-01-01',364),('01','2000-01-01',365)]):
                c.execute('INSERT INTO registry_queue(url,code,expires,checked,pending) VALUES(?,?,?,?,0)',
                          (str(i),code,end,self.now-days*86400))
            sync.recheck(c,self.now)
            self.assertEqual(sorted(r[0] for r in c.execute('SELECT url FROM registry_queue WHERE pending=1')),['1','3','5'])

    def test_timeout_and_retry_without_stalling(self):
        with patch.object(throttle.subprocess,'run',side_effect=subprocess.TimeoutExpired('fetch',105)):
            with self.assertRaises(subprocess.TimeoutExpired):
                throttle.bounded_fetch('https://api.belgiss.by/tsouz/tsouz-certifs/1')
        self.step(listing(sample()))
        self.step(ValueError('bad list'))
        self.step(TimeoutError())
        self.assertTrue(self.calls[-1].endswith('/1'))
        self.assertIn('Найдено: 1',app.render({'scope':['errors']}))
        with app.db() as c:
            self.assertEqual(sync.load(c)['integrity'],'ok')
            self.assertEqual(c.execute("SELECT count(*) FROM registry_requests WHERE result='error'").fetchone()[0],2)

    def test_bounded_history_and_eta(self):
        with app.db() as c:
            s=sync.load(c)
            s['last_scan']=self.now
            throttle.record(c,s,self.now-8*86400,'ok','list')
            for n in range(5):
                throttle.record(c,s,self.now-400+n*100,'ok','first')
            self.assertEqual(c.execute('SELECT count(*) FROM registry_requests').fetchone()[0],5)
            self.assertEqual(throttle.estimate(c,self.now,self.now,2,s,lambda x:str(x)),
                             'около '+str(self.now+200))
            self.assertTrue(all(v=='5 / 0 / 0 / 5' for _,v in throttle.counters(c,self.now)))


    def test_public_light_field_names(self):
        xml = """<item><documents_id>3582878</documents_id><DocId>BY/112 03.19. 002.03 02374</DocId>
            <certdecltr_updated_at/><certdecltr_DocStartDate>2026-12-23</certdecltr_DocStartDate>
            <certdecltr_DocValidityDate/><certdecltr_DocStatusDetails><EndDate/><StartDate>23.12.2026</StartDate>
            <DocStatusCode>01</DocStatusCode><DocInformationDetails><DocId/></DocInformationDetails>
            </certdecltr_DocStatusDetails><certdecltr_Manufacturer>HEFEI SNOWKY ELECTRIC CO., LTD.</certdecltr_Manufacturer>
            <certdecltr_ProductName>Холодильники</certdecltr_ProductName><nsps>1</nsps></item>"""
        self.step(listing(xml))
        with patch.object(app,'stamp_iso',return_value='2026-12-23'):
            h=app.render(dict(registered=['2026-12-23'],number=['02374'],category=['fridge'],
                         status=['active'],manufacturer=['snowky'],name=['холод']))
        self.assertIn('BY/112 03.19. 002.03 02374',h)
        self.assertIn('HEFEI SNOWKY ELECTRIC CO., LTD.',h)
        self.assertIn('Предварительная запись',h)
        changed = xml.replace('<certdecltr_updated_at/>','<certdecltr_updated_at>1798023385</certdecltr_updated_at>')
        self.step(listing(changed))
        with app.db() as c:
            self.assertTrue(c.execute('SELECT changed FROM registry_queue').fetchone()[0])
        alternate = ET.fromstring(xml.replace('<EndDate/>','<EndDate>31.12.2026</EndDate>').replace('<DocId/>','<DocId>other</DocId>'))
        self.assertEqual(sync.status(alternate),('01','2026-12-23','2026-12-31'))
        from preview import listing_data
        self.assertNotIn('other',str(listing_data(alternate,*sync.status(alternate))))

    def test_smeg_name_search_and_upgrade_from_030(self):
        title = 'Холодильники-морозильники торговой марки SMEG: модели FD541MNED4 (серийный номер 8110804281), модели SBS63XED'
        xml = sample(1,number='BY/112 03.19. 003 58160').replace('Приборы холодильные бытовые',title).replace('Factory &amp; One','Smeg S.p.A.')
        self.step(listing(xml))
        with app.db() as c:
            c.execute('ALTER TABLE registry_catalog DROP COLUMN name_model')
        params = dict(model=['fd-541 MNE'],name=['холодильники'],status=['active'],
                      category=['freezer'],manufacturer=['SMEG'],number=['58160'])
        h=app.render(params)
        self.assertIn('Найдено: 1.',h)
        self.assertIn('Совпадение в наименовании объекта',h)
        self.assertIn('Загрузить в первую очередь',h)
        self.assertIn('Найдено: 1.',app.render({'model':['sbs63xed']}))
        self.assertIn('Найдено: 0.',app.render(dict(params,manufacturer=['Other'])))
        self.assertIn('Найдено: 0.',app.render({'model':['---']}))
        self.assertEqual(len(self.calls),1)
        with app.db() as c:
            self.assertTrue(promote(c,'1',self.now))
        card=detail(1)
        card.find('.//ProductName').text=title
        ids=ET.SubElement(card.find('.//ProductDetails/item'),'ProductId')
        ET.SubElement(ids,'item').text='FD541MNED4'
        self.step(card)
        h=app.render({'model':['FD541MNED4']})
        self.assertEqual(h.count('<article>'),1)
        self.assertIn('Совпадение в наименовании объекта',h)
        self.assertNotIn('Загрузить в первую очередь',h)
        self.assertIn('Найдено: 1.',app.render({'model':['sbs63xed'],'scope':['full']}))
        self.assertIn('Найдено: 0.',app.render({'model':['sbs63xed'],'scope':['preview']}))
