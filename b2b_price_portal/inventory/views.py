import uuid
from decimal import Decimal, InvalidOperation
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django import forms
from django.contrib.auth import get_user_model
from django.http import Http404, HttpResponse, JsonResponse
from django.http import FileResponse
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST
from django.views.decorators.clickjacking import xframe_options_sameorigin
from .delivery import publication_xlsx, resolve_token, safe_publication_lines
from .models import AuditEvent, CustomerOrder, Organisation, RegistrationRequest
from .sales import place_order


@never_cache
@xframe_options_sameorigin
def staff_entry(request):
    from django.contrib import admin
    if request.META.get('b2b.trusted_ingress') is True or (request.user.is_authenticated and request.user.is_staff):
        return admin.site.admin_view(staff_workspace)(request)
    if request.user.is_authenticated:
        return redirect('buyer_index')
    return render(request, 'inventory/entry.html')


@never_cache
@xframe_options_sameorigin
def staff_workspace(request, section='sources'):
    """Staff landing pages; underlying administration keeps its own permission checks."""
    from django.db.models import Count, Max, Q, Subquery, OuterRef, F
    from django.utils import timezone
    from datetime import timedelta
    from .models import Source, ImportRun

    if section not in {'sources', 'catalog', 'pricing', 'publication', 'mail'}:
        raise Http404
    context = {'section': section, 'title': 'Рабочее пространство', 'query': request.GET.get('q', '').strip()[:200]}
    if section == 'publication' and request.user.has_perm('inventory.view_priceprofile') and request.user.has_perm('inventory.view_publication'):
        from django.core.paginator import Paginator
        from .models import PriceProfile, Publication
        profiles = PriceProfile.objects.order_by('name', 'pk')
        context['profiles'] = profiles
        profile_id = request.GET.get('profile', '')
        if profile_id:
            if not profile_id.isascii() or not profile_id.isdigit() or len(profile_id) > 10:
                raise Http404
            selected = get_object_or_404(profiles, pk=int(profile_id))
        else:
            selected = profiles.first()
        context['selected_profile'] = selected
        if selected:
            publications = selected.publications.order_by('-created_at', '-pk')
            context['publications'] = publications[:50]
            context['published_release'] = selected.publications.filter(status='published').order_by('-published_at', '-pk').first()
            publication_id = request.GET.get('release', '')
            if publication_id:
                if not publication_id.isascii() or not publication_id.isdigit() or len(publication_id) > 10:
                    raise Http404
                publication = get_object_or_404(Publication, pk=int(publication_id), profile=selected)
            else:
                publication = publications.first()
            context['publication'] = publication
            if publication:
                context['sale_vat_percent'] = publication.sale_vat * 100
                context['publication_stale'] = bool(publication.status == 'published' and (not publication.published_at or
                    publication.published_at < timezone.now() - timedelta(hours=selected.maximum_age_hours)))
                if request.user.has_perm('inventory.view_publicationline'):
                    safe_lines = safe_publication_lines(publication)
                    context['quarantine_exclusions'] = publication.lines.count() - safe_lines.count()
                    lines = safe_lines.order_by('sku', 'pk')
                    if request.user.has_perm('inventory.view_source'):
                        lines = lines.select_related('offer__source')
                    if context['query']:
                        lines = lines.filter(Q(sku__icontains=context['query']) | Q(name__icontains=context['query']) |
                                             Q(category__icontains=context['query']))
                    context['lines'] = Paginator(lines, 50).get_page(request.GET.get('page'))
    if section == 'sources' and request.user.has_perm('inventory.view_source'):
        from .models import PriceQuarantine, MailJob, MailMessage, SourceJob, PublicationJob, Delivery
        if request.user.has_perm('inventory.view_offer'):
            context['quarantine_count'] = PriceQuarantine.objects.filter(pending=True, present=True).count()
        if request.user.has_perm('inventory.view_importrun'):
            last_applied = ImportRun.objects.filter(source_id=OuterRef('source_id'), status='applied').order_by('-applied_at', '-pk')
            unresolved_errors = ImportRun.objects.filter(status__in=['error', 'review'], source__active=True,
                mailmessage__isnull=True).annotate(
                last_applied=Subquery(last_applied.values('applied_at')[:1])).filter(
                Q(last_applied__isnull=True) | Q(created_at__gt=F('last_applied')))
            context['error_import_count'] = unresolved_errors.values('source_id').distinct().count()
        failed_jobs = 0
        for model, relation, permission in ((MailJob, 'mailbox_id', 'inventory.view_mailjob'),
                                             (SourceJob, 'source_id', 'inventory.view_sourcejob'),
                                             (PublicationJob, 'profile_id', 'inventory.view_publicationjob')):
            if request.user.has_perm(permission):
                latest_job = model.objects.filter(**{relation: OuterRef(relation)}).order_by('-scheduled_for', '-pk')
                failed_jobs += model.objects.annotate(latest_id=Subquery(latest_job.values('pk')[:1])).filter(
                    pk=F('latest_id'), status__in=['failed', 'review']).count()
        if request.user.has_perm('inventory.view_delivery'):
            latest_delivery = Delivery.objects.filter(recipient_id=OuterRef('recipient_id')).order_by('-scheduled_for', '-pk')
            failed_jobs += Delivery.objects.annotate(latest_id=Subquery(latest_delivery.values('pk')[:1])).filter(
                pk=F('latest_id'), status__in=['failed', 'review']).count()
        context['failed_jobs_count'] = failed_jobs
        if request.user.has_perm('inventory.view_mailmessage'):
            context['mail_attention_count'] = MailMessage.objects.filter(status='review', import_run__isnull=True,
                acknowledged=False).count()
            latest = ImportRun.objects.filter(source_id=OuterRef('import_run__source_id'), status='applied').order_by('-applied_at', '-pk')
            unresolved_mail = MailMessage.objects.filter(status__in=['review', 'error'], import_run__isnull=False,
                import_run__source__active=True).exclude(
                detail='Письмо получено не позже последнего применённого прайса; требуется проверка').annotate(
                    latest_applied=Subquery(latest.values('applied_at')[:1])).filter(
                    Q(latest_applied__isnull=True) | Q(received_at__gt=F('latest_applied')) |
                    Q(received_at__isnull=True, created_at__gt=F('latest_applied')))
            context['mail_review_count'] = unresolved_mail.values('import_run__source_id').distinct().count()
        latest = ImportRun.objects.filter(source_id=OuterRef('pk'), status='applied').order_by('-applied_at', '-pk')
        sources = Source.objects.annotate(offer_count=Count('offers', filter=Q(offers__available=True), distinct=True),
            latest_offer=Max('offers__updated_at', filter=Q(offers__available=True)),
            latest_import_id=Subquery(latest.values('pk')[:1]),
            latest_import_status=Subquery(latest.values('status')[:1]),
            latest_import_at=Subquery(latest.values('applied_at')[:1]))
        if context['query']:
            sources = sources.filter(Q(name__icontains=context['query']) | Q(supplier__icontains=context['query']))
        sources = sources.order_by('name')
        from django.core.paginator import Paginator
        page = Paginator(sources, 50).get_page(request.GET.get('page'))
        for source in page:
            latest_data = max((value for value in (source.latest_offer, source.last_successful_url_check) if value), default=None)
            source.workspace_state = ('Отключён' if not source.active else 'Нет данных' if not latest_data else
                'Актуален' if latest_data >= timezone.now() - timedelta(hours=source.max_age_hours) else 'Требует обновления')
        context['sources'] = page
    return render(request, 'inventory/workspace.html', context)


@never_cache
def workspace_quarantine(request):
    from django.core.paginator import Paginator
    from .models import PriceQuarantine
    if not request.user.has_perm('inventory.view_offer'):
        raise PermissionDenied
    from django.db.models import Q
    query = request.GET.get('q', '').strip()[:200]
    items = PriceQuarantine.objects.filter(pending=True, present=True).select_related(
        'offer__product', 'offer__source').order_by('-updated_at', '-pk')
    if query:
        items = items.filter(Q(offer__product__name__icontains=query) | Q(offer__product__code__icontains=query) |
                             Q(offer__source_code__icontains=query) | Q(offer__source__name__icontains=query))
    page = Paginator(items, 50).get_page(request.GET.get('page'))
    for item in page:
        item.deviation_percent = (abs(item.offer.price - item.reference_price) * 100 / item.reference_price
                                  if item.reference_price else None)
    return render(request, 'inventory/quarantine.html', {'items': page, 'query': query})


def workspace_quarantine_settings(request):
    from django.contrib import messages
    from django.core.paginator import Paginator
    from django.db import transaction
    from .models import Source
    if not request.user.has_perm('inventory.change_source'):
        raise PermissionDenied
    if request.method == 'POST':
        source_id = request.POST.get('source_id', '')
        if not source_id.isascii() or not source_id.isdigit() or len(source_id) > 10:
            raise Http404
        source = get_object_or_404(Source, pk=int(source_id))
        try:
            percent = Decimal(request.POST.get('percent', '').strip().replace(',', '.'))
            expected = Decimal(request.POST.get('old_percent', '').strip().replace(',', '.'))
            if (not percent.is_finite() or not expected.is_finite() or not Decimal(0) <= percent <= Decimal('9999')
                    or percent.as_tuple().exponent < -2):
                raise ValueError
        except (InvalidOperation, ValueError):
            messages.error(request, 'Введите процент от 0 до 9999, максимум с двумя знаками после запятой.')
        else:
            with transaction.atomic():
                source = Source.objects.select_for_update().get(pk=source.pk)
                if source.price_change_limit * 100 != expected:
                    messages.error(request, 'Порог уже изменён в другом окне. Проверьте новое значение.')
                else:
                    previous = source.price_change_limit
                    source.price_change_limit = percent / 100
                    source.save(update_fields=['price_change_limit'])
                    AuditEvent.objects.create(actor=request.user, event='price_quarantine.threshold_changed', reference=str(source.pk),
                        details={'old': str(previous), 'new': str(source.price_change_limit)})
                    messages.success(request, f'Порог для «{source.name}» сохранён.')
        return redirect('workspace_quarantine_settings')
    sources = Paginator(Source.objects.order_by('name', 'pk'), 50).get_page(request.GET.get('page'))
    for source in sources:
        source.price_change_percent = (source.price_change_limit * 100).quantize(Decimal('0.01'))
    return render(request, 'inventory/quarantine_settings.html', {'sources': sources})


@require_POST
def workspace_quarantine_approve(request, quarantine_id):
    from django.contrib import messages
    from django.db import transaction
    from django.utils import timezone
    from .models import PriceQuarantine, Offer, Source
    from .import_service import queue_profile_updates
    if not request.user.has_perm('inventory.change_offer'):
        raise PermissionDenied
    with transaction.atomic():
        entry = get_object_or_404(PriceQuarantine.objects.select_related('offer'), pk=quarantine_id)
        Source.objects.select_for_update().get(pk=entry.offer.source_id)
        entry = PriceQuarantine.objects.select_for_update().select_related('offer__source').get(pk=quarantine_id)
        if not entry.pending or not entry.present or not entry.offer.source.active:
            messages.error(request, 'Цена больше не ожидает подтверждения или отсутствует в текущем прайсе.')
            return redirect('workspace_quarantine')
        try:
            expected_run = int(request.POST.get('run_id', ''))
            expected_price = Decimal(request.POST.get('price', '').strip())
            if not expected_price.is_finite():
                raise ValueError
        except (ValueError, InvalidOperation):
            messages.error(request, 'Не удалось проверить версию цены. Обновите страницу и повторите.')
            return redirect('workspace_quarantine')
        offer = Offer.objects.select_for_update().get(pk=entry.offer_id)
        if entry.run_id != expected_run or offer.price != expected_price:
            messages.error(request, 'Цена изменилась после открытия страницы. Проверьте новое значение.')
            return redirect('workspace_quarantine')
        offer.available = True
        offer.save(update_fields=['available', 'updated_at'])
        entry.pending = False
        entry.save(update_fields=['pending', 'updated_at'])
        AuditEvent.objects.create(actor=request.user, event='price_quarantine.approved', reference=str(entry.pk),
            details={'offer_id': offer.pk, 'source_id': offer.source_id,
                     'old_price': str(entry.reference_price), 'new_price': str(offer.price)})
        queue_profile_updates(offer.source_id)
    messages.success(request, 'Цена подтверждена. Сводный прайс будет пересчитан автоматически.')
    return redirect('workspace_quarantine')


@require_POST
def workspace_prepare_price(request, profile_id):
    from django.contrib import messages
    from django.db import DatabaseError
    from .models import PriceProfile
    from .sales import prepare_profile
    if not (request.user.has_perm('inventory.view_priceprofile') and request.user.has_perm('inventory.view_publication')
            and request.user.has_perm('inventory.view_publicationline') and request.user.has_perm('inventory.add_publication')):
        raise PermissionDenied
    profile = get_object_or_404(PriceProfile, pk=profile_id)
    try:
        publication = prepare_profile(profile.pk)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(f"{reverse('staff_workspace_section', args=['publication'])}?profile={profile.pk}")
    except DatabaseError:
        messages.error(request, 'Не удалось подготовить прайс: база занята или недоступна. Повторите попытку позже.')
        return redirect(f"{reverse('staff_workspace_section', args=['publication'])}?profile={profile.pk}")
    messages.success(request, 'Черновик подготовлен. Проверьте цены и диагностику перед публикацией.')
    return redirect(f"{reverse('staff_workspace_section', args=['publication'])}?profile={profile.pk}&release={publication.pk}")


@require_POST
def workspace_publish_price(request, publication_id):
    from django.contrib import messages
    from django.db import DatabaseError
    from .models import Publication
    from .sales import publish_draft
    if not (request.user.has_perm('inventory.view_publication') and request.user.has_perm('inventory.view_publicationline') and request.user.has_perm('inventory.add_publication')
            and request.user.has_perm('inventory.change_publication')):
        raise PermissionDenied
    publication = get_object_or_404(Publication, pk=publication_id)
    try:
        publish_draft(publication.pk, actor=request.user)
        messages.success(request, 'Прайс опубликован. Клиентам доступен этот выпуск.')
    except ValueError as exc:
        messages.error(request, str(exc))
    except DatabaseError:
        messages.error(request, 'Не удалось опубликовать прайс: база занята или недоступна. Повторите попытку позже.')
    return redirect(f"{reverse('staff_workspace_section', args=['publication'])}?profile={publication.profile_id}&release={publication.pk}")


@never_cache
@xframe_options_sameorigin
def workspace_mail_log(request, kind):
    from datetime import timedelta
    from django.core.paginator import Paginator
    from django.db.models import F, Q
    from .models import MailMessage
    if not request.user.has_perm('inventory.view_mailmessage'):
        raise PermissionDenied
    if kind not in ('processed', 'unrecognized'):
        raise Http404
    messages = (MailMessage.objects.exclude(status='before_start')
        .filter(Q(received_at__gte=F('mailbox__import_since') - timedelta(seconds=1)) |
                Q(received_at__isnull=True, created_at__gte=F('mailbox__import_since')))
        .select_related('mailbox', 'import_run__source'))
    if kind == 'processed':
        messages = messages.filter(import_run__isnull=False)
    else:
        messages = messages.filter(import_run__isnull=True)
    page = Paginator(messages.order_by('-received_at', '-id'), 50).get_page(request.GET.get('page'))
    return render(request, 'inventory/mail_log.html', {'page': page, 'kind': kind})


@require_POST
def workspace_mail_acknowledge(request, message_id):
    from django.contrib import messages
    from .models import MailMessage
    if not request.user.has_perm('inventory.change_mailmessage'):
        raise PermissionDenied
    item = get_object_or_404(MailMessage, pk=message_id, status='review', import_run__isnull=True)
    if not item.acknowledged:
        item.acknowledged = True
        item.save(update_fields=['acknowledged'])
        AuditEvent.objects.create(actor=request.user, event='mail_issue.acknowledged', reference=str(item.pk))
    messages.success(request, 'Ошибка отмечена как просмотренная. Письмо остаётся в журнале.')
    return redirect('workspace_mail_log', kind='unrecognized')


@require_POST
def workspace_fetch_source(request, source_id):
    from django.contrib import messages
    from .import_service import check_url
    from .models import Source
    if not (request.user.has_perm('inventory.change_source') and request.user.has_perm('inventory.add_importrun')):
        raise PermissionDenied
    source = get_object_or_404(Source, pk=source_id)
    try:
        run, created = check_url(source)
        messages.success(request, f'{source.name}: загрузка №{run.pk}, {run.get_status_display().lower()}.')
    except Exception:
        messages.error(request, f'{source.name}: не удалось получить или проверить файл. Проверьте адрес и настройки источника.')
    return redirect('staff_workspace')


class WorkspaceSourceForm(forms.Form):
    name = forms.CharField(label='Название прайса', max_length=200)
    supplier = forms.CharField(label='Поставщик', max_length=200)
    url = forms.URLField(label='Ссылка на файл', required=False, max_length=2048,
        help_text='Необязательно: для файла по ссылке укажите HTTPS-адрес. Почту можно настроить отдельно.')
    trusted = forms.BooleanField(label='Доверенный источник для создания товаров', required=False,
        help_text='После проверки и применения загрузки отсутствующие товары с производителем и артикулом могут создаваться в базе.')
    allow_unknown = forms.BooleanField(label='Разрешить создавать карточки без производителя', required=False,
        help_text='Для доверенного источника: такие карточки не сопоставляются автоматически с другими прайсами, возможны дубликаты.')
    own_catalogue = forms.BooleanField(label='Это основной каталог: использовать мои коды товаров', required=False,
        help_text='Новые карточки получат код товара из этого файла. Используйте только для собственной номенклатуры.')
    price_purpose = forms.ChoiceField(label='Назначение цены', required=False, initial='cost',
        choices=[('cost', 'Себестоимость'), ('sale', 'Готовая отпускная цена')])

    def clean(self):
        data = super().clean()
        if data.get('allow_unknown') and not data.get('trusted'):
            self.add_error('allow_unknown', 'Сначала отметьте источник как доверенный.')
        if data.get('own_catalogue') and not data.get('trusted'):
            self.add_error('own_catalogue', 'Для основного каталога разрешите создание карточек из доверенного источника.')
        return data

    def clean_url(self):
        from urllib.parse import urlsplit
        value = self.cleaned_data['url']
        parsed = urlsplit(value)
        if value and (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password):
            raise forms.ValidationError('Укажите HTTPS-ссылку без логина и пароля.')
        return value


def workspace_source_create(request):
    from urllib.parse import urlsplit
    from .models import Source
    if not request.user.has_perm('inventory.add_source'):
        raise PermissionDenied
    form = WorkspaceSourceForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        host = urlsplit(data['url']).hostname if data['url'] else None
        source = Source.objects.create(name=data['name'], supplier=data['supplier'], url=data['url'],
                      allowed_hosts=[host] if host else [], trusted_auto_create=data['trusted'],
                      auto_create_without_manufacturer=data['allow_unknown'],
                      use_source_code_for_product=data['own_catalogue'], price_purpose=data['price_purpose'] or 'cost')
        if request.user.has_perm('inventory.change_source') and request.user.has_perm('inventory.add_sourcetemplate') and request.user.has_perm('inventory.add_importrun'):
            return redirect('workspace_source_setup', source_id=source.pk)
        return redirect('staff_workspace')
    return render(request, 'inventory/source_create.html', {'form': form})


class WorkspaceSourceSettingsForm(WorkspaceSourceForm):
    active = forms.BooleanField(label='Источник включён', required=False)
    max_age_hours = forms.IntegerField(label='Считать данные актуальными, часов', min_value=1, max_value=8760)
    priority = forms.IntegerField(label='Приоритет источника', min_value=0, max_value=2147483647,
        help_text='Чем меньше число, тем выше приоритет, если он включён в профиле цен.')
    scheduled_time = forms.TimeField(label='Ежедневная проверка ссылки', required=False,
        widget=forms.TimeInput(format='%H:%M', attrs={'type': 'time'}),
        help_text='Время по Минску. Оставьте пустым, если файл поступает только по почте.')
    poll_interval_minutes = forms.IntegerField(label='Проверять ссылку каждые, минут', required=False,
        min_value=5, max_value=1440,
        help_text='Например, 60 для проверки раз в час. Интервал имеет приоритет над ежедневным временем.')
    allowed_hosts = forms.CharField(label='Дополнительные домены для перенаправлений', required=False,
        widget=forms.Textarea(attrs={'rows': 3}),
        help_text='По одному домену в строке. Домен самой ссылки добавляется автоматически.')
    price_change_percent = forms.DecimalField(label='Порог карантина цен, %', min_value=0, max_value=9999,
        decimal_places=2, help_text='Например, 50: при отклонении более 50% цена потребует проверки.')
    row_change_percent = forms.DecimalField(label='Допустимое изменение количества строк, %', min_value=0,
        max_value=9999, decimal_places=2,
        help_text='При большем изменении полный файл ожидает проверки.')

    def clean_url(self):
        from urllib.parse import urlsplit
        value = super().clean_url()
        try:
            parsed = urlsplit(value)
            if value and (parsed.fragment or parsed.port not in (None, 443)):
                raise forms.ValidationError('Укажите HTTPS-ссылку на стандартном порту без фрагмента.')
        except ValueError:
            raise forms.ValidationError('Некорректный адрес ссылки.')
        return value

    def clean_allowed_hosts(self):
        from urllib.parse import urlsplit
        values = [value.strip().lower().rstrip('.') for value in self.cleaned_data['allowed_hosts'].splitlines() if value.strip()]
        if len(values) > 30:
            raise forms.ValidationError('Укажите не более 30 доменов.')
        for host in values:
            try:
                parsed = urlsplit('https://' + host)
                valid = (parsed.hostname == host and parsed.netloc == host and parsed.port is None and
                         parsed.username is None and not parsed.path and not parsed.query and not parsed.fragment)
            except ValueError:
                valid = False
            if not valid:
                raise forms.ValidationError('Укажите домены без протокола, пути и порта, по одному в строке.')
        return list(dict.fromkeys(values))


def source_settings_version(source):
    import hashlib
    import json
    fields = ('name', 'supplier', 'url', 'allowed_hosts', 'active', 'use_source_code_for_product', 'price_purpose',
              'max_age_hours', 'priority', 'scheduled_time', 'poll_interval_minutes', 'trusted_auto_create',
              'auto_create_without_manufacturer', 'price_change_limit', 'row_change_limit')
    payload = json.dumps([getattr(source, field) for field in fields], default=str, ensure_ascii=False,
                         separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


@never_cache
@require_http_methods(['GET', 'POST'])
def workspace_source_settings(request, source_id):
    from urllib.parse import urlsplit
    from django.contrib import messages
    from django.db import transaction
    from .models import Source
    if not request.user.has_perm('inventory.change_source'):
        raise PermissionDenied
    source = get_object_or_404(Source, pk=source_id)
    initial = {'name': source.name, 'supplier': source.supplier, 'url': source.url,
        'trusted': source.trusted_auto_create, 'allow_unknown': source.auto_create_without_manufacturer,
        'active': source.active, 'own_catalogue': source.use_source_code_for_product,
        'price_purpose': source.price_purpose, 'max_age_hours': source.max_age_hours, 'priority': source.priority,
        'scheduled_time': source.scheduled_time, 'poll_interval_minutes': source.poll_interval_minutes,
        'allowed_hosts': '\n'.join(source.allowed_hosts),
        'price_change_percent': (source.price_change_limit * 100).quantize(Decimal('0.01')),
        'row_change_percent': (source.row_change_limit * 100).quantize(Decimal('0.01'))}
    version = request.POST.get('settings_version', '') if request.method == 'POST' else source_settings_version(source)
    form = WorkspaceSourceSettingsForm(request.POST or None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        host = urlsplit(data['url']).hostname
        hosts = data['allowed_hosts']
        if host and host.lower().rstrip('.') not in hosts:
            hosts.insert(0, host.lower().rstrip('.'))
        with transaction.atomic():
            source = Source.objects.select_for_update().get(pk=source.pk)
            if version != source_settings_version(source):
                form.add_error(None, 'Настройки изменились в другом окне или на другом компьютере. Обновите страницу и проверьте значения.')
            else:
                source.name = data['name']
                source.supplier = data['supplier']
                source.url = data['url']
                source.allowed_hosts = hosts
                source.active = data['active']
                source.use_source_code_for_product = data['own_catalogue']
                source.price_purpose = data['price_purpose'] or 'cost'
                source.max_age_hours = data['max_age_hours']
                source.priority = data['priority']
                source.scheduled_time = data['scheduled_time']
                source.poll_interval_minutes = data['poll_interval_minutes']
                source.trusted_auto_create = data['trusted']
                source.auto_create_without_manufacturer = data['allow_unknown']
                source.price_change_limit = data['price_change_percent'] / 100
                source.row_change_limit = data['row_change_percent'] / 100
                source.save(update_fields=['name', 'supplier', 'url', 'allowed_hosts', 'active', 'max_age_hours',
                    'priority', 'scheduled_time', 'poll_interval_minutes', 'trusted_auto_create', 'auto_create_without_manufacturer',
                    'use_source_code_for_product', 'price_purpose', 'price_change_limit', 'row_change_limit'])
                AuditEvent.objects.create(actor=request.user, event='source.settings_changed', reference=str(source.pk))
                from .import_service import queue_profile_updates
                queue_profile_updates(source.pk)
                messages.success(request, 'Настройки источника сохранены.')
                return redirect('workspace_source_settings', source_id=source.pk)
    return render(request, 'inventory/source_settings.html', {'form': form, 'source': source, 'settings_version': version})


def workspace_source_trust(request):
    from django.contrib import messages
    from django.db import transaction
    from .models import Source
    if not request.user.has_perm('inventory.change_source'):
        raise PermissionDenied
    sources = Source.objects.order_by('name', 'pk')
    error, selected, mode = '', [], ''
    if request.method == 'POST':
        mode = request.POST.get('mode', '')
        raw_ids = request.POST.getlist('source')
        try:
            if mode not in ('enable', 'disable') or not raw_ids or len(raw_ids) > 500:
                raise ValueError('Выберите действие и от 1 до 500 источников.')
            ids = {int(value) for value in raw_ids}
            if any(value < 1 or value > 9223372036854775807 for value in ids):
                raise ValueError('Некорректный источник.')
            selected = list(sources.filter(pk__in=ids))
            if len(selected) != len(ids):
                raise ValueError('Один из источников больше не существует.')
            if request.POST.get('confirmed') == 'yes':
                with transaction.atomic():
                    changed = Source.objects.filter(pk__in=ids).update(trusted_auto_create=(mode == 'enable'))
                    AuditEvent.objects.create(actor=request.user, event='source.trust_changed',
                        details={'source_ids': sorted(ids), 'trusted': mode == 'enable'})
                messages.success(request, f'Настройка доверия изменена для источников: {changed}.')
                return redirect('staff_workspace')
            return render(request, 'inventory/source_trust.html', {'selected': selected, 'mode': mode, 'confirm': True})
        except (ValueError, TypeError) as exc:
            error = str(exc)
    return render(request, 'inventory/source_trust.html', {'sources': sources, 'error': error})


def workspace_source_setup(request, source_id):
    from itertools import islice
    from django.db import transaction
    from .import_service import MAX_BYTES, stage_configured
    from .models import Source, SourceTemplate
    from .tabular import TableConfig, rows_from_csv, rows_from_xls, rows_from_xlsx
    if not all(request.user.has_perm('inventory.' + permission) for permission in
               ('change_source', 'add_sourcetemplate', 'add_importrun')):
        raise PermissionDenied
    source = get_object_or_404(Source, pk=source_id)
    labels = [('sku', 'Уникальный код в прайсе', True), ('name', 'Наименование', True),
              ('price', 'Закупочная цена', True), ('stock', 'Количество / наличие', True),
              ('stock_extra', 'Остаток второго собственного склада', False),
              ('availability', 'Статус наличия (например, под заказ)', False),
              ('price2', 'Вторая закупочная цена', False), ('stock2', 'Наличие для второй цены', False),
              ('manufacturer', 'Производитель', False), ('article', 'Артикул производителя', False),
              ('gtin', 'Штрихкод', False), ('category', 'Категория', False), ('rrp', 'РРЦ', False), ('expected_date', 'Дата поступления', False)]
    error = ''
    if request.method == 'POST':
        is_preview = request.POST.get('action') == 'preview'
        try:
            file = request.FILES.get('file')
            if not file or file.size > MAX_BYTES or file.size == 0:
                raise ValueError('Выберите файл размером до 10 МиБ')
            file_type = file.name.rsplit('.', 1)[-1].lower()
            if file_type not in ('xlsx', 'xls', 'csv'):
                raise ValueError('Поддерживаются только файлы XLSX, XLS и CSV')
            sheet = int(request.POST.get('sheet', '1')) - 1
            first_row = int(request.POST.get('first_row', '2'))
            header_row = int(request.POST.get('header_row', '1'))
            stock_header_row = int(request.POST.get('stock_header_row') or header_row)
            price_header_row = int(request.POST.get('price_header_row') or header_row)
            if not 0 <= sheet < 20 or not all(1 <= row <= 50000 for row in (first_row, header_row, stock_header_row, price_header_row)):
                raise ValueError('Проверьте номера листа и строк')
            content = file.read()
            cfg = TableConfig(sheet=sheet, first_row=1, encoding=request.POST.get('encoding', 'utf-8-sig'),
                              delimiter=request.POST.get('delimiter', ';'))
            reader = {'csv': rows_from_csv, 'xls': rows_from_xls, 'xlsx': rows_from_xlsx}[file_type]
            if is_preview:
                rows = list(islice(reader(content, cfg), 50))
                width = min(max((len(row) for _, row in rows), default=0), 60)
                return JsonResponse({'rows': [[str(v)[:300] if v is not None else '' for v in row[:width]] for _, row in rows],
                                     'width': width, 'truncated_columns': any(len(row) > 60 for _, row in rows)})
            columns = {}
            for key, label, required in labels:
                raw = request.POST.get('col_' + key, '')
                if not raw and required:
                    raise ValueError('Выберите колонку: ' + label)
                if raw:
                    index = int(raw) - 1
                    if not 0 <= index < 60:
                        raise ValueError('Некорректный номер колонки: ' + label)
                    columns[key] = index
            if len(set(columns[key] for key in ('sku', 'name', 'price', 'stock'))) != 4:
                raise ValueError('Для обязательных полей выберите разные колонки')
            if ('price2' in columns) != ('stock2' in columns):
                raise ValueError('Для второй цены выберите и цену, и соответствующее наличие')
            if 'stock_extra' in columns and ('price2' in columns or any(columns['stock_extra'] == value
                    for key, value in columns.items() if key != 'stock_extra')):
                raise ValueError('Для второго склада выберите отдельную колонку; с вариантами цен она несовместима')
            source_key_columns = []
            if request.POST.get('source_key_use_article') == 'on':
                if 'article' not in columns or columns['article'] == columns['sku']:
                    raise ValueError('Для составного кода выберите отдельную колонку артикула производителя')
                source_key_columns = [columns['sku'], columns['article']]
            variants = []
            if 'price2' in columns:
                if len({columns['price'], columns['stock'], columns['price2'], columns['stock2']}) != 4:
                    raise ValueError('Для каждой цены и её наличия выберите отдельную колонку')
                variants = [{'name': '1', 'price': columns['price'], 'stock': columns['stock']},
                            {'name': '2', 'price': columns.pop('price2'), 'stock': columns.pop('stock2')}]
            currency = request.POST.get('currency', 'BYN').upper().strip()
            if currency not in ('BYN', 'RUB', 'USD', 'EUR'):
                raise ValueError('Выберите валюту из списка')
            vat_included = request.POST.get('vat_included') == 'on'
            vat_rate = None
            if vat_included:
                try:
                    vat_percent = Decimal(request.POST.get('vat_percent', '').strip().replace(',', '.'))
                    if not vat_percent.is_finite() or not Decimal('0') <= vat_percent <= Decimal('100'):
                        raise ValueError
                    vat_rate = vat_percent / Decimal('100')
                    if vat_rate.as_tuple().exponent < -4:
                        raise ValueError
                except (InvalidOperation, ValueError):
                    raise ValueError('Укажите ставку НДС от 0 до 100%, не более двух знаков после запятой')
            stock_values = {}
            for name, value in (('stock_available', 'available'), ('stock_unavailable', 0)):
                for item in request.POST.get(name, '').split(','):
                    key = item.strip().casefold()
                    if not key:
                        continue
                    if len(key) > 100 or key in stock_values and stock_values[key] != value:
                        raise ValueError('Проверьте значения наличия: они не должны повторяться в обоих списках')
                    stock_values[key] = value
            if len(stock_values) > 100:
                raise ValueError('Слишком много значений наличия')
            keywords = {}
            for value in request.POST.get('manufacturer_keywords', '').splitlines():
                value = value.strip()
                if not value:
                    continue
                if len(value) > 200:
                    raise ValueError('Название производителя не должно превышать 200 символов')
                keywords.setdefault(value.casefold(), value)
            if len(keywords) > 100:
                raise ValueError('Можно указать не более 100 производителей')
            header_numbers = {header_row, stock_header_row, price_header_row}
            headers = {number: row for number, row in islice(reader(content, cfg), max(header_numbers))
                       if number in header_numbers}
            indexes = set(columns.values()) | {variant[key] for variant in variants for key in ('price', 'stock')}
            stock_indexes = {columns['stock']} | {variant['stock'] for variant in variants}
            if 'stock_extra' in columns:
                stock_indexes.add(columns['stock_extra'])
            price_indexes = {columns['price']} | {variant['price'] for variant in variants}
            expected = {}
            for index in indexes:
                row_number = stock_header_row if index in stock_indexes else price_header_row if index in price_indexes else header_row
                row = headers.get(row_number, [])
                if index < len(row) and isinstance(row[index], str) and row[index].strip():
                    expected[f'{row_number}:{index}'] = row[index].strip()
            with transaction.atomic():
                version = (SourceTemplate.objects.filter(source=source, name='Мастер настройки')
                           .order_by('-version').values_list('version', flat=True).first() or 0) + 1
                template = SourceTemplate.objects.create(source=source, name='Мастер настройки', version=version,
                    file_type=file_type, sheet=sheet, first_row=first_row, header_row=header_row, columns=columns, price_variants=variants,
                    source_key_columns=source_key_columns,
                    expected_headers=expected, encoding=cfg.encoding, delimiter=cfg.delimiter,
                    currency=currency, stock_values=stock_values,
                    vat_included=vat_included, vat_rate=vat_rate,
                    category_header_rows=request.POST.get('category_header_rows') == 'on',
                    manufacturer_keywords=list(keywords.values()),
                    default_manufacturer=request.POST.get('default_manufacturer', '').strip()[:200])
                run, _ = stage_configured(source, template, content)
                if source.url and not source.url_template_id and run.status == 'review':
                    source.url_template = template
                    source.save(update_fields=['url_template'])
            return redirect('workspace_import_review', run.pk)
        except (ValueError, TypeError, OSError) as exc:
            error = str(exc) or 'Не удалось прочитать файл'
            if is_preview:
                return JsonResponse({'error': error}, status=400)
    known_manufacturers = []
    if request.user.has_perm('inventory.view_product'):
        from .models import Product
        known_manufacturers = list(Product.objects.exclude(manufacturer='').order_by('manufacturer')
                                   .values_list('manufacturer', flat=True).distinct()[:100])
    return render(request, 'inventory/source_setup.html', {'source': source, 'labels': labels, 'error': error,
                  'known_manufacturers': '\n'.join(known_manufacturers)})


@never_cache
@xframe_options_sameorigin
def workspace_import_apply(request, run_id):
    from django.contrib import messages
    from django.db import transaction
    from .import_service import apply_snapshot, reviewed_rows, template_configuration
    from .models import ImportRun, Source, SourceTemplate
    if not (request.user.has_perm('inventory.view_importrun') and request.user.has_perm('inventory.change_offer')):
        raise PermissionDenied
    run = get_object_or_404(ImportRun.objects.select_related('source'), pk=run_id)
    rows, unresolved, excluded = reviewed_rows(run)
    error = ''
    if request.method == 'POST':
        try:
            activate = request.POST.get('activate_template') == 'on'
            if activate and not request.user.has_perm('inventory.change_sourcetemplate'):
                raise PermissionDenied
            with transaction.atomic():
                Source.objects.select_for_update().get(pk=run.source_id)
                locked = ImportRun.objects.select_for_update().get(pk=run.pk)
                template = None
                if activate:
                    if not locked.template_id or locked.errors or not locked.auto_safe_structure:
                        raise ValueError('Для автоматической обработки нужен шаблон без ошибок с проверенными заголовками.')
                    template = SourceTemplate.objects.select_for_update().get(pk=locked.template_id)
                    _, fingerprint = template_configuration(template)
                    if fingerprint != locked.template_fingerprint:
                        raise ValueError('Шаблон изменился: повторите проверку файла.')
                apply_snapshot(locked.pk, actor=request.user, allow_excluded=True)
                if template:
                    template.activated_fingerprint = fingerprint
                    template.save(update_fields=['activated_fingerprint'])
        except ValueError as exc:
            error = str(exc)
        else:
            messages.success(request, f'Прайс «{run.source.name}» применён.')
            return redirect('staff_workspace')
    return render(request, 'inventory/import_apply.html', {'run': run, 'row_count': len(rows),
                  'error_count': len(unresolved), 'excluded_count': len(excluded), 'error': error,
                  'can_activate': bool(run.template_id and not run.errors and run.auto_safe_structure and
                                       request.user.has_perm('inventory.change_sourcetemplate'))})


class RegistrationForm(UserCreationForm):
    organisation_name = forms.CharField(label='Организация', max_length=200)
    email = forms.EmailField(label='Электронная почта')

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ('username', 'email', 'organisation_name')


@never_cache
@require_http_methods(['GET', 'POST'])
def register(request):
    form = RegistrationForm(request.POST or None)
    done = False
    if request.method == 'POST' and form.is_valid():
        from django.db import transaction
        with transaction.atomic():
            user = form.save(commit=False)
            user.email = form.cleaned_data['email']
            user.is_active = False
            user.save()
            RegistrationRequest.objects.create(user=user, organisation_name=form.cleaned_data['organisation_name'])
        done = True
    return render(request, 'inventory/register.html', {'form': form, 'done': done})


def buyer_org(request, org_id):
    return get_object_or_404(Organisation, pk=org_id, active=True, users=request.user)


def latest_publication(org):
    return org.profile.publications.filter(status='published').order_by('-published_at', '-id').first()


@never_cache
@login_required
def buyer_index(request):
    organisations = request.user.buyer_organisations.filter(active=True)
    return render(request, 'inventory/index.html', {'organisations': organisations})


@never_cache
@login_required
def catalog(request, org_id):
    org = buyer_org(request, org_id)
    publication = latest_publication(org)
    query = request.GET.get('q', '').strip()
    lines = safe_publication_lines(publication) if publication else []
    if query and publication:
        from django.db.models import Q
        lines = lines.filter(Q(name__icontains=query) | Q(sku__icontains=query))
    from django.core.paginator import Paginator
    page = Paginator(lines.order_by('sku', 'pk') if publication else [], 100).get_page(request.GET.get('page'))
    return render(request, 'inventory/catalog.html', {'org': org, 'publication': publication,
                  'lines': page, 'page': page, 'query': query})


@never_cache
@login_required
def download(request, org_id):
    org = buyer_org(request, org_id)
    return download_for_org(org)


def download_for_org(org):
    publication = latest_publication(org)
    if not publication:
        raise Http404
    from django.utils import timezone
    from datetime import timedelta
    if publication.published_at < timezone.now() - timedelta(hours=org.profile.maximum_age_hours):
        return HttpResponse('Прайс устарел. Обратитесь к менеджеру.', status=409)
    try:
        content = publication_xlsx(publication)
    except ValueError:
        return HttpResponse('Прайс временно недоступен. Обратитесь к менеджеру.', status=409)
    response = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="price.xlsx"'
    response['X-Robots-Tag'] = 'noindex, nofollow'
    return response


@never_cache
def token_download(request, token):
    org = resolve_token(token)
    if not org:
        raise Http404
    response = download_for_org(org)
    if response.status_code == 200:
        AuditEvent.objects.create(event='link.downloaded', reference=str(org.pk))
    return response


def checked_cart_quantity(raw, line):
    try:
        amount = Decimal(raw.strip().replace(',', '.') if isinstance(raw, str) else raw)
        if (not amount.is_finite() or amount <= 0 or amount > Decimal('999999999999999.999') or
                (line.quantity is not None and amount > line.quantity) or
                (line.quantity is None and not line.allow_unquantified_order) or
                amount.as_tuple().exponent < -3 or line.pack_size <= 0 or amount % line.pack_size):
            raise ValueError
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError('Некорректное количество')
    return amount


@never_cache
@login_required
@require_POST
def add_to_cart(request, org_id, line_id):
    org = buyer_org(request, org_id)
    publication = latest_publication(org)
    if not publication:
        raise Http404
    line = get_object_or_404(safe_publication_lines(publication), pk=line_id)
    try:
        amount = checked_cart_quantity(request.POST.get('quantity', ''), line)
    except ValueError:
        return HttpResponse('Некорректное количество', status=400)
    cart = request.session.get('cart', {})
    key = str(org.pk)
    if cart.get(key, {}).get('publication') != publication.pk:
        if cart.get(key, {}).get('items'):
            from django.contrib import messages
            messages.warning(request, 'Прайс изменился. Проверьте корзину и примите новые условия перед добавлением товара.')
            return redirect('buyer_cart', org_id=org.pk)
        cart[key] = {'publication': publication.pk, 'items': {}, 'key': uuid.uuid4().hex}
    if cart[key]['items'].get(str(line.pk)) != str(amount):
        cart[key]['key'] = uuid.uuid4().hex
    cart[key]['items'][str(line.pk)] = str(amount)
    request.session['cart'] = cart
    return redirect('buyer_cart', org_id=org.pk)


@never_cache
@login_required
@require_http_methods(['GET', 'POST'])
def cart_view(request, org_id):
    org = buyer_org(request, org_id)
    submitted_key = request.POST.get('idempotency_key', '') if request.method == 'POST' else ''
    if submitted_key:
        if len(submitted_key) > 64:
            return HttpResponse('Некорректный ключ заказа', status=400)
        previous = CustomerOrder.objects.filter(organisation=org, idempotency_key=submitted_key).first()
        if previous:
            return redirect('buyer_order', org_id=org.pk, order_id=previous.pk)
    cart = request.session.get('cart', {}).get(str(org.pk))
    if not cart:
        return render(request, 'inventory/cart.html', {'org': org, 'items': []})
    publication = org.profile.publications.filter(pk=cart['publication']).first()
    if not publication:
        raise Http404
    items = [(line, cart['items'][str(line.pk)]) for line in safe_publication_lines(publication).filter(pk__in=cart['items'])]
    error = None
    if request.method == 'POST':
        if 'remove' in request.POST:
            if cart['items'].pop(request.POST['remove'], None) is not None:
                cart['key'] = uuid.uuid4().hex
            all_carts = request.session.get('cart', {})
            all_carts[str(org.pk)] = cart
            request.session['cart'] = all_carts
            return redirect('buyer_cart', org_id=org.pk)
        if 'update_quantity' in request.POST:
            old_line = next((line for line, _ in items if str(line.pk) == request.POST['update_quantity']), None)
            latest = latest_publication(org)
            current_line = (latest.lines.filter(product_id=old_line.product_id).first()
                            if latest and old_line else None)
            try:
                if current_line is None:
                    raise ValueError('Товар больше недоступен')
                quantity = checked_cart_quantity(request.POST.get('quantity', ''), current_line)
                if cart['items'][str(old_line.pk)] != str(quantity):
                    cart['key'] = uuid.uuid4().hex
                cart['items'][str(old_line.pk)] = str(quantity)
                all_carts = request.session.get('cart', {})
                all_carts[str(org.pk)] = cart
                request.session['cart'] = all_carts
                return redirect('buyer_cart', org_id=org.pk)
            except ValueError as exc:
                error = str(exc)
        elif 'accept_changes' in request.POST:
            latest = latest_publication(org)
            replacements = {line.product_id: line for line in latest.lines.filter(product_id__in=[item[0].product_id for item in items])} if latest else {}
            if len(items) != len(cart['items']) or any(line.product_id not in replacements or
                    ((replacements[line.product_id].quantity is not None and Decimal(quantity) > replacements[line.product_id].quantity) or
                     (replacements[line.product_id].quantity is None and not replacements[line.product_id].allow_unquantified_order) or
                     replacements[line.product_id].pack_size <= 0 or
                     Decimal(quantity) % replacements[line.product_id].pack_size) for line, quantity in items):
                error = 'Некоторые товары недоступны, их количество уменьшилось или изменилась кратность; измените количество либо удалите недоступные товары'
            else:
                cart = {'publication': latest.pk, 'key': uuid.uuid4().hex,
                        'items': {str(replacements[line.product_id].pk): quantity for line, quantity in items}}
                all_carts = request.session.get('cart', {})
                all_carts[str(org.pk)] = cart
                request.session['cart'] = all_carts
                return redirect('buyer_cart', org_id=org.pk)
        else:
            if submitted_key and submitted_key != cart['key']:
                return HttpResponse('Корзина изменилась. Обновите страницу.', status=409)
            try:
                order = place_order(org, publication.pk, cart['key'], request.POST.get('address', ''),
                        request.POST.get('contact', ''), request.POST.get('comment', ''),
                        {int(k): Decimal(v) for k, v in cart['items'].items()}, actor=request.user)
                all_carts = request.session.get('cart', {})
                all_carts.pop(str(org.pk), None)
                request.session['cart'] = all_carts
                return redirect('buyer_order', org_id=org.pk, order_id=order.pk)
            except ValueError as exc:
                error = str(exc)
    latest = latest_publication(org)
    changed = latest is not None and latest.pk != publication.pk
    replacements = {line.product_id: line for line in latest.lines.filter(product_id__in=[item[0].product_id for item in items])} if changed else {}
    changes = [(line, quantity, replacements.get(line.product_id)) for line, quantity in items] if changed else []
    return render(request, 'inventory/cart.html', {'org': org, 'items': items, 'error': error,
                  'cart_key': cart['key'],
                  'address': request.POST.get('address', ''), 'contact': request.POST.get('contact', ''),
                  'comment': request.POST.get('comment', ''),
                  'changed': changed, 'changes': changes})


@never_cache
@login_required
def order_view(request, org_id, order_id):
    org = buyer_org(request, org_id)
    order = get_object_or_404(CustomerOrder, pk=order_id, organisation=org)
    return render(request, 'inventory/order.html', {'org': org, 'order': order})


@never_cache
@login_required
def order_list(request, org_id):
    org = buyer_org(request, org_id)
    return render(request, 'inventory/order_list.html', {'org': org,
                  'orders': CustomerOrder.objects.filter(organisation=org).order_by('-id')[:200]})


@never_cache
def staff_status(request):
    from datetime import timedelta
    from django.contrib import admin
    from django.db.models import Count, Max, Min, Q
    from django.utils import timezone
    from .models import Delivery, MailJob, MaintenanceJob, PriceProfile, PublicationJob, Source, SourceJob
    user, now = request.user, timezone.now()
    sources = []
    if user.has_perm('inventory.view_source'):
        for source in Source.objects.annotate(
                oldest=Min('offers__updated_at', filter=Q(offers__available=True)),
                newest=Max('offers__updated_at', filter=Q(offers__available=True))).order_by('name'):
            threshold = now - timedelta(hours=source.max_age_hours)
            if not source.active:
                state = 'Отключён'
            elif source.oldest is None:
                state = 'Нет активных предложений'
            elif max(source.newest, source.last_successful_url_check or source.newest) < threshold:
                state = 'Просрочен'
            elif max(source.oldest, source.last_successful_url_check or source.oldest) < threshold:
                state = 'Часть предложений просрочена'
            else:
                state = 'Актуален'
            sources.append((source, state))
    jobs, job_errors = [], []
    for model, label in ((SourceJob, 'Загрузка по URL'), (MailJob, 'Почта'),
                         (PublicationJob, 'Публикации'), (MaintenanceJob, 'Обслуживание'), (Delivery, 'Рассылка')):
        if user.has_perm(f'inventory.view_{model._meta.model_name}'):
            counts = {row['status']: row['count'] for row in model.objects.values('status').annotate(count=Count('id'))}
            jobs.append((label, counts.get('pending', 0), counts.get('running', 0) + counts.get('sending', 0),
                         counts.get('failed', 0), counts.get('review', 0)))
            if model in (SourceJob, MailJob, PublicationJob):
                field = {SourceJob: 'source', MailJob: 'mailbox', PublicationJob: 'profile'}[model]
                for job in model.objects.select_related(field).filter(status__in=['failed', 'review']).order_by('-updated_at', '-pk')[:20]:
                    job_errors.append((label, str(getattr(job, field)), job.error, job.updated_at,
                        reverse(f'admin:inventory_{model._meta.model_name}_change', args=[job.pk])))
    job_errors.sort(key=lambda item: item[3], reverse=True)
    job_errors = job_errors[:20]
    publications = []
    if user.has_perm('inventory.view_publication'):
        for profile in PriceProfile.objects.order_by('name'):
            publications.append((profile, profile.publications.filter(status='published').order_by('-published_at', '-id').first()))
    errors = (Delivery.objects.select_related('recipient__organisation').filter(status__in=['failed', 'review'])
              .order_by('-updated_at', '-id')[:20] if user.has_perm('inventory.view_delivery') else [])
    return render(request, 'admin/inventory/status.html', {**admin.site.each_context(request),
                  'title': 'Состояние портала', 'sources': sources, 'jobs': jobs,
                  'publications': publications, 'delivery_errors': errors, 'job_errors': job_errors})


@never_cache
@require_http_methods(['GET', 'POST'])
def staff_backups(request):
    import os
    from io import StringIO
    from pathlib import Path
    from django.contrib import admin, messages
    from django.core.management import call_command
    if not request.user.is_superuser:
        raise PermissionDenied
    data = Path(os.environ.get('B2B_DATA_DIR', '/data'))
    if request.method == 'POST':
        try:
            call_command('backup_portal', stdout=StringIO())
            messages.success(request, 'Резервная копия создана')
        except Exception:
            messages.error(request, 'Не удалось создать резервную копию')
        return redirect('staff_backups')
    files = sorted((data / 'backups').glob('b2b-*.zip'), reverse=True) if (data / 'backups').is_dir() else []
    return render(request, 'admin/inventory/backups.html', {**admin.site.each_context(request),
                  'title': 'Резервные копии', 'files': [file.name for file in files],
                  'allow_backup_upload': request.META.get('b2b.trusted_ingress') is True})


@never_cache
@require_POST
def staff_backup_upload(request):
    import os
    from django.contrib import messages
    from .backup_upload import stage_database_archive
    if not request.user.is_superuser or request.META.get('b2b.trusted_ingress') is not True:
        raise PermissionDenied
    upload = request.FILES.get('backup')
    if upload is None:
        messages.error(request, 'Выберите ZIP с базой портала.')
        return redirect('staff_backups')
    try:
        name = stage_database_archive(upload, os.environ.get('B2B_DATA_DIR', '/data'))
    except ValueError as exc:
        messages.error(request, str(exc))
    except OSError:
        messages.error(request, 'Не удалось сохранить или проверить архив.')
    else:
        AuditEvent.objects.create(actor=request.user, event='backup.database_staged', reference=name)
        messages.success(request, 'База проверена и подготовлена. Действующая база не изменена; восстановление запускается отдельно.')
    return redirect('staff_backups')


@never_cache
def staff_backup_download(request, filename):
    import os
    import re
    from pathlib import Path
    if not request.user.is_superuser:
        raise PermissionDenied
    if not re.fullmatch(r'b2b-\d{8}T\d{12}Z\.zip', filename):
        raise Http404
    path = Path(os.environ.get('B2B_DATA_DIR', '/data')) / 'backups' / filename
    if not path.is_file():
        raise Http404
    return FileResponse(path.open('rb'), as_attachment=True, filename=filename, content_type='application/zip')
