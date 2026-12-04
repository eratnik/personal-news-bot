from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from .import_service import apply_snapshot, stage_configured
from .models import AuditEvent, Product, Source, SourceMatch, SourceTemplate


class ManufacturerWorkflowTests(TestCase):
    def setUp(self):
        self.source = Source.objects.create(name='Прайс', supplier='Фирма', trusted_auto_create=True,
                                            auto_create_without_manufacturer=True)
        self.template = SourceTemplate.objects.create(source=self.source, name='CSV', version=1, file_type='csv',
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3}, manufacturer_keywords=['ATLANT', 'BOSCH'])

    def test_extract_unambiguous_brand_and_create_unknown_without_guessing(self):
        content = ('code;name;price;stock\n001;ATLANT refrigerator;100;2\n002;Unknown product;120;3\n'
                   '003;ATLANT BOSCH ambiguous;140;4\n004;ATLANTIC product;150;1\n').encode()
        run, _ = stage_configured(self.source, self.template, content)
        self.assertEqual(run.errors, [])
        self.assertEqual([row['manufacturer'] for row in run.rows], ['ATLANT', '', '', ''])
        apply_snapshot(run.pk)
        products = {match.source_code: match.product for match in SourceMatch.objects.filter(source=self.source).select_related('product')}
        self.assertEqual(products['001'].manufacturer, 'ATLANT')
        self.assertEqual(products['002'].manufacturer, '')
        self.assertEqual(products['002'].article, '')
        self.assertEqual(products['003'].manufacturer, '')
        self.assertEqual(len({product.code for product in products.values()}), 4)

    def test_bulk_assignment_and_conflict_rollback(self):
        user = get_user_model().objects.create_superuser('owner', 'owner@example.test', 'synthetic-password')
        self.client.force_login(user)
        a = Product.objects.create(code='A', name='A', manufacturer='', article='')
        b = Product.objects.create(code='B', name='B', manufacturer='', article='')
        url = reverse('admin:inventory_product_changelist')
        data = {'action': 'assign_manufacturer', '_selected_action': [a.pk, b.pk], 'apply': '1',
                'manufacturer': 'ATLANT', 'only_missing': 'on'}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.manufacturer, b.manufacturer), ('ATLANT', 'ATLANT'))
        self.assertEqual(a.manufacturer_norm, 'atlant')
        self.assertEqual(AuditEvent.objects.get(event='catalog.manufacturer_assigned').details['count'], 2)

        Product.objects.create(code='C', name='Existing', manufacturer='Bosch', article='ABC')
        pending = Product.objects.create(code='D', name='Pending', manufacturer='', article='abc')
        data.update(_selected_action=[pending.pk], manufacturer='BOSCH')
        self.assertContains(self.client.post(url, data), 'уже есть товар')
        pending.refresh_from_db()
        self.assertEqual(pending.manufacturer, '')

    def test_untrusted_source_does_not_create_unknown_products(self):
        self.source.trusted_auto_create = False
        self.source.save()
        run, _ = stage_configured(self.source, self.template, b'code;name;price;stock\n001;Unknown;100;2\n')
        with self.assertRaisesRegex(ValueError, 'соответствий'):
            apply_snapshot(run.pk)
        self.assertFalse(Product.objects.exists())

    def test_existing_trusted_source_does_not_create_unknown_without_opt_in(self):
        self.source.auto_create_without_manufacturer = False
        self.source.save()
        run, _ = stage_configured(self.source, self.template, b'code;name;price;stock\n001;Unknown;100;2\n')
        with self.assertRaisesRegex(ValueError, 'соответствий'):
            apply_snapshot(run.pk)
        self.assertFalse(Product.objects.exists())

    def test_wizard_stores_brand_dictionary_for_future_imports(self):
        user = get_user_model().objects.create_superuser('owner', 'owner@example.test', 'synthetic-password')
        self.client.force_login(user)
        response = self.client.post(reverse('workspace_source_setup', args=[self.source.pk]), {
            'file': SimpleUploadedFile('sample.csv', b'code;name;price;stock\n001;ATLANT refrigerator;100;2\n'),
            'col_sku': 1, 'col_name': 2, 'col_price': 3, 'col_stock': 4,
            'manufacturer_keywords': 'ATLANT\nBosch\natlant\n'})
        self.assertEqual(response.status_code, 302)
        template = self.source.templates.get(name='Мастер настройки')
        self.assertEqual(template.manufacturer_keywords, ['ATLANT', 'Bosch'])
        run = template.importrun_set.get()
        self.assertEqual(run.rows[0]['manufacturer'], 'ATLANT')
