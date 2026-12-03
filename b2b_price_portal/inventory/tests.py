from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from unittest.mock import patch
from decimal import Decimal
from .import_service import apply_snapshot, stage_xls
from .models import Category, CustomerOrder, ImportRun, Offer, Organisation, PriceProfile, Product, Source, SourceMatch
from .sales import place_order, publish_profile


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


class PublicationOrderTests(TestCase):
    def setUp(self):
        self.source = Source.objects.create(name='Прайс', supplier='Компания')
        self.product = Product.objects.create(code='001', manufacturer='A', article='001', name='Товар')
        self.offer = Offer.objects.create(source=self.source, product=self.product, source_code='001', price=100, quantity=3)
        self.profile = PriceProfile.objects.create(name='Опт', markup=Decimal('.15'))
        self.org = Organisation.objects.create(name='Покупатель', profile=self.profile)

    def test_publication_order_and_idempotency(self):
        publication = publish_profile(self.profile.pk)
        line = publication.lines.get()
        self.assertEqual(line.price, Decimal('115'))
        order = place_order(self.org, publication.pk, 'key', 'Минск, адрес', 'Контакт', '', {line.pk: Decimal('2')})
        again = place_order(self.org, publication.pk, 'key', '', '', '', {})
        self.assertEqual(order.pk, again.pk)
        self.assertEqual(order.total, Decimal('230'))
        self.assertEqual(CustomerOrder.objects.count(), 1)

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


class RegistrationTests(TestCase):
    def test_registration_is_inactive_until_review(self):
        response = self.client.post(reverse('buyer_register'), {'username': 'newbuyer',
            'email': 'buyer@example.test', 'organisation_name': 'Компания',
            'password1': 'long-enough-pass-123', 'password2': 'long-enough-pass-123'})
        self.assertEqual(response.status_code, 200)
        user = get_user_model().objects.get(username='newbuyer')
        self.assertFalse(user.is_active)
        self.assertEqual(user.registrationrequest.organisation_name, 'Компания')
        self.assertFalse(self.client.login(username='newbuyer', password='long-enough-pass-123'))
