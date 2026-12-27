from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase
from django.urls import reverse

from .models import AuditEvent, ImportRowExclusion, ImportRun, Source


class ReviewWorkspaceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('reviewer', password='synthetic-password')
        self.client.force_login(self.user)
        self.source = Source.objects.create(name='Поставщик', supplier='Компания')
        self.run = ImportRun.objects.create(source=self.source, content_hash='one', status='error',
            errors=[{'row': 3112, 'error': 'Составной ключ: пустой артикул'}])
        self.url = reverse('workspace_import_review', args=[self.run.pk])

    def test_queue_and_detail_keep_errors_pending_without_side_effects(self):
        url = reverse('workspace_review')
        self.assertContains(self.client.get(reverse('staff_workspace')), url)
        response = self.client.get(url)
        self.assertEqual(response.headers['X-Frame-Options'], 'SAMEORIGIN')
        self.assertContains(response, self.url)
        self.assertEqual(response.context['page'][0].remaining_errors, 1)
        self.assertContains(self.client.get(self.url), 'Составной ключ: пустой артикул')
        self.assertFalse(ImportRowExclusion.objects.exists())
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, 'error')
        self.assertNotContains(self.client.get(url, {'q': 'Нет источника'}), self.url)
        self.run.status = 'applied'
        self.run.save()
        self.assertNotContains(self.client.get(url), self.url)
        self.assertContains(self.client.get(url, {'state': 'applied'}), self.url)

    def test_explicit_decision_and_undo_are_audited(self):
        payload = {'row': '3112', 'action': 'exclude', 'reason': 'Проверили исходный файл'}
        self.assertContains(self.client.post(self.url, payload), 'подтвердите решение')
        self.assertFalse(ImportRowExclusion.objects.exists())
        payload['confirm'] = 'on'
        self.assertRedirects(self.client.post(self.url, payload), self.url)
        item = ImportRowExclusion.objects.get()
        self.assertEqual(item.actor, self.user)
        self.assertEqual(self.client.get(self.url).context['remaining_errors'], 0)
        self.client.post(self.url, payload)
        self.assertEqual(AuditEvent.objects.filter(event='import.row_excluded').count(), 1)
        self.assertRedirects(self.client.post(self.url, {**payload, 'action': 'restore', 'reason': 'Нужна повторная проверка'}), self.url)
        self.assertFalse(ImportRowExclusion.objects.exists())
        self.assertTrue(AuditEvent.objects.filter(event='import.row_restored', actor=self.user).exists())
        self.assertEqual(self.client.get(self.url).context['remaining_errors'], 1)

    def test_applied_run_and_unrelated_row_cannot_be_changed(self):
        payload = {'row': '99', 'action': 'exclude', 'reason': 'Проверено', 'confirm': 'on'}
        self.assertContains(self.client.post(self.url, payload), 'не является ошибкой')
        self.run.status = 'applied'
        self.run.save()
        self.assertContains(self.client.post(self.url, {**payload, 'row': '3112'}), 'Применённую загрузку изменять нельзя')
        self.assertFalse(ImportRowExclusion.objects.exists())

    def test_permissions_and_csrf(self):
        reader = get_user_model().objects.create_user('reader', is_staff=True)
        self.client.force_login(reader)
        self.assertEqual(self.client.get(reverse('workspace_review')).status_code, 403)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        reader.user_permissions.add(Permission.objects.get(codename='view_importrun'))
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.client.post(self.url, {}).status_code, 403)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        self.assertEqual(csrf.post(self.url, {'action': 'exclude', 'row': '3112'}).status_code, 403)

    def test_all_errors_are_accessible_and_html_is_escaped(self):
        self.run.errors = [{'row': n, 'error': '<script>unsafe</script>'} for n in range(1, 62)]
        self.run.save()
        response = self.client.get(self.url, {'page': 2})
        self.assertEqual(len(response.context['page']), 11)
        self.assertContains(response, '&lt;script&gt;unsafe&lt;/script&gt;')
        self.assertNotContains(response, '<script>unsafe</script>')

    def test_missing_article_blocks_apply_until_explicit_row_decision(self):
        from .import_service import stage_configured
        from .models import Offer, Product, SourceMatch, SourceTemplate
        template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
            source_key_columns=[0, 1], columns={'sku': 0, 'article': 1, 'name': 2, 'price': 3, 'stock': 4})
        run, _ = stage_configured(self.source, template,
            b'code;article;name;price;stock\n001;M1;Item;20;3\n002;;Missing article;30;2\n')
        self.assertEqual(len(run.errors), 1)
        product = Product.objects.create(code='P1', article='M1', name='Own item')
        SourceMatch.objects.create(source=self.source, source_code=run.rows[0]['sku'], product=product)
        apply_url = reverse('workspace_import_apply', args=[run.pk])
        self.assertContains(self.client.post(apply_url), 'Загрузка не готова к применению')
        self.assertFalse(Offer.objects.exists())
        review_url = reverse('workspace_import_review', args=[run.pk])
        self.assertRedirects(self.client.post(review_url, {'row': str(run.errors[0]['row']),
            'action': 'exclude', 'reason': 'Ожидаем исправленный артикул поставщика', 'confirm': 'on'}), review_url)
        self.assertFalse(Offer.objects.exists())
        self.assertRedirects(self.client.post(apply_url), reverse('staff_workspace'))
        self.assertEqual(Offer.objects.get().product, product)
        run.refresh_from_db()
        self.assertEqual(run.status, 'applied')
