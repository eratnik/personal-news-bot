import uuid
from decimal import Decimal, InvalidOperation
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST
from export import PublishedRow, customer_xlsx
from .models import CustomerOrder, Organisation
from .sales import place_order


def buyer_org(request, org_id):
    return get_object_or_404(Organisation, pk=org_id, active=True, users=request.user)


def latest_publication(org):
    return org.profile.publications.order_by('-id').first()


@never_cache
@login_required
def catalog(request, org_id):
    org = buyer_org(request, org_id)
    publication = latest_publication(org)
    query = request.GET.get('q', '').strip()
    lines = publication.lines.all() if publication else []
    if query and publication:
        from django.db.models import Q
        lines = lines.filter(Q(name__icontains=query) | Q(sku__icontains=query))
    return render(request, 'inventory/catalog.html', {'org': org, 'publication': publication,
                  'lines': lines[:200], 'query': query})


@never_cache
@login_required
def download(request, org_id):
    org = buyer_org(request, org_id)
    publication = latest_publication(org)
    if not publication:
        raise Http404
    from django.utils import timezone
    from datetime import timedelta
    if publication.created_at < timezone.now() - timedelta(hours=org.profile.maximum_age_hours):
        return HttpResponse('Прайс устарел. Обратитесь к менеджеру.', status=409)
    rows = [PublishedRow(x.sku, x.category, x.name, x.price, x.quantity, x.expected_date)
            for x in publication.lines.all().iterator()]
    response = HttpResponse(customer_xlsx(rows), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="price.xlsx"'
    response['X-Robots-Tag'] = 'noindex, nofollow'
    return response


@never_cache
@login_required
@require_POST
def add_to_cart(request, org_id, line_id):
    org = buyer_org(request, org_id)
    publication = latest_publication(org)
    if not publication:
        raise Http404
    line = get_object_or_404(publication.lines, pk=line_id)
    try:
        amount = Decimal(request.POST.get('quantity', ''))
        if not amount.is_finite() or amount <= 0 or amount > line.quantity or amount.as_tuple().exponent < -3:
            raise ValueError
    except (InvalidOperation, ValueError):
        return HttpResponse('Некорректное количество', status=400)
    cart = request.session.get('cart', {})
    key = str(org.pk)
    if cart.get(key, {}).get('publication') != publication.pk:
        cart[key] = {'publication': publication.pk, 'items': {}, 'key': uuid.uuid4().hex}
    cart[key]['items'][str(line.pk)] = str(amount)
    request.session['cart'] = cart
    return redirect('buyer_cart', org_id=org.pk)


@never_cache
@login_required
@require_http_methods(['GET', 'POST'])
def cart_view(request, org_id):
    org = buyer_org(request, org_id)
    cart = request.session.get('cart', {}).get(str(org.pk))
    if not cart:
        return render(request, 'inventory/cart.html', {'org': org, 'items': []})
    publication = org.profile.publications.filter(pk=cart['publication']).first()
    if not publication:
        raise Http404
    items = [(line, cart['items'][str(line.pk)]) for line in publication.lines.filter(pk__in=cart['items'])]
    error = None
    if request.method == 'POST':
        try:
            order = place_order(org, publication.pk, cart['key'], request.POST.get('address', ''),
                    request.POST.get('contact', ''), request.POST.get('comment', ''),
                    {int(k): Decimal(v) for k, v in cart['items'].items()})
            all_carts = request.session.get('cart', {})
            all_carts.pop(str(org.pk), None)
            request.session['cart'] = all_carts
            return redirect('buyer_order', org_id=org.pk, order_id=order.pk)
        except ValueError as exc:
            error = str(exc)
    return render(request, 'inventory/cart.html', {'org': org, 'items': items, 'error': error})


@never_cache
@login_required
def order_view(request, org_id, order_id):
    org = buyer_org(request, org_id)
    order = get_object_or_404(CustomerOrder, pk=order_id, organisation=org)
    return render(request, 'inventory/order.html', {'org': org, 'order': order})
