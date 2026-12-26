"""Returns for a period: money-weighted (XIRR) and time-weighted, nominal and real; by calendar
year and by security. See docs/plan/10-analytics.md, "Period returns".

Rates are floats, as in `returns`.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.flows import (
    DAY,
    ZERO,
    AccountData,
    AnalyticsError,
    Flow,
    SecurityScope,
    View,
    begins,
    cash_in_transit,
    exact_from,
    position_value,
    scope_flows,
    scope_value,
    with_securities,
)
from tik.analytics.known import has_begun, holdings_at, scale_of, since
from tik.analytics.market import Market, MarketError
from tik.analytics.returns import DAYS_PER_YEAR, Return, deflate, on_real_days, when_paid, xirr
from tik.db.enums import SecurityKind
from tik.db.models import Security
from tik.notes import Note

# Rounding residue: cents of foreign cash left by FX conversions (health tolerates them down to
# `ROUNDING`, a cent) can leave an account's value a hair below or above zero. A step whose two
# ends are both under one unit of the reporting currency measures nothing, so TWR skips its
# growth rather than compound noise or fail on a negative sign.
DUST = Decimal(1)


@dataclass(frozen=True)
class PeriodReturn:
    start: date  # the first day with money in the period (the opening when it has a value)
    end: date
    partial: bool  # a calendar year the scope didn't cover in full
    mwr: Return
    twr: Return
    real_mwr: Return | None  # None outside shekels, or when CPI doesn't cover the period
    real_twr: Return | None
    inflation: float | None  # over the same days, for context
    # The day from which it is exact, when days before it are estimated from statements.
    exact_from: date | None = None
    no_real: Note | None = None  # why there are no real returns in shekels


@dataclass(frozen=True)
class Mark:
    """How far the scope had grown by the end of a day, and whether it held anything then."""

    level: Decimal
    invested: bool


@dataclass(frozen=True)
class Growth:
    """The growth of money left in the scope from its first day, chained between its flows."""

    first: date  # the first day of the computation
    end: date
    since: date | None = None  # the first day with money invested
    level: Decimal | None = None  # at the end, 1 being the start; None: no meaningful return
    marks: dict[date, Mark] = field(default_factory=dict)


def chained_growth(
    loaded: list[AccountData],
    market: Market,
    flows: list[Flow],
    currency: str,
    security_id: SecurityScope = None,
    real: bool = False,
    marks: Iterable[date] = (),
    values: dict[date, Decimal] | None = None,
) -> Growth | None:
    """Chain the growth between external flows, each value at the end of its day: from one
    flow day to the end of the day before the next, V(d - 1) / V(previous); then the flow day
    itself, (V(d) + out(d)) / (V(d - 1) + in(d)). Money in (an account's opening when it joins
    included) takes part in its day's move; money out leaves at the day's end, so selling
    everything still has a return. `real`: every amount in shekels of the period's end. `marks`:
    days to say how far it had grown by. `values` keeps the scope's nominal values, for another
    call over the same flows. None when nothing is valued."""
    ends = [f.day for f in flows if f.kind == "closing"]
    if not ends:
        return None
    end = max(ends)
    money_in: dict[date, Decimal] = defaultdict(Decimal)
    money_out: dict[date, Decimal] = defaultdict(Decimal)
    for f in flows:
        if f.kind == "closing":
            if f.day < end:  # an account valued only to an earlier day leaves then
                money_out[f.day] += f.amount
            continue
        if f.amount <= 0:
            money_in[f.day] -= f.amount
        else:
            money_out[f.day] += f.amount
    joined = {d.account.id: date.max for d in loaded}
    joined |= {f.account_id: f.day for f in flows if f.kind == "opening"}
    first = min(joined.values())
    wanted = {day for day in marks if first <= day <= end}

    transit = [] if security_id is not None else cash_in_transit(loaded, joined, end)
    known = {} if values is None else values

    def value(day: date) -> Decimal:
        if day not in known:
            known[day] = scope_value(
                loaded, market, day, currency, joined, security_id, end, transit
            )
        found = known[day]
        return found * market.inflation(day, end) if real and found else found

    def run(dust: bool) -> Growth | None:
        """None: no step measured anything (nothing invested, or all of it dust)."""
        growth, previous, valued = Decimal(1), ZERO, first - DAY
        since: date | None = None  # the first day with money invested
        last = ZERO  # the last step's end value with money out (its numerator)
        passed: dict[date, Mark] = {}

        def step(
            day: date, before: Decimal, inflow: Decimal, now: Decimal, outflow: Decimal
        ) -> bool:
            """One step from `before` to `now`, with money in at its start and out at its end."""
            nonlocal growth, since, last
            empty = before == 0 and now == 0
            if dust and abs(before + inflow) < DUST and abs(now) < DUST:
                empty = True  # rounding residue at both ends: no growth to measure
            if empty:
                # Nothing held before or after: money moving now (a dividend paid or tax charged
                # after a full sale) belongs to the last step.
                net = outflow - inflow
                if not net or (last <= 0 and dust and abs(net) < DUST):
                    return True  # nothing, or dust before any money was invested
                if last <= 0 or last + net <= 0:
                    return False  # money out of nothing, or more than there was: no return
                growth *= (last + net) / last
                last += net
                return True
            base = before + inflow
            if base <= 0:
                return False  # a negative value (cash below zero): no meaningful return
            growth *= (now + outflow) / base
            since = since or day
            last = now + outflow
            return True

        for day in sorted({*money_in, *money_out, *wanted, end}):
            flow_day = day in money_in or day in money_out
            if flow_day and day - DAY > valued:
                before = value(day - DAY)
                if not step(day - DAY, previous, ZERO, before, ZERO):
                    return Growth(first, end)
                previous = before
            moved = money_in.get(day) or money_out.get(day)
            scale = market.inflation(day, end) if real and moved else Decimal(1)
            now = value(day)
            if not step(day, previous, money_in.get(day, ZERO) * scale, now,
                        money_out.get(day, ZERO) * scale):  # fmt: skip
                return Growth(first, end)
            previous, valued = now, day
            if day in wanted:
                passed[day] = Mark(growth, abs(now) >= DUST if dust else now != 0)
        return None if since is None else Growth(first, end, since, growth, passed)

    # A scope that stayed under DUST throughout (a tiny position) is measured as it is.
    return run(True) or run(False) or Growth(first, end)


def twr(
    loaded: list[AccountData],
    market: Market,
    flows: list[Flow],
    currency: str,
    security_id: SecurityScope = None,
    real: bool = False,
    cumulative: bool = False,
) -> Return:
    """The time-weighted return: the growth `chained_growth` finds over the whole period."""
    found = chained_growth(loaded, market, flows, currency, security_id, real)
    if found is None:
        return Return(None, False, 0)
    if found.level is None or found.since is None:
        return Return(None, False, (found.end - found.first).days)
    # Annualized over the time money was invested, like XIRR over its nonzero flows.
    days = (found.end - found.since).days
    rate = float(found.level) - 1
    if days >= DAYS_PER_YEAR and not cumulative:
        return Return((1 + rate) ** (DAYS_PER_YEAR / days) - 1, True, days, rate)
    return Return(rate, False, days, rate)


def period_return(
    loaded: list[AccountData],
    market: Market,
    start: date,
    end: date,
    currency: str = "ILS",
    view: View = View.NET,
    security_id: SecurityScope = None,
    year: bool = False,
) -> PeriodReturn | None:
    """MWR and TWR from max(T, start) to `end`; None when the scope starts after `end`.
    `year`: a calendar year, whose return isn't annualized."""
    if security_id is not None:
        loaded = with_securities(loaded)
    flows = scope_flows(loaded, market, start, end, currency, view, security_id,
                        when_paid=not year)  # fmt: skip
    if not flows:
        return None
    # Accounts valued only to an earlier day (a pension's latest report) may end the period
    # before `end`.
    end = max(f.day for f in flows if f.kind == "closing")
    opening = min(f.day for f in flows if f.kind == "opening")
    # From the first money in (a security bought after T, an account empty at first).
    first = min((f.day for f in flows if f.amount and f.kind != "closing"), default=opening)
    # A single year has no value to start from before the purchase, so it keeps the purchase day.
    paid = flows if year else when_paid(flows, start)
    real_mwr = real_twr = None
    inflation = None
    no_real: Note | None = None
    try:
        inflation = float(market.inflation(first, end)) - 1
        if currency == "ILS":  # the Israeli CPI deflates shekels
            real_flows = flows if paid == flows else deflate(paid, market, end)
            real_mwr = on_real_days(xirr(deflate(flows, market, end), year), flows, real_flows)
            real_twr = twr(loaded, market, flows, currency, security_id, True, year)
    except MarketError as e:  # CPI doesn't cover the period
        no_real = e.note if currency == "ILS" else None
    return PeriodReturn(
        start=first,
        end=end,
        partial=year and (first != date(first.year, 1, 1) or end != date(end.year, 12, 31)),
        mwr=on_real_days(xirr(flows, year), flows, paid),
        twr=twr(loaded, market, flows, currency, security_id, cumulative=year),
        real_mwr=real_mwr,
        real_twr=real_twr,
        inflation=inflation,
        exact_from=exact_from(loaded, first, end, security_id),
        no_real=no_real,
    )


@dataclass(frozen=True)
class Change:
    """How a scope's value changed from `start` to `end`: the money put in, and the rest."""

    start: date  # the period's first day
    end: date  # the last day valued (earlier than asked when every account ends earlier)
    opening: Decimal  # the value at the start (accounts already there)
    deposits: Decimal  # net money in; an account joining later brings its value in
    gain: Decimal  # the rest: closing - opening - deposits
    closing: Decimal
    exact_from: date | None = None  # as `PeriodReturn.exact_from`


def change(
    loaded: list[AccountData],
    market: Market,
    start: date,
    end: date,
    currency: str = "ILS",
    view: View = View.NET,
) -> Change | None:
    """The change over [start, end], split into deposits and gain; None when nothing is
    valued in it. `closing` is the scope's value at `end`: money moved after an account's last
    valued day is in it and in the deposits alike, and an account valued only before `start` is
    in `opening` and `closing` at that value, so neither is a gain."""
    flows = scope_flows([d for d in loaded if d.history], market, start, end, currency, view)
    brought = [d for d in loaded if not d.history and d.last_day(end) >= start]
    if not flows and not brought:
        return None
    opening = -sum((f.amount for f in flows if f.kind == "opening" and f.day == start), ZERO)
    deposits = -sum(
        (
            f.amount
            for f in flows
            if f.kind != "closing" and not (f.kind == "opening" and f.day == start)
        ),
        ZERO,
    )
    closing = sum((f.amount for f in flows if f.kind == "closing"), ZERO)
    days = [f.day for f in flows if f.kind == "closing"]
    computed = {f.account_id for f in flows}
    for d in loaded:
        if not has_begun(d, end):
            continue
        tail = since(d, market, end, currency)
        days += [day for day, _ in tail.steps]
        if d.account.id in computed:
            moved = tail.moved(end)
            deposits += moved
            closing += moved
            continue
        if tail.day >= start:  # it joins with its value, like any account joining later
            days.append(tail.day)
            deposits += tail.value(end)
        else:
            before = tail.value(start - DAY)
            opening += before
            deposits += tail.value(end) - before
        closing += tail.value(end)
    last = max(days)
    exact = exact_from(loaded, start, end)
    return Change(start, last, opening, deposits, closing - opening - deposits, closing, exact)


def by_year(
    loaded: list[AccountData],
    market: Market,
    end: date,
    currency: str = "ILS",
    view: View = View.NET,
    security_id: SecurityScope = None,
) -> list[PeriodReturn]:
    """Each calendar year from the scope's first year through `end` (the last one to date)."""
    joined = begins(loaded if security_id is None else with_securities(loaded), date.min)
    if not joined:
        return []
    out = []
    for year in range(min(joined.values()).year, end.year + 1):
        last = min(date(year, 12, 31), end)
        found = period_return(
            loaded, market, date(year, 1, 1), last, currency, view, security_id, year=True
        )
        if found is not None:
            out.append(found)
    return out


def held_securities(
    session: Session, loaded: list[AccountData], start: date, end: date
) -> list[int]:
    """Securities the scope held or traded from max(T, start) to `end`, cash lines aside. An
    account valued only to a day before `start` still counts with what it held then."""
    joined = begins(loaded, start)
    ids: set[int] = set()
    for d in loaded:
        begin, last = joined[d.account.id], d.last_day(end)
        if begin > last:
            if has_begun(d, end):
                ids |= set(d.position(last).quantities)
            continue
        ids |= set(d.position(begin - DAY).quantities) | set(d.position(last).quantities)
        ids |= {t.security_id for t in d.transactions
                if t.security_id is not None and begin <= t.value_date <= last}  # fmt: skip
    found = session.scalars(select(Security).where(Security.id.in_(ids)).order_by(Security.id))
    return [s.id for s in found if s.kind is not SecurityKind.CASH]


def by_security(
    session: Session,
    loaded: list[AccountData],
    market: Market,
    start: date,
    end: date,
    currency: str = "ILS",
    view: View = View.NET,
) -> list[tuple[int, PeriodReturn]]:
    """Each security's return across the scope's accounts, before account fees."""
    out = []
    for security_id in held_securities(session, loaded, start, end):
        found = period_return(loaded, market, start, end, currency, view, security_id)
        if found is not None:
            out.append((security_id, found))
    return out


@dataclass(frozen=True)
class TagGroup:
    """A portfolio tag and the securities it labels (any security, held or not)."""

    id: int
    name: str
    security_ids: frozenset[int]


@dataclass(frozen=True)
class TagReturn:
    """One row of the by-tag view. `kind`: a "tag", "untagged" (held securities in no tag),
    "property" (the properties, whose returns are their accounts') or "cash" (the scope's cash and
    fees: what the securities leave of its value, not split among tags, so it has no return)."""

    kind: str
    tag_id: int | None
    name: str
    value: Decimal  # at the end of the period
    period: PeriodReturn | None
    security_ids: tuple[int, ...]


def by_tag(
    session: Session,
    loaded: list[AccountData],
    market: Market,
    start: date,
    end: date,
    tags: list[TagGroup],
    currency: str = "ILS",
    view: View = View.NET,
    on_error: Callable[[Exception], None] | None = None,
) -> list[TagReturn]:
    """Each tag's value and return across the scope's accounts (per-security flows, before
    account fees), for the tags with a security held or traded in the scope; then the held
    securities in no tag, the properties, and the cash line. A security in two tags counts in
    both. A row that can't be computed (a price missing) goes to `on_error` and is left out, if
    given; then so does the cash line, which needs every security valued. The values are those of
    Allocation: an account valued only to an earlier day counts at its value then, and the money
    moved since scales its holdings."""
    if not loaded:
        return []
    held = held_securities(session, loaded, start, end)
    counted = [d for d in loaded if has_begun(d, end)]

    def now_to_then(d: AccountData) -> Decimal:
        """What to multiply an account's holdings on its last valued day by."""
        mark = market.mark()
        try:
            tail = since(d, market, end, currency)
            return scale_of(tail, holdings_at(d, market, tail.day, currency), end)
        except MarketError:
            market.forget_since(mark)
            return Decimal(1)  # the cash line fails for it below; other securities don't

    def worth(d: AccountData, ids: frozenset[int]) -> Decimal:
        last = d.last_day(end)
        found = position_value(market, d.position(last), last, currency, ids)
        # Scaled within the row that uses it, so a row that fails forgets the scale's prices too.
        return found * now_to_then(d) if found and last < end else found

    def value(ids: frozenset[int] | None) -> Decimal:
        if ids is None:  # the whole scope (no cash is on its way at the end itself)
            return sum((since(d, market, end, currency).value(end) for d in counted), ZERO)
        return sum((worth(d, ids) for d in counted), ZERO)

    homes = [d for d in counted if d.home is not None]
    counted = [d for d in counted if d.home is None]

    def row(kind: str, tag_id: int | None, name: str, ids: list[int]) -> TagReturn:
        found = frozenset(ids)
        return TagReturn(
            kind,
            tag_id,
            name,
            value(found),
            period_return(loaded, market, start, end, currency, view, found),
            tuple(sorted(found)),
        )

    out: list[TagReturn] = []

    def add(kind: str, tag_id: int | None, name: str, ids: list[int]) -> None:
        mark = market.mark()
        try:
            out.append(row(kind, tag_id, name, ids))
        except (MarketError, AnalyticsError) as e:
            market.forget_since(mark)
            if on_error is None:
                raise
            on_error(e)

    for tag in tags:
        if ids := [s for s in held if s in tag.security_ids]:
            add("tag", tag.id, tag.name, ids)
    tagged = {s for tag in tags for s in tag.security_ids}
    if untagged := [s for s in held if s not in tagged]:
        add("untagged", None, "", untagged)
    if homes:
        worth_now: list[Decimal] = []
        for d in homes:
            mark = market.mark()
            try:
                worth_now.append(since(d, market, end, currency).value(end))
            except MarketError as e:  # the others still count
                market.forget_since(mark)
                if on_error is None:
                    raise
                on_error(e)
        if worth_now:
            out.append(TagReturn("property", None, "", sum(worth_now, ZERO), None, ()))
        if not counted:
            return out
    mark = market.mark()
    try:
        rest = value(None) - value(frozenset(held))
    except (MarketError, AnalyticsError):
        market.forget_since(mark)
        if on_error is None:
            raise
        return out  # the rows above already reported what can't be valued
    out.append(TagReturn("cash", None, "", rest, None, ()))
    return out
