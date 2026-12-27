from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from unittest.mock import patch
from io import BytesIO
from decimal import Decimal
from openpyxl import Workbook
from django.core.files.uploadedfile import SimpleUploadedFile
from .models import Source, SourceTemplate, ImportRun, AuditEvent, Offer, Product, PriceProfile, Publication, PublicationLine
from .sales import prepare_profile, publish_draft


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

    def test_summary_shows_computed_prices_and_distinguishes_draft_from_live(self):
        source = Source.objects.create(name='Поставщик А', supplier='Компания')
        product = Product.objects.create(code='001', manufacturer='A', article='001', name='Прибор')
        Offer.objects.create(source=source, product=product, source_code='001', price=100, quantity=3)
        profile = PriceProfile.objects.create(name='Опт', markup=Decimal('.15'))
        published = prepare_profile(profile.pk)
        publish_draft(published.pk, actor=self.user)
        draft = prepare_profile(profile.pk)
        url = reverse('staff_workspace_section', args=['publication'])
        with patch('inventory.sales.prepare_profile') as recalculate:
            response = self.client.get(url, {'profile': profile.pk})
        recalculate.assert_not_called()
        self.assertEqual(response.context['publication'].pk, draft.pk)
        self.assertEqual(response.context['lines'].object_list[0].price, Decimal('115.00'))
        self.assertContains(response, 'Черновик №')
        self.assertContains(response, 'клиентам не виден')
        self.assertContains(response, f'опубликованный выпуск №{published.pk}')
        self.assertContains(response, 'Поставщик А')
        self.assertContains(response, 'Правило расчёта')
        self.assertContains(response, 'Профиль')
        selected = self.client.get(url, {'profile': profile.pk, 'release': published.pk, 'q': '001'})
        self.assertContains(selected, 'Опубликованный прайс')
        self.assertContains(selected, 'Скачать XLSX')
        self.assertEqual(len(selected.context['lines'].object_list), 1)
        self.assertContains(self.client.get(url, {'profile': profile.pk, 'release': draft.pk, 'q': 'нет такого'}), 'По вашему запросу товаров нет')

    def test_summary_preparation_and_publication_are_post_only_and_permission_checked(self):
        source = Source.objects.create(name='Поставщик', supplier='Компания')
        product = Product.objects.create(code='002', manufacturer='A', article='002', name='Деталь')
        Offer.objects.create(source=source, product=product, source_code='002', price=100, quantity=3)
        profile = PriceProfile.objects.create(name='Опт', markup=Decimal('.1'))
        prepare_url = reverse('workspace_prepare_price', args=[profile.pk])
        self.assertEqual(self.client.get(prepare_url).status_code, 405)
        response = self.client.post(prepare_url)
        self.assertEqual(response.status_code, 302)
        draft = Publication.objects.get(profile=profile)
        self.assertIn(f'release={draft.pk}', response.url)
        self.assertEqual(draft.lines.get().price, Decimal('110.00'))
        publish_url = reverse('workspace_publish_price', args=[draft.pk])
        self.assertEqual(self.client.get(publish_url).status_code, 405)
        self.assertEqual(self.client.post(publish_url).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'published')
        limited = get_user_model().objects.create_user('limited-prices', password='synthetic-password', is_staff=True)
        limited.user_permissions.add(*Permission.objects.filter(content_type__app_label='inventory',
            codename__in=['view_priceprofile', 'view_publication']))
        self.client.force_login(limited)
        self.assertEqual(self.client.post(prepare_url).status_code, 403)
        self.assertEqual(self.client.post(publish_url).status_code, 403)
        self.assertContains(self.client.get(reverse('staff_workspace_section', args=['publication'])), 'нет права просмотра строк прайса')

    def test_summary_rejects_mismatched_profile_and_release(self):
        first = PriceProfile.objects.create(name='Первый')
        second = PriceProfile.objects.create(name='Второй')
        release = Publication.objects.create(profile=second)
        url = reverse('staff_workspace_section', args=['publication'])
        self.assertEqual(self.client.get(url, {'profile': first.pk, 'release': release.pk}).status_code, 404)
        self.assertEqual(self.client.get(url, {'profile': 'invalid'}).status_code, 404)

    def test_summary_paginates_and_does_not_expose_source_without_permission(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        source = Source.objects.create(name='Конфиденциальный источник', supplier='Компания')
        profile = PriceProfile.objects.create(name='Опт')
        publication = Publication.objects.create(profile=profile)
        for i in range(55):
            product = Product.objects.create(code=f'P{i:03}', name=f'Товар {i}')
            offer = Offer.objects.create(source=source, product=product, source_code=product.code, price=100, quantity=3)
            PublicationLine.objects.create(publication=publication, product=product, offer=offer,
                offer_updated_at=offer.updated_at, sku=product.code, name=product.name, price=Decimal('120.00'))
        limited = get_user_model().objects.create_user('reader', password='synthetic-password', is_staff=True)
        limited.user_permissions.add(*Permission.objects.filter(content_type__app_label='inventory',
            codename__in=['view_priceprofile', 'view_publication', 'view_publicationline']))
        self.client.force_login(limited)
        url = reverse('staff_workspace_section', args=['publication'])
        self.client.get(url, {'profile': profile.pk})  # Initialise the session and CSRF token.
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, {'profile': profile.pk})
        self.assertEqual(len(response.context['lines'].object_list), 50)
        self.assertEqual(response.context['lines'].paginator.count, 55)
        self.assertNotContains(response, 'Конфиденциальный источник')
        self.assertContains(response, 'Страница 1 из 2')
        with CaptureQueriesContext(connection) as second_queries:
            second = self.client.get(url, {'profile': profile.pk, 'page': 2})
        self.assertEqual(len(second.context['lines'].object_list), 5)
        self.assertEqual(len(queries), len(second_queries), 'Количество запросов не должно расти вместе с числом строк')

    def test_failed_publication_is_explained_without_changing_draft(self):
        profile = PriceProfile.objects.create(name='Опт')
        publication = Publication.objects.create(profile=profile)
        url = reverse('workspace_publish_price', args=[publication.pk])
        with patch('inventory.sales.publish_draft', side_effect=ValueError('Исходные предложения изменились')):
            response = self.client.post(url, follow=True)
        self.assertContains(response, 'Исходные предложения изменились')
        publication.refresh_from_db()
        self.assertEqual(publication.status, 'draft')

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

    def test_staff_and_customers_have_distinct_entry_points(self):
        self.client.logout()
        response = self.client.get(reverse('staff_workspace'))
        self.assertContains(response, 'Вход сотрудника')
        self.assertContains(response, 'Вход клиента')
        self.assertContains(response, reverse('admin:login'))
        self.assertContains(response, reverse('login'))

    def test_non_primary_staff_cannot_manage_users_and_roles(self):
        user = get_user_model().objects.create_user('limited', password='synthetic-password', is_staff=True)
        user.user_permissions.add(*Permission.objects.filter(content_type__app_label='auth',
                                  codename__in=['view_user', 'change_user', 'add_user', 'view_group', 'change_group', 'add_group']))
        self.client.force_login(user)
        for name in ('admin:auth_user_changelist', 'admin:auth_user_add', 'admin:auth_group_changelist', 'admin:auth_group_add'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 403)

    def test_primary_admin_can_manage_users_and_roles(self):
        for name in ('admin:auth_user_changelist', 'admin:auth_group_changelist'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)

    def test_setup_preview_and_staged_import(self):
        source = Source.objects.create(name='Прайс', supplier='Пример')
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(['Код', 'Наименование', 'Цена', 'Количество'])
        sheet.append(['A-1', 'Товар', 100, 2])
        buffer = BytesIO()
        workbook.save(buffer)
        def file(): return SimpleUploadedFile('price.xlsx', buffer.getvalue())
        url = reverse('workspace_source_setup', args=[source.pk])
        response = self.client.post(url, {'action': 'preview', 'file': file(), 'sheet': 1, 'first_row': 2, 'header_row': 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['rows'][0], ['Код', 'Наименование', 'Цена', 'Количество'])
        self.assertEqual(SourceTemplate.objects.count(), 0)
        response = self.client.post(url, {'file': file(), 'sheet': 1, 'first_row': 2, 'header_row': 1,
                                    'col_sku': 1, 'col_name': 2, 'col_price': 3, 'col_stock': 4, 'currency': 'BYN'})
        self.assertEqual(response.status_code, 302)
        template = SourceTemplate.objects.get()
        self.assertEqual(template.columns, {'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        run = ImportRun.objects.get()
        self.assertEqual(run.status, 'review')
        self.assertEqual(run.rows[0]['sku'], 'A-1')
        self.assertEqual(run.errors, [])

    def test_setup_maps_second_warehouse_status_and_barcode(self):
        source = Source.objects.create(name='Прайс', supplier='Пример')
        workbook = Workbook()
        workbook.active.append(['Код', 'Наименование', 'Цена', 'Склад 1', 'Склад 2', 'Статус', 'Штрихкод'])
        workbook.active.append(['A-1', 'Товар', 100, 2, 3, 'под заказ', '1234567890123'])
        buffer = BytesIO()
        workbook.save(buffer)
        response = self.client.post(reverse('workspace_source_setup', args=[source.pk]), {
            'file': SimpleUploadedFile('price.xlsx', buffer.getvalue()), 'col_sku': 1, 'col_name': 2,
            'col_price': 3, 'col_stock': 4, 'col_stock_extra': 5, 'col_availability': 6, 'col_gtin': 7})
        self.assertEqual(response.status_code, 302)
        run = ImportRun.objects.get()
        self.assertEqual(run.errors, [])
        self.assertTrue(run.auto_safe_structure)
        self.assertEqual(run.rows[0]['stock'], '5')
        self.assertTrue(run.rows[0]['on_order'])
        self.assertEqual(run.rows[0]['gtin'], '1234567890123')

    def test_setup_requires_and_records_vat_rate_for_gross_prices(self):
        source = Source.objects.create(name='Прайс', supplier='Пример')
        workbook = Workbook()
        workbook.active.append(['Код', 'Наименование', 'Цена', 'Количество'])
        workbook.active.append(['A-1', 'Товар', 120, 2])
        buffer = BytesIO()
        workbook.save(buffer)
        url = reverse('workspace_source_setup', args=[source.pk])
        def data(rate):
            return {'file': SimpleUploadedFile('price.xlsx', buffer.getvalue()),
                    'col_sku': 1, 'col_name': 2, 'col_price': 3, 'col_stock': 4,
                    'vat_included': 'on', 'vat_percent': rate}
        for invalid in ('', '-1', '100.01', 'NaN', '12.345'):
            self.assertContains(self.client.post(url, data(invalid)), 'Укажите ставку НДС')
            self.assertFalse(SourceTemplate.objects.exists())
        self.assertEqual(self.client.post(url, data('20,00')).status_code, 302)
        template = SourceTemplate.objects.get()
        self.assertTrue(template.vat_included)
        self.assertEqual(str(template.vat_rate), '0.2000')
        self.assertEqual(Decimal(ImportRun.objects.get().rows[0]['vat_rate']), Decimal('0.20'))

    def test_mail_logs_separate_new_messages_and_escape_metadata(self):
        from datetime import timedelta
        from django.utils import timezone
        from .models import Mailbox, MailMessage
        mailbox = Mailbox.objects.create(name='M', host='imap.example.test', username='u', password_env='B2B_IMAP_TEST',
                                         import_since=timezone.now() - timedelta(minutes=1))
        MailMessage.objects.create(mailbox=mailbox, uidvalidity='1', uid='1', status='ignored',
                                   sender='person@example.test', subject='<script>test</script>',
                                   attachment_names='example.xls', received_at=timezone.now())
        MailMessage.objects.create(mailbox=mailbox, uidvalidity='1', uid='2', status='before_start')
        page = self.client.get(reverse('workspace_mail_log', args=['unrecognized']))
        self.assertContains(page, 'person@example.test')
        self.assertContains(page, '&lt;script&gt;test&lt;/script&gt;', html=False)
        self.assertNotContains(page, '<script>test</script>')
        self.assertNotContains(self.client.get(reverse('workspace_mail_log', args=['processed'])), 'person@example.test')
        user = get_user_model().objects.create_user('restricted-mail', password='synthetic-password', is_staff=True)
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse('workspace_mail_log', args=['unrecognized'])).status_code, 403)

    def test_assign_categories_from_latest_applied_trusted_source(self):
        from .import_service import apply_snapshot, assign_categories_from_applied, stage_configured
        from .models import Category, SourceCategoryMap
        source = Source.objects.create(name='Свой', supplier='Пример', trusted_auto_create=True,
                                       auto_create_without_manufacturer=True)
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
                    columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'category': 4})
        data = 'код;имя;цена;остаток;категория\nA;Товар A;100;2;Плиты\nB;Товар B;200;1;Плиты\n'.encode()
        run, _ = stage_configured(source, template, data)
        apply_snapshot(run.pk)
        existing = Category.objects.create(name='Сохранить')
        product = Product.objects.get(name='Товар A'); product.category = existing; product.save()
        self.assertEqual(assign_categories_from_applied(run.pk, actor=self.user), 1)
        product.refresh_from_db(); self.assertEqual(product.category, existing)
        self.assertEqual(Product.objects.get(name='Товар B').category.name, 'Плиты')
        self.assertEqual(SourceCategoryMap.objects.get(source=source).source_category, 'Плиты')
        self.assertEqual(assign_categories_from_applied(run.pk, actor=self.user), 0)
        source.trusted_auto_create = False; source.save()
        with self.assertRaises(ValueError):
            assign_categories_from_applied(run.pk)

    def test_smtp_errors_are_useful_without_disclosing_server_text(self):
        import smtplib
        import socket
        from .delivery import smtp_preparation_error
        self.assertIn('авторизацию', smtp_preparation_error(smtplib.SMTPAuthenticationError(535, b'private server response')))
        self.assertIn('DNS', smtp_preparation_error(socket.gaierror('private host')))
        self.assertIn('вовремя', smtp_preparation_error(TimeoutError('private detail')))
        for error in (smtplib.SMTPAuthenticationError(535, b'private server response'), socket.gaierror('private host'), TimeoutError('private detail')):
            self.assertNotIn('private', smtp_preparation_error(error))

    def test_setup_rejects_unprivileged_user(self):
        source = Source.objects.create(name='Прайс', supplier='Пример')
        user = get_user_model().objects.create_user('viewer', password='synthetic-password', is_staff=True)
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse('workspace_source_setup', args=[source.pk])).status_code, 403)

    def test_create_source_requires_https_and_records_trust(self):
        url = reverse('workspace_source_create')
        data = {'name': 'Поставщик', 'supplier': 'Фирма', 'url': 'http://example.test/price.xlsx', 'trusted': 'on'}
        self.assertContains(self.client.post(url, data), 'HTTPS')
        self.assertFalse(Source.objects.exists())
        data['url'] = 'https://supplier.example.test/price.xlsx'
        self.assertEqual(self.client.post(url, data).status_code, 302)
        source = Source.objects.get()
        self.assertEqual(source.allowed_hosts, ['supplier.example.test'])
        self.assertTrue(source.trusted_auto_create)

    def test_create_own_catalogue_requires_trust_and_records_price_purpose(self):
        url = reverse('workspace_source_create')
        data = {'name': 'Мой каталог', 'supplier': 'Моя компания', 'own_catalogue': 'on', 'price_purpose': 'sale'}
        self.assertContains(self.client.post(url, data), 'Для основного каталога разрешите создание')
        self.assertFalse(Source.objects.exists())
        self.assertEqual(self.client.post(url, {**data, 'trusted': 'on'}).status_code, 302)
        source = Source.objects.get()
        self.assertTrue(source.use_source_code_for_product)
        self.assertEqual(source.price_purpose, 'sale')

    def test_setup_with_two_price_and_stock_pairs(self):
        source = Source.objects.create(name='Прайс', supplier='Пример')
        workbook = Workbook()
        workbook.active.append(['Код', 'Название', 'Цена 1', 'Остаток 1', 'Цена 2', 'Остаток 2'])
        workbook.active.append(['A-1', 'Товар', 100, 0, 120, 4])
        buffer = BytesIO()
        workbook.save(buffer)
        response = self.client.post(reverse('workspace_source_setup', args=[source.pk]),
            {'file': SimpleUploadedFile('price.xlsx', buffer.getvalue()), 'col_sku': 1, 'col_name': 2,
             'col_price': 3, 'col_stock': 4, 'col_price2': 5, 'col_stock2': 6})
        self.assertEqual(response.status_code, 302)
        run = ImportRun.objects.get()
        self.assertEqual(run.errors, [])
        self.assertEqual(len(run.rows), 2)
        self.assertEqual({row['variant'] for row in run.rows}, {'1', '2'})

    def test_setup_maps_text_stock_and_rejects_conflicting_labels(self):
        source = Source.objects.create(name='Прайс', supplier='Пример')
        workbook = Workbook()
        workbook.active.append(['Код', 'Название', 'Цена', 'Наличие'])
        workbook.active.append(['A-1', 'Товар', 100, 'Есть'])
        buffer = BytesIO()
        workbook.save(buffer)
        url = reverse('workspace_source_setup', args=[source.pk])
        data = {'file': SimpleUploadedFile('price.xlsx', buffer.getvalue()), 'col_sku': 1, 'col_name': 2,
                'col_price': 3, 'col_stock': 4, 'stock_available': 'есть', 'stock_unavailable': 'ЕСТЬ'}
        self.assertContains(self.client.post(url, data), 'не должны повторяться')
        self.assertEqual(SourceTemplate.objects.count(), 0)
        data['file'] = SimpleUploadedFile('price.xlsx', buffer.getvalue())
        data['stock_unavailable'] = 'нет'
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(ImportRun.objects.get().rows[0]['stock_status'], 'available')

    def test_setup_recognizes_section_with_numeric_stock_total(self):
        source = Source.objects.create(name='Прайс', supplier='Пример')
        workbook = Workbook()
        workbook.active.append(['Код', 'Название', 'Цена', 'Наличие'])
        workbook.active.append(['', 'Холодильники', '', 12])
        workbook.active.append(['A-1', 'Товар', 100, 4])
        buffer = BytesIO()
        workbook.save(buffer)
        response = self.client.post(reverse('workspace_source_setup', args=[source.pk]),
            {'file': SimpleUploadedFile('price.xlsx', buffer.getvalue()), 'col_sku': 1, 'col_name': 2,
             'col_price': 3, 'col_stock': 4, 'category_header_rows': 'on'})
        self.assertEqual(response.status_code, 302)
        run = ImportRun.objects.get()
        self.assertEqual(run.errors, [])
        self.assertEqual(run.rows[0]['source_category'], 'Холодильники')

    def test_setup_checks_headers_on_different_rows(self):
        source = Source.objects.create(name='Прайс', supplier='Пример')
        workbook = Workbook()
        workbook.active.append(['Код', 'Название', 'Цена', ''])
        workbook.active.append(['', '', '', 'Остаток'])
        workbook.active.append(['A-1', 'Товар', 100, 4])
        buffer = BytesIO()
        workbook.save(buffer)
        response = self.client.post(reverse('workspace_source_setup', args=[source.pk]),
            {'file': SimpleUploadedFile('price.xlsx', buffer.getvalue()), 'col_sku': 1, 'col_name': 2,
             'col_price': 3, 'col_stock': 4, 'header_row': 1, 'stock_header_row': 2, 'first_row': 3})
        self.assertEqual(response.status_code, 302)
        run = ImportRun.objects.get()
        self.assertEqual(run.errors, [])
        self.assertTrue(run.auto_safe_structure)
        self.assertEqual(run.template.expected_headers['2:3'], 'Остаток')

    def test_setup_supports_composite_key_and_separate_price_headers(self):
        source = Source.objects.create(name='Прайс', supplier='Пример')
        workbook = Workbook()
        workbook.active.append(['Код', 'Название', '', '', 'Артикул'])
        workbook.active.append(['', '', 'Цена', 'Остаток', ''])
        workbook.active.append(['A', 'Товар 1', 100, 4, 'A-1'])
        workbook.active.append(['A', 'Товар 2', 120, 3, 'A-2'])
        buffer = BytesIO()
        workbook.save(buffer)
        response = self.client.post(reverse('workspace_source_setup', args=[source.pk]),
            {'file': SimpleUploadedFile('price.xlsx', buffer.getvalue()), 'col_sku': 1, 'col_name': 2,
             'col_price': 3, 'col_stock': 4, 'col_article': 5, 'source_key_use_article': 'on',
             'header_row': 1, 'price_header_row': 2, 'stock_header_row': 2, 'first_row': 3})
        self.assertEqual(response.status_code, 302)
        run = ImportRun.objects.get()
        self.assertTrue(run.auto_safe_structure)
        self.assertEqual(run.errors, [])
        self.assertEqual(run.template.source_key_columns, [0, 4])
        self.assertEqual(len(run.rows), 2)
        self.assertNotEqual(run.rows[0]['sku'], run.rows[1]['sku'])

    def test_bulk_trust_requires_confirmation_and_records_action(self):
        a = Source.objects.create(name='Первый', supplier='Фирма')
        b = Source.objects.create(name='Второй', supplier='Фирма')
        url = reverse('workspace_source_trust')
        data = {'source': [a.pk, b.pk], 'mode': 'enable'}
        self.assertContains(self.client.post(url, data), 'Подтвердить изменение')
        self.assertEqual(Source.objects.filter(trusted_auto_create=True).count(), 0)
        data['confirmed'] = 'yes'
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(Source.objects.filter(trusted_auto_create=True).count(), 2)
        self.assertEqual(AuditEvent.objects.get(event='source.trust_changed').details['source_ids'], [a.pk, b.pk])
        user = get_user_model().objects.create_user('restricted', password='synthetic-password', is_staff=True)
        self.client.force_login(user)
        self.assertEqual(self.client.post(url, data).status_code, 403)

    def test_import_preview_is_readable_and_escapes_supplier_text(self):
        source = Source.objects.create(name='Прайс', supplier='Пример')
        run = ImportRun.objects.create(source=source, content_hash='x' * 64, original=b'example',
            rows=[{'source_row': 2, 'sku': '001', 'name': '<script>supplier</script>',
                   'purchase_price': '12', 'stock': '3'}],
            errors=[{'row': 2, 'error': '<img src=x>'}], status='error')
        response = self.client.get(reverse('admin:inventory_importrun_change', args=[run.pk]))
        self.assertContains(response, 'Наименование')
        self.assertContains(response, '&lt;script&gt;supplier&lt;/script&gt;')
        self.assertContains(response, '&lt;img src=x&gt;')
        self.assertNotContains(response, '<script>supplier</script>')

    def test_apply_page_requires_confirmation_and_preserves_import_checks(self):
        from .import_service import stage_configured
        source = Source.objects.create(name='Прайс', supplier='Пример', trusted_auto_create=True,
                                       auto_create_without_manufacturer=True)
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        run, _ = stage_configured(source, template, b'code;name;price;stock\n001;Item;100;2\n')
        url = reverse('workspace_import_apply', args=[run.pk])
        self.assertContains(self.client.get(url), 'Применить проверенный прайс')
        self.assertFalse(Offer.objects.exists())
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertEqual(Offer.objects.count(), 1)
        self.assertEqual(Product.objects.count(), 1)
        self.assertContains(self.client.get(url), 'уже применена')

        bad, _ = stage_configured(source, template, b'code;name;price;stock\n002;Item;invalid;2\n')
        bad_url = reverse('workspace_import_apply', args=[bad.pk])
        self.assertContains(self.client.get(bad_url), 'Сначала разберите ошибки')
        self.assertEqual(self.client.post(bad_url).status_code, 200)
        self.assertEqual(Offer.objects.count(), 1)
        user = get_user_model().objects.create_user('restricted', password='synthetic-password', is_staff=True)
        self.client.force_login(user)
        self.assertEqual(self.client.post(url).status_code, 403)

    def test_apply_can_activate_only_unchanged_verified_template(self):
        from .import_service import stage_configured
        source = Source.objects.create(name='Прайс', supplier='Пример', trusted_auto_create=True,
                                       auto_create_without_manufacturer=True)
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3},
            expected_headers={'0': 'code', '1': 'name', '2': 'price', '3': 'stock'})
        run, _ = stage_configured(source, template, b'code;name;price;stock\n001;Item;100;2\n')
        url = reverse('workspace_import_apply', args=[run.pk])
        self.assertContains(self.client.get(url), 'Активировать проверенный шаблон')
        limited = get_user_model().objects.create_user('limited-apply', password='synthetic-password', is_staff=True)
        limited.user_permissions.add(*Permission.objects.filter(content_type__app_label='inventory',
                                     codename__in=['view_importrun', 'change_offer']))
        self.client.force_login(limited)
        self.assertNotContains(self.client.get(url), 'Активировать проверенный шаблон')
        self.assertEqual(self.client.post(url, {'activate_template': 'on'}).status_code, 403)
        self.assertFalse(Offer.objects.exists())
        self.client.force_login(self.user)
        template.currency = 'USD'; template.save(update_fields=['currency'])
        self.assertContains(self.client.post(url, {'activate_template': 'on'}), 'Шаблон изменился')
        self.assertFalse(Offer.objects.exists())
        template.currency = 'BYN'; template.save(update_fields=['currency'])
        self.assertEqual(self.client.post(url, {'activate_template': 'on'}).status_code, 302)
        template.refresh_from_db()
        self.assertEqual(template.activated_fingerprint, run.template_fingerprint)
        self.assertEqual(Offer.objects.count(), 1)
