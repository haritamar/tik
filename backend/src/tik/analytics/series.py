"""Value over time: positions x prices x FX at each date, with cumulative net contributions.
See docs/plan/10-analytics.md, "Positions and value series".

Computed from the DB on each call (no valuation cache yet; see the plan).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum

from tik.analytics.flows import (
    DAY,
    ZERO,
    AccountData,
    Flow,
    Transit,
    View,
    begins,
    cash_in_transit,
    position_value,
    scope_flows,
    scope_value,
    transits,
    with_securities,
)
from tik.analytics.known import has_begun, since
from tik.analytics.market import Market, MarketError
from tik.db.models import Transaction
from tik.reconcile.unreported import is_estimate


class Freq(StrEnum):
    DAY = "day"
    WEEK = "week"  # week ends (Sundays), and the last day
    MONTH = "month"  # month ends, and the last day


@dataclass(frozen=True)
class Point:
    day: date
    value: Decimal
    contributions: Decimal  # opening value plus net money in, through `day`


def month_end(day: date) -> date:
    following = date(day.year + day.month // 12, day.month % 12 + 1, 1)
    return following - DAY


def week_end(day: date) -> date:
    """The Sunday on or after `day` (ISO weeks run Monday to Sunday)."""
    return day + timedelta(days=6 - day.weekday())


def series_dates(start: date, end: date, freq: Freq) -> list[date]:
    if start > end:
        return []
    if freq is Freq.DAY:
        return [date.fromordinal(n) for n in range(start.toordinal(), end.toordinal() + 1)]
    step = week_end if freq is Freq.WEEK else month_end
    out = []
    day = step(start)
    while day < end:
        out.append(day)
        day = step(day + DAY)
    return [*out, end]


def value_series(
    loaded: list[AccountData],
    market: Market,
    start: date,
    end: date,
    freq: Freq = Freq.MONTH,
    currency: str = "ILS",
    security_id: int | None = None,
) -> list[Point]:
    """The scope's value at the end of each date from its first day (max(T, start)) to `end`.
    Contributions count each account's opening value when it joins, then the net flows in.

    After an account's last valued day its value moves only with the money moved in or out, and
    so do its contributions: it makes no gain then. One known only by its value (or valued only
    before `start`) joins with that value, as contributions."""
    if security_id is not None:
        return _security_series(loaded, market, start, end, freq, currency, security_id)
    loaded = [d for d in loaded if has_begun(d, end)]
    if not loaded:
        return []
    tails = {d.account.id: since(d, market, end, currency) for d in loaded}
    # Those with days of their own in the chart, and those that only bring their last value.
    valued = [d for d in loaded if d.history and d.last_day(end) >= max(d.start, start)]
    joined = begins(valued, start)
    brought = {d.account.id: max(tails[d.account.id].day, start) for d in loaded if d not in valued}
    joins = joined | brought
    flows = [f for f in scope_flows(valued, market, start, end, currency) if f.kind != "closing"]
    transit = cash_in_transit(valued, joined, end)
    # A confirmed transfer one side of which is after its account's last valued day: neither side
    # cancelled, so the money on its way is in the value and in the contributions alike.
    late = _late_transit(loaded, joins, brought, end, transit)

    def on_its_way(found: list[Transit], day: date) -> Decimal:
        return sum(
            (
                market.convert(t.amount, t.currency, day, currency)
                for t in found
                if t.out_day <= day < t.in_day
            ),
            ZERO,
        )

    out = []
    for day in series_dates(min(joins.values()), end, freq):
        value = on_its_way(transit, day)
        contributions = -sum((f.amount for f in flows if f.day <= day), ZERO)
        for d in loaded:
            tail = tails[d.account.id]
            if joins[d.account.id] > day:
                continue
            if day > tail.day or d.account.id in brought:
                value += tail.value(day)
                contributions += tail.value(day) if d.account.id in brought else tail.moved(day)
            else:
                value += position_value(market, d.position(day), day, currency)
        moving = on_its_way(late, day)
        out.append(Point(day, value + moving, contributions + moving))
    return out


def _late_transit(
    loaded: list[AccountData],
    joins: dict[int, date],
    brought: dict[int, date],
    end: date,
    ordinary: list[Transit],
) -> list[Transit]:
    """The confirmed cash pairs of the rows each account counts up to `end` (after its last
    valued day too), besides the `ordinary` ones."""
    rows: list[Transaction] = []
    for d in loaded:
        joined = joins[d.account.id]
        # what an account brings at its joining day already holds that day's rows
        first = joined + DAY if d.account.id in brought and joined <= d.last_day(end) else joined
        rows += [t for t in d.transactions if first <= t.value_date <= end and not is_estimate(t)]
    return [t for t in transits(rows) if t not in ordinary]


def _security_series(
    loaded: list[AccountData],
    market: Market,
    start: date,
    end: date,
    freq: Freq,
    currency: str,
    security_id: int,
) -> list[Point]:
    """One security's value and contributions across the accounts. An account known only to a day
    before it joins has no flows: what it held then joins as contributions, so it isn't a gain."""
    loaded = with_securities(loaded)
    joined = begins(loaded, start)
    if not joined or min(joined.values()) > end:
        return []
    flows = [
        f
        for f in scope_flows(loaded, market, start, end, currency, View.NET, security_id)
        if f.kind != "closing"
    ]
    days = series_dates(min(joined.values()), end, freq)
    for d in loaded:
        first = joined[d.account.id]
        if d.last_day(end) < first <= end:
            held = d.position(d.last_day(end))
            try:
                brought = position_value(market, held, first - DAY, currency, security_id)
            except MarketError:  # no rate yet: at its first point in the chart
                point = next(day for day in days if day >= first)
                brought = position_value(market, held, point, currency, security_id)
            flows.append(Flow(first, -brought, "opening", d.account.id))
    out = []
    for day in days:
        value = scope_value(loaded, market, day, currency, joined, security_id, transit=[])
        contributions = -sum((f.amount for f in flows if f.day <= day), ZERO)
        out.append(Point(day, value, contributions))
    return out
