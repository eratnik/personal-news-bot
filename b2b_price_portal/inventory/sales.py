"""Transactional draft sales primitives; not a complete pricing or order workflow."""
from datetime import timedelta
from decimal import Decimal
from django.db import IntegrityError, OperationalError, transaction
import time
from django.utils import timezone
from pricing import Offer as PricingOffer, Rule, calculate_price, select_offer
from .models import (AuditEvent, CustomerOrder, CustomerOrderLine, ExchangeRate, Offer, PriceProfile,
                     Publication, PublicationDependency, PublicationDiagnostic, PublicationLine)


def offer_is_fresh(offer, now):
    if not offer.available or not offer.source.active:
        return False
    quarantine = getattr(offer, 'quarantine', None)
    if quarantine and quarantine.pending:
        return False
    checked = offer.source.last_successful_url_check
    freshness = max(offer.updated_at, checked) if checked else offer.updated_at
    return offer.available and offer.source.active and freshness >= now - timedelta(hours=offer.source.max_age_hours)


@transaction.atomic
def prepare_profile(profile_id):
    profile = PriceProfile.objects.select_for_update().get(pk=profile_id)
    now = timezone.now()
    offers = Offer.objects.select_related('source', 'product', 'product__category', 'quarantine').all()
    allowed_source_ids = set(profile.allowed_sources.values_list('id', flat=True))
    source_priorities = dict(profile.source_priorities.values_list('source_id', 'priority'))
    allowed_category_ids = set(profile.allowed_categories.values_list('id', flat=True))
    allowed_product_ids = set(profile.allowed_products.values_list('id', flat=True))
    excluded_product_ids = set(profile.excluded_products.values_list('id', flat=True))
    if allowed_source_ids:
        from django.db.models import Q
        pricing_source_ids = set(profile.rules.exclude(sale_source__isnull=True).values_list('sale_source_id', flat=True))
        offers = offers.filter(Q(source_id__in=allowed_source_ids) |
                               Q(source_id__in=pricing_source_ids, source__price_purpose='sale'))
    if allowed_category_ids:
        offers = offers.filter(product__category_id__in=allowed_category_ids)
    if allowed_product_ids:
        offers = offers.filter(product_id__in=allowed_product_ids)
    if excluded_product_ids:
        offers = offers.exclude(product_id__in=excluded_product_ids)
    rates = {'BYN': Decimal('1')}
    rate_dates = {'BYN': None}
    for rate in ExchangeRate.objects.filter(date__lte=timezone.localdate(now)).order_by('currency', '-date', '-id'):
        code = rate.currency.upper()
        if code not in rates:
            rates[code] = rate.rate
            rate_dates[code] = rate.date
    grouped = {}
    for offer in offers.iterator():
        grouped.setdefault(offer.product_id, []).append(offer)
    rules = []
    rule_sources = {}
    for item in profile.rules.all():
        if (item.lower is not None and item.upper is not None and item.lower >= item.upper) or \
           (item.active_from and item.active_until and item.active_from >= item.active_until) or \
           (item.fixed is not None and item.fixed < 0):
            raise ValueError('Некорректные границы или фиксированная цена правила')
        if (item.active_from and item.active_from > now) or (item.active_until and item.active_until <= now):
            continue
        filters = tuple((name, str(value)) for name, value in (
            ('source', item.source_id), ('product', item.product_id), ('category', item.category_id),
            ('manufacturer', item.manufacturer.strip().casefold() or None),
            ('supplier', item.supplier.strip().casefold() or None)) if value is not None)
        rules.append(Rule(item.pk, item.priority, filters, item.lower, item.upper,
                          item.percent, item.addend, item.fixed))
        if item.sale_source_id:
            if item.fixed is not None or item.percent != 0 or item.addend != 0:
                raise ValueError('Правило отпускной цены содержит несовместимые операции')
            rule_sources[item.pk] = (item.sale_source_id, item.sale_variant)
    rules.append(Rule(0, -2147483648, percent=profile.markup))
    overrides = dict(profile.overrides.values_list('product_id', 'price'))
    publication = Publication.objects.create(profile=profile, sale_vat=profile.sale_vat,
                                              minimum_margin=profile.minimum_margin, rounding_step=profile.rounding_step)
    lines, diagnostics, dependency_map = [], [], {}
    for product_id, group in grouped.items():
        eligible = []
        for offer in group:
            if offer.source.price_purpose != 'cost':
                continue
            if not offer.available or not offer.source.active:
                reason = 'Предложение отсутствует в снимке' if not offer.available else 'Источник отключён'
                diagnostics.append(PublicationDiagnostic(publication=publication, product_id=product_id,
                                                          offer_id=offer.pk, reason=reason))
            else:
                eligible.append(offer)
        candidates = [PricingOffer(id=o.id, supplier_id=o.source_id, priority=source_priorities.get(o.source_id, o.source.priority),
                       price=o.price, quantity=(Decimal('1') if o.quantity is None and
                                                (o.stock_status == 'positive' or
                                                 (o.stock_status == 'available' and profile.show_unquantified_available)) else o.quantity),
                       rate_to_byn=rates.get(o.currency.upper()),
                       vat_included=o.vat_included, vat_rate=o.vat_rate,
                       units_per_price=o.units_per_price, fresh=offer_is_fresh(o, now))
                       for o in eligible]
        selected, base, exclusions = select_offer(candidates, profile.strict_priority)
        for offer_id, reason in exclusions.items():
            diagnostics.append(PublicationDiagnostic(publication=publication, product_id=product_id,
                                                      offer_id=offer_id, reason=reason))
        has_cost = selected is not None
        if selected is None and profile.allow_sale_without_cost and profile.minimum_margin is None:
            sale_candidates = [PricingOffer(id=o.id, supplier_id=o.source_id, priority=source_priorities.get(o.source_id, o.source.priority),
                               price=o.price, quantity=(Decimal('1') if o.quantity is None and
                               (o.stock_status == 'positive' or
                                (o.stock_status == 'available' and profile.show_unquantified_available)) else o.quantity),
                               rate_to_byn=rates.get(o.currency.upper()), vat_included=o.vat_included,
                               vat_rate=o.vat_rate, units_per_price=o.units_per_price, fresh=offer_is_fresh(o, now))
                               for o in group if o.source.price_purpose == 'sale' and o.available and o.source.active
                               and (not allowed_source_ids or o.source_id in allowed_source_ids)]
            selected, _, _ = select_offer(sale_candidates, profile.strict_priority)
            if selected is not None:
                base = Decimal('0')
        if selected is None:
            sale_offer = next((o for o in group if o.source.price_purpose == 'sale'), None)
            if sale_offer:
                reason = ('Нет допустимой себестоимости для контроля минимальной маржи'
                          if profile.minimum_margin is not None else
                          'Нет допустимой себестоимости для расчёта цены')
                diagnostics.append(PublicationDiagnostic(publication=publication, product_id=product_id,
                                                          offer_id=sale_offer.pk, reason=reason))
            continue
        offer = next(o for o in group if o.id == selected.id)
        if offer.pack_size <= 0:
            raise ValueError('Некорректная кратность упаковки')
        context = {'source': str(offer.source_id), 'product': str(product_id),
                   'category': str(offer.product.category_id), 'manufacturer': offer.product.manufacturer.strip().casefold(),
                   'supplier': offer.source.supplier.strip().casefold()}
        applicable = []
        line_dependencies = {}
        matches = [rule for rule in rules if rule.matches(base, context) and
                   (has_cost or ((rule.fixed is not None or rule.id in rule_sources) and
                                 rule.lower is None and rule.upper is None))] if product_id not in overrides else []
        if not has_cost and product_id not in overrides and not matches:
            diagnostics.append(PublicationDiagnostic(publication=publication, product_id=product_id,
                               offer_id=offer.pk, reason='Нет себестоимости и фиксированной отпускной цены'))
            continue
        rank = lambda rule: (rule.priority, len(rule.filters) + int(rule.lower is not None or rule.upper is not None))
        if matches:
            highest = max(rank(rule) for rule in matches)
            matches = [rule for rule in matches if rank(rule) == highest]
        for rule in matches:
            if rule.id in rule_sources:
                sale_source, sale_variant = rule_sources[rule.id]
                matching_sales = [o for o in group if o.source_id == sale_source and
                                  o.source.price_purpose == 'sale' and offer_is_fresh(o, now) and
                                  (not sale_variant or o.variant == sale_variant)]
                if len(matching_sales) != 1:
                    raise ValueError('Отпускная цена не найдена или неоднозначна')
                sale = matching_sales[0]
                if (sale.price < 0 or sale.units_per_price <= 0 or
                        rates.get(sale.currency.upper()) is None or rates[sale.currency.upper()] <= 0):
                    raise ValueError('Недоступна отпускная цена из заданного источника')
                if sale.vat_included and (sale.vat_rate is None or sale.vat_rate < 0):
                    raise ValueError('Для отпускной цены не задан НДС')
                net = sale.price * rates[sale.currency.upper()] / sale.units_per_price
                if sale.vat_included:
                    net /= Decimal('1') + sale.vat_rate
                applicable.append(Rule(rule.id, rule.priority, rule.filters, rule.lower, rule.upper, fixed=net))
                line_dependencies[sale.pk] = {'offer_updated_at': sale.updated_at, 'raw_price': sale.price,
                    'currency': sale.currency, 'exchange_rate': rates[sale.currency.upper()],
                    'exchange_rate_date': rate_dates.get(sale.currency.upper()), 'vat_included': sale.vat_included,
                    'vat_rate': sale.vat_rate, 'units_per_price': sale.units_per_price}
            else:
                applicable.append(rule)
        if product_id in overrides:
            applicable = [Rule(-1, 2147483647, fixed=overrides[product_id])]
        price, applied = calculate_price(base, applicable, context, min_margin=profile.minimum_margin, floor=profile.minimum_price,
                                          sale_vat=profile.sale_vat, step=profile.rounding_step)
        lines.append(PublicationLine(publication=publication, product=offer.product, offer=offer,
                     offer_updated_at=offer.updated_at, sku=offer.product.code, name=offer.product.name,
                     purchase_base=base if has_cost else None, exchange_rate=selected.rate_to_byn,
                     exchange_rate_date=rate_dates.get(offer.currency.upper()),
                     rule_snapshot={'id': applied.id, 'priority': applied.priority, 'filters': list(applied.filters),
                                    'lower': str(applied.lower) if applied.lower is not None else None,
                                    'upper': str(applied.upper) if applied.upper is not None else None,
                                    'percent': str(applied.percent), 'addend': str(applied.addend),
                                    'fixed': str(applied.fixed) if applied.fixed is not None else None},
                     pricing_rule_id=applied.id if applied.id > 0 else None,
                     category=offer.product.category.name if offer.product.category else '', price=price,
                     quantity=offer.quantity, on_order=offer.on_order, pack_size=offer.pack_size, expected_date=offer.expected_date,
                     requires_confirmation=offer.quantity is None,
                     allow_unquantified_order=profile.allow_unquantified_order if offer.quantity is None else False))
        dependency_map[product_id] = line_dependencies
        if profile.show_rrp_diagnostics and offer.rrp is not None:
            diagnostics.append(PublicationDiagnostic(publication=publication, product_id=product_id,
                              offer_id=offer.pk, reason=f'РРЦ источника: {offer.rrp} {offer.currency}'))
    PublicationLine.objects.bulk_create(lines, batch_size=500)
    published_line_ids = dict(publication.lines.values_list('product_id', 'id'))
    PublicationDependency.objects.bulk_create([
        PublicationDependency(line_id=published_line_ids[product_id], offer_id=offer_id, **snapshot)
        for product_id, dependencies in dependency_map.items() for offer_id, snapshot in dependencies.items()
    ], batch_size=500)
    PublicationDiagnostic.objects.bulk_create(diagnostics, batch_size=500)
    return publication


@transaction.atomic
def publish_draft(publication_id, actor=None):
    publication = Publication.objects.select_related('profile').get(pk=publication_id)
    PriceProfile.objects.select_for_update().get(pk=publication.profile_id)
    publication = Publication.objects.select_for_update().get(pk=publication_id)
    if publication.status != 'draft':
        raise ValueError('Этот выпуск уже опубликован')
    if not publication.lines.exists():
        raise ValueError('Нет допустимых предложений для публикации; проверьте диагностику черновика')
    now = timezone.now()
    for line in publication.lines.select_related('offer__source', 'offer__quarantine').prefetch_related('dependencies__offer__source', 'dependencies__offer__quarantine').iterator(chunk_size=500):
        if not offer_is_fresh(line.offer, now) or line.offer.updated_at != line.offer_updated_at:
            raise ValueError('Исходные предложения изменились; подготовьте новый черновик')
        if any(not offer_is_fresh(dep.offer, now) or dep.offer.updated_at != dep.offer_updated_at
               for dep in line.dependencies.all()):
            raise ValueError('Источники отпускной цены изменились; подготовьте новый черновик')
    publication.status = 'published'
    publication.published_at = now
    publication.save(update_fields=['status', 'published_at'])
    AuditEvent.objects.create(actor=actor, event='publication.published', reference=str(publication.pk),
                              details={'profile_id': publication.profile_id})
    return publication


def publish_profile(profile_id):
    return publish_draft(prepare_profile(profile_id).pk)


@transaction.atomic
def _place_order(organisation, publication_id, idempotency_key, address, contact, comment, quantities, actor=None):
    """Place an order from current immutable snapshot; quantities map line IDs to Decimal."""
    if not idempotency_key or len(idempotency_key) > 64:
        raise ValueError('Требуется ключ заказа')
    previous = CustomerOrder.objects.filter(organisation=organisation, idempotency_key=idempotency_key).first()
    if previous:
        return previous
    if (not organisation.active or not address.strip() or not contact.strip() or not quantities or
            len(address) > 500 or len(contact) > 200 or len(comment) > 4000 or len(quantities) > 5000):
        raise ValueError('Укажите адрес, контакт и товары')
    profile = PriceProfile.objects.select_for_update().get(pk=organisation.profile_id)
    latest = profile.publications.filter(status='published').order_by('-published_at', '-id').first()
    now = timezone.now()
    if not latest or latest.pk != publication_id:
        raise ValueError('Прайс изменился: требуется повторное подтверждение')
    if latest.published_at < now - timedelta(hours=profile.maximum_age_hours):
        raise ValueError('Прайс устарел')
    lines = list(latest.lines.select_related('offer', 'offer__source', 'offer__quarantine').prefetch_related('dependencies__offer__source', 'dependencies__offer__quarantine').filter(pk__in=quantities))
    if len(lines) != len(quantities):
        raise ValueError('Товар отсутствует в публикации')
    total = Decimal('0')
    for line in lines:
        amount = quantities[line.pk]
        if (not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0 or
                amount > Decimal('999999999999999.999') or (line.quantity is not None and amount > line.quantity) or
                (line.quantity is None and not line.allow_unquantified_order) or
                amount.as_tuple().exponent < -3 or line.pack_size <= 0 or amount % line.pack_size):
            raise ValueError('Некорректное количество')
        if (not offer_is_fresh(line.offer, now) or line.offer.updated_at != line.offer_updated_at or
                (line.offer.quantity is None and (not line.allow_unquantified_order or line.offer.stock_status not in ('available', 'positive'))) or
                (line.offer.quantity is not None and amount > line.offer.quantity)):
            raise ValueError('Наличие или условия изменились: требуется новый прайс')
        if any(not offer_is_fresh(dep.offer, now) or dep.offer.updated_at != dep.offer_updated_at
               for dep in line.dependencies.all()):
            raise ValueError('Отпускная цена изменилась: требуется новый прайс')
        total += line.price * amount
        if total > Decimal('9999999999999999.99'):
            raise ValueError('Превышена допустимая сумма заказа')
    total = total.quantize(Decimal('.01'))
    order = CustomerOrder.objects.create(organisation=organisation, publication=latest,
             idempotency_key=idempotency_key, address=address.strip(), contact=contact.strip(), comment=comment, total=total,
             currency=latest.currency, sale_vat=latest.sale_vat)
    CustomerOrderLine.objects.bulk_create([CustomerOrderLine(order=order, source_line=line, sku=line.sku,
             name=line.name, price=line.price, quantity=quantities[line.pk]) for line in lines])
    AuditEvent.objects.create(actor=actor, event='order.accepted', reference=str(order.pk),
                              details={'organisation_id': organisation.pk, 'publication_id': latest.pk})
    return order


def place_order(organisation, publication_id, idempotency_key, address, contact, comment, quantities, actor=None):
    for attempt in range(6):
        try:
            return _place_order(organisation, publication_id, idempotency_key, address, contact, comment, quantities, actor)
        except IntegrityError:
            previous = CustomerOrder.objects.filter(organisation=organisation, idempotency_key=idempotency_key).first()
            if previous:
                return previous
            raise
        except OperationalError as exc:
            if 'locked' not in str(exc).lower() or attempt == 5:
                raise
            time.sleep(.05 * (attempt + 1))
