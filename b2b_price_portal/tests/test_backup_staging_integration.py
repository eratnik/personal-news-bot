"""Exercise staging, offline restore and migration on disposable synthetic data."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class BackupStagingIntegrationTests(unittest.TestCase):
    def test_stage_restore_and_upgrade_keep_current_settings(self):
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            env = dict(os.environ, DJANGO_SETTINGS_MODULE='portal.settings', B2B_DATA_DIR=str(data),
                       B2B_DB_PATH=str(data / 'portal.sqlite3'))
            env.pop('B2B_PRODUCTION', None)
            prepare = r'''
import io, django, zipfile
django.setup()
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.core.files.uploadedfile import SimpleUploadedFile
from inventory.backup_upload import stage_database_archive
executor=MigrationExecutor(connection)
target=[('inventory','0042_mailbox_import_since_and_mailmessage_metadata')]
executor.migrate(target)
old=executor.loader.project_state(target).apps
source=old.get_model('inventory','Source').objects.create(name='Synthetic',supplier='Synthetic')
product=old.get_model('inventory','Product').objects.create(code='P1',name='Synthetic')
old.get_model('inventory','SourceMatch').objects.create(source=source,source_code='S1',product=product)
old.get_model('inventory','Offer').objects.create(source=source,source_code='S1',product=product,price=100,quantity=3)
connection.close()
payload=io.BytesIO()
with zipfile.ZipFile(payload,'w',compression=zipfile.ZIP_DEFLATED) as z: z.write(r"%s",'portal.sqlite3')
name=stage_database_archive(SimpleUploadedFile('old.zip',payload.getvalue()),r"%s")
print(name)
''' % (data / 'portal.sqlite3', data)
            result = subprocess.run([sys.executable, '-c', prepare], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            name = result.stdout.strip()
            self.assertRegex(name, r'^b2b-\d{8}T\d{12}Z\.zip$')
            (data / 'options.json').write_text('{"sentinel":"current"}', encoding='utf-8')
            (data / 'django-secret').write_text('current-secret', encoding='utf-8')
            restore_env = dict(env, B2B_OFFLINE_RESTORE='1')
            restore = subprocess.run([sys.executable, 'manage.py', 'restore_portal', name], cwd=root,
                                     env=restore_env, capture_output=True, text=True, timeout=120)
            self.assertEqual(restore.returncode, 0, restore.stderr)
            migrate = subprocess.run([sys.executable, 'manage.py', 'migrate', '--noinput'], cwd=root,
                                     env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(migrate.returncode, 0, migrate.stderr)
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(data / 'portal.sqlite3')) as db:
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                for table in ('inventory_source','inventory_product','inventory_offer','inventory_sourcematch'):
                    self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 1)
            self.assertEqual((data / 'options.json').read_text(encoding='utf-8'), '{"sentinel":"current"}')
            self.assertEqual((data / 'django-secret').read_text(encoding='utf-8'), 'current-secret')
