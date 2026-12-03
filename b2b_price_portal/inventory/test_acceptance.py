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
