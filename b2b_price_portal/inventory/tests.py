from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from unittest.mock import MagicMock, patch
from decimal import Decimal
from .import_service import apply_snapshot, can_auto_apply, check_url, stage_configured, stage_xls
from .models import Category, CustomerOrder, Delivery, DownloadToken, ImportRun, Mailbox, MailFilter, MailJob, MailMessage, MailRecipient, Offer, Organisation, PriceOverride, PriceProfile, PriceRule, Product, Publication, PublicationJob, Source, SourceJob, SourceMatch, SourceTemplate
from .delivery import deliver, issue_token, queue_delivery
from .incoming_mail import process_message
from .sales import place_order, prepare_profile, publish_draft, publish_profile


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

    def test_batch_category_requires_change_permission(self):
        from django.contrib.auth.models import Permission
        viewer = get_user_model().objects.create_user('viewer', password='test-password', is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(content_type__app_label='inventory', codename='view_product'))
        self.client.force_login(viewer)
        data = {'action': 'assign_category', '_selected_action': [str(self.product.pk)],
                'category': str(self.category.pk), 'apply': '1'}
        self.client.post(self.url, data)
        self.product.refresh_from_db()
        self.assertIsNone(self.product.category_id)

    def test_revoke_link_requires_change_permission(self):
        from django.contrib.auth.models import Permission
        viewer = get_user_model().objects.create_user('tokenviewer', password='test-password', is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(content_type__app_label='inventory', codename='view_downloadtoken'))
        profile = PriceProfile.objects.create(name='P')
        org = Organisation.objects.create(name='O', profile=profile)
        issue_token(org)
        token = DownloadToken.objects.get(organisation=org)
        self.client.force_login(viewer)
        self.client.post(reverse('admin:inventory_downloadtoken_changelist'),
                         {'action': 'revoke', '_selected_action': [str(token.pk)]})
        token.refresh_from_db()
        self.assertIsNone(token.revoked_at)
        self.client.force_login(self.user)
        self.client.post(reverse('admin:inventory_downloadtoken_changelist'),
                         {'action': 'revoke', '_selected_action': [str(token.pk)]})
        token.refresh_from_db()
        self.assertIsNotNone(token.revoked_at)

    def test_staff_downloads_published_price_with_permission(self):
        from django.contrib.auth.models import Permission
        from io import BytesIO
        from openpyxl import load_workbook
        source = Source.objects.create(name='S', supplier='S')
        Offer.objects.create(source=source, product=self.product, source_code='001', price=100, quantity=2)
        profile = PriceProfile.objects.create(name='P')
        publication = publish_profile(profile.pk)
        url = reverse('admin:inventory_publication_xlsx', args=[publication.pk])
        self.assertEqual(self.client.get(url).status_code, 302)
        viewer = get_user_model().objects.create_user('publicationviewer', password='test-password', is_staff=True)
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(url).status_code, 403)
        viewer.user_permissions.add(Permission.objects.get(content_type__app_label='inventory', codename='view_publication'))
        self.client.force_login(viewer)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        rows = list(load_workbook(BytesIO(response.content), read_only=True).active.values)
        self.assertEqual(len(rows[0]), 7)
        self.assertEqual(rows[1][0], '001')
        draft = prepare_profile(profile.pk)
        self.assertEqual(self.client.get(reverse('admin:inventory_publication_xlsx', args=[draft.pk])).status_code, 404)

    def test_status_shows_partial_expiry_queue_and_latest_publication_only_to_authorized_staff(self):
        from datetime import timedelta
        from django.utils import timezone
        now = timezone.now()
        source = Source.objects.create(name='Частично устаревший', supplier='S', max_age_hours=1)
        old = Offer.objects.create(source=source, product=self.product, source_code='old', price=100, quantity=1)
        Offer.objects.filter(pk=old.pk).update(updated_at=now - timedelta(hours=2))
        other = Product.objects.create(code='002', manufacturer='A', article='002', name='Другой')
        Offer.objects.create(source=source, product=other, source_code='fresh', price=100, quantity=1)
        SourceJob.objects.create(source=source, scheduled_for=now, status='pending')
        profile = PriceProfile.objects.create(name='Профиль статуса')
        publication = publish_profile(profile.pk)
        org = Organisation.objects.create(name='Покупатель', profile=profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment')
        Delivery.objects.create(recipient=recipient, publication=publication, scheduled_for=now,
                                status='failed', error='Ошибка SMTP')
        url = reverse('staff_status')
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertContains(response, 'Часть предложений просрочена')
        self.assertContains(response, 'Профиль статуса')
        self.assertContains(response, 'Ошибка SMTP')
        self.assertEqual(response.context['jobs'][0][1], 1)
        no_permissions = get_user_model().objects.create_user('restricted', password='test-password', is_staff=True)
        self.client.force_login(no_permissions)
        restricted = self.client.get(url)
        self.assertNotContains(restricted, 'Частично устаревший')
        self.assertNotContains(restricted, 'buyer@example.test')


class ImportSnapshotTests(TestCase):
    def setUp(self):
        validator = patch('inventory.import_service.validate_own_headers', return_value=True)
        validator.start()
        self.addCleanup(validator.stop)
        self.source = Source.objects.create(name='Свой прайс', supplier='Компания')
        self.product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        self.old = Product.objects.create(code='002', manufacturer='A', article='002', name='Другой')
        Offer.objects.create(source=self.source, product=self.old, source_code='002', price=100)
        self.row = {'source_row': 9, 'sku': '001', 'name': 'Товар', 'purchase_price': Decimal('125.50'),
                    'stock': Decimal('3'), 'rrp': None}

    @patch('inventory.import_service.parse_xls')
    def test_staff_can_review_unmatched_rows_beyond_first_preview_page(self, parser):
        rows = [dict(self.row, source_row=i + 1, sku=f'S{i}', name=f'Новый {i}',
                     manufacturer='B', article=f'NEW{i}') for i in range(101)]
        parser.return_value = (rows, [], 0)
        run, _ = stage_xls(self.source, b'items-for-review')
        user = get_user_model().objects.create_superuser('reviewer', password='test-password')
        self.client.force_login(user)
        url = reverse('admin:inventory_importrun_changelist')
        data = {'action': 'review_unmatched', '_selected_action': str(run.pk)}
        first = self.client.post(url, data)
        self.assertContains(first, 'Найдено позиций для проверки: 101')
        self.assertContains(first, 'Новый 0')
        second = self.client.post(url, {**data, 'page': '2'})
        self.assertContains(second, 'Новый 100')
        self.assertContains(second, 'Нет соответствующей карточки')
        self.assertContains(second, 'source_code=S100')
        new_product = Product.objects.create(code='INTERNAL100', manufacturer='B', article='NEW100', name='Новый 100')
        add_url = reverse('admin:inventory_sourcematch_add')
        created = self.client.post(add_url, {'source': self.source.pk, 'source_code': 'S100', 'product': new_product.pk})
        self.assertEqual(created.status_code, 302)
        self.assertEqual(SourceMatch.objects.get(source=self.source, source_code='S100').product, new_product)
        reviewed = self.client.post(url, data)
        self.assertContains(reviewed, 'Найдено позиций для проверки: 100')

    @patch('inventory.import_service.parse_xls')
    def test_auto_created_card_and_source_match_roll_back_on_later_identity_conflict(self, parser):
        self.source.trusted_auto_create = True
        self.source.save()
        self.product.gtin = 'CONFLICT-GTIN'
        self.product.save()
        rows = [dict(self.row, source_row=1, sku='NEW1', manufacturer='Новый', article='A1', gtin='NEW-GTIN'),
                dict(self.row, source_row=2, sku='NEW2', manufacturer='Другой', article='A2', gtin='CONFLICT-GTIN')]
        parser.return_value = (rows, [], 0)
        run, _ = stage_xls(self.source, b'rollback-created-products')
        with self.assertRaisesRegex(ValueError, 'Конфликт GTIN'):
            apply_snapshot(run.pk)
        self.assertFalse(Product.objects.filter(manufacturer='Новый', article='A1').exists())
        self.assertFalse(SourceMatch.objects.filter(source=self.source, source_code='NEW1').exists())
        self.assertTrue(Offer.objects.get(source=self.source, source_code='002').available)
        run.refresh_from_db()
        self.assertEqual(run.status, 'review')

    @patch('inventory.import_service.parse_xls')
    def test_many_unlinked_products_with_gtins_match_without_per_row_queries(self, parser):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        rows = []
        for i in range(30):
            Product.objects.create(code=f'P{i}', manufacturer='Бренд', article=f'A{i}',
                                   name=f'Товар {i}', gtin=f'GTIN{i}')
            rows.append({'source_row': i + 1, 'sku': f'S{i}', 'name': f'Товар {i}',
                         'manufacturer': ' бренд ', 'article': f'a{i}', 'gtin': f'GTIN{i}',
                         'purchase_price': Decimal('100'), 'stock': Decimal('1'), 'rrp': None})
        parser.return_value = (rows, [], 0)
        run, _ = stage_xls(self.source, b'bulk-matching')
        with CaptureQueriesContext(connection) as queries:
            apply_snapshot(run.pk, override_thresholds=True)
        self.assertLess(len(queries), 25)
        self.assertEqual(Offer.objects.filter(source=self.source, available=True).count(), 30)
        self.assertEqual(Offer.objects.get(source=self.source, source_code='S3').product.code, 'P3')

    @patch('inventory.import_service.parse_xls')
    def test_import_is_staged_idempotent_and_atomic(self, parser):
        parser.return_value = ([self.row.copy()], [], 0)
        run, created = stage_xls(self.source, b'file-data')
        self.assertTrue(created)
        self.assertFalse(stage_xls(self.source, b'file-data')[1])
        with self.assertRaisesRegex(ValueError, 'соответствий'):
            apply_snapshot(run.pk)
        self.assertTrue(Offer.objects.get(source_code='002').available)
        SourceMatch.objects.create(source=self.source, source_code='001', product=self.product)
        apply_snapshot(run.pk)
        self.assertFalse(Offer.objects.get(source_code='002').available)
        self.assertEqual(Offer.objects.get(source_code='001').quantity, Decimal('3'))
        self.assertEqual(ImportRun.objects.get(pk=run.pk).status, 'applied')

    @patch('inventory.import_service.parse_xls')
    def test_duplicate_rows_cannot_replace_snapshot(self, parser):
        parser.return_value = ([self.row.copy(), self.row.copy()], [], 0)
        run, _ = stage_xls(self.source, b'duplicates')
        self.assertEqual(run.status, 'error')
        with self.assertRaises(ValueError):
            apply_snapshot(run.pk)
        self.assertTrue(Offer.objects.get(source_code='002').available)

    def test_truncated_csv_in_optional_column_preserves_previous_snapshot(self):
        template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
                    columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        content = b'code;name;price;stock;note\n001;test;100;2;"unfinished\n'
        run, _ = stage_configured(self.source, template, content)
        self.assertEqual(run.status, 'error')
        self.assertTrue(any('структура CSV' in error['error'] for error in run.errors))
        with self.assertRaises(ValueError):
            apply_snapshot(run.pk, override_thresholds=True, allow_excluded=True)
        self.assertTrue(Offer.objects.get(source_code='002').available)

    def test_staff_can_exclude_a_specific_error_only_for_manual_application(self):
        from .models import AuditEvent, ImportRowExclusion
        SourceMatch.objects.create(source=self.source, source_code='001', product=self.product)
        template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
                    columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        content = b'code;name;price;stock\n001;test;100;2\n002;bad;;2\n'
        run, _ = stage_configured(self.source, template, content)
        self.assertEqual(run.status, 'error')
        with self.assertRaises(ValueError):
            apply_snapshot(run.pk, allow_excluded=True)
        user = get_user_model().objects.create_superuser('reviewer', password='test-password')
        self.client.force_login(user)
        url = reverse('admin:inventory_importrun_changelist')
        action = {'action': 'exclude_error_row', '_selected_action': [str(run.pk)]}
        self.assertEqual(self.client.post(url, action).status_code, 200)
        action.update(confirm_exclusion='1', row_number='2', reason='Проверено')
        self.assertEqual(self.client.post(url, action).status_code, 200)
        self.assertFalse(ImportRowExclusion.objects.exists())
        action['row_number'] = '3'
        self.assertEqual(self.client.post(url, action).status_code, 302)
        self.assertEqual(ImportRowExclusion.objects.get().row_number, 3)
        with self.assertRaises(ValueError):
            apply_snapshot(run.pk)
        apply = {'action': 'apply_selected', '_selected_action': [str(run.pk)]}
        self.assertEqual(self.client.post(url, apply).status_code, 302)
        run.refresh_from_db()
        self.assertEqual(run.status, 'applied')
        self.assertEqual(bytes(run.original), content)
        self.assertTrue(run.errors)
        self.assertFalse(Offer.objects.get(source_code='002').available)
        self.assertTrue(Offer.objects.get(source_code='001').available)
        self.assertEqual(AuditEvent.objects.get(event='import.applied').details['excluded_rows'], [3])

    @patch('inventory.import_service.parse_xls')
    def test_large_price_change_quarantines_only_offer(self, parser):
        from .models import PriceQuarantine
        SourceMatch.objects.create(source=self.source, source_code='002', product=self.old)
        row = dict(self.row, sku='002', purchase_price=Decimal('151'))
        parser.return_value = ([row], [], 0)
        run, _ = stage_xls(self.source, b'large-price-change')
        apply_snapshot(run.pk)
        offer = Offer.objects.get(source_code='002')
        self.assertFalse(offer.available)
        self.assertEqual(offer.price, Decimal('151'))
        self.assertEqual(PriceQuarantine.objects.get(offer=offer).reference_price, Decimal('100'))

    @patch('inventory.import_service.parse_xls')
    def test_staff_can_confirm_threshold_override_without_changing_source_settings(self, parser):
        from .models import AuditEvent
        SourceMatch.objects.create(source=self.source, source_code='002', product=self.old)
        parser.return_value = ([dict(self.row, sku='002', purchase_price=Decimal('151'))], [], 0)
        run, _ = stage_xls(self.source, b'large-price-confirmed')
        self.client.force_login(get_user_model().objects.create_superuser('reviewer', password='test-password'))
        url = reverse('admin:inventory_importrun_changelist')
        data = {'action': 'apply_after_threshold_review', '_selected_action': [str(run.pk)]}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '151')
        self.assertEqual(response.context['summary']['changed_count'], 1)
        self.assertEqual(Offer.objects.get(source_code='002').price, Decimal('100'))
        data['confirm_threshold_override'] = '1'
        self.assertEqual(self.client.post(url, data).status_code, 302)
        changed_offer = Offer.objects.get(source_code='002')
        self.assertEqual(changed_offer.price, Decimal('151'))
        self.assertFalse(changed_offer.available)
        self.assertTrue(changed_offer.quarantine.pending)
        self.source.refresh_from_db()
        self.assertEqual(self.source.price_change_limit, Decimal('.5'))
        self.assertTrue(AuditEvent.objects.get(event='import.applied').details['threshold_override'])

    def test_configured_csv_and_template_version(self):
        template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
                    encoding='cp1251', columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3},
                    stock_values={'есть': 'available'}, range_lower_bound=True)
        data = 'код;имя;цена;остаток\n001;Товар;12,50;10+\n'.encode('cp1251')
        run, created = stage_configured(self.source, template, data)
        self.assertTrue(created)
        self.assertEqual(run.errors, [])
        self.assertEqual(run.rows[0]['sku'], '001')
        self.assertEqual(run.rows[0]['stock'], '10')
        self.assertFalse(stage_configured(self.source, template, data)[1])
        template.range_lower_bound = False
        template.save()
        second, created = stage_configured(self.source, template, data)
        self.assertTrue(created)
        self.assertIsNone(second.rows[0]['stock'])

    def test_explicit_price_format_parses_thousands_and_rejects_bad_grouping(self):
        SourceMatch.objects.create(source=self.source, source_code='001', product=self.product)
        self.source.row_change_limit = Decimal('1')
        self.source.save()
        template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
                    columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3},
                    price_decimal_separator='.', price_thousands_separator=',')
        content = b'code;name;price;stock\n001;test;1,234.56;3\n'
        run, _ = stage_configured(self.source, template, content)
        self.assertEqual(run.errors, [])
        apply_snapshot(run.pk)
        self.assertEqual(Offer.objects.get(source=self.source, source_code='001').price, Decimal('1234.56'))
        bad, _ = stage_configured(self.source, template, content.replace(b'1,234.56', b'12,34.56'))
        self.assertEqual(bad.status, 'error')
        with self.assertRaises(ValueError):
            apply_snapshot(bad.pk)
        self.assertEqual(Offer.objects.get(source=self.source, source_code='001').price, Decimal('1234.56'))
        template.price_decimal_separator = ','
        template.price_thousands_separator = 'space'
        template.save()
        space, _ = stage_configured(self.source, template, content.replace(b'1,234.56', '1\u00a0234,56'.encode()))
        self.assertEqual(space.errors, [])
        self.assertEqual(Decimal(space.rows[0]['purchase_price']), Decimal('1234.56'))

    def test_header_change_blocks_staging_and_incomplete_guard_blocks_auto(self):
        template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
                    columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3},
                    expected_headers={'0': 'code', '1': 'name', '2': 'price', '3': 'stock'})
        data = b'code;name;price;stock\n001;test;100;2\n'
        good, _ = stage_configured(self.source, template, data)
        self.assertTrue(good.auto_safe_structure)
        self.assertFalse(can_auto_apply(good))
        template.activated_fingerprint = good.template_fingerprint
        template.save()
        good.refresh_from_db()
        self.assertTrue(can_auto_apply(good))
        bad, _ = stage_configured(self.source, template, data.replace(b'price', b'changed'))
        self.assertEqual(bad.status, 'error')
        self.assertTrue(Offer.objects.get(source_code='002').available)
        template.expected_headers = {'0': 'code'}
        template.save()
        good.refresh_from_db()
        self.assertFalse(can_auto_apply(good))
        incomplete, _ = stage_configured(self.source, template, data)
        self.assertFalse(incomplete.auto_safe_structure)

    def test_group_headers_and_multiple_header_rows_are_explicitly_configurable(self):
        template = SourceTemplate.objects.create(source=self.source, name='Многострочный XLS', version=1, file_type='csv',
                    first_row=4, category_header_rows=True, columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3},
                    expected_headers={'1:0': 'Код', '1:1': 'Наименование', '3:2': 'Цена', '3:3': 'Остаток'})
        content = 'Код;Наименование;;\n;;;;\n;;Цена;Остаток\n;Холодильники;;\n001;Товар;100;2\n'.encode()
        run, _ = stage_configured(self.source, template, content)
        self.assertEqual(run.errors, [])
        self.assertTrue(run.auto_safe_structure)
        self.assertEqual(len(run.rows), 1)
        self.assertEqual(run.rows[0]['source_category'], 'Холодильники')
        bad, _ = stage_configured(self.source, template, content.replace('Цена'.encode(), 'Другая'.encode()))
        self.assertEqual(bad.status, 'error')

    def test_explicit_composite_key_disambiguates_repeated_supplier_code(self):
        self.source.row_change_limit = Decimal('1')
        self.source.save()
        template = SourceTemplate.objects.create(source=self.source, name='Составной', version=1, file_type='csv',
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'article': 4},
            source_key_columns=[0, 4], default_manufacturer='A',
            expected_headers={'0':'code', '1':'name', '2':'price', '3':'stock', '4':'article'})
        content = b'code;name;price;stock;article\n001;first;100;2;001\n001;second;110;3;002\n'
        run, _ = stage_configured(self.source, template, content)
        self.assertEqual(run.errors, [])
        self.assertTrue(run.auto_safe_structure)
        self.assertEqual([row['sku'] for row in run.rows], ['["001","001"]', '["001","002"]'])
        apply_snapshot(run.pk)
        self.assertEqual(Offer.objects.get(source_code='["001","001"]').product, self.product)
        self.assertEqual(Offer.objects.get(source_code='["001","002"]').product, self.old)
        missing, _ = stage_configured(self.source, template, content.replace(b';002\n', b';\n'))
        self.assertEqual(missing.status, 'error')
        self.assertTrue(any('Составной ключ' in error['error'] for error in missing.errors))

    @patch('inventory.import_service.download_https')
    def test_identical_url_only_refreshes_current_applied_snapshot(self, download):
        template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
                    columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        self.source.url = 'https://example.test/price.csv'
        self.source.url_template = template
        self.source.allowed_hosts = ['example.test']
        self.source.save()
        SourceMatch.objects.create(source=self.source, source_code='001', product=self.product)
        download.return_value = b'code;name;price;stock\n001;test;100;2\n'
        run, _ = check_url(self.source)
        self.source.refresh_from_db()
        self.assertIsNone(self.source.last_successful_url_check)
        apply_snapshot(run.pk)
        check_url(self.source)
        self.source.refresh_from_db()
        self.assertIsNotNone(self.source.last_successful_url_check)
        old_content = download.return_value
        download.return_value = old_content.replace(b'100;2', b'110;2')
        newer, _ = check_url(self.source)
        apply_snapshot(newer.pk, override_thresholds=True)
        self.source.refresh_from_db()
        self.assertIsNone(self.source.last_successful_url_check)
        download.return_value = old_content
        with self.assertRaisesRegex(ValueError, 'ранее применённый прайс'):
            check_url(self.source)
        self.source.refresh_from_db()
        self.assertIsNone(self.source.last_successful_url_check)
        self.assertEqual(Offer.objects.get(source=self.source, source_code='001').price, Decimal('110'))

    @patch('inventory.import_service.download_https')
    def test_repeated_delta_url_does_not_refresh_other_stale_offers(self, download):
        from datetime import timedelta
        from django.utils import timezone
        from .sales import offer_is_fresh
        template = SourceTemplate.objects.create(source=self.source, name='Delta', version=1, file_type='csv', mode='delta',
                    columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'operation': 4})
        self.source.url = 'https://example.test/price.csv'
        self.source.url_template = template
        self.source.allowed_hosts = ['example.test']
        self.source.max_age_hours = 1
        self.source.save()
        SourceMatch.objects.create(source=self.source, source_code='001', product=self.product)
        stale = Offer.objects.get(source_code='002')
        Offer.objects.filter(pk=stale.pk).update(updated_at=timezone.now() - timedelta(hours=2))
        download.return_value = b'code;name;price;stock;op\n001;test;100;2;update\n'
        run, _ = check_url(self.source)
        apply_snapshot(run.pk)
        check_url(self.source)
        self.source.refresh_from_db()
        stale.refresh_from_db()
        self.assertIsNone(self.source.last_successful_url_check)
        self.assertFalse(offer_is_fresh(stale, timezone.now()))

    def test_exact_brand_article_and_conflicting_gtin(self):
        self.product.gtin = '0012345678905'
        self.product.save()
        template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
                    default_manufacturer='a', columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'gtin': 4})
        data = b'code;name;price;stock;gtin\n001;test;100;2;999\n'
        run, _ = stage_configured(self.source, template, data)
        with self.assertRaisesRegex(ValueError, 'GTIN'):
            apply_snapshot(run.pk)
        with self.assertRaisesRegex(ValueError, 'GTIN'):
            apply_snapshot(run.pk, override_thresholds=True)
        self.assertTrue(Offer.objects.get(source_code='002').available)
        other, _ = stage_configured(self.source, template, data.replace(b'999', b'0012345678905'))
        apply_snapshot(other.pk)
        self.assertEqual(Offer.objects.get(source_code='001').product_id, self.product.pk)

    def test_confirmed_source_mapping_blocks_explicit_identifier_conflicts(self):
        SourceMatch.objects.create(source=self.source, source_code='supplier-code', product=self.product)
        template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
                    columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'article': 4, 'manufacturer': 5})
        data = b'code;name;price;stock;article;brand\nsupplier-code;test;100;2;DIFFERENT;A\n'
        run, _ = stage_configured(self.source, template, data)
        with self.assertRaisesRegex(ValueError, 'артикула'):
            apply_snapshot(run.pk)
        self.assertTrue(Offer.objects.get(source_code='002').available)

    def test_explicit_delta_deletes_only_named_rows(self):
        self.source.row_change_limit = Decimal('1')
        self.source.save()
        SourceMatch.objects.create(source=self.source, source_code='001', product=self.product)
        Offer.objects.create(source=self.source, product=self.product, source_code='001', price=100, quantity=3)
        template = SourceTemplate.objects.create(source=self.source, name='delta', version=1, file_type='csv', mode='delta',
                    delete_values=['delete'], columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'operation': 4})
        data = b'code;name;price;stock;op\n002;;;;delete\n'
        run, _ = stage_configured(self.source, template, data)
        self.assertEqual(run.errors, [])
        apply_snapshot(run.pk)
        self.assertFalse(Offer.objects.get(source_code='002').available)
        self.assertTrue(Offer.objects.get(source_code='001').available)

    def test_multiple_price_columns_choose_cheapest_available_variant(self):
        SourceMatch.objects.create(source=self.source, source_code='001', product=self.product)
        self.source.row_change_limit = Decimal('1')
        self.source.save()
        template = SourceTemplate.objects.create(source=self.source, name='Варианты', version=1, file_type='csv',
                    columns={'sku': 0, 'name': 1}, price_variants=[{'name': 'A', 'price': 2, 'stock': 3},
                                                                  {'name': 'B', 'price': 4, 'stock': 5}])
        data = b'code;name;price1;stock1;price2;stock2\n001;test;90;0;100;3\n'
        run, _ = stage_configured(self.source, template, data)
        self.assertEqual(run.errors, [])
        apply_snapshot(run.pk)
        profile = PriceProfile.objects.create(name='Профиль')
        profile.allowed_sources.add(self.source)
        line = publish_profile(profile.pk).lines.get()
        self.assertEqual(line.offer.variant, 'B')
        self.assertEqual(line.purchase_base, Decimal('100'))
        restocked, _ = stage_configured(self.source, template, data.replace(b';90;0;', b';90;1;'))
        self.assertEqual(restocked.errors, [])
        apply_snapshot(restocked.pk)
        line = publish_profile(profile.pk).lines.get()
        self.assertEqual(line.offer.variant, 'A')
        self.assertEqual(line.purchase_base, Decimal('90'))

    def test_unavailable_variant_without_price_does_not_block_other_variant(self):
        SourceMatch.objects.create(source=self.source, source_code='001', product=self.product)
        self.source.row_change_limit = Decimal('1')
        self.source.save()
        template = SourceTemplate.objects.create(source=self.source, name='Варианты', version=1, file_type='csv',
                    columns={'sku': 0, 'name': 1}, price_variants=[{'name': 'A', 'price': 2, 'stock': 3},
                                                                  {'name': 'B', 'price': 4, 'stock': 5}])
        data = b'code;name;price1;stock1;price2;stock2\n001;test;;0;100;3\n'
        run, _ = stage_configured(self.source, template, data)
        self.assertEqual(run.errors, [])
        apply_snapshot(run.pk)
        publication = publish_profile(PriceProfile.objects.create(name='P').pk)
        self.assertEqual(publication.lines.get().offer.variant, 'B')
        missing_price, _ = stage_configured(self.source, template, data.replace(b';;0;', b';;2;'))
        self.assertEqual(missing_price.status, 'error')
        with self.assertRaises(ValueError):
            apply_snapshot(missing_price.pk)
        self.assertTrue(Offer.objects.get(source=self.source, source_code='001', variant='B').available)

    def test_trusted_source_can_create_new_card_only_when_enabled(self):
        template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
                   default_manufacturer='BRAND', columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        run, _ = stage_configured(self.source, template, b'code;name;price;stock\n00123;new;100;1\n')
        with self.assertRaisesRegex(ValueError, 'соответствий'):
            apply_snapshot(run.pk)
        self.source.trusted_auto_create = True
        self.source.save()
        apply_snapshot(run.pk)
        created = SourceMatch.objects.get(source=self.source, source_code='00123').product
        self.assertEqual(created.article, '00123')


class PublicationOrderTests(TestCase):
    def setUp(self):
        self.source = Source.objects.create(name='Прайс', supplier='Компания')
        self.product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        self.offer = Offer.objects.create(source=self.source, product=self.product, source_code='001', price=100, quantity=3)
        self.profile = PriceProfile.objects.create(name='Опт', markup=Decimal('.15'))
        self.org = Organisation.objects.create(name='Покупатель', profile=self.profile)

    def test_staff_cannot_modify_published_snapshot_parameters(self):
        publication = publish_profile(self.profile.pk)
        self.client.force_login(get_user_model().objects.create_superuser('publisher', password='test-password'))
        url = reverse('admin:inventory_publication_change', args=[publication.pk])
        response = self.client.post(url, {'sale_vat': '0.99', 'currency': 'USD',
                                         'minimum_margin': '0.9', 'rounding_step': '5', '_save': 'Save'})
        self.assertEqual(response.status_code, 302)
        publication.refresh_from_db()
        self.profile.refresh_from_db()
        self.assertEqual(publication.currency, 'BYN')
        self.assertEqual(publication.sale_vat, self.profile.sale_vat)
        self.assertEqual(publication.minimum_margin, self.profile.minimum_margin)
        self.assertEqual(publication.rounding_step, self.profile.rounding_step)

    def test_fractional_pack_size_can_be_added_and_edited_using_displayed_values(self):
        import re
        self.offer.pack_size = Decimal('0.5')
        self.offer.save()
        publication = publish_profile(self.profile.pk)
        line = publication.lines.get()
        user = get_user_model().objects.create_user('fractional-buyer', password='test-password')
        self.org.users.add(user)
        self.client.force_login(user)
        catalog = self.client.get(reverse('buyer_catalog', args=[self.org.pk])).content.decode()
        default = re.search(r'name="quantity" value="([^"]+)"', catalog).group(1)
        self.assertEqual(Decimal(default), Decimal('.5'))
        self.assertEqual(self.client.post(reverse('buyer_add', args=[self.org.pk, line.pk]),
                                         {'quantity': default}).status_code, 302)
        cart_url = reverse('buyer_cart', args=[self.org.pk])
        cart = self.client.get(cart_url).content.decode()
        displayed = re.search(r'name="quantity" value="([^"]+)"', cart).group(1)
        self.assertEqual(Decimal(displayed), Decimal('.5'))
        self.assertEqual(self.client.post(cart_url, {'update_quantity': line.pk, 'quantity': displayed}).status_code, 302)

    def test_fractional_quantity_with_comma_is_preserved_in_order(self):
        self.offer.pack_size = Decimal('.5')
        self.offer.save()
        line = publish_profile(self.profile.pk).lines.get()
        user = get_user_model().objects.create_user('comma-buyer', password='test-password')
        self.org.users.add(user)
        self.client.force_login(user)
        self.assertEqual(self.client.post(reverse('buyer_add', args=[self.org.pk, line.pk]),
                                         {'quantity': '0,5'}).status_code, 302)
        cart_url = reverse('buyer_cart', args=[self.org.pk])
        self.assertEqual(self.client.post(cart_url, {'update_quantity': line.pk, 'quantity': '1,5'}).status_code, 302)
        self.assertEqual(self.client.post(cart_url, {'address': 'Адрес', 'contact': 'Контакт'}).status_code, 302)
        order = CustomerOrder.objects.get(organisation=self.org)
        self.assertEqual(order.lines.get().quantity, Decimal('1.5'))
        self.assertEqual(order.total, Decimal('172.50'))

    def test_cart_shows_new_pack_size_and_allows_quantity_correction(self):
        old = publish_profile(self.profile.pk)
        old_line = old.lines.get()
        user = get_user_model().objects.create_user('pack-buyer', password='test-password')
        self.org.users.add(user)
        self.client.force_login(user)
        self.client.post(reverse('buyer_add', args=[self.org.pk, old_line.pk]), {'quantity': '2'})
        self.offer.pack_size = Decimal('3')
        self.offer.quantity = Decimal('6')
        self.offer.save()
        latest = publish_profile(self.profile.pk)
        url = reverse('buyer_cart', args=[self.org.pk])
        page = self.client.post(url, {'accept_changes': '1'})
        self.assertContains(page, 'новая кратность 3')
        self.assertContains(page, 'измените количество')
        self.assertEqual(self.client.post(url, {'update_quantity': old_line.pk, 'quantity': '3'}).status_code, 302)
        self.assertEqual(self.client.post(url, {'accept_changes': '1'}).status_code, 302)
        self.assertEqual(self.client.post(url, {'address': 'Адрес', 'contact': 'Контакт'}).status_code, 302)
        order = CustomerOrder.objects.get(organisation=self.org)
        self.assertEqual(order.publication, latest)
        self.assertEqual(order.lines.get().quantity, Decimal('3'))

    def test_publication_order_and_idempotency(self):
        publication = publish_profile(self.profile.pk)
        line = publication.lines.get()
        self.assertEqual(line.price, Decimal('115'))
        order = place_order(self.org, publication.pk, 'key', 'Минск, адрес', 'Контакт', '', {line.pk: Decimal('2')})
        again = place_order(self.org, publication.pk, 'key', '', '', '', {})
        self.assertEqual(order.pk, again.pk)
        self.assertEqual(order.total, Decimal('230'))
        self.assertEqual(CustomerOrder.objects.count(), 1)

    def test_staff_order_export_includes_delivery_comment_and_stored_total_as_data(self):
        from io import BytesIO
        from openpyxl import load_workbook
        publication = publish_profile(self.profile.pk)
        line = publication.lines.get()
        order = place_order(self.org, publication.pk, 'export', '=Адрес', 'Контакт', '=Комментарий',
                            {line.pk: Decimal('2')})
        self.client.force_login(get_user_model().objects.create_superuser('staff', password='test-password'))
        response = self.client.post(reverse('admin:inventory_customerorder_changelist'),
                                    {'action': 'export_orders', '_selected_action': [str(order.pk)]})
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content), data_only=False).active
        headers = [cell.value for cell in sheet[1]]
        columns = {name: index + 1 for index, name in enumerate(headers)}
        self.assertEqual(sheet.cell(2, columns['Комментарий к доставке']).value, '=Комментарий')
        self.assertEqual(sheet.cell(2, columns['Комментарий к доставке']).data_type, 's')
        self.assertEqual(sheet.cell(2, columns['Адрес']).data_type, 's')
        self.assertEqual(sheet.cell(2, columns['Итого заказа (повтор)']).value, 230)
        self.assertEqual(sheet.cell(2, columns['Выпуск']).value, publication.pk)
        self.assertIsNotNone(sheet.cell(2, columns['Дата заказа (Минск)']).value)

    def test_new_publication_requires_confirmation(self):
        old = publish_profile(self.profile.pk)
        line = old.lines.get()
        publish_profile(self.profile.pk)
        with self.assertRaisesRegex(ValueError, 'подтверждение'):
            place_order(self.org, old.pk, 'key', 'Адрес', 'Контакт', '', {line.pk: Decimal('1')})
        self.assertEqual(CustomerOrder.objects.count(), 0)

    def test_changed_offer_is_rejected(self):
        publication = publish_profile(self.profile.pk)
        line = publication.lines.get()
        self.offer.quantity = 0
        self.offer.save()
        with self.assertRaisesRegex(ValueError, 'изменились'):
            place_order(self.org, publication.pk, 'key', 'Адрес', 'Контакт', '', {line.pk: Decimal('1')})

    def test_quantity_must_match_pack_size(self):
        self.offer.pack_size = Decimal('2')
        self.offer.save()
        publication = publish_profile(self.profile.pk)
        line = publication.lines.get()
        with self.assertRaisesRegex(ValueError, 'количество'):
            place_order(self.org, publication.pk, 'key', 'Адрес', 'Контакт', '', {line.pk: Decimal('1')})
        order = place_order(self.org, publication.pk, 'key', 'Адрес', 'Контакт', '', {line.pk: Decimal('2')})
        self.assertEqual(order.total, Decimal('230'))

    def test_customer_cannot_view_other_organisation_or_order(self):
        user = get_user_model().objects.create_user('buyer', password='test-password')
        own = Organisation.objects.create(name='Своя', profile=self.profile)
        own.users.add(user)
        publication = publish_profile(self.profile.pk)
        line = publication.lines.get()
        order = place_order(self.org, publication.pk, 'key', 'Адрес', 'Контакт', '', {line.pk: Decimal('1')})
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse('buyer_catalog', args=[self.org.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('buyer_order', args=[own.pk, order.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('buyer_catalog', args=[own.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('buyer_download', args=[own.pk])).status_code, 200)

    def test_draft_does_not_change_customer_snapshot(self):
        published = publish_profile(self.profile.pk)
        draft = prepare_profile(self.profile.pk)
        self.assertEqual(self.profile.publications.filter(status='published').get().pk, published.pk)
        publish_draft(draft.pk)
        self.assertEqual(self.profile.publications.filter(status='published').count(), 2)

    def test_cart_displays_and_requires_acceptance_of_new_price(self):
        user = get_user_model().objects.create_user('buyer', password='test-password')
        self.org.users.add(user)
        initial = publish_profile(self.profile.pk)
        line = initial.lines.get()
        self.client.force_login(user)
        self.client.post(reverse('buyer_add', args=[self.org.pk, line.pk]), {'quantity': '1'})
        self.offer.price = Decimal('120')
        self.offer.save()
        latest = publish_profile(self.profile.pk)
        cart_url = reverse('buyer_cart', args=[self.org.pk])
        page = self.client.get(cart_url)
        self.assertContains(page, 'Прайс изменился')
        self.assertContains(page, '138')
        self.client.post(cart_url, {'accept_changes': '1'})
        response = self.client.post(cart_url, {'address': 'Новый адрес', 'contact': 'Контакт'})
        self.assertEqual(response.status_code, 302)
        order = CustomerOrder.objects.get()
        self.assertEqual(order.publication, latest)
        self.assertEqual(order.address, 'Новый адрес')
        self.assertEqual(order.total, Decimal('138'))

    def test_adding_after_publication_keeps_existing_cart_until_confirmation(self):
        user = get_user_model().objects.create_user('buyer', password='test-password')
        self.org.users.add(user)
        second = Product.objects.create(code='002', manufacturer='A', article='002', name='Другой товар')
        Offer.objects.create(source=self.source, product=second, source_code='002', price=50, quantity=3)
        initial = publish_profile(self.profile.pk)
        old_line = initial.lines.get(product=self.product)
        self.client.force_login(user)
        self.client.post(reverse('buyer_add', args=[self.org.pk, old_line.pk]), {'quantity': '1'})
        latest = publish_profile(self.profile.pk)
        new_line = latest.lines.get(product=second)
        response = self.client.post(reverse('buyer_add', args=[self.org.pk, new_line.pk]), {'quantity': '1'}, follow=True)
        self.assertContains(response, 'Проверьте корзину')
        cart = self.client.session['cart'][str(self.org.pk)]
        self.assertEqual(cart['publication'], initial.pk)
        self.assertEqual(list(cart['items']), [str(old_line.pk)])
        self.client.post(reverse('buyer_cart', args=[self.org.pk]), {'accept_changes': '1'})
        self.client.post(reverse('buyer_add', args=[self.org.pk, new_line.pk]), {'quantity': '1'})
        cart = self.client.session['cart'][str(self.org.pk)]
        self.assertEqual(cart['publication'], latest.pk)
        self.assertEqual(len(cart['items']), 2)

    def test_customer_can_reduce_quantity_after_stock_decreases(self):
        user = get_user_model().objects.create_user('buyer', password='test-password')
        self.org.users.add(user)
        initial = publish_profile(self.profile.pk)
        old_line = initial.lines.get()
        self.client.force_login(user)
        self.client.post(reverse('buyer_add', args=[self.org.pk, old_line.pk]), {'quantity': '3'})
        self.offer.quantity = 1
        self.offer.save()
        latest = publish_profile(self.profile.pk)
        url = reverse('buyer_cart', args=[self.org.pk])
        refused = self.client.post(url, {'accept_changes': '1'})
        self.assertContains(refused, 'количество уменьшилось')
        invalid = self.client.post(url, {'update_quantity': str(old_line.pk), 'quantity': '2'})
        self.assertContains(invalid, 'Некорректное количество')
        self.assertEqual(self.client.post(url, {'update_quantity': str(old_line.pk), 'quantity': '1'}).status_code, 302)
        self.assertEqual(self.client.post(url, {'accept_changes': '1'}).status_code, 302)
        missing_address = self.client.post(url, {'address': '', 'contact': 'Контакт покупателя'})
        self.assertContains(missing_address, 'Контакт покупателя')
        self.assertFalse(CustomerOrder.objects.exists())
        self.assertEqual(self.client.post(url, {'address': 'Новый адрес', 'contact': 'Контакт покупателя'}).status_code, 302)
        order = CustomerOrder.objects.get()
        self.assertEqual(order.publication, latest)
        self.assertEqual(order.lines.get().quantity, Decimal('1'))

    def test_checkout_replay_returns_same_order_and_stale_cart_form_is_rejected(self):
        user = get_user_model().objects.create_user('buyer', password='test-password')
        self.org.users.add(user)
        publication = publish_profile(self.profile.pk)
        line = publication.lines.get()
        self.client.force_login(user)
        self.client.post(reverse('buyer_add', args=[self.org.pk, line.pk]), {'quantity': '1'})
        old_key = self.client.session['cart'][str(self.org.pk)]['key']
        url = reverse('buyer_cart', args=[self.org.pk])
        self.client.post(url, {'update_quantity': str(line.pk), 'quantity': '2'})
        new_key = self.client.session['cart'][str(self.org.pk)]['key']
        self.assertNotEqual(old_key, new_key)
        form = {'idempotency_key': old_key, 'address': 'Адрес', 'contact': 'Контакт'}
        self.assertEqual(self.client.post(url, form).status_code, 409)
        self.assertFalse(CustomerOrder.objects.exists())
        form['idempotency_key'] = new_key
        first = self.client.post(url, form)
        second = self.client.post(url, form)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(first.url, second.url)
        self.assertEqual(CustomerOrder.objects.count(), 1)
        self.client.post(reverse('buyer_add', args=[self.org.pk, line.pk]), {'quantity': '1'})
        current_cart = self.client.session['cart'][str(self.org.pk)]
        self.assertEqual(self.client.post(url, form).url, first.url)
        self.assertEqual(self.client.session['cart'][str(self.org.pk)], current_cart)


class RegistrationTests(TestCase):
    def test_reviewed_registration_cannot_reactivate_a_disabled_buyer(self):
        from .models import AuditEvent, RegistrationRequest
        user = get_user_model().objects.create_user('requester', password='test-password', is_active=False)
        profile = PriceProfile.objects.create(name='Профиль')
        organisation = Organisation.objects.create(name='Покупатель', profile=profile)
        organisation.users.add(user)
        registration = RegistrationRequest.objects.create(user=user, organisation_name=organisation.name)
        staff = get_user_model().objects.create_superuser('approver', password='test-password')
        self.client.force_login(staff)
        url = reverse('admin:inventory_registrationrequest_changelist')
        action = {'action': 'approve', '_selected_action': str(registration.pk)}
        self.assertEqual(self.client.post(url, action).status_code, 302)
        user.refresh_from_db(); registration.refresh_from_db()
        self.assertTrue(user.is_active)
        reviewed_at = registration.reviewed_at
        self.assertEqual(AuditEvent.objects.filter(event='registration.approved', actor=staff).count(), 1)
        user.is_active = False
        user.save(update_fields=['is_active'])
        self.assertEqual(self.client.post(url, action).status_code, 302)
        user.refresh_from_db(); registration.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertEqual(registration.reviewed_at, reviewed_at)
        self.assertEqual(AuditEvent.objects.filter(event='registration.approved', actor=staff).count(), 1)
        self.assertFalse(self.client.login(username='requester', password='test-password'))

    def test_registration_is_inactive_until_review(self):
        response = self.client.post(reverse('buyer_register'), {'username': 'newbuyer',
            'email': 'buyer@example.test', 'organisation_name': 'Компания',
            'password1': 'long-enough-pass-123', 'password2': 'long-enough-pass-123'})
        self.assertEqual(response.status_code, 200)
        user = get_user_model().objects.get(username='newbuyer')
        self.assertFalse(user.is_active)
        self.assertEqual(user.registrationrequest.organisation_name, 'Компания')
        self.assertFalse(self.client.login(username='newbuyer', password='long-enough-pass-123'))

    @override_settings(ROOT_URLCONF='portal.public_urls')
    def test_public_urls_do_not_expose_admin(self):
        self.assertEqual(self.client.get('/admin/').status_code, 404)
        self.assertEqual(self.client.get('/').status_code, 404)
        self.assertEqual(self.client.get('/backup/').status_code, 404)
        self.assertEqual(self.client.post('/backup/upload/').status_code, 404)
        self.assertEqual(self.client.get('/buyer/login/').status_code, 200)

    def test_backup_page_restricted_to_superuser(self):
        staff = get_user_model().objects.create_user('employee', password='test-password', is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse('staff_backups')).status_code, 403)
        self.client.force_login(get_user_model().objects.create_superuser('admin2', password='test-password'))
        self.assertEqual(self.client.get(reverse('staff_backups')).status_code, 200)


class WorkerRecoveryTests(TestCase):
    def test_source_interval_schedules_once_per_slot_and_keeps_daily_sources(self):
        from datetime import datetime, timedelta, time as wall_time, timezone as utc
        from inventory.management.commands.b2b_worker import tick
        now = datetime(2026, 12, 3, 10, 5, tzinfo=utc.utc)
        hourly = Source.objects.create(name='Часто', supplier='S', url='https://example.test/a.xlsx',
                                       poll_interval_minutes=60, scheduled_time=wall_time(0, 0))
        daily = Source.objects.create(name='Ежедневно', supplier='S', url='https://example.test/b.xlsx',
                                      scheduled_time=wall_time(0, 0))
        Source.objects.create(name='Без ссылки', supplier='S', poll_interval_minutes=60)
        run = type('Run', (), {'status': 'applied'})()
        with patch('inventory.management.commands.b2b_worker.check_url', return_value=(run, False)):
            for moment in (now, now, now + timedelta(minutes=10), now + timedelta(minutes=60)):
                tick(moment)
        self.assertEqual(SourceJob.objects.filter(source=hourly).count(), 2)
        self.assertEqual(SourceJob.objects.filter(source=daily).count(), 1)
        self.assertEqual(SourceJob.objects.count(), 3)

    def test_mail_interval_checks_current_slot_once_and_keeps_daily_schedule(self):
        from datetime import datetime, timedelta, time as wall_time, timezone as utc
        from inventory.management.commands.b2b_worker import tick
        now = datetime(2026, 12, 3, 10, 5, tzinfo=utc.utc)
        interval = Mailbox.objects.create(name='Часто', host='imap.example.test', username='u',
                                          password_env='B2B_IMAP_TEST', poll_interval_minutes=60,
                                          scheduled_time=wall_time(0, 0))
        daily = Mailbox.objects.create(name='Ежедневно', host='imap.example.test', username='u',
                                       password_env='B2B_IMAP_TEST', scheduled_time=wall_time(0, 0))
        with patch('inventory.management.commands.b2b_worker.poll_mailbox', return_value=0):
            for moment in (now, now, now + timedelta(minutes=10), now + timedelta(minutes=60)):
                tick(moment)
        self.assertEqual(MailJob.objects.filter(mailbox=interval).count(), 2)
        self.assertEqual(MailJob.objects.filter(mailbox=daily).count(), 1)

    def test_new_mailbox_form_suggests_hourly_polling_and_validates_interval(self):
        self.client.force_login(get_user_model().objects.create_superuser('mail-admin', password='test-password'))
        response = self.client.get(reverse('admin:inventory_mailbox_add'))
        self.assertEqual(response.context['adminform'].form['poll_interval_minutes'].value(), 60)
        response = self.client.post(reverse('admin:inventory_mailbox_add'), {
            'name': 'Почта', 'host': 'imap.example.test', 'port': '993', 'username': 'u',
            'password_env': 'B2B_IMAP_TEST', 'folder': 'INBOX', 'active': 'on', 'poll_interval_minutes': '1'})
        self.assertContains(response, '5')
        self.assertFalse(Mailbox.objects.filter(name='Почта').exists())

    def test_only_staff_with_change_permission_can_retry_failed_jobs(self):
        from django.contrib.auth.models import Permission
        from django.utils import timezone
        source = Source.objects.create(name='Поставщик', supplier='S')
        job = SourceJob.objects.create(source=source, scheduled_for=timezone.now(), status='failed', attempts=3)
        staff = get_user_model().objects.create_user('job-viewer', password='test-password', is_staff=True)
        staff.user_permissions.add(Permission.objects.get(content_type__app_label='inventory', codename='view_sourcejob'))
        self.client.force_login(staff)
        url = reverse('admin:inventory_sourcejob_changelist')
        action = {'action': 'retry_failed', '_selected_action': str(job.pk)}
        self.client.post(url, action)
        job.refresh_from_db()
        self.assertEqual((job.status, job.attempts), ('failed', 3))
        staff.user_permissions.add(Permission.objects.get(content_type__app_label='inventory', codename='change_sourcejob'))
        self.client.force_login(staff)
        self.assertEqual(self.client.post(url, action).status_code, 302)
        job.refresh_from_db()
        self.assertEqual((job.status, job.attempts), ('pending', 0))

    def test_worker_records_old_snapshot_for_review_without_retries(self):
        from django.utils import timezone
        from inventory.import_service import StaleSnapshotError
        from inventory.management.commands.b2b_worker import tick
        now = timezone.now()
        source = Source.objects.create(name='Поставщик', supplier='S')
        job = SourceJob.objects.create(source=source, scheduled_for=now)
        with patch('inventory.management.commands.b2b_worker.check_url', side_effect=StaleSnapshotError('old')):
            tick(now)
        job.refresh_from_db()
        self.assertEqual((job.status, job.attempts), ('failed', 1))
        self.assertIn('старую версию', job.error)

    def test_worker_skips_disabled_settings_and_does_not_run_future_jobs(self):
        from datetime import timedelta
        from django.utils import timezone
        from inventory.management.commands.b2b_worker import tick
        now = timezone.now()
        source = Source.objects.create(name='Отключённый', supplier='S', active=False)
        mailbox = Mailbox.objects.create(name='Отключённый', host='imap.example.test', username='u',
                                         password_env='B2B_IMAP_TEST', active=False)
        profile = PriceProfile.objects.create(name='Ручная публикация', auto_publish=False)
        source_job = SourceJob.objects.create(source=source, scheduled_for=now)
        mail_job = MailJob.objects.create(mailbox=mailbox, scheduled_for=now)
        publish_job = PublicationJob.objects.create(profile=profile, scheduled_for=now)
        future_source = Source.objects.create(name='Будущий', supplier='S')
        future = SourceJob.objects.create(source=future_source, scheduled_for=now + timedelta(hours=1))
        with patch('inventory.management.commands.b2b_worker.check_url') as fetch, \
             patch('inventory.management.commands.b2b_worker.poll_mailbox') as poll, \
             patch('inventory.management.commands.b2b_worker.publish_profile') as publish:
            tick(now)
            fetch.assert_not_called(); poll.assert_not_called(); publish.assert_not_called()
        for job in (source_job, mail_job, publish_job):
            job.refresh_from_db()
            self.assertEqual(job.status, 'skipped')
            self.assertIn('отключ', job.error.lower())
        future.refresh_from_db()
        self.assertEqual(future.status, 'pending')

    def test_delivery_waits_for_queued_publication_of_its_profile(self):
        from datetime import timedelta
        from django.utils import timezone
        from inventory.management.commands.b2b_worker import MINSK, tick
        now = timezone.now()
        scheduled = now.astimezone(MINSK).time().replace(tzinfo=None, microsecond=0)
        source = Source.objects.create(name='S', supplier='S')
        product = Product.objects.create(code='P', manufacturer='A', article='P', name='P')
        Offer.objects.create(source=source, product=product, source_code='P', price=100, quantity=1)
        first_profile = PriceProfile.objects.create(name='First', auto_publish=True)
        profile = PriceProfile.objects.create(name='P', auto_publish=True)
        publish_profile(profile.pk)
        org = Organisation.objects.create(name='O', profile=profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment', scheduled_time=scheduled)
        PublicationJob.objects.create(profile=first_profile, scheduled_for=now-timedelta(seconds=2))
        PublicationJob.objects.create(profile=profile, scheduled_for=now-timedelta(seconds=1))
        with patch('inventory.management.commands.b2b_worker.deliver'):
            tick(now)
            self.assertFalse(Delivery.objects.filter(recipient=recipient).exists())
            tick(now)
        self.assertTrue(Delivery.objects.filter(recipient=recipient).exists())

    def test_failed_or_interrupted_publication_blocks_old_scheduled_delivery_until_rebuilt(self):
        from datetime import timedelta
        from django.utils import timezone
        from inventory.management.commands.b2b_worker import MINSK, tick
        now = timezone.now()
        scheduled = now.astimezone(MINSK).time().replace(tzinfo=None, microsecond=0)
        source = Source.objects.create(name='S', supplier='S')
        product = Product.objects.create(code='P', name='P')
        Offer.objects.create(source=source, product=product, source_code='P', price=100, quantity=1)
        profile = PriceProfile.objects.create(name='P', auto_publish=True)
        old = publish_profile(profile.pk)
        org = Organisation.objects.create(name='O', profile=profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment', scheduled_time=scheduled)
        job = PublicationJob.objects.create(profile=profile, scheduled_for=now-timedelta(seconds=1))
        with patch('inventory.management.commands.b2b_worker.publish_profile', side_effect=ValueError('bad price')), \
             patch('inventory.management.commands.b2b_worker.deliver') as send:
            tick(now)
            job.refresh_from_db()
            self.assertEqual(job.status, 'failed')
            self.assertFalse(Delivery.objects.filter(recipient=recipient).exists())
            send.assert_not_called()
            job.status = 'review'
            job.save(update_fields=['status', 'updated_at'])
            tick(now)
            self.assertFalse(Delivery.objects.filter(recipient=recipient).exists())
        new = publish_profile(profile.pk)
        self.assertNotEqual(new.pk, old.pk)
        with patch('inventory.management.commands.b2b_worker.deliver'):
            tick(now)
        self.assertEqual(Delivery.objects.get(recipient=recipient).publication_id, new.pk)

    def test_queued_delivery_waits_for_failed_rebuild_without_blocking_other_profiles(self):
        from datetime import timedelta
        from django.utils import timezone
        from inventory.management.commands.b2b_worker import tick
        now = timezone.now()
        source = Source.objects.create(name='S', supplier='S')
        product = Product.objects.create(code='P', name='P')
        Offer.objects.create(source=source, product=product, source_code='P', price=100, quantity=1)
        profile = PriceProfile.objects.create(name='Blocked', auto_publish=True)
        other = PriceProfile.objects.create(name='Other', auto_publish=True)
        old = publish_profile(profile.pk)
        other_release = publish_profile(other.pk)
        org = Organisation.objects.create(name='Blocked buyer', profile=profile)
        other_org = Organisation.objects.create(name='Other buyer', profile=other)
        recipient = MailRecipient.objects.create(organisation=org, email='one@example.test', mode='attachment')
        other_recipient = MailRecipient.objects.create(organisation=other_org, email='two@example.test', mode='attachment')
        blocked = Delivery.objects.create(recipient=recipient, publication=old, scheduled_for=now-timedelta(seconds=2))
        ready = Delivery.objects.create(recipient=other_recipient, publication=other_release, scheduled_for=now-timedelta(seconds=1))
        PublicationJob.objects.create(profile=profile, scheduled_for=now-timedelta(seconds=3), status='failed')
        with patch('inventory.management.commands.b2b_worker.deliver') as send:
            tick(now)
            send.assert_called_once_with(ready.pk)
        blocked.refresh_from_db()
        self.assertEqual(blocked.status, 'pending')
        Delivery.objects.filter(pk=ready.pk).update(status='sent')
        new = publish_profile(profile.pk)
        with patch('inventory.management.commands.b2b_worker.deliver') as send:
            tick(now)
            send.assert_not_called()
            blocked.refresh_from_db()
            self.assertEqual(blocked.status, 'skipped')
            replacement = Delivery.objects.get(recipient=recipient, publication=new)
            self.assertEqual(replacement.scheduled_for, blocked.scheduled_for)
            tick(now)
            send.assert_called_once_with(replacement.pk)

    def test_disabled_recipient_with_old_queued_release_does_not_block_queue(self):
        from django.utils import timezone
        from inventory.management.commands.b2b_worker import tick
        now = timezone.now()
        source = Source.objects.create(name='S', supplier='S')
        product = Product.objects.create(code='P', name='P')
        Offer.objects.create(source=source, product=product, source_code='P', price=100, quantity=1)
        profile = PriceProfile.objects.create(name='P')
        old = publish_profile(profile.pk)
        org = Organisation.objects.create(name='O', profile=profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment', active=False)
        delivery = Delivery.objects.create(recipient=recipient, publication=old, scheduled_for=now)
        publish_profile(profile.pk)
        tick(now)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'failed')
        self.assertIn('недоступен', delivery.error)

    def test_scheduled_delivery_uses_new_publication_once(self):
        from django.utils import timezone
        from inventory.management.commands.b2b_worker import MINSK, tick
        now = timezone.now()
        scheduled = now.astimezone(MINSK).time().replace(tzinfo=None, microsecond=0)
        source = Source.objects.create(name='S', supplier='S')
        product = Product.objects.create(code='P', manufacturer='A', article='P', name='P')
        Offer.objects.create(source=source, product=product, source_code='P', price=100, quantity=1)
        profile = PriceProfile.objects.create(name='P', auto_publish=True, scheduled_time=scheduled)
        old = publish_profile(profile.pk)
        org = Organisation.objects.create(name='O', profile=profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment', scheduled_time=scheduled)
        with patch('inventory.management.commands.b2b_worker.deliver'):
            tick(now)
            first = Delivery.objects.get(recipient=recipient)
            self.assertNotEqual(first.publication_id, old.pk)
            Delivery.objects.filter(pk=first.pk).update(status='sent')
            publish_profile(profile.pk)
            tick(now)
        self.assertEqual(Delivery.objects.filter(recipient=recipient).count(), 1)

    def test_skipped_scheduled_delivery_does_not_send_later_new_version(self):
        from datetime import timedelta
        from django.utils import timezone
        from inventory.management.commands.b2b_worker import MINSK, tick
        now = timezone.now()
        scheduled = now.astimezone(MINSK).time().replace(tzinfo=None, microsecond=0)
        source = Source.objects.create(name='S', supplier='S')
        product = Product.objects.create(code='P', manufacturer='A', article='P', name='P')
        Offer.objects.create(source=source, product=product, source_code='P', price=100, quantity=1)
        profile = PriceProfile.objects.create(name='P')
        publication = publish_profile(profile.pk)
        org = Organisation.objects.create(name='O', profile=profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment', scheduled_time=scheduled)
        Delivery.objects.create(recipient=recipient, publication=publication, scheduled_for=now-timedelta(days=1), status='sent')
        with patch('inventory.management.commands.b2b_worker.deliver'):
            tick(now)
            self.assertEqual(Delivery.objects.get(recipient=recipient, status='skipped').publication_id, publication.pk)
            publish_profile(profile.pk)
            tick(now)
        self.assertEqual(Delivery.objects.filter(recipient=recipient).count(), 2)

    def test_successful_mail_batch_resets_retry_count(self):
        from django.utils import timezone
        from inventory.management.commands.b2b_worker import tick
        mailbox = Mailbox.objects.create(name='M', host='imap.example.test', username='u', password_env='P')
        job = MailJob.objects.create(mailbox=mailbox, scheduled_for=timezone.now(), attempts=2)
        with patch('inventory.management.commands.b2b_worker.poll_mailbox', return_value=200):
            tick(timezone.now())
        job.refresh_from_db()
        self.assertEqual((job.status, job.attempts), ('pending', 0))
        with patch('inventory.management.commands.b2b_worker.poll_mailbox', side_effect=OSError):
            tick(timezone.now())
        job.refresh_from_db()
        self.assertEqual((job.status, job.attempts), ('pending', 1))

    def test_interrupted_jobs_resume_or_require_review(self):
        from django.utils import timezone
        from inventory.management.commands.b2b_worker import recover_interrupted, tick
        now = timezone.now()
        source = Source.objects.create(name='S', supplier='S')
        source_job = SourceJob.objects.create(source=source, scheduled_for=now, status='running')
        mailbox = Mailbox.objects.create(name='M', host='imap.example.test', username='u', password_env='P')
        mail_job = MailJob.objects.create(mailbox=mailbox, scheduled_for=now, status='running')
        profile = PriceProfile.objects.create(name='P')
        publication_job = PublicationJob.objects.create(profile=profile, scheduled_for=now, status='running')
        product = Product.objects.create(code='P', manufacturer='A', article='P', name='P')
        Offer.objects.create(source=source, product=product, source_code='P', price=100, quantity=1)
        publication = publish_profile(profile.pk)
        org = Organisation.objects.create(name='O', profile=profile)
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment')
        delivery = Delivery.objects.create(recipient=recipient, publication=publication, scheduled_for=now, status='sending')
        recover_interrupted()
        source_job.refresh_from_db(); mail_job.refresh_from_db(); publication_job.refresh_from_db(); delivery.refresh_from_db()
        self.assertEqual((source_job.status, mail_job.status), ('pending', 'pending'))
        self.assertEqual((publication_job.status, delivery.status), ('review', 'review'))
        fake_run = MagicMock(status='applied')
        with patch('inventory.management.commands.b2b_worker.check_url', return_value=(fake_run, False)), \
             patch('inventory.management.commands.b2b_worker.poll_mailbox', return_value=0):
            tick(now)
        source_job.refresh_from_db(); mail_job.refresh_from_db()
        self.assertEqual((source_job.status, mail_job.status), ('done', 'done'))


class RetentionTests(TestCase):
    def test_retention_preserves_current_snapshot_and_orders(self):
        from datetime import timedelta
        from django.utils import timezone
        from .retention import prune_history
        now = timezone.now()
        source = Source.objects.create(name='S', supplier='S', retention_days=1)
        product = Product.objects.create(code='P', manufacturer='A', article='P', name='P')
        Offer.objects.create(source=source, product=product, source_code='P', price=100, quantity=1)
        old_run = ImportRun.objects.create(source=source, content_hash='a'*64, original=b'old', status='applied', applied_at=now-timedelta(days=5))
        baseline = ImportRun.objects.create(source=source, content_hash='b'*64, original=b'new', status='applied', applied_at=now-timedelta(days=2))
        ImportRun.objects.filter(pk__in=[old_run.pk, baseline.pk]).update(created_at=now-timedelta(days=5))
        profile = PriceProfile.objects.create(name='P', retention_days=1)
        org = Organisation.objects.create(name='O', profile=profile)
        with_order = publish_profile(profile.pk)
        place_order(org, with_order.pk, 'key', 'Address', 'Contact', '', {with_order.lines.get().pk: Decimal('1')})
        unused = publish_profile(profile.pk)
        current = publish_profile(profile.pk)
        Publication.objects.filter(pk__in=[with_order.pk, unused.pk]).update(published_at=now-timedelta(days=5))
        runs, publications = prune_history(now)
        self.assertEqual((runs, publications), (1, 1))
        self.assertFalse(ImportRun.objects.filter(pk=old_run.pk).exists())
        self.assertTrue(ImportRun.objects.filter(pk=baseline.pk).exists())
        self.assertTrue(Publication.objects.filter(pk__in=[with_order.pk, current.pk]).count() == 2)
        self.assertEqual(CustomerOrder.objects.count(), 1)

    def test_expired_unreferenced_release_with_price_dependency_can_be_removed(self):
        from datetime import timedelta
        from django.utils import timezone
        from .retention import prune_history
        now = timezone.now()
        cost_source = Source.objects.create(name='Cost', supplier='S')
        sale_source = Source.objects.create(name='Sale', supplier='S', price_purpose='sale')
        product = Product.objects.create(code='P', manufacturer='A', article='P', name='P')
        Offer.objects.create(source=cost_source, product=product, source_code='P', price=100, quantity=1)
        Offer.objects.create(source=sale_source, product=product, source_code='P', price=150)
        profile = PriceProfile.objects.create(name='P', retention_days=1)
        PriceRule.objects.create(profile=profile, sale_source=sale_source, priority=1)
        old = publish_profile(profile.pk)
        self.assertEqual(old.lines.get().dependencies.count(), 1)
        current = publish_profile(profile.pk)
        Publication.objects.filter(pk=old.pk).update(published_at=now-timedelta(days=5))
        self.assertEqual(prune_history(now)[1], 1)
        self.assertFalse(Publication.objects.filter(pk=old.pk).exists())
        self.assertTrue(Publication.objects.filter(pk=current.pk).exists())


class PricingAcceptanceTests(TestCase):
    def test_empty_draft_keeps_diagnostics_and_cannot_replace_published_price(self):
        product = Product.objects.create(code='P', manufacturer='A', article='P', name='Товар')
        source = Source.objects.create(name='Закупка', supplier='S')
        offer = Offer.objects.create(source=source, product=product, source_code='P', price=100, quantity=1)
        profile = PriceProfile.objects.create(name='Опт')
        published = publish_profile(profile.pk)
        offer.quantity = 0
        offer.save()
        draft = prepare_profile(profile.pk)
        self.assertFalse(draft.lines.exists())
        self.assertTrue(draft.diagnostics.filter(product=product, offer=offer, reason__contains='остатка').exists())
        with self.assertRaisesRegex(ValueError, 'Нет допустимых предложений'):
            publish_draft(draft.pk)
        self.assertEqual(list(profile.publications.filter(status='published').values_list('pk', flat=True)), [published.pk])
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'draft')

    def test_sale_only_product_explains_missing_cost_when_margin_is_required(self):
        cost_source = Source.objects.create(name='Закупка', supplier='S')
        sale_source = Source.objects.create(name='Отпускные цены', supplier='S', price_purpose='sale')
        included = Product.objects.create(code='P1', manufacturer='A', article='P1', name='С себестоимостью')
        excluded = Product.objects.create(code='P2', manufacturer='A', article='P2', name='Без себестоимости')
        Offer.objects.create(source=cost_source, product=included, source_code='P1', price=100, quantity=1)
        Offer.objects.create(source=sale_source, product=excluded, source_code='P2', price=150, quantity=1)
        profile = PriceProfile.objects.create(name='Опт', allow_sale_without_cost=True, minimum_margin=Decimal('.2'))
        draft = prepare_profile(profile.pk)
        self.assertEqual(list(draft.lines.values_list('product_id', flat=True)), [included.pk])
        self.assertTrue(draft.diagnostics.filter(product=excluded, reason__contains='себестоимости для контроля').exists())

    def test_rule_matches_manufacturer_and_supplier_without_case_or_edge_spaces(self):
        product = Product.objects.create(code='P', manufacturer='  Атлант ', article='P', name='Товар')
        source = Source.objects.create(name='Закупка', supplier=' Компания ')
        Offer.objects.create(source=source, product=product, source_code='P', price=100, quantity=1)
        profile = PriceProfile.objects.create(name='Опт')
        PriceRule.objects.create(profile=profile, manufacturer='атЛАНТ', supplier='КОМПАНИЯ', percent=Decimal('.2'))
        self.assertEqual(publish_profile(profile.pk).lines.get().price, Decimal('120'))
        PriceRule.objects.filter(profile=profile).update(supplier='Другой')
        self.assertEqual(publish_profile(profile.pk).lines.get().price, Decimal('100'))

    def test_profile_source_priorities_override_global_without_affecting_other_profiles(self):
        from .models import ProfileSourcePriority
        product = Product.objects.create(code='P', manufacturer='A', article='P', name='Товар')
        first = Source.objects.create(name='S1', supplier='S1', priority=0)
        own = Source.objects.create(name='Свой склад', supplier='Свой', priority=10)
        Offer.objects.create(source=first, product=product, source_code='P', price=95, quantity=3)
        Offer.objects.create(source=own, product=product, source_code='P', price=100, quantity=3)
        global_profile = PriceProfile.objects.create(name='Общий', strict_priority=True)
        special = PriceProfile.objects.create(name='Особый', strict_priority=True)
        ProfileSourcePriority.objects.create(profile=special, source=own, priority=0)
        ProfileSourcePriority.objects.create(profile=special, source=first, priority=1)
        self.assertEqual(publish_profile(global_profile.pk).lines.get().offer.source, first)
        self.assertEqual(publish_profile(special.pk).lines.get().offer.source, own)
        special.strict_priority = False
        special.save()
        self.assertEqual(publish_profile(special.pk).lines.get().offer.source, first)
        Offer.objects.filter(source=own).update(price=95)
        self.assertEqual(publish_profile(special.pk).lines.get().offer.source, own)

    def test_vat_availability_priority_and_margin(self):
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        first = Source.objects.create(name='S1', supplier='S1', priority=0)
        second = Source.objects.create(name='S2', supplier='S2', priority=1)
        third = Source.objects.create(name='S3', supplier='S3', priority=2)
        Offer.objects.create(source=first, product=product, source_code='1', price=100, quantity=3)
        Offer.objects.create(source=second, product=product, source_code='1', price=96, quantity=0)
        Offer.objects.create(source=third, product=product, source_code='1', price=114, quantity=2,
                             vat_included=True, vat_rate=Decimal('.2'))
        profile = PriceProfile.objects.create(name='Опт', markup=Decimal('.15'))
        publication = publish_profile(profile.id)
        self.assertEqual(publication.lines.get().purchase_base, Decimal('95'))
        self.assertEqual(publication.lines.get().offer.source, third)
        self.assertEqual(publication.diagnostics.count(), 2)
        profile.strict_priority = True
        profile.minimum_margin = Decimal('.2')
        profile.save()
        line = publish_profile(profile.id).lines.get()
        self.assertEqual(line.offer.source, first)
        self.assertEqual(line.price, Decimal('125'))

    def test_rule_conflict_rolls_back_publication(self):
        product = Product.objects.create(code='1', manufacturer='A', article='1', name='Товар')
        source = Source.objects.create(name='S', supplier='S')
        Offer.objects.create(source=source, product=product, source_code='1', price=100, quantity=1)
        profile = PriceProfile.objects.create(name='Опт')
        PriceRule.objects.create(profile=profile, priority=1, percent=Decimal('.1'))
        PriceRule.objects.create(profile=profile, priority=1, percent=Decimal('.2'))
        with self.assertRaisesRegex(ValueError, 'Конфликт'):
            publish_profile(profile.pk)
        self.assertEqual(profile.publications.count(), 0)

    def test_sale_price_source_is_not_used_as_purchase_cost(self):
        product = Product.objects.create(code='1', manufacturer='A', article='1', name='Товар')
        purchase = Source.objects.create(name='Закупка', supplier='S')
        retail = Source.objects.create(name='Отпускная цена', supplier='Свой', price_purpose='sale')
        Offer.objects.create(source=purchase, product=product, source_code='1', price=100, quantity=1)
        Offer.objects.create(source=retail, product=product, source_code='1', price=180, quantity=None,
                             vat_included=True, vat_rate=Decimal('.2'))
        profile = PriceProfile.objects.create(name='Опт', sale_vat=Decimal('.2'))
        profile.allowed_sources.add(purchase)
        PriceRule.objects.create(profile=profile, priority=1, sale_source=retail)
        line = publish_profile(profile.pk).lines.get()
        self.assertEqual(line.purchase_base, Decimal('100'))
        self.assertEqual(line.price, Decimal('180'))
        self.assertEqual(line.offer.source, purchase)

    def test_sale_price_dependency_is_checked_before_publication_and_order(self):
        product = Product.objects.create(code='1', manufacturer='A', article='1', name='Товар')
        cost_source = Source.objects.create(name='Закупка', supplier='S')
        sale_source = Source.objects.create(name='Отпускная цена', supplier='Свой', price_purpose='sale')
        Offer.objects.create(source=cost_source, product=product, source_code='1', price=100, quantity=2)
        sale = Offer.objects.create(source=sale_source, product=product, source_code='1', price=150, quantity=None)
        profile = PriceProfile.objects.create(name='Опт')
        PriceRule.objects.create(profile=profile, priority=1, sale_source=sale_source)
        draft = prepare_profile(profile.pk)
        sale.price = Decimal('160')
        sale.save()
        with self.assertRaisesRegex(ValueError, 'отпускной цены изменились'):
            publish_draft(draft.pk)
        current = publish_profile(profile.pk)
        line = current.lines.get()
        self.assertEqual(line.dependencies.get().raw_price, Decimal('160'))
        org = Organisation.objects.create(name='Покупатель', profile=profile)
        sale.price = Decimal('170')
        sale.save()
        with self.assertRaisesRegex(ValueError, 'Отпускная цена изменилась'):
            place_order(org, current.pk, 'key', 'Адрес', 'Контакт', '', {line.pk: Decimal('1')})
        self.assertEqual(CustomerOrder.objects.count(), 0)

    def test_product_override_does_not_depend_on_unused_sale_source(self):
        product = Product.objects.create(code='1', manufacturer='A', article='1', name='Товар')
        source = Source.objects.create(name='Закупка', supplier='S')
        sale = Source.objects.create(name='Продажа', supplier='S', price_purpose='sale')
        Offer.objects.create(source=source, product=product, source_code='1', price=100, quantity=1)
        profile = PriceProfile.objects.create(name='Опт')
        PriceRule.objects.create(profile=profile, priority=1, sale_source=sale)
        PriceOverride.objects.create(profile=profile, product=product, price=150)
        self.assertEqual(publish_profile(profile.pk).lines.get().price, Decimal('150'))

    def test_fixed_price_below_cost_requires_explicit_margin_control_to_raise_it(self):
        product = Product.objects.create(code='P', manufacturer='A', article='P', name='Товар')
        source = Source.objects.create(name='Закупка', supplier='S')
        Offer.objects.create(source=source, product=product, source_code='P', price=100, quantity=1)
        profile = PriceProfile.objects.create(name='Опт')
        PriceOverride.objects.create(profile=profile, product=product, price=80)
        self.assertEqual(publish_profile(profile.pk).lines.get().price, Decimal('80'))
        profile.minimum_margin = Decimal('0')
        profile.save()
        self.assertEqual(publish_profile(profile.pk).lines.get().price, Decimal('100'))

    def test_explicit_sale_only_profile_never_records_sale_as_cost(self):
        product = Product.objects.create(code='1', manufacturer='A', article='1', name='Товар')
        sale = Source.objects.create(name='Продажа', supplier='S', price_purpose='sale')
        Offer.objects.create(source=sale, product=product, source_code='1', price=180, quantity=1,
                             vat_included=True, vat_rate=Decimal('.2'))
        profile = PriceProfile.objects.create(name='Опт', allow_sale_without_cost=True, sale_vat=Decimal('.2'))
        PriceRule.objects.create(profile=profile, priority=1, sale_source=sale)
        line = publish_profile(profile.pk).lines.get()
        self.assertIsNone(line.purchase_base)
        self.assertEqual(line.price, Decimal('180'))
        profile.minimum_margin = Decimal('0')
        profile.save()
        with self.assertRaisesRegex(ValueError, 'Нет допустимых'):
            publish_profile(profile.pk)
        profile.minimum_margin = Decimal('.2')
        profile.save()
        with self.assertRaisesRegex(ValueError, 'Нет допустимых'):
            publish_profile(profile.pk)

    def test_unquantified_stock_requires_explicit_show_and_order_policy(self):
        product = Product.objects.create(code='1', manufacturer='A', article='1', name='Товар')
        source = Source.objects.create(name='S', supplier='S')
        Offer.objects.create(source=source, product=product, source_code='1', price=100, quantity=None,
                             stock_status='available')
        profile = PriceProfile.objects.create(name='Опт')
        with self.assertRaisesRegex(ValueError, 'Нет допустимых'):
            publish_profile(profile.pk)
        profile.show_unquantified_available = True
        profile.save()
        publication = publish_profile(profile.pk)
        line = publication.lines.get()
        self.assertIsNone(line.quantity)
        self.assertTrue(line.requires_confirmation)
        org = Organisation.objects.create(name='Покупатель', profile=profile)
        with self.assertRaisesRegex(ValueError, 'количество'):
            place_order(org, publication.pk, 'key', 'Адрес', 'Контакт', '', {line.pk: Decimal('1')})
        profile.allow_unquantified_order = True
        profile.save()
        updated = publish_profile(profile.pk)
        order = place_order(org, updated.pk, 'new-key', 'Адрес', 'Контакт', '', {updated.lines.get().pk: Decimal('1')})
        self.assertEqual(order.total, Decimal('100'))

    def test_expired_source_is_excluded_and_price_band_lower_boundary_is_inclusive(self):
        from datetime import timedelta
        from django.utils import timezone
        product = Product.objects.create(code='1', manufacturer='A', article='1', name='Товар')
        stale = Source.objects.create(name='Старый', supplier='S', max_age_hours=1)
        fresh = Source.objects.create(name='Свежий', supplier='S', max_age_hours=24)
        old_offer = Offer.objects.create(source=stale, product=product, source_code='1', price=50, quantity=1)
        Offer.objects.filter(pk=old_offer.pk).update(updated_at=timezone.now() - timedelta(hours=2))
        Offer.objects.create(source=fresh, product=product, source_code='1', price=100, quantity=1)
        profile = PriceProfile.objects.create(name='Опт')
        PriceRule.objects.create(profile=profile, upper=Decimal('100'), percent=Decimal('.1'))
        PriceRule.objects.create(profile=profile, lower=Decimal('100'), percent=Decimal('.15'))
        publication = publish_profile(profile.pk)
        line = publication.lines.get()
        self.assertEqual(line.price, Decimal('115'))
        self.assertEqual(line.offer.source, fresh)
        self.assertIn('просрочен', publication.diagnostics.get(offer=old_offer).reason)


class DeliveryTests(TestCase):
    def setUp(self):
        source = Source.objects.create(name='S', supplier='Секретный поставщик')
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        Offer.objects.create(source=source, product=product, source_code='1', price=100, quantity=1)
        self.profile = PriceProfile.objects.create(name='Опт')
        self.org = Organisation.objects.create(name='Покупатель', profile=self.profile)
        self.publication = publish_profile(self.profile.pk)

    def test_staff_must_confirm_retry_for_ambiguous_delivery(self):
        from django.utils import timezone
        from .models import AuditEvent
        recipient = MailRecipient.objects.create(organisation=self.org, email='buyer@example.test', mode='attachment')
        delivery = Delivery.objects.create(recipient=recipient, publication=self.publication,
                                           scheduled_for=timezone.now(), status='review', attempts=1)
        user = get_user_model().objects.create_superuser('delivery-reviewer', password='test-password')
        self.client.force_login(user)
        url = reverse('admin:inventory_delivery_changelist')
        action = {'action': 'retry_reviewed', '_selected_action': str(delivery.pk)}
        response = self.client.post(url, action)
        self.assertContains(response, 'повтор может создать дубликат')
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'review')
        self.assertEqual(self.client.post(url, {**action, 'confirm_review_retry': '1'}).status_code, 302)
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.attempts), ('pending', 0))
        self.assertTrue(AuditEvent.objects.filter(event='delivery.review_retry', actor=user, reference=str(delivery.pk)).exists())

    def test_skip_identical_republication_but_send_changed_price(self):
        from datetime import timedelta
        from django.utils import timezone
        now = timezone.now()
        recipient = MailRecipient.objects.create(organisation=self.org, email='buyer@example.test', mode='attachment')
        Delivery.objects.create(recipient=recipient, publication=self.publication,
                                scheduled_for=now-timedelta(days=1), status='sent')
        identical = publish_profile(self.profile.pk)
        self.assertNotEqual(identical.pk, self.publication.pk)
        self.assertIsNone(queue_delivery(recipient, identical, now)[0])
        offer = Offer.objects.get(source_code='1')
        offer.price = Decimal('110')
        offer.save()
        changed = publish_profile(self.profile.pk)
        delivery, created = queue_delivery(recipient, changed, now)
        self.assertTrue(created)
        self.assertEqual(delivery.publication_id, changed.pk)

    def test_personal_link_revocation(self):
        from django.utils import timezone
        token = issue_token(self.org)
        url = reverse('token_download', args=[token])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertIn('noindex', response['X-Robots-Tag'])
        DownloadToken.objects.update(revoked_at=timezone.now())
        revoked = self.client.get(url)
        self.assertEqual(revoked.status_code, 404)
        self.assertIn('no-store', revoked['Cache-Control'])
        self.assertIn('noindex', revoked['X-Robots-Tag'])

    @patch.dict('os.environ', {'B2B_SMTP_HOST': 'smtp.example', 'B2B_SMTP_FROM': 'from@example.test'})
    @patch('inventory.delivery.smtplib.SMTP')
    def test_attachment_comes_from_published_rows_and_is_deduplicated(self, smtp_class):
        from django.utils import timezone
        from io import BytesIO
        from openpyxl import load_workbook
        smtp = MagicMock()
        smtp.send_message.return_value = {}
        smtp_class.return_value = smtp
        recipient = MailRecipient.objects.create(organisation=self.org, email='buyer@example.test', mode='attachment')
        scheduled = timezone.now()
        job, created = queue_delivery(recipient, self.publication, scheduled)
        self.assertTrue(created)
        self.assertFalse(queue_delivery(recipient, self.publication, scheduled)[1])
        deliver(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, 'sent')
        message = smtp.send_message.call_args.args[0]
        attachment = next(message.iter_attachments())
        sheet = load_workbook(BytesIO(attachment.get_payload(decode=True))).active
        self.assertEqual(sheet['A2'].value, '001')
        self.assertEqual(sheet['D2'].value, 100)
        self.assertNotIn('Секретный поставщик', str(list(sheet.values)))
        self.assertIsNone(queue_delivery(recipient, self.publication, timezone.now())[0])

    @patch.dict('os.environ', {'B2B_SMTP_HOST': 'smtp.example', 'B2B_SMTP_FROM': 'from@example.test'})
    @patch('inventory.delivery.smtplib.SMTP')
    def test_two_customers_see_own_prices_and_identical_delivery_contents(self, smtp_class):
        from django.utils import timezone
        from io import BytesIO
        from openpyxl import load_workbook
        smtp = MagicMock()
        smtp.send_message.return_value = {}
        smtp_class.return_value = smtp
        profile_b = PriceProfile.objects.create(name='Другой профиль', markup=Decimal('.25'))
        org_b = Organisation.objects.create(name='Другой покупатель', profile=profile_b)
        publish_profile(profile_b.pk)
        user_a = get_user_model().objects.create_user('buyer-a', password='test-password')
        user_b = get_user_model().objects.create_user('buyer-b', password='test-password')
        self.org.users.add(user_a)
        org_b.users.add(user_b)
        self.client.force_login(user_a)
        self.assertEqual(self.client.get(reverse('buyer_catalog', args=[org_b.pk])).status_code, 404)
        catalog_a = self.client.get(reverse('buyer_catalog', args=[self.org.pk]))
        self.assertEqual(catalog_a.status_code, 200)
        line_a = list(catalog_a.context['lines'])[0]
        a = self.client.get(reverse('buyer_download', args=[self.org.pk])).content
        link = self.client.get(reverse('token_download', args=[issue_token(self.org)])).content
        self.client.force_login(user_b)
        catalog_b = self.client.get(reverse('buyer_catalog', args=[org_b.pk]))
        self.assertEqual(catalog_b.status_code, 200)
        line_b = list(catalog_b.context['lines'])[0]
        b = self.client.get(reverse('buyer_download', args=[org_b.pk])).content
        recipient = MailRecipient.objects.create(organisation=self.org, email='buyer@example.test', mode='attachment')
        job, _ = queue_delivery(recipient, self.publication, timezone.now())
        deliver(job.pk)
        sent = next(smtp.send_message.call_args.args[0].iter_attachments()).get_payload(decode=True)
        def contents(data):
            return list(load_workbook(BytesIO(data), data_only=True).active.values)
        self.assertEqual(contents(a), contents(link))
        self.assertEqual(contents(a), contents(sent))
        self.assertEqual(contents(a)[1][3], 100)
        self.assertEqual(contents(b)[1][3], 125)
        self.assertEqual((line_a.sku, line_a.name, line_a.price), (contents(a)[1][0], contents(a)[1][2], Decimal(contents(a)[1][3])))
        self.assertEqual((line_b.sku, line_b.name, line_b.price), (contents(b)[1][0], contents(b)[1][2], Decimal(contents(b)[1][3])))
        self.assertNotIn('Секретный поставщик', str(contents(sent)))

    @patch.dict('os.environ', {'B2B_SMTP_HOST': 'smtp.example', 'B2B_SMTP_FROM': 'from@example.test',
                               'B2B_PUBLIC_URL': 'https://portal.example.test', 'B2B_MAX_ATTACHMENT_BYTES': '1'})
    @patch('inventory.delivery.smtplib.SMTP')
    def test_explicit_oversize_fallback_sends_link(self, smtp_class):
        from django.utils import timezone
        smtp = MagicMock()
        smtp.send_message.return_value = {}
        smtp_class.return_value = smtp
        recipient = MailRecipient.objects.create(organisation=self.org, email='buyer@example.test',
                         mode='attachment', oversize_policy='link')
        job, _ = queue_delivery(recipient, self.publication, timezone.now())
        deliver(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, 'sent')
        message = smtp.send_message.call_args.args[0]
        self.assertEqual(list(message.iter_attachments()), [])
        self.assertIn('https://portal.example.test/price/', message.get_content())


class IncomingMailTests(TestCase):
    def setUp(self):
        self.source = Source.objects.create(name='Прайс', supplier='Компания')
        self.template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
                         columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        self.mailbox = Mailbox.objects.create(name='Почта', host='imap.example.test', username='u', password_env='B2B_IMAP_TEST_PASSWORD')
        MailFilter.objects.create(mailbox=self.mailbox, source=self.source, template=self.template,
                                  sender='supplier@example.test', subject_contains='прайс')

    def test_staff_can_retry_ambiguous_mail_after_filter_change_without_removing_import_history(self):
        from .models import AuditEvent
        from django.utils import timezone
        from inventory.management.commands.b2b_worker import tick
        user = get_user_model().objects.create_superuser('mail-reviewer', password='test-password')
        self.client.force_login(user)
        review = MailMessage.objects.create(mailbox=self.mailbox, uidvalidity='1', uid='123', status='review',
                                            detail='Неоднозначный источник или вложение')
        run = ImportRun.objects.create(source=self.source, content_hash='x', original=b'x')
        linked = MailMessage.objects.create(mailbox=self.mailbox, uidvalidity='1', uid='124', status='review', import_run=run)
        response = self.client.post(reverse('admin:inventory_mailmessage_changelist'),
            {'action': 'retry_unmatched_messages', '_selected_action': [str(review.pk), str(linked.pk)]})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(MailMessage.objects.filter(pk=review.pk).exists())
        self.assertTrue(MailMessage.objects.filter(pk=linked.pk, import_run=run).exists())
        self.assertTrue(AuditEvent.objects.filter(event='mail.retry_requested', actor=user).exists())
        job = MailJob.objects.get(mailbox=self.mailbox)
        self.assertEqual(job.status, 'pending')
        def recheck(mailbox):
            process_message(mailbox, '1', '123', self.message())
            return 1
        with patch('inventory.management.commands.b2b_worker.poll_mailbox', side_effect=recheck):
            tick(timezone.now())
        job.refresh_from_db()
        self.assertEqual(job.status, 'done')
        self.assertIsNotNone(MailMessage.objects.get(mailbox=self.mailbox, uid='123').import_run_id)

    @patch('inventory.incoming_mail.imaplib.IMAP4_SSL')
    def test_mailbox_rejects_non_imap_environment_secret_before_connecting(self, connect):
        from django.core.exceptions import ValidationError
        from inventory.incoming_mail import poll_mailbox
        self.mailbox.password_env = 'B2B_SECRET_KEY'
        with self.assertRaises(ValidationError):
            self.mailbox.full_clean()
        with self.assertRaisesRegex(ValueError, 'B2B_IMAP_'):
            poll_mailbox(self.mailbox)
        connect.assert_not_called()

    def message(self, attachments=1):
        from email.message import EmailMessage
        message = EmailMessage()
        message['From'] = 'supplier@example.test'
        message['Subject'] = 'Прайс поставщика'
        for i in range(attachments):
            message.add_attachment(b'code;name;price;stock\n001;test;100;2\n', maintype='text',
                                   subtype='csv', filename=f'price{i}.csv')
        return message.as_bytes()

    def test_attachment_is_staged_once_without_refreshing_source(self):
        process_message(self.mailbox, '1', '123', self.message())
        process_message(self.mailbox, '1', '123', self.message())
        self.assertEqual(MailMessage.objects.count(), 1)
        self.assertEqual(MailMessage.objects.get().status, 'review')
        self.assertIsNone(Source.objects.get(pk=self.source.pk).last_successful_url_check)

    def test_multiple_attachments_are_ambiguous(self):
        process_message(self.mailbox, '1', '123', self.message(2))
        item = MailMessage.objects.get()
        self.assertEqual(item.status, 'review')
        self.assertIsNone(item.import_run)


class ConcurrentOrderTests(TransactionTestCase):
    def test_same_idempotency_key_from_two_threads(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import close_old_connections
        source = Source.objects.create(name='S', supplier='S')
        product = Product.objects.create(code='1', manufacturer='A', article='1', name='Товар')
        Offer.objects.create(source=source, product=product, source_code='1', price=100, quantity=3)
        profile = PriceProfile.objects.create(name='Опт')
        org = Organisation.objects.create(name='Организация', profile=profile)
        publication = publish_profile(profile.pk)
        line = publication.lines.get()
        barrier = Barrier(2)
        def submit():
            close_old_connections()
            barrier.wait()
            try:
                return place_order(org, publication.pk, 'same-key', 'Адрес', 'Контакт', '', {line.pk: Decimal('1')}).pk
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: submit(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(CustomerOrder.objects.count(), 1)
