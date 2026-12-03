from decimal import Decimal
from django.core.management.base import BaseCommand
from inventory.models import Category, Offer, Organisation, PriceProfile, Product, Source


class Command(BaseCommand):
    help = 'Добавляет изолированные демонстрационные записи; повторный запуск их не перезаписывает.'

    def handle(self, *args, **options):
        category, _ = Category.objects.get_or_create(name='DEMO — техника')
        product, _ = Product.objects.get_or_create(code='DEMO-00123', defaults={
            'manufacturer': 'DEMO', 'article': '00123', 'name': 'DEMO — холодильник', 'category': category})
        sources = []
        for index, price, quantity, included, vat in [(1, '100', '3', False, None),
                                                       (2, '96', '0', False, None),
                                                       (3, '114', '2', True, Decimal('.2'))]:
            source, _ = Source.objects.get_or_create(name=f'DEMO — источник {index}',
                        defaults={'supplier': f'DEMO — поставщик {index}', 'priority': index})
            sources.append(source)
            Offer.objects.get_or_create(source=source, source_code='DEMO-00123', defaults={
                'product': product, 'price': Decimal(price), 'quantity': Decimal(quantity),
                'vat_included': included, 'vat_rate': vat})
        for name, markup in [('DEMO — покупатель А', '.15'), ('DEMO — покупатель Б', '.25')]:
            profile, created = PriceProfile.objects.get_or_create(name=name, defaults={'markup': Decimal(markup)})
            if created:
                profile.allowed_sources.set(sources)
                profile.allowed_categories.add(category)
            Organisation.objects.get_or_create(name=name, profile=profile)
        self.stdout.write('Демонстрационные записи созданы. Пользователям назначьте организации отдельно.')
