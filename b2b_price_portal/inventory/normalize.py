"""Normalize configured tabular inputs without guessing identifier values."""
from decimal import Decimal, InvalidOperation
from datetime import date, datetime
from .tabular import TableConfig, rows_from_csv, rows_from_xls, rows_from_xlsx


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
    if template.mode == 'delta' and (not isinstance(columns.get('operation'), int) or columns['operation'] < 0):
        raise ValueError('Для дельты настройте колонку операции')
    cfg = TableConfig(sheet=template.sheet, first_row=template.first_row,
                      encoding=template.encoding, delimiter=template.delimiter)
    readers = {'csv': rows_from_csv, 'xls': rows_from_xls, 'xlsx': rows_from_xlsx}
    if template.file_type not in readers:
        raise ValueError('Неизвестный формат')
    reader = readers[template.file_type](data, cfg)
    rows, errors, seen = [], [], set()
    for row_number, values in reader:
        if not any(value is not None and value != '' for value in values):
            continue
        try:
            if columns['sku'] >= len(values):
                raise ValueError('Отсутствует код источника')
            sku = values[columns['sku']]
            if not isinstance(sku, str) or not sku.strip():
                raise ValueError('Код должен быть непустым текстом')
            sku = sku.strip()
            if sku in seen:
                raise ValueError('Повторяющийся код')
            seen.add(sku)
            if template.mode == 'delta':
                operation_index = columns['operation']
                if operation_index >= len(values):
                    raise ValueError('Отсутствует операция')
                operation = str(values[operation_index] or '').strip().casefold()
                deletes = {str(value).strip().casefold() for value in template.delete_values}
                if operation and operation in deletes:
                    rows.append({'source_row': row_number, 'sku': sku, 'operation': 'delete'})
                    continue
                if operation not in ('update', 'upsert', 'обновить', 'обновление'):
                    raise ValueError('Неизвестная операция дельты')
            if max(columns[k] for k in required) >= len(values):
                raise ValueError('Отсутствует обязательная колонка')
            name = values[columns['name']]
            if not isinstance(name, str) or not name.strip():
                raise ValueError('Отсутствует наименование')
            price = number(values[columns['price']])
            def text_column(name, default=''):
                index = columns.get(name)
                if index is None:
                    return default
                if not isinstance(index, int) or index < 0 or index >= len(values):
                    raise ValueError(f'Некорректная колонка {name}')
                value = values[index]
                if value is None or value == '':
                    return default
                if not isinstance(value, str):
                    raise ValueError(f'{name}: ожидается текст, числовой идентификатор не принимается')
                return value.strip()
            manufacturer = text_column('manufacturer', template.default_manufacturer)
            article = text_column('article', sku)
            gtin = text_column('gtin')
            category = text_column('category')
            pack_size = Decimal('1')
            if 'pack_size' in columns:
                index = columns['pack_size']
                if not isinstance(index, int) or index < 0 or index >= len(values):
                    raise ValueError('Некорректная колонка упаковки')
                if values[index] not in (None, ''):
                    pack_size = number(values[index])
                    if pack_size <= 0:
                        raise ValueError('Кратность упаковки должна быть положительной')
            expected_date = None
            if 'expected_date' in columns:
                index = columns['expected_date']
                if not isinstance(index, int) or index < 0 or index >= len(values):
                    raise ValueError('Некорректная колонка даты')
                raw_date = values[index]
                if isinstance(raw_date, datetime):
                    expected_date = raw_date.date()
                elif isinstance(raw_date, date):
                    expected_date = raw_date
                elif raw_date not in (None, ''):
                    try:
                        expected_date = date.fromisoformat(str(raw_date).strip())
                    except ValueError:
                        try:
                            expected_date = datetime.strptime(str(raw_date).strip(), '%d.%m.%Y').date()
                        except ValueError as exc:
                            raise ValueError('Неизвестный формат даты поступления') from exc
            raw_stock = values[columns['stock']]
            mapped = template.stock_values.get(str(raw_stock).strip().casefold(), raw_stock)
            if mapped in (None, '', 'unknown', 'available'):
                stock = None
                stock_status = 'available' if mapped == 'available' else 'unknown'
            elif isinstance(mapped, str) and mapped.strip().endswith('+'):
                stock_status = 'range'
                if not template.range_lower_bound:
                    stock = None
                else:
                    stock = number(mapped.strip()[:-1])
            else:
                stock_status = 'quantity'
                stock = number(mapped)
            rows.append({'source_row': row_number, 'sku': sku, 'name': name.strip(),
                         'operation': 'update',
                         'purchase_price': str(price), 'stock': None if stock is None else str(stock),
                         'stock_status': stock_status,
                         'rrp': None, 'currency': template.currency.upper(),
                         'manufacturer': manufacturer, 'article': article, 'gtin': gtin, 'source_category': category,
                         'pack_size': str(pack_size), 'expected_date': expected_date.isoformat() if expected_date else None,
                         'vat_included': template.vat_included,
                         'vat_rate': None if template.vat_rate is None else str(template.vat_rate)})
        except ValueError as exc:
            errors.append({'row': row_number, 'error': str(exc)})
    if not rows:
        errors.append({'row': None, 'error': 'Нет товарных строк'})
    return rows, errors
