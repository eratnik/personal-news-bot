from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from unittest.mock import patch
from .models import Source


class WorkspaceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('staff', 'staff@example.test', 'synthetic-password')
        self.client.force_login(self.user)

    def test_workspace_sections_render_and_search(self):
        Source.objects.create(name='Атлант', supplier='Пример')
        Source.objects.create(name='Другой', supplier='Поставщик')
        response = self.client.get(reverse('staff_workspace'), {'q': 'Атлант'})
        self.assertContains(response, 'Атлант')
        self.assertNotContains(response, 'Другой')
        self.assertContains(response, 'Загрузить файл')
        for section in ('catalog', 'pricing', 'publication', 'mail'):
            self.assertEqual(self.client.get(reverse('staff_workspace_section', args=[section])).status_code, 200)
        self.assertEqual(self.client.get(reverse('staff_workspace_section', args=['unknown'])).status_code, 404)

    def test_staff_without_permissions_cannot_see_sources(self):
        Source.objects.create(name='Секретный источник', supplier='Пример')
        user = get_user_model().objects.create_user('restricted', password='synthetic-password', is_staff=True)
        self.client.force_login(user)
        response = self.client.get(reverse('staff_workspace'))
        self.assertNotContains(response, 'Секретный источник')
        self.assertContains(response, 'нет доступа к источникам')

    def test_staff_without_offer_permission_cannot_see_offer_counts(self):
        Source.objects.create(name='Источник', supplier='Пример')
        user = get_user_model().objects.create_user('limited', password='synthetic-password', is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename='view_source'))
        self.client.force_login(user)
        self.assertContains(self.client.get(reverse('staff_workspace')), 'Источник')

    def test_fetch_requires_post_and_source_change_permission(self):
        source = Source.objects.create(name='Источник', supplier='Пример', url='https://supplier.example/price.xlsx')
        url = reverse('workspace_fetch_source', args=[source.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        user = get_user_model().objects.create_user('limited', password='synthetic-password', is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename='add_importrun'))
        self.client.force_login(user)
        with patch('inventory.import_service.check_url') as check:
            self.assertEqual(self.client.post(url).status_code, 403)
            check.assert_not_called()
