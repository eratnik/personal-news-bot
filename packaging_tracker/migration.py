"""Validate the provided one-time migration workbook before an atomic import."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from importers import key, number, read_migration, sku_text
from openpyxl.utils import get_column_letter


def as_date(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        for fmt in ('%d.%m.%Y', '%Y-%m-%d'):
            try:
                return datetime.strptime(value.strip(), fmt).date().isoformat()
            except ValueError:
                pass
    raise ValueError('Ожидалась одна конкретная дата')


def prepare(content, as_of=None):
    as_of = as_of or date.today()
    sheets = read_migration(content)
    data = {'packaging': [], 'products': [], 'orders': [], 'deliveries': [], 'payments': [], 'stocktakes': []}
    issues = []
    packages = {}
    skus = set()

    def problem(sheet, row, column, value, message):
        issues.append({'sheet': sheet, 'row': row, 'column': column, 'cell':f'{get_column_letter(column)}{row}', 'value': str(value or ''), 'message': message})

    def get_number(sheet, row, column, value, *, required=False):
        try:
            n = number(value)
            if n is None and required:
                raise ValueError('Значение обязательно')
            return n
        except ValueError as exc:
            problem(sheet, row, column, value, str(exc))
            return None

    def get_date(sheet, row, column, value, *, allow_future=False):
        try:
            parsed = as_date(value)
            if not allow_future and date.fromisoformat(parsed) > as_of:
                problem(sheet, row, column, value, 'Дата операции не может быть в будущем')
                return None
            return parsed
        except ValueError as exc:
            problem(sheet, row, column, value, str(exc))
            return None

    sheet = 'Упаковка_Актив'
    for rownum, row in sheets[sheet]:
        name = str(row[0] or '').strip()
        if not name or key(name) in packages:
            problem(sheet, rownum, 1, row[0], 'Пустое или повторяющееся наименование')
            continue
        price = get_number(sheet, rownum, 4, row[3], required=True)
        current = get_number(sheet, rownum, 5, row[4])
        monthly = get_number(sheet, rownum, 6, row[5])
        moq = get_number(sheet, rownum, 7, row[6])
        category_text = str(row[1] or '').strip()
        category_key = key(category_text)
        category = 'new' if 'новин' in category_key else ('hot_reserve' if 'резерв' in category_key else 'normal')
        note = str(row[2] or '').strip()
        if category_text and category == 'normal':
            note = '\n'.join(filter(None, (note, 'Категория из исходного файла: ' + category_text)))
        record = {'name': name, 'category': category, 'note': note, 'initial_price': str(price or 0),
                  'current_price': str(current) if current is not None else None,
                  'monthly_consumption': str(monthly or 0), 'moq': str(moq or 0)}
        packages[key(name)] = name
        data['packaging'].append(record)
        if row[7] is not None or row[8] is not None:
            quantity = get_number(sheet, rownum, 8, row[7], required=True)
            day = get_date(sheet, rownum, 9, row[8])
            if quantity is not None and day:
                data['stocktakes'].append({'name': name, 'day': day, 'quantity': str(quantity), 'source_row': rownum, 'initial_snapshot':True})
        order_quantity = get_number(sheet, rownum, 10, row[9])
        if order_quantity:
            day = get_date(sheet, rownum, 11, row[10], allow_future=True)
            if day:
                data['orders'].append({'name': name, 'quantity': str(order_quantity), 'day': day, 'note': str(row[11] or '')})

    def package_name(sheet, rownum, column, value):
        result = packages.get(key(value))
        if not result:
            problem(sheet, rownum, column, value, 'Упаковка не найдена среди активных позиций')
        return result

    sheet = 'Товары_и_Артикулы'
    for rownum, row in sheets[sheet]:
        name = str(row[1] or '').strip()
        package = package_name(sheet, rownum, 3, row[2])
        sku = sku_text(row[0])
        if not name:
            problem(sheet, rownum, 2, row[1], 'Не указано наименование товара')
        product_note = str(row[3] or '')
        if sku and key(sku) in skus:
            problem(sheet, rownum, 1, sku, 'Повторяющийся артикул; товар будет загружен без артикула')
            product_note = '\n'.join(filter(None,(product_note,'Исходный повторяющийся артикул: '+sku)))
            sku = ''
        if name and package:
            data['products'].append({'sku': sku or None, 'name': name, 'package': package, 'note': product_note})
            if sku:
                skus.add(key(sku))

    for sheet, target in [('История_Приходов', 'deliveries'), ('История_Остатков', 'stocktakes')]:
        for rownum, row in sheets[sheet]:
            day = get_date(sheet, rownum, 1, row[0])
            package = package_name(sheet, rownum, 2, row[1])
            quantity = get_number(sheet, rownum, 3, row[2], required=True)
            price = get_number(sheet, rownum, 4, row[3], required=True) if target == 'deliveries' else None
            if day and package and quantity is not None and (target != 'deliveries' or price is not None):
                record = {'name': package, 'day': day, 'quantity': str(quantity), 'source_row': rownum}
                if target == 'deliveries':
                    record['price'] = str(price)
                    record['note'] = str(row[6] or '')
                else:
                    record['source_author'] = str(row[3] or '')
                    record['note'] = str(row[4] or '')
                data[target].append(record)

    sheet = 'История_Оплат'
    for rownum, row in sheets[sheet]:
        day = get_date(sheet, rownum, 1, row[0])
        amount = get_number(sheet, rownum, 2, row[1], required=True)
        if day and amount is not None:
            data['payments'].append({'day': day, 'amount': str(amount), 'note': str(row[2] or '')})
    data['stocktakes'].sort(key=lambda item:(item['day'], bool(item.get('initial_snapshot'))))
    return data, issues
