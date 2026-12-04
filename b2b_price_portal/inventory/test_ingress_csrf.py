import re

from django.contrib.auth import get_user_model
from django.test import Client, TestCase


class IngressCsrfTests(TestCase):
    def setUp(self):
        get_user_model().objects.create_user(username='ingress-test', password='synthetic-password', is_staff=True)
        self.client = Client(enforce_csrf_checks=True)
        response = self.client.get('/login/', secure=True)
        self.token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', response.content.decode()).group(1)

    def submit(self, token=None, **extra):
        return self.client.post('/login/', {'username': 'ingress-test', 'password': 'synthetic-password',
                                          'csrfmiddlewaretoken': token or self.token}, secure=True, **extra)

    def test_ingress_accepts_session_token_without_provenance(self):
        self.assertEqual(self.submit(**{'b2b.trusted_ingress': True}).status_code, 302)

    def test_untrusted_or_missing_token_rejected(self):
        self.assertEqual(self.submit().status_code, 403)
        self.assertEqual(self.submit(token='a' * 32, **{'b2b.trusted_ingress': True}).status_code, 403)
        self.assertEqual(self.submit(HTTP_ORIGIN='https://attacker.example', **{'b2b.trusted_ingress': True}).status_code, 403)
        self.assertEqual(self.submit(HTTP_REFERER='https://attacker.example/', **{'b2b.trusted_ingress': True}).status_code, 403)
        self.assertEqual(self.submit(HTTP_X_INGRESS_PATH='/api/hassio_ingress/fake').status_code, 403)
