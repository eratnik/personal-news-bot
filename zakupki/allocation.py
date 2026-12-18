"""Deterministic, non-mutating stock allocation for a single product."""


def calculate(product, detailed=True):
    """Return explainable hypothetical transfers; no database changes are made.

    Region targets are pooled: a transfer within that region cannot reduce its
    deficit. Store targets are served before warehouse and regional targets.
    """
    regions = product['regions']
    controlled = any((r.get('norm') or 0) > 0 for r in regions)
    empty = {'transfers': [], 'deficits': [], 'total_need': 0, 'uncovered': 0}
    if not controlled:
        return {**empty, 'status': 'Норматив не задан', 'reason': 'Нет положительных нормативов.'}
    if not detailed or not product.get('article'):
        return {**empty, 'status': 'Нет актуальных остатков',
                'reason': 'Для расчёта необходим актуальный детальный импорт и связь с товаром 1С.'}
    places = [dict(p, region_id=r['id']) for r in regions for p in r['places']]
    if any(p.get('stock') is None or p['stock'] < 0 for p in places):
        return {**empty, 'status': 'Нет актуальных остатков', 'reason': 'Остатки отдельных мест неизвестны.'}
    if any(p.get('kind') not in ('store', 'warehouse') and (p['stock'] or p.get('norm')) for p in places):
        return {**empty, 'status': 'Нет расчёта', 'reason': 'Укажите тип мест хранения с остатком или нормативом.'}
    by_id = {p['id']: p for p in places}
    if len(by_id) != len(places):
        raise ValueError('duplicate location')
    region_by_id = {r['id']: r for r in regions}
    warehouses = [p for p in places if p.get('kind') == 'warehouse']
    remaining = {p['id']: p['stock'] for p in warehouses}
    regional_stock = {r['id']: sum(p['stock'] for p in r['places']) for r in regions}
    transfers, deficits = [], []

    def serve(destination, need, store_priority):
        outstanding = need
        rid = destination['region_id']
        sources = sorted(warehouses, key=lambda p: (p['region_id'] != rid, p['region_id'], p['id']))
        for source in sources:
            if source['id'] == destination.get('location'):
                continue
            # A move within a pooled region cannot meet its regional target.
            if destination['kind'] == 'region' and source['region_id'] == rid:
                continue
            before = remaining[source['id']]
            available = before
            source_region = region_by_id[source['region_id']]
            if not store_priority:
                if source_region['mode'] == 'region' and (source_region.get('norm') or 0) > 0:
                    available = min(available, max(0, regional_stock[source['region_id']] - source_region['norm']))
                elif source_region['mode'] == 'locations':
                    available = max(0, available - (source.get('norm') or 0))
            amount = min(outstanding, available)
            if amount:
                region_before = regional_stock[source['region_id']]
                remaining[source['id']] -= amount
                regional_stock[source['region_id']] -= amount
                regional_stock[rid] += amount
                if destination['kind'] == 'warehouse':
                    remaining[destination['location']] += amount
                transfers.append({'source': source['id'], 'source_name': source['name'],
                    'source_region': source['region_id'], 'destination': destination.get('location'),
                    'destination_name': destination['name'], 'destination_region': rid,
                    'quantity': amount, 'before': before, 'after': remaining[source['id']],
                    'source_norm': source.get('norm'), 'source_region_norm': source_region.get('norm')
                    if source_region['mode'] == 'region' else None,
                    'source_region_before': region_before,
                    'source_region_after': regional_stock[source['region_id']]})
                outstanding -= amount
            if not outstanding:
                break
        deficits.append({**destination, 'need': need, 'uncovered': outstanding})

    stores = sorted((p for p in places if p.get('kind') == 'store' and (p.get('norm') or 0) > 0),
                    key=lambda p: (p['region_id'], p['id']))
    for p in stores:
        need = max(0, p['norm'] - p['stock'])
        if need:
            serve({'kind': 'store', 'location': p['id'], 'region_id': p['region_id'], 'name': p['name']}, need, True)
    targets = ([{'kind': 'warehouse', 'location': p['id'], 'region_id': p['region_id'], 'name': p['name'], 'norm': p['norm']}
                for p in warehouses if (p.get('norm') or 0) > 0]
               + [{'kind': 'region', 'region_id': r['id'], 'name': r['name'], 'norm': r['norm']}
                  for r in regions if r['mode'] == 'region' and (r.get('norm') or 0) > 0])
    for target in sorted(targets, key=lambda p: (p['region_id'], p.get('location', 0))):
        current = regional_stock[target['region_id']] if target['kind'] == 'region' else remaining[target['location']]
        need = max(0, target['norm'] - current)
        if need:
            serve(target, need, False)
    total_need = sum(d['need'] for d in deficits)
    uncovered = sum(d['uncovered'] for d in deficits)
    status = 'Требуется закупка' if uncovered else 'Обеспечить со склада' if transfers else 'Запасы в норме'
    return {'status': status, 'reason': '', 'transfers': transfers, 'deficits': deficits,
            'total_need': total_need, 'uncovered': uncovered}


def allocate(places):
    """Compatibility wrapper for location-mode callers and focused tests."""
    for p in places:
        if p['kind'] not in ('store', 'warehouse') or p['stock'] is None or p['stock'] < 0 or (p.get('norm') is not None and p['norm'] < 0):
            raise ValueError('invalid location')
    regions = []
    for region_id in sorted({p['region_id'] for p in places}):
        region_places = [dict(p, name=str(p['id'])) for p in places if p['region_id'] == region_id]
        regions.append({'id': region_id, 'name': str(region_id), 'mode': 'locations',
                        'norm': sum(p.get('norm') or 0 for p in region_places), 'places': region_places})
    return calculate({'article': 'test', 'regions': regions})
