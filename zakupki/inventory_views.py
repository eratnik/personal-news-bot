"""Server-rendered stock summaries and norm editing, without client scripts."""

import html
import urllib.parse
from datetime import datetime, timezone
import stock_norms


def esc(value):
    return html.escape(str(value), quote=True)


def display(value, signed=False):
    if value is None:
        return '—'
    return f'{value:+d}' if signed else str(value)


def stock_url(category, **params):
    return '?' + urllib.parse.urlencode({'stock_view': category, **params})


def summary(snapshot, category, query, token=''):
    term = query.get('stock_search', [''])[0].strip()[:120]
    state = query.get('stock_status', [''])[0]
    region_filter = query.get('stock_region', [''])[0]
    valid_regions = {r['id'] for r in snapshot['regions']}
    expanded = {int(x) for x in query.get('open_regions', [''])[0].split(',')
                if x.isascii() and x.isdigit() and len(x) <= 10 and int(x) in valid_regions}
    try:
        region_id = int(region_filter) if region_filter else None
    except ValueError:
        region_id = None
    if region_id not in valid_regions:
        region_id = None
    shown_regions = [r for r in snapshot['regions'] if region_id is None or r['id'] == region_id]
    if state not in {'', 'deficit', 'incomplete'}:
        state = ''
    def filter_product(p):
        if term.casefold() not in (p['name'] + ' ' + (p['article'] or '') + ' ' + (p['watch_item'] or '')).casefold():
            return False
        values = next((r for r in p['regions'] if r['id'] == region_id), p) if region_id else p
        if state == 'deficit':
            deficits = p['recommendation']['deficits']
            return any(region_id is None or d['region_id'] == region_id for d in deficits)
        return state == '' or (state == 'incomplete' and values['norm'] is None)
    products = [p for p in snapshot['products'] if filter_product(p)]
    page_raw = query.get('stock_page', ['1'])[0]
    page = int(page_raw) if page_raw.isascii() and page_raw.isdigit() and len(page_raw) <= 6 else 1
    pages = max(1, (len(products) + 49) // 50)
    page = min(max(page, 1), pages)
    archived = query.get('archived') == ['1']
    common = {'stock_search': term, 'stock_status': state, 'stock_region': region_filter, 'archived': '1' if archived else '',
              'stock_page': str(page), 'open_regions': ','.join(map(str, sorted(expanded)))}
    regions = ''.join(f'<option value="{r["id"]}"{" selected" if region_id == r["id"] else ""}>{esc(r["name"])}</option>' for r in snapshot['regions'])
    filters = (f'<form method="get" class="fields stock-filters"><input type="hidden" name="stock_view" value="{category}">'
               f'<input type="hidden" name="archived" value="{int(archived)}">'
               f'<input type="hidden" name="open_regions" value="{esc(common["open_regions"])}">'
               f'<label>Поиск товара<input name="stock_search" value="{esc(term)}" placeholder="Название, артикул или ID"></label>'
               f'<label>Регион<select name="stock_region"><option value="">Все</option>{regions}</select></label>'
               f'<label>Состояние<select name="stock_status"><option value="">Все</option>'
               f'<option value="deficit"{" selected" if state == "deficit" else ""}>Ниже норматива</option>'
               f'<option value="incomplete"{" selected" if state == "incomplete" else ""}>Норматив не заполнен</option>'
               '</select></label><button>Применить</button></form>')
    headings = ['<th rowspan="2">Выбор</th>', '<th rowspan="2" class="fixed-product">Товар</th>', '<th rowspan="2">Остаток</th>', '<th rowspan="2">Запас</th>', '<th rowspan="2">Отклонение</th>', '<th rowspan="2">Рекомендация</th>']
    subheadings = []
    region_places = {r['id']: [] for r in snapshot['regions']}
    if snapshot['products']:
        region_places = {r['id']: r['places'] for r in snapshot['products'][0]['regions']}
    for r in shown_regions:
        selected = set(expanded)
        selected.symmetric_difference_update({r['id']})
        href = stock_url(category, **{**common, 'open_regions': ','.join(map(str, sorted(selected)))})
        expanded_now = r['id'] in expanded
        action = 'Свернуть' if expanded_now else 'Раскрыть'
        headings.append(f'<th rowspan="2"><a href="{esc(href)}" aria-label="{action} {esc(r["name"])}">'
                        f'{"−" if expanded_now else "+"} {esc(r["name"])}</a><span class="sub">Отклонение</span></th>')
        if expanded_now:
            for loc in region_places[r['id']]:
                headings.append(f'<th colspan="3" class="location-heading" title="{esc(loc["name"])}">{esc(loc["name"])}</th>')
                subheadings.extend(f'<th class="stock-subheading">{label}</th>' for label in ('Остаток', 'Запас', 'Отклонение'))
    rows = []
    for p in products[(page - 1) * 50:page * 50]:
        detail = stock_url(category, stock_item=p['id'])
        product_name = esc(p['name']) if archived else f'<a href="{esc(detail)}">{esc(p["name"])}</a>'
        cells = [f'<td><input form="stock-selection" type="checkbox" name="product_id" value="{p["id"]}" aria-label="Выбрать {esc(p["name"])}"></td>',
                 f'<td class="fixed-product">{product_name}'
                 f'<span class="sub">{esc(p["article"] or "Артикул не указан")}</span></td>',
                 f'<td>{display(p["stock"])}</td>', f'<td>{display(p["norm"])}</td>',
                 f'<td class="{"deficit" if p["deviation"] is not None and p["deviation"] < 0 else ""}">{display(p["deviation"], True)}</td>',
                 f'<td>{esc(p["recommendation"]["status"])}</td>']
        for r in p['regions']:
            if region_id is not None and r['id'] != region_id:
                continue
            cells.append(f'<td class="{"deficit" if r["deviation"] is not None and r["deviation"] < 0 else ""}">{display(r["deviation"], True)}</td>')
            if r['id'] in expanded:
                for loc in r['places']:
                    cells.extend(f'<td>{display(loc[key], key == "deviation")}</td>' for key in ('stock', 'norm', 'deviation'))
        rows.append('<tr>' + ''.join(cells) + '</tr>')
    page_links = []
    for num, label in ((page-1, '← Назад'), (page+1, 'Далее →')):
        if 1 <= num <= pages:
            page_links.append(f'<a href="{esc(stock_url(category, **{**common, "stock_page": str(num)}))}">{label}</a>')
    pagination = f'<p>Страница {page} из {pages} · {" · ".join(page_links)}</p>'
    title = 'Запас бытовой техники' if category == 'appliances' else 'Запас запчастей'
    warning = '<p class="error">Состав мест хранения изменён; требуется новый полный отчёт.</p>' if snapshot['structure_stale'] else ''
    if snapshot['expired']:
        warning += f'<p class="error">Остатки не обновлялись более {snapshot["max_age_hours"]} ч или дата отчёта указана в будущем. Требуется новый отчёт.</p>'
    if not snapshot['checked']:
        warning += '<p class="sub">Остатки ещё не загружены.</p>'
    else:
        date = datetime.fromtimestamp(snapshot['checked'] + 3 * 3600, timezone.utc).strftime('%d.%m.%Y %H:%M')
        warning += f'<p class="sub">Последний успешный импорт: {date}.</p>'
    switch = stock_url(category, archived='' if archived else '1')
    action = 'inventory_restore_products' if archived else 'inventory_archive_products'
    label = 'Вернуть выбранные' if archived else 'Удалить выбранные из запаса'
    imported = query.get('norm_imported', [''])[0]
    feedback = f'<p>Нормативы сохранены. Изменено регионов: {esc(imported)}.</p>' if imported.isascii() and imported.isdigit() else ''
    form = (f'<form id="stock-selection" method="post"><input type="hidden" name="token" value="{esc(token)}">'
            f'<input type="hidden" name="category" value="{category}"><button name="action" value="{action}">{label}</button></form>')
    return (f'<section><h2>{title} · {len(products)}</h2>{warning}{feedback}'
            f'<p><a href="?stock_export={category}">Выгрузить рекомендации</a>'
            + (' · <a href="?orderable_export=appliances">Выгрузить товары к заказу</a>' if category == 'appliances' else '') + '</p>'
            + ('<p class="sub">В товары к заказу попадают позиции с непокрытой потребностью, независимо от наличия у поставщика. Пустое отклонение означает, что норматив места не задан или действует норматив региона.</p>' if category == 'appliances' else '')
            + f'<p><a href="?norm_template={category}">Скачать шаблон нормативов</a></p>'
            '<p class="sub">Заполните нормативы в скачанном файле: пустое поле и 0 означают, что норматив не задан. '
            'После загрузки проверьте изменения и подтвердите сохранение. Шаблон действует 90 дней.</p>'
            f'<form method="post" enctype="multipart/form-data" class="fields">'
            f'<input type="hidden" name="token" value="{esc(token)}"><input type="hidden" name="action" value="norm_import_preview">'
            f'<input type="hidden" name="category" value="{category}">'
            '<label>Файл нормативов (.xlsx)<input type="file" name="workbook" accept=".xlsx" required></label>'
            '<button>Проверить нормативы</button></form>'
            f'<p><a href="{esc(switch)}">{"К текущим товарам" if archived else "Удалённые товары"}</a></p>'
            f'{filters}{pagination}{form}'
            f'<div class="table watch-scroll" role="region" aria-label="Сводный запас" tabindex="0">'
            f'<table class="stock-summary"><thead><tr>{"".join(headings)}</tr><tr>{"".join(subheadings)}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
            f'{"" if rows else "<p>По выбранным условиям товаров нет.</p>"}{pagination}</section>')


def detail(product, category, render_form, submitted=None, embedded=False):
    submitted = submitted or {}
    def text(value):
        return '' if value is None else str(value)
    forms = []
    for r in product['regions']:
        mode = submitted.get(f'mode_{r["id"]}', r['mode'])
        locations = ''.join(f'<label>{esc(loc["name"])} · остаток {display(loc["stock"])}'
            f'<input type="number" min="0" max="100000000" name="loc_{loc["id"]}" value="{esc(submitted.get(f"loc_{loc["id"]}", text(loc["stored_norm"])))}"></label>'
            for loc in r['places'])
        fields = (f'<label>Режим<select name="mode_{r["id"]}"><option value="region"{" selected" if mode == "region" else ""}>Норматив региона</option>'
            f'<option value="locations"{" selected" if mode == "locations" else ""}>Нормативы мест хранения</option></select></label>'
            f'<label>Норматив региона<input type="number" min="0" max="100000000" name="region_value_{r["id"]}" value="{esc(submitted.get(f"region_value_{r["id"]}", text(r["region_value"])))}"></label>'
            f'{locations}')
        forms.append(f'<details{" open" if submitted else ""}><summary>{esc(r["name"])} · остаток {display(r["stock"])} · '
                     f'норматив {display(r["norm"])} · отклонение {display(r["deviation"], True)}</summary>'
                     f'<div class="fields">{fields}</div></details>')
    form_content = (f'<input type="hidden" name="product_id" value="{product["id"]}">'
                    f'<input type="hidden" name="category" value="{category}">'
                    + (f'<input type="hidden" name="return_item" value="{esc(product["watch_item"])}">' if embedded and product['watch_item'] else '')
                    + f'<input type="hidden" name="revision" value="{esc(submitted.get("revision", stock_norms.norm_revision(product)))}">'
                    + ''.join(forms) + '<button>Сохранить все регионы</button>')
    recommendation = product['recommendation']
    has_calculation = recommendation['status'] not in ('Нет актуальных остатков', 'Нет расчёта', 'Норматив не задан')
    price = product.get('price', {})
    price_text = (f'<p>Закупка с подтверждённым наличием: {esc(price.get("confirmed_price") or "нет")}; '
                  f'{esc(price.get("confirmed_supplier") or "")} · Без подтверждённого наличия: '
                  f'{esc(price.get("unconfirmed_price") or "нет")} {esc(price.get("unconfirmed_supplier") or "")}. '
                  f'Цель: {esc(price.get("target") or "—")} · {esc(price.get("status") or "")}</p>') if category == 'appliances' and not embedded else ''
    needs = ''
    if has_calculation:
        for region in product['regions']:
            targets = ([{'name': region['name'], 'location': None, 'region_id': region['id']}]
                       if region['mode'] == 'region' and region['norm'] is not None else
                       [dict(p, location=p['id'], region_id=region['id']) for p in region['places'] if p['norm'] is not None])
            for target in targets:
                deficit = next((d for d in recommendation['deficits'] if d.get('location') == target['location']
                                and d['region_id'] == target['region_id']), {})
                needs += f'<li>{esc(target["name"])}: потребность {deficit.get("need", 0)}, не покрыто {deficit.get("uncovered", 0)}</li>'
    moves = ''.join(f'<li>{esc(t["source_name"])} → {esc(t["destination_name"])}: {t["quantity"]}; '
                    f'остаток источника {t["before"]} → {t["after"]}; '
                    f'норматив источника {display(t["source_norm"])}; '
                    f'регион источника {t["source_region_before"]} → {t["source_region_after"]}, '
                    f'норматив региона {display(t["source_region_norm"])}</li>'
                    for t in recommendation['transfers'])
    heading = ('' if embedded else f'<p><a href="{esc(stock_url(category))}">← К сводному запасу</a></p><h2>{esc(product["name"])}</h2>')
    return (f'<section>{heading}<p>Артикул: {esc(product["article"] or "не указан")}</p>'
            f'<p>Остаток: {display(product["stock"])} · Норматив: {display(product["norm"])} · '
            f'Отклонение: {display(product["deviation"], True)}</p>'
            f'<h3>{esc(recommendation["status"])}</h3><p>{esc(recommendation["reason"])}</p>'
            f'{price_text}'
            f'<p>Потребность: {display(recommendation["total_need"] if has_calculation else None)} · Не покрыто: {display(recommendation["uncovered"] if has_calculation else None)}</p>'
            f'<p>Предложено со складов: {display(sum(t["quantity"] for t in recommendation["transfers"]) if has_calculation else None)}</p>'
            f'<ul>{needs}</ul><ul>{moves}</ul><p class="sub">Перемещения являются рекомендациями и не оформляются автоматически.</p>'
            '<p class="sub">Пустое поле и ноль означают, что норматив не задан. Значения другого режима сохраняются.</p>'
            f'{render_form("inventory_norm_save_all", form_content)}</section>')
