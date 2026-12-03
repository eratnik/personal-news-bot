from django.core.management.base import BaseCommand
from inventory.retention import prune_history


class Command(BaseCommand):
    help = 'Применяет настройки хранения, сохраняя актуальные данные и историю заказов.'

    def handle(self, *args, **options):
        runs, publications = prune_history()
        self.stdout.write(f'Удалено загрузок: {runs}; старых выпусков: {publications}')
