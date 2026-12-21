import io
import sys
import tempfile
import threading
import unittest
import urllib.request
import urllib.parse
import urllib.error
import re
from http.server import ThreadingHTTPServer
from pathlib import Path
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import inventory
import monitor
import norm_excel
import stock_norms


class NormExcelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = monitor.DATA
        monitor.DATA = Path(self.tmp.name)
        monitor.initialize()
        with monitor.database() as db:
            self.product = inventory.add_product(db, 'Запчасть', 'parts', article='ABC')
            self.region = db.execute('SELECT id FROM stock_regions ORDER BY id').fetchone()[0]
            self.location = db.execute('SELECT id FROM stock_locations WHERE region_id=? ORDER BY id', (self.region,)).fetchone()[0]
            stock_norms.save_region(db, self.product, self.region, 'locations', '12', {self.location: '5'})
            self.baseline = norm_excel.snapshot(db, 'parts')
        self.template = 'a' * 48

    def tearDown(self):
        monitor.DATA = self.old
        self.tmp.cleanup()

    def edit(self, changes):
        wb = load_workbook(io.BytesIO(norm_excel.workbook(self.baseline, self.template)))
        ws = wb['Нормативы']
        for coordinate, value in changes.items():
            ws[coordinate] = value
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()

    def parse(self, raw):
        return norm_excel.parse(raw, lambda ident: self.baseline if ident == self.template else None)

    def test_roundtrip_preview_apply_and_preserve_inactive_mode(self):
        _, baseline, changes = self.parse(self.edit({'F2': 9}))
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['old']['locations'][str(self.location)], 5)
        self.assertEqual(changes[0]['new']['locations'][str(self.location)], 9)
        with monitor.database() as db:
            self.assertEqual(norm_excel.check_current(db, baseline, changes), [])
            norm_excel.apply(db, baseline, changes)
            product = norm_excel.snapshot(db, 'parts')['products'][0]
            region = product['regions'][str(self.region)]
            self.assertEqual((region['mode'], region['value'], region['locations'][str(self.location)]), ('locations', 12, 9))

    def test_conflict_after_download_or_preview_prevents_writes(self):
        _, baseline, changes = self.parse(self.edit({'F2': 9}))
        with monitor.database() as db:
            stock_norms.save_region(db, self.product, self.region, 'locations', '12', {self.location: '8'})
            self.assertEqual(len(norm_excel.check_current(db, baseline, changes)), 1)
            with self.assertRaisesRegex(ValueError, 'изменились'):
                norm_excel.apply(db, baseline, changes)
            value = db.execute('SELECT value FROM inventory_location_norms WHERE product_id=? AND location_id=?', (self.product, self.location)).fetchone()[0]
            self.assertEqual(value, 8)

    def test_rejects_formula_identity_change_and_invalid_norm(self):
        for edit in ({'F2': '=1+2'}, {'B2': 'Другой товар'}, {'F2': -1}, {'D2': 'неизвестно'}):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                self.parse(self.edit(edit))

    def test_empty_and_zero_are_equivalent_and_deleted_row_is_ignored(self):
        _, _, changes = self.parse(self.edit({'G2': 0}))
        self.assertEqual(changes, [])
        wb = load_workbook(io.BytesIO(self.edit({})))
        wb['Нормативы'].delete_rows(2)
        out = io.BytesIO()
        wb.save(out)
        self.assertEqual(self.parse(out.getvalue())[2], [])

    def test_http_download_preview_and_apply(self):
        with ThreadingHTTPServer(('127.0.0.1', 0), monitor.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}/'
                with urllib.request.urlopen(base + '?norm_template=parts', timeout=5) as response:
                    wb = load_workbook(io.BytesIO(response.read()))
                wb['Нормативы']['F2'] = 14
                out = io.BytesIO()
                wb.save(out)
                boundary = 'norm-test-boundary'
                parts = []
                for key, value in (('token', monitor.TOKEN), ('action', 'norm_import_preview'), ('category', 'parts')):
                    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="workbook"; filename="norms.xlsx"\r\nContent-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n'.encode())
                parts.extend([out.getvalue(), f'\r\n--{boundary}--\r\n'.encode()])
                request = urllib.request.Request(base, data=b''.join(parts), headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
                with urllib.request.urlopen(request, timeout=5) as response:
                    html = response.read().decode()
                self.assertIn('Проверка нормативов', html)
                self.assertIn('5 → 14', html)
                ident = re.search(r'name="preview" value="([0-9a-f]{48})"', html).group(1)
                with monitor.database() as db:
                    self.assertEqual(db.execute('SELECT value FROM inventory_location_norms WHERE product_id=? AND location_id=?', (self.product, self.location)).fetchone()[0], 5)
                data = urllib.parse.urlencode({'token': monitor.TOKEN, 'action': 'norm_import_apply', 'category': 'parts', 'preview': ident}).encode()
                with monitor.database() as db:
                    stock_norms.save_region(db, self.product, self.region, 'locations', '12', {self.location: '8'})
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(base, data=data, timeout=5)
                self.assertIn('изменились после выгрузки', error.exception.read().decode())
                with monitor.database() as db:
                    self.assertEqual(db.execute('SELECT value FROM inventory_location_norms WHERE product_id=? AND location_id=?', (self.product, self.location)).fetchone()[0], 8)
                    stock_norms.save_region(db, self.product, self.region, 'locations', '12', {self.location: '5'})
                with urllib.request.urlopen(base, data=data, timeout=5) as response:
                    self.assertIn('Нормативы сохранены', response.read().decode())
                with monitor.database() as db:
                    self.assertEqual(db.execute('SELECT value FROM inventory_location_norms WHERE product_id=? AND location_id=?', (self.product, self.location)).fetchone()[0], 14)
            finally:
                server.shutdown()
                thread.join()
