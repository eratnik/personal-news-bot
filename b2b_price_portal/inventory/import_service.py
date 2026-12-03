"""Staging and atomic application of the explicitly configured own XLS format."""
from collections import Counter
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from django.db import transaction
from django.utils import timezone
from price_import import parse_xls
from .models import ImportRun, Offer, Source, SourceMatch

MAX_BYTES = 10 * 1024 * 1024
TEMPLATE_VERSION = 1


def stage_xls(source, content):
    if not content or len(content) > MAX_BYTES:
        raise ValueError('Размер файла должен быть от 1 байта до 10 МиБ')
    digest = sha256(content).hexdigest()
    previous = ImportRun.objects.filter(source=source, content_hash=digest,
                                        template_version=TEMPLATE_VERSION).first()
    if previous:
        return previous, False
    try:
        with NamedTemporaryFile(suffix='.xls', delete=False) as temp:
            temp.write(content)
            name = temp.name
        try:
            rows, errors, _ = parse_xls(Path(name))
        finally:
            Path(name).unlink(missing_ok=True)
    except Exception:
        rows, errors = [], [{'error': 'Не удалось прочитать файл как XLS'}]
    counts = Counter(row['sku'] for row in rows)
    for row in rows:
        if counts[row['sku']] > 1:
            errors.append({'row': row['source_row'], 'error': 'Повторяющийся код источника'})
        for key in ('purchase_price', 'stock', 'rrp'):
            if row[key] is not None:
                row[key] = str(row[key])
    run, created = ImportRun.objects.get_or_create(
        source=source, content_hash=digest, template_version=TEMPLATE_VERSION,
        defaults={'original': content, 'rows': rows, 'errors': errors,
                  'status': 'error' if errors else 'review'})
    return run, created


@transaction.atomic
def apply_snapshot(run_id):
    # Lock source first to serialize snapshot replacements on supporting databases.
    run = ImportRun.objects.select_related('source').get(pk=run_id)
    Source.objects.select_for_update().get(pk=run.source_id)
    run = ImportRun.objects.select_for_update().get(pk=run_id)
    if run.status != 'review' or run.errors or not run.rows:
        raise ValueError('Загрузка не готова к применению')
    if ImportRun.objects.filter(source_id=run.source_id, status='applied', created_at__gt=run.created_at).exists():
        raise ValueError('Существует более новый применённый снимок')
    mappings = dict(SourceMatch.objects.filter(source_id=run.source_id).values_list('source_code', 'product_id'))
    missing = [row['sku'] for row in run.rows if row['sku'] not in mappings]
    if missing:
        raise ValueError(f'Нет подтверждённых соответствий: {len(missing)}')
    codes = [row['sku'] for row in run.rows]
    if len(codes) != len(set(codes)):
        raise ValueError('Обнаружены повторяющиеся коды')
    existing = {o.source_code: o for o in Offer.objects.filter(source_id=run.source_id, available=True)}
    if existing and abs(len(run.rows) - len(existing)) / len(existing) > 0.30:
        raise ValueError('Число строк изменилось более чем на 30%; требуется разбор')
    for row in run.rows:
        old = existing.get(row['sku'])
        if old is not None:
            if old.currency != 'BYN' or old.vat_included:
                raise ValueError('Предыдущая цена несовместима с шаблоном')
            new_price = Decimal(row['purchase_price'])
            if (old.price == 0 and new_price != 0) or (old.price and abs(new_price - old.price) / old.price > Decimal('0.50')):
                raise ValueError('Цена изменилась более чем на 50%; требуется разбор')
    # A full replacement deactivates disappeared rows only within the transaction.
    Offer.objects.filter(source_id=run.source_id).update(available=False)
    for row in run.rows:
        Offer.objects.update_or_create(source_id=run.source_id, source_code=row['sku'], defaults={
            'product_id': mappings[row['sku']], 'price': Decimal(row['purchase_price']),
            'quantity': None if row['stock'] is None else Decimal(row['stock']),
            'currency': 'BYN', 'vat_included': False, 'available': True})
    run.status = 'applied'
    run.applied_at = timezone.now()
    run.save(update_fields=['status', 'applied_at'])
