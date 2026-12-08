import unittest
from datetime import date
from decimal import Decimal
from io import BytesIO
from openpyxl import Workbook
from importers import parse_sales, parse_plan


class ImportTests(unittest.TestCase):
    def test_blank_months_are_excluded_but_zero_is_included(self):
        wb = Workbook()
        ws = wb.active
        ws.cell(13, 1, 'Артикул')
        ws.cell(13, 3, 'Номенклатура')
        ws.cell(14, 1, '123')
        ws.cell(14, 3, 'Товар')
        ws.cell(14, 10, 0)
        ws.cell(14, 14, 10)
        ws.cell(14, 16, 20)
        ws.cell(14, 18, 30)
        out = BytesIO()
        wb.save(out)
        items, errors = parse_sales(out.getvalue())
        self.assertEqual(errors, [])
        self.assertEqual(items[0].monthly, [Decimal(0), Decimal(10), Decimal(20), Decimal(30)])
        self.assertEqual(items[0].norm, Decimal('18.75'))

    def test_bad_values_are_reported_with_coordinates(self):
        wb = Workbook()
        ws = wb.active
        ws.cell(13, 1, 'Артикул')
        ws.cell(13, 3, 'Номенклатура')
        ws.cell(14, 1, '123')
        ws.cell(14, 3, 'Товар')
        ws.cell(14, 10, 'ошибка')
        out = BytesIO()
        wb.save(out)
        _, errors = parse_sales(out.getvalue())
        self.assertEqual((errors[0]['row'], errors[0]['column']), (14, 10))

    def test_numeric_google_sku_and_independent_plan_sum(self):
        wb = Workbook()
        ws = wb.active
        ws.title = 'план '
        ws.append(['коробка','артикул','название товара','план озон','план вб','итого план'])
        ws.append(['Коробка',123.0,'Товар',4,7,999])
        out = BytesIO()
        wb.save(out)
        rows, issues = parse_plan(out.getvalue())
        self.assertEqual(issues,[])
        self.assertEqual(rows[0]['sku'],'123')
        self.assertEqual(rows[0]['ozon']+rows[0]['wb'],Decimal(11))

    def test_selected_period_ignores_future_report_months(self):
        wb = Workbook()
        ws = wb.active
        for col,name in [(10,'Март 2026'),(12,'Апрель 2026'),(14,'Май 2026'),(16,'Июнь 2026')]:
            ws.cell(11,col,name)
        ws.cell(13,1,'Артикул'); ws.cell(13,3,'Номенклатура')
        ws.cell(14,1,'sku'); ws.cell(14,3,'Товар')
        for col,value in [(10,3),(12,4),(14,5),(16,100)]: ws.cell(14,col,value)
        out=BytesIO(); wb.save(out)
        rows,_=parse_sales(out.getvalue(),months=2,as_of=date(2026,5,15))
        self.assertEqual(rows[0].monthly,[Decimal(4),Decimal(5)])


if __name__ == '__main__':
    unittest.main()
