from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from .models import Category, Product


class StaffCatalogueTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('manager', 'manager@example.test', 'test-password')
        self.category = Category.objects.create(name='Холодильники')
        self.product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        self.url = reverse('admin:inventory_product_changelist')

    def test_staff_section_requires_login(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_batch_assign_from_admin(self):
        self.client.force_login(self.user)
        data = {'action': 'assign_category', '_selected_action': [str(self.product.pk)],
                'category': str(self.category.pk), 'apply': '1'}
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.product.refresh_from_db()
        self.assertEqual(self.product.category_id, self.category.pk)
