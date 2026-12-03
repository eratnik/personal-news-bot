"""Transactional draft sales primitives; not a complete pricing or order workflow."""
from datetime import timedelta
from decimal import Decimal
from django.db import transaction
from django.utils import timezone
from pricing import Offer as PricingOffer, Rule, calculate_price, select_offer
from .models import (CustomerOrder, CustomerOrderLine, ExchangeRate, Offer, PriceProfile,
                     Publication, PublicationDiagnostic, PublicationLine)


def offer_is_fresh(offer, now):
    checked = offer.source.last_successful_url_check
    freshness = max(offer.updated_at, checked) if checked else offer.updated_at
    return offer.available and offer.source.active and freshness >= now - timedelta(hours=offer.source.max_age_hours)


@transaction.atomic
def publish_profile(profile_id):
    profile = PriceProfile.objects.select_for_update().get(pk=profile_id)
    now = timezone.now()
    offers = Offer.objects.select_related('source', 'product', 'product__category').filter(available=True, source__active=True)
    rates = {'BYN': Decimal('1')}
    for rate in ExchangeRate.objects.filter(date__lte=timezone.localdate(now)).order_by('currency', '-date', '-id'):
        rates.setdefault(rate.currency.upper(), rate.rate)
    grouped = {}
    for offer in offers.iterator():
        grouped.setdefault(offer.product_id, []).append(offer)
    rules = []
    for item in profile.rules.all():
        if (item.active_from and item.active_from > now) or (item.active_until and item.active_until <= now):
            continue
        filters = tuple((name, str(value)) for name, value in (
            ('source', item.source_id), ('product', item.product_id), ('category', item.category_id),
            ('manufacturer', item.manufacturer or None)) if value is not None)
        rules.append(Rule(item.pk, item.priority, filters, item.lower, item.upper,
                          item.percent, item.addend, item.fixed))
    rules.append(Rule(0, -2147483648, percent=profile.markup))
    overrides = dict(profile.overrides.values_list('product_id', 'price'))
    publication = Publication.objects.create(profile=profile)
    lines, diagnostics = [], []
    for product_id, group in grouped.items():
        candidates = [PricingOffer(id=o.id, supplier_id=o.source_id, priority=o.source.priority,
                       price=o.price, quantity=o.quantity, rate_to_byn=rates.get(o.currency.upper()),
                       vat_included=o.vat_included, vat_rate=o.vat_rate,
                       units_per_price=o.units_per_price, fresh=offer_is_fresh(o, now)) for o in group]
        selected, base, exclusions = select_offer(candidates, profile.strict_priority)
        for offer_id, reason in exclusions.items():
            diagnostics.append(PublicationDiagnostic(publication=publication, product_id=product_id,
                                                      offer_id=offer_id, reason=reason))
        if selected is None:
            continue
        offer = next(o for o in group if o.id == selected.id)
        context = {'source': str(offer.source_id), 'product': str(product_id),
                   'category': str(offer.product.category_id), 'manufacturer': offer.product.manufacturer}
        applicable = rules
        if product_id in overrides:
            applicable = [Rule(-1, 2147483647, fixed=overrides[product_id])]
        price, applied = calculate_price(base, applicable, context, min_margin=profile.minimum_margin,
                                          sale_vat=profile.sale_vat, step=profile.rounding_step)
        lines.append(PublicationLine(publication=publication, product=offer.product, offer=offer,
                     offer_updated_at=offer.updated_at, sku=offer.product.code, name=offer.product.name,
                     purchase_base=base, exchange_rate=selected.rate_to_byn,
                     pricing_rule_id=applied.id if applied.id > 0 else None,
                     category=offer.product.category.name if offer.product.category else '', price=price,
                     quantity=offer.quantity, expected_date=offer.expected_date))
    if not lines:
        raise ValueError('Нет допустимых предложений для публикации')
    PublicationLine.objects.bulk_create(lines, batch_size=500)
    PublicationDiagnostic.objects.bulk_create(diagnostics, batch_size=500)
    return publication


@transaction.atomic
def place_order(organisation, publication_id, idempotency_key, address, contact, comment, quantities):
    """Place an order from current immutable snapshot; quantities map line IDs to Decimal."""
    if not idempotency_key or len(idempotency_key) > 64:
        raise ValueError('Требуется ключ заказа')
    previous = CustomerOrder.objects.filter(organisation=organisation, idempotency_key=idempotency_key).first()
    if previous:
        return previous
    if not organisation.active or not address.strip() or not contact.strip() or not quantities:
        raise ValueError('Укажите адрес, контакт и товары')
    profile = PriceProfile.objects.select_for_update().get(pk=organisation.profile_id)
    latest = profile.publications.order_by('-id').first()
    now = timezone.now()
    if not latest or latest.pk != publication_id:
        raise ValueError('Прайс изменился: требуется повторное подтверждение')
    if latest.created_at < now - timedelta(hours=profile.maximum_age_hours):
        raise ValueError('Прайс устарел')
    lines = list(latest.lines.select_related('offer', 'offer__source').filter(pk__in=quantities))
    if len(lines) != len(quantities):
        raise ValueError('Товар отсутствует в публикации')
    total = Decimal('0')
    for line in lines:
        amount = quantities[line.pk]
        if (not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0 or
                amount > line.quantity or amount.as_tuple().exponent < -3):
            raise ValueError('Некорректное количество')
        if (not offer_is_fresh(line.offer, now) or line.offer.updated_at != line.offer_updated_at or
                line.offer.quantity is None or amount > line.offer.quantity):
            raise ValueError('Наличие или условия изменились: требуется новый прайс')
        total += line.price * amount
    total = total.quantize(Decimal('.01'))
    order = CustomerOrder.objects.create(organisation=organisation, publication=latest,
             idempotency_key=idempotency_key, address=address.strip(), contact=contact.strip(), comment=comment, total=total)
    CustomerOrderLine.objects.bulk_create([CustomerOrderLine(order=order, source_line=line, sku=line.sku,
             name=line.name, price=line.price, quantity=quantities[line.pk]) for line in lines])
    return order
