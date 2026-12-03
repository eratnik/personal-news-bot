"""Read an explicitly configured legacy XLS supplier-price template.

This is a staging parser: it does not apply data to the live catalogue.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
import xlrd


@dataclass(frozen=True)
class Template:
    sheet_index: int = 0
    first_data_row: int = 6  # one-based, inclusive
    sku_column: int = 0
    name_column: int = 5
    purchase_price_column: int = 14
    stock_column: int = 15
    rrp_column: int = 13
    max_rows: int = 50_000


def validate_own_headers(path: Path) -> bool:
    workbook = xlrd.open_workbook(str(path), on_demand=True)
    try:
        sheet = workbook.sheet_by_index(0)
        if sheet.nrows < 5 or sheet.ncols < 16:
            return False
        expected = {(2, 0): 'артикул', (2, 5): 'номенклатура',
                    (2, 14): 'цены поставщика (без ндс)', (4, 15): 'остаток'}
        return all(str(sheet.cell_value(row, column)).strip().casefold() == label
                   for (row, column), label in expected.items())
    finally:
        workbook.release_resources()


def _decimal(value, label):
    if isinstance(value, bool) or value == '':
        raise ValueError(f'{label}: пустое или недопустимое значение')
    try:
        result = Decimal(str(value).strip().replace(' ', '').replace(',', '.'))
    except InvalidOperation as exc:
        raise ValueError(f'{label}: не число') from exc
    if not result.is_finite() or result < 0:
        raise ValueError(f'{label}: недопустимое значение')
    integer_digits, decimal_places = (15, 3) if label == 'Остаток' else (14, 4)
    parts = result.as_tuple()
    trailing = 0
    for digit in reversed(parts.digits):
        if digit:
            break
        trailing += 1
    if result >= Decimal(10) ** integer_digits or (result != 0 and parts.exponent + trailing < -decimal_places):
        raise ValueError(f'{label}: превышена допустимая точность или диапазон')
    return result


def parse_xls(path: Path, template: Template = Template()):
    """Return staged products and diagnostics; errors must block application.

    Non-product group rows have a name, but no article and no purchase price.
    Numeric article cells are rejected because leading zeros may be lost.
    """
    workbook = xlrd.open_workbook(str(path), on_demand=True)
    try:
        sheet = workbook.sheet_by_index(template.sheet_index)
        if sheet.nrows > template.max_rows + template.first_data_row - 1:
            raise ValueError('Превышено ограничение числа строк')
        if sheet.ncols <= max(template.sku_column, template.name_column,
                              template.purchase_price_column, template.stock_column, template.rrp_column):
            raise ValueError('В файле отсутствуют обязательные столбцы')
        rows, errors, skipped = [], [], 0
        for index in range(template.first_data_row - 1, sheet.nrows):
            sku = sheet.cell_value(index, template.sku_column)
            name = sheet.cell_value(index, template.name_column)
            price = sheet.cell_value(index, template.purchase_price_column)
            stock = sheet.cell_value(index, template.stock_column)
            rrp = sheet.cell_value(index, template.rrp_column)
            if sku == '' and price == '':
                skipped += 1
                continue
            try:
                if not isinstance(sku, str) or not sku.strip():
                    raise ValueError('Артикул должен быть непустым текстом')
                if not isinstance(name, str) or not name.strip():
                    raise ValueError('Отсутствует наименование')
                product = {'source_row': index + 1, 'sku': sku.strip(), 'name': name.strip(),
                           'purchase_price': _decimal(price, 'Цена'),
                           'stock': None if stock == '' else _decimal(stock, 'Остаток'),
                           'rrp': None if rrp == '' else _decimal(rrp, 'РРЦ')}
                rows.append(product)
            except ValueError as exc:
                errors.append({'sheet': sheet.name, 'row': index + 1, 'error': str(exc)})
        if not rows:
            errors.append({'sheet': sheet.name, 'row': None, 'error': 'Нет товарных строк'})
        return rows, errors, skipped
    finally:
        workbook.release_resources()
