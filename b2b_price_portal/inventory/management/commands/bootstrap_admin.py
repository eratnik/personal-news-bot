import os
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    def handle(self, *args, **options):
        User = get_user_model()
        if not User.objects.filter(is_superuser=True).exists():
            username = os.environ['B2B_BOOTSTRAP_USER']
            password = os.environ['B2B_BOOTSTRAP_PASSWORD']
            if len(password) < 10:
                raise ValueError('Пароль администратора должен быть не короче 10 символов')
            User.objects.create_superuser(username=username, password=password)
