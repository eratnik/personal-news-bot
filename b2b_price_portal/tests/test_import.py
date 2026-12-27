import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from price_import import parse_xls


class Sheet:
    name = 'Лист'
    ncols = 16
    def __init__(self, rows):
        self.rows = rows
        self.nrows = len(rows)
    def cell_value(self, row, col):
        return self.rows[row][col]


class Workbook:
    def __init__(self, sheet): self.sheet = sheet
    def sheet_by_index(self, index): return self.sheet
    def release_resources(self): pass


def row(sku='', name='', price='', stock='', rrp=''):
    values = [''] * 16
    for column, value in ((0, sku), (5, name), (14, price), (15, stock), (13, rrp)):
        values[column] = value
    return values


class ImportTests(unittest.TestCase):
    def test_group_row_and_text_articles(self):
        sheet = Sheet([row()] * 5 + [row(name='Группа'), row('00123', 'Товар', 100, 0), row('123', 'Товар 2', 120, '')])
        with patch('price_import.xlrd.open_workbook', return_value=Workbook(sheet)):
            products, errors, skipped = parse_xls(Path('unused.xls'))
        self.assertEqual([x['sku'] for x in products], ['00123', '123'])
        self.assertEqual(products[0]['stock'], 0)
        self.assertIsNone(products[1]['stock'])
        self.assertEqual((errors, skipped), ([], 1))

    def test_numeric_article_is_not_silently_converted(self):
        sheet = Sheet([row()] * 5 + [row(123.0, 'Товар', 100, 1)])
        with patch('price_import.xlrd.open_workbook', return_value=Workbook(sheet)):
            products, errors, _ = parse_xls(Path('unused.xls'))
        self.assertEqual(products, [])
        self.assertEqual(errors[0]['row'], 6)


if __name__ == '__main__': unittest.main()
