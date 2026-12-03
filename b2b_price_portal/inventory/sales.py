"""Transactional draft sales primitives; not a complete pricing or order workflow."""
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING
from django.db import transaction
from django.utils import timezone
from .models import CustomerOrder, CustomerOrderLine, Offer, PriceProfile, Publication, PublicationLine


def offer_is_fresh(offer, now):
    return offer.available and offer.source.active and offer.updated_at >= now - timedelta(hours=offer.source.max_age_hours)


@transaction.atomic
def publish_profile(profile_id):
    profile = PriceProfile.objects.select_for_update().get(pk=profile_id)
    if profile.markup < 0:
        raise ValueError('Отрицательная наценка не поддерживается')
    now = timezone.now()
    offers = Offer.objects.select_related('source', 'product', 'product__category').filter(available=True, source__active=True)
    chosen = {}
    for offer in offers.iterator():
        if (not offer_is_fresh(offer, now) or offer.currency != 'BYN' or offer.vat_included or
                offer.quantity is None or offer.quantity <= 0 or offer.price < 0):
            continue
        key = (offer.price, offer.source_id, offer.id)
        if offer.product_id not in chosen or key < chosen[offer.product_id][0]:
            chosen[offer.product_id] = (key, offer)
    if not chosen:
        raise ValueError('Нет допустимых предложений для публикации')
    publication = Publication.objects.create(profile=profile)
    lines = []
    for _, offer in chosen.values():
        price = (offer.price * (Decimal('1') + profile.markup)).quantize(Decimal('.01'), rounding=ROUND_CEILING)
        lines.append(PublicationLine(publication=publication, product=offer.product, offer=offer,
                     offer_updated_at=offer.updated_at, sku=offer.product.code, name=offer.product.name,
                     category=offer.product.category.name if offer.product.category else '', price=price,
                     quantity=offer.quantity, expected_date=offer.expected_date))
    PublicationLine.objects.bulk_create(lines, batch_size=500)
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
