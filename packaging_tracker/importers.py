"""Read and validate the user's workbook formats without mutating a database."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
import re

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from domain import consumption


def key(value):
    return ' '.join(str(value or '').casefold().split())


def sku_text(value):
    if isinstance(value, (int,float,Decimal)) and not isinstance(value,bool):
        number_value = Decimal(str(value))
        if number_value.is_finite() and number_value == number_value.to_integral_value():
            return str(int(number_value))
    return str(value if value is not None else '').strip()


def number(value):
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise ValueError('логическое значение вместо числа')
    try:
        n = Decimal(str(value).strip().replace(' ', '').replace(',', '.'))
    except InvalidOperation:
        raise ValueError('ожидалось число') from None
    if not n.is_finite() or n < 0:
        raise ValueError('ожидалось неотрицательное конечное число')
    return n


@dataclass
class SalesItem:
    row: int
    sku: str
    name: str
    monthly: list[Decimal]

    @property
    def norm(self):
        return consumption(self.monthly) if self.monthly else None


def parse_sales(content: bytes, months: int = 12, as_of: date | None = None):
    if not 1 <= months <= 12:
        raise ValueError('Период должен составлять от 1 до 12 месяцев')
    wb = load_workbook(BytesIO(content), read_only=True, data_only=True)
    sheet = wb.worksheets[0]
    rows = sheet.iter_rows(values_only=True)
    header_row = None
    month_columns = []
    month_labels = {}
    month_names = {name:index for index,name in enumerate(('январь','февраль','март','апрель','май','июнь','июль','август','сентябрь','октябрь','ноябрь','декабрь'),1)}
    for index, row in enumerate(rows, 1):
        for column, value in enumerate(row):
            match = re.fullmatch(r'([а-яё]+)\s+(\d{4})',key(value)) if isinstance(value,str) else None
            if match and match.group(1) in month_names:
                month_labels[column] = (int(match.group(2)),month_names[match.group(1)])
        if key(row[0] if row else None) == 'артикул' and len(row) > 2 and key(row[2]) == 'номенклатура':
            header_row = index
            if month_labels:
                now = as_of or date.today()
                month_columns = [column for column,period in sorted(month_labels.items(),key=lambda x:x[1]) if period <= (now.year,now.month)][-months:]
                if not month_columns:
                    raise ValueError('В отчёте нет месяцев до текущей даты')
            else:
                month_columns = list(range(9, min(len(row), 33), 2))[-months:]
            break
    if header_row is None:
        raise ValueError('Не найдены заголовки «Артикул» и «Номенклатура» отчёта 1С')
    items, issues = [], []
    for row_index, row in enumerate(rows, header_row + 1):
        if len(row) < 3 or not row[0] or not row[2]:
            continue  # hierarchical subtotal row, not a SKU
        values = []
        for column in month_columns:
            raw = row[column] if column < len(row) else None
            try:
                value = number(raw)
                if value is not None:
                    values.append(value)
            except ValueError as exc:
                issues.append({'row': row_index, 'column': column + 1, 'cell':f'{get_column_letter(column+1)}{row_index}', 'value': str(raw), 'message': str(exc)})
        items.append(SalesItem(row_index, sku_text(row[0]), str(row[2]).strip(), values))
    wb.close()
    return items, issues


def read_migration(content: bytes):
    wb = load_workbook(BytesIO(content), read_only=True, data_only=True)
    required = ('Упаковка_Актив', 'Товары_и_Артикулы', 'История_Приходов', 'История_Оплат', 'История_Остатков')
    missing = [name for name in required if name not in wb.sheetnames]
    if missing:
        raise ValueError('Нет листов: ' + ', '.join(missing))
    records = {}
    for name in required:
        sheet = wb[name]
        rows = sheet.iter_rows(min_row=5, values_only=True)
        records[name] = [(index, tuple(row)) for index, row in enumerate(rows, 5) if any(v is not None and v != '' for v in row)]
    wb.close()
    return records


def parse_plan(content: bytes):
    wb = load_workbook(BytesIO(content), read_only=True, data_only=True)
    matches = [sheet for sheet in wb if key(sheet.title) == 'план']
    if len(matches) != 1:
        raise ValueError('Не найден единственный лист «план »')
    sheet = matches[0]
    rows = sheet.iter_rows(values_only=True)
    headers = next(rows, ())
    fields = {key(value): index for index, value in enumerate(headers) if value is not None}
    required = ('артикул','название товара','план озон','план вб')
    if any(field not in fields for field in required):
        raise ValueError('На листе планов отсутствуют необходимые столбцы')
    records, issues = [], []
    for rownum,row in enumerate(rows,2):
        def cell(name):
            index = fields.get(name)
            return row[index] if index is not None and index < len(row) else None
        sku, name = cell('артикул'), cell('название товара')
        packaging = cell('коробка')
        if not sku and not name and not packaging:
            continue
        try:
            ozon, wb_value = number(cell('план озон')) or Decimal(0), number(cell('план вб')) or Decimal(0)
        except ValueError as exc:
            issues.append({'row':rownum,'message':str(exc)})
            continue
        records.append({'row':rownum,'sku':sku_text(sku), 'name':str(name or '').strip(),
                        'packaging':str(packaging or '').strip(), 'ozon':ozon,'wb':wb_value})
    wb.close()
    return records, issues


def parse_product_reference(content: bytes):
    wb = load_workbook(BytesIO(content),read_only=True,data_only=True)
    sheet = wb['Товары_и_Артикулы'] if 'Товары_и_Артикулы' in wb.sheetnames else wb.worksheets[0]
    rows = sheet.iter_rows(values_only=True)
    mapping = None
    header_num = 0
    for rownum,row in enumerate(rows,1):
        normalized = [key(v) for v in row]
        sku_cols = [i for i,v in enumerate(normalized) if v in ('артикул','артикул (sku)','sku')]
        name_cols = [i for i,v in enumerate(normalized) if v in ('наименование товара','название товара','номенклатура','товар')]
        if sku_cols and name_cols:
            mapping = (sku_cols[0],name_cols[0])
            header_num = rownum
            break
        if rownum >= 30:
            break
    if mapping is None:
        raise ValueError('Не найдены столбцы артикула и наименования товара')
    records = []
    for rownum,row in enumerate(rows,header_num+1):
        sku = row[mapping[0]] if mapping[0] < len(row) else None
        name = row[mapping[1]] if mapping[1] < len(row) else None
        if sku and name:
            records.append({'row':rownum,'sku':sku_text(sku),'name':str(name).strip()})
    wb.close()
    return records
