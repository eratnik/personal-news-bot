import unittest
from io import BytesIO
from openpyxl import Workbook
from inventory.tabular import TableConfig, rows_from_csv, rows_from_xlsx


class TabularTests(unittest.TestCase):
    def test_cp1251_preserves_leading_zero(self):
        data = 'Артикул;Товар\n00123;Тест\n'.encode('cp1251')
        rows = list(rows_from_csv(data, TableConfig(encoding='cp1251')))
        self.assertEqual(rows, [(2, ['00123', 'Тест'])])

    def test_xlsx_reads_configured_sheet(self):
        wb = Workbook()
        wb.active.append(['ignore'])
        ws = wb.create_sheet('Товары')
        ws.append(['Артикул'])
        ws.append(['00123'])
        output = BytesIO()
        wb.save(output)
        rows = list(rows_from_xlsx(output.getvalue(), TableConfig(sheet=1)))
        self.assertEqual(rows, [(2, ['00123'])])

    def test_invalid_archive_is_rejected(self):
        with self.assertRaises(ValueError):
            list(rows_from_xlsx(b'not an xlsx', TableConfig()))
