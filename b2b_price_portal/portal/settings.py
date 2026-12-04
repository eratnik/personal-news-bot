"""Development settings. Production configuration is not yet implemented."""
import os
from pathlib import Path
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = os.environ.get('B2B_SECRET_KEY', 'local-development-only-do-not-deploy')
PRODUCTION = os.environ.get('B2B_PRODUCTION') == '1'
DEBUG = not PRODUCTION
ALLOWED_HOSTS = ['localhost', '127.0.0.1', 'testserver']
if PRODUCTION:
    if SECRET_KEY == 'local-development-only-do-not-deploy':
        raise RuntimeError('Не настроен секрет приложения')
    urls = [os.environ.get('B2B_PUBLIC_URL', ''), os.environ.get('B2B_HA_URL', '')]
    if any(urlsplit(url).scheme != 'https' or not urlsplit(url).hostname for url in urls):
        raise RuntimeError('Настройте HTTPS-адреса портала и Home Assistant')
    ALLOWED_HOSTS += [urlsplit(url).hostname for url in urls]
    CSRF_TRUSTED_ORIGINS = [f'{urlsplit(url).scheme}://{urlsplit(url).netloc}' for url in urls]
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 300
    SESSION_COOKIE_HTTPONLY = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
INSTALLED_APPS = [
    'django.contrib.admin', 'django.contrib.auth', 'django.contrib.contenttypes',
    'django.contrib.sessions', 'django.contrib.messages', 'django.contrib.staticfiles',
    'inventory',
]
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware', 'django.contrib.sessions.middleware.SessionMiddleware',
    'portal.middleware.PrivateResponseHeaders',
    'django.middleware.common.CommonMiddleware', 'portal.middleware.IngressCsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware', 'django.middleware.clickjacking.XFrameOptionsMiddleware',
]
CSRF_USE_SESSIONS = True
ROOT_URLCONF = 'portal.public_urls' if os.environ.get('B2B_SITE') == 'public' else 'portal.urls'
TEMPLATES = [{'BACKEND': 'django.template.backends.django.DjangoTemplates', 'DIRS': [],
              'APP_DIRS': True, 'OPTIONS': {'context_processors': [
                  'django.template.context_processors.request', 'django.contrib.auth.context_processors.auth',
                  'django.contrib.messages.context_processors.messages']}}]
WSGI_APPLICATION = 'portal.wsgi.application'
DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3',
                         'NAME': os.environ.get('B2B_DB_PATH', BASE_DIR / 'dev.sqlite3'),
                         'OPTIONS': {'timeout': 20}}}
LANGUAGE_CODE = 'ru'
TIME_ZONE = 'Europe/Minsk'
USE_I18N = True
USE_TZ = True
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
LOGIN_URL = '/buyer/login/'
LOGIN_REDIRECT_URL = '/buyer/'
B2B_PUBLIC_URL = os.environ.get('B2B_PUBLIC_URL', '')
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 10}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]
if PRODUCTION:
    # URLs may carry private download tokens. Never write request paths to logs.
    LOGGING = {'version': 1, 'disable_existing_loggers': False,
               'handlers': {'null': {'class': 'logging.NullHandler'}},
               'loggers': {'django.request': {'handlers': ['null'], 'propagate': False}}}
