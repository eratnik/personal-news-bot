import sqlite3
import tempfile
import unittest
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
import bootstrap


class BootstrapTests(unittest.TestCase):
    def test_https_configuration_and_safe_proxy_network(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(bootstrap, 'DATA', Path(directory)):
            options = {'public_url': 'https://portal.example.test', 'ha_url': 'https://ha.example.test'}
            env = bootstrap.environment(options)
            self.assertEqual(env['B2B_PRODUCTION'], '1')
            self.assertTrue((Path(directory) / 'django-secret').exists())
            options['public_url'] = 'http://portal.example.test'
            with self.assertRaises(ValueError):
                bootstrap.environment(options)
        with self.assertRaises(ValueError):
            bootstrap.nginx_config('127.0.0.1; allow all')
        config = bootstrap.nginx_config('172.30.0.0/16')
        self.assertIn('allow 172.30.0.0/16; deny all;', config)
        self.assertIn('location / { return 404; }', config)
        self.assertIn('location / { proxy_set_header Host localhost;', config)
        self.assertIn('location = /backup/upload/ { client_max_body_size 1025m;', config)
        self.assertIn('location = /backup/upload/ { return 404; }', config)
        self.assertIn('https yes; "" no;', config)
        self.assertIn('https yes; "" yes;', bootstrap.nginx_config('192.168.1.1/32', True))
        self.assertIn('proxy_pass http://127.0.0.1:8000;', bootstrap.nginx_config('192.168.1.1/32', True, True))
        shared = bootstrap.nginx_config('192.168.1.1/32', True, True)
        self.assertIn('proxy_pass http://127.0.0.1:8001;', shared)
        shared = bootstrap.nginx_config('192.168.1.1/32', True, True, 'https://portal.example.test')
        self.assertIn('proxy_set_header Host portal.example.test;', shared)
        self.assertNotIn('proxy_set_header Host $http_host;', shared)
        self.assertNotIn('location ^~ /buyer/ { return 404; }', shared)
        with self.assertRaises(ValueError):
            bootstrap.nginx_config('192.168.1.1/32', 'true')

    def test_failed_migration_restores_database(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(bootstrap, 'DATA', Path(directory)):
            db = Path(directory) / 'portal.sqlite3'
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute('CREATE TABLE example (value TEXT)')
                connection.execute("INSERT INTO example VALUES ('before')")
            def failing_migration(*args, **kwargs):
                with closing(sqlite3.connect(db)) as connection, connection:
                    connection.execute("UPDATE example SET value='after'")
                class Result: returncode = 1
                return Result()
            with patch('bootstrap.subprocess.run', side_effect=failing_migration):
                with self.assertRaises(RuntimeError):
                    bootstrap.migrate({})
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(connection.execute('SELECT value FROM example').fetchone()[0], 'before')

    def test_backup_restore_preserves_database_and_secret(self):
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            db = data / 'portal.sqlite3'
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute('CREATE TABLE data (value TEXT, original BLOB)')
                connection.execute('INSERT INTO data VALUES (?, ?)', ('before', b'price-contents'))
            (data / 'django-secret').write_text('original-secret')
            (data / 'options.json').write_text('{}')
            env = dict(os.environ, B2B_DB_PATH=str(db), B2B_DATA_DIR=str(data), B2B_OFFLINE_RESTORE='1')
            subprocess.run([sys.executable, 'manage.py', 'backup_portal'], cwd=root, env=env, check=True, capture_output=True)
            archive = next((data / 'backups').glob('*.zip'))
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute("UPDATE data SET value='changed'")
            (data / 'django-secret').write_text('changed')
            subprocess.run([sys.executable, 'manage.py', 'restore_portal', archive.name], cwd=root, env=env, check=True, capture_output=True)
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(connection.execute('SELECT value, original FROM data').fetchone(), ('before', b'price-contents'))
            self.assertEqual((data / 'django-secret').read_text(), 'original-secret')

    def test_backup_restores_profiles_matches_orders_publications_and_queue(self):
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            db = data / 'portal.sqlite3'
            env = dict(os.environ, B2B_DB_PATH=str(db), B2B_DATA_DIR=str(data), B2B_OFFLINE_RESTORE='1')
            def manage(*args):
                return subprocess.run([sys.executable, 'manage.py', *args], cwd=root, env=env,
                                      check=True, capture_output=True, text=True)
            manage('migrate', '--noinput')
            setup = '''
from decimal import Decimal
from django.utils import timezone
from inventory.models import *
from inventory.sales import publish_profile, place_order
s=Source.objects.create(name="S",supplier="S")
p=Product.objects.create(code="001",manufacturer="A",article="001",name="P")
SourceMatch.objects.create(source=s,source_code="001",product=p)
Offer.objects.create(source=s,product=p,source_code="001",price=100,quantity=2)
profile=PriceProfile.objects.create(name="P")
org=Organisation.objects.create(name="O",profile=profile)
publication=publish_profile(profile.pk)
place_order(org,publication.pk,"key","address","contact","",{publication.lines.get().pk:Decimal("1")})
ImportRun.objects.create(source=s,content_hash="a"*64,original=b"original-file",status="applied")
recipient=MailRecipient.objects.create(organisation=org,email="buyer@example.test",mode="attachment")
Delivery.objects.create(recipient=recipient,publication=publication,scheduled_for=timezone.now())
'''
            manage('shell', '-c', setup)
            manage('backup_portal')
            archive = next((data / 'backups').glob('*.zip'))
            db.unlink()
            manage('restore_portal', archive.name)
            verify = '''
from inventory.models import *
assert PriceProfile.objects.count()==1
assert SourceMatch.objects.count()==1
assert CustomerOrder.objects.count()==1
assert Publication.objects.filter(status="published").count()==1
assert bytes(ImportRun.objects.get().original)==b"original-file"
assert Delivery.objects.filter(status="pending").count()==1
'''
            manage('shell', '-c', verify)
