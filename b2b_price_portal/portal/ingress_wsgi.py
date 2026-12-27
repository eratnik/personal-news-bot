import re
from .wsgi import application as django_application


def application(environ, start_response):
    # Both application listeners are bound to loopback and reached only via
    # nginx's Supervisor-restricted ingress or CIDR/HTTPS-restricted proxy.
    # This non-HTTP WSGI key cannot be supplied by a browser header.
    environ['b2b.trusted_proxy'] = True
    # nginx supplies this header only on the Supervisor-restricted ingress port.
    prefix = environ.get('HTTP_X_INGRESS_PATH', '')
    if re.fullmatch(r'/api/hassio_ingress/[A-Za-z0-9_-]+', prefix):
        environ['SCRIPT_NAME'] = prefix
        environ['b2b.trusted_ingress'] = True
    return django_application(environ, start_response)
