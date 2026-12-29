"""Staging and atomic application of the explicitly configured own XLS format."""
from collections import Counter
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
import json
import uuid
from django.db import transaction
from django.utils import timezone
from price_import import parse_xls, validate_own_headers
from .models import AuditEvent, Category, ImportRun, Offer, PriceQuarantine, PriceProfile, PublicationJob, Product, Source, SourceCategoryMap, SourceMatch
from .normalize import parse_configured, validate_headers
from .fetch import download_https

MAX_BYTES = 10 * 1024 * 1024


@transaction.atomic
def assign_categories_from_applied(run_id, actor=None):
    run = ImportRun.objects.select_related('source').get(pk=run_id)
    Source.objects.select_for_update().get(pk=run.source_id)
    latest = ImportRun.objects.filter(source_id=run.source_id, status='applied').order_by('-applied_at', '-pk').first()
    if not run.source.trusted_auto_create or not latest or latest.pk != run.pk or run.is_delta:
        raise ValueError('Нужна последняя применённая полная загрузка доверенного источника')
    rows, errors, _ = reviewed_rows(run)
    if errors:
        raise ValueError('В загрузке есть неразобранные ошибки')
    mappings = dict(SourceMatch.objects.filter(source_id=run.source_id).values_list('source_code', 'product_id'))
    existing_maps = dict(SourceCategoryMap.objects.filter(source_id=run.source_id).values_list('normalized', 'category_id'))
    by_name = {}
    for category in Category.objects.all():
        by_name.setdefault(category.name.strip().casefold(), []).append(category)
    assignments = {}
    for row in rows:
        name = row.get('source_category', '').strip()
        if not name or row.get('operation') == 'delete':
            continue
        if len(name) > 200 or row['sku'] not in mappings:
            raise ValueError('Не удалось однозначно определить категорию или товар')
        key, product_id = name.casefold(), mappings[row['sku']]
        if product_id in assignments and assignments[product_id][0] != key:
            raise ValueError('У товара противоречивые категории в прайсе')
        assignments[product_id] = (key, name)
    products = Product.objects.in_bulk(assignments)
    changed = []
    for product_id, (key, name) in assignments.items():
        product = products[product_id]
        if product.category_id:
            continue
        category_id = existing_maps.get(key)
        if category_id is None:
            candidates = by_name.get(key, [])
            if len(candidates) > 1:
                raise ValueError('В базе несколько категорий с одинаковым названием')
            category = candidates[0] if candidates else Category.objects.create(name=name)
            by_name[key] = [category]
            SourceCategoryMap.objects.create(source=run.source, source_category=name, category=category)
            category_id = existing_maps[key] = category.pk
        product.category_id = category_id
        changed.append(product)
    if changed:
        Product.objects.bulk_update(changed, ['category'], batch_size=500)
    if changed:
        queue_all_profiles()
    AuditEvent.objects.create(actor=actor, event='source.categories_assigned',
                              details={'source_id': run.source_id, 'run_id': run.pk, 'count': len(changed)})
    return len(changed)


class StaleSnapshotError(ValueError):
    """The URL points to a previously superseded full snapshot."""
TEMPLATE_VERSION = 1


def stage_xls(source, content):
    if not content or len(content) > MAX_BYTES:
        raise ValueError('Размер файла должен быть от 1 байта до 10 МиБ')
    digest = sha256(content).hexdigest()
    previous = ImportRun.objects.filter(source=source, content_hash=digest,
                                        template_fingerprint='own-v1').first()
    if previous:
        return previous, False
    try:
        with NamedTemporaryFile(suffix='.xls', delete=False) as temp:
            temp.write(content)
            name = temp.name
        try:
            valid_headers = validate_own_headers(Path(name))
            rows, errors, _ = parse_xls(Path(name))
            if not valid_headers:
                errors.append({'error': 'Изменились обязательные заголовки собственного XLS'})
        finally:
            Path(name).unlink(missing_ok=True)
    except Exception:
        valid_headers = False
        rows, errors = [], [{'error': 'Не удалось прочитать файл как XLS'}]
    if not rows and not errors:
        errors.append({'error': 'Файл не содержит товаров'})
    counts = Counter(row['sku'] for row in rows)
    for row in rows:
        if counts[row['sku']] > 1:
            errors.append({'row': row['source_row'], 'error': 'Повторяющийся код источника'})
        for key in ('purchase_price', 'stock', 'rrp'):
            if row[key] is not None:
                row[key] = str(row[key])
    run, created = ImportRun.objects.get_or_create(
        source=source, content_hash=digest, template_fingerprint='own-v1',
        defaults={'original': content, 'rows': rows, 'errors': errors,
                  'auto_safe_structure': valid_headers,
                  'status': 'error' if errors else 'review'})
    return run, created


def template_configuration(template):
    config = {name: getattr(template, name) for name in ('id', 'version', 'file_type', 'sheet', 'first_row', 'header_row', 'expected_headers',
              'encoding', 'delimiter', 'columns', 'stock_values', 'range_lower_bound', 'currency',
              'vat_included', 'vat_rate', 'units_per_price', 'default_manufacturer', 'mode', 'delete_values', 'price_variants')}
    # Keep fingerprints of existing templates unchanged when the legacy format is selected.
    if template.price_decimal_separator or template.price_thousands_separator:
        config.update(price_decimal_separator=template.price_decimal_separator,
                      price_thousands_separator=template.price_thousands_separator)
    if template.category_header_rows:
        config['category_header_rows'] = True
    if template.source_key_columns:
        config['source_key_columns'] = template.source_key_columns
    if template.manufacturer_keywords:
        config['manufacturer_keywords'] = template.manufacturer_keywords
    if Source.objects.filter(pk=template.source_id, use_source_code_for_product=True).exists():
        config['use_source_code_for_product'] = True
    if config['vat_rate'] is not None:
        config['vat_rate'] = format(Decimal(str(config['vat_rate'])).normalize(), 'f')
    config['units_per_price'] = format(Decimal(str(config['units_per_price'])).normalize(), 'f')
    fingerprint = sha256(json.dumps(config, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()
    return config, fingerprint


def can_auto_apply(run):
    if not run.auto_safe_structure or run.errors:
        return False
    if run.template_id:
        _, current_fingerprint = template_configuration(run.template)
        return run.template.activated_fingerprint == run.template_fingerprint == current_fingerprint
    return (not run.source.use_source_code_for_product and run.source.own_xls_auto_enabled and ImportRun.objects.filter(source=run.source, template__isnull=True,
            template_fingerprint='own-v1', status='applied').exists())


def stage_configured(source, template, content):
    if template.source_id != source.pk:
        raise ValueError('Шаблон принадлежит другому источнику')
    if not content or len(content) > MAX_BYTES:
        raise ValueError('Размер файла должен быть от 1 байта до 10 МиБ')
    config, fingerprint = template_configuration(template)
    digest = sha256(content).hexdigest()
    previous = ImportRun.objects.filter(source=source, content_hash=digest,
                                        template_fingerprint=fingerprint).first()
    if previous:
        return previous, False
    try:
        valid_headers = validate_headers(content, template)
        rows, errors = parse_configured(content, template)
    except Exception as exc:
        valid_headers = False
        rows, errors = [], [{'error': str(exc) if isinstance(exc, ValueError) else 'Не удалось прочитать файл по выбранному шаблону'}]
    if not rows and not errors:
        errors.append({'error': 'Файл не содержит товаров'})
    return ImportRun.objects.get_or_create(source=source, content_hash=digest, template_fingerprint=fingerprint,
             defaults={'template': template, 'template_version': template.version, 'original': content,
                       'template_config': config, 'is_delta': template.mode == 'delta', 'rows': rows, 'errors': errors,
                       'auto_safe_structure': valid_headers,
                       'status': 'error' if errors else 'review'})


def check_url(source):
    if not source.url or not source.url_template_id or source.url_template.source_id != source.pk:
        raise ValueError('Настройте URL и шаблон этого источника')
    content = download_https(source.url, source.allowed_hosts)
    run, created = stage_configured(source, source.url_template, content)
    if not created and run.status == 'applied' and not run.is_delta:
        # A returned older snapshot cannot confirm the current catalog's freshness.
        if ImportRun.objects.filter(source=source, status='applied', applied_at__gt=run.applied_at).exists():
            raise StaleSnapshotError('Источник вернул ранее применённый прайс вместо более нового; требуется проверка')
        with transaction.atomic():
            Source.objects.select_for_update().get(pk=source.pk)
            if ImportRun.objects.filter(source=source, status='applied', applied_at__gt=run.applied_at).exists():
                raise StaleSnapshotError('Источник вернул ранее применённый прайс вместо более нового; требуется проверка')
            Source.objects.filter(pk=source.pk).update(last_successful_url_check=timezone.now())
            queue_profile_updates(source.pk, only_if_stale=True)
    return run, created


def reviewed_rows(run):
    excluded = set(run.row_exclusions.values_list('row_number', flat=True))
    unresolved = [error for error in run.errors if error.get('row') not in excluded]
    return [row for row in run.rows if row.get('source_row') not in excluded], unresolved, excluded


def _queue_profile(profile, *, only_if_stale=False):
    now = timezone.now()
    if only_if_stale:
        from datetime import timedelta
        last = profile.publications.filter(status='published').order_by('-published_at', '-pk').first()
        if last and last.published_at and last.published_at > now - timedelta(hours=profile.maximum_age_hours):
            return
    pending = PublicationJob.objects.filter(profile=profile, status='pending').order_by('scheduled_for', 'pk').first()
    if pending and pending.scheduled_for > now:
        pending.scheduled_for = now
        pending.save(update_fields=['scheduled_for', 'updated_at'])
    elif not pending:
        PublicationJob.objects.create(profile=profile, scheduled_for=now)


@transaction.atomic
def queue_single_profile(profile_id):
    profile = PriceProfile.objects.select_for_update().filter(pk=profile_id, auto_publish=True).first()
    if profile:
        _queue_profile(profile)


@transaction.atomic
def queue_all_profiles():
    for profile in PriceProfile.objects.select_for_update().filter(auto_publish=True):
        _queue_profile(profile)


@transaction.atomic
def queue_profile_updates(source_id, *, only_if_stale=False):
    """Coalesce pending refreshes without losing an update concurrent with a running job."""
    for profile in PriceProfile.objects.select_for_update().filter(auto_publish=True):
        allowed = profile.allowed_sources.all()
        if (allowed.exists() and not allowed.filter(pk=source_id).exists() and
                not profile.rules.filter(sale_source_id=source_id).exists()):
            continue
        _queue_profile(profile, only_if_stale=only_if_stale)


@transaction.atomic
def approve_gtin_mismatch(run_id, row_number, product_id, actor, reason):
    """Record one reviewed mismatch, bound to the exact source and catalogue GTINs."""
    reason = reason.strip()
    if not reason or len(reason) > 500:
        raise ValueError('Укажите причину подтверждения, не более 500 символов')
    run = ImportRun.objects.select_related('source').get(pk=run_id)
    Source.objects.select_for_update().get(pk=run.source_id)
    run = ImportRun.objects.select_for_update().get(pk=run_id)
    if run.status not in ('review', 'error'):
        raise ValueError('Подтвердить можно только неприменённую загрузку')
    rows, _, _ = reviewed_rows(run)
    candidates = [row for row in rows if row.get('source_row') == row_number and row.get('operation') != 'delete']
    identities = {(row['sku'], row.get('gtin', ''), row.get('manufacturer', ''), row.get('article', '')) for row in candidates}
    if len(identities) != 1:
        raise ValueError('Строка не найдена или содержит неоднозначные варианты товара')
    row = candidates[0]
    product = Product.objects.select_for_update().get(pk=product_id)
    gtin = row.get('gtin', '')
    if not gtin or not product.gtin or gtin == product.gtin:
        raise ValueError('Для подтверждения нужны два разных заполненных штрихкода')
    if len(gtin) > 32 or len(product.gtin) > 32:
        raise ValueError('Штрихкод превышает допустимую длину')
    if Product.objects.filter(gtin=gtin).exclude(pk=product.pk).exists():
        raise ValueError('Штрихкод источника уже используется другой карточкой')
    if (row.get('manufacturer_explicit') and row.get('manufacturer') and
            product.manufacturer_norm != row['manufacturer'].strip().casefold()):
        raise ValueError('Отдельно проверьте конфликт производителя')
    if (row.get('article_explicit') and row.get('article') and
            product.article_norm != row['article'].strip().casefold()):
        raise ValueError('Отдельно проверьте конфликт артикула')
    match = SourceMatch.objects.select_for_update().filter(source_id=run.source_id, source_code=row['sku']).first()
    if match and match.product_id != product.pk:
        raise ValueError('Код источника уже связан с другой карточкой')
    if not match:
        match = SourceMatch(source_id=run.source_id, source_code=row['sku'], product=product)
    match.reviewed_source_gtin = gtin
    match.reviewed_product_gtin = product.gtin
    match.review_reason = reason
    match.save()
    AuditEvent.objects.create(actor=actor, event='match.gtin_mismatch_approved', reference=str(match.pk),
        details={'run_id': run.pk, 'row': row_number, 'source_id': run.source_id,
                 'product_id': product.pk, 'source_gtin': gtin, 'product_gtin': product.gtin, 'reason': reason})
    return match


@transaction.atomic
def apply_snapshot(run_id, actor=None, *, override_thresholds=False, allow_excluded=False):
    # Lock source first to serialize snapshot replacements on supporting databases.
    run = ImportRun.objects.select_related('source').defer('original').get(pk=run_id)
    Source.objects.select_for_update().get(pk=run.source_id)
    run = ImportRun.objects.select_for_update().defer('original').get(pk=run_id)
    rows, unresolved, excluded = reviewed_rows(run) if allow_excluded else (run.rows, run.errors, set())
    if (run.status not in ('review', 'error') or unresolved or not rows or
            (run.status == 'error' and (not run.errors or not excluded))):
        raise ValueError('Загрузка не готова к применению')
    if run.template_id and bool(run.template_config.get('use_source_code_for_product')) != run.source.use_source_code_for_product:
        raise ValueError('Роль основного каталога изменилась: повторите проверку файла')
    if run.source.use_source_code_for_product:
        if not run.source.trusted_auto_create:
            raise ValueError('Для основного каталога требуется доверенный источник')
        if not run.template_id:
            raise ValueError('Для основного каталога используйте мастер настройки файла')
        if run.template_config.get('source_key_columns'):
            raise ValueError('Основной каталог требует отдельный постоянный код товара, а не составной ключ')
    if ImportRun.objects.filter(source_id=run.source_id, status='applied', created_at__gt=run.created_at).exists():
        raise ValueError('Существует более новый применённый снимок')
    updates = [row for row in rows if row.get('operation', 'update') == 'update']
    deletes = [row['sku'] for row in rows if row.get('operation') == 'delete']
    if deletes and not run.is_delta:
        raise ValueError('Операция удаления разрешена только в режиме дельты')
    match_records = {item.source_code: item for item in SourceMatch.objects.filter(source_id=run.source_id).select_related('product')}
    matches = {code: item.product for code, item in match_records.items()}
    wanted_pairs = {(row['manufacturer'].strip().casefold(), row['article'].strip().casefold())
                    for row in updates if row.get('manufacturer') and row.get('article')}
    wanted_gtins = {row['gtin'] for row in updates if row.get('gtin')}
    products_by_pair, products_by_gtin, existing_codes = {}, {}, set()
    if wanted_pairs or wanted_gtins or run.source.use_source_code_for_product:
        for product in Product.objects.only('id', 'code', 'manufacturer_norm', 'article_norm', 'gtin').iterator(chunk_size=2000):
            pair = (product.manufacturer_norm, product.article_norm)
            if pair in wanted_pairs:
                products_by_pair.setdefault(pair, []).append(product)
            if product.gtin in wanted_gtins:
                products_by_gtin.setdefault(product.gtin, set()).add(product.pk)
            if run.source.use_source_code_for_product:
                existing_codes.add(product.code)
    mappings, missing = {}, []
    for row in updates:
        product = matches.get(row['sku'])
        if product is not None:
            if (row.get('manufacturer_explicit') and row.get('manufacturer') and
                    product.manufacturer_norm != row['manufacturer'].strip().casefold()):
                raise ValueError(f"Конфликт производителя, строка {row['source_row']}")
            if (row.get('article_explicit') and row.get('article') and
                    product.article_norm != row['article'].strip().casefold()):
                raise ValueError(f"Конфликт каталожного артикула, строка {row['source_row']}")
        if product is None and row.get('manufacturer') and row.get('article'):
            possible = products_by_pair.get((row['manufacturer'].strip().casefold(),
                                             row['article'].strip().casefold()), [])
            product = possible[0] if len(possible) == 1 else None
            if len(possible) > 1:
                raise ValueError(f"Неоднозначные производитель и артикул, строка {row['source_row']}")
        if (product is None and run.source.trusted_auto_create and
                (row.get('manufacturer') and row.get('article') or run.source.auto_create_without_manufacturer)):
            if row.get('gtin') and products_by_gtin.get(row['gtin']):
                raise ValueError(f"Конфликт GTIN, строка {row['source_row']}")
            manufacturer = row.get('manufacturer', '')
            article = row.get('article', '') if manufacturer or row.get('article_explicit') else ''
            product_code = row['sku'] if run.source.use_source_code_for_product else 'AUTO-' + uuid.uuid4().hex
            if run.source.use_source_code_for_product and (len(product_code) > 100 or product_code in existing_codes):
                raise ValueError(f"Код основного каталога занят или слишком длинный, строка {row['source_row']}")
            product = Product.objects.create(code=product_code, manufacturer=manufacturer,
                       article=article, name=row['name'], gtin=row.get('gtin', ''))
            existing_codes.add(product_code)
            SourceMatch.objects.create(source=run.source, source_code=row['sku'], product=product)
            matches[row['sku']] = product
            if product.manufacturer_norm and product.article_norm:
                products_by_pair.setdefault((product.manufacturer_norm, product.article_norm), []).append(product)
            if product.gtin:
                products_by_gtin.setdefault(product.gtin, set()).add(product.pk)
        if product is not None and run.source.use_source_code_for_product and product.code != row['sku']:
            raise ValueError(f"Код карточки не совпадает с основным каталогом, строка {row['source_row']}")
        if product is not None and row.get('gtin') and product.gtin and row['gtin'] != product.gtin:
            approved = match_records.get(row['sku'])
            if not (approved and approved.product_id == product.pk and approved.review_reason and
                    approved.reviewed_source_gtin == row['gtin'] and approved.reviewed_product_gtin == product.gtin):
                raise ValueError(f"Конфликт GTIN, строка {row['source_row']}")
        if product is not None and row.get('gtin') and products_by_gtin.get(row['gtin'], set()) - {product.pk}:
            raise ValueError(f"Конфликт GTIN с другой карточкой, строка {row['source_row']}")
        if product is None:
            missing.append(row['sku'])
        else:
            mappings[row['sku']] = product.pk
    if missing:
        raise ValueError(f'Нет подтверждённых соответствий: {len(missing)}')
    codes = [(row['sku'], row.get('variant', '')) for row in rows]
    if len(codes) != len(set(codes)):
        raise ValueError('Обнаружены повторяющиеся коды')
    existing = {(o.source_code, o.variant): o for o in Offer.objects.filter(source_id=run.source_id, available=True)}
    previous_count = len(existing) + PriceQuarantine.objects.filter(offer__source_id=run.source_id, pending=True, present=True).count()
    change_count = len(deletes) if run.is_delta else abs(len(rows) - previous_count)
    if not override_thresholds and previous_count and Decimal(change_count) / Decimal(previous_count) > run.source.row_change_limit:
        raise ValueError('Число строк изменилось сверх порога; требуется разбор')
    # Compare returning items with their last recorded price too, even after an absence.
    prior_offers = dict(existing)
    missing_codes = list({row['sku'] for row in updates if (row['sku'], row.get('variant', '')) not in existing})
    for start in range(0, len(missing_codes), 500):
        prior_offers.update({(offer.source_code, offer.variant): offer for offer in
            Offer.objects.filter(source_id=run.source_id, available=False, source_code__in=missing_codes[start:start + 500])})
    # Pending quarantines retain the last confirmed reference even across repeated imports.
    unresolved_prices = {(q.offer.source_code, q.offer.variant): q for q in
                         PriceQuarantine.objects.select_related('offer').filter(offer__source_id=run.source_id, pending=True)}
    quarantine_refs = {}
    for row in updates:
        key = (row['sku'], row.get('variant', ''))
        previous_quarantine = unresolved_prices.get(key)
        old = prior_offers.get(key) or (previous_quarantine.offer if previous_quarantine else None)
        if old is not None:
            incoming_vat = row.get('vat_rate')
            incoming_vat = None if incoming_vat is None else Decimal(str(incoming_vat))
            if (old.currency != row.get('currency', 'BYN') or old.vat_included != row.get('vat_included', False)
                    or old.vat_rate != incoming_vat
                    or old.units_per_price != Decimal(str(row.get('units_per_price', '1')))):
                raise ValueError('Предыдущая цена несовместима с валютой, НДС или единицами шаблона')
            reference = previous_quarantine.reference_price if previous_quarantine else old.price
            new_price = Decimal(row['purchase_price'])
            changed = ((reference == 0 and new_price != 0) or
                       (reference and abs(new_price - reference) / reference > run.source.price_change_limit))
            if previous_quarantine or changed:
                quarantine_refs[key] = reference
    category_map = dict(SourceCategoryMap.objects.filter(source_id=run.source_id).values_list('normalized', 'category_id'))
    products = Product.objects.in_bulk(set(mappings.values()))
    category_changes = {}
    for row in updates:
        product = products[mappings[row['sku']]]
        category_id = category_map.get(row.get('source_category', '').strip().casefold())
        if product.category_id is None and category_id:
            if product.pk in category_changes and category_changes[product.pk] != category_id:
                raise ValueError('Конфликт категорий для одной карточки')
            category_changes[product.pk] = category_id
    for product_id, category_id in category_changes.items():
        products[product_id].category_id = category_id
    if category_changes:
        Product.objects.bulk_update([products[pk] for pk in category_changes], ['category'], batch_size=500)
    # A full replacement deactivates disappeared rows only within the transaction.
    if not run.is_delta:
        PriceQuarantine.objects.filter(offer__source_id=run.source_id, pending=True).update(present=False)
    elif deletes:
        PriceQuarantine.objects.filter(offer__source_id=run.source_id, offer__source_code__in=deletes, pending=True).update(present=False)
    if run.is_delta:
        for start in range(0, len(deletes), 500):
            Offer.objects.filter(source_id=run.source_id, source_code__in=deletes[start:start + 500]).update(available=False)
    else:
        Offer.objects.filter(source_id=run.source_id).update(available=False)
    pending = [Offer(source_id=run.source_id, source_code=row['sku'], variant=row.get('variant', ''), product_id=mappings[row['sku']],
                    price=Decimal(row['purchase_price']),
                    quantity=None if row['stock'] is None else Decimal(row['stock']),
                    currency=row.get('currency', 'BYN'), vat_included=row.get('vat_included', False),
                    stock_status=row.get('stock_status', 'unknown' if row['stock'] is None else 'quantity'),
                    on_order=row.get('on_order', False),
                    vat_rate=row.get('vat_rate'), pack_size=Decimal(row.get('pack_size', '1')),
                    units_per_price=Decimal(row.get('units_per_price', '1')), rrp=row.get('rrp'),
                    expected_date=row.get('expected_date'), available=(row['sku'], row.get('variant', '')) not in quarantine_refs) for row in updates]
    Offer.objects.bulk_create(pending, batch_size=500, update_conflicts=True,
                              unique_fields=['source', 'source_code', 'variant'],
                              update_fields=['product', 'price', 'quantity', 'currency', 'vat_included',
                                             'vat_rate', 'stock_status', 'on_order', 'pack_size', 'units_per_price', 'rrp',
                                             'expected_date', 'available', 'updated_at'])
    if quarantine_refs:
        offers = {}
        source_codes = list({key[0] for key in quarantine_refs})
        for start in range(0, len(source_codes), 500):
            offers.update({(offer.source_code, offer.variant): offer for offer in
                Offer.objects.filter(source_id=run.source_id, source_code__in=source_codes[start:start + 500])})
        PriceQuarantine.objects.bulk_create([
            PriceQuarantine(offer=offers[key], run=run, reference_price=reference, pending=True, present=True)
            for key, reference in quarantine_refs.items()
        ], batch_size=500, update_conflicts=True, unique_fields=['offer'],
           update_fields=['run', 'reference_price', 'pending', 'present', 'updated_at'])
    run.status = 'applied'
    run.applied_at = timezone.now()
    run.save(update_fields=['status', 'applied_at'])
    Source.objects.filter(pk=run.source_id).update(last_successful_url_check=None)
    queue_profile_updates(run.source_id)
    AuditEvent.objects.create(actor=actor, event='import.applied', reference=str(run.pk),
                              details={'source_id': run.source_id, 'rows': len(rows), 'delta': run.is_delta,
                                       'threshold_override': override_thresholds, 'excluded_rows': sorted(excluded),
                                       'quarantined': len(quarantine_refs)})
