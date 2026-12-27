"""A property's own return per period, as if it was bought without a loan, split into rent and the
change in value. See docs/plan/10-analytics.md, "A property's own return" (#33).

For a period (a calendar year, or the part of it the property was held):

- D = V0 + the sum of w x deposit, with w the share of the period left after each deposit
  (Modified Dietz). Deposits are the money put into the property: its price, the costs of buying
  it, and any renovation or addition, whoever's hands paid them.
- Income return = net rent / D: rent less running costs.
- Capital return = (V1 - V0 - deposits) / D, which rests on the estimated values.
- Their sum is the period's total return.
- All of it is before the income tax on the rent, which is an amount of its own (#465).
- A property in dollars can have costs its owner paid in shekels (#466): each is converted at the
  rate of its day before anything is added up. What needs a rate that isn't stored is None.

A property with no purchase starts from its first known value: that is V0 of its first period, and
no money put in.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import partial

from tik.analytics.flows import DAY, AccountData
from tik.analytics.known import has_begun, settle, since
from tik.analytics.market import Market, MarketError
from tik.analytics.periods import period_return
from tik.analytics.property_value import (
    INTO_PROPERTY,
    ZERO,
    Entered,
    Home,
    PropertyEstimate,
    first_value,
    trying,
)
from tik.analytics.returns import Return
from tik.analytics.series import Freq, series_dates
from tik.db.enums import PropertyItem
from tik.db.models import Account, Transaction
from tik.reconcile.typed_rows import is_typed

SHEKEL = "ILS"
# What the net rent is made of: the rent, less the running costs.
# Income tax is no running cost: it is shown beside the net rent, which is before it.
INCOME_TAX = frozenset({PropertyItem.INCOME_TAX, PropertyItem.INCOME_TAX_REFUND})
NET_RENT = (
    frozenset(PropertyItem) - INTO_PROPERTY - INCOME_TAX
    - {PropertyItem.DEPOSIT, PropertyItem.WITHDRAWAL}
)  # fmt: skip
# A mortgage's payments repay the loan: these figures are as if there was none. The price counts
# whole on the purchase day, so its payments aren't money put in besides it.
PUT_IN = INTO_PROPERTY - {PropertyItem.MORTGAGE_PAYMENT, PropertyItem.PURCHASE_PAYMENT}


@dataclass(frozen=True)
class Period:
    """A property's return over [start, end], in its own currency. What the rent makes is None for
    a home its owner lives in: the rent it saves isn't recorded."""

    start: date
    end: date
    partial: bool  # a calendar year it wasn't held in full
    # Money put into the property. None, like all that is made from it, when a row of the period in
    # another currency has no exchange rate; so are the net rent and the income tax.
    put_in: Decimal | None
    change: Decimal | None  # in value, less the money put in
    net_rent: Decimal | None
    income: float | None
    capital: float | None
    total: float | None
    yield_on_cost: float | None  # None too without a purchase: what it cost isn't known
    total_ils: float | None  # in shekels, for a property in another currency
    income_tax: Decimal | None  # paid in it, less what was refunded; None with no row of it


@dataclass(frozen=True)
class CashOnCash:
    """What a year left the owner in cash after the mortgage, out of their own money in it."""

    start: date
    end: date
    net_rent: Decimal
    paid: Decimal  # the mortgage's payments
    left: Decimal  # net_rent - paid
    own_money: Decimal | None  # None when what was put in or borrowed at the purchase isn't known
    rate: float | None  # None too when none of the money was the owner's; never annualized


@dataclass(frozen=True)
class Figures:
    """What the Real estate page shows of one property."""

    periods: list[Period]  # the oldest first
    first_value: Decimal | None  # what it starts from without a purchase
    put_in: Decimal | None  # all the money put into it
    change: Decimal | None  # in value since its start, less the money put in
    net_rent: Decimal | None
    income_tax: Decimal | None  # as each period's
    purchase_costs: Decimal | None  # those counted: a file's, or else those typed in the form
    costs_in_rows: bool  # a file states them
    last_rent: date | None
    held: Decimal  # the cash a manager holds for the owner, beside the value
    xirr: Return | None  # since its start, as Returns shows its account; None when lived in
    xirr_ils: Return | None  # in shekels, for a property in another currency
    value_ils: Decimal | None  # None without an exchange rate
    owed_ils: Decimal | None  # on its mortgage and of its price; None also while not known
    to_seller_ils: Decimal | None  # of that, of its price still to pay to the seller
    cash_on_cash: CashOnCash | None  # None with no such year, or with nothing owed
    missing_rate: bool  # an amount above is None for want of the rate of a row's day


def _weight(day: date, start: date, end: date) -> Decimal:
    """The share of the period left after money put in at the start of `day`."""
    return Decimal((end - day).days + 1) / Decimal((end - start).days + 1)


def _ratio(part: Decimal | None, whole: Decimal | None) -> float | None:
    return None if part is None or whole is None or whole <= 0 else float(part / whole)


def _total(parts: Iterable[Decimal | None]) -> Decimal | None:
    """Their sum; None when one isn't known."""
    out = ZERO
    for part in parts:
        if part is None:
            return None
        out += part
    return out


class _Rates:
    """Works out figures that may need an exchange rate, and remembers whether one was missing."""

    def __init__(self) -> None:
        self.missing = False

    def known[T](self, compute: Callable[[], T]) -> T | None:
        try:
            return compute()
        except MarketError:
            self.missing = True
            return None


def _convert(market: Market, amount: Decimal, currency: str, day: date, to: str) -> Decimal:
    return market.convert(amount, currency, day, to) if amount else amount


def _sum(rows: Iterable[Transaction], market: Market, to: str) -> Decimal:
    """What the rows come to, each at the rate of the day it counts on."""
    return sum((_convert(market, t.amount_ccy, t.currency, t.value_date, to) for t in rows), ZERO)


def _deposits(
    d: AccountData, home: Home, start: date, end: date, market: Market, to: str
) -> list[tuple[date, Decimal]]:
    """The money put into it on those days, not what its loan was paid. One a manager paid is a
    negative row."""
    found = [(home.start, first_value(home), home.currency)] if home.has_purchase else []
    found += [(t.value_date, abs(t.amount_ccy), t.currency) for t in d.transactions
              if t.property_item in PUT_IN]  # fmt: skip
    return [(day, _convert(market, amount, currency, day, to))
            for day, amount, currency in found if start <= day <= end]  # fmt: skip


def _net_rent(d: AccountData, start: date, end: date, market: Market, to: str) -> Decimal:
    found = [t for t in d.transactions
             if t.property_item in NET_RENT and start <= t.value_date <= end]  # fmt: skip
    return _sum(found, market, to)


def _income_tax(
    d: AccountData, home: Home, start: date, end: date, market: Market
) -> Decimal | None:
    """The income tax paid on those days less what was refunded, whichever year's rent it is on.
    None without any, and for a home its owner lives in, which has no rent shown either."""
    found = [t for t in d.transactions
             if t.property_item in INCOME_TAX and start <= t.value_date <= end]  # fmt: skip
    return -_sum(found, market, home.currency) if found and not home.lived_in else None


def _capital(
    d: AccountData, home: Home, start: date, end: date, market: Market, to: str
) -> tuple[Decimal, Decimal, Decimal]:
    """The period's D, the money put in and the change in value less it, in `to`: each amount at
    its own day's rate."""

    def money(amount: Decimal, day: date) -> Decimal:
        return _convert(market, amount, home.currency, day, to)

    before = date.fromordinal(start.toordinal() - 1)
    if start > home.start:
        opening = money(home.value(before), before)
    else:
        opening = ZERO if home.has_purchase else money(first_value(home), start)
    base, put_in = opening, ZERO
    for day, amount in _deposits(d, home, start, end, market, to):
        put_in += amount
        base += amount * _weight(day, start, end)
    return base, put_in, money(home.value(end), end) - opening - put_in


def _periods(d: AccountData, home: Home, market: Market, end: date, rates: _Rates) -> list[Period]:
    out: list[Period] = []
    paid: Decimal | None = ZERO  # by the end of each period
    for year in range(home.start.year, end.year + 1):
        start, last = max(date(year, 1, 1), home.start), min(date(year, 12, 31), end)
        own = partial(_capital, d, home, start, last, market, home.currency)
        base, put_in, change = rates.known(own) or (None, None, None)
        rented = not home.lived_in  # else no rent is shown, so no rate of its rows is missed
        rent_in = partial(_net_rent, d, start, last, market, home.currency)
        rent = rates.known(rent_in) if rented else None
        paid = _total((paid, put_in))
        in_shekels: float | None = None
        if rented and home.currency != SHEKEL:
            try:
                ils_base, _, ils_change = _capital(d, home, start, last, market, SHEKEL)
                ils_rent = _net_rent(d, start, last, market, SHEKEL)
                in_shekels = _ratio(ils_change + ils_rent, ils_base)
            except MarketError:
                pass  # no rate that far back
        out.append(Period(
            start=start, end=last,
            partial=(start, last) != (date(year, 1, 1), date(year, 12, 31)),
            put_in=put_in, change=change,
            net_rent=rent,
            income=_ratio(rent, base),
            capital=_ratio(change, base),
            total=_ratio(_total((change, rent)), base),
            yield_on_cost=_ratio(rent, paid) if home.has_purchase else None,
            total_ils=in_shekels,
            income_tax=rates.known(partial(_income_tax, d, home, start, last, market)),
        ))  # fmt: skip
    return out


def _cash_on_cash(
    d: AccountData, home: Home, periods: list[Period], end: date
) -> CashOnCash | None:
    """The latest year with both a mortgage statement, as only that lists the payments, and some
    rent: the statement may be in before the year's rent is, and would show a false shortfall."""
    mortgage, interest = home.mortgage, home.interest
    if home.lived_in or mortgage is None or interest is None or not home.owed(end):
        return None
    rented = {t.value_date.year for t in d.transactions if t.property_item is PropertyItem.RENT}
    year = next((p for p in reversed(periods)
                 if p.end.year in interest.statements and p.end.year in rented), None)  # fmt: skip
    if year is None or year.net_rent is None:
        return None
    paid = sum((t.amount_ccy for t in d.transactions
                if t.property_item is PropertyItem.MORTGAGE_PAYMENT
                and year.start <= t.value_date <= year.end), ZERO)  # fmt: skip
    own: Decimal | None = None
    if home.has_purchase and mortgage.known_from <= home.start:
        put_in = _total(p.put_in for p in periods if p.end <= year.end)
        if any(p.by_mortgage for p in home.payments):  # lent on those payments' days
            borrowed = mortgage.opening + mortgage.for_purchase
        else:
            borrowed = mortgage.owed_before_payments(home.start)
        # What of the price is still to pay by then isn't the owner's money yet.
        own = None if put_in is None else put_in - borrowed - home.to_seller(year.end)
    left = year.net_rent - paid
    return CashOnCash(
        start=year.start, end=year.end, net_rent=year.net_rent, paid=paid, left=left,
        own_money=own, rate=None if own is None else _ratio(left, own),
    )  # fmt: skip


def _xirr(account: Account, home: Home, market: Market, end: date, currency: str) -> Return | None:
    """The account's return on Returns; None when it can't be computed from the property's start."""
    d = settle(market.session, account, market, end, currency, daily=True)
    if not isinstance(d, AccountData) or not d.has_returns or d.start > home.start:
        return None
    found = period_return([d], market, date.min, end, currency)
    return None if found is None else found.mwr


def property_figures(account: Account, market: Market, end: date) -> Figures | None:
    """A property's figures by `end`; None for one that starts after it."""
    d = AccountData.load(market.session, account)
    home = d.home
    if home is None or home.start > end:
        return None
    d.transactions = [t for t in d.transactions if t.value_date <= end]
    rates = _Rates()
    periods = _periods(d, home, market, end, rates)
    stated = [t for t in d.transactions if t.property_item is PropertyItem.PURCHASE_COSTS]
    rents = [t.value_date for t in d.transactions if t.property_item is PropertyItem.RENT]
    abroad = home.currency != SHEKEL
    try:
        value_ils: Decimal | None = market.convert(home.value(end), home.currency, end, SHEKEL)
    except MarketError:
        value_ils = None
    estimate = PropertyEstimate.of(account.id, home, end)
    owed = None if estimate is None else estimate.owed
    owed_ils: Decimal | None = None
    to_seller_ils: Decimal | None = None
    if value_ils is not None and owed is not None:
        owed_ils = market.convert(owed, home.currency, end, SHEKEL)
        to_seller_ils = market.convert(home.to_seller(end), home.currency, end, SHEKEL)
    return Figures(
        periods=periods,
        first_value=None if home.has_purchase else first_value(home),
        put_in=_total(p.put_in for p in periods),
        change=_total(p.change for p in periods),
        net_rent=None if home.lived_in else _total(p.net_rent for p in periods),
        income_tax=rates.known(partial(_income_tax, d, home, home.start, end, market)),
        purchase_costs=rates.known(partial(_sum, stated, market, home.currency)),
        costs_in_rows=any(not is_typed(t) for t in stated),
        last_rent=max(rents, default=None),
        held=d.held_by_manager(end),
        xirr=_xirr(account, home, market, end, home.currency),
        xirr_ils=_xirr(account, home, market, end, SHEKEL) if abroad else None,
        value_ils=value_ils,
        owed_ils=owed_ils,
        to_seller_ils=to_seller_ils,
        cash_on_cash=_cash_on_cash(d, home, periods, end),
        missing_rate=rates.missing,
    )


@dataclass(frozen=True)
class Standing:
    """What a trial compares (#514), in the property's own currency but `counted`."""

    value: Decimal
    equity: Decimal | None  # None while what it owes isn't known
    xirr: Return | None  # since its start; None when lived in
    counted: Decimal | None  # in shekels, in net worth; None when it isn't in it


@dataclass(frozen=True)
class Trial:
    """A property as it is and as it would be with another value."""

    now: Standing
    tried: Standing
    gain: Decimal | None  # a value tried on the purchase day, less the price paid
    points: list[tuple[date, Decimal, Decimal]]  # the two values since its start


def _standing(account: Account, market: Market, end: date) -> tuple[Home, Standing]:
    home = AccountData.load(market.session, account).home
    assert home is not None
    estimate = PropertyEstimate.of(account.id, home, end)
    assert estimate is not None
    value, owed = estimate.estimate.value, estimate.owed
    # As in the summary's total (`report.portfolio_report`).
    d = settle(market.session, account, market, end, SHEKEL)
    counted: Decimal | None = None
    if isinstance(d, AccountData) and has_begun(d, end):
        counted = since(d, market, end, SHEKEL).value(end)
    return home, Standing(
        value=value,
        equity=None if owed is None else value - owed,
        xirr=_xirr(account, home, market, end, home.currency),
        counted=counted,
    )


def try_value(account: Account, market: Market, end: date, value: Entered) -> Trial:
    """What the property's figures by `end` would be with `value`, which is dated from its first
    day to `end`. Nothing is saved."""
    home, now = _standing(account, market, end)
    with trying(market.session, account.id, value):
        other, tried = _standing(account, market, end)
    days = {home.start, *series_dates(home.start, end, Freq.MONTH), value.day}
    if value.day > home.start:
        days.add(value.day - DAY)  # so that the step shows on its day
    paid = home.price if value.day == home.start else None
    return Trial(
        now, tried, gain=None if paid is None else value.amount - paid,
        points=[(day, home.value(day), other.value(day)) for day in sorted(days)],
    )  # fmt: skip
