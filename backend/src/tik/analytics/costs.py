"""What an account paid, per calendar year, and the fund fees inside the prices it held (an
estimate, part of the total, marked as such). See docs/plan/10-analytics.md, "Costs"."""

from __future__ import annotations

import calendar
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.flows import (
    FEES,
    ZERO,
    AccountData,
    begins,
    cash_in_transit,
    fee_amount,
    position_value,
)
from tik.analytics.fund_metadata import FundFacts
from tik.analytics.known import ended_on
from tik.analytics.market import Market, MarketError
from tik.analytics.series import Freq, month_end, series_dates
from tik.db.enums import ImportStatus, Institution, PropertyItem
from tik.db.models import Import, Transaction

MIN_PACE_DAYS = 30


class FundFeeState(StrEnum):
    """How complete a period's estimated fund fees are (docs/plan/10-analytics.md, "Costs")."""

    NONE = "none"  # no fund held: 0, nothing to mark
    FULL = "full"  # every day of every held fund counted
    MINIMUM = "minimum"  # some days or funds left out: at least this much
    UNKNOWN = "unknown"  # funds held, but not one day could be counted


@dataclass
class Costs:
    """What was paid over [start, end], by kind, and the estimated fund fees of the same days."""

    start: date
    end: date
    trading: Decimal = ZERO  # commissions on trades, transfers, deposits
    account_fees: Decimal = ZERO  # management, account, custody and other fee rows
    crypto: Decimal = ZERO  # Kraken deposit and spend fees
    # Estimated fund fees (daily value x yearly fee / 365) over the same days: the part that
    # could be counted (0 when `fund_fees_state` is NONE or UNKNOWN). They are inside the funds'
    # prices, so they are in `total` but never in the returns. `fund_fees_missing`: funds held on
    # a day with no fee figure; `fund_fees_unvalued`: funds with a day that couldn't be valued.
    fund_fees: Decimal = field(default=ZERO, compare=False)
    fund_fees_state: FundFeeState = field(default=FundFeeState.NONE, compare=False)
    fund_fees_missing: frozenset[int] = field(default=frozenset(), compare=False)
    fund_fees_unvalued: frozenset[int] = field(default=frozenset(), compare=False)
    # Accounts of the scope that couldn't be computed at all (and began by `end`): they are in no
    # figure, so every figure is a minimum.
    left_out: frozenset[int] = field(default=frozenset(), compare=False)
    # A property's running costs, by what they were (never money put into it: `PropertyItem`).
    property_items: dict[PropertyItem, Decimal] = field(default_factory=dict)
    # What mortgages cost, from the bank's statements: the interest with its indexation, and the
    # fees. Like a margin loan's interest it is in no view of the returns added back.
    mortgage_interest: Decimal = ZERO
    mortgage_fees: Decimal = ZERO
    # Some of that isn't known for these days: a month with no notice and no statement yet, or a
    # year's amount that only counts at its end.
    mortgage_partial: bool = False

    @property
    def property_costs(self) -> Decimal:
        return sum(self.property_items.values(), ZERO)

    @property
    def paid(self) -> Decimal:
        """What was paid: the four kinds (what the returns add back)."""
        return self.trading + self.account_fees + self.crypto + self.property_costs

    @property
    def total(self) -> Decimal:
        """Everything this costs: what was paid, the mortgages and the counted fund fees."""
        return self.paid + self.mortgage_interest + self.mortgage_fees + self.fund_fees

    @property
    def minimum(self) -> bool:
        """Whether `total` is a minimum: fund fees or a mortgage's interest are not complete, or an
        account is missing."""
        return (
            bool(self.left_out)
            or self.mortgage_partial
            or self.fund_fees_state
            in (
                FundFeeState.MINIMUM,
                FundFeeState.UNKNOWN,
            )
        )

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def pace(self) -> Decimal | None:
        """The total at this rate for a whole year: total x days in the year / days covered;
        None under MIN_PACE_DAYS, too short to extrapolate. A minimum when `total` is."""
        if self.days < MIN_PACE_DAYS:
            return None
        year = 366 if calendar.isleap(self.end.year) else 365
        return self.total * year / self.days


@dataclass
class YearCosts(Costs):
    year: int = 0
    average_value: Decimal | None = None  # mean of the month-end values; None without prices

    @property
    def share(self) -> float | None:
        """The total as a share of the average value (not annualized for a partial year); a
        minimum when only the fund fees are. None when the average value isn't known (a month
        that can't be valued) or an account is left out (its assets are missing from the average
        too, so the share could be lower: never a share of a smaller base)."""
        if self.left_out or not self.average_value or self.average_value <= 0:
            return None
        return float(self.total / self.average_value)


def _years(start: date, end: date) -> Iterator[tuple[int, date, date]]:
    for year in range(start.year, end.year + 1):
        yield year, max(start, date(year, 1, 1)), min(end, date(year, 12, 31))


def _charge(row: Costs, t: Transaction, market: Market, currency: str, crypto: bool) -> None:
    """Adds a row's costs, converted at its date, to their kinds."""

    def money(amount: Decimal) -> Decimal:
        return market.convert(amount, t.currency, t.value_date, currency)

    if t.type in FEES and t.property_item is not None:
        item = t.property_item
        row.property_items[item] = row.property_items.get(item, ZERO) + money(fee_amount(t))
        return
    if t.type in FEES:
        row.account_fees += money(fee_amount(t))
        return
    if t.commission:
        if crypto:
            row.crypto += money(t.commission)
        else:
            row.trading += money(t.commission)
    if t.custody_fee:
        row.account_fees += money(t.custody_fee)


def average_value(parts: list[Window], market: Market, currency: str = "ILS") -> Decimal | None:
    """The mean of the scope's month-end values over the given windows (the costs' own: each
    account from its T to its last valued day), the last one at the latest day any window
    reaches. An account counts in a month only while its window reaches it: a month after its
    data stops adds nothing for it, and the month it stops in counts at its last valued day.
    The scope is valued together, so cash of a confirmed transfer between two of its accounts
    that is still on its way counts, but only once its sending account's window reaches the send
    day (a window that ends earlier still holds that cash in the account at its last day).
    None when a month can't be valued (also a property's before its mortgage is known) or nothing
    is held; then nothing it used is
    recorded as approximate (`fund_fees` records what the fees rest on)."""
    if not parts or any(
        d.home is not None and d.home.mortgage is not None and first < d.home.mortgage.known_from
        for d, first, _ in parts
    ):
        return None  # fmt: skip
    loaded = [d for d, _, _ in parts]
    first = min(p[1] for p in parts)
    joined = begins(loaded, first)
    transit = cash_in_transit(loaded, joined, max(p[2] for p in parts))
    ends = {d.account.id: last for d, _, last in parts}
    transit = [t for t in transit if t.sender_id in ends and t.out_day <= ends[t.sender_id]]
    totals: list[Decimal] = []
    mark = market.mark()
    try:
        for day in series_dates(first, max(p[2] for p in parts), Freq.MONTH):
            active = [(d, min(day, last)) for d, a, last in parts if a <= day <= month_end(last)]
            if not active:
                continue
            value = sum((position_value(market, d.position(at), at, currency) for d, at in active),
                        ZERO)  # fmt: skip
            value += sum((market.convert(t.amount, t.currency, day, currency)
                          for t in transit if t.out_day <= day < t.in_day), ZERO)  # fmt: skip
            totals.append(value)
    except MarketError:
        market.forget_since(mark)
        return None
    return sum(totals, ZERO) / len(totals) if totals else None


def _fund_stretches(
    d: AccountData, first: date, last: date, facts: FundFacts
) -> Iterator[tuple[date, date, dict[int, Decimal]]]:
    """The stretches [start, stop) of [first, last] over which the funds held at each day's end
    don't change, with their quantities. Rolled forward once through the transactions (never
    `position()` per day, which rebuilds the history); nothing for an account that never holds a
    fund."""
    opening = d.health.opening
    assert opening is not None
    moves = [(t.value_date, t.security_id, t.quantity) for t in d.transactions
             if opening.start <= t.value_date <= last and t.security_id and t.quantity]  # fmt: skip
    moves.sort(key=lambda m: m[0])  # stable: the order within a day doesn't change its end
    if not any(facts.is_fund(s) for s in set(opening.quantities) | {m[1] for m in moves}):
        return
    quantities = dict(opening.quantities)
    i = 0
    day = first
    while day <= last:
        while i < len(moves) and moves[i][0] <= day:
            _, security_id, quantity = moves[i]
            quantities[security_id] = quantities.get(security_id, ZERO) + quantity
            i += 1
        stop = moves[i][0] if i < len(moves) else last + timedelta(days=1)
        # A fund held short (a negative quantity) pays no fee: its holder doesn't.
        funds = {s: q for s, q in quantities.items() if q > 0 and facts.is_fund(s)}
        if funds:
            yield day, stop, funds
        day = stop


@dataclass(frozen=True)
class FundFees:
    amount: Decimal  # the counted part
    state: FundFeeState
    missing: frozenset[int]  # held on a day with no fee figure
    unvalued: frozenset[int]  # held on a day that couldn't be valued


def fund_fees(
    parts: list[Window], market: Market, facts: FundFacts, currency: str = "ILS"
) -> FundFees:
    """The estimated fund fees of each account over its window: every day, each fund held at the
    end of it (valued as `average_value` values), value x that day's fee % / 365. A day a holding
    has no fee figure, or can't be valued, is left out for that holding only (never counted as 0):
    the fund is named in `missing` or `unvalued` and the state is MINIMUM. Held funds with
    nothing counted are UNKNOWN; no fund held, NONE. Quantities are rolled forward once through
    the account's transactions (an account that never holds a fund is skipped), so the cost is
    the days with a fund held. The prices and rates of what is counted are recorded as approximate
    on the month ends and the window's last day only: the days `average_value` values, so the two
    name the same days, and an old price in the fees is named when there is no average."""
    total = ZERO
    held = counted = False
    missing: set[int] = set()
    unvalued: set[int] = set()
    for d, first, last in parts:
        for start, stop, funds in _fund_stretches(d, first, last, facts):
            held = True
            for day in (start + timedelta(days=n) for n in range((stop - start).days)):
                for security_id, quantity in funds.items():
                    figure = facts.fee(security_id, day)
                    if figure is None:
                        missing.add(security_id)
                        continue
                    try:
                        with market.unrecorded():
                            value = market.value(security_id, quantity, day, currency)
                    except MarketError:
                        unvalued.add(security_id)
                        continue
                    counted = True
                    total += value * figure.pct / 100 / 365
                    if figure.pct and (day == last or day == month_end(day)):
                        market.value(security_id, quantity, day, currency)  # again, to record it
    if not held:
        state = FundFeeState.NONE
    elif not counted:
        state = FundFeeState.UNKNOWN
    elif missing or unvalued:
        state = FundFeeState.MINIMUM
    else:
        state = FundFeeState.FULL
    return FundFees(total, state, frozenset(missing), frozenset(unvalued))


def _charge_mortgage(
    out: Costs, d: AccountData, first: date, last: date, market: Market, currency: str
) -> None:
    """Add what a property's mortgage cost, on these days."""
    if d.home is None or d.home.interest is None:
        return
    ccy = d.home.currency
    for year in range(first.year, last.year + 1):
        for cost in d.home.interest.costs(year):
            if first <= cost.day <= last:
                out.mortgage_interest += market.convert(cost.interest, ccy, cost.day, currency)
                out.mortgage_fees += market.convert(cost.fees, ccy, cost.day, currency)
    out.mortgage_partial |= d.home.interest.partial(first, last)


def account_costs(
    data: AccountData,
    market: Market,
    end: date,
    currency: str = "ILS",
    facts: FundFacts | None = None,
) -> list[YearCosts]:
    """Each calendar year from the account's T through `end` (or the last day its value is
    known), in `currency` at each row's date."""
    start, end = data.start, data.last_day(end)
    if start > end:
        return []
    crypto = data.account.institution is Institution.KRAKEN
    out = {year: YearCosts(a, b, year=year) for year, a, b in _years(start, end)}
    for t in data.transactions:
        if start <= t.value_date <= end:
            _charge(out[t.value_date.year], t, market, currency, crypto)
    facts = facts or FundFacts(market.session, market.portfolio_id)
    for row in out.values():
        _charge_mortgage(row, data, row.start, row.end, market, currency)
        parts = windows([data], row.start, row.end)
        row.average_value = average_value(parts, market, currency)
        _add_fund_fees(row, parts, market, facts, currency)
    return list(out.values())


def _add_fund_fees(
    row: Costs, parts: list[Window], market: Market, facts: FundFacts, currency: str
) -> None:
    found = fund_fees(parts, market, facts, currency)
    row.fund_fees, row.fund_fees_state = found.amount, found.state
    row.fund_fees_missing, row.fund_fees_unvalued = found.missing, found.unvalued


Window = tuple[AccountData, date, date]  # an account and the days of it that count


def windows(loaded: list[AccountData], start: date, end: date) -> list[Window]:
    """Each account's part of [start, end]: from its T to its last valued day."""
    out = []
    for d in loaded:
        first, last = max(start, d.start), min(end, d.last_day(end))
        if first <= last:
            out.append((d, first, last))
    return out


def same_day(day: date, year: int) -> date:
    """The same day and month in another year (29 February becomes the 28th)."""
    try:
        return day.replace(year=year)
    except ValueError:
        return day.replace(year=year, day=28)


def a_year_earlier(parts: list[Window]) -> list[Window]:
    """The same accounts over the same days of the previous year, each within the days it's
    known then: so this year to date and the same period last year count alike."""
    out = []
    for d, first, last in parts:
        earlier = windows([d], same_day(first, first.year - 1), same_day(last, last.year - 1))
        out.extend(earlier)
    return out


def costs_in(
    parts: list[Window], market: Market, currency: str = "ILS", facts: FundFacts | None = None
) -> Costs | None:
    """The costs of each account over its own window, with the estimated fund fees of the same
    days; None without any window."""
    if not parts:
        return None
    out = Costs(min(p[1] for p in parts), max(p[2] for p in parts))
    for d, first, last in parts:
        crypto = d.account.institution is Institution.KRAKEN
        for t in d.transactions:
            if first <= t.value_date <= last:
                _charge(out, t, market, currency, crypto)
        _charge_mortgage(out, d, first, last, market, currency)
    _add_fund_fees(
        out, parts, market, facts or FundFacts(market.session, market.portfolio_id), currency
    )
    return out


def scope_costs(
    loaded: list[AccountData],
    market: Market,
    start: date,
    end: date,
    currency: str = "ILS",
    facts: FundFacts | None = None,
) -> Costs | None:
    """The costs of the scope's accounts over [start, end], each within the days it's known
    (from its T to its last valued day); None when no account covers any of it."""
    return costs_in(windows(loaded, start, end), market, currency, facts)


LeftOut = tuple[int, date | None, date | None]  # an account left out, its first and last day


def left_out_entry(session: Session, d: AccountData, end: date) -> LeftOut | None:
    """An account that couldn't be computed, as what `left_out_by` needs; None when nothing was
    imported for it (it has nothing to be missing; a holdings report alone is something). The
    first day is T where the opening is known (also when the status fails), else unknown; the
    last is its last valued day."""
    imported = select(Import.id).where(
        Import.account_id == d.account.id, Import.status == ImportStatus.COMMITTED
    )
    if not d.transactions and session.scalar(imported.limit(1)) is None:
        return None
    opening = d.health.opening
    return d.account.id, None if opening is None else opening.start, d.last_day(end)


def unknown_after(session: Session, d: AccountData, end: date) -> LeftOut | None:
    """An account whose data is known only to a day before `end` (it counts in the total at an
    outdated value), as what `left_out_by` needs: its costs after that day are missing, up to its
    last row when everything has left it since (it has ended then)."""
    if d.known_to is None or d.known_to >= end:
        return None
    return d.account.id, d.known_to + timedelta(days=1), ended_on(session, d, end)


def left_out_by(left: list[LeftOut], start: date, end: date) -> frozenset[int]:
    """The accounts left out that overlap [start, end]: a period an account hadn't begun, or had
    already ended before, doesn't miss it. A day that isn't known may be any: it overlaps."""
    return frozenset(
        i for i, first, last in left
        if (first is None or first <= end) and (last is None or last >= start)
    )  # fmt: skip


def scope_years(
    loaded: list[AccountData],
    market: Market,
    end: date,
    currency: str = "ILS",
    facts: FundFacts | None = None,
    left: list[LeftOut] | None = None,
) -> list[YearCosts]:
    """The whole scope's costs for each calendar year from its first account's T through `end`
    (each account within the days it's known), with the average value of the same days."""
    if not loaded:
        return []
    facts = facts or FundFacts(market.session, market.portfolio_id)
    out: list[YearCosts] = []
    for year in range(min(d.start for d in loaded).year, end.year + 1):
        last = min(date(year, 12, 31), end)
        found = scope_costs(loaded, market, date(year, 1, 1), last, currency, facts)
        if found is not None:
            average = average_value(windows(loaded, found.start, found.end), market, currency)
            out.append(YearCosts(found.start, found.end, found.trading, found.account_fees,
                                 found.crypto, found.fund_fees, found.fund_fees_state,
                                 found.fund_fees_missing, found.fund_fees_unvalued,
                                 left_out_by(left or [], found.start, last),
                                 found.property_items, found.mortgage_interest,
                                 found.mortgage_fees, found.mortgage_partial, year=year,
                                 average_value=average))  # fmt: skip
    return out
