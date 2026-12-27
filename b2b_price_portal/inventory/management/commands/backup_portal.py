"""Create a consistent SQLite snapshot together with app-private configuration."""
import os
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


class Command(BaseCommand):
    help = 'Создаёт резервную копию базы и конфигурации в /data/backups.'

    def handle(self, *args, **options):
        data = Path(os.environ.get('B2B_DATA_DIR', '/data'))
        db = Path(settings.DATABASES['default']['NAME'])
        if not db.is_file() or db.resolve().parent != data.resolve():
            raise CommandError('База должна находиться непосредственно в каталоге данных')
        target_dir = data / 'backups'
        target_dir.mkdir(mode=0o700, exist_ok=True)
        filename = 'b2b-' + timezone.now().strftime('%Y%m%dT%H%M%S%fZ') + '.zip'
        target = target_dir / filename
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with tempfile.TemporaryDirectory(dir=data) as tmp:
                snapshot = Path(tmp) / 'portal.sqlite3'
                with closing(sqlite3.connect(db)) as source, closing(sqlite3.connect(snapshot)) as dest:
                    source.backup(dest)
                with os.fdopen(fd, 'wb') as stream, zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                    archive.write(snapshot, 'portal.sqlite3')
                    for name in ('django-secret', 'options.json'):
                        path = data / name
                        if path.is_file():
                            archive.write(path, name)
        except Exception:
            try: os.close(fd)
            except OSError: pass
            target.unlink(missing_ok=True)
            raise
        self.stdout.write(f'Резервная копия создана: {target.name}')
