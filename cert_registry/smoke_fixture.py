"""Exercise the structured API importer and SQLite using an observed XML shape."""
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET

import app
import collector

LIST = '''<response><items><item><documents_id>2999539</documents_id></item></items>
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
    collector.CURSOR_FILE = Path(tmp) / 'cursor.json'
    found, errors = collector.collect(app.save, 100, print, fetch=fake_fetch)
    assert not errors, errors
    assert found == {'2999539'}, found
    html = app.render({'model': ['U8F082'], 'manufacturer': ['smeg'], 'category': ['freezer']})
    assert 'BY/112 03.13. 003.02 04296' in html and 'U8F082DF1' in html
    assert 'протокол испытаний' in html and 'Найдено: 1' in html
    collector.collect(app.save, 100, print, fetch=fake_fetch)
    with app.db() as cursor:
        cursor.execute('SELECT count(*) FROM cert_registry_documents')
        assert cursor.fetchone()[0] == 1
        cursor.execute('SELECT raw_xml FROM cert_registry_raw_xml')
        assert 'U8F082DF1' in cursor.fetchone()[0]
    assert sum('/tsouz-certifs/2999539' in url for url in requests) == 2
print('Structured import, model search and repeat import passed')
