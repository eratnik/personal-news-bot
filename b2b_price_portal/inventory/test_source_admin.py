from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse


class SourceAdminTests(TestCase):
    def test_new_source_and_related_popup_render_default_quarantine_threshold(self):
        user = get_user_model().objects.create_superuser('source-admin', 'admin@example.test', 'test-password')
        self.client.force_login(user)
        url = reverse('admin:inventory_source_add')
        for query in ('', '?_to_field=id&_popup=1'):
            with self.subTest(query=query):
                response = self.client.get(url + query)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'name="price_change_percent"')
                self.assertEqual(str(response.context['adminform'].form.fields['price_change_percent'].initial), '50.00')

