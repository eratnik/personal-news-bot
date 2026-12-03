"""Offline-only restore of a backup created by backup_portal."""
import os
import json
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Восстанавливает резервную копию при полностью остановленном приложении.'

    def add_arguments(self, parser):
        parser.add_argument('filename')

    def handle(self, *args, **options):
        if os.environ.get('B2B_OFFLINE_RESTORE') != '1':
            raise CommandError('Остановите сервер и обработчик; установите B2B_OFFLINE_RESTORE=1')
        data = Path(os.environ.get('B2B_DATA_DIR', '/data'))
        try:
            import fcntl
        except ImportError:
            fcntl = None
        inherited = os.environ.get('B2B_RESTORE_LOCK_FD')
        lock = None
        if inherited is not None and fcntl is not None:
            try:
                lock_fd = int(inherited)
                inherited_stat, path_stat = os.fstat(lock_fd), (data / 'app.lock').stat()
                if (inherited_stat.st_dev, inherited_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
                    raise ValueError
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (OSError, ValueError):
                raise CommandError('Не удалось проверить блокировку приложения')
        else:
            lock = (data / 'app.lock').open('a')
        if fcntl is not None and lock is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                raise CommandError('Приложение ещё запущено')
        name = options['filename']
        if Path(name).name != name or not name.endswith('.zip'):
            raise CommandError('Укажите имя файла из каталога backups')
        archive_path = data / 'backups' / name
        db = Path(settings.DATABASES['default']['NAME'])
        if db.resolve().parent != data.resolve():
            raise CommandError('База должна находиться в каталоге данных')
        with zipfile.ZipFile(archive_path) as archive:
            names = archive.namelist()
            if 'portal.sqlite3' not in names or any(x not in ('portal.sqlite3', 'django-secret', 'options.json') for x in names):
                raise CommandError('Некорректный архив')
            if len(names) != len(set(names)) or sum(item.file_size for item in archive.infolist()) > 10 * 1024**3:
                raise CommandError('Некорректный размер или содержимое архива')
            for name in ('django-secret', 'options.json'):
                if name in names and archive.getinfo(name).file_size > 1024 * 1024:
                    raise CommandError('Слишком большой файл конфигурации')
            if 'options.json' in names:
                try:
                    if not isinstance(json.loads(archive.read('options.json')), dict):
                        raise ValueError
                except (ValueError, UnicodeError) as exc:
                    raise CommandError('Некорректная конфигурация в архиве') from exc
            with tempfile.TemporaryDirectory(dir=data) as tmp:
                snapshot = Path(tmp) / 'portal.sqlite3'
                with archive.open('portal.sqlite3') as src, snapshot.open('wb') as dst:
                    import shutil
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
                with closing(sqlite3.connect(snapshot)) as source:
                    if source.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                        raise CommandError('Проверка базы не пройдена')
                    with closing(sqlite3.connect(db)) as dest:
                        source.backup(dest)
                for optional in ('django-secret', 'options.json'):
                    if optional in names:
                        path = data / optional
                        path.write_bytes(archive.read(optional))
                        os.chmod(path, 0o600)
        self.stdout.write('Резервная копия восстановлена; затем запустите приложение.')
