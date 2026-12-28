import json
import threading
import time
import unittest
from urllib.request import urlopen
import app
import models
import test_optimization as fixtures
from registry_sync import BASE
from test_collector import detail
from collector import parse_detail

SMEG='Холодильники-морозильники торговой марки SMEG: модели FD541MNED4 (серийный номер 8110804281) в количестве 1шт.; модели SBS63XED (серийный номер 8121305441) в количестве 1шт.'


class Models(unittest.TestCase):
    setUp=fixtures.Optimization.setUp
    step=fixtures.Optimization.step

    def test_smeg_http_and_json(self):
        row=fixtures.sample().replace('Приборы холодильные бытовые',SMEG).replace('Factory &amp; One','Smeg S.p.A.')
        self.step(fixtures.listing(row,row.replace('>1</documents_id>','>2</documents_id>').replace('8110804281','8110302691')))
        with app.ThreadingHTTPServer(('127.0.0.1',0),app.Handler) as server:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            base='http://127.0.0.1:%s/'%server.server_port
            q='?model=FD541MNED4&brand=smeg&serial=8110804281&manufacturer=smeg&exact=1'
            try:
                html=urlopen(base+'models'+q).read().decode()
                self.assertIn('другой номер',html)
                data=json.load(urlopen(base+'api/v1/models'+q))
                self.assertEqual(data['total'],2)
                self.assertEqual({x['checks']['serial'] for x in data['items']},{'match','different'})
                for x in data['items']:
                    self.assertTrue(x['review_required'] and x['preliminary'])
                    self.assertEqual(x['checks']['manufacturer'],'found')
                    self.assertNotEqual(x['serial'],'8121305441')
                self.assertEqual(json.load(urlopen(base+'api/v1/models?model=SBS63XED'))['items'][0]['serial'],'8121305441')
            finally:
                server.shutdown()

    def test_ambiguous_makers_and_migration(self):
        data=parse_detail(detail(5))
        data.pop('raw_xml')
        for maker in ['First','Second']:
            data['fields'].append(dict(label='Наименование хозяйствующего субъекта',section='Изготовитель',value=maker))
        data['fields'].extend([dict(label=models.NAME,section='Объект',value=SMEG),
                               dict(label=models.KIND,section='Объект',value='серийное производство'),
                               dict(label='Протокол',section='Испытания',value='Энергетическая эффективность')])
        app.save(BASE+'5/view',data)
        with app.db() as c:
            c.execute('DROP TABLE model_links')
            c.execute('DROP TABLE object_scope')
        with app.db() as c:
            app.initialize(c)
            result=models.directory(c,dict(model=['FD54'],subject=['эффективность'],manufacturer=['First']),time.time())
            self.assertEqual(result['total'],1)
            rec=result['items'][0]
            self.assertEqual(rec['type'],'series')
            self.assertEqual(rec['checks'],dict(model='partial',subject='found',manufacturer='unknown'))
        app.save(BASE+'5/view',parse_detail(detail(5)))
        with app.db() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM model_links').fetchone()[0],0)

    def test_kind_and_ambiguous_serial(self):
        for kind,expected in [('единичное изделие','unit'),('партия','batch'),('не определён','unknown')]:
            self.assertEqual(models.scope({'fields':[dict(label=models.KIND,value=kind)]})[0],expected)
        data={'fields':[dict(label=models.NAME,value='модели ABC123 и DEF456 серийный номер 12345')]}
        self.assertEqual([x[3] for x in models.extract(data,None)],['',''])


    def test_brand_across_factories_and_identifier_scope(self):
        for i,maker in enumerate(['Factory A','Factory B','Factory C'],1):
            data=parse_detail(detail(i))
            data['fields'].append(dict(label='Наименование хозяйствующего субъекта',section='Изготовитель',value=maker))
            if i<3:
                data['fields'].append(dict(label=models.IDENTIFIER,section='Объект',value='торговая марка «Gorenje» F-%s'%i))
            else:
                data['fields'].append(dict(label=models.NAME,section='Объект',value='марки GORENJE F-3'))
            app.save(BASE+str(i)+'/view',data)
        h=app.render({'brand':['gore']})
        self.assertIn('Найдено: 3.',h)
        self.assertIn('list="brands"',h)
        self.assertEqual(h.lower().count('<option value="gorenje">'),1)
        self.assertIn('Найдено: 1.',app.render({'brand':['GORENJE'],'manufacturer':['Factory B'],'identifier':['f 2']}))
        self.assertIn('Найдено: 2.',app.render({'identifier':['Gorenje']}))
        self.assertIn('Найдено: 0.',app.render({'identifier':['F-3']}))
        self.assertIn('Найдено: 0.',app.render({'brand':['Factory']}))
        with app.db() as c:
            c.execute('DROP TABLE document_brands')
            c.execute('DROP TABLE object_ids')
        self.assertIn('Найдено: 3.',app.render({'brand':['Gorenje']}))

    def test_many_brands_many_makers_and_replacement(self):
        url=BASE+'8/view'
        data=parse_detail(detail(8))
        data.pop('raw_xml')
        for maker in ('Plant A','Plant B'):
            data['fields'].append(dict(label='Наименование хозяйствующего субъекта',section='Изготовитель',value=maker))
        data['fields'].append(dict(label=models.IDENTIFIER,section='Объект',value='торговых марок «Alpha Home», «Beta» модель AB-123'))
        app.save(url,data)
        for brand in ('Alpha Home','Beta'):
            for plant in ('Plant A','Plant B'):
                h=app.render(dict(brand=[brand],manufacturer=[plant]))
                self.assertIn('Найдено: 1.',h)
                self.assertIn('требует проверки',h)
        with app.db() as c:
            self.assertEqual(c.execute('SELECT maker,brand FROM model_links').fetchall(),[('','')])
        app.save(url,parse_detail(detail(8)))
        self.assertIn('Найдено: 0.',app.render({'brand':['Beta']}))
