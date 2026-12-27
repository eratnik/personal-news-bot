import unittest
from datetime import datetime
from io import BytesIO
from unittest.mock import MagicMock, patch
import xlrd
from openpyxl import Workbook
from inventory.tabular import TableConfig, rows_from_csv, rows_from_xls, rows_from_xlsx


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

    @patch('inventory.tabular.xlrd.open_workbook')
    def test_xls_converts_only_date_cells_using_workbook_epoch(self, open_workbook):
        sheet = MagicMock(nrows=2)
        sheet.row.return_value = [xlrd.sheet.Cell(xlrd.XL_CELL_TEXT, '00123'),
                                  xlrd.sheet.Cell(xlrd.XL_CELL_NUMBER, 123.0),
                                  xlrd.sheet.Cell(xlrd.XL_CELL_DATE, 2.0)]
        workbook = MagicMock(nsheets=1, datemode=0)
        workbook.sheet_by_index.return_value = sheet
        open_workbook.return_value = workbook
        rows = list(rows_from_xls(b'xls', TableConfig()))
        self.assertEqual(rows, [(2, ['00123', 123.0, datetime(1900, 1, 2)])])
        workbook.release_resources.assert_called_once()
