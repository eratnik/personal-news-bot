"""Normalize configured tabular inputs without guessing identifier values."""
from decimal import Decimal, InvalidOperation
from datetime import date, datetime
import re
import json
from .tabular import TableConfig, rows_from_csv, rows_from_xls, rows_from_xlsx


def validate_headers(data, template):
    headers = template.expected_headers
    if not headers:
        return False
    if not isinstance(headers, dict) or template.header_row < 1 or template.header_row >= template.first_row:
        raise ValueError('Некорректная настройка заголовков')
    parsed_headers = []
    for key, expected in headers.items():
        pieces = str(key).split(':')
        if (len(pieces) not in (1, 2) or not all(piece.isdigit() for piece in pieces) or
                not isinstance(expected, str) or not expected.strip()):
            raise ValueError('Некорректный проверяемый заголовок')
        row, index = (template.header_row, int(pieces[0])) if len(pieces) == 1 else tuple(map(int, pieces))
        if row < 1 or row >= template.first_row:
            raise ValueError('Строка заголовка должна быть перед данными')
        parsed_headers.append((row, index, expected))
    cfg = TableConfig(sheet=template.sheet, first_row=min(item[0] for item in parsed_headers),
                      encoding=template.encoding, delimiter=template.delimiter)
    readers = {'csv': rows_from_csv, 'xls': rows_from_xls, 'xlsx': rows_from_xlsx}
    if template.file_type not in readers:
        raise ValueError('Неизвестный формат')
    reader = readers[template.file_type](data, cfg)
    try:
        needed = {row for row, _, _ in parsed_headers}
        found = {}
        for number, values in reader:
            if number in needed:
                found[number] = values
            if number >= max(needed):
                break
    finally:
        reader.close()
    for row, index, expected in parsed_headers:
        values = found.get(row, [])
        if index >= len(values) or str(values[index] or '').strip().casefold() != expected.strip().casefold():
            raise ValueError(f'Изменился обязательный заголовок: строка {row}, колонка {index}')
    required = {template.columns.get('sku'), template.columns.get('name')}
    if template.source_key_columns:
        if (not isinstance(template.source_key_columns, list) or
                any(type(index) is not int or index < 0 for index in template.source_key_columns)):
            raise ValueError('Некорректные колонки составного ключа')
        required.update(template.source_key_columns)
    if template.price_variants:
        for variant in template.price_variants:
            required.update((variant.get('price'), variant.get('stock')))
    else:
        required.update((template.columns.get('price'), template.columns.get('stock')))
        if 'stock_extra' in template.columns:
            required.add(template.columns['stock_extra'])
    if 'availability' in template.columns:
        required.add(template.columns['availability'])
    if template.mode == 'delta':
        required.add(template.columns.get('operation'))
    covered_columns = {index for _, index, _ in parsed_headers}
    return None not in required and required.issubset(covered_columns)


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


def bounded(value, max_integer_digits, decimal_places):
    result = number(value)
    parts = result.as_tuple()
    trailing = 0
    for digit in reversed(parts.digits):
        if digit:
            break
        trailing += 1
    fractional_exponent = parts.exponent + trailing
    if result >= Decimal(10) ** max_integer_digits or (result != 0 and fractional_exponent < -decimal_places):
        raise ValueError('Значение превышает допустимую точность или диапазон')
    return result


def section_total(value):
    try:
        bounded(value, 15, 3)
    except ValueError:
        return False
    return True


def configured_price(value, template):
    decimal = template.price_decimal_separator
    thousands = template.price_thousands_separator
    if decimal not in ('', '.', ',') or thousands not in ('', '.', ',', 'space'):
        raise ValueError('Некорректный формат цены')
    if thousands and (not decimal or decimal == thousands):
        raise ValueError('Разделители цены должны быть различны; укажите десятичный разделитель')
    if thousands == 'space':
        thousands = ' '
    if not isinstance(value, str) or not decimal:
        return bounded(value, 14, 4)
    text = value.strip().replace('\u00a0', ' ')
    integer = r'\d+'
    if thousands:
        sep = re.escape(thousands)
        integer = rf'(?:\d{{1,3}}(?:{sep}\d{{3}})+|\d+)'
    if not re.fullmatch(integer + rf'(?:{re.escape(decimal)}\d+)?', text):
        raise ValueError('Цена не соответствует настроенному формату')
    if thousands:
        text = text.replace(thousands, '')
    return bounded(text.replace(decimal, '.'), 14, 4)


def parse_configured(data, template, *, allow_empty_variant=False):
    if template.price_variants:
        from copy import copy
        if 'stock_extra' in template.columns:
            raise ValueError('Суммирование складов несовместимо с вариантами цен')
        if template.mode != 'full' or not isinstance(template.price_variants, list) or len(template.price_variants) > 10:
            raise ValueError('Варианты цен поддерживаются только для полного снимка, не более 10')
        all_rows, all_errors, names = [], [], set()
        for variant in template.price_variants:
            if not isinstance(variant, dict):
                raise ValueError('Некорректный вариант цены')
            name, price_col, stock_col = variant.get('name'), variant.get('price'), variant.get('stock')
            if (not isinstance(name, str) or not name.strip() or len(name) > 50 or name in names or
                    not isinstance(price_col, int) or price_col < 0 or not isinstance(stock_col, int) or stock_col < 0):
                raise ValueError('Некорректные колонки или имя варианта цены')
            names.add(name)
            single = copy(template)
            single.price_variants = []
            single.columns = dict(template.columns, price=price_col, stock=stock_col)
            rows, errors = parse_configured(data, single, allow_empty_variant=True)
            for row in rows:
                row['variant'] = name
            for error in errors:
                error['variant'] = name
            all_rows.extend(rows)
            all_errors.extend(errors)
            if len(all_rows) > 200000:
                raise ValueError('Превышено ограничение числа предложений')
        if not all_rows:
            all_errors.append({'row': None, 'error': 'Нет товарных строк'})
        return all_rows, all_errors
    columns = template.columns
    keywords = template.manufacturer_keywords
    if (not isinstance(keywords, list) or len(keywords) > 100 or
            any(not isinstance(value, str) or not value.strip() or len(value) > 200 for value in keywords)):
        raise ValueError('Некорректный список производителей для поиска в названии')
    keyword_patterns = [(value.strip(), re.compile(r'(?<!\w)' + re.escape(value.strip()) + r'(?!\w)', re.IGNORECASE))
                        for value in keywords]
    required = ('sku', 'name', 'price', 'stock')
    if any(not isinstance(columns.get(key), int) or columns[key] < 0 for key in required):
        raise ValueError('Настройте обязательные колонки')
    if 'stock_extra' in columns and (type(columns['stock_extra']) is not int or
            columns['stock_extra'] < 0 or any(columns['stock_extra'] == value
                for key, value in columns.items() if key != 'stock_extra')):
        raise ValueError('Для второго склада выберите отдельную колонку остатка')
    key_columns = template.source_key_columns
    if key_columns and (not isinstance(key_columns, list) or not 2 <= len(key_columns) <= 4 or
            any(type(index) is not int or index < 0 for index in key_columns) or
            len(set(key_columns)) != len(key_columns) or key_columns[0] != columns['sku']):
        raise ValueError('Настройте от двух до четырёх разных колонок ключа, начиная с кода')
    if template.mode == 'delta' and (not isinstance(columns.get('operation'), int) or columns['operation'] < 0):
        raise ValueError('Для дельты настройте колонку операции')
    cfg = TableConfig(sheet=template.sheet, first_row=template.first_row,
                      encoding=template.encoding, delimiter=template.delimiter)
    readers = {'csv': rows_from_csv, 'xls': rows_from_xls, 'xlsx': rows_from_xlsx}
    if template.file_type not in readers:
        raise ValueError('Неизвестный формат')
    reader = readers[template.file_type](data, cfg)
    rows, errors, seen, current_category = [], [], set(), ''
    for row_number, values in reader:
        if not any(value is not None and value != '' for value in values):
            continue
        present = [(index, value) for index, value in enumerate(values) if value is not None and value != '']
        if template.category_header_rows:
            name_index, stock_index = columns['name'], columns['stock']
            section_stock_indexes = {stock_index}
            if 'stock_extra' in columns:
                section_stock_indexes.add(columns['stock_extra'])
            group_name = values[name_index] if name_index < len(values) else None
            # Some spreadsheets include a section total in the stock column.
            # This opt-in rule treats a row as a section only when the name
            # and an optional numeric stock cell are its only populated cells.
            if (isinstance(group_name, str) and group_name.strip() and
                    all(index == name_index or (index in section_stock_indexes and section_total(value))
                        for index, value in present)):
                current_category = group_name.strip()
                continue
        try:
            if columns['sku'] >= len(values):
                raise ValueError('Отсутствует код источника')
            sku = values[columns['sku']]
            if not isinstance(sku, str) or not sku.strip():
                raise ValueError('Код должен быть непустым текстом')
            original_sku = sku.strip()
            if key_columns:
                parts = []
                for index in key_columns:
                    if index >= len(values) or not isinstance(values[index], str) or not values[index].strip():
                        raise ValueError('Составной ключ требует заполненные текстовые значения')
                    parts.append(values[index].strip())
                sku = json.dumps(parts, ensure_ascii=False, separators=(',', ':'))
            else:
                sku = original_sku
            if len(sku) > 200:
                raise ValueError('Код источника превышает 200 символов')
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
            raw_stock = values[columns['stock']]
            if 'stock_extra' in columns:
                index = columns['stock_extra']
                if index >= len(values):
                    raise ValueError('Отсутствует колонка второго склада')
                stock_parts = [value for value in (raw_stock, values[index]) if value not in (None, '')]
                raw_stock = sum((bounded(value, 15, 3) for value in stock_parts), Decimal('0')) if stock_parts else None
                if raw_stock is not None:
                    raw_stock = bounded(raw_stock, 15, 3)
            stock_map = {str(key).strip().casefold(): value for key, value in template.stock_values.items()}
            mapped = stock_map.get(str(raw_stock).strip().casefold(), raw_stock)
            if mapped in (None, '', 'unknown', 'available'):
                stock = None
                stock_status = 'available' if mapped == 'available' else 'unknown'
            elif isinstance(mapped, str) and mapped.strip().endswith('+'):
                stock_status = 'range'
                stock = bounded(mapped.strip()[:-1], 15, 3) if template.range_lower_bound else None
            elif isinstance(mapped, str) and re.fullmatch(r'>\s*\d+(?:[.,]\d+)?', mapped.strip()):
                # The supplier confirms availability, not an exact quantity.
                bounded(mapped.strip()[1:], 15, 3)
                stock_status, stock = 'positive', None
            else:
                stock_status = 'quantity'
                stock = bounded(mapped, 15, 3)
            raw_price = values[columns['price']]
            if template.mode == 'full' and raw_price in (None, '') and stock_status == 'quantity' and stock == 0:
                continue
            price = configured_price(raw_price, template)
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
            if not manufacturer and keyword_patterns:
                hits = {brand.casefold(): brand for brand, pattern in keyword_patterns if pattern.search(name)}
                if len(hits) == 1:
                    manufacturer = next(iter(hits.values()))
            article = text_column('article', original_sku)
            gtin = text_column('gtin')
            category = text_column('category', current_category)
            availability = text_column('availability').casefold()
            transit = re.fullmatch(r'транзит\s*\|\s*(\d{2}\.\d{2}\.\d{4})', availability)
            if availability and availability not in ('в наличии', 'под заказ', 'нет в наличии') and not transit:
                raise ValueError('Неизвестный статус наличия')
            status_date = None
            if transit:
                try:
                    status_date = datetime.strptime(transit.group(1), '%d.%m.%Y').date()
                except ValueError as exc:
                    raise ValueError('Некорректная дата транзита') from exc
            on_order = availability == 'под заказ' or bool(transit)
            if availability == 'нет в наличии':
                stock, stock_status = Decimal('0'), 'quantity'
            elif on_order and (stock is None or stock == 0):
                if str(raw_stock).strip().casefold() in stock_map and mapped == 0:
                    raise ValueError('Статус под заказ противоречит правилу отсутствия')
                # The product can be ordered, but its exact quantity is unknown.
                stock, stock_status = None, 'positive'
            if template.units_per_price <= 0:
                raise ValueError('Единиц в цене должно быть больше нуля')
            rrp = None
            if 'rrp' in columns:
                index = columns['rrp']
                if not isinstance(index, int) or index < 0 or index >= len(values):
                    raise ValueError('Некорректная колонка РРЦ')
                if values[index] not in (None, ''):
                    rrp = configured_price(values[index], template)
            pack_size = Decimal('1')
            if 'pack_size' in columns:
                index = columns['pack_size']
                if not isinstance(index, int) or index < 0 or index >= len(values):
                    raise ValueError('Некорректная колонка упаковки')
                if values[index] not in (None, ''):
                    pack_size = bounded(values[index], 9, 3)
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
            if status_date:
                if expected_date and expected_date != status_date:
                    raise ValueError('Даты транзита и поступления различаются')
                expected_date = status_date
            rows.append({'source_row': row_number, 'sku': sku, 'name': name.strip(),
                         'operation': 'update',
                         'purchase_price': str(price), 'stock': None if stock is None else str(stock),
                         'stock_status': stock_status,
                         'on_order': on_order,
                         'rrp': str(rrp) if rrp is not None else None, 'currency': template.currency.upper(),
                         'units_per_price': str(template.units_per_price),
                         'manufacturer': manufacturer, 'article': article, 'gtin': gtin, 'source_category': category,
                         'manufacturer_explicit': bool(manufacturer), 'article_explicit': 'article' in columns,
                         'pack_size': str(pack_size), 'expected_date': expected_date.isoformat() if expected_date else None,
                         'vat_included': template.vat_included,
                         'vat_rate': None if template.vat_rate is None else str(template.vat_rate)})
        except ValueError as exc:
            errors.append({'row': row_number, 'error': str(exc)})
    if not rows and not allow_empty_variant:
        errors.append({'row': None, 'error': 'Нет товарных строк'})
    return rows, errors
