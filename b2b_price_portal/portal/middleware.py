from django.middleware.csrf import CsrfViewMiddleware


class IngressCsrfViewMiddleware(CsrfViewMiddleware):
    def _check_referer(self, request):
        # Trusted HA/HTTPS proxy chains may remove both provenance headers.
        # A session-bound CSRF token is still mandatory; Django checks any
        # supplied Origin before reaching this method and validates a Referer
        # whenever one is supplied. The flag is set only by the loopback WSGI.
        if request.META.get('b2b.trusted_proxy') is True and not request.META.get('HTTP_REFERER'):
            return
        return super()._check_referer(request)


class PrivateResponseHeaders:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path_info.startswith(('/buyer/', '/price/')):
            response['X-Robots-Tag'] = 'noindex, nofollow'
            response['Cache-Control'] = 'no-store, private'
        return response
