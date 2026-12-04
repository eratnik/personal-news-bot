"""Upgrade a disposable 0040 database with existing catalogue links."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ManufacturerMigrationTests(unittest.TestCase):
    def test_existing_catalogue_survives_upgrade_and_blank_brands_are_allowed(self):
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, DJANGO_SETTINGS_MODULE='portal.settings',
                       B2B_DB_PATH=str(Path(directory) / 'upgrade.sqlite3'))
            env.pop('B2B_PRODUCTION', None)
            code = '''
import django
django.setup()
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
executor = MigrationExecutor(connection)
target = [('inventory', '0040_alter_priceprofile_minimum_margin_and_more')]
executor.migrate(target)
old = executor.loader.project_state(target).apps
Source = old.get_model('inventory', 'Source')
Product = old.get_model('inventory', 'Product')
SourceMatch = old.get_model('inventory', 'SourceMatch')
source = Source.objects.create(name='Existing', supplier='Existing')
product = Product.objects.create(code='P1', name='Existing', manufacturer='BRAND', article='ARTICLE')
SourceMatch.objects.create(source=source, source_code='S1', product=product)
executor = MigrationExecutor(connection)
executor.migrate(executor.loader.graph.leaf_nodes())
from inventory.models import Product, Source, SourceMatch
assert Source.objects.get(pk=source.pk).auto_create_without_manufacturer is False
assert SourceMatch.objects.get(source_id=source.pk, source_code='S1').product.code == 'P1'
Product.objects.create(code='P2', name='Unknown 1', manufacturer='', article='')
Product.objects.create(code='P3', name='Unknown 2', manufacturer='', article='')
assert Product.objects.count() == 3
'''
            result = subprocess.run([sys.executable, '-c', code], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stderr)
