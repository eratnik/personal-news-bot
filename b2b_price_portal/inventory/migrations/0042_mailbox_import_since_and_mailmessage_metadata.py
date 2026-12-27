from django.db import migrations, models
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [('inventory', '0041_remove_product_product_brand_article_unique_and_more')]
    operations = [
        migrations.AddField(model_name='mailbox', name='import_since', field=models.DateTimeField(default=django.utils.timezone.now, editable=False, verbose_name='Получать письма начиная с')),
        migrations.AddField(model_name='mailmessage', name='received_at', field=models.DateTimeField(blank=True, null=True, verbose_name='Дата получения')),
        migrations.AddField(model_name='mailmessage', name='sender', field=models.CharField(blank=True, max_length=320, verbose_name='Отправитель')),
        migrations.AddField(model_name='mailmessage', name='subject', field=models.CharField(blank=True, max_length=500, verbose_name='Тема')),
        migrations.AddField(model_name='mailmessage', name='attachment_names', field=models.TextField(blank=True, verbose_name='Вложения')),
    ]
