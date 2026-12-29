from decimal import Decimal
from io import BytesIO

from django.test import TestCase
from openpyxl import load_workbook

from .delivery import customer_content_hash, publication_xlsx
from .import_service import apply_snapshot, stage_configured
from .models import Offer, PriceProfile, Product, Source, SourceMatch, SourceTemplate
from .sales import prepare_profile


class ImportAvailabilityTests(TestCase):
    def setUp(self):
        self.source = Source.objects.create(name='Поставщик', supplier='Компания')
        self.product = Product.objects.create(code='P1', manufacturer='A', article='M1', name='Товар')
        SourceMatch.objects.create(source=self.source, source_code='001', product=self.product)

    def template(self, columns, **kwargs):
        return SourceTemplate.objects.create(source=self.source, name='CSV', version=1,
            file_type='csv', columns=columns, **kwargs)

    def test_two_warehouses_sum_without_treating_both_missing_as_zero(self):
        template = self.template({'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'stock_extra': 4},
                                 category_header_rows=True)
        data = 'код;имя;цена;остаток1;остаток2\n;Раздел;;;9\n001;Товар;20;2;3\n'.encode()
        run, _ = stage_configured(self.source, template, data)
        self.assertEqual(run.errors, [])
        self.assertEqual(run.rows[0]['stock'], '5')
        self.assertEqual(run.rows[0]['source_category'], 'Раздел')
        apply_snapshot(run.pk)
        self.assertEqual(Offer.objects.get(source=self.source).quantity, Decimal('5'))
        empty, _ = stage_configured(self.source, template, data.replace(b';2;3', b';;'))
        self.assertEqual(empty.rows[0]['stock_status'], 'unknown')
        self.assertIsNone(empty.rows[0]['stock'])

    def test_positive_range_on_order_is_published_without_inventing_stock(self):
        template = self.template({'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'availability': 4})
        data = 'код;имя;цена;остаток;статус\n001;Товар;20;> 10;под заказ\n'.encode()
        run, _ = stage_configured(self.source, template, data)
        self.assertEqual(run.errors, [])
        self.assertEqual((run.rows[0]['stock'], run.rows[0]['stock_status'], run.rows[0]['on_order']),
                         (None, 'positive', True))
        apply_snapshot(run.pk)
        profile = PriceProfile.objects.create(name='Опт')
        draft = prepare_profile(profile.pk)
        line = draft.lines.get()
        self.assertTrue(line.on_order)
        self.assertIsNone(line.quantity)
        self.assertTrue(line.requires_confirmation)
        self.assertFalse(line.allow_unquantified_order)
        sheet = load_workbook(BytesIO(publication_xlsx(draft)), data_only=True).active
        self.assertEqual(sheet['G2'].value, 'Под заказ')
        self.assertEqual(sheet['E2'].value, 'В наличии, количество уточняется')
        on_order_hash = customer_content_hash(draft)
        offer = Offer.objects.get(source=self.source)
        offer.on_order = False
        offer.save()
        self.assertNotEqual(customer_content_hash(prepare_profile(profile.pk)), on_order_hash)

    def test_explicit_interpretation_and_unknown_status_fail_closed(self):
        template = self.template({'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'availability': 4},
                                 stock_values={'> 10': 7})
        data = 'код;имя;цена;остаток;статус\n001;Товар;20;> 10;в наличии\n'.encode()
        run, _ = stage_configured(self.source, template, data)
        self.assertEqual(run.rows[0]['stock'], '7')
        bad, _ = stage_configured(self.source, template, data.replace('в наличии'.encode(), 'неизвестно'.encode()))
        self.assertEqual(bad.status, 'error')
        self.assertIn('Неизвестный статус', bad.errors[0]['error'])

    def test_transit_is_available_to_order_and_date_is_preserved(self):
        template = self.template({'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'availability': 4})
        data = 'код;имя;цена;остаток;статус\n001;Товар;20;0;Транзит | 16.01.2027\n'.encode()
        run, _ = stage_configured(self.source, template, data)
        self.assertEqual(run.errors, [])
        self.assertEqual((run.rows[0]['stock'], run.rows[0]['stock_status'], run.rows[0]['on_order'],
                          run.rows[0]['expected_date']), (None, 'positive', True, '2027-01-16'))
        apply_snapshot(run.pk)
        line = prepare_profile(PriceProfile.objects.create(name='Опт').pk).lines.get()
        self.assertTrue(line.on_order)
        self.assertEqual(line.expected_date.isoformat(), '2027-01-16')
        sheet = load_workbook(BytesIO(publication_xlsx(line.publication)), data_only=True).active
        self.assertEqual(sheet['F2'].value.date().isoformat(), '2027-01-16')
        self.assertEqual(sheet['G2'].value, 'Под заказ')

    def test_transit_rejects_bad_or_contradictory_dates(self):
        template = self.template({'sku': 0, 'name': 1, 'price': 2, 'stock': 3,
                                  'availability': 4, 'expected_date': 5})
        data = 'код;имя;цена;остаток;статус;дата\n001;Товар;20;1;Транзит | 16.01.2027;17.01.2027\n'.encode()
        run, _ = stage_configured(self.source, template, data)
        self.assertIn('Даты транзита и поступления различаются', run.errors[0]['error'])
        bad, _ = stage_configured(self.source, template, data.replace(b'16.01.2027', b'31.02.2027'))
        self.assertIn('Некорректная дата транзита', bad.errors[0]['error'])

    def test_own_catalogue_keeps_source_codes_and_rejects_collisions_atomically(self):
        self.source.trusted_auto_create = True
        self.source.auto_create_without_manufacturer = True
        self.source.use_source_code_for_product = True
        self.source.save()
        template = self.template({'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        data = 'код;имя;цена;остаток\n001;Товар;20;1\n009;Новый;30;2\n'.encode()
        # A pre-existing connection with a different internal code needs review.
        run, _ = stage_configured(self.source, template, data)
        with self.assertRaisesMessage(ValueError, 'не совпадает с основным каталогом'):
            apply_snapshot(run.pk)
        self.assertFalse(Product.objects.filter(code='009').exists())
        self.product.code = '001'
        self.product.save()
        apply_snapshot(run.pk)
        self.assertTrue(Product.objects.filter(code='009', name='Новый').exists())

    def test_own_catalogue_requires_a_trusted_source(self):
        self.source.use_source_code_for_product = True
        self.source.save()
        template = self.template({'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        run, _ = stage_configured(self.source, template, b'code;name;price;stock\n001;Item;20;1\n')
        with self.assertRaisesMessage(ValueError, 'требуется доверенный источник'):
            apply_snapshot(run.pk)

    def test_changing_catalogue_role_requires_rechecking_staged_file(self):
        template = self.template({'sku': 0, 'name': 1, 'price': 2, 'stock': 3})
        run, _ = stage_configured(self.source, template, b'code;name;price;stock\n001;Item;20;1\n')
        self.source.trusted_auto_create = True
        self.source.use_source_code_for_product = True
        self.source.save()
        with self.assertRaisesMessage(ValueError, 'повторите проверку файла'):
            apply_snapshot(run.pk)
