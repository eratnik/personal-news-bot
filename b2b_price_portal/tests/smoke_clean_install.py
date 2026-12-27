"""Exercise a clean, isolated production-settings database; never touches /data."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CHECK = r'''
import django
django.setup()
from decimal import Decimal
from django.contrib.auth import get_user_model
from django.test import Client, override_settings
from django.urls import reverse
from inventory.models import CustomerOrder, Organisation
from inventory.sales import publish_profile

org = Organisation.objects.get(name='DEMO — покупатель А')
publication = publish_profile(org.profile_id)
line = publication.lines.get()
assert line.purchase_base == Decimal('95.0000')
user = get_user_model().objects.create_user('smoke-buyer', password='synthetic-only-password')
org.users.add(user)
buyer = Client(HTTP_HOST='portal.example.test', secure=True)
assert buyer.login(username='smoke-buyer', password='synthetic-only-password')
with override_settings(ROOT_URLCONF='portal.public_urls'):
    assert buyer.get(reverse('buyer_catalog', args=[org.pk]), secure=True).status_code == 200
    assert buyer.get(reverse('buyer_download', args=[org.pk]), secure=True).status_code == 200
    assert buyer.get('/admin/', secure=True).status_code == 404
    assert buyer.post(reverse('buyer_add', args=[org.pk, line.pk]), {'quantity': '1'}, secure=True).status_code == 302
    response = buyer.post(reverse('buyer_cart', args=[org.pk]),
                          {'address': 'Тестовый адрес', 'contact': 'Тестовый контакт'}, secure=True)
    assert response.status_code == 302
    order = CustomerOrder.objects.get(organisation=org)
    assert order.address == 'Тестовый адрес' and order.lines.count() == 1
staff = Client(HTTP_HOST='ha.example.test', secure=True)
assert staff.login(username='smoke-admin', password='synthetic-only-password')
assert staff.get('/', secure=True).status_code == 200
'''


def main():
    with tempfile.TemporaryDirectory(prefix='b2b-clean-smoke-') as directory:
        env = dict(os.environ, PYTHONUTF8='1', DJANGO_SETTINGS_MODULE='portal.settings', B2B_PRODUCTION='1',
                   B2B_SECRET_KEY='synthetic-isolated-key', B2B_DB_PATH=str(Path(directory) / 'portal.sqlite3'),
                   B2B_DATA_DIR=directory, B2B_PUBLIC_URL='https://portal.example.test',
                   B2B_HA_URL='https://ha.example.test', B2B_BOOTSTRAP_USER='smoke-admin',
                   B2B_BOOTSTRAP_PASSWORD='synthetic-only-password')
        env.pop('B2B_SITE', None)
        for args in (('manage.py', 'migrate', '--noinput'), ('manage.py', 'bootstrap_admin'),
                     ('manage.py', 'seed_demo'), ('-c', CHECK)):
            result = subprocess.run([sys.executable, *args], cwd=ROOT, env=env, capture_output=True, text=True, encoding='utf-8', errors='replace')
            if result.returncode:
                raise RuntimeError(f'Clean-install step {args[1] if args[0] == "manage.py" else "check"} failed:\n{result.stderr}')
    print('Clean database: migrations, bootstrap, demo, publication, buyer XLSX and order passed.')


if __name__ == '__main__':
    main()
