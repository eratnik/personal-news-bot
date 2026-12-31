"""Excel export of the same stock snapshot used by the interface."""

from io import BytesIO
import re
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


def orderable_workbook(snapshot):
    """Export only products with calculated need not covered by proposed transfers."""
    if not snapshot.get('detailed'):
        raise ValueError('Нет актуальных детальных остатков. Сначала обновите полный отчёт 1С.')
    wb = Workbook()
    ws = wb.active
    ws.title = 'К заказу'
    ws.freeze_panes = 'C2'
    regions = snapshot['products'][0]['regions'] if snapshot['products'] else []
    locations = [(region['id'], place['id'], region['name'], place['name'])
                 for region in regions for place in region['places']]
    ws.append(['Артикул 1С', 'Наименование товара'] + [f'{region} · {place}' for _, _, region, place in locations]
              + [f'{region["name"]} · не покрыто' for region in regions] + ['Всего не покрыто'])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='305F72')
        cell.alignment = Alignment(wrap_text=True, vertical='center')
    ws.row_dimensions[1].height = 32
    ws.column_dimensions['A'].width = 22
    ws.column_dimensions['B'].width = 42
    for i in range(3, len(locations) + len(regions) + 4):
        ws.column_dimensions[get_column_letter(i)].width = 22
    for product in snapshot['products']:
        rec = product['recommendation']
        if rec['status'] in ('Нет актуальных остатков', 'Нет расчёта', 'Норматив не задан') or rec['uncovered'] <= 0:
            continue
        places = {(r['id'], p['id']): p for r in product['regions'] for p in r['places']}
        product_regions = {r['id']: r for r in product['regions']}
        deficits = rec.get('deficits', [])
        values = ([product['article'] or '', product['name']]
                  + [places[(rid, lid)]['deviation'] for rid, lid, _, _ in locations]
                  + [sum(d['uncovered'] for d in deficits if d['region_id'] == region['id'])
                     if product_regions[region['id']].get('norm') is not None else None for region in regions]
                  + [rec['uncovered']])
        for i, value in enumerate(values, 1):
            if isinstance(value, str):
                value = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', value)[:32767]
            cell = ws.cell(ws.max_row + 1 if i == 1 else ws.max_row, i, value)
            if isinstance(value, str):
                cell.data_type = 's'
    ws.auto_filter.ref = f'A1:{get_column_letter(len(locations) + len(regions) + 3)}{max(1, ws.max_row)}'
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def workbook(snapshot, category):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Рекомендации'
    ws.freeze_panes = 'C3'
    ws.sheet_properties.outlinePr.summaryRight = False
    columns = [('Товар', lambda p: p['name']), ('ID 1С', lambda p: p['article'] or ''),
               ('Физический остаток', lambda p: p['stock']), ('Норматив', lambda p: p['norm']),
               ('Потребность', lambda p: p['recommendation']['total_need'] if p['recommendation']['status'] not in ('Нет актуальных остатков', 'Нет расчёта', 'Норматив не задан') else None),
               ('Не покрыто', lambda p: p['recommendation']['uncovered'] if p['recommendation']['status'] not in ('Нет актуальных остатков', 'Нет расчёта', 'Норматив не задан') else None),
               ('Предложено со складов', lambda p: sum(t['quantity'] for t in p['recommendation']['transfers']) if p['recommendation']['status'] not in ('Нет актуальных остатков', 'Нет расчёта', 'Норматив не задан') else None),
               ('Рекомендация', lambda p: p['recommendation']['status']),
               ('Причина', lambda p: p['recommendation']['reason'])]
    if category == 'appliances':
        columns += [('Цена с наличием', lambda p: p.get('price', {}).get('confirmed_price_num')),
                    ('Поставщик и наличие', lambda p: p.get('price', {}).get('confirmed_supplier', '')),
                    ('Цена без подтверждения', lambda p: p.get('price', {}).get('unconfirmed_price_num')),
                    ('Поставщик без подтверждения', lambda p: p.get('price', {}).get('unconfirmed_supplier', '')),
                    ('Цель', lambda p: p.get('price', {}).get('target', '')),
                    ('Состояние цели', lambda p: p.get('price', {}).get('status', ''))]
    groups = []
    template = snapshot['products'][0]['regions'] if snapshot['products'] else []
    for region in template:
        rid = region['id']
        start = len(columns) + 1
        def find_region(p, ident=rid):
            return next(r for r in p['regions'] if r['id'] == ident)
        columns += [('Остаток региона', lambda p, f=find_region: f(p)['stock']),
                    ('Норматив региона', lambda p, f=find_region: f(p)['norm'])]
        detail_start = len(columns) + 1
        for loc in region['places']:
            lid = loc['id']
            def place(p, f=find_region, ident=lid):
                return next(x for x in f(p)['places'] if x['id'] == ident)
            def deficit(p, ident=lid):
                return next((d for d in p['recommendation']['deficits'] if d.get('location') == ident), {})
            def value_or_zero(p, key, f=place, d=deficit):
                if f(p)['norm'] is None or p['recommendation']['status'] in ('Нет актуальных остатков', 'Нет расчёта', 'Норматив не задан'):
                    return None
                return d(p).get(key, 0)
            def sources(p, ident=lid):
                return '; '.join(f'{t["source_name"]}: {t["quantity"]} ({t["before"]} → {t["after"]}; норматив {t["source_norm"] if t["source_norm"] is not None else "—"}; регион {t["source_region_before"]} → {t["source_region_after"]}, норматив {t["source_region_norm"] if t["source_region_norm"] is not None else "—"})'
                                 for t in p['recommendation']['transfers'] if t['destination'] == ident)
            columns += [(f'{loc["name"]}: остаток', lambda p, f=place: f(p)['stock']),
                        (f'{loc["name"]}: норматив', lambda p, f=place: f(p)['norm']),
                        (f'{loc["name"]}: потребность', lambda p, f=value_or_zero: f(p, 'need')),
                        (f'{loc["name"]}: не покрыто', lambda p, f=value_or_zero: f(p, 'uncovered')),
                        (f'{loc["name"]}: источники', sources)]
        columns += [('Потребность региона', lambda p, ident=rid: sum(d['need'] for d in p['recommendation']['deficits'] if d['region_id'] == ident) if p['recommendation']['status'] not in ('Нет актуальных остатков', 'Нет расчёта', 'Норматив не задан') else None),
                    ('Не покрыто в регионе', lambda p, ident=rid: sum(d['uncovered'] for d in p['recommendation']['deficits'] if d['region_id'] == ident) if p['recommendation']['status'] not in ('Нет актуальных остатков', 'Нет расчёта', 'Норматив не задан') else None),
                    ('Источники региона', lambda p, ident=rid: '; '.join(
                        f'{t["source_name"]} → {t["destination_name"]}: {t["quantity"]} ({t["before"]} → {t["after"]}; норматив {t["source_norm"] if t["source_norm"] is not None else "—"}; регион {t["source_region_before"]} → {t["source_region_after"]}, норматив {t["source_region_norm"] if t["source_region_norm"] is not None else "—"})'
                        for t in p['recommendation']['transfers'] if t['destination_region'] == ident))]
        groups.append((region['name'], start, len(columns), detail_start, len(columns) - 3))
    def safe_text(value):
        return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', value)[:32767]
    for index, (label, _) in enumerate(columns, 1):
        cell = ws.cell(2, index, safe_text(label))
        cell.data_type = 's'
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='305F72')
        cell.alignment = Alignment(wrap_text=True, vertical='center')
        ws.column_dimensions[get_column_letter(index)].width = 22
    for name, start, end, detail_start, detail_end in groups:
        ws.merge_cells(start_row=1, start_column=start, end_row=1, end_column=end)
        title = ws.cell(1, start, safe_text(name))
        title.data_type = 's'
        title.font = Font(bold=True)
        if detail_start <= detail_end:
            ws.column_dimensions.group(get_column_letter(detail_start), get_column_letter(detail_end), outline_level=1, hidden=True)
            ws.column_dimensions[get_column_letter(detail_start - 1)].collapsed = True
    for row_index, product in enumerate(snapshot['products'], 3):
        for column_index, (_, getter) in enumerate(columns, 1):
            value = getter(product)
            if isinstance(value, str):
                value = safe_text(value)
            cell = ws.cell(row_index, column_index, value)
            if isinstance(value, str):
                cell.data_type = 's'  # Imported names must never become formulas.
    ws.auto_filter.ref = f'A2:{get_column_letter(len(columns))}{max(2, ws.max_row)}'
    ws.row_dimensions[2].height = 42
    out = BytesIO()
    wb.save(out)
    return out.getvalue()
