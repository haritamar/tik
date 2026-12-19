"""How bumpy a scope's way was, beside how much it earned: volatility, the worst fall and the
Sharpe ratio. See docs/plan/10-analytics.md, "Risk".

All three come from the time-weighted growth at month ends, so money put in or taken out never
moves them. Ratios are floats, as in `returns`.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from tik.analytics.flows import (
    DAY,
    AccountData,
    AnalyticsError,
    Flow,
    SecurityScope,
    View,
    scope_flows,
    with_securities,
)
from tik.analytics.market import Market, MarketError
from tik.analytics.periods import Growth, chained_growth
from tik.analytics.series import month_end
from tik.db.enums import TransactionType
from tik.marketdata.risk_free import month_of
from tik.notes import Note, note_of
from tik.reconcile.unreported import TRACK_ESTIMATE

MIN_MONTHS = 24  # fewer whole months say little about how much something moves
MONTHS_PER_YEAR = 12
# Monthly returns that differ by less than this only differ by rounding.
STEADY = 1e-9


@dataclass(frozen=True)
class Fall:
    """The largest fall from a high to a later low, at month ends. `rate` is 0 or below; the two
    days are None when it never fell."""

    rate: float
    peak: date | None = None
    trough: date | None = None


@dataclass(frozen=True)
class Moves:
    volatility: float  # a year
    fall: Fall


@dataclass(frozen=True)
class Risk:
    start: date | None = None  # the first day with money in, and the last
    end: date | None = None
    months: int = 0  # whole months with something held throughout
    nominal: Moves | None = None
    real: Moves | None = None  # in shekels only, and where the price index covers the period
    sharpe: float | None = None  # the same nominal and real
    why: Note | None = None  # why there are no figures
    no_real: Note | None = None  # why there are none in real terms, in shekels
    no_sharpe: Note | None = None
    # The accounts in scope that no monthly return is known of, with why (a note by account id).
    left_out: tuple[tuple[int, Note], ...] = ()


def _month_ends(first: date, end: date) -> list[date]:
    """The month ends from `first` to `end`, both included."""
    out = []
    day = month_end(first)
    while day <= end:
        out.append(day)
        day = month_end(day + DAY)
    return out


def _too_short(months: int) -> Note:
    return Note(
        "risk_too_short",
        f"needs at least {MIN_MONTHS} whole months of returns, and there are {months}",
        months=months,
        needed=MIN_MONTHS,
    )


def _no_monthly(d: AccountData, start: date, end: date) -> Note | None:
    """Why how the account moved from month to month isn't known. A property's value follows an
    index. A pension's reports give the gain of a year or a quarter in one sum, booked on its last
    day: flat months and a jump, which would look like a rough year that never fell. The months
    after the latest report, estimated from the track's own monthly returns, don't."""
    if d.home is not None:
        said = "a property's value is an estimate that follows a price index"
        return Note("risk_property", f"{said}, so it has no risk figures")
    first, last = max(d.start, start), d.last_day(end)
    if any(
        t.type is TransactionType.FUND_RETURN
        and first <= t.value_date <= last
        and (t.raw_json or {}).get("estimate") != TRACK_ESTIMATE
        for t in d.transactions
    ):
        said = "its reports give the gain of a whole period in one sum, not month by month"
        return Note("risk_gain_in_one_sum", f"{said}, so it has no risk figures")
    return None


def monthly_returns(
    found: Growth, first: date, flows: Iterable[Flow], values: Mapping[date, Decimal]
) -> dict[date, float]:
    """The return of each whole month with something held at both its ends, by the month's last
    day. A month that began with nothing held counts when money came in on its first day and
    stayed (a late fee after a full sale doesn't). `values`: the scope's, on each flow day."""
    opened = {f.day for f in flows if f.kind != "closing" and f.amount < 0 and values.get(f.day)}
    out: dict[date, float] = {}
    level, invested = Decimal(1), False
    for day, mark in sorted(found.marks.items()):
        opens = day.replace(day=1)
        if opens >= first and (invested or opens in opened) and mark.invested and level > 0:
            out[day] = float(mark.level / level) - 1
        level, invested = mark.level, mark.invested
    return out


def worst_fall(points: Iterable[tuple[date, Decimal]]) -> Fall:
    """The largest fall from a point to a later one; the first such fall, from its last high."""
    worst = Fall(0.0)
    high: tuple[date, Decimal] | None = None
    for day, level in points:
        if high is None or level >= high[1]:
            high = day, level
        elif (rate := float(level / high[1]) - 1) < worst.rate:
            worst = Fall(rate, high[0], day)
    return worst


def volatility(returns: Iterable[float]) -> float:
    return statistics.stdev(returns) * math.sqrt(MONTHS_PER_YEAR)


def sharpe(returns: dict[date, float], market: Market, currency: str) -> float | Note:
    """The mean of each month's return less that month's risk-free rate, over how much it varies,
    a year. The rate is that of the currency the returns are in."""
    try:
        excess = [
            r - float(market.risk_free(currency, month_of(day))) / 100 / MONTHS_PER_YEAR
            for day, r in returns.items()
        ]
    except MarketError as e:
        return e.note
    spread = statistics.stdev(excess)
    if spread < STEADY:
        return Note("risk_steady", "its value moves as steadily as the risk-free rate")
    return statistics.fmean(excess) / spread * math.sqrt(MONTHS_PER_YEAR)


def period_risk(
    loaded: list[AccountData],
    market: Market,
    start: date,
    end: date,
    currency: str = "ILS",
    view: View = View.NET,
    security_id: SecurityScope = None,
) -> Risk | None:
    """The risk figures of the scope over the period `periods.period_return` covers, without the
    accounts that have no monthly returns (`_no_monthly`); None when it starts after `end`."""
    without: list[tuple[int, Note]] = []
    if security_id is None:
        without = [(d.account.id, w) for d in loaded if (w := _no_monthly(d, start, end))]
    skipped = {account_id for account_id, _ in without}
    loaded = [d for d in with_securities(loaded) if d.account.id not in skipped]
    left_out = tuple(without)
    if not loaded:
        return Risk(why=left_out[0][1], left_out=left_out) if left_out else None
    mark = market.mark()
    try:
        return _risk(loaded, market, start, end, currency, view, security_id, left_out)
    except (MarketError, AnalyticsError) as e:  # a month end that can't be valued
        market.forget_since(mark)
        return Risk(why=note_of(e), left_out=left_out)


def _risk(
    loaded: list[AccountData],
    market: Market,
    start: date,
    end: date,
    currency: str,
    view: View,
    security_id: SecurityScope,
    left_out: tuple[tuple[int, Note], ...],
) -> Risk | None:
    flows = scope_flows(loaded, market, start, end, currency, view, security_id)
    if not flows:
        return None
    end = max(f.day for f in flows if f.kind == "closing")
    first = min((f.day for f in flows if f.amount and f.kind != "closing"), default=None)
    if first is None:
        return Risk(why=_too_short(0), left_out=left_out)
    ends = _month_ends(first, end)
    whole = len(ends) - (1 if ends and first.day > 1 else 0)
    if whole < MIN_MONTHS:  # said without valuing every month
        return Risk(first, end, whole, why=_too_short(whole), left_out=left_out)
    values: dict[date, Decimal] = {}

    def growth(real: bool) -> Growth | None:
        return chained_growth(
            loaded, market, flows, currency, security_id, real, marks=ends, values=values
        )

    def moves(found: Growth, returns: dict[date, float]) -> Moves:
        assert found.level is not None
        points = [(first, Decimal(1)), *((d, m.level) for d, m in found.marks.items())]
        if end not in found.marks:
            points.append((end, found.level))
        return Moves(volatility(returns.values()), worst_fall(points))

    def usable(found: Growth | None) -> bool:
        return (
            found is not None
            and found.level is not None
            and all(m.level >= 0 for m in found.marks.values())
        )

    found = growth(False)
    if found is None or not usable(found):
        said = "it has no time-weighted return (nothing was invested, or its value was below zero)"
        return Risk(first, end, why=Note("risk_no_return", said), left_out=left_out)
    returns = monthly_returns(found, first, flows, values)
    if len(returns) < MIN_MONTHS:
        n = len(returns)
        return Risk(first, end, n, why=_too_short(n), left_out=left_out)
    real: Moves | None = None
    no_real: Note | None = None
    if currency == "ILS":  # the Israeli CPI deflates shekels
        try:
            deflated = growth(True)
            if deflated is not None and usable(deflated):
                real = moves(deflated, monthly_returns(deflated, first, flows, values))
        except MarketError as e:
            no_real = e.note
    ratio = sharpe(returns, market, currency)
    return Risk(
        start=first,
        end=end,
        months=len(returns),
        nominal=moves(found, returns),
        real=real,
        sharpe=None if isinstance(ratio, Note) else ratio,
        no_real=no_real,
        no_sharpe=ratio if isinstance(ratio, Note) else None,
        left_out=left_out,
    )
