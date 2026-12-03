from django import forms
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from .import_service import MAX_BYTES, apply_snapshot, check_url, stage_configured, stage_xls
from .models import Category, CustomerOrder, Delivery, DownloadToken, ExchangeRate, ImportRun, Mailbox, MailFilter, MailMessage, MailRecipient, Offer, Organisation, PriceOverride, PriceProfile, PriceRule, Product, Publication, RegistrationRequest, Source, SourceMatch, SourceTemplate
from .delivery import issue_token, queue_delivery
from .sales import publish_profile


class CategoryForm(forms.Form):
    category = forms.ModelChoiceField(label='Категория', queryset=Category.objects.all())


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'manufacturer', 'article', 'category')
    search_fields = ('code', 'name', 'article', 'manufacturer')
    list_filter = ('category', 'manufacturer')
    actions = ['assign_category']

    @admin.action(description='Назначить выбранным товарам категорию')
    def assign_category(self, request, queryset):
        form = CategoryForm(request.POST if 'apply' in request.POST else None)
        if 'apply' in request.POST and form.is_valid():
            count = queryset.update(category=form.cleaned_data['category'])
            self.message_user(request, f'Категория назначена: {count}', messages.SUCCESS)
            return None
        return TemplateResponse(request, 'admin/inventory/assign_category.html', {
            **self.admin_site.each_context(request), 'title': 'Назначить категорию',
            'form': form, 'products': queryset, 'action_checkbox_name': ACTION_CHECKBOX_NAME,
            'opts': self.model._meta,
        })

    list_editable = ('category',)
    list_per_page = 100


@admin.register(Offer)
class OfferAdmin(admin.ModelAdmin):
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


@admin.register(Source)
class SourceAdmin(admin.ModelAdmin):
    list_display = ('name', 'supplier', 'active', 'upload_link')
    actions = ['fetch_url']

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
                     name='inventory_source_upload')] + super().get_urls()

    @admin.display(description='Проверка XLS')
    def upload_link(self, obj):
        return format_html('<a href="{}">Загрузить для проверки</a>',
                           reverse('admin:inventory_source_upload', args=[obj.pk]))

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
                    return redirect('admin:inventory_importrun_change', run.pk)
                except ValueError as exc:
                    form.add_error('file', str(exc))
        return TemplateResponse(request, 'admin/inventory/upload.html', {
            **self.admin_site.each_context(request), 'title': 'Загрузка собственного XLS',
            'form': form, 'source': source, 'opts': self.model._meta})


@admin.register(ImportRun)
class ImportRunAdmin(admin.ModelAdmin):
    list_display = ('id', 'source', 'created_at', 'status', 'applied_at')
    readonly_fields = ('source', 'created_at', 'content_hash', 'template_version', 'template',
                       'template_fingerprint', 'template_config', 'rows', 'errors', 'status', 'applied_at')
    exclude = ('original',)
    actions = ['apply_selected']

    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False

    @admin.action(description='Применить один проверенный полный снимок')
    def apply_selected(self, request, queryset):
        if not request.user.has_perm('inventory.change_offer'):
            raise PermissionDenied
        if queryset.count() != 1:
            self.message_user(request, 'Выберите одну загрузку.', messages.ERROR)
            return
        try:
            apply_snapshot(queryset.first().pk)
        except ValueError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(request, 'Снимок применён.', messages.SUCCESS)


admin.site.register(SourceMatch)
admin.site.register(SourceTemplate)
admin.site.register(Mailbox)
admin.site.register(MailFilter)


@admin.register(MailMessage)
class MailMessageAdmin(admin.ModelAdmin):
    list_display = ('mailbox', 'uid', 'created_at', 'status', 'detail', 'import_run')
    readonly_fields = ('mailbox', 'uidvalidity', 'uid', 'created_at', 'status', 'detail', 'import_run')
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False
admin.site.register(ExchangeRate)
admin.site.register(PriceRule)
admin.site.register(PriceOverride)


@admin.register(PriceProfile)
class ProfileAdmin(admin.ModelAdmin):
    list_display = ('name', 'markup', 'maximum_age_hours')
    actions = ['publish']

    @admin.action(description='Сформировать публикацию (прототип)')
    def publish(self, request, queryset):
        for profile in queryset:
            try:
                result = publish_profile(profile.pk)
                self.message_user(request, f'{profile}: выпуск {result.pk}', messages.SUCCESS)
            except ValueError as exc:
                self.message_user(request, f'{profile}: {exc}', messages.ERROR)


@admin.register(Publication)
class PublicationAdmin(admin.ModelAdmin):
    list_display = ('id', 'profile', 'created_at')
    readonly_fields = ('profile', 'created_at')
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False
    def has_change_permission(self, request, obj=None): return False


@admin.register(CustomerOrder)
class CustomerOrderAdmin(admin.ModelAdmin):
    list_display = ('id', 'organisation', 'created_at', 'address', 'contact', 'total')
    readonly_fields = ('organisation', 'publication', 'idempotency_key', 'created_at', 'address', 'contact', 'comment', 'total')
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(Organisation)
class OrganisationAdmin(admin.ModelAdmin):
    list_display = ('name', 'profile', 'active')
    actions = ['new_link']

    @admin.action(description='Выпустить персональную ссылку (30 дней)')
    def new_link(self, request, queryset):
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
        token = issue_token(org, timezone.now() + timedelta(days=30))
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
    @admin.action(description='Отозвать ссылки')
    def revoke(self, request, queryset):
        from django.utils import timezone
        queryset.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())


@admin.register(MailRecipient)
class MailRecipientAdmin(admin.ModelAdmin):
    list_display = ('organisation', 'email', 'mode', 'active')
    actions = ['queue_latest']

    @admin.action(description='Поставить актуальный прайс в очередь')
    def queue_latest(self, request, queryset):
        if not request.user.has_perm('inventory.add_delivery'):
            raise PermissionDenied
        from django.utils import timezone
        now = timezone.now()
        for recipient in queryset.select_related('organisation__profile'):
            publication = recipient.organisation.profile.publications.order_by('-id').first()
            if publication:
                queue_delivery(recipient, publication, now)


@admin.register(Delivery)
class DeliveryAdmin(admin.ModelAdmin):
    list_display = ('id', 'recipient', 'publication', 'scheduled_for', 'status', 'attempts', 'updated_at')
    readonly_fields = ('recipient', 'publication', 'scheduled_for', 'status', 'attempts', 'updated_at', 'error')
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(RegistrationRequest)
class RegistrationAdmin(admin.ModelAdmin):
    list_display = ('user', 'organisation_name', 'created_at', 'reviewed_at')
    readonly_fields = ('user', 'organisation_name', 'created_at', 'reviewed_at')
    actions = ['approve']
    def has_add_permission(self, request): return False
    def has_delete_permission(self, request, obj=None): return False

    @admin.action(description='Одобрить пользователей, привязанных к организации')
    def approve(self, request, queryset):
        if not request.user.has_perm('auth.change_user'):
            raise PermissionDenied
        from django.db import transaction
        from django.utils import timezone
        for item in queryset.select_related('user'):
            if not item.user.buyer_organisations.filter(active=True).exists():
                self.message_user(request, f'{item.user}: сначала привяжите организацию', messages.ERROR)
                continue
            with transaction.atomic():
                item.user.is_active = True
                item.user.save(update_fields=['is_active'])
                item.reviewed_at = timezone.now()
                item.save(update_fields=['reviewed_at'])
admin.site.site_header = 'B2B-портал — разработка'
admin.site.site_title = 'B2B-портал'
