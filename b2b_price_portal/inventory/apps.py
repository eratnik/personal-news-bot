from django.apps import AppConfig


class InventoryConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'inventory'
    verbose_name = 'Каталог и прайсы'

    def ready(self):
        from django.db.backends.signals import connection_created
        connection_created.connect(enable_sqlite_wal, dispatch_uid='b2b.sqlite.wal')


def enable_sqlite_wal(sender, connection, **kwargs):
    if connection.vendor == 'sqlite' and connection.settings_dict['NAME'] != ':memory:':
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA journal_mode=WAL')
            cursor.execute('PRAGMA synchronous=NORMAL')
