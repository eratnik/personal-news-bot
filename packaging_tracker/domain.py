"""Pure calculations for the packaging tracker. Quantities and money use Decimal."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP, ROUND_FLOOR
from typing import Iterable, Sequence

ZERO = Decimal("0")
MONEY = Decimal("0.01")


def decimal(value: object) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Значение должно быть конечным числом")
    return result


def money(value: Decimal) -> Decimal:
    return value.quantize(MONEY, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Movement:
    day: date
    quantity: Decimal
    recorded_at: datetime | None = None


def forecast(stock: Decimal, stock_date: date, deliveries: Iterable[Movement], monthly: Decimal, today: date, stock_recorded_at: datetime | None = None) -> Decimal:
    if stock_date > today:
        raise ValueError("Дата остатка находится в будущем")
    incoming = sum((x.quantity for x in deliveries if x.day <= today and
                    (x.day > stock_date or (x.day == stock_date and x.recorded_at is not None and stock_recorded_at is not None and x.recorded_at > stock_recorded_at))), ZERO)
    return stock + incoming - monthly * Decimal((today - stock_date).days) / Decimal(30)


def plan_forecast(stock: Decimal, stock_date: date, deliveries: Iterable[Movement], monthly: Decimal, today: date, plan_day: date | None, plan_total: Decimal, stock_recorded_at: datetime | None = None) -> dict:
    """Estimate today's stock and the balance at the end of the current plan."""
    baseline = monthly / Decimal(30)
    plan_end = plan_day + timedelta(days=45) if plan_day and plan_day <= today and plan_total > ZERO else None
    rate = max(baseline, plan_total / Decimal(45)) if plan_end else baseline
    incoming = sum((x.quantity for x in deliveries if x.day <= today and
                    (x.day > stock_date or (x.day == stock_date and x.recorded_at and stock_recorded_at and x.recorded_at > stock_recorded_at))), ZERO)

    def usage(start: date, end: date) -> Decimal:
        days = max(0, (end - start).days)
        overlap = max(0, (min(end, plan_end) - max(start, plan_day)).days) if plan_end else 0
        return baseline * Decimal(days - overlap) + rate * Decimal(overlap)

    current = stock + incoming - usage(stock_date, today)
    target = max(today, plan_end) if plan_end else today
    future_usage = usage(today, target)
    result = current - future_usage
    active_rate = rate if plan_end and today < plan_end else baseline
    return {'current':current, 'forecast':result, 'target':target, 'daily_rate':active_rate, 'future_usage':future_usage, 'plan_end':plan_end}


def stock_deadline(current: Decimal, today: date, daily_rate: Decimal, plan_end: date | None, monthly: Decimal) -> str:
    if current <= 0:
        return 'Уже не хватает'
    try:
        if plan_end and plan_end > today:
            days = (plan_end - today).days
            if daily_rate > 0 and current <= daily_rate * days:
                return (today + timedelta(days=int(current / daily_rate))).isoformat()
            current -= daily_rate * days
            today = plan_end
        baseline = monthly / Decimal(30)
        return (today + timedelta(days=int(current / baseline))).isoformat() if baseline > 0 else 'Нет расхода'
    except (OverflowError, ValueError):
        return 'Не определяется'


def deviation(stocktakes: Sequence[Movement], deliveries: Iterable[Movement], monthly: Decimal, today: date) -> Decimal | None:
    from datetime import timedelta
    samples = sorted((s for s in stocktakes if today - timedelta(days=90) <= s.day <= today), key=lambda s: s.day)
    if len(samples) < 2:
        return None
    first, last = samples[0], samples[-1]
    plan = monthly * Decimal((last.day - first.day).days) / Decimal(30)
    if plan <= 0:
        return None
    incoming = sum((d.quantity for d in deliveries if first.day < d.day <= last.day), ZERO)
    return (first.quantity + incoming - last.quantity - plan) / plan * Decimal(100)


def order_remaining(ordered: Decimal, deliveries: Iterable[tuple[Decimal, bool]]) -> Decimal:
    received = ZERO
    for quantity, force_closed in deliveries:
        received += quantity
        if force_closed:
            return ZERO
    return max(ZERO, ordered - received)


def delivery_total(lines: Iterable[tuple[Decimal, Decimal]]) -> Decimal:
    return money(sum((quantity * price for quantity, price in lines), ZERO) * Decimal("1.20"))


def allocated_delivery_totals(lines: Sequence[tuple[Decimal, Decimal]]) -> list[Decimal]:
    """Allocate document VAT rounding so row amounts add up to the document total."""
    raw = [quantity * price * Decimal('1.20') for quantity,price in lines]
    allocated = [value.quantize(MONEY,rounding=ROUND_FLOOR) for value in raw]
    cents = int((money(sum(raw,ZERO))-sum(allocated,ZERO))/MONEY)
    order = sorted(range(len(raw)),key=lambda i:(raw[i]-allocated[i],-i),reverse=True)
    for index in order[:cents]:
        allocated[index] += MONEY
    return allocated


def debt(opening: Decimal, deliveries: Iterable[Decimal], payments: Iterable[Decimal]) -> Decimal:
    return money(opening + sum(deliveries, ZERO) - sum(payments, ZERO))


def daily_payment(opening: Decimal, deliveries: Iterable[tuple[date, Decimal]], payments: Iterable[tuple[date, Decimal]], today: date) -> tuple[Decimal, Decimal]:
    """Return overdue and approximate daily payment, allocating payments oldest first."""
    paid = sum((amount for day, amount in payments if day <= today), ZERO)
    overdue = max(ZERO, opening - paid)
    credit = max(ZERO, paid - opening)
    daily = ZERO
    for day, amount in sorted((d, a) for d, a in deliveries if d <= today):
        covered = min(credit, amount)
        credit -= covered
        remaining = amount - covered
        days = (day + timedelta(days=60) - today).days
        if days < 0:
            overdue += remaining
        else:
            estimated_days = max(Decimal(1), Decimal(days) * Decimal(21) / Decimal(30))
            daily += remaining / estimated_days
    return money(overdue), money(daily)


def percentile(values: Sequence[Decimal], fraction: Decimal) -> Decimal:
    if not values or not ZERO <= fraction <= 1:
        raise ValueError("Нужны значения и процентиль от 0 до 1")
    values = sorted(values)
    index = Decimal(len(values) - 1) * fraction
    lower = int(index)
    upper = min(lower + 1, len(values) - 1)
    return values[lower] + (values[upper] - values[lower]) * (index - lower)


def consumption(values: Sequence[Decimal]) -> Decimal:
    return (percentile(values, Decimal("0.5")) + percentile(values, Decimal("0.75"))) / 2
