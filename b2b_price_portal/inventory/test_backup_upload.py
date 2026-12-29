import io
import os
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from .backup_upload import REQUIRED_TABLES, stage_database_archive
from .models import AuditEvent


def archive_with_database(directory, *, migration='0001_initial', extras=()):
    db_path = Path(directory) / 'sample.sqlite3'
    with closing(sqlite3.connect(db_path)) as db, db:
        for table in sorted(REQUIRED_TABLES - {'django_migrations'}):
            db.execute(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY)')
        db.execute('CREATE TABLE django_migrations (id INTEGER PRIMARY KEY, app TEXT, name TEXT)')
        db.execute('INSERT INTO django_migrations (app,name) VALUES (?,?)', ('inventory', migration))
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        z.write(db_path, 'portal.sqlite3')
        for name in extras:
            z.writestr(name, 'not a database')
    return data.getvalue()


class BackupStagingTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.user = get_user_model().objects.create_superuser('backup-admin', password='synthetic-password')
        self.client.force_login(self.user)

    def upload(self, content):
        return SimpleUploadedFile('backup.zip', content, content_type='application/zip')

    def test_ingress_superuser_stages_valid_database_without_restoring(self):
        content = archive_with_database(self.tmp.name)
        with patch.dict(os.environ, {'B2B_DATA_DIR': self.tmp.name}):
            response = self.client.post(reverse('staff_backup_upload'), {'backup': self.upload(content)},
                                        **{'b2b.trusted_ingress': True})
        self.assertEqual(response.status_code, 302)
        backups = list((Path(self.tmp.name) / 'backups').glob('b2b-*.zip'))
        self.assertEqual(len(backups), 1, [str(message) for message in response.wsgi_request._messages])
        with zipfile.ZipFile(backups[0]) as z:
            self.assertEqual(z.namelist(), ['portal.sqlite3'])
            self.assertIsNone(z.testzip())
        self.assertTrue(AuditEvent.objects.filter(event='backup.database_staged', actor=self.user).exists())
        self.assertFalse((Path(self.tmp.name) / 'portal.sqlite3').exists())

    def test_rejects_bad_archive_extra_files_and_future_migration_without_artifacts(self):
        invalid = [b'not a zip', archive_with_database(self.tmp.name, extras=('options.json',))]
        (Path(self.tmp.name) / 'sample.sqlite3').unlink()
        invalid.append(archive_with_database(self.tmp.name, migration='9999_future'))
        for content in invalid:
            with self.subTest(length=len(content)), self.assertRaises(ValueError):
                stage_database_archive(self.upload(content), self.tmp.name)
        self.assertFalse(list((Path(self.tmp.name) / 'backups').iterdir()))

    def test_rejects_archive_or_database_exceeding_limits(self):
        content = archive_with_database(self.tmp.name)
        with patch('inventory.backup_upload.MAX_ARCHIVE_BYTES', 16):
            with self.assertRaises(ValueError):
                stage_database_archive(self.upload(content), self.tmp.name)
        with patch('inventory.backup_upload.MAX_DATABASE_BYTES', 16):
            with self.assertRaises(ValueError):
                stage_database_archive(self.upload(content), self.tmp.name)
        self.assertFalse(list((Path(self.tmp.name) / 'backups').iterdir()))

    def test_public_or_non_superuser_cannot_stage(self):
        content = archive_with_database(self.tmp.name)
        with patch.dict(os.environ, {'B2B_DATA_DIR': self.tmp.name}):
            self.assertEqual(self.client.post(reverse('staff_backup_upload'), {'backup': self.upload(content)}).status_code, 403)
            self.assertEqual(self.client.post(reverse('staff_backup_upload'), {'backup': self.upload(content)},
                HTTP_X_INGRESS_PATH='/api/hassio_ingress/forgedtoken').status_code, 403)
            employee = get_user_model().objects.create_user('employee', password='synthetic-password', is_staff=True)
            self.client.force_login(employee)
            self.assertEqual(self.client.post(reverse('staff_backup_upload'), {'backup': self.upload(content)},
                                              **{'b2b.trusted_ingress': True}).status_code, 403)
        self.assertFalse((Path(self.tmp.name) / 'backups').exists())

    def test_backup_form_shown_only_via_ingress(self):
        with patch.dict(os.environ, {'B2B_DATA_DIR': self.tmp.name}):
            public = self.client.get(reverse('staff_backups'))
            ingress = self.client.get(reverse('staff_backups'), **{'b2b.trusted_ingress': True})
        self.assertNotContains(public, 'Проверить и сохранить')
        self.assertContains(ingress, 'Проверить и сохранить')

    def test_missing_ancestor_migrations_are_rejected(self):
        content = archive_with_database(self.tmp.name, migration='0042_mailbox_import_since_and_mailmessage_metadata')
        with self.assertRaisesMessage(ValueError, 'История миграций базы неполная'):
            stage_database_archive(self.upload(content), self.tmp.name)
        self.assertFalse(list((Path(self.tmp.name) / 'backups').iterdir()))

    def test_csrf_required_for_ingress_upload(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        response = client.post(reverse('staff_backup_upload'), {'backup': self.upload(b'no')},
                               **{'b2b.trusted_ingress': True})
        self.assertEqual(response.status_code, 403)
