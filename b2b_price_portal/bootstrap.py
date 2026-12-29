"""Home Assistant app startup; configuration and durable data reside in /data."""
import ipaddress
import json
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

DATA = Path('/data')
ROOT = Path('/app')


def environment(options):
    env = os.environ.copy()
    env['B2B_PRODUCTION'] = '1'
    env['B2B_DB_PATH'] = str(DATA / 'portal.sqlite3')
    env['B2B_PRIMARY_ADMIN_USERNAME'] = options.get('admin_username', '')
    for key in ('public_url', 'ha_url'):
        value = options.get(key, '')
        parsed = urlsplit(value)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
            raise ValueError(f'Настройте корректный HTTPS-адрес {key}')
        env['B2B_' + key.upper()] = value.rstrip('/')
    for key in ('smtp_host', 'smtp_port', 'smtp_password', 'smtp_from'):
        env['B2B_' + key.upper()] = str(options.get(key, ''))
    env['B2B_SMTP_USER'] = options.get('smtp_username', '')
    env['B2B_SMTP_SECURITY'] = options.get('smtp_security', 'starttls')
    env['B2B_IMAP_PASSWORD'] = options.get('imap_password', '')
    for entry in options.get('imap_secrets', []):
        name = entry.get('name', '')
        if not re.fullmatch(r'[A-Z0-9_]{1,32}', name):
            raise ValueError('Имя секрета IMAP должно содержать A–Z, цифры и подчёркивание')
        env['B2B_IMAP_' + name] = entry.get('password', '')
    secret = DATA / 'django-secret'
    if not secret.exists():
        fd = os.open(secret, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(secrets.token_urlsafe(64))
    env['B2B_SECRET_KEY'] = secret.read_text().strip()
    return env


def nginx_config(proxy_network, trusted_proxy_https_only=False, staff_web_enabled=False, public_url='https://localhost'):
    network = str(ipaddress.ip_network(proxy_network, strict=False))
    public = urlsplit(public_url)
    if public.scheme != 'https' or not public.hostname or public.username or public.password or public.path not in ('', '/') or public.query or public.fragment:
        raise ValueError('Некорректный публичный адрес')
    public_host = public.netloc
    if not re.fullmatch(r'[A-Za-z0-9.\-]+(?::[0-9]{1,5})?', public_host):
        raise ValueError('Некорректное имя публичного хоста')
    if not isinstance(trusted_proxy_https_only, bool) or not isinstance(staff_web_enabled, bool):
        raise ValueError('Некорректный режим доверенного прокси')
    missing_protocol = 'yes' if trusted_proxy_https_only else 'no'
    staff_locations = '''
  location = /login/ { limit_req zone=logins burst=5 nodelay; proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https; proxy_set_header X-Ingress-Path ""; proxy_pass http://127.0.0.1:8000; }
  location /static/ { alias /app/staticfiles/; }
  location / { proxy_set_header Host $http_host; proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Ingress-Path ""; proxy_pass http://127.0.0.1:8000; }
''' if staff_web_enabled else '''
  location = / { return 302 /buyer/; }
  location / { return 404; }
'''
    buyer_locations = '''
  location = /buyer/login/ { limit_req zone=logins burst=5 nodelay; proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https; proxy_set_header X-Ingress-Path ""; proxy_pass http://127.0.0.1:8001; }
  location = /buyer/register/ { limit_req zone=logins burst=5 nodelay; proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https; proxy_set_header X-Ingress-Path ""; proxy_pass http://127.0.0.1:8001; }
  location /buyer/ { proxy_set_header Host $http_host; proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Ingress-Path ""; proxy_pass http://127.0.0.1:8001; }
  location /price/ { proxy_set_header Host $http_host; proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Ingress-Path ""; proxy_pass http://127.0.0.1:8001; }
'''
    return '''
worker_processes 1;
error_log /dev/null crit;
pid /run/nginx.pid;
events { worker_connections 512; }
http {
 include /etc/nginx/mime.types;
 default_type application/octet-stream;
 access_log off;
 map $http_x_forwarded_proto $forwarded_https { default no; https yes; }
 map $http_x_forwarded_proto $trusted_protocol { default no; https yes; "" MISSING_PROTOCOL; }
 map $status $log_denied { default 0; 403 1; }
 log_format proxy_denied 'b2b_proxy_denied peer=$remote_addr forwarded_https=$forwarded_https';
 limit_req_zone $binary_remote_addr zone=logins:10m rate=10r/m;
 client_max_body_size 17m;
 server {
  listen 8099;
  allow 172.30.32.2; deny all;
  location /static/ { alias /app/staticfiles/; }
  location = /backup/upload/ { client_max_body_size 1025m; proxy_set_header Host localhost;
    proxy_set_header X-Forwarded-Proto https; proxy_set_header X-Ingress-Path $http_x_ingress_path;
    proxy_pass http://127.0.0.1:8000; }
  location / { proxy_set_header Host localhost; proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Ingress-Path $http_x_ingress_path; proxy_pass http://127.0.0.1:8000; }
 }
 server {
  listen 8098;
  absolute_redirect off;
  access_log /dev/stdout proxy_denied if=$log_denied;
  allow NETWORK; deny all;
  if ($trusted_protocol != yes) { return 403; }
  location = /backup/upload/ { return 404; }
  STAFF_LOCATIONS
  BUYER_LOCATIONS
 }
}
'''.replace('NETWORK', network).replace('MISSING_PROTOCOL', missing_protocol).replace('STAFF_LOCATIONS', staff_locations.replace('$http_host', public_host)).replace('BUYER_LOCATIONS', buyer_locations.replace('$http_host', public_host))


def migrate(env):
    db = DATA / 'portal.sqlite3'
    backup = DATA / 'before-migration.sqlite3'
    had_db = db.exists()
    if had_db:
        with closing(sqlite3.connect(db)) as source, closing(sqlite3.connect(backup)) as target:
            source.backup(target)
    result = subprocess.run([sys.executable, 'manage.py', 'migrate', '--noinput'], cwd=ROOT, env=env)
    if result.returncode:
        if had_db:
            with closing(sqlite3.connect(backup)) as source, closing(sqlite3.connect(db)) as target:
                source.backup(target)
        raise RuntimeError('Миграция не выполнена; база возвращена из резервной копии')


def main():
    import fcntl
    DATA.mkdir(parents=True, exist_ok=True)
    app_lock = (DATA / 'app.lock').open('w')
    try:
        fcntl.flock(app_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError('Приложение уже запущено')
    options = json.loads((DATA / 'options.json').read_text())
    env = environment(options)
    restore_name = options.get('restore_backup_filename', '').strip()
    marker = DATA / 'last-restored-backup'
    if not restore_name:
        marker.unlink(missing_ok=True)
    elif not marker.exists() or marker.read_text() != restore_name:
        restore_env = dict(env, B2B_OFFLINE_RESTORE='1', B2B_RESTORE_LOCK_FD=str(app_lock.fileno()))
        subprocess.run([sys.executable, 'manage.py', 'restore_portal', restore_name], cwd=ROOT,
                       env=restore_env, pass_fds=(app_lock.fileno(),), check=True)
        marker.write_text(restore_name)
        os.chmod(marker, 0o600)
        env = environment(options)
    config = nginx_config(options.get('trusted_proxy_cidr', '127.0.0.1/32'),
                          options.get('trusted_proxy_https_only', False),
                          options.get('staff_web_enabled', False), options.get('public_url', ''))
    Path('/tmp/b2b-nginx.conf').write_text(config)
    migrate(env)
    username, password = options.get('admin_username', ''), options.get('admin_password', '')
    if username and password:
        env['B2B_BOOTSTRAP_USER'], env['B2B_BOOTSTRAP_PASSWORD'] = username, password
        subprocess.run([sys.executable, 'manage.py', 'bootstrap_admin'], cwd=ROOT, env=env, check=True)
        env.pop('B2B_BOOTSTRAP_PASSWORD', None)
    subprocess.run([sys.executable, 'manage.py', 'collectstatic', '--noinput'], cwd=ROOT, env=env, check=True)
    processes = []
    try:
        for site, app, port in [('staff', 'portal.ingress_wsgi:application', '8000'),
                                ('public', 'portal.ingress_wsgi:application', '8001')]:
            child_env = dict(env, B2B_SITE=site)
            processes.append(subprocess.Popen(['gunicorn', '--bind', '127.0.0.1:' + port, '--workers', '1',
                                               '--threads', '4', '--timeout', '120', app], cwd=ROOT, env=child_env))
        processes.append(subprocess.Popen([sys.executable, 'manage.py', 'b2b_worker'], cwd=ROOT, env=env))
        processes.append(subprocess.Popen(['nginx', '-c', '/tmp/b2b-nginx.conf', '-g', 'daemon off;']))
        while all(child.poll() is None for child in processes):
            time.sleep(2)
        raise RuntimeError('Один из процессов приложения остановился')
    finally:
        for child in processes:
            if child.poll() is None:
                child.terminate()
        for child in processes:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == '__main__':
    signal.signal(signal.SIGCHLD, lambda *_: None)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    main()
