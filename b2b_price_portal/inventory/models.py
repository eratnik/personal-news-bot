from django.db import models
from django.conf import settings


class Category(models.Model):
    name = models.CharField('Название', max_length=200, unique=True)

    class Meta:
        verbose_name = 'Категория'
        verbose_name_plural = 'Категории'
        ordering = ['name']

    def __str__(self): return self.name


class Product(models.Model):
    code = models.CharField('Внутренний код', max_length=100, unique=True)
    manufacturer = models.CharField('Производитель', max_length=200)
    article = models.CharField('Артикул производителя', max_length=200)
    name = models.CharField('Наименование', max_length=500)
    category = models.ForeignKey(Category, verbose_name='Категория', null=True, blank=True,
                                 on_delete=models.PROTECT)
    unit = models.CharField('Единица', max_length=40, default='шт.')
    gtin = models.CharField('GTIN', max_length=32, blank=True)

    class Meta:
        verbose_name = 'Товар'
        verbose_name_plural = 'Товары'
        constraints = [models.UniqueConstraint(fields=['manufacturer', 'article'], name='product_brand_article_unique')]

    def __str__(self): return f'{self.code} — {self.name}'


class Source(models.Model):
    name = models.CharField('Название', max_length=200)
    supplier = models.CharField('Поставщик', max_length=200)
    active = models.BooleanField('Активен', default=True)
    max_age_hours = models.PositiveIntegerField('Предельный возраст, часов', default=24)

    class Meta:
        verbose_name = 'Источник'
        verbose_name_plural = 'Источники'

    def __str__(self): return self.name


class Offer(models.Model):
    product = models.ForeignKey(Product, verbose_name='Товар', on_delete=models.PROTECT, related_name='offers')
    source = models.ForeignKey(Source, verbose_name='Источник', on_delete=models.PROTECT, related_name='offers')
    source_code = models.CharField('Код источника', max_length=200)
    price = models.DecimalField('Цена', max_digits=18, decimal_places=4)
    currency = models.CharField('Валюта', max_length=3, default='BYN')
    vat_included = models.BooleanField('Цена включает НДС', default=False)
    quantity = models.DecimalField('Количество', max_digits=18, decimal_places=3, null=True, blank=True)
    available = models.BooleanField('В текущем снимке', default=True)
    expected_date = models.DateField('Ориентировочная дата поступления', null=True, blank=True)
    updated_at = models.DateTimeField('Обновлено', auto_now=True)

    class Meta:
        verbose_name = 'Предложение'
        verbose_name_plural = 'Предложения'
        constraints = [models.UniqueConstraint(fields=['source', 'source_code'], name='source_offer_code_unique')]

    def __str__(self): return f'{self.source}: {self.source_code}'


class SourceMatch(models.Model):
    source = models.ForeignKey(Source, on_delete=models.PROTECT)
    source_code = models.CharField(max_length=200)
    product = models.ForeignKey(Product, on_delete=models.PROTECT)

    class Meta:
        verbose_name = 'Подтверждённое соответствие'
        verbose_name_plural = 'Подтверждённые соответствия'
        constraints = [models.UniqueConstraint(fields=['source', 'source_code'], name='match_source_code_unique')]

    def __str__(self): return f'{self.source}: {self.source_code} → {self.product}'


class ImportRun(models.Model):
    source = models.ForeignKey(Source, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    content_hash = models.CharField(max_length=64)
    template_version = models.PositiveIntegerField(default=1)
    original = models.BinaryField()
    rows = models.JSONField(default=list)
    errors = models.JSONField(default=list)
    status = models.CharField(max_length=20, choices=[('review', 'На проверке'), ('error', 'Ошибка'),
                                                     ('applied', 'Применён')], default='review')
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Загрузка прайса'
        verbose_name_plural = 'Загрузки прайсов'
        constraints = [models.UniqueConstraint(fields=['source', 'content_hash', 'template_version'],
                                               name='source_hash_template_unique')]


class PriceProfile(models.Model):
    name = models.CharField('Название', max_length=200, unique=True)
    markup = models.DecimalField('Наценка, доля', max_digits=7, decimal_places=4, default=0)
    maximum_age_hours = models.PositiveIntegerField('Возраст публикации, часов', default=24)

    class Meta:
        verbose_name = 'Профиль цен'
        verbose_name_plural = 'Профили цен'

    def __str__(self): return self.name


class Organisation(models.Model):
    name = models.CharField('Название', max_length=200)
    profile = models.ForeignKey(PriceProfile, on_delete=models.PROTECT)
    users = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name='buyer_organisations')
    active = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Покупатель'
        verbose_name_plural = 'Покупатели'

    def __str__(self): return self.name


class RegistrationRequest(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    organisation_name = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Заявка на регистрацию'
        verbose_name_plural = 'Заявки на регистрацию'


class Publication(models.Model):
    profile = models.ForeignKey(PriceProfile, on_delete=models.PROTECT, related_name='publications')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Выпуск прайса'
        verbose_name_plural = 'Выпуски прайса'
        ordering = ['-id']


class PublicationLine(models.Model):
    publication = models.ForeignKey(Publication, on_delete=models.PROTECT, related_name='lines')
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    offer = models.ForeignKey(Offer, on_delete=models.PROTECT)
    offer_updated_at = models.DateTimeField()
    sku = models.CharField(max_length=100)
    category = models.CharField(max_length=200, blank=True)
    name = models.CharField(max_length=500)
    price = models.DecimalField(max_digits=18, decimal_places=2)
    quantity = models.DecimalField(max_digits=18, decimal_places=3)
    expected_date = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['publication', 'product'], name='publication_product_unique')]


class CustomerOrder(models.Model):
    organisation = models.ForeignKey(Organisation, on_delete=models.PROTECT)
    publication = models.ForeignKey(Publication, on_delete=models.PROTECT)
    idempotency_key = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    address = models.CharField(max_length=500)
    contact = models.CharField(max_length=200)
    comment = models.TextField(blank=True)
    total = models.DecimalField(max_digits=18, decimal_places=2)

    class Meta:
        verbose_name = 'Заказ'
        verbose_name_plural = 'Заказы'
        constraints = [models.UniqueConstraint(fields=['organisation', 'idempotency_key'], name='order_idempotency_unique')]


class CustomerOrderLine(models.Model):
    order = models.ForeignKey(CustomerOrder, on_delete=models.PROTECT, related_name='lines')
    source_line = models.ForeignKey(PublicationLine, on_delete=models.PROTECT)
    sku = models.CharField(max_length=100)
    name = models.CharField(max_length=500)
    quantity = models.DecimalField(max_digits=18, decimal_places=3)
    price = models.DecimalField(max_digits=18, decimal_places=2)
