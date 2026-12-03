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
