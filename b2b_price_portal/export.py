"""Build a customer workbook from already published, authorized rows.

Authorization, publication freshness, and snapshot selection belong to the
calling application; this module does not retrieve or publish any data.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from io import BytesIO
from openpyxl import Workbook


@dataclass(frozen=True)
class PublishedRow:
    sku: str
    category: str
    name: str
    price: Decimal
    quantity: Decimal | None
    expected_date: date | None = None


def customer_xlsx(rows: list[PublishedRow]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = 'Прайс'
    ws.append(['Артикул', 'Категория', 'Наименование', 'Цена, BYN', 'Количество', 'Ожидаемая дата поступления'])
    for row in rows:
        if not isinstance(row.sku, str) or not row.sku.strip():
            raise ValueError('Артикул должен быть непустым текстом')
        if not isinstance(row.price, Decimal) or not row.price.is_finite() or row.price < 0:
            raise ValueError('Цена должна быть неотрицательным Decimal')
        if row.quantity is not None and (not isinstance(row.quantity, Decimal) or
                                         not row.quantity.is_finite() or row.quantity < 0):
            raise ValueError('Количество должно быть неотрицательным Decimal или отсутствовать')
        if row.expected_date is not None and type(row.expected_date) is not date:
            raise ValueError('Дата поступления должна быть датой или отсутствовать')
        ws.append([row.sku, row.category, row.name, row.price, row.quantity, row.expected_date])
        for column in (1, 2, 3):
            cell = ws.cell(ws.max_row, column)
            # Explicit string type prevents untrusted input from becoming an Excel formula.
            cell.data_type = 's'
            cell.number_format = '@'
        ws.cell(ws.max_row, 4).number_format = '0.00'
        ws.cell(ws.max_row, 6).number_format = 'dd.mm.yyyy'
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions
    for column, width in {'A': 20, 'B': 25, 'C': 55, 'D': 15, 'E': 15, 'F': 27}.items():
        ws.column_dimensions[column].width = width
    output = BytesIO()
    wb.save(output)
    return output.getvalue()
