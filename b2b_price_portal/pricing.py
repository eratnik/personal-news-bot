"""Pure pricing primitives for the first stage of the B2B portal.

This module is deliberately independent of persistence and the web interface.
All amounts are Decimal values; callers must supply current rates and policy.
"""
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from typing import Optional

D = Decimal


@dataclass(frozen=True)
class Offer:
    id: int
    supplier_id: int
    priority: int
    price: Decimal
    quantity: Optional[Decimal]
    rate_to_byn: Optional[Decimal] = D('1')
    vat_included: bool = False
    vat_rate: Optional[Decimal] = None
    units_per_price: Decimal = D('1')
    fresh: bool = True


def purchase_base(offer: Offer) -> Decimal:
    if not offer.fresh:
        raise ValueError('Источник просрочен')
    if offer.quantity is None or offer.quantity <= 0:
        raise ValueError('Нет подтверждённого положительного остатка')
    if offer.price < 0 or offer.units_per_price <= 0:
        raise ValueError('Некорректная цена или единица цены')
    if offer.rate_to_byn is None or offer.rate_to_byn <= 0:
        raise ValueError('Отсутствует курс валюты')
    value = offer.price * offer.rate_to_byn / offer.units_per_price
    if offer.vat_included:
        if offer.vat_rate is None or offer.vat_rate < 0:
            raise ValueError('Отсутствует ставка НДС')
        value /= D('1') + offer.vat_rate
    return value


def select_offer(offers: list[Offer], strict_priority: bool = False):
    """Return selected offer, base and exclusion diagnostics, without stock pooling."""
    eligible, excluded = [], {}
    for offer in offers:
        try:
            base = purchase_base(offer)
        except ValueError as exc:
            excluded[offer.id] = str(exc)
            continue
        key = ((offer.priority, base) if strict_priority else (base, offer.priority))
        eligible.append((key + (offer.supplier_id, offer.id), offer, base))
    if not eligible:
        return None, None, excluded
    _, offer, base = min(eligible, key=lambda item: item[0])
    for _, alternative, _ in eligible:
        if alternative.id != offer.id:
            excluded[alternative.id] = 'Другое предложение выбрано по цене и приоритету'
    return offer, base, excluded


@dataclass(frozen=True)
class Rule:
    id: int
    priority: int
    filters: tuple[tuple[str, str], ...] = ()
    lower: Optional[Decimal] = None
    upper: Optional[Decimal] = None
    percent: Decimal = D('0')
    addend: Decimal = D('0')
    fixed: Optional[Decimal] = None

    def matches(self, base: Decimal, context: dict[str, str]) -> bool:
        return ((self.lower is None or base >= self.lower)
                and (self.upper is None or base < self.upper)
                and all(context.get(key) == value for key, value in self.filters))

    def price(self, base: Decimal) -> Decimal:
        return self.fixed if self.fixed is not None else base * (D('1') + self.percent) + self.addend


def calculate_price(base: Decimal, rules: list[Rule], context: dict[str, str],
                    min_margin: Optional[Decimal] = None, floor: Decimal = D('0'),
                    sale_vat: Decimal = D('0'), step: Decimal = D('0.01')):
    """Return final price including sale VAT and selected rule; reject ambiguity."""
    if base < 0 or (min_margin is not None and not D('0') <= min_margin < D('1')) or sale_vat < 0 or floor < 0 or step <= 0:
        raise ValueError('Некорректные параметры расчёта')
    candidates = [r for r in rules if r.matches(base, context)]
    if not candidates:
        raise ValueError('Нет подходящего правила цены')
    def rank_of(rule):
        return (rule.priority, len(rule.filters) + int(rule.lower is not None or rule.upper is not None))
    rank = max(rank_of(r) for r in candidates)
    best = [r for r in candidates if rank_of(r) == rank]
    if len({r.price(base) for r in best}) != 1:
        raise ValueError('Конфликт равнозначных правил цены')
    rule = min(best, key=lambda r: r.id)
    net = max(rule.price(base), floor)
    if min_margin is not None:
        net = max(net, base / (D('1') - min_margin))
    gross = net * (D('1') + sale_vat)
    return (gross / step).to_integral_value(rounding=ROUND_CEILING) * step, rule
