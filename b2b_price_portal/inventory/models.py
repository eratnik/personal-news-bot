from django.db import models
from django.conf import settings
from django.core.validators import RegexValidator, MinValueValidator, MaxValueValidator
from django.utils import timezone


class AuditEvent(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    event = models.CharField(max_length=100)
    reference = models.CharField(max_length=150, blank=True)
    details = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = 'Событие журнала'
        verbose_name_plural = 'Журнал'
        ordering = ['-id']


class Category(models.Model):
    name = models.CharField('Название', max_length=200, unique=True)

    class Meta:
        verbose_name = 'Категория'
        verbose_name_plural = 'Категории'
        ordering = ['name']

    def __str__(self): return self.name


class Product(models.Model):
    code = models.CharField('Внутренний код', max_length=100, unique=True)
    manufacturer = models.CharField('Производитель', max_length=200, blank=True)
    article = models.CharField('Артикул производителя', max_length=200, blank=True)
    name = models.CharField('Наименование', max_length=500)
    category = models.ForeignKey(Category, verbose_name='Категория', null=True, blank=True,
                                 on_delete=models.PROTECT)
    unit = models.CharField('Единица', max_length=40, default='шт.')
    gtin = models.CharField('GTIN', max_length=32, blank=True)
    kind = models.CharField('Тип', max_length=12, default='equipment',
                            choices=[('equipment', 'Техника'), ('part', 'Запчасть')])
    manufacturer_norm = models.CharField(max_length=200, db_index=True, editable=False, default='')
    article_norm = models.CharField(max_length=200, db_index=True, editable=False, default='')

    class Meta:
        verbose_name = 'Товар'
        verbose_name_plural = 'Товары'
        constraints = [models.UniqueConstraint(fields=['manufacturer', 'article'], name='product_brand_article_unique',
                       condition=~models.Q(manufacturer='') & ~models.Q(article=''))]

    def __str__(self): return f'{self.code} — {self.name}'

    def save(self, *args, **kwargs):
        self.manufacturer_norm = self.manufacturer.strip().casefold()
        self.article_norm = self.article.strip().casefold()
        if kwargs.get('update_fields') is not None:
            kwargs['update_fields'] = set(kwargs['update_fields']) | {'manufacturer_norm', 'article_norm'}
        super().save(*args, **kwargs)


class OEMCode(models.Model):
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='oem_codes')
    manufacturer = models.CharField(max_length=200, blank=True)
    code = models.CharField(max_length=200)

    class Meta:
        verbose_name = 'OEM-код'
        verbose_name_plural = 'OEM-коды'
        constraints = [models.UniqueConstraint(fields=['product', 'manufacturer', 'code'], name='product_oem_unique')]


class CompatibleModel(models.Model):
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='compatible_models')
    manufacturer = models.CharField(max_length=200, blank=True)
    model = models.CharField(max_length=200)

    class Meta:
        verbose_name = 'Совместимая модель'
        verbose_name_plural = 'Совместимые модели'
        constraints = [models.UniqueConstraint(fields=['product', 'manufacturer', 'model'], name='product_compatible_unique')]


class ProductAnalog(models.Model):
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='analog_links')
    analog = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='reverse_analog_links')

    class Meta:
        verbose_name = 'Аналог товара'
        verbose_name_plural = 'Аналоги товаров'
        constraints = [models.UniqueConstraint(fields=['product', 'analog'], name='product_analog_unique'),
                       models.CheckConstraint(condition=~models.Q(product=models.F('analog')), name='product_not_own_analog')]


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
    poll_interval_minutes = models.PositiveIntegerField('Проверять ссылку каждые, минут', null=True, blank=True,
        validators=[MinValueValidator(5), MaxValueValidator(1440)],
        help_text='От 5 до 1440 минут. Если задано, интервал используется вместо ежедневного времени.')
    row_change_limit = models.DecimalField('Допустимое изменение числа строк, доля', max_digits=6, decimal_places=4, default='0.30')
    price_change_limit = models.DecimalField('Порог карантина цен, доля', max_digits=6, decimal_places=4, default='0.50',
        help_text='Например, 0,50 означает отклонение на 50%. Цена выше порога отправляется на проверку.')
    price_purpose = models.CharField('Назначение цены', max_length=12, default='cost',
                                     choices=[('cost', 'Себестоимость'), ('sale', 'Готовая отпускная цена')])
    trusted_auto_create = models.BooleanField('Создавать новые карточки из доверенного источника', default=False)
    use_source_code_for_product = models.BooleanField('Использовать код источника как код своего товара', default=False,
        help_text='Только для основного каталога: новые карточки получают код из файла. Несовпадение с существующей карточкой требует разбора.')
    auto_create_without_manufacturer = models.BooleanField('Создавать карточки без производителя', default=False,
        help_text='Только для доверенного источника. Без производителя автоматическое сопоставление с другими прайсами невозможно; возможны дубликаты.')
    retention_days = models.PositiveIntegerField('Хранить старые загрузки, дней', null=True, blank=True)
    own_xls_auto_enabled = models.BooleanField('Автоприменение проверенного собственного XLS', default=False)

    class Meta:
        verbose_name = 'Источник'
        verbose_name_plural = 'Источники'

    def __str__(self): return self.name


class Offer(models.Model):
    product = models.ForeignKey(Product, verbose_name='Товар', on_delete=models.PROTECT, related_name='offers')
    source = models.ForeignKey(Source, verbose_name='Источник', on_delete=models.PROTECT, related_name='offers')
    source_code = models.CharField('Код источника', max_length=200)
    variant = models.CharField('Вариант цены', max_length=50, blank=True)
    price = models.DecimalField('Цена', max_digits=18, decimal_places=4)
    currency = models.CharField('Валюта', max_length=3, default='BYN')
    vat_included = models.BooleanField('Цена включает НДС', default=False)
    vat_rate = models.DecimalField('Ставка НДС, доля', max_digits=6, decimal_places=4, null=True, blank=True)
    units_per_price = models.DecimalField('Единиц в цене', max_digits=12, decimal_places=3, default=1)
    rrp = models.DecimalField('РРЦ', max_digits=18, decimal_places=4, null=True, blank=True)
    pack_size = models.DecimalField('Кратность упаковки', max_digits=12, decimal_places=3, default=1)
    quantity = models.DecimalField('Количество', max_digits=18, decimal_places=3, null=True, blank=True)
    stock_status = models.CharField('Тип остатка', max_length=12, default='quantity',
                                    choices=[('quantity', 'Точное количество'), ('unknown', 'Неизвестно'),
                                             ('available', 'Есть без количества'), ('range', 'Диапазон'),
                                             ('positive', 'Положительный остаток без точного количества')])
    on_order = models.BooleanField('Под заказ', default=False)
    available = models.BooleanField('В текущем снимке', default=True)
    expected_date = models.DateField('Ориентировочная дата поступления', null=True, blank=True)
    updated_at = models.DateTimeField('Обновлено', auto_now=True)

    class Meta:
        verbose_name = 'Предложение'
        verbose_name_plural = 'Предложения'
        constraints = [models.UniqueConstraint(fields=['source', 'source_code', 'variant'], name='source_offer_variant_unique')]

    def __str__(self): return f'{self.source}: {self.source_code}' + (f' ({self.variant})' if self.variant else '')


class SourceMatch(models.Model):
    source = models.ForeignKey(Source, on_delete=models.PROTECT)
    source_code = models.CharField(max_length=200)
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    reviewed_source_gtin = models.CharField(max_length=32, blank=True, editable=False)
    reviewed_product_gtin = models.CharField(max_length=32, blank=True, editable=False)
    review_reason = models.CharField(max_length=500, blank=True, editable=False)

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
    source = models.ForeignKey(Source, verbose_name='Источник', on_delete=models.PROTECT, related_name='templates')
    name = models.CharField('Название', max_length=150)
    version = models.PositiveIntegerField('Версия')
    file_type = models.CharField('Формат', max_length=5, choices=[('csv', 'CSV'), ('xlsx', 'XLSX'), ('xls', 'XLS')])
    sheet = models.PositiveIntegerField('Номер листа с нуля', default=0)
    first_row = models.PositiveIntegerField('Первая строка данных', default=2)
    header_row = models.PositiveIntegerField('Строка заголовка', default=1)
    expected_headers = models.JSONField('Проверяемые заголовки', default=dict, blank=True,
                        help_text='Колонки с нуля или строка:колонка, например {"1:0":"Код", "3:2":"Цена"}')
    encoding = models.CharField('Кодировка CSV', max_length=20, choices=[('utf-8-sig', 'UTF-8'), ('cp1251', 'Windows-1251')], default='utf-8-sig')
    delimiter = models.CharField('Разделитель CSV', max_length=1, default=';')
    price_decimal_separator = models.CharField('Десятичный разделитель цены', max_length=1, blank=True, default='',
        choices=[('', 'Автоматически (запятая или точка)'), (',', 'Запятая'), ('.', 'Точка')])
    price_thousands_separator = models.CharField('Разделитель тысяч в цене', max_length=5, blank=True, default='',
        choices=[('', 'Нет'), ('space', 'Пробел'), (',', 'Запятая'), ('.', 'Точка')])
    # Zero-based column numbers; sku, name, price and stock are required.
    columns = models.JSONField('Номера колонок', default=dict, help_text='Например: {"sku":0,"name":1,"price":2,"stock":3}; нумерация с нуля')
    source_key_columns = models.JSONField('Колонки составного ключа', default=list, blank=True,
        help_text='Необязательно: номера текстовых колонок с нуля, начиная с колонки кода, например [0,7]')
    category_header_rows = models.BooleanField('Строки-разделы с одним названием', default=False,
        help_text='Строка, содержащая только название, задаёт категорию для следующих товаров')
    stock_values = models.JSONField('Значения наличия', default=dict, blank=True, help_text='Например: {"есть":"available", "нет":0}')
    range_lower_bound = models.BooleanField('Использовать нижнюю границу диапазона', default=False)
    currency = models.CharField('Валюта', max_length=3, default='BYN')
    vat_included = models.BooleanField('Цена включает НДС', default=False)
    vat_rate = models.DecimalField('Ставка НДС, доля', max_digits=6, decimal_places=4, null=True, blank=True)
    units_per_price = models.DecimalField('Единиц в цене', max_digits=12, decimal_places=3, default=1)
    default_manufacturer = models.CharField('Производитель по умолчанию', max_length=200, blank=True)
    manufacturer_keywords = models.JSONField('Производители для поиска в названии', default=list, blank=True)
    mode = models.CharField('Режим', max_length=8, choices=[('full', 'Полный снимок'), ('delta', 'Дельта')], default='full')
    delete_values = models.JSONField('Значения операции удаления', default=list, blank=True)
    price_variants = models.JSONField('Варианты цен', default=list, blank=True,
        help_text='Список {"name": "вариант", "price": номер, "stock": номер}; нумерация с нуля')
    activated_fingerprint = models.CharField(max_length=64, blank=True, editable=False)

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
    auto_safe_structure = models.BooleanField(default=False)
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


class PriceQuarantine(models.Model):
    """One unresolved price per supplier offer; its reference stays stable across imports."""
    offer = models.OneToOneField(Offer, on_delete=models.PROTECT, related_name='quarantine')
    run = models.ForeignKey(ImportRun, on_delete=models.PROTECT, related_name='quarantined_prices')
    reference_price = models.DecimalField('Последняя подтверждённая цена', max_digits=18, decimal_places=4)
    present = models.BooleanField('Есть в последнем прайсе', default=True)
    pending = models.BooleanField('Требует проверки', default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Цена на проверке'
        verbose_name_plural = 'Карантин цен'
        ordering = ['-updated_at', '-pk']

    def __str__(self):
        return f'{self.offer.source}: {self.offer.source_code}'


class ImportRowExclusion(models.Model):
    run = models.ForeignKey(ImportRun, on_delete=models.CASCADE, related_name='row_exclusions')
    row_number = models.PositiveIntegerField('Строка исходного файла')
    reason = models.CharField('Причина', max_length=500)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Исключённая строка загрузки'
        verbose_name_plural = 'Исключённые строки загрузок'
        constraints = [models.UniqueConstraint(fields=['run', 'row_number'], name='import_row_exclusion_unique')]


class PriceProfile(models.Model):
    name = models.CharField('Название', max_length=200, unique=True)
    markup = models.DecimalField('Наценка, доля', max_digits=7, decimal_places=4, default=0)
    maximum_age_hours = models.PositiveIntegerField('Возраст публикации, часов', default=24)
    strict_priority = models.BooleanField('Строгий приоритет поставщика', default=False)
    minimum_margin = models.DecimalField('Минимальная маржа, доля', max_digits=6, decimal_places=4,
        null=True, blank=True, default=None, help_text='Пустое значение отключает контроль; 0 запрещает цену ниже себестоимости.')
    sale_vat = models.DecimalField('НДС продажи, доля', max_digits=6, decimal_places=4, default=0)
    rounding_step = models.DecimalField('Шаг округления', max_digits=9, decimal_places=4, default='0.01')
    minimum_price = models.DecimalField('Минимальная цена без НДС', max_digits=18, decimal_places=4, default=0)
    auto_publish = models.BooleanField('Автоматическое обновление прайса', default=True,
        help_text='Пересчитывать и публиковать прайс после применения данных поставщика.')
    scheduled_time = models.TimeField('Ежедневное формирование', null=True, blank=True)
    allowed_sources = models.ManyToManyField(Source, blank=True, related_name='price_profiles')
    allowed_categories = models.ManyToManyField(Category, blank=True, related_name='price_profiles')
    allowed_products = models.ManyToManyField(Product, blank=True, related_name='included_price_profiles')
    excluded_products = models.ManyToManyField(Product, blank=True, related_name='excluded_price_profiles')
    show_rrp_diagnostics = models.BooleanField(default=False)
    show_unquantified_available = models.BooleanField('Показывать наличие без количества', default=False)
    allow_unquantified_order = models.BooleanField('Разрешить заказ с проверкой менеджером', default=False)
    allow_sale_without_cost = models.BooleanField('Разрешить фиксированную отпускную цену без себестоимости', default=False)
    retention_days = models.PositiveIntegerField('Хранить старые выпуски, дней', null=True, blank=True)

    class Meta:
        verbose_name = 'Профиль цен'
        verbose_name_plural = 'Профили цен'

    def __str__(self): return self.name


class ProfileSourcePriority(models.Model):
    profile = models.ForeignKey(PriceProfile, on_delete=models.CASCADE, related_name='source_priorities')
    source = models.ForeignKey(Source, on_delete=models.PROTECT)
    priority = models.PositiveIntegerField('Приоритет (меньше — выше)')

    class Meta:
        verbose_name = 'Приоритет источника для профиля'
        verbose_name_plural = 'Приоритеты источников для профиля'
        constraints = [models.UniqueConstraint(fields=['profile', 'source'], name='profile_source_priority_unique')]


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
    supplier = models.CharField(max_length=200, blank=True)
    lower = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    upper = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    percent = models.DecimalField(max_digits=9, decimal_places=4, default=0)
    addend = models.DecimalField(max_digits=18, decimal_places=4, default=0)
    fixed = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    sale_source = models.ForeignKey(Source, null=True, blank=True, on_delete=models.PROTECT,
                                    related_name='sale_price_rules')
    sale_variant = models.CharField(max_length=50, blank=True)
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
    link_ttl_days = models.PositiveIntegerField('Срок ссылки, дней', default=30)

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
    oversize_policy = models.CharField(max_length=8, default='error',
                      choices=[('error', 'Ошибка'), ('link', 'Отправить ссылку')])

    class Meta:
        verbose_name = 'Получатель прайса'
        verbose_name_plural = 'Получатели прайса'


class Delivery(models.Model):
    recipient = models.ForeignKey(MailRecipient, on_delete=models.PROTECT)
    publication = models.ForeignKey('Publication', on_delete=models.PROTECT)
    scheduled_for = models.DateTimeField()
    status = models.CharField(max_length=20, choices=[('pending', 'Ожидает'), ('sending', 'Отправляется'),
                              ('sent', 'Отправлено'), ('skipped', 'Пропущено: выпуск уже отправлен'),
                              ('review', 'Требуется проверка'), ('failed', 'Ошибка')], default='pending')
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
    name = models.CharField('Название', max_length=150)
    host = models.CharField('IMAP-сервер', max_length=255)
    port = models.PositiveIntegerField('Порт TLS', default=993)
    username = models.CharField('Имя пользователя', max_length=255)
    password_env = models.CharField('Имя секрета', max_length=41,
        validators=[RegexValidator(r'\AB2B_IMAP_[A-Z0-9_]{1,32}\Z', 'Используйте имя секрета B2B_IMAP_...')],
        help_text='Имя секрета IMAP, например B2B_IMAP_PASSWORD')
    folder = models.CharField('Папка', max_length=200, default='INBOX')
    active = models.BooleanField('Активен', default=True)
    scheduled_time = models.TimeField('Ежедневная проверка', null=True, blank=True)
    poll_interval_minutes = models.PositiveIntegerField('Проверять каждые, минут', null=True, blank=True,
        validators=[MinValueValidator(5), MaxValueValidator(1440)],
        help_text='От 5 до 1440 минут. Если задано, интервал используется вместо ежедневного времени.')
    import_since = models.DateTimeField('Получать письма начиная с', default=timezone.now, editable=False)

    class Meta:
        verbose_name = 'Почтовый ящик'
        verbose_name_plural = 'Почтовые ящики'

    def __str__(self): return self.name


class MailFilter(models.Model):
    mailbox = models.ForeignKey(Mailbox, verbose_name='Ящик', on_delete=models.PROTECT, related_name='filters')
    source = models.ForeignKey(Source, verbose_name='Источник', on_delete=models.PROTECT)
    template = models.ForeignKey(SourceTemplate, verbose_name='Шаблон', null=True, blank=True, on_delete=models.PROTECT)
    sender = models.EmailField('Отправитель', blank=True)
    subject_contains = models.CharField('Тема содержит', max_length=200, blank=True)
    filename_contains = models.CharField('Имя файла содержит', max_length=200, blank=True)
    active = models.BooleanField('Активно', default=True)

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
    received_at = models.DateTimeField('Дата получения', null=True, blank=True)
    sender = models.CharField('Отправитель', max_length=320, blank=True)
    subject = models.CharField('Тема', max_length=500, blank=True)
    attachment_names = models.TextField('Вложения', blank=True)
    acknowledged = models.BooleanField('Проверено сотрудником', default=False)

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
    minimum_margin = models.DecimalField(max_digits=6, decimal_places=4, null=True, blank=True, default=None)
    rounding_step = models.DecimalField(max_digits=9, decimal_places=4, default='0.01')
    customer_content_hash = models.CharField(max_length=64, blank=True, editable=False)

    class Meta:
        verbose_name = 'Выпуск прайса'
        verbose_name_plural = 'Выпуски прайса'
        ordering = ['-id']


class PublicationLine(models.Model):
    publication = models.ForeignKey(Publication, on_delete=models.PROTECT, related_name='lines')
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    offer = models.ForeignKey(Offer, on_delete=models.PROTECT)
    offer_updated_at = models.DateTimeField()
    purchase_base = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    exchange_rate = models.DecimalField(max_digits=18, decimal_places=8, default=1)
    exchange_rate_date = models.DateField(null=True, blank=True)
    rule_snapshot = models.JSONField(default=dict)
    pricing_rule = models.ForeignKey(PriceRule, null=True, on_delete=models.PROTECT)
    sku = models.CharField(max_length=100)
    category = models.CharField(max_length=200, blank=True)
    name = models.CharField(max_length=500)
    price = models.DecimalField(max_digits=18, decimal_places=2)
    quantity = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True)
    on_order = models.BooleanField(default=False)
    requires_confirmation = models.BooleanField(default=False)
    allow_unquantified_order = models.BooleanField(default=False)
    pack_size = models.DecimalField(max_digits=12, decimal_places=3, default=1)
    expected_date = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['publication', 'product'], name='publication_product_unique')]


class PublicationDependency(models.Model):
    line = models.ForeignKey(PublicationLine, on_delete=models.PROTECT, related_name='dependencies')
    offer = models.ForeignKey(Offer, on_delete=models.PROTECT)
    offer_updated_at = models.DateTimeField()
    raw_price = models.DecimalField(max_digits=18, decimal_places=4)
    currency = models.CharField(max_length=3)
    exchange_rate = models.DecimalField(max_digits=18, decimal_places=8)
    exchange_rate_date = models.DateField(null=True, blank=True)
    vat_included = models.BooleanField(default=False)
    vat_rate = models.DecimalField(max_digits=6, decimal_places=4, null=True, blank=True)
    units_per_price = models.DecimalField(max_digits=12, decimal_places=3)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['line', 'offer'], name='publication_line_offer_unique')]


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


class MaintenanceJob(models.Model):
    scheduled_for = models.DateTimeField(unique=True)
    status = models.CharField(max_length=12, default='pending')
    error = models.CharField(max_length=250, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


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
