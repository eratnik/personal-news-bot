"""Staff queue for explicit review of import errors and product links."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods
from django.views.decorators.clickjacking import xframe_options_sameorigin

from .models import AuditEvent, ImportRowExclusion, ImportRun, Offer, Source, SourceMatch


def require_view(user):
    if not user.has_perm('inventory.view_importrun'):
        raise PermissionDenied


@require_http_methods(['GET'])
@xframe_options_sameorigin
def queue(request):
    require_view(request.user)
    query = request.GET.get('q', '').strip()[:200]
    state = request.GET.get('state', 'pending')
    if state not in ('pending', 'error', 'review', 'applied'):
        state = 'pending'
    runs = ImportRun.objects.select_related('source').defer('original', 'rows', 'template_config').order_by('-created_at', '-pk')
    runs = runs.filter(status__in=['error', 'review']) if state == 'pending' else runs.filter(status=state)
    if query:
        runs = runs.filter(Q(source__name__icontains=query) | Q(source__supplier__icontains=query))
    page = Paginator(runs.prefetch_related('row_exclusions'), 25).get_page(request.GET.get('page'))
    for run in page:
        excluded = {item.row_number for item in run.row_exclusions.all()}
        run.remaining_errors = sum(error.get('row') not in excluded for error in run.errors)
    return render(request, 'inventory/review_queue.html', {'page': page, 'query': query, 'state': state})


@require_http_methods(['GET', 'POST'])
@xframe_options_sameorigin
def detail(request, run_id):
    require_view(request.user)
    run = get_object_or_404(ImportRun.objects.select_related('source').defer('original', 'rows'), pk=run_id)
    can_resolve = all(request.user.has_perm('inventory.' + permission) for permission in ('change_offer', 'change_source'))
    error_message = ''
    if request.method == 'POST':
        if not can_resolve:
            raise PermissionDenied
        action, reason = request.POST.get('action'), request.POST.get('reason', '').strip()
        number = request.POST.get('row', '')
        if action not in ('exclude', 'restore') or not number.isascii() or not number.isdigit() or len(number) > 10:
            error_message = 'Выберите строку ошибки и действие.'
        elif not reason or len(reason) > 500 or request.POST.get('confirm') != 'on':
            error_message = 'Укажите причину (до 500 символов) и подтвердите решение.'
        else:
            with transaction.atomic():
                # Same lock order as application of the import.
                Source.objects.select_for_update().get(pk=run.source_id)
                run = ImportRun.objects.select_for_update().get(pk=run.pk)
                row_number = int(number)
                if run.status not in ('error', 'review'):
                    error_message = 'Применённую загрузку изменять нельзя.'
                elif not any(item.get('row') == row_number for item in run.errors):
                    error_message = 'Строка не является ошибкой этой загрузки.'
                else:
                    changed = False
                    if action == 'exclude':
                        _, changed = ImportRowExclusion.objects.get_or_create(run=run, row_number=row_number,
                            defaults={'reason': reason, 'actor': request.user})
                    else:
                        changed = bool(ImportRowExclusion.objects.filter(run=run, row_number=row_number).delete()[0])
                    if changed:
                        AuditEvent.objects.create(actor=request.user, event='import.row_excluded' if action == 'exclude' else 'import.row_restored',
                            reference=str(run.pk), details={'row': row_number, 'reason': reason})
                    messages.success(request, 'Решение сохранено.' if changed else 'Это решение уже учтено.')
                    return redirect('workspace_import_review', run_id=run.pk)
    exclusions = {item.row_number: item for item in run.row_exclusions.select_related('actor')}
    errors = [{**item, 'exclusion': exclusions.get(item.get('row'))} for item in run.errors]
    page = Paginator(errors, 50).get_page(request.GET.get('page'))
    batches = list(AuditEvent.objects.filter(event='match.batch_confirmed', reference=str(run.pk)).select_related('actor').order_by('-created_at', '-pk')[:20])
    reverted = {item.details.get('batch_event_id') for item in
        AuditEvent.objects.filter(event='match.batch_reverted', reference=str(run.pk))}
    for batch in batches:
        batch.reverted = batch.pk in reverted
        batch.match_count = len(batch.details.get('matches', []))
    return render(request, 'inventory/review_detail.html', {'run': run, 'page': page,
        'remaining_errors': sum(not item['exclusion'] for item in errors), 'can_resolve': can_resolve,
        'can_match': request.user.has_perm('inventory.view_product') and request.user.has_perm('inventory.add_sourcematch'),
        'batches': batches, 'error': error_message})


@require_http_methods(['POST'])
@transaction.atomic
def undo_batch(request, run_id, event_id):
    require_view(request.user)
    if not request.user.has_perm('inventory.delete_sourcematch'):
        raise PermissionDenied
    run = get_object_or_404(ImportRun, pk=run_id)
    Source.objects.select_for_update().get(pk=run.source_id)
    run = ImportRun.objects.select_for_update().get(pk=run_id)
    batch = get_object_or_404(AuditEvent, pk=event_id, reference=str(run.pk), event='match.batch_confirmed')
    reason = request.POST.get('reason', '').strip()
    error = ''
    if not reason or len(reason) > 500 or request.POST.get('confirm') != 'on':
        error = 'Для отмены группы укажите причину и подтвердите решение.'
    elif run.status not in ('review', 'error'):
        error = 'Связи применённой загрузки нельзя отменить группой.'
    elif AuditEvent.objects.filter(event='match.batch_reverted', reference=str(run.pk), details__batch_event_id=batch.pk).exists():
        messages.info(request, 'Эта группа уже отменена.')
        return redirect('workspace_import_review', run_id=run.pk)
    else:
        expected = batch.details.get('matches', [])
        records = list(SourceMatch.objects.select_for_update().filter(pk__in=[item['id'] for item in expected]))
        actual = {(item.pk, item.source_code, item.product_id) for item in records if item.source_id == run.source_id
                  and not (item.review_reason or item.reviewed_source_gtin or item.reviewed_product_gtin)}
        wanted = {(item['id'], item['source_code'], item['product_id']) for item in expected}
        if not wanted or actual != wanted:
            error = 'Связи группы уже изменились; требуется индивидуальный разбор.'
        elif Offer.objects.filter(source_id=run.source_id, source_code__in=[item.source_code for item in records]).exists():
            error = 'Связи уже использованы в предложениях; требуется индивидуальный разбор.'
        else:
            SourceMatch.objects.filter(pk__in=[item.pk for item in records]).delete()
            AuditEvent.objects.create(actor=request.user, event='match.batch_reverted', reference=str(run.pk),
                details={'batch_event_id': batch.pk, 'reason': reason, 'count': len(records)})
            messages.success(request, 'Связи группы отменены. Карточки товаров сохранены.')
    if error:
        messages.error(request, error)
    return redirect('workspace_import_review', run_id=run.pk)
