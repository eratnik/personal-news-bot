from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from unittest.mock import patch
from decimal import Decimal
from .import_service import apply_snapshot, stage_xls
from .models import Category, ImportRun, Offer, Product, Source, SourceMatch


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


class ImportSnapshotTests(TestCase):
    def setUp(self):
        self.source = Source.objects.create(name='Свой прайс', supplier='Компания')
        self.product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        self.old = Product.objects.create(code='002', manufacturer='A', article='002', name='Другой')
        Offer.objects.create(source=self.source, product=self.old, source_code='002', price=100)
        self.row = {'source_row': 9, 'sku': '001', 'name': 'Товар', 'purchase_price': Decimal('125.50'),
                    'stock': Decimal('3'), 'rrp': None}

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

    @patch('inventory.import_service.parse_xls')
    def test_large_price_change_preserves_old_snapshot(self, parser):
        SourceMatch.objects.create(source=self.source, source_code='002', product=self.old)
        row = dict(self.row, sku='002', purchase_price=Decimal('151'))
        parser.return_value = ([row], [], 0)
        run, _ = stage_xls(self.source, b'large-price-change')
        with self.assertRaisesRegex(ValueError, '50%'):
            apply_snapshot(run.pk)
        old = Offer.objects.get(source_code='002')
        self.assertTrue(old.available)
        self.assertEqual(old.price, Decimal('100'))
