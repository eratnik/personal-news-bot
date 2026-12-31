from decimal import Decimal
from django import forms
from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin, GroupAdmin
from django.contrib.auth.models import Group
from django.conf import settings
import os
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.core.exceptions import PermissionDenied
from django.core import signing
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join
from .import_service import (MAX_BYTES, apply_snapshot, check_url, reviewed_rows, stage_configured, stage_xls,
                             template_configuration, queue_all_profiles, queue_single_profile, queue_profile_updates)
from .models import AuditEvent, Category, CompatibleModel, CustomerOrder, CustomerOrderLine, Delivery, DownloadToken, ExchangeRate, ImportRowExclusion, ImportRun, Mailbox, MailFilter, MailJob, MailMessage, MailRecipient, MaintenanceJob, OEMCode, Offer, Organisation, PriceOverride, PriceProfile, ProfileSourcePriority, PriceRule, Product, ProductAnalog, Publication, PublicationDiagnostic, PublicationJob, PublicationLine, RegistrationRequest, Source, SourceCategoryMap, SourceJob, SourceMatch, SourceTemplate
from .delivery import issue_token, publication_xlsx, queue_delivery
from .sales import prepare_profile, publish_draft


def is_primary_admin(request):
    primary = os.environ.get('B2B_PRIMARY_ADMIN_USERNAME', '')
    return bool(request.user.is_active and request.user.is_superuser and
                (request.user.get_username() == primary if settings.PRODUCTION else (not primary or request.user.get_username() == primary)))


class PrimaryAdminOnly:
    def has_module_permission(self, request): return is_primary_admin(request)
    def has_view_permission(self, request, obj=None): return is_primary_admin(request)
    def has_add_permission(self, request): return is_primary_admin(request)
    def has_change_permission(self, request, obj=None): return is_primary_admin(request)
    def has_delete_permission(self, request, obj=None): return is_primary_admin(request)


class PortalUserAdmin(PrimaryAdminOnly, UserAdmin):
    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return (*fields, 'is_superuser') if obj and obj.pk != request.user.pk else fields


class PortalGroupAdmin(PrimaryAdminOnly, GroupAdmin):
    pass


admin.site.unregister(get_user_model())
admin.site.unregister(Group)
admin.site.register(get_user_model(), PortalUserAdmin)
admin.site.register(Group, PortalGroupAdmin)


def import_change_summary(run, limit=50):
    from decimal import Decimal
    current = {(code, variant): (price, currency) for code, variant, price, currency in
               Offer.objects.filter(source_id=run.source_id, available=True)
               .values_list('source_code', 'variant', 'price', 'currency').iterator(chunk_size=1000)}
    incoming, removed_codes, price_changes = set(), set(), []
    rows, _, _ = reviewed_rows(run)
    for row in rows:
        code = row['sku']
        if row.get('operation') == 'delete':
            removed_codes.add(code)
            continue
        key = (code, row.get('variant', ''))
        incoming.add(key)
        previous = current.get(key)
        new_price = Decimal(row['purchase_price'])
        if previous is not None and previous[0] != new_price:
            old_price, currency = previous
            magnitude = abs(new_price - old_price) / old_price if old_price else Decimal('Infinity')
            price_changes.append((magnitude, code, key[1], old_price, new_price, currency))
    removed = sum(1 for code, variant in current if
                  (code in removed_codes if run.is_delta else (code, variant) not in incoming))
    price_changes.sort(key=lambda item: (-item[0], item[1], item[2]))
    return {'old_count': len(current), 'incoming_count': len(incoming),
            'added_count': len(incoming - current.keys()), 'removed_count': removed,
            'changed_count': len(price_changes), 'price_changes': price_changes[:limit],
            'truncated': len(price_changes) > limit}


class CategoryForm(forms.Form):
    category = forms.ModelChoiceField(label='Категория', queryset=Category.objects.all())


class ManufacturerForm(forms.Form):
    manufacturer = forms.CharField(label='Производитель', max_length=200, strip=True)
    only_missing = forms.BooleanField(label='Заполнять только пустого производителя', required=False, initial=True)


class ExcludeImportRowForm(forms.Form):
    row_number = forms.IntegerField(label='Номер строки исходного файла', min_value=1)
    reason = forms.CharField(label='Причина исключения', max_length=500, strip=True)


class OEMInline(admin.TabularInline):
    model = OEMCode
    extra = 0


class CompatibilityInline(admin.TabularInline):
    model = CompatibleModel
    extra = 0


class AnalogInline(admin.TabularInline):
    model = ProductAnalog
    fk_name = 'product'
    extra = 0
    autocomplete_fields = ('analog',)


class OfferInline(admin.TabularInline):
    model = Offer
    extra = 0
    can_delete = False
    fields = ('source', 'source_code', 'variant', 'price', 'currency', 'vat_included', 'quantity', 'stock_status', 'available', 'updated_at')
    readonly_fields = fields
    def has_add_permission(self, request, obj=None): return False
    def has_change_permission(self, request, obj=None): return False


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'manufacturer', 'article', 'category')
    search_fields = ('code', 'name', 'article', 'manufacturer')
    list_filter = ('category', 'manufacturer')
    actions = ['assign_category', 'assign_manufacturer']
    inlines = [OEMInline, CompatibilityInline, AnalogInline, OfferInline]

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change and obj.offers.exists():
            queue_all_profiles()

    @admin.action(permissions=['change'], description='Назначить выбранным товарам категорию')
    def assign_category(self, request, queryset):
        form = CategoryForm(request.POST if 'apply' in request.POST else None)
        if 'apply' in request.POST and form.is_valid():
            from django.db import transaction
            with transaction.atomic():
                count = queryset.update(category=form.cleaned_data['category'])
                AuditEvent.objects.create(actor=request.user, event='catalog.category_assigned',
                                          details={'category_id': form.cleaned_data['category'].pk, 'count': count})
                if count:
                    queue_all_profiles()
            self.message_user(request, f'Категория назначена: {count}', messages.SUCCESS)
            return None
        return TemplateResponse(request, 'admin/inventory/assign_category.html', {
            **self.admin_site.each_context(request), 'title': 'Назначить категорию',
            'form': form, 'products': queryset, 'action_checkbox_name': ACTION_CHECKBOX_NAME,
            'opts': self.model._meta,
        })

    @admin.action(permissions=['change'], description='Назначить выбранным товарам производителя')
    def assign_manufacturer(self, request, queryset):
        from django.db import transaction
        form = ManufacturerForm(request.POST if 'apply' in request.POST else None)
        if 'apply' in request.POST and form.is_valid():
            manufacturer = form.cleaned_data['manufacturer']
            normalized = manufacturer.casefold()
            try:
                with transaction.atomic():
                    targets = list(queryset.select_for_update())
                    if form.cleaned_data['only_missing']:
                        targets = [product for product in targets if not product.manufacturer.strip()]
                    target_ids = {product.pk for product in targets}
                    seen = set()
                    for product in targets:
                        article = product.article_norm
                        if article and article in seen:
                            raise ValueError('У выбранных товаров есть одинаковый артикул. Разберите совпадение перед назначением.')
                        if article:
                            seen.add(article)
                    for product_id, article in Product.objects.filter(manufacturer_norm=normalized).exclude(article_norm='').values_list('pk', 'article_norm').iterator():
                        if product_id not in target_ids and article in seen:
                            raise ValueError('У этого производителя уже есть товар с таким артикулом. Разберите совпадение перед назначением.')
                    for product in targets:
                        product.manufacturer = manufacturer
                        product.manufacturer_norm = normalized
                    Product.objects.bulk_update(targets, ['manufacturer', 'manufacturer_norm'], batch_size=500)
                    AuditEvent.objects.create(actor=request.user, event='catalog.manufacturer_assigned',
                        details={'manufacturer': manufacturer, 'count': len(targets), 'only_missing': form.cleaned_data['only_missing']})
                    if targets:
                        queue_all_profiles()
                self.message_user(request, f'Производитель назначен: {len(targets)}', messages.SUCCESS)
                return None
            except ValueError as exc:
                form.add_error(None, str(exc))
        return TemplateResponse(request, 'admin/inventory/assign_manufacturer.html', {
            **self.admin_site.each_context(request), 'title': 'Назначить производителя',
            'form': form, 'products': queryset, 'action_checkbox_name': ACTION_CHECKBOX_NAME,
            'opts': self.model._meta,
        })

    list_editable = ('category',)
    list_per_page = 100


@admin.register(Offer)
class OfferAdmin(admin.ModelAdmin):
    def has_change_permission(self, request, obj=None):
        if obj is not None and getattr(obj, 'quarantine', None) and obj.quarantine.pending:
            return False
        return super().has_change_permission(request, obj)

    list_display = ('product', 'source', 'price', 'currency', 'quantity', 'updated_at')
    search_fields = ('source_code', 'product__code', 'product__name')
    list_filter = ('source',)


admin.site.register(Category)
class UploadForm(forms.Form):
    file = forms.FileField(label='Файл прайса')
    template = forms.ModelChoiceField(label='Шаблон', queryset=SourceTemplate.objects.none(), required=False,
                                      help_text='Если не выбран, используется шаблон собственного XLS.')

    def __init__(self, *args, source, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['template'].queryset = SourceTemplate.objects.filter(source=source)


class MappingUploadForm(forms.Form):
    file = forms.FileField(label='CSV: source_code;product_code')
    encoding = forms.ChoiceField(choices=[('utf-8-sig', 'UTF-8'), ('cp1251', 'Windows-1251')])


class SourceAdminForm(forms.ModelForm):
    price_change_percent = forms.DecimalField(label='Порог карантина цен, %', min_value=0, max_value=9999,
        decimal_places=2, help_text='Например, 50: при изменении более чем на 50% предложение отправится на проверку.')

    class Meta:
        model = Source
        exclude = ('price_change_limit',)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        limit = self.instance.price_change_limit
        self.fields['price_change_percent'].initial = (Decimal(str(limit if limit is not None else 0)) * 100).quantize(Decimal('0.01'))

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.price_change_limit = self.cleaned_data['price_change_percent'] / 100
        if commit:
            instance.save()
            self.save_m2m()
        return instance


@admin.register(Source)
class SourceAdmin(admin.ModelAdmin):
    form = SourceAdminForm

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change:
            queue_profile_updates(obj.pk)
    list_display = ('name', 'supplier', 'active', 'freshness', 'last_confirmation', 'upload_link', 'mapping_link')
    readonly_fields = ('last_successful_url_check',)
    actions = ['fetch_url']

    @admin.display(description='Последнее подтверждение источника')
    def last_confirmation(self, obj):
        return obj.last_successful_url_check

    @admin.display(description='Состояние данных')
    def freshness(self, obj):
        from datetime import timedelta
        from django.utils import timezone
        latest = obj.offers.filter(available=True).order_by('-updated_at').values_list('updated_at', flat=True).first()
        if obj.last_successful_url_check:
            latest = max(latest, obj.last_successful_url_check) if latest else obj.last_successful_url_check
        if not latest:
            return 'Нет данных'
        return 'Актуальны' if latest >= timezone.now() - timedelta(hours=obj.max_age_hours) else 'Просрочены'

    @admin.action(description='Проверить URL и загрузить файл')
    def fetch_url(self, request, queryset):
        if not request.user.has_perm('inventory.add_importrun'):
            raise PermissionDenied
        for source in queryset:
            try:
                run, created = check_url(source)
                self.message_user(request, f'{source}: загрузка {run.pk}, статус {run.status}', messages.SUCCESS)
            except Exception:
                self.message_user(request, f'{source}: не удалось получить или проверить файл', messages.ERROR)

    def get_urls(self):
        return [path('<int:source_id>/upload/', self.admin_site.admin_view(self.upload),
                     name='inventory_source_upload'),
                path('<int:source_id>/mapping/', self.admin_site.admin_view(self.mapping_upload),
                     name='inventory_source_mapping')] + super().get_urls()

    @admin.display(description='Проверка XLS')
    def upload_link(self, obj):
        return format_html('<a href="{}">Загрузить для проверки</a>',
                           reverse('admin:inventory_source_upload', args=[obj.pk]))

    @admin.display(description='Связи')
    def mapping_link(self, obj):
        return format_html('<a href="{}">Импорт CSV</a>', reverse('admin:inventory_source_mapping', args=[obj.pk]))

    def mapping_upload(self, request, source_id):
        import csv
        import io
        from django.db import transaction
        source = get_object_or_404(Source, pk=source_id)
        if not self.has_change_permission(request, source) or not request.user.has_perm('inventory.add_sourcematch'):
            raise PermissionDenied
        form = MappingUploadForm(request.POST or None, request.FILES or None)
        if request.method == 'POST' and form.is_valid():
            file = form.cleaned_data['file']
            try:
                if not file.size or file.size > 2 * 1024 * 1024:
                    raise ValueError('Размер CSV должен быть от 1 байта до 2 МиБ')
                decoded = file.read().decode(form.cleaned_data['encoding'])
                reader = csv.DictReader(io.StringIO(decoded), delimiter=';')
                if reader.fieldnames != ['source_code', 'product_code']:
                    raise ValueError('Заголовок должен быть source_code;product_code')
                proposed = {}
                for number, row in enumerate(reader, 2):
                    if number > 50001:
                        raise ValueError('Слишком много строк')
                    external, code = (row.get('source_code') or '').strip(), (row.get('product_code') or '').strip()
                    if not external or not code or external in proposed or len(external) > 200:
                        raise ValueError(f'Некорректный или повторяющийся код в строке {number}')
                    proposed[external] = code
                if not proposed:
                    raise ValueError('Файл не содержит соответствий')
                codes = list(set(proposed.values()))
                products = {}
                for start in range(0, len(codes), 500):
                    products.update(Product.objects.filter(code__in=codes[start:start + 500]).values_list('code', 'pk'))
                if len(products) != len(set(proposed.values())):
                    raise ValueError('Одна или несколько карточек не найдены')
                external_codes = list(proposed)
                existing = {}
                for start in range(0, len(external_codes), 500):
                    existing.update(SourceMatch.objects.filter(source=source, source_code__in=external_codes[start:start + 500]).values_list('source_code', 'product_id'))
                if any(external in existing and existing[external] != products[code] for external, code in proposed.items()):
                    raise ValueError('Файл противоречит ранее подтверждённым соответствиям')
                additions = [SourceMatch(source=source, source_code=external, product_id=products[code])
                             for external, code in proposed.items() if external not in existing]
                with transaction.atomic():
                    SourceMatch.objects.bulk_create(additions, batch_size=500)
                self.message_user(request, f'Добавлено соответствий: {len(additions)}', messages.SUCCESS)
                return redirect('admin:inventory_sourcematch_changelist')
            except (ValueError, UnicodeError, csv.Error) as exc:
                form.add_error('file', str(exc))
        return TemplateResponse(request, 'admin/inventory/mapping_upload.html', {
            **self.admin_site.each_context(request), 'title': 'Импорт соответствий',
            'form': form, 'source': source, 'opts': self.model._meta})

    def upload(self, request, source_id):
        source = get_object_or_404(Source, pk=source_id)
        if not self.has_change_permission(request, source) or not request.user.has_perm('inventory.add_importrun'):
            raise PermissionDenied
        form = UploadForm(request.POST or None, request.FILES or None, source=source)
        if request.method == 'POST' and form.is_valid():
            file = form.cleaned_data['file']
            if file.size > MAX_BYTES:
                form.add_error('file', 'Файл превышает 10 МиБ')
            else:
                try:
                    template = form.cleaned_data['template']
                    run, created = (stage_configured(source, template, file.read()) if template
                                    else stage_xls(source, file.read()))
                    self.message_user(request, 'Файл проверен' if created else 'Этот файл уже загружен')
                    return redirect('workspace_import_review', run.pk)
                except ValueError as exc:
                    form.add_error('file', str(exc))
        return TemplateResponse(request, 'admin/inventory/upload.html', {
            **self.admin_site.each_context(request), 'title': 'Загрузка собственного XLS',
            'form': form, 'source': source, 'opts': self.model._meta})


@admin.register(ImportRun)
class ImportRunAdmin(admin.ModelAdmin):
    list_display = ('id', 'source', 'created_at', 'status', 'applied_at')
    readonly_fields = ('source', 'created_at', 'content_hash', 'template_version', 'template',
                       'template_fingerprint', 'template_config', 'auto_safe_structure', 'preview_rows', 'error_summary', 'excluded_rows', 'status', 'applied_at')
    exclude = ('original', 'rows', 'errors')
    actions = ['activate_template', 'assign_source_categories', 'exclude_error_row', 'review_unmatched', 'confirm_suggested', 'apply_selected', 'apply_after_threshold_review']

    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False

    def get_urls(self):
        return [path('<int:run_id>/review-gtin/<int:row_number>/<int:product_id>/',
                     self.admin_site.admin_view(self.review_gtin), name='inventory_review_gtin')] + super().get_urls()

    def review_gtin(self, request, run_id, row_number, product_id):
        if not all(request.user.has_perm('inventory.' + permission) for permission in
                   ('view_importrun', 'view_product', 'add_sourcematch', 'change_sourcematch')):
            raise PermissionDenied
        from .import_service import approve_gtin_mismatch
        run = get_object_or_404(ImportRun.objects.select_related('source'), pk=run_id)
        rows, _, _ = reviewed_rows(run)
        row = next((item for item in rows if item.get('source_row') == row_number), None)
        if row is None:
            from django.http import Http404
            raise Http404
        product = get_object_or_404(Product, pk=product_id)
        error = ''
        if request.method == 'POST':
            if request.POST.get('confirm') != 'on':
                error = 'Подтвердите проверку товара и штрихкодов.'
            else:
                try:
                    approve_gtin_mismatch(run_id, row_number, product_id, request.user, request.POST.get('reason', ''))
                except ValueError as exc:
                    error = str(exc)
                else:
                    self.message_user(request, 'Соответствие и проверка штрихкодов сохранены.', messages.SUCCESS)
                    return redirect('admin:inventory_importrun_change', run_id)
        return TemplateResponse(request, 'admin/inventory/review_gtin.html', {
            **self.admin_site.each_context(request), 'title': 'Проверка различающихся штрихкодов',
            'run': run, 'row': row, 'product': product, 'error': error, 'opts': self.model._meta})

    def get_queryset(self, request):
        return super().get_queryset(request).defer('original', 'rows')

    @admin.action(description='Назначить пустые категории из применённого прайса')
    def assign_source_categories(self, request, queryset):
        from .import_service import assign_categories_from_applied
        if not all(request.user.has_perm('inventory.' + permission) for permission in
                   ('change_product', 'add_category', 'add_sourcecategorymap')):
            raise PermissionDenied
        if queryset.count() != 1:
            self.message_user(request, 'Выберите одну загрузку.', messages.ERROR)
            return
        try:
            count = assign_categories_from_applied(queryset.first().pk, actor=request.user)
        except ValueError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(request, f'Назначено категорий товарам: {count}.')

    @admin.display(description='Первые 50 строк')
    def preview_rows(self, obj):
        rows = format_html_join('', '<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>',
            ((row.get('source_row', '—'), row.get('sku', '—'), row.get('name', '—'),
              row.get('manufacturer', '') or '—', row.get('article', '') or '—',
              row.get('purchase_price', '—'), row.get('stock') if row.get('stock') is not None else '—',
              row.get('source_category', '') or '—') for row in obj.rows[:50]))
        return format_html('<div style="overflow-x:auto"><table><thead><tr><th>Строка</th><th>Код</th><th>Наименование</th><th>Производитель</th><th>Артикул</th><th>Цена</th><th>Остаток</th><th>Категория в прайсе</th></tr></thead><tbody>{}</tbody></table></div><p>Показано до 50 строк. <a href="{}">Проверить и применить загрузку</a> · <a href="{}">Все загрузки</a></p>',
            rows, reverse('workspace_import_apply', args=[obj.pk]), reverse('admin:inventory_importrun_changelist'))

    @admin.display(description='Ошибки проверки')
    def error_summary(self, obj):
        if not obj.errors:
            return 'Ошибок нет'
        items = format_html_join('', '<li>Строка {}: {}</li>',
                                 ((error.get('row') or '—', error.get('error', 'Ошибка')) for error in obj.errors[:50]))
        return format_html('<p>Всего ошибок: {}. Показано до 50.</p><ul>{}</ul>', len(obj.errors), items)

    @admin.display(description='Исключённые строки')
    def excluded_rows(self, obj):
        return '; '.join(f'{item.row_number}: {item.reason}' for item in obj.row_exclusions.order_by('row_number'))

    @admin.action(description='Разобрать несопоставленные позиции')
    def review_unmatched(self, request, queryset):
        from django.core.paginator import Paginator
        from urllib.parse import urlencode
        if not request.user.has_perm('inventory.view_product') or not request.user.has_perm('inventory.add_sourcematch'):
            raise PermissionDenied
        if queryset.count() != 1:
            self.message_user(request, 'Выберите одну загрузку.', messages.ERROR)
            return
        run = queryset.select_related('source').first()
        rows, _, _ = reviewed_rows(run)
        wanted = {(row.get('manufacturer', '').strip().casefold(), row.get('article', '').strip().casefold())
                  for row in rows if row.get('manufacturer') and row.get('article')}
        wanted_gtins = {row['gtin'] for row in rows if row.get('gtin')}
        pairs, gtins = {}, {}
        for product in Product.objects.only('id', 'manufacturer_norm', 'article_norm', 'gtin').iterator(chunk_size=2000):
            key = (product.manufacturer_norm, product.article_norm)
            if key in wanted:
                pairs.setdefault(key, []).append(product)
            if product.gtin in wanted_gtins:
                gtins.setdefault(product.gtin, set()).add(product.pk)
        confirmed = {item.source_code: item for item in
                     SourceMatch.objects.filter(source=run.source).select_related('product')}
        issues, seen = [], set()
        for row in rows:
            code = row['sku']
            if row.get('operation') == 'delete' or code in seen:
                continue
            seen.add(code)
            key = (row.get('manufacturer', '').strip().casefold(), row.get('article', '').strip().casefold())
            match = confirmed.get(code)
            product = match.product if match else None
            reason = ''
            if product:
                if row.get('manufacturer_explicit') and key[0] and product.manufacturer_norm != key[0]:
                    reason = 'Конфликт производителя с подтверждённой связью'
                elif row.get('article_explicit') and key[1] and product.article_norm != key[1]:
                    reason = 'Конфликт артикула с подтверждённой связью'
            else:
                candidates = pairs.get(key, []) if all(key) else []
                if len(candidates) > 1:
                    reason = 'Неоднозначные производитель и артикул'
                elif not candidates:
                    reason = 'Нет соответствующей карточки'
                else:
                    product = candidates[0]
            gtin = row.get('gtin', '')
            approved = (match and match.review_reason and match.reviewed_source_gtin == gtin and
                        match.reviewed_product_gtin == product.gtin) if product else False
            if product and gtin and ((product.gtin and product.gtin != gtin and not approved) or (gtins.get(gtin, set()) - {product.pk})):
                reason = reason or 'Конфликт GTIN'
            if reason:
                add_url = reverse('admin:inventory_sourcematch_add') + '?' + urlencode({'source': run.source_id, 'source_code': code})
                issues.append({'row': row.get('source_row'), 'code': code, 'name': row.get('name', ''),
                               'manufacturer': row.get('manufacturer', ''), 'article': row.get('article', ''),
                               'gtin': gtin, 'matching_row': row, 'confirmed_product_id': product.pk if match else None,
                               'reason': reason, 'add_url': add_url if code not in confirmed else None})
        query = request.POST.get('review_query', '').strip()[:200]
        reason_filter = request.POST.get('review_reason', '')
        reason_options = sorted({item['reason'] for item in issues})
        if reason_filter not in reason_options:
            reason_filter = ''
        total_issues = len(issues)
        if reason_filter:
            issues = [item for item in issues if item['reason'] == reason_filter]
        if query:
            needle = query.casefold()
            issues = [item for item in issues if any(needle in str(item[field]).casefold()
                      for field in ('row', 'code', 'name', 'manufacturer', 'article', 'gtin'))]
        page = Paginator(issues, 100).get_page(request.POST.get('page', 1))
        from .matching import CandidateIndex
        index = CandidateIndex(Product.objects.only('id', 'code', 'name', 'manufacturer', 'article', 'gtin').iterator(chunk_size=2000))
        for issue in page:
            issue['candidates'] = index.suggest(issue.pop('matching_row'))
            for candidate in issue['candidates']:
                candidate['add_url'] = (reverse('admin:inventory_sourcematch_add') + '?' + urlencode({
                    'source': run.source_id, 'source_code': issue['code'], 'product': candidate['product'].pk
                })) if issue['add_url'] and not candidate['conflict'] else None
                candidate['review_url'] = (reverse('admin:inventory_review_gtin', args=[run.pk, issue['row'], candidate['product'].pk])
                    if candidate['gtin_reviewable'] and isinstance(issue['row'], int) and
                    (issue['confirmed_product_id'] in (None, candidate['product'].pk)) else None)
        return TemplateResponse(request, 'admin/inventory/review_unmatched.html', {
            **self.admin_site.each_context(request), 'title': 'Разбор сопоставлений', 'run': run,
            'review_query': query, 'review_reason': reason_filter, 'reason_options': reason_options,
            'total_issues': total_issues,
            'page': page, 'action_checkbox_name': ACTION_CHECKBOX_NAME, 'opts': self.model._meta})

    @admin.action(description='Исключить проверенную ошибочную строку')
    def exclude_error_row(self, request, queryset):
        from django.db import transaction
        if not request.user.has_perm('inventory.change_offer') or not request.user.has_perm('inventory.change_source'):
            raise PermissionDenied
        if queryset.count() != 1:
            self.message_user(request, 'Выберите одну загрузку.', messages.ERROR)
            return
        run = queryset.first()
        form = ExcludeImportRowForm(request.POST if 'confirm_exclusion' in request.POST else None)
        if 'confirm_exclusion' in request.POST and form.is_valid():
            row_number = form.cleaned_data['row_number']
            with transaction.atomic():
                run = ImportRun.objects.select_for_update().get(pk=run.pk)
                if run.status != 'error' or not any(error.get('row') == row_number for error in run.errors):
                    form.add_error('row_number', 'Строка не является ошибкой этой неприменённой загрузки')
                else:
                    _, created = ImportRowExclusion.objects.get_or_create(run=run, row_number=row_number,
                        defaults={'reason': form.cleaned_data['reason'], 'actor': request.user})
                    if created:
                        AuditEvent.objects.create(actor=request.user, event='import.row_excluded', reference=str(run.pk),
                            details={'row': row_number, 'reason': form.cleaned_data['reason']})
                    self.message_user(request, 'Строка исключена из этой загрузки.' if created else 'Строка уже исключена.')
                    return None
        return TemplateResponse(request, 'admin/inventory/exclude_import_row.html', {
            **self.admin_site.each_context(request), 'title': 'Разбор ошибочной строки', 'run': run,
            'form': form, 'action_checkbox_name': ACTION_CHECKBOX_NAME, 'opts': self.model._meta})

    @admin.action(description='Активировать проверенный шаблон для автоматической обработки')
    def activate_template(self, request, queryset):
        if not request.user.has_perm('inventory.change_sourcetemplate'):
            raise PermissionDenied
        if queryset.count() != 1:
            self.message_user(request, 'Выберите одну загрузку.', messages.ERROR)
            return
        run = queryset.select_related('template').first()
        if not run.template_id or run.errors or not run.auto_safe_structure:
            self.message_user(request, 'Нужна корректная загрузка с полной проверкой заголовков.', messages.ERROR)
            return
        _, fingerprint = template_configuration(run.template)
        if fingerprint != run.template_fingerprint:
            self.message_user(request, 'Шаблон изменился: повторите проверку.', messages.ERROR)
            return
        SourceTemplate.objects.filter(pk=run.template_id).update(activated_fingerprint=fingerprint)
        self.message_user(request, 'Шаблон активирован для автоматической обработки.', messages.SUCCESS)

    @admin.action(description='Подтвердить однозначные совпадения производителя и артикула')
    @transaction.atomic
    def confirm_suggested(self, request, queryset):
        if not all(request.user.has_perm('inventory.' + permission) for permission in
                   ('view_importrun', 'view_product', 'add_sourcematch')):
            raise PermissionDenied
        if queryset.count() != 1:
            self.message_user(request, 'Выберите одну загрузку.', messages.ERROR)
            return
        run = queryset.first()
        Source.objects.select_for_update().get(pk=run.source_id)
        run = ImportRun.objects.select_for_update().get(pk=run.pk)
        if run.status not in ('review', 'error'):
            self.message_user(request, 'Нужна неприменённая загрузка.', messages.ERROR)
            return
        rows, unresolved, _ = reviewed_rows(run)
        if unresolved:
            self.message_user(request, 'Сначала устраните ошибки загрузки.', messages.ERROR)
            return
        products, gtins = {}, {}
        for product in Product.objects.select_for_update().all().iterator():
            products.setdefault((product.manufacturer_norm, product.article_norm), []).append(product)
            if product.gtin:
                gtins.setdefault(product.gtin, set()).add(product.pk)
        known = set(SourceMatch.objects.filter(source=run.source).values_list('source_code', flat=True))
        identities = {}
        for row in rows:
            if row.get('operation') != 'delete':
                identities.setdefault(row['sku'], set()).add((row.get('manufacturer', '').strip().casefold(),
                    row.get('article', '').strip().casefold(), row.get('gtin', '')))
        suggestions, preview = [], []
        from .matching import possible_model_suffix, tokens
        for row in rows:
            if row.get('operation') == 'delete' or row['sku'] in known or len(identities[row['sku']]) != 1:
                continue
            key = (row.get('manufacturer', '').strip().casefold(), row.get('article', '').strip().casefold())
            candidates = products.get(key, []) if all(key) else []
            if len(candidates) != 1:
                continue
            product = candidates[0]
            gtin = row.get('gtin', '')
            if gtin and ((product.gtin and product.gtin != gtin) or (gtins.get(gtin, set()) - {product.pk})):
                continue
            if possible_model_suffix(tokens(row.get('name', '')), tokens(product.article)):
                continue
            suggestions.append(SourceMatch(source=run.source, source_code=row['sku'], product=product))
            preview.append({'source_code': row['sku'], 'source_name': row.get('name', ''),
                'source_gtin': gtin, 'product_id': product.pk, 'code': product.code, 'name': product.name,
                'manufacturer': product.manufacturer, 'article': product.article, 'gtin': product.gtin})
            known.add(row['sku'])
            if len(suggestions) == 100:
                break
        snapshot = {'run': run.pk, 'source': run.source_id, 'items': preview}
        error = ''
        if 'confirm_batch' in request.POST:
            try:
                previous = signing.loads(request.POST.get('snapshot', ''), salt='match-preview', max_age=1800)
            except signing.BadSignature:
                previous = None
            if previous != snapshot:
                error = 'Данные изменились или подтверждение устарело. Проверьте обновлённый список.'
            elif request.POST.get('confirm') != 'on':
                error = 'Подтвердите проверку всех показанных соответствий.'
            elif suggestions:
                SourceMatch.objects.bulk_create(suggestions, batch_size=100)
                AuditEvent.objects.create(actor=request.user, event='match.batch_confirmed', reference=str(run.pk),
                    details={'source_id': run.source_id, 'matches': [
                        {'id': item.pk, 'source_code': item.source_code, 'product_id': item.product_id}
                        for item in suggestions]})
                self.message_user(request, f'Подтверждено соответствий: {len(suggestions)}', messages.SUCCESS)
                return redirect('workspace_import_review', run.pk)
        return TemplateResponse(request, 'admin/inventory/confirm_matches.html', {
            **self.admin_site.each_context(request), 'title': 'Проверка точных совпадений', 'run': run,
            'preview': preview, 'snapshot': signing.dumps(snapshot, salt='match-preview', compress=True),
            'error': error, 'action_checkbox_name': ACTION_CHECKBOX_NAME, 'opts': self.model._meta})

    @admin.action(description='Применить один проверенный полный снимок')
    def apply_selected(self, request, queryset):
        if not request.user.has_perm('inventory.change_offer'):
            raise PermissionDenied
        if queryset.count() != 1:
            self.message_user(request, 'Выберите одну загрузку.', messages.ERROR)
            return
        try:
            apply_snapshot(queryset.first().pk, actor=request.user, allow_excluded=True)
        except ValueError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(request, 'Снимок применён.', messages.SUCCESS)

    @admin.action(description='Подтвердить изменение числа строк и применить')
    def apply_after_threshold_review(self, request, queryset):
        if not request.user.has_perm('inventory.change_offer') or not request.user.has_perm('inventory.change_source'):
            raise PermissionDenied
        if queryset.count() != 1:
            self.message_user(request, 'Выберите одну загрузку.', messages.ERROR)
            return
        run = queryset.select_related('source').first()
        if 'confirm_threshold_override' not in request.POST:
            return TemplateResponse(request, 'admin/inventory/confirm_import_override.html', {
                **self.admin_site.each_context(request), 'title': 'Подтверждение изменений прайса',
                'run': run, 'summary': import_change_summary(run),
                'action_checkbox_name': ACTION_CHECKBOX_NAME, 'opts': self.model._meta})
        try:
            apply_snapshot(run.pk, actor=request.user, override_thresholds=True, allow_excluded=True)
        except ValueError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(request, 'Снимок применён. Цены сверх порога направлены в карантин.', messages.SUCCESS)


@admin.register(SourceMatch)
class SourceMatchAdmin(admin.ModelAdmin):
    list_display = ('source', 'source_code', 'product')
    search_fields = ('source_code', 'product__code', 'product__name')
    autocomplete_fields = ('product',)
    readonly_fields = ('reviewed_source_gtin', 'reviewed_product_gtin', 'review_reason')

    def save_model(self, request, obj, form, change):
        if change and {'source', 'source_code', 'product'} & set(form.changed_data):
            obj.reviewed_source_gtin = obj.reviewed_product_gtin = obj.review_reason = ''
        super().save_model(request, obj, form, change)


admin.site.register(SourceCategoryMap)
admin.site.register(SourceTemplate)
@admin.register(Mailbox)
class MailboxAdmin(admin.ModelAdmin):
    list_display = ('name', 'username', 'host', 'active', 'poll_interval_minutes', 'scheduled_time')
    fieldsets = (
        ('Подключение для получения прайсов', {'fields': ('name', 'host', 'port', 'username', 'password_env', 'folder'),
         'description': 'Пароль хранится в настройках приложения Home Assistant; здесь указывается только имя секрета.'}),
        ('Автоматическая проверка', {'fields': ('active', 'poll_interval_minutes', 'scheduled_time'),
         'description': 'Интервал имеет приоритет над ежедневным временем. Если оба поля пусты, автоматическая проверка выключена. Время — по Минску.'}),
    )

    def get_changeform_initial_data(self, request):
        return {**super().get_changeform_initial_data(request), 'poll_interval_minutes': 60}


@admin.register(MailFilter)
class MailFilterAdmin(admin.ModelAdmin):
    list_display = ('mailbox', 'source', 'sender', 'subject_contains', 'active')
    fieldsets = (
        ('Куда загружать', {'fields': ('mailbox', 'source', 'template', 'active')}),
        ('Как распознать письмо', {'fields': ('sender', 'subject_contains', 'filename_contains'),
         'description': 'Тема и имя вложения проверяются по частичному совпадению без учёта регистра.'}),
    )


@admin.register(MailMessage)
class MailMessageAdmin(admin.ModelAdmin):
    list_display = ('mailbox', 'uid', 'created_at', 'status', 'detail', 'import_run')
    readonly_fields = ('mailbox', 'uidvalidity', 'uid', 'created_at', 'status', 'detail', 'import_run',
                       'received_at', 'sender', 'subject', 'attachment_names', 'acknowledged')
    actions = ['retry_unmatched_messages']
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False

    @admin.action(description='Повторно проверить письма после настройки фильтров')
    def retry_unmatched_messages(self, request, queryset):
        from django.db import transaction
        from django.utils import timezone
        if not request.user.has_perm('inventory.change_mailbox') or not request.user.has_perm('inventory.change_mailmessage'):
            raise PermissionDenied
        count, mailbox_ids = 0, set()
        with transaction.atomic():
            for item in queryset.select_for_update().filter(status__in=['ignored', 'review'], import_run__isnull=True,
                                                             mailbox__active=True):
                AuditEvent.objects.create(actor=request.user, event='mail.retry_requested', reference=str(item.mailbox_id),
                    details={'uidvalidity': item.uidvalidity, 'uid': item.uid, 'previous_status': item.status,
                             'previous_detail': item.detail})
                mailbox_ids.add(item.mailbox_id)
                item.delete()
                count += 1
            for mailbox_id in mailbox_ids:
                MailJob.objects.get_or_create(mailbox_id=mailbox_id, scheduled_for=timezone.now())
        self.message_user(request, f'Писем поставлено на повторную проверку: {count}. Отключённые ящики и письма с загрузкой пропущены.')
@admin.register(ExchangeRate)
class ExchangeRateAdmin(admin.ModelAdmin):
    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        queue_all_profiles()

    def delete_model(self, request, obj):
        super().delete_model(request, obj)
        queue_all_profiles()

    def delete_queryset(self, request, queryset):
        super().delete_queryset(request, queryset)
        queue_all_profiles()


class RefreshProfileAfterChange:
    def save_model(self, request, obj, form, change):
        old_profile = self.model.objects.filter(pk=obj.pk).values_list('profile_id', flat=True).first() if change else None
        super().save_model(request, obj, form, change)
        for profile_id in {old_profile, obj.profile_id} - {None}:
            queue_single_profile(profile_id)

    def delete_model(self, request, obj):
        profile_id = obj.profile_id
        super().delete_model(request, obj)
        queue_single_profile(profile_id)

    def delete_queryset(self, request, queryset):
        profile_ids = set(queryset.values_list('profile_id', flat=True))
        super().delete_queryset(request, queryset)
        for profile_id in profile_ids:
            queue_single_profile(profile_id)


class PriceRuleAdminForm(forms.ModelForm):
    class Meta:
        model = PriceRule
        fields = '__all__'
        labels = {'profile': 'Профиль цен', 'priority': 'Приоритет', 'source': 'Прайс поставщика',
                  'product': 'Товар', 'category': 'Категория', 'manufacturer': 'Производитель',
                  'supplier': 'Поставщик', 'lower': 'Цена закупки от', 'upper': 'Цена закупки до',
                  'percent': 'Наценка, доля', 'addend': 'Доплата', 'fixed': 'Фиксированная цена',
                  'sale_source': 'Источник отпускной цены', 'sale_variant': 'Вариант цены',
                  'active_from': 'Действует с', 'active_until': 'Действует до'}


@admin.register(PriceRule)
class PriceRuleAdmin(RefreshProfileAfterChange, admin.ModelAdmin):
    form = PriceRuleAdminForm
    fieldsets = (
        ('Профиль и приоритет', {'fields': ('profile', 'priority', 'active_from', 'active_until')}),
        ('Условия для товара', {'fields': ('source', 'supplier', 'category', 'manufacturer', 'product', 'lower', 'upper'),
         'description': 'Пустое условие применяется ко всем значениям.'}),
        ('Расчёт цены', {'fields': ('percent', 'addend', 'fixed', 'sale_source', 'sale_variant'),
         'description': 'Наценка задаётся долей: 0,10 означает 10%. Фиксированная цена и источник отпускной цены используются отдельно.'}),
    )
    autocomplete_fields = ('product',)
    list_display = ('id', 'profile', 'priority', 'source', 'supplier', 'manufacturer', 'category', 'product')


@admin.register(PriceOverride)
class PriceOverrideAdmin(RefreshProfileAfterChange, admin.ModelAdmin):
    autocomplete_fields = ('product',)
    list_display = ('profile', 'product', 'price')


class ProfileSourcePriorityInline(admin.TabularInline):
    model = ProfileSourcePriority
    extra = 0


@admin.register(PriceProfile)
class ProfileAdmin(admin.ModelAdmin):
    fieldsets = (
        ('Основные условия', {'fields': ('name', 'markup', 'sale_vat', 'rounding_step', 'minimum_price', 'minimum_margin'),
         'description': 'Наценка и НДС задаются долей: 0,10 означает 10%.'}),
        ('Автоматический выпуск', {'fields': ('auto_publish', 'scheduled_time', 'maximum_age_hours'),
         'description': 'После успешного импорта автоматический профиль пересчитывается; время задаёт дополнительный ежедневный выпуск.'}),
        ('Отбор товаров и источников', {'fields': ('allowed_sources', 'allowed_categories', 'allowed_products', 'excluded_products', 'strict_priority')}),
        ('Дополнительные параметры', {'fields': ('show_rrp_diagnostics', 'show_unquantified_available',
            'allow_unquantified_order', 'allow_sale_without_cost', 'retention_days')}),
    )
    list_display = ('name', 'markup', 'maximum_age_hours')
    actions = ['publish']
    autocomplete_fields = ('allowed_products', 'excluded_products')
    inlines = [ProfileSourcePriorityInline]

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        queue_single_profile(form.instance.pk)

    @admin.action(description='Подготовить черновик выпуска')
    def publish(self, request, queryset):
        if not request.user.has_perm('inventory.add_publication'):
            raise PermissionDenied
        for profile in queryset:
            try:
                result = prepare_profile(profile.pk)
                if result.lines.exists():
                    self.message_user(request, f'{profile}: черновик {result.pk}; проверьте его и опубликуйте', messages.SUCCESS)
                else:
                    self.message_user(request, f'{profile}: черновик {result.pk} пуст; проверьте причины исключения в диагностике публикаций', messages.WARNING)
            except ValueError as exc:
                self.message_user(request, f'{profile}: {exc}', messages.ERROR)


@admin.register(Publication)
class PublicationAdmin(admin.ModelAdmin):
    list_display = ('id', 'profile', 'created_at', 'status', 'published_at', 'preview_link', 'diagnostic_link', 'download_link')
    readonly_fields = ('profile', 'created_at', 'status', 'published_at', 'currency', 'sale_vat',
                       'minimum_margin', 'rounding_step', 'customer_content_hash')
    actions = ['publish_selected']
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False

    def get_urls(self):
        return [path('<int:publication_id>/xlsx/', self.admin_site.admin_view(self.download_xlsx),
                     name='inventory_publication_xlsx')] + super().get_urls()

    @admin.display(description='Сводный XLSX')
    def download_link(self, obj):
        if obj.status != 'published':
            return '—'
        return format_html('<a href="{}">Скачать XLSX</a>',
                           reverse('admin:inventory_publication_xlsx', args=[obj.pk]))

    def download_xlsx(self, request, publication_id):
        if not self.has_view_permission(request):
            raise PermissionDenied
        publication = get_object_or_404(Publication, pk=publication_id, status='published')
        try:
            content = publication_xlsx(publication)
        except ValueError as exc:
            return HttpResponse(str(exc), status=409)
        response = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="price-{publication.pk}.xlsx"'
        response['Cache-Control'] = 'no-store, private'
        response['X-Robots-Tag'] = 'noindex, nofollow'
        return response

    @admin.display(description='Предпросмотр')
    def preview_link(self, obj):
        return format_html('<a href="{}?publication__id__exact={}">Строки</a>',
                           reverse('admin:inventory_publicationline_changelist'), obj.pk)

    @admin.display(description='Причины выбора')
    def diagnostic_link(self, obj):
        return format_html('<a href="{}?publication__id__exact={}">Диагностика</a>',
                           reverse('admin:inventory_publicationdiagnostic_changelist'), obj.pk)

    @admin.action(description='Опубликовать проверенный черновик')
    def publish_selected(self, request, queryset):
        if not request.user.has_perm('inventory.add_publication'):
            raise PermissionDenied
        if queryset.count() != 1:
            self.message_user(request, 'Выберите один черновик', messages.ERROR)
            return
        try:
            publish_draft(queryset.first().pk, actor=request.user)
            self.message_user(request, 'Выпуск опубликован', messages.SUCCESS)
        except ValueError as exc:
            self.message_user(request, str(exc), messages.ERROR)


@admin.register(PublicationLine)
class PublicationLineAdmin(admin.ModelAdmin):
    list_display = ('publication', 'sku', 'name', 'previous_price', 'price', 'quantity', 'purchase_base', 'exchange_rate', 'offer', 'pricing_rule')
    list_filter = ('publication',)
    search_fields = ('sku', 'name')
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False
    def has_change_permission(self, request, obj=None): return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('publication', 'offer__source', 'pricing_rule')

    @admin.display(description='Предыдущая цена')
    def previous_price(self, obj):
        if obj.publication.status != 'draft':
            return '—'
        previous = Publication.objects.filter(profile_id=obj.publication.profile_id, status='published').order_by('-published_at', '-id').first()
        if previous is None:
            return '—'
        line = previous.lines.filter(product_id=obj.product_id).only('price').first()
        return line.price if line else 'Новый товар'


@admin.register(PublicationDiagnostic)
class PublicationDiagnosticAdmin(admin.ModelAdmin):
    list_display = ('publication', 'product', 'offer', 'reason')
    list_filter = ('publication',)
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False
    def has_change_permission(self, request, obj=None): return False


class JobAdmin(admin.ModelAdmin):
    list_display = ('id', 'scheduled_for', 'status', 'updated_at', 'error')
    actions = ['retry_failed']
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False
    def get_readonly_fields(self, request, obj=None):
        return tuple(field.name for field in self.model._meta.fields)

    @admin.action(description='Повторить завершившиеся ошибкой задания', permissions=['change'])
    def retry_failed(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        fields = {'status': 'pending', 'error': ''}
        if any(field.name == 'attempts' for field in self.model._meta.fields):
            fields['attempts'] = 0
        count = queryset.filter(status='failed').update(**fields)
        self.message_user(request, f'Поставлено на повтор: {count}', messages.SUCCESS)


admin.site.register(SourceJob, JobAdmin)
admin.site.register(MailJob, JobAdmin)
admin.site.register(PublicationJob, JobAdmin)
admin.site.register(MaintenanceJob, JobAdmin)


@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'actor', 'event', 'reference')
    list_filter = ('event',)
    readonly_fields = ('created_at', 'actor', 'event', 'reference', 'details')
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False
    def has_change_permission(self, request, obj=None): return False


class OrderLineInline(admin.TabularInline):
    model = CustomerOrderLine
    extra = 0
    can_delete = False
    readonly_fields = ('sku', 'name', 'quantity', 'price', 'source_line')
    def has_add_permission(self, request, obj=None): return False
    def has_change_permission(self, request, obj=None): return False


@admin.register(CustomerOrder)
class CustomerOrderAdmin(admin.ModelAdmin):
    list_display = ('id', 'organisation', 'created_at', 'address', 'contact', 'total')
    readonly_fields = ('organisation', 'publication', 'idempotency_key', 'created_at', 'address', 'contact', 'comment', 'total', 'currency', 'sale_vat')
    inlines = [OrderLineInline]
    actions = ['export_orders']
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False

    @admin.action(description='Скачать выбранные заказы XLSX')
    def export_orders(self, request, queryset):
        from io import BytesIO
        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell
        from django.http import HttpResponse
        from django.utils import timezone
        wb = Workbook(write_only=True)
        sheet = wb.create_sheet('Заказы')
        sheet.append(['Номер', 'Покупатель', 'Адрес', 'Контакт', 'Артикул', 'Наименование',
                      'Количество', 'Цена', 'Валюта', 'НДС (доля)', 'Источник',
                      'Комментарий к доставке', 'Дата заказа (Минск)', 'Итого заказа (повтор)', 'Выпуск'])
        for order in queryset.select_related('organisation').prefetch_related('lines__source_line__offer__source'):
            for line in order.lines.all():
                values = [order.pk, order.organisation.name, order.address, order.contact, line.sku, line.name,
                          line.quantity, line.price, order.currency, order.sale_vat, line.source_line.offer.source.name,
                          order.comment, timezone.localtime(order.created_at).replace(tzinfo=None), order.total, order.publication_id]
                cells = []
                for value in values:
                    cell = WriteOnlyCell(sheet, value=value)
                    if isinstance(value, str):
                        cell.data_type = 's'
                    elif value is not None and hasattr(value, 'hour'):
                        cell.number_format = 'dd.mm.yyyy hh:mm'
                    cells.append(cell)
                sheet.append(cells)
        output = BytesIO()
        wb.save(output)
        response = HttpResponse(output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = 'attachment; filename="orders.xlsx"'
        response['Cache-Control'] = 'no-store'
        return response


@admin.register(Organisation)
class OrganisationAdmin(admin.ModelAdmin):
    list_display = ('name', 'profile', 'active')
    actions = ['new_link']

    @admin.action(description='Выпустить персональную ссылку')
    def new_link(self, request, queryset):
        if not request.user.has_perm('inventory.add_downloadtoken'):
            raise PermissionDenied
        if queryset.count() != 1:
            self.message_user(request, 'Выберите одну организацию', messages.ERROR)
            return
        from datetime import timedelta
        from django.utils import timezone
        org = queryset.first()
        from django.conf import settings
        base = getattr(settings, 'B2B_PUBLIC_URL', '')
        if not base.startswith('https://'):
            self.message_user(request, 'Не настроен публичный HTTPS-адрес', messages.ERROR)
            return
        token = issue_token(org, timezone.now() + timedelta(days=org.link_ttl_days))
        response = TemplateResponse(request, 'admin/inventory/token.html', {
            **self.admin_site.each_context(request), 'title': 'Персональная ссылка',
            'url': base.rstrip('/') + reverse('token_download', args=[token]), 'opts': self.model._meta})
        response['Cache-Control'] = 'no-store'
        return response


@admin.register(DownloadToken)
class DownloadTokenAdmin(admin.ModelAdmin):
    list_display = ('id', 'organisation', 'created_at', 'expires_at', 'revoked_at')
    readonly_fields = ('organisation', 'digest', 'created_at', 'expires_at', 'revoked_at')
    actions = ['revoke']
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False
    @admin.action(permissions=['change'], description='Отозвать ссылки')
    def revoke(self, request, queryset):
        from django.utils import timezone
        queryset.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())


class MailRecipientAdminForm(forms.ModelForm):
    class Meta:
        model = MailRecipient
        fields = '__all__'
        labels = {'organisation': 'Покупатель', 'email': 'Адрес получателя', 'mode': 'Способ доставки',
                  'active': 'Рассылка включена', 'scheduled_time': 'Ежедневная отправка',
                  'skip_identical': 'Не отправлять повторно неизменившийся прайс',
                  'oversize_policy': 'Если вложение превышает допустимый размер'}


@admin.register(MailRecipient)
class MailRecipientAdmin(admin.ModelAdmin):
    form = MailRecipientAdminForm
    fieldsets = (
        ('Получатель', {'fields': ('organisation', 'email', 'active')}),
        ('Рассылка', {'fields': ('mode', 'scheduled_time', 'skip_identical', 'oversize_policy'),
         'description': 'Время указывается по Минску. При пустом времени автоматическая отправка не запускается.'}),
    )
    list_display = ('organisation', 'email', 'mode', 'active')
    actions = ['queue_latest']

    @admin.action(description='Поставить актуальный прайс в очередь')
    def queue_latest(self, request, queryset):
        if not request.user.has_perm('inventory.add_delivery'):
            raise PermissionDenied
        from django.utils import timezone
        now = timezone.now()
        for recipient in queryset.select_related('organisation__profile'):
            publication = recipient.organisation.profile.publications.filter(status='published').order_by('-published_at', '-id').first()
            if publication:
                queue_delivery(recipient, publication, now)


@admin.register(Delivery)
class DeliveryAdmin(admin.ModelAdmin):
    list_display = ('id', 'recipient', 'publication', 'scheduled_for', 'status', 'attempts', 'updated_at')
    readonly_fields = ('recipient', 'publication', 'scheduled_for', 'status', 'attempts', 'updated_at', 'error')
    actions = ['retry_failed', 'retry_reviewed', 'mark_reviewed_as_sent']
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False

    @admin.action(description='Повторить доставки с ошибкой соединения', permissions=['change'])
    def retry_failed(self, request, queryset):
        count = queryset.filter(status='failed').update(status='pending', attempts=0, error='')
        self.message_user(request, f'Поставлено на повтор: {count}', messages.SUCCESS)

    @admin.action(description='После проверки повторить неоднозначные доставки', permissions=['change'])
    def retry_reviewed(self, request, queryset):
        from django.db import transaction
        if not self.has_change_permission(request):
            raise PermissionDenied
        if 'confirm_review_retry' not in request.POST:
            deliveries = list(queryset.filter(status='review').select_related('recipient__organisation', 'publication'))
            if not deliveries:
                self.message_user(request, 'Выберите доставки, требующие проверки.', messages.WARNING)
                return
            return TemplateResponse(request, 'admin/inventory/confirm_delivery_retry.html', {
                **self.admin_site.each_context(request), 'title': 'Повтор после проверки доставки',
                'deliveries': deliveries, 'action_checkbox_name': ACTION_CHECKBOX_NAME, 'opts': self.model._meta})
        count = 0
        with transaction.atomic():
            for delivery in queryset.select_for_update().filter(status='review'):
                delivery.status, delivery.attempts, delivery.error = 'pending', 0, ''
                delivery.save(update_fields=['status', 'attempts', 'error', 'updated_at'])
                AuditEvent.objects.create(actor=request.user, event='delivery.review_retry', reference=str(delivery.pk))
                count += 1
        self.message_user(request, f'Поставлено на повтор после проверки: {count}', messages.SUCCESS)

    @admin.action(description='После проверки отметить доставку как отправленную', permissions=['change'])
    def mark_reviewed_as_sent(self, request, queryset):
        count = queryset.filter(status='review').update(status='sent', error='Подтверждено сотрудником')
        self.message_user(request, f'Подтверждено отправок: {count}', messages.SUCCESS)


@admin.register(RegistrationRequest)
class RegistrationAdmin(admin.ModelAdmin):
    list_display = ('user', 'organisation_name', 'created_at', 'reviewed_at')
    readonly_fields = ('user', 'organisation_name', 'created_at', 'reviewed_at')
    actions = ['approve']
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False

    @admin.action(description='Одобрить пользователей, привязанных к организации')
    def approve(self, request, queryset):
        if not is_primary_admin(request):
            raise PermissionDenied
        from django.db import transaction
        from django.utils import timezone
        for item_id in queryset.values_list('pk', flat=True):
            with transaction.atomic():
                item = RegistrationRequest.objects.select_for_update().select_related('user').get(pk=item_id)
                if item.reviewed_at is not None:
                    self.message_user(request, f'{item.user}: заявка уже рассмотрена', messages.WARNING)
                    continue
                if not item.user.buyer_organisations.filter(active=True).exists():
                    self.message_user(request, f'{item.user}: сначала привяжите организацию', messages.ERROR)
                    continue
                item.user.is_active = True
                item.user.save(update_fields=['is_active'])
                item.reviewed_at = timezone.now()
                item.save(update_fields=['reviewed_at'])
                AuditEvent.objects.create(actor=request.user, event='registration.approved', reference=str(item.pk),
                                          details={'user_id': item.user_id})
admin.site.site_header = 'B2B-портал — разработка'
admin.site.site_title = 'B2B-портал'
admin.site.index_template = 'admin/b2b_index.html'
