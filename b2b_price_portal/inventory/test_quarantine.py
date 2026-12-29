from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook
from .delivery import publication_xlsx
from .import_service import apply_snapshot, stage_xls
from .models import (ImportRun, Offer, PriceProfile, PriceQuarantine, Product, PublicationJob,
                     Source, SourceMatch)
from .sales import publish_profile


class QuarantineFlowTests(TestCase):
    def setUp(self):
        self.source = Source.objects.create(name='Один', supplier='Один', row_change_limit=1)
        self.other = Source.objects.create(name='Другой', supplier='Другой')
        self.first = Product.objects.create(code='A', name='Первый')
        self.second = Product.objects.create(code='B', name='Второй')
        SourceMatch.objects.create(source=self.source, source_code='A', product=self.first)
        SourceMatch.objects.create(source=self.source, source_code='B', product=self.second)
        self.first_offer = Offer.objects.create(source=self.source, source_code='A', product=self.first, price=100, quantity=2)
        Offer.objects.create(source=self.source, source_code='B', product=self.second, price=100, quantity=3)
        Offer.objects.create(source=self.other, source_code='A-other', product=self.first, price=110, quantity=2)
        self.profile = PriceProfile.objects.create(name='Опт')
        self.old_release = publish_profile(self.profile.pk)
        self.user = get_user_model().objects.create_superuser('admin', password='pw')
        self.client.force_login(self.user)

    def stage(self, price, suffix):
        rows = [dict(source_row=2, sku='A', name='Первый', purchase_price=Decimal(price), stock=Decimal('2'), rrp=None),
                dict(source_row=3, sku='B', name='Второй', purchase_price=Decimal('110'), stock=Decimal('3'), rrp=None)]
        with patch('inventory.import_service.validate_own_headers', return_value=True), patch('inventory.import_service.parse_xls', return_value=(rows, [], 0)):
            run, _ = stage_xls(self.source, suffix.encode())
        apply_snapshot(run.pk)
        return run

    @staticmethod
    def workbook_codes(publication):
        workbook = load_workbook(BytesIO(publication_xlsx(publication)), read_only=True)
        return [r[0] for r in list(workbook.active.values)[1:]]

    def test_only_suspect_offer_is_blocked_and_other_supplier_is_used(self):
        self.stage('160', 'run-1')
        self.first_offer.refresh_from_db()
        entry = PriceQuarantine.objects.get(offer=self.first_offer)
        self.assertFalse(self.first_offer.available)
        self.assertEqual(entry.reference_price, 100)
        self.assertEqual(Offer.objects.get(source=self.source, source_code='B').price, 110)
        self.assertNotIn('A', self.workbook_codes(self.old_release))
        self.assertIn('B', self.workbook_codes(self.old_release))
        self.assertEqual(PublicationJob.objects.filter(profile=self.profile, status='pending').count(), 1)
        self.assertContains(self.client.get(reverse('staff_workspace')), 'Цены на проверке: 1')
        self.assertContains(self.client.get(reverse('workspace_quarantine')), '160')
        updated = publish_profile(self.profile.pk)
        self.assertEqual(updated.lines.get(product=self.first).offer.source, self.other)
        self.stage('165', 'run-2')
        entry.refresh_from_db()
        self.assertTrue(entry.pending)
        self.assertEqual(entry.reference_price, 100)
        self.assertEqual(PublicationJob.objects.filter(profile=self.profile, status='pending').count(), 1)
        self.assertEqual(self.client.post(reverse('workspace_quarantine_approve', args=[entry.pk]), {'run_id': entry.run_id, 'price': '165'}).status_code, 302)
        entry.refresh_from_db()
        self.first_offer.refresh_from_db()
        self.assertFalse(entry.pending)
        self.assertTrue(self.first_offer.available)
        self.assertEqual(self.first_offer.price, 165)
        self.assertNotIn('A', self.workbook_codes(self.old_release))
        fresh = publish_profile(self.profile.pk)
        self.assertIn('A', self.workbook_codes(fresh))

    def test_disappeared_quarantined_offer_cannot_be_approved(self):
        self.stage('160', 'run-1')
        entry = PriceQuarantine.objects.get(offer=self.first_offer)
        rows = [dict(source_row=2, sku='B', name='Второй', purchase_price=Decimal('110'), stock=Decimal('3'), rrp=None)]
        with patch('inventory.import_service.validate_own_headers', return_value=True), patch('inventory.import_service.parse_xls', return_value=(rows, [], 0)):
            run, _ = stage_xls(self.source, b'run-without-first')
        apply_snapshot(run.pk)
        entry.refresh_from_db()
        self.assertFalse(entry.present)
        self.client.post(reverse('workspace_quarantine_approve', args=[entry.pk]))
        entry.refresh_from_db()
        self.first_offer.refresh_from_db()
        self.assertTrue(entry.pending)
        self.assertFalse(self.first_offer.available)

    def test_viewer_cannot_confirm_price(self):
        self.stage('160', 'run-1')
        entry = PriceQuarantine.objects.get(offer=self.first_offer)
        viewer = get_user_model().objects.create_user('viewer', password='pw', is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename='view_offer', content_type__app_label='inventory'))
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(reverse('workspace_quarantine')).status_code, 200)
        self.assertEqual(self.client.post(reverse('workspace_quarantine_approve', args=[entry.pk])).status_code, 403)
        entry.refresh_from_db()
        self.assertTrue(entry.pending)

    def test_empty_file_is_recorded_as_error(self):
        with patch('inventory.import_service.validate_own_headers', return_value=True), patch('inventory.import_service.parse_xls', return_value=([], [], 0)):
            run, _ = stage_xls(self.source, b'empty-data')
        self.assertEqual(run.status, 'error')
        self.assertIn('не содержит товаров', run.errors[0]['error'])
        with self.assertRaises(ValueError):
            apply_snapshot(run.pk)
        self.first_offer.refresh_from_db()
        self.assertTrue(self.first_offer.available)
        self.assertContains(self.client.get(reverse('staff_workspace')), 'Файлы требуют проверки')

    def test_worker_recalculates_automatically_after_import(self):
        from .management.commands.b2b_worker import tick
        self.stage('160', 'run-automatic')
        tick()
        latest = self.profile.publications.filter(status='published').order_by('-published_at', '-pk').first()
        self.assertNotEqual(latest.pk, self.old_release.pk)
        self.assertEqual(latest.lines.get(product=self.first).offer.source, self.other)
        self.assertFalse(PublicationJob.objects.filter(profile=self.profile, status='pending').exists())

    def test_quarantine_change_is_not_skipped_as_identical_to_previously_sent_file(self):
        from datetime import timedelta
        from django.utils import timezone
        from .delivery import queue_delivery
        from .models import Delivery, MailRecipient, Organisation
        Offer.objects.filter(source=self.other).update(available=False)
        Offer.objects.filter(source=self.source, source_code='B').update(price=110)
        old = publish_profile(self.profile.pk)
        org = Organisation.objects.create(name='Покупатель', profile=self.profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment')
        now = timezone.now()
        Delivery.objects.create(recipient=recipient, publication=old,
                                scheduled_for=now - timedelta(days=1), status='sent')
        self.stage('160', 'changed-after-delivery')
        self.assertNotIn('A', self.workbook_codes(old))
        same_release_job, created = queue_delivery(recipient, old, now)
        self.assertTrue(created)
        self.assertEqual(same_release_job.publication_id, old.pk)
        new = publish_profile(self.profile.pk)
        new_release_job, created = queue_delivery(recipient, new, now)
        self.assertTrue(created)
        self.assertEqual(new_release_job.publication_id, new.pk)

    def test_threshold_setting_is_percent_and_requires_permission(self):
        url = reverse('workspace_quarantine_settings')
        self.assertEqual(self.client.post(url, {'source_id': self.source.pk, 'percent': '15,25', 'old_percent': '50.00'}).status_code, 302)
        self.source.refresh_from_db()
        self.assertEqual(self.source.price_change_limit, Decimal('0.1525'))
        self.client.post(url, {'source_id': self.source.pk, 'percent': '-1', 'old_percent': '15.25'})
        self.source.refresh_from_db()
        self.assertEqual(self.source.price_change_limit, Decimal('0.1525'))
        viewer = get_user_model().objects.create_user('settingsviewer', password='pw', is_staff=True)
        self.client.force_login(viewer)
        self.assertEqual(self.client.post(url, {'source_id': self.source.pk, 'percent': '99', 'old_percent': '15.25'}).status_code, 403)
        self.source.refresh_from_db()
        self.assertEqual(self.source.price_change_limit, Decimal('0.1525'))

    def test_second_import_cannot_clear_a_pending_quarantine(self):
        self.stage('160', 'first-spike')
        self.stage('100', 'price-returns')
        self.first_offer.refresh_from_db()
        entry = PriceQuarantine.objects.get(offer=self.first_offer)
        self.assertEqual(entry.reference_price, 100)
        self.assertEqual(self.first_offer.price, 100)
        self.assertTrue(entry.pending)
        self.assertFalse(self.first_offer.available)

    def test_source_settings_keep_primary_catalog_and_validate_values(self):
        url = reverse('workspace_source_settings', args=[self.source.pk])
        payload = {'settings_version': self.client.get(url).context['settings_version'],
                   'name': 'Один', 'supplier': 'Один', 'active': 'on', 'trusted': 'on', 'own_catalogue': 'on',
                   'max_age_hours': '24', 'priority': '100', 'price_change_percent': '25', 'row_change_percent': '30',
                   'url': 'https://example.com/price.xlsx', 'allowed_hosts': 'files.example.com', 'price_purpose': 'sale',
                   'poll_interval_minutes': '60'}
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.source.refresh_from_db()
        self.assertTrue(self.source.use_source_code_for_product)
        self.assertEqual(self.source.price_purpose, 'sale')
        self.assertEqual(self.source.price_change_limit, Decimal('0.25'))
        self.assertEqual(self.source.poll_interval_minutes, 60)
        self.assertEqual(self.source.allowed_hosts, ['example.com', 'files.example.com'])
        bad = {**payload, 'url': 'https://example.com:8443/price.xlsx'}
        self.assertEqual(self.client.post(url, bad).status_code, 200)
        self.source.refresh_from_db()
        self.assertEqual(self.source.url, 'https://example.com/price.xlsx')
        self.assertEqual(self.client.post(url, {**payload, 'trusted': ''}).status_code, 200)
        self.source.refresh_from_db()
        self.assertTrue(self.source.trusted_auto_create)
        current = self.client.get(url).context['settings_version']
        self.assertContains(self.client.post(url, {**payload, 'settings_version': current, 'poll_interval_minutes': '4'}),
                            'Убедитесь, что это значение больше либо равно 5')
        self.source.refresh_from_db()
        self.assertEqual(self.source.poll_interval_minutes, 60)
        response = self.client.post(url, {**payload, 'settings_version': current, 'allowed_hosts': 'files.example.com:443'})
        self.assertContains(response, 'Укажите домены без протокола')
        self.source.refresh_from_db()
        self.assertEqual(self.source.allowed_hosts, ['example.com', 'files.example.com'])

    def test_invalid_attachment_is_a_task_and_can_be_acknowledged(self):
        from .models import Mailbox, MailMessage
        from django.utils import timezone
        mailbox = Mailbox.objects.create(name='Приём', host='mail.example', username='u', password_env='B2B_IMAP_TEST')
        item = MailMessage.objects.create(mailbox=mailbox, uidvalidity='1', uid='1', status='review',
            detail='Ошибка проверки вложения', received_at=timezone.now())
        self.assertContains(self.client.get(reverse('staff_workspace')), 'Письма требуют проверки: 1')
        self.assertContains(self.client.get(reverse('workspace_mail_log', args=['unrecognized'])), 'Отметить проверенным')
        self.client.post(reverse('workspace_mail_acknowledge', args=[item.pk]))
        item.refresh_from_db()
        self.assertTrue(item.acknowledged)
        self.assertNotContains(self.client.get(reverse('staff_workspace')), 'Письма требуют проверки: 1')
        self.assertTrue(MailMessage.objects.filter(pk=item.pk).exists())

    def test_mail_import_error_and_ambiguous_message_are_visible_on_dashboard(self):
        from .models import Mailbox, MailMessage
        from django.utils import timezone
        mailbox = Mailbox.objects.create(name='Приём', host='mail.example', username='u', password_env='B2B_IMAP_TEST')
        run = ImportRun.objects.create(source=self.source, content_hash='b' * 64, status='error',
                                       errors=[{'row': 1, 'error': 'Повреждённый файл'}])
        MailMessage.objects.create(mailbox=mailbox, uidvalidity='1', uid='1', status='error',
                                   import_run=run, received_at=timezone.now())
        ambiguous = MailMessage.objects.create(mailbox=mailbox, uidvalidity='1', uid='2', status='review',
            detail='Неоднозначный источник или вложение', received_at=timezone.now())
        response = self.client.get(reverse('staff_workspace'))
        self.assertContains(response, 'Прайсы из писем требуют проверки: 1')
        self.assertContains(response, 'Письма требуют проверки: 1')
        self.assertContains(self.client.get(reverse('workspace_mail_log', args=['processed'])), 'ошибка загрузки')
        self.assertContains(self.client.get(reverse('workspace_mail_log', args=['unrecognized'])), 'Отметить проверенным')
        self.client.post(reverse('workspace_mail_acknowledge', args=[ambiguous.pk]))
        ambiguous.refresh_from_db()
        self.assertTrue(ambiguous.acknowledged)
        self.assertNotContains(self.client.get(reverse('staff_workspace')), 'Письма требуют проверки: 1')
        self.assertTrue(MailMessage.objects.filter(pk=ambiguous.pk).exists())

    def test_empty_safe_release_is_not_sent(self):
        from .delivery import deliver
        from .models import Delivery, MailRecipient, Organisation
        from django.utils import timezone
        self.stage('160', 'run-empty-release')
        self.second.offers.filter(source=self.source).update(available=False)
        # Put both lines of the existing snapshot behind explicit quarantines.
        second_offer = Offer.objects.get(source=self.source, source_code='B')
        PriceQuarantine.objects.create(offer=second_offer, run=ImportRun.objects.get(content_hash__isnull=False),
                                       reference_price=100, pending=True)
        with self.assertRaisesRegex(ValueError, 'Нет доступных позиций'):
            publication_xlsx(self.old_release)
        org = Organisation.objects.create(name='Тест', profile=self.profile)
        recipient = MailRecipient.objects.create(organisation=org, email='test@example.test', mode='attachment')
        delivery = Delivery.objects.create(recipient=recipient, publication=self.old_release, scheduled_for=timezone.now())
        with patch('inventory.delivery.smtplib.SMTP_SSL') as smtp:
            deliver(delivery.pk)
        smtp.assert_not_called()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'failed')
        self.assertIn('карантин', delivery.error)

    def test_changed_units_require_review_without_updating_offer(self):
        row = dict(source_row=2, sku='A', name='Первый', purchase_price=Decimal('100'), stock=Decimal('2'),
                   rrp=None, units_per_price='10')
        self.source.row_change_limit = 1
        self.source.save()
        with patch('inventory.import_service.validate_own_headers', return_value=True), patch('inventory.import_service.parse_xls', return_value=([row], [], 0)):
            run, _ = stage_xls(self.source, b'changed-units')
        with self.assertRaisesRegex(ValueError, 'единицами'):
            apply_snapshot(run.pk)
        self.first_offer.refresh_from_db()
        self.assertTrue(self.first_offer.available)
        self.assertEqual(self.first_offer.price, 100)

    def test_large_quarantine_import_uses_bounded_number_of_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        source = Source.objects.create(name='Большой', supplier='Большой')
        products = [Product(code=f'bulk-{n}', name=f'Товар {n}') for n in range(600)]
        Product.objects.bulk_create(products)
        SourceMatch.objects.bulk_create([SourceMatch(source=source, source_code=str(n), product=product)
                                         for n, product in enumerate(products)])
        Offer.objects.bulk_create([Offer(source=source, source_code=str(n), product=product, price=100, quantity=1)
                                   for n, product in enumerate(products)])
        rows = [dict(source_row=n+1, sku=str(n), name=f'Товар {n}', purchase_price='160', stock='1', rrp=None)
                for n in range(600)]
        run = ImportRun.objects.create(source=source, content_hash='b'*64, original=b'bulk', rows=rows, errors=[])
        with CaptureQueriesContext(connection) as captured:
            apply_snapshot(run.pk)
        self.assertEqual(PriceQuarantine.objects.filter(offer__source=source, pending=True).count(), 600)
        self.assertLess(len(captured), 80)

    def test_quarantined_sale_price_dependency_is_hidden_from_old_release(self):
        from .models import PublicationDependency
        sale_source = Source.objects.create(name='Отпускная цена', supplier='Пример', price_purpose='sale')
        sale = Offer.objects.create(source=sale_source, source_code='sale', product=self.first, price=180, quantity=1)
        line = self.old_release.lines.get(product=self.first)
        PublicationDependency.objects.create(line=line, offer=sale, offer_updated_at=sale.updated_at, raw_price=180,
                                             currency='BYN', exchange_rate=1, vat_included=False, units_per_price=1)
        run = ImportRun.objects.create(source=sale_source, content_hash='c'*64, original=b'dependency', status='applied')
        sale.available = False
        sale.save()
        PriceQuarantine.objects.create(offer=sale, run=run, reference_price=100)
        self.assertNotIn('A', self.workbook_codes(self.old_release))
        self.assertIn('B', self.workbook_codes(self.old_release))

    def test_price_boundary_is_allowed_and_higher_change_is_quarantined(self):
        self.stage('150', 'boundary')
        self.first_offer.refresh_from_db()
        self.assertTrue(self.first_offer.available)
        self.assertFalse(PriceQuarantine.objects.filter(offer=self.first_offer, pending=True).exists())
        # The next comparison uses 150 as the last confirmed price.
        self.stage('226', 'over-boundary')
        self.first_offer.refresh_from_db()
        self.assertFalse(self.first_offer.available)
        self.assertEqual(PriceQuarantine.objects.get(offer=self.first_offer).reference_price, 150)

    def test_quarantine_cannot_be_bypassed_by_marking_offer_available(self):
        from .sales import offer_is_fresh
        from django.utils import timezone
        self.stage('160', 'run-protect')
        Offer.objects.filter(pk=self.first_offer.pk).update(available=True)
        self.first_offer.refresh_from_db()
        self.assertFalse(offer_is_fresh(self.first_offer, timezone.now()))
        release = publish_profile(self.profile.pk)
        self.assertEqual(release.lines.get(product=self.first).offer.source, self.other)
        response = self.client.post(reverse('admin:inventory_offer_change', args=[self.first_offer.pk]), {})
        self.assertEqual(response.status_code, 403)

    def test_staff_settings_pages_are_grouped_and_have_clear_labels(self):
        pages = [
            ('admin:inventory_mailbox_add', 'Подключение для получения прайсов'),
            ('admin:inventory_mailfilter_add', 'Как распознать письмо'),
            ('admin:inventory_pricerule_add', 'Условия для товара'),
            ('admin:inventory_priceprofile_add', 'Автоматический выпуск'),
            ('admin:inventory_mailrecipient_add', 'Способ доставки'),
        ]
        for name, label in pages:
            with self.subTest(page=name):
                self.assertContains(self.client.get(reverse(name)), label)
        response = self.client.get(reverse('workspace_source_settings', args=[self.source.pk]))
        self.assertContains(response, 'основной каталог')
        self.assertContains(response, 'Порог карантина цен')
        self.assertContains(response, 'value="50.00"')

    def test_sale_source_dependency_change_queues_recalculation(self):
        from .import_service import queue_profile_updates
        from .models import PriceRule
        self.profile.allowed_sources.add(self.source)
        PriceRule.objects.create(profile=self.profile, priority=1, sale_source=self.other)
        PublicationJob.objects.all().delete()
        queue_profile_updates(self.other.pk)
        self.assertEqual(PublicationJob.objects.filter(profile=self.profile, status='pending').count(), 1)

    def test_rule_changes_through_admin_queue_automatic_recalculation(self):
        PublicationJob.objects.all().delete()
        response = self.client.post(reverse('admin:inventory_pricerule_add'),
            {'profile': self.profile.pk, 'priority': 10, 'percent': '0.1', 'addend': '0'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(PublicationJob.objects.filter(profile=self.profile, status='pending').exists())

    def test_source_settings_change_queues_automatic_recalculation(self):
        PublicationJob.objects.all().delete()
        url = reverse('workspace_source_settings', args=[self.source.pk])
        data = {'settings_version': self.client.get(url).context['settings_version'],
                'name': 'Один', 'supplier': 'Один', 'active': 'on', 'max_age_hours': '24', 'priority': '50',
                'price_change_percent': '50', 'row_change_percent': '100', 'price_purpose': 'cost'}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertTrue(PublicationJob.objects.filter(profile=self.profile, status='pending').exists())

    def test_returning_item_is_compared_to_its_last_confirmed_price(self):
        rows = [dict(source_row=2, sku='B', name='Второй', purchase_price=Decimal('100'), stock=Decimal('1'), rrp=None)]
        with patch('inventory.import_service.validate_own_headers', return_value=True), patch('inventory.import_service.parse_xls', return_value=(rows, [], 0)):
            run, _ = stage_xls(self.source, b'first-absent')
        apply_snapshot(run.pk)
        self.first_offer.refresh_from_db()
        self.assertFalse(self.first_offer.available)
        self.stage('160', 'returned-with-spike')
        self.first_offer.refresh_from_db()
        self.assertFalse(self.first_offer.available)
        self.assertEqual(PriceQuarantine.objects.get(offer=self.first_offer).reference_price, 100)

    def test_staff_cannot_approve_a_price_that_changed_after_the_page_opened(self):
        self.stage('160', 'run-stale-1')
        entry = PriceQuarantine.objects.get(offer=self.first_offer)
        shown_run = entry.run_id
        self.stage('170', 'run-stale-2')
        response = self.client.post(reverse('workspace_quarantine_approve', args=[entry.pk]),
                                    {'run_id': shown_run, 'price': '160'}, follow=True)
        self.assertContains(response, 'Цена изменилась после открытия страницы')
        entry.refresh_from_db()
        self.first_offer.refresh_from_db()
        self.assertTrue(entry.pending)
        self.assertFalse(self.first_offer.available)
        self.assertEqual(self.first_offer.price, 170)

    def test_source_settings_do_not_overwrite_changes_from_another_computer(self):
        url = reverse('workspace_source_settings', args=[self.source.pk])
        version = self.client.get(url).context['settings_version']
        Source.objects.filter(pk=self.source.pk).update(priority=15)
        payload = {'settings_version': version, 'name': 'Один', 'supplier': 'Один', 'active': 'on',
                   'max_age_hours': '24', 'priority': '100', 'price_change_percent': '50',
                   'row_change_percent': '100', 'price_purpose': 'cost'}
        response = self.client.post(url, payload)
        self.assertContains(response, 'Настройки изменились в другом окне')
        self.source.refresh_from_db()
        self.assertEqual(self.source.priority, 15)

    def test_stale_threshold_form_does_not_override_another_edit(self):
        url = reverse('workspace_quarantine_settings')
        Source.objects.filter(pk=self.source.pk).update(price_change_limit=Decimal('0.20'))
        response = self.client.post(url, {'source_id': self.source.pk, 'percent': '40', 'old_percent': '50'}, follow=True)
        self.assertContains(response, 'Порог уже изменён в другом окне')
        self.source.refresh_from_db()
        self.assertEqual(self.source.price_change_limit, Decimal('0.20'))

    def test_mail_import_needing_review_is_visible_until_a_newer_file_is_applied(self):
        from datetime import timedelta
        from .models import Mailbox, MailMessage
        from django.utils import timezone
        mailbox = Mailbox.objects.create(name='Приём 2', host='mail.example', username='u', password_env='B2B_IMAP_TEST')
        now = timezone.now()
        run = ImportRun.objects.create(source=self.source, content_hash='e'*64, original=b'old', status='review')
        MailMessage.objects.create(mailbox=mailbox, uidvalidity='1', uid='1', status='review',
            detail='Автоприменение требует проверки', import_run=run, received_at=now - timedelta(hours=1))
        self.assertContains(self.client.get(reverse('staff_workspace')), 'Прайсы из писем требуют проверки: 1')
        ImportRun.objects.create(source=self.source, content_hash='f'*64, original=b'new', status='applied', applied_at=now)
        self.assertNotContains(self.client.get(reverse('staff_workspace')), 'Прайсы из писем требуют проверки')

    def test_mail_review_shows_safe_reason_for_blocked_import(self):
        from datetime import timedelta
        from django.utils import timezone
        from .incoming_mail import auto_apply_recent_mail
        now = timezone.now()
        ImportRun.objects.create(source=self.source, content_hash='1'*64, original=b'old', status='applied',
                                 applied_at=now - timedelta(hours=2))
        run = ImportRun.objects.create(source=self.source, content_hash='2'*64, original=b'new', status='review')
        with patch('inventory.incoming_mail.can_auto_apply', return_value=True), \
             patch('inventory.incoming_mail.apply_snapshot', side_effect=ValueError('Число строк изменилось сверх порога; требуется разбор')):
            detail = auto_apply_recent_mail(run, now - timedelta(hours=1))
        self.assertIn('Число строк изменилось', detail)
        with patch('inventory.incoming_mail.can_auto_apply', return_value=True), \
             patch('inventory.incoming_mail.apply_snapshot', side_effect=ValueError('private server detail')):
            detail = auto_apply_recent_mail(run, now - timedelta(hours=1))
        self.assertEqual(detail, 'Автоприменение требует проверки')

    def test_quarantine_search_finds_product_and_filters_other_names(self):
        self.stage('160', 'run-search')
        url = reverse('workspace_quarantine')
        self.assertContains(self.client.get(url, {'q': 'Первый'}), 'Первый')
        response = self.client.get(url, {'q': 'неизвестный'})
        self.assertNotContains(response, 'Первый')
        self.assertContains(response, 'Цен, требующих проверки, нет')
