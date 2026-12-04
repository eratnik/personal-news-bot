"""Cross-source acceptance checks; the real XLS fixture is never committed."""
import os
from io import BytesIO
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch
from email.message import EmailMessage
from django.test import TestCase
from openpyxl import Workbook
from price_import import parse_xls
from .import_service import apply_snapshot, check_url, stage_configured
from .incoming_mail import process_message
from .models import Mailbox, MailFilter, MailMessage, Offer, Product, Source, SourceMatch, SourceTemplate


@skipUnless(os.environ.get('B2B_ACCEPTANCE_XLS'), 'Передайте путь к частному XLS-образцу в B2B_ACCEPTANCE_XLS')
class ThreeSourceAcceptance(TestCase):
    def test_trusted_own_workbook_creates_cards_without_manufacturer(self):
        content = Path(os.environ['B2B_ACCEPTANCE_XLS']).read_bytes()
        source = Source.objects.create(name='Собственный прайс', supplier='Тест', trusted_auto_create=True,
                                       auto_create_without_manufacturer=True)
        template = SourceTemplate.objects.create(source=source, name='XLS', version=1, file_type='xls',
            sheet=0, first_row=6, header_row=3, category_header_rows=True,
            columns={'sku': 0, 'name': 5, 'price': 14, 'stock': 15, 'rrp': 13},
            expected_headers={'3:0': 'артикул', '3:5': 'номенклатура',
                              '3:14': 'цены поставщика (без ндс)', '5:15': 'остаток'})
        run, _ = stage_configured(source, template, content)
        self.assertTrue(run.auto_safe_structure)
        self.assertFalse(run.errors)
        self.assertGreater(len(run.rows), 0)
        apply_snapshot(run.pk)
        self.assertEqual(SourceMatch.objects.filter(source=source).count(), len(run.rows))
        self.assertEqual(Product.objects.filter(manufacturer='').count(), len(run.rows))

    def test_xlsx_https_csv_and_mail_xls_join_and_gtin_conflicts(self):
        path = Path(os.environ['B2B_ACCEPTANCE_XLS'])
        parsed, errors, _ = parse_xls(path)
        self.assertFalse(errors)
        product = Product.objects.create(code='00123', manufacturer='BRAND', article='00123',
                                         name='Товар A', gtin='0012345678905')
        other = Product.objects.create(code='123', manufacturer='BRAND', article='123', name='Товар B')

        mail_source = Source.objects.create(name='Почтовый XLS', supplier='S1')
        SourceMatch.objects.create(source=mail_source, source_code=parsed[0]['sku'], product=product)
        for index, row in enumerate(parsed[1:], 1):
            item = Product.objects.create(code=f'OTHER{index}', manufacturer='BRAND', article=f'OTHER{index}', name='Другой товар')
            SourceMatch.objects.create(source=mail_source, source_code=row['sku'], product=item)
        mailbox = Mailbox.objects.create(name='Тест', host='imap.example.test', username='test', password_env='TEST')
        MailFilter.objects.create(mailbox=mailbox, source=mail_source, sender='supplier@example.test')
        message = EmailMessage()
        message['From'] = 'supplier@example.test'
        message.add_attachment(path.read_bytes(), maintype='application', subtype='vnd.ms-excel', filename='price.xls')
        process_message(mailbox, '1', '1', message.as_bytes())
        mail = MailMessage.objects.get()
        self.assertEqual(mail.status, 'review')
        apply_snapshot(mail.import_run_id)

        csv_source = Source.objects.create(name='HTTPS CSV', supplier='S2', url='https://supplier.example.test/price.csv',
                                           allowed_hosts=['supplier.example.test'])
        csv_template = SourceTemplate.objects.create(source=csv_source, name='CSV', version=1, file_type='csv',
                         default_manufacturer='BRAND', columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'gtin': 4})
        csv_source.url_template = csv_template
        csv_source.save()
        csv_content = b'code;name;price;stock;gtin\n00123;A;100;3;0012345678905\n123;B;99;1;\n'
        with patch('inventory.import_service.download_https', return_value=csv_content):
            run, _ = check_url(csv_source)
        apply_snapshot(run.pk)

        xlsx_source = Source.objects.create(name='Собственный XLSX', supplier='S3')
        template = SourceTemplate.objects.create(source=xlsx_source, name='XLSX', version=1, file_type='xlsx',
                       default_manufacturer='BRAND', columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        wb = Workbook()
        wb.active.append(['Код', 'Имя', 'Цена', 'Остаток'])
        wb.active.append(['00123', 'A', 114, 2])
        content = BytesIO()
        wb.save(content)
        run, _ = stage_configured(xlsx_source, template, content.getvalue())
        apply_snapshot(run.pk)

        self.assertEqual(Offer.objects.filter(product=product, available=True).count(), 3)
        self.assertEqual(Offer.objects.get(source=csv_source, source_code='123').product, other)
        bad, _ = stage_configured(csv_source, csv_template, csv_content.replace(b'0012345678905', b'9876543210123'))
        with self.assertRaisesRegex(ValueError, 'GTIN'):
            apply_snapshot(bad.pk)


@skipUnless(os.environ.get('B2B_SUPPLIER_SAMPLE_XLSX'), 'Передайте путь к частному примеру XLSX')
class SupplierWorkbookAcceptance(TestCase):
    def test_setup_wizard_accepts_supplier_composite_key(self):
        from django.contrib.auth import get_user_model
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.urls import reverse
        from .models import ImportRun
        source = Source.objects.create(name='Образец', supplier='Тест')
        user = get_user_model().objects.create_superuser('wizard', 'test@example.test', 'synthetic-password')
        self.client.force_login(user)
        content = Path(os.environ['B2B_SUPPLIER_SAMPLE_XLSX']).read_bytes()
        response = self.client.post(reverse('workspace_source_setup', args=[source.pk]), {
            'file': SimpleUploadedFile('sample.xlsx', content), 'sheet': 1, 'first_row': 4,
            'header_row': 1, 'price_header_row': 3, 'stock_header_row': 3,
            'col_sku': 1, 'col_name': 2, 'col_price': 3, 'col_stock': 5,
            'col_article': 8, 'source_key_use_article': 'on', 'category_header_rows': 'on'})
        self.assertEqual(response.status_code, 302)
        run = ImportRun.objects.get(source=source)
        self.assertTrue(run.auto_safe_structure)
        self.assertGreater(len(run.rows), 9000)
        self.assertEqual(len(run.errors), 1)

    def test_isolated_review_import_publication_and_customer_export(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse
        from django.utils import timezone
        from openpyxl import load_workbook
        from .delivery import deliver, issue_token, queue_delivery
        from .models import Category, CustomerOrder, Delivery, ImportRowExclusion, MailRecipient, Organisation, PriceProfile, SourceCategoryMap
        from .sales import publish_profile

        content = Path(os.environ['B2B_SUPPLIER_SAMPLE_XLSX']).read_bytes()
        source = Source.objects.create(name='Тестовый источник', supplier='Тест')
        template = SourceTemplate.objects.create(source=source, name='Проверка', version=1, file_type='xlsx',
            sheet=0, first_row=4, category_header_rows=True,
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 4}, source_key_columns=[0, 7],
            expected_headers={'1:0': 'Код', '1:1': 'Наименование', '1:7': 'Артикул',
                              '3:2': 'Цена', '3:4': 'Количество'})
        run, _ = stage_configured(source, template, content)
        self.assertTrue(run.auto_safe_structure)
        self.assertGreater(len(run.rows), 9000)
        self.assertEqual(len(run.errors), 1)
        self.assertIn('Составной ключ', run.errors[0]['error'])
        self.assertEqual(run.status, 'error')
        with self.assertRaises(ValueError):
            apply_snapshot(run.pk)
        ImportRowExclusion.objects.create(run=run, row_number=run.errors[0]['row'], reason='Изолированная проверка')

        products = [Product(code=f'TEST-{i:06}', manufacturer='TEST', manufacturer_norm='test',
                            article=f'A{i:06}', article_norm=f'a{i:06}', name='Тестовая карточка')
                    for i in range(len(run.rows))]
        Product.objects.bulk_create(products, batch_size=500)
        SourceMatch.objects.bulk_create([SourceMatch(source=source, source_code=row['sku'], product=product)
                                         for row, product in zip(run.rows, products)], batch_size=500)
        category_name = next(row['source_category'] for row in run.rows if row.get('source_category'))
        category = Category.objects.create(name='Тестовая категория')
        SourceCategoryMap.objects.create(source=source, source_category=category_name, category=category)
        apply_snapshot(run.pk, allow_excluded=True)
        self.assertEqual(Offer.objects.filter(source=source, available=True).count(), len(run.rows))
        self.assertTrue(Product.objects.filter(category=category).exists())
        profile = PriceProfile.objects.create(name='Тестовый покупатель')
        profile.allowed_sources.add(source)
        publication = publish_profile(profile.pk)
        self.assertGreater(publication.lines.count(), 0)
        org = Organisation.objects.create(name='Тестовая организация', profile=profile)
        user = get_user_model().objects.create_user('sample-buyer', password='synthetic-password')
        org.users.add(user)
        self.client.force_login(user)
        workbook = self.client.get(reverse('buyer_download', args=[org.pk]))
        by_link = self.client.get(reverse('token_download', args=[issue_token(org)]))
        self.assertEqual((workbook.status_code, by_link.status_code), (200, 200))
        first = list(load_workbook(BytesIO(workbook.content), read_only=True, data_only=True).active.values)
        second = list(load_workbook(BytesIO(by_link.content), read_only=True, data_only=True).active.values)
        self.assertEqual(first, second)
        self.assertEqual(len(first) - 1, publication.lines.count())
        recipient = MailRecipient.objects.create(organisation=org, email='buyer@example.test', mode='attachment')
        job, created = queue_delivery(recipient, publication, timezone.now())
        self.assertTrue(created)
        with patch.dict('os.environ', {'B2B_SMTP_HOST': 'smtp.example.test', 'B2B_SMTP_FROM': 'from@example.test'}), \
             patch('inventory.delivery.smtplib.SMTP') as smtp_class:
            smtp = smtp_class.return_value
            smtp.send_message.return_value = {}
            deliver(job.pk)
            sent = next(smtp.send_message.call_args.args[0].iter_attachments()).get_payload(decode=True)
        self.assertEqual(Delivery.objects.get(pk=job.pk).status, 'sent')
        mailed = list(load_workbook(BytesIO(sent), read_only=True, data_only=True).active.values)
        self.assertEqual(first, mailed)

        line = publication.lines.filter(quantity__gte=1).first()
        self.assertIsNotNone(line)
        self.assertEqual(self.client.post(reverse('buyer_add', args=[org.pk, line.pk]), {'quantity': '1'}).status_code, 302)
        key = self.client.session['cart'][str(org.pk)]['key']
        checkout = {'address': 'Тестовый адрес', 'contact': 'Тестовый контакт', 'idempotency_key': key}
        cart_url = reverse('buyer_cart', args=[org.pk])
        order_response = self.client.post(cart_url, checkout)
        self.assertEqual(order_response.status_code, 302)
        self.assertEqual(self.client.post(cart_url, checkout).url, order_response.url)
        order = CustomerOrder.objects.get(organisation=org)
        self.assertEqual(order.address, 'Тестовый адрес')
        self.assertEqual(order.lines.get().sku, line.sku)
