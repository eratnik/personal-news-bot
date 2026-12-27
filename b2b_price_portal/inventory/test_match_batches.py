from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase
from django.urls import reverse

from .models import AuditEvent, ImportRun, Offer, Product, Source, SourceMatch


class MatchBatchTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('reviewer', password='synthetic-password')
        self.client.force_login(self.user)
        self.source = Source.objects.create(name='Supplier', supplier='Supplier')
        self.product = Product.objects.create(code='P1', manufacturer='A', article='M1', name='Own item', gtin='111')
        self.run = ImportRun.objects.create(source=self.source, content_hash='batch', status='review', rows=[
            {'source_row': n + 2, 'sku': f'S{n}', 'name': 'Supplier item', 'manufacturer': 'A',
             'article': 'M1', 'gtin': '111'} for n in range(101)])
        self.url = reverse('admin:inventory_importrun_changelist')
        self.data = {'action': 'confirm_suggested', '_selected_action': str(self.run.pk)}

    def confirm(self):
        preview = self.client.post(self.url, self.data)
        response = self.client.post(self.url, {**self.data, 'confirm_batch': 'yes', 'confirm': 'on',
                                               'snapshot': preview.context['snapshot']})
        self.assertRedirects(response, reverse('workspace_import_review', args=[self.run.pk]))
        return AuditEvent.objects.get(event='match.batch_confirmed')

    def test_preview_confirmation_limit_audit_and_undo(self):
        response = self.client.post(self.url, self.data)
        self.assertEqual(len(response.context['preview']), 100)
        self.assertFalse(SourceMatch.objects.exists())
        self.assertContains(self.client.post(self.url, {**self.data, 'confirm_batch': 'yes',
            'snapshot': response.context['snapshot']}), 'Подтвердите проверку')
        self.assertFalse(SourceMatch.objects.exists())
        event = self.confirm()
        self.assertEqual(SourceMatch.objects.count(), 100)
        self.assertEqual(len(event.details['matches']), 100)
        self.assertEqual(event.actor, self.user)
        remaining = self.client.post(self.url, self.data)
        self.assertEqual(len(remaining.context['preview']), 1)
        undo = reverse('workspace_undo_match_batch', args=[self.run.pk, event.pk])
        self.assertEqual(self.client.get(undo).status_code, 405)
        self.client.post(undo, {'reason': 'Пересмотрено'})
        self.assertEqual(SourceMatch.objects.count(), 100)
        self.client.post(undo, {'reason': 'Пересмотрено', 'confirm': 'on'})
        self.assertFalse(SourceMatch.objects.exists())
        self.assertEqual(Product.objects.count(), 1)
        self.assertTrue(AuditEvent.objects.filter(event='match.batch_reverted', actor=self.user).exists())

    def test_changed_or_tampered_preview_never_applies(self):
        response = self.client.post(self.url, self.data)
        token = response.context['snapshot']
        self.product.name = 'Changed item'
        self.product.save()
        for value in (token, 'tampered'):
            self.assertContains(self.client.post(self.url, {**self.data, 'confirm_batch': 'yes',
                'confirm': 'on', 'snapshot': value}), 'Данные изменились')
        self.assertFalse(SourceMatch.objects.exists())

    def test_conflicts_and_unresolved_file_errors_are_not_batch_candidates(self):
        self.run.rows = [
            {'sku': 'bad-gtin', 'manufacturer': 'A', 'article': 'M1', 'gtin': '999'},
            {'sku': 'variant', 'manufacturer': 'A', 'article': 'M1', 'name': 'Item M1 K2'},
            {'sku': 'duplicate', 'manufacturer': 'A', 'article': 'M1'},
            {'sku': 'duplicate', 'manufacturer': 'B', 'article': 'M1'}]
        self.run.save()
        self.assertEqual(self.client.post(self.url, self.data).context['preview'], [])
        self.run.errors = [{'row': 5, 'error': 'Missing article'}]
        self.run.save()
        self.client.post(self.url, self.data)
        self.assertFalse(SourceMatch.objects.exists())

    def test_used_changed_or_applied_links_cannot_be_undone(self):
        event = self.confirm()
        url = reverse('workspace_undo_match_batch', args=[self.run.pk, event.pk])
        payload = {'reason': 'Пересмотрено', 'confirm': 'on'}
        link = SourceMatch.objects.first()
        original_code = link.source_code
        link.source_code = 'changed'
        link.save()
        self.client.post(url, payload)
        self.assertEqual(SourceMatch.objects.count(), 100)
        link.source_code = original_code
        link.save()
        offer = Offer.objects.create(source=self.source, product=self.product, source_code=original_code, price=10)
        self.client.post(url, payload)
        self.assertEqual(SourceMatch.objects.count(), 100)
        offer.delete()
        self.run.status = 'applied'
        self.run.save()
        self.client.post(url, payload)
        self.assertEqual(SourceMatch.objects.count(), 100)
        self.assertFalse(AuditEvent.objects.filter(event='match.batch_reverted').exists())

    def test_undo_requires_permission_and_csrf(self):
        event = self.confirm()
        url = reverse('workspace_undo_match_batch', args=[self.run.pk, event.pk])
        reader = get_user_model().objects.create_user('reader', is_staff=True)
        reader.user_permissions.add(Permission.objects.get(codename='view_importrun'))
        self.client.force_login(reader)
        self.assertEqual(self.client.post(url, {}).status_code, 403)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        self.assertEqual(csrf.post(url, {}).status_code, 403)
        self.assertEqual(SourceMatch.objects.count(), 100)
