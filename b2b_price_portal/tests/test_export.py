import unittest
from datetime import date
from decimal import Decimal
from io import BytesIO
from openpyxl import load_workbook
from export import PublishedRow, customer_xlsx


class ExportTests(unittest.TestCase):
    def test_customer_columns_types_and_untrusted_text(self):
        payload = customer_xlsx([PublishedRow('00123', '=1+1', '=HYPERLINK("https://example.com")',
                                              Decimal('125.50'), Decimal('2'), date(2026, 12, 31)),
                                 PublishedRow('123', 'Категория', 'Товар', Decimal('10'), None)])
        ws = load_workbook(BytesIO(payload), data_only=False).active
        self.assertEqual(ws.max_column, 6)
        self.assertEqual(ws['A2'].value, '00123')
        self.assertEqual(ws['B2'].data_type, 's')
        self.assertEqual(ws['C2'].data_type, 's')
        self.assertEqual(ws['D2'].value, 125.5)
        self.assertEqual(ws['E2'].value, 2)
        self.assertEqual(ws['F2'].value.date(), date(2026, 12, 31))
        self.assertIsNone(ws['E3'].value)
        self.assertIsNone(ws['F3'].value)

    def test_bad_values_are_rejected(self):
        with self.assertRaises(ValueError):
            customer_xlsx([PublishedRow('x', '', 'x', Decimal('-1'), None)])


if __name__ == '__main__': unittest.main()
