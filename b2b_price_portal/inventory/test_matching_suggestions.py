from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .import_service import apply_snapshot, approve_gtin_mismatch, stage_configured
from .matching import CandidateIndex
from .models import AuditEvent, ImportRun, Product, Source, SourceMatch, SourceTemplate


class MatchingSuggestionTests(TestCase):
    def setUp(self):
        self.base = Product.objects.create(code='base', manufacturer='Gefest', article='ДГЭ 621-01',
                                           name='Духовка ДГЭ 621-01', gtin='111')
        self.white = Product.objects.create(code='white', manufacturer='Gefest', article='ДГЭ 621-01 Б',
                                            name='Духовка ДГЭ 621-01 Б', gtin='222')

    def test_suggestions_preserve_modification_and_show_barcode_conflict(self):
        index = CandidateIndex(Product.objects.all())
        row = {'name': 'Газовый духовой шкаф GEFEST ДГЭ 621-01 Б',
               'manufacturer': 'GEFEST', 'gtin': '333'}
        candidates = index.suggest(row)
        self.assertEqual(candidates[0]['product'], self.white)
        self.assertTrue(candidates[0]['conflict'])
        self.assertIn('штрихкоды различаются', candidates[0]['reason'])
        # A prefix is merely a suggestion and must not become an automatic link.
        self.assertIn(self.base, [item['product'] for item in candidates])
        base_candidate = next(item for item in candidates if item['product'] == self.base)
        self.assertIn('проверьте модификацию', base_candidate['reason'])
        self.assertFalse(base_candidate['gtin_reviewable'])
        self.assertFalse(SourceMatch.objects.exists())

    def test_matching_barcode_is_a_hint_and_duplicate_barcode_is_conflict(self):
        Product.objects.create(code='duplicate', manufacturer='B', article='M2', name='Другой', gtin='222')
        result = CandidateIndex(Product.objects.all()).suggest({'name': 'Неизвестный товар', 'gtin': '222'})
        self.assertEqual(len(result), 2)
        self.assertTrue(all(item['conflict'] for item in result))

    def test_unknown_modification_requires_review_even_without_a_catalogue_variant(self):
        index = CandidateIndex([self.base])
        for suffix in ('Б', 'Н3', 'K53'):
            row = {'name': 'Газовый духовой шкаф GEFEST ДГЭ 621-01 ' + suffix,
                   'manufacturer': 'GEFEST', 'gtin': '333'}
            candidate = index.suggest(row)[0]
            self.assertTrue(candidate['conflict'])
            self.assertFalse(candidate['gtin_reviewable'])
            self.assertIn('проверьте модификацию', candidate['reason'])
        plain = index.suggest({'name': 'Духовой шкаф Gefest ДГЭ 621-01 черный',
                               'manufacturer': 'Gefest', 'gtin': '111'})[0]
        self.assertFalse(plain['conflict'])

    def test_review_filters_before_pagination_and_keeps_decisions_unchanged(self):
        source = Source.objects.create(name='Поставщик', supplier='Компания')
        rows = [{'source_row': n + 2, 'sku': f'X{n}', 'name': f'Панель {n}',
                 'manufacturer': '', 'article': '', 'gtin': ''} for n in range(101)]
        rows.append({'source_row': 103, 'sku': 'conflict', 'name': 'Духовка', 'gtin': '999'})
        run = ImportRun.objects.create(source=source, content_hash='filters', template_fingerprint='x',
                                       status='review', rows=rows)
        SourceMatch.objects.create(source=source, source_code='conflict', product=self.base)
        user = get_user_model().objects.create_superuser('filter-reviewer', password='synthetic-password')
        self.client.force_login(user)
        url = reverse('admin:inventory_importrun_changelist')
        data = {'action': 'review_unmatched', '_selected_action': str(run.pk),
                'review_query': 'панель', 'review_reason': 'Нет соответствующей карточки', 'page': 2}
        response = self.client.post(url, data)
        self.assertEqual(response.context['total_issues'], 102)
        self.assertEqual(response.context['page'].paginator.count, 101)
        self.assertEqual(len(response.context['page']), 1)
        self.assertEqual(response.context['page'][0]['code'], 'X100')
        self.assertContains(response, 'name="review_query" value="панель"')
        response = self.client.post(url, {**data, 'review_query': '', 'review_reason': 'Конфликт GTIN', 'page': 1})
        self.assertEqual(response.context['page'].paginator.count, 1)
        self.assertEqual(response.context['page'][0]['code'], 'conflict')
        self.assertEqual(SourceMatch.objects.count(), 1)

    def test_admin_review_shows_candidates_without_creating_a_link(self):
        source = Source.objects.create(name='Поставщик', supplier='Компания')
        run = ImportRun.objects.create(source=source, content_hash='x', template_fingerprint='x', status='review',
            rows=[{'source_row': 2, 'sku': 'external', 'name': 'Газовый духовой шкаф GEFEST ДГЭ 621-01 Б',
                   'manufacturer': 'GEFEST', 'article': 'external', 'gtin': '333'}])
        user = get_user_model().objects.create_superuser('reviewer', password='password')
        self.client.force_login(user)
        response = self.client.post(reverse('admin:inventory_importrun_changelist'),
                                   {'action': 'review_unmatched', '_selected_action': str(run.pk)})
        self.assertContains(response, 'Духовка ДГЭ 621-01 Б')
        self.assertContains(response, 'штрихкоды различаются')
        self.assertFalse(SourceMatch.objects.exists())

    def test_explicit_review_applies_only_the_recorded_gtin_pair(self):
        source = Source.objects.create(name='Поставщик', supplier='Компания')
        template = SourceTemplate.objects.create(source=source, name='CSV', version=1, file_type='csv',
            columns={'sku': 0, 'name': 1, 'price': 2, 'stock': 3, 'manufacturer': 4, 'gtin': 5})
        data = 'код;имя;цена;остаток;бренд;штрихкод\nX;Духовка ДГЭ 621-01 Б;10;1;Gefest;333\n'.encode()
        run, _ = stage_configured(source, template, data)
        self.assertEqual(run.errors, [])
        user = get_user_model().objects.create_superuser('reviewer', password='password')
        with self.assertRaisesMessage(ValueError, 'Нет подтверждённых соответствий'):
            apply_snapshot(run.pk)
        with self.assertRaisesMessage(ValueError, 'причину'):
            approve_gtin_mismatch(run.pk, 2, self.white.pk, user, '')
        match = approve_gtin_mismatch(run.pk, 2, self.white.pk, user, 'Проверили маркировку')
        self.assertEqual((match.reviewed_source_gtin, match.reviewed_product_gtin), ('333', '222'))
        self.assertTrue(AuditEvent.objects.filter(event='match.gtin_mismatch_approved').exists())
        apply_snapshot(run.pk)
        newer, _ = stage_configured(source, template, data.replace(b'333', b'444'))
        with self.assertRaisesMessage(ValueError, 'Конфликт GTIN'):
            apply_snapshot(newer.pk)

    def test_review_never_overrides_another_product_using_the_gtin(self):
        source = Source.objects.create(name='Поставщик', supplier='Компания')
        run = ImportRun.objects.create(source=source, content_hash='x', template_fingerprint='x', status='review',
            rows=[{'source_row': 2, 'sku': 'external', 'name': 'Товар', 'gtin': '111'}])
        user = get_user_model().objects.create_superuser('reviewer', password='password')
        with self.assertRaisesMessage(ValueError, 'другой карточкой'):
            approve_gtin_mismatch(run.pk, 2, self.white.pk, user, 'Проверили')
        self.assertFalse(SourceMatch.objects.exists())

    def test_conflict_review_requires_explicit_confirmation(self):
        source = Source.objects.create(name='Поставщик', supplier='Компания')
        run = ImportRun.objects.create(source=source, content_hash='x', template_fingerprint='x', status='review',
            rows=[{'source_row': 2, 'sku': 'external', 'name': 'Товар', 'gtin': '333'}])
        user = get_user_model().objects.create_superuser('reviewer', password='password')
        self.client.force_login(user)
        url = reverse('admin:inventory_review_gtin', args=[run.pk, 2, self.white.pk])
        self.assertContains(self.client.get(url), '333')
        self.assertContains(self.client.post(url, {'reason': 'Проверили'}), 'Подтвердите проверку')
        self.assertFalse(SourceMatch.objects.exists())
        self.assertEqual(self.client.post(url, {'reason': 'Проверили', 'confirm': 'on'}).status_code, 302)
        self.assertEqual(SourceMatch.objects.get().reviewed_source_gtin, '333')
        response = self.client.post(reverse('admin:inventory_importrun_changelist'),
                                    {'action': 'review_unmatched', '_selected_action': str(run.pk)})
        self.assertContains(response, 'Позиций для проверки не найдено')
