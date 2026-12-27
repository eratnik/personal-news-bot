"""Isolated 50k-row smoke benchmark. Never touches the production database."""
import os
import sys
import tempfile
import time
import subprocess
import urllib.error
import urllib.request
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
    if os.environ.get('B2B_BENCH_FULL_CATALOG') == '1':
        profile.allowed_products.clear()
        publish_profile(profile.pk)
    auto_create = os.environ.get('B2B_BENCH_AUTO_CREATE') == '1'
    source = Source.objects.create(name='Large', supplier='Large', trusted_auto_create=auto_create)
    unlinked = os.environ.get('B2B_BENCH_UNLINKED') == '1' or auto_create
    template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
                  columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3, **({'article': 4, 'gtin': 5} if unlinked else {})},
                  default_manufacturer='A' if unlinked else '')
    n = 50000
    if not auto_create:
        Product.objects.bulk_create([Product(code=f'P{i:05}', manufacturer='A', article=f'P{i:05}',
                                    manufacturer_norm='a', article_norm=f'p{i:05}', name='Product',
                                    gtin=f'{i:013}' if unlinked else '') for i in range(n)], batch_size=500)
    if unlinked:
        content = ('sku;name;price;stock;article;gtin\n' +
                   ''.join(f'S{i:05};Product;100;5;P{i:05};{i:013}\n' for i in range(n))).encode()
    else:
        products = Product.objects.filter(code__startswith='P').values_list('code', 'id').iterator()
        SourceMatch.objects.bulk_create([SourceMatch(source=source, source_code=code, product_id=pk) for code, pk in products], batch_size=500)
        content = ('sku;name;price;stock\n' + ''.join(f'P{i:05};Product;100;5\n' for i in range(n))).encode()
    run, _ = stage_configured(source, template, content)
    if run.errors:
        raise RuntimeError('Ошибка проверки тестового набора')
    client = Client()
    client.force_login(user)
    server = None
    if os.environ.get('B2B_BENCH_HTTP') == '1':
        server = subprocess.Popen([sys.executable, '-m', 'gunicorn', '--bind', '127.0.0.1:18080',
                                   '--workers', '1', '--threads', '4', 'portal.wsgi:application'],
                                  cwd=project, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def request_catalog():
        if server is None:
            return client.get(f'/buyer/{org.pk}/').status_code
        cookie = client.cookies['sessionid'].value
        req = urllib.request.Request(f'http://127.0.0.1:18080/buyer/{org.pk}/',
                                     headers={'Cookie': f'sessionid={cookie}'})
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status
    if server:
        for attempt in range(100):
            if server.poll() is not None:
                raise RuntimeError('Тестовый веб-процесс завершился до запуска')
            try:
                if request_catalog() == 200:
                    break
            except (OSError, urllib.error.URLError):
                time.sleep(.1)
        else:
            server.terminate()
            raise RuntimeError('Тестовый веб-процесс не запустился')
    started = time.monotonic()
    def load():
        close_old_connections()
        try:
            apply_snapshot(run.pk)
        finally:
            close_old_connections()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(load)
            responses = []
            while not future.done():
                tick = time.monotonic()
                responses.append((request_catalog(), time.monotonic() - tick))
                time.sleep(.2)
            future.result()
    finally:
        if server:
            server.terminate()
            server.wait(timeout=15)
    print('rows_imported:', n, 'previous_active_rows:', existing + 1,
          'import_seconds:', round(time.monotonic() - started, 2), 'requests:', len(responses),
          'statuses:', sorted(set(status for status, _ in responses)),
          'slowest_request_seconds:', round(max((duration for _, duration in responses), default=0), 3),
          'http_process:', bool(server), 'full_catalog:', os.environ.get('B2B_BENCH_FULL_CATALOG') == '1',
          'unlinked:', unlinked, 'auto_create:', auto_create)
    if Offer.objects.filter(source=source, available=True).count() != n or not responses or any(status != 200 for status, _ in responses):
        raise RuntimeError('Нагрузочная проверка не пройдена')
    if unlinked:
        product = Offer.objects.get(source=source, source_code='S00003').product
        if product.article != 'P00003' or (not auto_create and product.code != 'P00003'):
            raise RuntimeError('Сопоставление тестовой позиции не совпало')
        if auto_create and (not product.code.startswith('AUTO-') or SourceMatch.objects.filter(source=source).count() != n):
            raise RuntimeError('Новые карточки и соответствия созданы не полностью')
    connections.close_all()
