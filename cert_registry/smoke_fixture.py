"""Exercise the structured API importer and SQLite using an observed XML shape."""
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET

import app
import registry_sync as sync
import time

LIST = '''<response><items><item><documents_id>2999539</documents_id><DocId>BY/112 03.13. 003.02 04296</DocId><ProductName>Приборы холодильные бытовые U8F082DF1</ProductName></item></items>
<_meta><totalCount>1</totalCount><pageCount>1</pageCount><currentPage>1</currentPage><perPage>100</perPage></_meta></response>'''
DETAIL = '''<response><documents_id>2999539</documents_id><nsps>1</nsps><certdecltr_ConformityDocDetails>
<DocId>BY/112 03.13. 003.02 04296</DocId><DocStartDate>29.12.2022</DocStartDate><DocValidityDate/>
<DocStatusDetails><DocStatusCode>01</DocStatusCode><StartDate>29.12.2022</StartDate></DocStatusDetails>
<ComplianceDocDetails><item><DocName>протокол испытаний</DocName><DocId>29929 ЭЭ</DocId><DocCreationDate>21.06.2019</DocCreationDate></item></ComplianceDocDetails>
<TechnicalRegulationObjectDetails><TechnicalRegulationObjectKindName>партия</TechnicalRegulationObjectKindName>
<ManufacturerDetails><item><BusinessEntityName>Smeg S.p.A.</BusinessEntityName></item></ManufacturerDetails>
<ProductDetails><item><ProductName>Приборы холодильные бытовые</ProductName><ProductId><item>торговая марка SMEG</item></ProductId>
<ProductInstanceDetails><item><ProductName>Морозильник SMEG</ProductName><ProductInstanceId>модель U8F082DF1</ProductInstanceId>
<ProductText><item>серийный номер 123</item></ProductText></item></ProductInstanceDetails></item></ProductDetails>
</TechnicalRegulationObjectDetails></certdecltr_ConformityDocDetails></response>'''

requests = []
def fake_fetch(url):
    requests.append(url)
    parsed = urlsplit(url)
    if parsed.path.endswith('/tsouz-certifs-light'):
        params = parse_qs(parsed.query)
        assert params['query[nsps]'] == ['1']
        assert params['per-page'] == ['100']
        return ET.fromstring(LIST)
    if parsed.path.endswith('/tsouz-certifs/2999539'):
        return ET.fromstring(DETAIL)
    raise AssertionError(url)

with tempfile.TemporaryDirectory() as tmp:
    app.DB = str(Path(tmp) / 'certificates.sqlite3')
    now = time.time()
    now, message = sync.tick(app.db, app.persist, fake_fetch, 24, 100, clock=lambda:now)
    assert 'Предварительная запись' in app.render({'number':['04296'],'name':['холодиль'],'model':['u8-f082']})
    for _ in range(3):
        now, message = sync.tick(app.db, app.persist, fake_fetch, 24, 100, clock=lambda:now)
        assert 'Ошибка' not in message, message
    html = app.render({'model': ['U8F082'], 'manufacturer': ['smeg'], 'category': ['freezer']})
    assert 'Найдено: 1.' in app.render(dict(brand=['SMEG'],identifier=['марка smeg'],manufacturer=['Smeg']))
    assert 'BY/112 03.13. 003.02 04296' in html and 'U8F082DF1' in html
    assert 'протокол испытаний' in html and 'Найдено: 1' in html
    assert 'Состояние синхронизации' in html and 'Действуют по известному статусу' in html
    for _ in range(3):
        now, message = sync.tick(app.db, app.persist, fake_fetch, 24, 100, clock=lambda:now)
        assert 'Ошибка' not in message, message
    assert len(requests) == 7
    with app.db() as cursor:
        model=cursor.execute('SELECT model,brand,maker,serial FROM model_links').fetchall()
        assert model==[('U8F082DF1','SMEG','Smeg S.p.A.','123')],model
        cursor.execute('SELECT count(*) FROM cert_registry_documents')
        assert cursor.fetchone()[0] == 1
        cursor.execute('SELECT raw_xml FROM cert_registry_raw_xml')
        assert 'U8F082DF1' in cursor.fetchone()[0]
    assert sum('/tsouz-certifs/2999539' in url for url in requests) == 1
print('Structured import, model search and repeat import passed')
