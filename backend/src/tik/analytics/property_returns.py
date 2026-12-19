"""A property's own return per period, as if it was bought without a loan, split into rent and the
change in value. See docs/plan/10-analytics.md, "A property's own return" (#33).

For a period (a calendar year, or the part of it the property was held):

- D = V0 + the sum of w x deposit, with w the share of the period left after each deposit
  (Modified Dietz). Deposits are the money put into the property: its price, the costs of buying
  it, and any renovation or addition, whoever's hands paid them.
- Income return = net rent / D: rent less running costs.
- Capital return = (V1 - V0 - deposits) / D, which rests on the estimated values.
- Their sum is the period's total return.

A property with no purchase starts from its first known value: that is V0 of its first period, and
no money put in.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from tik.analytics.flows import AccountData
from tik.analytics.known import settle
from tik.analytics.market import Market, MarketError
from tik.analytics.periods import period_return
from tik.analytics.property_value import INTO_PROPERTY, ZERO, Home, first_value
from tik.analytics.returns import Return
from tik.db.enums import PropertyItem
from tik.db.models import Account, Transaction

SHEKEL = "ILS"
# What the net rent is made of: the rent, less the running costs.
NET_RENT = frozenset(PropertyItem) - INTO_PROPERTY - {PropertyItem.DEPOSIT, PropertyItem.WITHDRAWAL}
# A mortgage's payments repay the loan: these figures are as if there was none.
PUT_IN = INTO_PROPERTY - {PropertyItem.MORTGAGE_PAYMENT}


@dataclass(frozen=True)
class Period:
    """A property's return over [start, end], in its own currency. What the rent makes is None for
    a home its owner lives in: the rent it saves isn't recorded."""

    start: date
    end: date
    partial: bool  # a calendar year it wasn't held in full
    put_in: Decimal  # money put into the property
    change: Decimal  # in value, less the money put in
    net_rent: Decimal | None
    income: float | None
    capital: float | None
    total: float | None
    yield_on_cost: float | None  # None too without a purchase: what it cost isn't known
    total_ils: float | None  # in shekels, for a property in another currency


@dataclass(frozen=True)
class Figures:
    """What the Real estate page shows of one property."""

    periods: list[Period]  # the oldest first
    first_value: Decimal | None  # what it starts from without a purchase
    put_in: Decimal  # all the money put into it
    change: Decimal  # in value since its start, less the money put in
    net_rent: Decimal | None
    purchase_costs: Decimal  # those counted: a file's, or else those typed with the purchase
    costs_in_rows: bool  # a file states them
    last_rent: date | None
    held: Decimal  # the cash a manager holds for the owner, beside the value
    xirr: Return | None  # since its start, as Returns shows its account; None when lived in
    xirr_ils: Return | None  # in shekels, for a property in another currency
    value_ils: Decimal | None  # None without an exchange rate


def _weight(day: date, start: date, end: date) -> Decimal:
    """The share of the period left after money put in at the start of `day`."""
    return Decimal((end - day).days + 1) / Decimal((end - start).days + 1)


def _ratio(part: Decimal, whole: Decimal) -> float | None:
    return float(part / whole) if whole > 0 else None


def _deposits(d: AccountData, home: Home) -> list[tuple[date, Decimal]]:
    """The money put into it, not what its loan was paid. One a manager paid is a negative row."""
    found = [(home.start, first_value(home))] if home.has_purchase else []
    return found + [(t.value_date, abs(t.amount_ccy)) for t in d.transactions
                    if t.property_item in PUT_IN]  # fmt: skip


def _net_rent(d: AccountData) -> list[Transaction]:
    return [t for t in d.transactions if t.property_item in NET_RENT]


def _period(
    d: AccountData, home: Home, start: date, end: date, market: Market | None
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """The period's D, the money put in, the change in value less it, and the net rent: in the
    property's currency, or with `market` in shekels, each amount at its own day's rate."""

    def money(amount: Decimal, day: date) -> Decimal:
        if market is None or not amount:
            return amount
        return market.convert(amount, home.currency, day, SHEKEL)

    before = date.fromordinal(start.toordinal() - 1)
    if start > home.start:
        opening = money(home.value(before), before)
    else:
        opening = ZERO if home.has_purchase else money(first_value(home), start)
    base, put_in = opening, ZERO
    for day, amount in _deposits(d, home):
        if start <= day <= end:
            converted = money(amount, day)
            put_in += converted
            base += converted * _weight(day, start, end)
    rent = sum((money(t.amount_ccy, t.value_date) for t in _net_rent(d)
                if start <= t.value_date <= end), ZERO)  # fmt: skip
    return base, put_in, money(home.value(end), end) - opening - put_in, rent


def _periods(d: AccountData, home: Home, market: Market, end: date) -> list[Period]:
    out: list[Period] = []
    paid = ZERO  # by the end of each period
    for year in range(home.start.year, end.year + 1):
        start, last = max(date(year, 1, 1), home.start), min(date(year, 12, 31), end)
        base, put_in, change, rent = _period(d, home, start, last, None)
        paid += put_in
        in_shekels: float | None = None
        rented = not home.lived_in
        if rented and home.currency != SHEKEL:
            try:
                ils_base, _, ils_change, ils_rent = _period(d, home, start, last, market)
                in_shekels = _ratio(ils_change + ils_rent, ils_base)
            except MarketError:
                pass  # no rate that far back
        out.append(Period(
            start=start, end=last,
            partial=(start, last) != (date(year, 1, 1), date(year, 12, 31)),
            put_in=put_in, change=change,
            net_rent=rent if rented else None,
            income=_ratio(rent, base) if rented else None,
            capital=_ratio(change, base),
            total=_ratio(change + rent, base) if rented else None,
            yield_on_cost=_ratio(rent, paid) if rented and home.has_purchase else None,
            total_ils=in_shekels,
        ))  # fmt: skip
    return out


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
    periods = _periods(d, home, market, end)
    stated = [t for t in d.transactions if t.property_item is PropertyItem.PURCHASE_COSTS]
    rents = [t.value_date for t in d.transactions if t.property_item is PropertyItem.RENT]
    abroad = home.currency != SHEKEL
    try:
        value_ils: Decimal | None = market.convert(home.value(end), home.currency, end, SHEKEL)
    except MarketError:
        value_ils = None
    return Figures(
        periods=periods,
        first_value=None if home.has_purchase else first_value(home),
        put_in=sum((p.put_in for p in periods), ZERO),
        change=sum((p.change for p in periods), ZERO),
        net_rent=None if home.lived_in else sum((p.net_rent or ZERO for p in periods), ZERO),
        purchase_costs=sum((t.amount_ccy for t in stated), ZERO),
        costs_in_rows=bool(stated) and not home.purchase_costs,
        last_rent=max(rents, default=None),
        held=d.held_by_manager(end),
        xirr=_xirr(account, home, market, end, home.currency),
        xirr_ils=_xirr(account, home, market, end, SHEKEL) if abroad else None,
        value_ils=value_ils,
    )
