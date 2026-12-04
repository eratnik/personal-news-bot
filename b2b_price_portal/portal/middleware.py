from django.middleware.csrf import CsrfViewMiddleware


class IngressCsrfViewMiddleware(CsrfViewMiddleware):
    def _check_referer(self, request):
        # HA Supervisor ingress can strip both browser provenance headers. The
        # session-bound CSRF token is still required; an Origin, if present,
        # is checked by Django before this method is reached.
        if request.META.get('b2b.trusted_ingress') is True and not request.META.get('HTTP_REFERER'):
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
