"""Excel templates for editing stock norms, with server-side baseline checks."""
import io
import json
from zipfile import ZipFile
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

import stock_norms
from stock_import import reject_xml_doctype

MODES = {'Регион': 'region', 'Места хранения': 'locations'}
MODE_LABELS = {v: k for k, v in MODES.items()}


def snapshot(db, category):
    if category not in {'appliances', 'parts'}:
        raise ValueError('Неизвестный раздел.')
    regions = [dict(r) for r in db.execute('SELECT id,name FROM stock_regions WHERE active=1 ORDER BY id')]
    for r in regions:
        r['places'] = [dict(l) for l in db.execute('SELECT id,name FROM stock_locations WHERE region_id=? AND active=1 ORDER BY id', (r['id'],))]
    products = [dict(p) for p in db.execute('''SELECT p.id,p.name,l.article FROM inventory_products p
        LEFT JOIN inventory_links l ON l.product_id=p.id LEFT JOIN inventory_archived a ON a.product_id=p.id
        LEFT JOIN inventory_ignored i ON i.article=l.article
        WHERE p.category=? AND a.product_id IS NULL AND i.article IS NULL ORDER BY p.id''', (category,))]
    region_values = {(r['product_id'], r['region_id']): dict(r) for r in db.execute('SELECT * FROM inventory_region_norms')}
    loc_values = {(r['product_id'], r['location_id']): r['value'] for r in db.execute('SELECT * FROM inventory_location_norms')}
    for p in products:
        p['regions'] = {}
        for r in regions:
            v = region_values.get((p['id'], r['id']), {})
            p['regions'][str(r['id'])] = {'mode': v.get('mode', 'locations'), 'value': v.get('value') or None,
                'locations': {str(l['id']): loc_values.get((p['id'], l['id'])) or None for l in r['places']}}
    return {'category': category, 'regions': regions, 'products': products}


def columns(baseline):
    result = [('id', 'ID системы'), ('name', 'Товар'), ('article', 'ID 1С')]
    for r in baseline['regions']:
        result.extend([(f'r{r["id"]}:mode', f'{r["name"]} · Режим'),
                       (f'r{r["id"]}:value', f'{r["name"]} · Норматив региона')])
        result.extend((f'r{r["id"]}:l{p["id"]}', f'{r["name"]} · {p["name"]}') for p in r['places'])
    return result


def workbook(baseline, template_id):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Нормативы'
    meta = wb.create_sheet('_сведения')
    meta.sheet_state = 'veryHidden'
    meta['A1'] = template_id
    cols = columns(baseline)
    ws.append([label for _, label in cols])
    ws.freeze_panes = 'D2'
    ws.auto_filter.ref = f'A1:{get_column_letter(len(cols))}{max(1, len(baseline["products"])+1)}'
    ws.column_dimensions['A'].hidden = True
    for i, (_, label) in enumerate(cols, 1):
        cell = ws.cell(1, i)
        cell.data_type = 's'
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='305F72')
        ws.column_dimensions[get_column_letter(i)].width = 38 if i == 2 else 22
    mode_validation = DataValidation(type='list', formula1='"Регион,Места хранения"')
    mode_validation.error = 'Выберите режим из списка.'
    mode_validation.showErrorMessage = True
    ws.add_data_validation(mode_validation)
    for i, (key, _) in enumerate(cols, 1):
        if key.endswith(':mode'):
            mode_validation.add(f'{get_column_letter(i)}2:{get_column_letter(i)}1048576')
    for product in baseline['products']:
        row = [product['id'], product['name'], product['article'] or '']
        for r in baseline['regions']:
            values = product['regions'][str(r['id'])]
            row.extend([MODE_LABELS[values['mode']], values['value']])
            row.extend(values['locations'][str(p['id'])] for p in r['places'])
        ws.append(row)
        for cell in ws[ws.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = 's'
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def norm(value, row):
    if value is None or value == '':
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f'Строка {row}: норматив должен быть целым неотрицательным числом.')
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f'Строка {row}: норматив должен быть целым числом.')
        value = int(value)
    try:
        return stock_norms.parse_value(str(value).strip()) or None
    except ValueError as exc:
        raise ValueError(f'Строка {row}: {exc}') from None


def parse(raw, lookup):
    wb = None
    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) > 1000 or sum(x.file_size for x in members) > 40 * 1024 * 1024:
                raise ValueError('Файл Excel слишком большой после распаковки.')
            if len({member.filename for member in members}) != len(members):
                raise ValueError('Файл Excel содержит повторяющиеся части.')
            for member in members:
                if not member.is_dir():
                    with archive.open(member) as xml:
                        reject_xml_doctype(xml)
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
        if 'Нормативы' not in wb or '_сведения' not in wb:
            raise ValueError('Нужен шаблон нормативов, скачанный из приложения.')
        template_id = wb['_сведения']['A1'].value
        if not isinstance(template_id, str) or len(template_id) != 48:
            raise ValueError('Шаблон не найден или срок его действия истёк. Скачайте новый.')
        baseline = lookup(template_id)
        if baseline is None:
            raise ValueError('Шаблон не найден или срок его действия истёк. Скачайте новый.')
        ws = wb['Нормативы']
        cols = columns(baseline)
        if ws.max_column != len(cols) or ws.max_row > len(baseline['products']) + 1:
            raise ValueError('Структура файла изменилась: не добавляйте столбцы и строки с товарами.')
        if [cell.value for cell in next(ws.iter_rows(min_row=1, max_row=1))] != [label for _, label in cols]:
            raise ValueError('Заголовки файла изменены. Скачайте новый шаблон.')
        original = {p['id']: p for p in baseline['products']}
        changes, seen = [], set()
        for row_number, cells in enumerate(ws.iter_rows(min_row=2), 2):
            if all(cell.value is None for cell in cells):
                continue
            if any(cell.data_type == 'f' for cell in cells):
                raise ValueError(f'Строка {row_number}: формулы не поддерживаются; укажите значения.')
            ident = cells[0].value
            if isinstance(ident, bool) or not isinstance(ident, int) or ident not in original or ident in seen:
                raise ValueError(f'Строка {row_number}: неизвестный или повторяющийся ID товара.')
            seen.add(ident)
            before = original[ident]
            if cells[1].value != before['name'] or (cells[2].value or '') != (before['article'] or ''):
                raise ValueError(f'Строка {row_number}: название или ID 1С изменены. Эти столбцы редактировать нельзя.')
            pos = 3
            for region in baseline['regions']:
                old = before['regions'][str(region['id'])]
                raw_mode = cells[pos].value
                if raw_mode not in MODES:
                    raise ValueError(f'Строка {row_number}: выберите режим для региона {region["name"]}.')
                new = {'mode': MODES[raw_mode], 'value': norm(cells[pos+1].value, row_number), 'locations': {}}
                pos += 2
                for place in region['places']:
                    new['locations'][str(place['id'])] = norm(cells[pos].value, row_number)
                    pos += 1
                if new != old:
                    changes.append({'id': ident, 'name': before['name'], 'article': before['article'],
                        'region_id': region['id'], 'region': region['name'], 'old': old, 'new': new})
        return template_id, baseline, changes
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('Не удалось прочитать файл Excel. Используйте скачанный шаблон .xlsx.') from exc
    finally:
        if wb is not None:
            wb.close()


def check_current(db, baseline, changes):
    current = snapshot(db, baseline['category'])
    if current['regions'] != baseline['regions']:
        raise ValueError('Регионы или места хранения изменились. Скачайте новый шаблон.')
    products = {p['id']: p for p in current['products']}
    conflicts = []
    for change in changes:
        product = products.get(change['id'])
        if not product or product['article'] != change['article'] or product['regions'][str(change['region_id'])] != change['old']:
            conflicts.append(f'{change["name"]} · {change["region"]}')
    return conflicts


def apply(db, baseline, changes):
    conflicts = check_current(db, baseline, changes)
    if conflicts:
        raise ValueError('Нормативы изменились после выгрузки: ' + '; '.join(conflicts[:20]) + '. Скачайте новый шаблон.')
    for change in changes:
        new = change['new']
        stock_norms.save_region(db, change['id'], change['region_id'], new['mode'],
            '' if new['value'] is None else str(new['value']),
            {int(k): '' if v is None else str(v) for k, v in new['locations'].items()})
