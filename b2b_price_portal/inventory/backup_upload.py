"""Stage a database-only backup for later, explicitly requested offline restore."""
import os
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from django.db.migrations.loader import MigrationLoader
from django.utils import timezone

MAX_ARCHIVE_BYTES = 1024 ** 3
MAX_DATABASE_BYTES = 10 * 1024 ** 3
REQUIRED_TABLES = {'django_migrations', 'auth_user', 'inventory_source', 'inventory_product',
                   'inventory_offer', 'inventory_sourcematch', 'inventory_priceprofile', 'inventory_publication',
                   'inventory_publicationline', 'inventory_importrun', 'inventory_mailbox', 'inventory_mailfilter',
                   'inventory_mailrecipient', 'inventory_delivery'}


def stage_database_archive(upload, data_dir):
    """Validate and save a ZIP containing only portal.sqlite3; never restore it here."""
    data = Path(data_dir)
    backups = data / 'backups'
    if not data.is_dir() or backups.is_symlink():
        raise ValueError('Каталог резервных копий недоступен')
    backups.mkdir(mode=0o700, exist_ok=True)
    if not 0 < upload.size <= MAX_ARCHIVE_BYTES:
        raise ValueError('Размер архива должен быть не более 1 ГиБ')
    if shutil.disk_usage(backups).free < upload.size + 64 * 1024 ** 2:
        raise ValueError('Недостаточно свободного места для проверки архива')
    with tempfile.TemporaryDirectory(prefix='.backup-check-', dir=backups) as tmp:
        tmp = Path(tmp)
        incoming, snapshot = tmp / 'incoming.zip', tmp / 'portal.sqlite3'
        size = 0
        with incoming.open('xb') as dest:
            for chunk in upload.chunks():
                size += len(chunk)
                if size > MAX_ARCHIVE_BYTES:
                    raise ValueError('Размер архива должен быть не более 1 ГиБ')
                dest.write(chunk)
        if size != upload.size:
            raise ValueError('Размер полученного архива не совпадает с заявленным')
        try:
            with zipfile.ZipFile(incoming) as archive:
                entries = archive.infolist()
                if len(entries) != 1 or entries[0].filename != 'portal.sqlite3':
                    raise ValueError('ZIP должен содержать только файл portal.sqlite3')
                info = entries[0]
                if info.flag_bits & 1 or not 0 < info.file_size <= MAX_DATABASE_BYTES:
                    raise ValueError('Архив зашифрован или размер базы превышает 10 ГиБ')
                if shutil.disk_usage(backups).free < info.file_size + 64 * 1024 ** 2:
                    raise ValueError('Недостаточно свободного места для проверки базы')
                with archive.open(info) as source, snapshot.open('xb') as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
            with closing(sqlite3.connect(snapshot.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
                db.execute('PRAGMA query_only=ON')
                db.execute('PRAGMA trusted_schema=OFF')
                if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('Проверка целостности базы не пройдена')
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not REQUIRED_TABLES.issubset(tables):
                    raise ValueError('В архиве отсутствуют таблицы базы B2B-портала')
                loader = MigrationLoader(None)
                installed = {name for (app, name) in loader.disk_migrations if app == 'inventory'}
                migrations = {row[0] for row in db.execute("SELECT name FROM django_migrations WHERE app='inventory'")}
                if not migrations or not migrations.issubset(installed):
                    raise ValueError('Версия базы не поддерживается текущим приложением')
                for migration in migrations:
                    parents = {name for app, name in loader.graph.forwards_plan(('inventory', migration)) if app == 'inventory'}
                    if not parents.issubset(migrations):
                        raise ValueError('История миграций базы неполная')
        except (zipfile.BadZipFile, zipfile.LargeZipFile, sqlite3.Error, EOFError, OSError,
                NotImplementedError, RuntimeError) as exc:
            raise ValueError('Не удалось проверить архив или базу данных') from exc
        name = 'b2b-' + timezone.now().strftime('%Y%m%dT%H%M%S%fZ') + '.zip'
        destination = backups / name
        # Publish only the fully checked file, without replacing an existing backup.
        os.chmod(incoming, 0o600)
        if os.name == 'nt':
            os.rename(incoming, destination)  # Windows refuses to replace an existing target.
        else:
            os.link(incoming, destination)
        return name
