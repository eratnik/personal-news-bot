"""Staff queue for explicit review of import errors and product links."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods
from django.views.decorators.clickjacking import xframe_options_sameorigin

from .models import AuditEvent, ImportRowExclusion, ImportRun, Source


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
    return render(request, 'inventory/review_detail.html', {'run': run, 'page': page,
        'remaining_errors': sum(not item['exclusion'] for item in errors), 'can_resolve': can_resolve,
        'can_match': request.user.has_perm('inventory.view_product') and request.user.has_perm('inventory.add_sourcematch'),
        'error': error_message})
