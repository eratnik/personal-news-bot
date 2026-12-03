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
    manufacturer_norm = models.CharField(max_length=200, db_index=True, editable=False, default='')
    article_norm = models.CharField(max_length=200, db_index=True, editable=False, default='')

    class Meta:
        verbose_name = 'Товар'
        verbose_name_plural = 'Товары'
        constraints = [models.UniqueConstraint(fields=['manufacturer', 'article'], name='product_brand_article_unique')]

    def __str__(self): return f'{self.code} — {self.name}'

    def save(self, *args, **kwargs):
        self.manufacturer_norm = self.manufacturer.strip().casefold()
        self.article_norm = self.article.strip().casefold()
        if kwargs.get('update_fields') is not None:
            kwargs['update_fields'] = set(kwargs['update_fields']) | {'manufacturer_norm', 'article_norm'}
        super().save(*args, **kwargs)


class Source(models.Model):
    name = models.CharField('Название', max_length=200)
    supplier = models.CharField('Поставщик', max_length=200)
    active = models.BooleanField('Активен', default=True)
    max_age_hours = models.PositiveIntegerField('Предельный возраст, часов', default=24)
    priority = models.PositiveIntegerField('Приоритет (меньше — выше)', default=100)
    url = models.URLField('Адрес HTTPS', blank=True, max_length=2048)
    allowed_hosts = models.JSONField('Разрешённые хосты', default=list, blank=True)
    last_successful_url_check = models.DateTimeField(null=True, blank=True)
    url_template = models.ForeignKey('SourceTemplate', null=True, blank=True, on_delete=models.PROTECT,
                                     related_name='+')
    scheduled_time = models.TimeField('Ежедневная проверка', null=True, blank=True)
    row_change_limit = models.DecimalField('Допустимое изменение числа строк, доля', max_digits=6, decimal_places=4, default='0.30')
    price_change_limit = models.DecimalField('Допустимое изменение цены, доля', max_digits=6, decimal_places=4, default='0.50')
    price_purpose = models.CharField('Назначение цены', max_length=12, default='cost',
                                     choices=[('cost', 'Себестоимость'), ('sale', 'Готовая отпускная цена')])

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
    vat_rate = models.DecimalField('Ставка НДС, доля', max_digits=6, decimal_places=4, null=True, blank=True)
    units_per_price = models.DecimalField('Единиц в цене', max_digits=12, decimal_places=3, default=1)
    pack_size = models.DecimalField('Кратность упаковки', max_digits=12, decimal_places=3, default=1)
    quantity = models.DecimalField('Количество', max_digits=18, decimal_places=3, null=True, blank=True)
    stock_status = models.CharField('Тип остатка', max_length=12, default='quantity',
                                    choices=[('quantity', 'Точное количество'), ('unknown', 'Неизвестно'),
                                             ('available', 'Есть без количества'), ('range', 'Диапазон')])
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


class SourceCategoryMap(models.Model):
    source = models.ForeignKey(Source, on_delete=models.PROTECT)
    source_category = models.CharField(max_length=200)
    normalized = models.CharField(max_length=200, editable=False)
    category = models.ForeignKey(Category, on_delete=models.PROTECT)

    def save(self, *args, **kwargs):
        self.normalized = self.source_category.strip().casefold()
        super().save(*args, **kwargs)

    class Meta:
        verbose_name = 'Сопоставление категорий'
        verbose_name_plural = 'Сопоставления категорий'
        constraints = [models.UniqueConstraint(fields=['source', 'normalized'], name='source_category_unique')]


class SourceTemplate(models.Model):
    source = models.ForeignKey(Source, on_delete=models.PROTECT, related_name='templates')
    name = models.CharField(max_length=150)
    version = models.PositiveIntegerField()
    file_type = models.CharField(max_length=5, choices=[('csv', 'CSV'), ('xlsx', 'XLSX'), ('xls', 'XLS')])
    sheet = models.PositiveIntegerField(default=0)
    first_row = models.PositiveIntegerField(default=2)
    encoding = models.CharField(max_length=20, choices=[('utf-8-sig', 'UTF-8'), ('cp1251', 'Windows-1251')], default='utf-8-sig')
    delimiter = models.CharField(max_length=1, default=';')
    # Zero-based column numbers; sku, name, price and stock are required.
    columns = models.JSONField(default=dict)
    stock_values = models.JSONField(default=dict, blank=True)
    range_lower_bound = models.BooleanField(default=False)
    currency = models.CharField(max_length=3, default='BYN')
    vat_included = models.BooleanField(default=False)
    vat_rate = models.DecimalField(max_digits=6, decimal_places=4, null=True, blank=True)
    default_manufacturer = models.CharField(max_length=200, blank=True)
    mode = models.CharField(max_length=8, choices=[('full', 'Полный снимок'), ('delta', 'Дельта')], default='full')
    delete_values = models.JSONField(default=list, blank=True)

    class Meta:
        verbose_name = 'Шаблон прайса'
        verbose_name_plural = 'Шаблоны прайсов'
        constraints = [models.UniqueConstraint(fields=['source', 'name', 'version'], name='source_template_version_unique')]

    def __str__(self): return f'{self.source}: {self.name} v{self.version}'


class ImportRun(models.Model):
    source = models.ForeignKey(Source, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    content_hash = models.CharField(max_length=64)
    template_version = models.PositiveIntegerField(default=1)
    template = models.ForeignKey(SourceTemplate, null=True, blank=True, on_delete=models.PROTECT)
    template_fingerprint = models.CharField(max_length=64, default='own-v1')
    template_config = models.JSONField(default=dict)
    is_delta = models.BooleanField(default=False)
    original = models.BinaryField()
    rows = models.JSONField(default=list)
    errors = models.JSONField(default=list)
    status = models.CharField(max_length=20, choices=[('review', 'На проверке'), ('error', 'Ошибка'),
                                                     ('applied', 'Применён')], default='review')
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Загрузка прайса'
        verbose_name_plural = 'Загрузки прайсов'
        constraints = [models.UniqueConstraint(fields=['source', 'content_hash', 'template_fingerprint'],
                                               name='source_hash_config_unique')]


class PriceProfile(models.Model):
    name = models.CharField('Название', max_length=200, unique=True)
    markup = models.DecimalField('Наценка, доля', max_digits=7, decimal_places=4, default=0)
    maximum_age_hours = models.PositiveIntegerField('Возраст публикации, часов', default=24)
    strict_priority = models.BooleanField('Строгий приоритет поставщика', default=False)
    minimum_margin = models.DecimalField('Минимальная маржа, доля', max_digits=6, decimal_places=4, default=0)
    sale_vat = models.DecimalField('НДС продажи, доля', max_digits=6, decimal_places=4, default=0)
    rounding_step = models.DecimalField('Шаг округления', max_digits=9, decimal_places=4, default='0.01')
    minimum_price = models.DecimalField('Минимальная цена без НДС', max_digits=18, decimal_places=4, default=0)
    auto_publish = models.BooleanField('Автопубликация', default=False)
    scheduled_time = models.TimeField('Ежедневное формирование', null=True, blank=True)
    allowed_sources = models.ManyToManyField(Source, blank=True, related_name='price_profiles')
    allowed_categories = models.ManyToManyField(Category, blank=True, related_name='price_profiles')

    class Meta:
        verbose_name = 'Профиль цен'
        verbose_name_plural = 'Профили цен'

    def __str__(self): return self.name


class ExchangeRate(models.Model):
    currency = models.CharField(max_length=3)
    date = models.DateField()
    rate = models.DecimalField(max_digits=18, decimal_places=8)

    class Meta:
        verbose_name = 'Курс валюты к BYN'
        verbose_name_plural = 'Курсы валют к BYN'
        constraints = [models.UniqueConstraint(fields=['currency', 'date'], name='currency_rate_date_unique')]


class PriceRule(models.Model):
    profile = models.ForeignKey(PriceProfile, on_delete=models.PROTECT, related_name='rules')
    priority = models.IntegerField(default=0)
    source = models.ForeignKey(Source, null=True, blank=True, on_delete=models.PROTECT)
    product = models.ForeignKey(Product, null=True, blank=True, on_delete=models.PROTECT)
    category = models.ForeignKey(Category, null=True, blank=True, on_delete=models.PROTECT)
    manufacturer = models.CharField(max_length=200, blank=True)
    lower = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    upper = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    percent = models.DecimalField(max_digits=9, decimal_places=4, default=0)
    addend = models.DecimalField(max_digits=18, decimal_places=4, default=0)
    fixed = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    sale_source = models.ForeignKey(Source, null=True, blank=True, on_delete=models.PROTECT,
                                    related_name='sale_price_rules')
    active_from = models.DateTimeField(null=True, blank=True)
    active_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Правило цены'
        verbose_name_plural = 'Правила цен'


class PriceOverride(models.Model):
    profile = models.ForeignKey(PriceProfile, on_delete=models.PROTECT, related_name='overrides')
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    price = models.DecimalField(max_digits=18, decimal_places=4)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['profile', 'product'], name='profile_product_override_unique')]
        verbose_name = 'Индивидуальная цена товара'
        verbose_name_plural = 'Индивидуальные цены товаров'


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


class DownloadToken(models.Model):
    organisation = models.ForeignKey(Organisation, on_delete=models.PROTECT, related_name='download_tokens')
    digest = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Ссылка на прайс'
        verbose_name_plural = 'Ссылки на прайс'


class MailRecipient(models.Model):
    organisation = models.ForeignKey(Organisation, on_delete=models.PROTECT, related_name='recipients')
    email = models.EmailField()
    mode = models.CharField(max_length=12, choices=[('attachment', 'Вложение'), ('link', 'Ссылка')])
    active = models.BooleanField(default=True)
    skip_identical = models.BooleanField(default=True)
    scheduled_time = models.TimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Получатель прайса'
        verbose_name_plural = 'Получатели прайса'


class Delivery(models.Model):
    recipient = models.ForeignKey(MailRecipient, on_delete=models.PROTECT)
    publication = models.ForeignKey('Publication', on_delete=models.PROTECT)
    scheduled_for = models.DateTimeField()
    status = models.CharField(max_length=20, choices=[('pending', 'Ожидает'), ('sending', 'Отправляется'),
                              ('sent', 'Отправлено'), ('review', 'Требуется проверка'), ('failed', 'Ошибка')], default='pending')
    attempts = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)
    error = models.CharField(max_length=250, blank=True)

    class Meta:
        verbose_name = 'Доставка прайса'
        verbose_name_plural = 'Доставка прайсов'
        constraints = [models.UniqueConstraint(fields=['recipient', 'publication', 'scheduled_for'],
                                               name='delivery_schedule_unique')]


class SourceJob(models.Model):
    source = models.ForeignKey(Source, on_delete=models.PROTECT)
    scheduled_for = models.DateTimeField()
    status = models.CharField(max_length=12, default='pending')
    attempts = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=250, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['source', 'scheduled_for'], name='source_schedule_unique')]


class Mailbox(models.Model):
    name = models.CharField(max_length=150)
    host = models.CharField(max_length=255)
    port = models.PositiveIntegerField(default=993)
    username = models.CharField(max_length=255)
    password_env = models.CharField(max_length=100, help_text='Имя переменной окружения с паролем')
    folder = models.CharField(max_length=200, default='INBOX')
    active = models.BooleanField(default=True)
    scheduled_time = models.TimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Почтовый ящик'
        verbose_name_plural = 'Почтовые ящики'

    def __str__(self): return self.name


class MailFilter(models.Model):
    mailbox = models.ForeignKey(Mailbox, on_delete=models.PROTECT, related_name='filters')
    source = models.ForeignKey(Source, on_delete=models.PROTECT)
    template = models.ForeignKey(SourceTemplate, null=True, blank=True, on_delete=models.PROTECT)
    sender = models.EmailField(blank=True)
    subject_contains = models.CharField(max_length=200, blank=True)
    filename_contains = models.CharField(max_length=200, blank=True)
    active = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Правило входящей почты'
        verbose_name_plural = 'Правила входящей почты'


class MailMessage(models.Model):
    mailbox = models.ForeignKey(Mailbox, on_delete=models.PROTECT)
    uidvalidity = models.CharField(max_length=64)
    uid = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=30)
    detail = models.CharField(max_length=250, blank=True)
    import_run = models.ForeignKey(ImportRun, null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        verbose_name = 'Журнал почты'
        verbose_name_plural = 'Журнал почты'
        constraints = [models.UniqueConstraint(fields=['mailbox', 'uidvalidity', 'uid'], name='mail_uid_unique')]


class MailJob(models.Model):
    mailbox = models.ForeignKey(Mailbox, on_delete=models.PROTECT)
    scheduled_for = models.DateTimeField()
    status = models.CharField(max_length=12, default='pending')
    attempts = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=250, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['mailbox', 'scheduled_for'], name='mail_schedule_unique')]


class Publication(models.Model):
    profile = models.ForeignKey(PriceProfile, on_delete=models.PROTECT, related_name='publications')
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=12, choices=[('draft', 'Черновик'), ('published', 'Опубликован')], default='draft')
    published_at = models.DateTimeField(null=True, blank=True)
    currency = models.CharField(max_length=3, default='BYN')
    sale_vat = models.DecimalField(max_digits=6, decimal_places=4, default=0)
    minimum_margin = models.DecimalField(max_digits=6, decimal_places=4, default=0)
    rounding_step = models.DecimalField(max_digits=9, decimal_places=4, default='0.01')

    class Meta:
        verbose_name = 'Выпуск прайса'
        verbose_name_plural = 'Выпуски прайса'
        ordering = ['-id']


class PublicationLine(models.Model):
    publication = models.ForeignKey(Publication, on_delete=models.PROTECT, related_name='lines')
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    offer = models.ForeignKey(Offer, on_delete=models.PROTECT)
    offer_updated_at = models.DateTimeField()
    purchase_base = models.DecimalField(max_digits=18, decimal_places=4, default=0)
    exchange_rate = models.DecimalField(max_digits=18, decimal_places=8, default=1)
    exchange_rate_date = models.DateField(null=True, blank=True)
    rule_snapshot = models.JSONField(default=dict)
    pricing_rule = models.ForeignKey(PriceRule, null=True, on_delete=models.PROTECT)
    sku = models.CharField(max_length=100)
    category = models.CharField(max_length=200, blank=True)
    name = models.CharField(max_length=500)
    price = models.DecimalField(max_digits=18, decimal_places=2)
    quantity = models.DecimalField(max_digits=18, decimal_places=3)
    pack_size = models.DecimalField(max_digits=12, decimal_places=3, default=1)
    expected_date = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['publication', 'product'], name='publication_product_unique')]


class PublicationDiagnostic(models.Model):
    publication = models.ForeignKey(Publication, on_delete=models.PROTECT, related_name='diagnostics')
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    offer = models.ForeignKey(Offer, on_delete=models.PROTECT)
    reason = models.CharField(max_length=250)


class PublicationJob(models.Model):
    profile = models.ForeignKey(PriceProfile, on_delete=models.PROTECT)
    scheduled_for = models.DateTimeField()
    status = models.CharField(max_length=12, default='pending')
    error = models.CharField(max_length=250, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['profile', 'scheduled_for'], name='publication_schedule_unique')]


class CustomerOrder(models.Model):
    organisation = models.ForeignKey(Organisation, on_delete=models.PROTECT)
    publication = models.ForeignKey(Publication, on_delete=models.PROTECT)
    idempotency_key = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    address = models.CharField(max_length=500)
    contact = models.CharField(max_length=200)
    comment = models.TextField(blank=True)
    total = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=3, default='BYN')
    sale_vat = models.DecimalField(max_digits=6, decimal_places=4, default=0)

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
