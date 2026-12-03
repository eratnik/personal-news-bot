"""Isolated 50k-row smoke benchmark. Never touches the production database."""
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

project = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project))
with tempfile.TemporaryDirectory(prefix='b2b-benchmark-') as directory:
    db = Path(directory) / 'benchmark.sqlite3'
    os.environ.update(DJANGO_SETTINGS_MODULE='portal.settings', B2B_DB_PATH=str(db), B2B_PRODUCTION='0', B2B_SITE='')
    import django
    django.setup()
    from django.core.management import call_command
    from django.contrib.auth import get_user_model
    from django.test import Client
    from django.db import close_old_connections, connections
    from inventory.models import Organisation, Offer, PriceProfile, Product, Source, SourceMatch, SourceTemplate
    from inventory.import_service import apply_snapshot, stage_configured
    from inventory.sales import publish_profile

    call_command('migrate', verbosity=0, interactive=False)
    user = get_user_model().objects.create_user('buyer', password='safe-test-password-2026')
    profile = PriceProfile.objects.create(name='Test')
    org = Organisation.objects.create(name='Test', profile=profile)
    org.users.add(user)
    other = Source.objects.create(name='Initial', supplier='Initial')
    item = Product.objects.create(code='initial', manufacturer='A', article='initial', name='Initial')
    Offer.objects.create(source=other, product=item, source_code='initial', price=100, quantity=5)
    profile.allowed_products.add(item)
    publish_profile(profile.pk)
    existing = int(os.environ.get('B2B_BENCH_EXISTING', '150000'))
    for offset in range(0, existing, 1000):
        stop = min(offset + 1000, existing)
        Product.objects.bulk_create([Product(code=f'E{i:06}', manufacturer='A', article=f'E{i:06}',
                                    manufacturer_norm='a', article_norm=f'e{i:06}', name='Existing')
                                     for i in range(offset, stop)], batch_size=500)
        current = Product.objects.filter(code__in=[f'E{i:06}' for i in range(offset, stop)]).values_list('code', 'id')
        Offer.objects.bulk_create([Offer(source=other, product_id=pk, source_code=code, price=100, quantity=5)
                                   for code, pk in current], batch_size=500)
    source = Source.objects.create(name='Large', supplier='Large')
    template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
                  columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
    n = 50000
    Product.objects.bulk_create([Product(code=f'P{i:05}', manufacturer='A', article=f'P{i:05}',
                                manufacturer_norm='a', article_norm=f'p{i:05}', name='Product') for i in range(n)], batch_size=500)
    products = Product.objects.filter(code__startswith='P').values_list('code', 'id').iterator()
    SourceMatch.objects.bulk_create([SourceMatch(source=source, source_code=code, product_id=pk) for code, pk in products], batch_size=500)
    content = ('sku;name;price;stock\n' + ''.join(f'P{i:05};Product;100;5\n' for i in range(n))).encode()
    run, _ = stage_configured(source, template, content)
    if run.errors:
        raise RuntimeError('Ошибка проверки тестового набора')
    client = Client()
    client.force_login(user)
    started = time.monotonic()
    def load():
        close_old_connections()
        try:
            apply_snapshot(run.pk)
        finally:
            close_old_connections()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(load)
        responses = []
        while not future.done():
            tick = time.monotonic()
            response = client.get(f'/buyer/{org.pk}/')
            responses.append((response.status_code, time.monotonic() - tick))
            time.sleep(.2)
        future.result()
    print('rows_imported:', n, 'previous_active_rows:', existing + 1,
          'import_seconds:', round(time.monotonic() - started, 2), 'requests:', len(responses),
          'statuses:', sorted(set(status for status, _ in responses)),
          'slowest_request_seconds:', round(max((duration for _, duration in responses), default=0), 3))
    if Offer.objects.filter(source=source, available=True).count() != n or not responses or any(status != 200 for status, _ in responses):
        raise RuntimeError('Нагрузочная проверка не пройдена')
    connections.close_all()
