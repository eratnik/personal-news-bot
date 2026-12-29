"""Build a customer workbook from already published, authorized rows.

Authorization, publication freshness, and snapshot selection belong to the
calling application; this module does not retrieve or publish any data.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from io import BytesIO
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell


@dataclass(frozen=True)
class PublishedRow:
    sku: str
    category: str
    name: str
    price: Decimal
    quantity: Decimal | None
    expected_date: date | None = None
    requires_confirmation: bool = False
    on_order: bool = False


def customer_xlsx(rows: list[PublishedRow], sale_vat: Decimal = Decimal('0')) -> bytes:
    wb = Workbook(write_only=True)
    ws = wb.create_sheet('Прайс')
    ws.freeze_panes = 'A2'
    for column, width in {'A': 20, 'B': 25, 'C': 55, 'D': 15, 'E': 28, 'F': 27, 'G': 18}.items():
        ws.column_dimensions[column].width = width
    ws.append(['Артикул', 'Категория', 'Наименование', f'Цена, BYN (НДС {sale_vat * 100:g}%)', 'Количество', 'Ожидаемая дата поступления', 'Статус'])
    count = 1
    try:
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
            text_cells = []
            for value in (row.sku, row.category, row.name):
                cell = WriteOnlyCell(ws, value=value)
                cell.data_type = 's'
                cell.number_format = '@'
                text_cells.append(cell)
            price_cell = WriteOnlyCell(ws, value=row.price)
            price_cell.number_format = '0.00'
            date_cell = WriteOnlyCell(ws, value=row.expected_date)
            date_cell.number_format = 'dd.mm.yyyy'
            quantity_cell = row.quantity
            if quantity_cell is None and row.requires_confirmation:
                quantity_cell = WriteOnlyCell(ws, value='В наличии, количество уточняется')
                quantity_cell.data_type = 's'
            ws.append([*text_cells, price_cell, quantity_cell, date_cell, 'Под заказ' if row.on_order else ''])
            count += 1
    except Exception:
        # Finalize the streaming writer and remove its temporary file on failure.
        ws.close()
        wb.save(BytesIO())
        raise
    ws.auto_filter.ref = f'A1:G{count}'
    output = BytesIO()
    wb.save(output)
    return output.getvalue()
