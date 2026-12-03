"""Normalize configured tabular inputs without guessing identifier values."""
from decimal import Decimal, InvalidOperation
from .tabular import TableConfig, rows_from_csv, rows_from_xlsx


def number(value):
    if value is None or value == '' or isinstance(value, bool):
        raise ValueError('Отсутствует число')
    try:
        result = Decimal(str(value).strip().replace('\u00a0', '').replace(' ', '').replace(',', '.'))
    except InvalidOperation as exc:
        raise ValueError('Некорректное число') from exc
    if not result.is_finite() or result < 0:
        raise ValueError('Некорректное число')
    return result


def parse_configured(data, template):
    columns = template.columns
    required = ('sku', 'name', 'price', 'stock')
    if any(not isinstance(columns.get(key), int) or columns[key] < 0 for key in required):
        raise ValueError('Настройте обязательные колонки')
    cfg = TableConfig(sheet=template.sheet, first_row=template.first_row,
                      encoding=template.encoding, delimiter=template.delimiter)
    reader = rows_from_csv(data, cfg) if template.file_type == 'csv' else rows_from_xlsx(data, cfg)
    rows, errors, seen = [], [], set()
    for row_number, values in reader:
        if not any(value is not None and value != '' for value in values):
            continue
        try:
            if max(columns[k] for k in required) >= len(values):
                raise ValueError('Отсутствует обязательная колонка')
            sku, name = values[columns['sku']], values[columns['name']]
            if not isinstance(sku, str) or not sku.strip():
                raise ValueError('Код должен быть непустым текстом')
            if not isinstance(name, str) or not name.strip():
                raise ValueError('Отсутствует наименование')
            sku = sku.strip()
            if sku in seen:
                raise ValueError('Повторяющийся код')
            seen.add(sku)
            price = number(values[columns['price']])
            raw_stock = values[columns['stock']]
            mapped = template.stock_values.get(str(raw_stock).strip().casefold(), raw_stock)
            if mapped in (None, '', 'unknown', 'available'):
                stock = None
            elif isinstance(mapped, str) and mapped.strip().endswith('+'):
                if not template.range_lower_bound:
                    stock = None
                else:
                    stock = number(mapped.strip()[:-1])
            else:
                stock = number(mapped)
            rows.append({'source_row': row_number, 'sku': sku, 'name': name.strip(),
                         'purchase_price': str(price), 'stock': None if stock is None else str(stock),
                         'rrp': None, 'currency': template.currency.upper(),
                         'vat_included': template.vat_included,
                         'vat_rate': None if template.vat_rate is None else str(template.vat_rate)})
        except ValueError as exc:
            errors.append({'row': row_number, 'error': str(exc)})
    if not rows:
        errors.append({'row': None, 'error': 'Нет товарных строк'})
    return rows, errors
