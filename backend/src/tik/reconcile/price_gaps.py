"""Funds whose old prices are estimated or missing: the days a portfolio held an Israeli mutual fund
that tik priced between two known prices (`PriceTable._interpolate`), held from a cost or a later
price where nothing priced it before (`PriceTable._held`, old#444), or couldn't price at all (which
cuts its account's history, #39), for Data Health to suggest a Maya price file (see
`tik.marketdata.maya`). Reads the DB only."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.flows import TRANSFERS, AccountData
from tik.analytics.known import checked
from tik.db.enums import PriceSource, SecurityKind
from tik.db.models import Account, Price, Security
from tik.marketdata.funder import FUNDER
from tik.marketdata.prices import PriceError, load_table, ticker_for
from tik.marketdata.tase import tase_number
from tik.reconcile.early_reports import early_cuts
from tik.reconcile.freshness import local_today
from tik.reconcile.rollback import ZERO

FUND_KINDS = (SecurityKind.MUTUAL_FUND, SecurityKind.MONEY_MARKET)


@dataclass(frozen=True)
class PriceGap:
    security_id: int
    name: str
    tase_number: str
    days: int  # held days whose price is estimated (`PriceQuote.estimated`) or missing
    first: date
    last: date
    # Of `days`, those with no price at all (no figure can count them), the first and the last.
    missing: int = 0
    missing_first: date | None = None
    missing_last: date | None = None
    # A money-market fund: its value moves slowly (it tracks the Bank of Israel rate), so the
    # file is worth adding but not urgent.
    money_market: bool = False


def held_days(data: AccountData, today: date, needed: bool = False) -> dict[int, set[date]]:
    """Per security, the days the account held it: from the day it came in (for an opening
    position the day before, whose close values it) to the day it left, or today. With `needed`,
    only the days no figure can do without its price: those that end with units of it, and those
    of a transfer, whose units are a flow at that day's price."""
    opening = data.health.opening
    if opening is None or data.health.status == "fail":
        return {}
    end = data.last_day(today)
    quantities = dict(opening.quantities)
    since: dict[int, date] = {
        s: opening.start - timedelta(days=1) for s, q in quantities.items() if q > ZERO
    }
    held: dict[int, set[date]] = defaultdict(set)

    def close(security: int, until: date) -> None:
        day = since.pop(security)
        while day <= until:
            held[security].add(day)
            day += timedelta(days=1)

    for t in data.transactions:
        if t.security_id is None or not t.quantity or t.value_date < opening.start:
            continue
        s = t.security_id
        if needed and t.type in TRANSFERS and t.value_date <= end:
            held[s].add(t.value_date)
        before = quantities.get(s, ZERO)
        quantities[s] = before + t.quantity
        if before <= ZERO < quantities[s]:
            since[s] = t.value_date
        elif before > ZERO >= quantities[s] and s in since:
            left = t.value_date - timedelta(days=1) if needed else t.value_date
            close(s, min(left, end))
    for s in list(since):
        close(s, end)
    return held


def priced_like_a_fund(session: Session, security: Security) -> bool:
    """A mutual fund by kind, or by how it is priced: a TASE security that gets its prices from
    Funder (the kind is only a default, ETF, until the portfolio or a report says otherwise).
    Never a bond: Maya has no fund page for it."""
    if security.kind in FUND_KINDS:
        return True
    if security.kind is SecurityKind.BOND:
        return False
    if ticker_for(security) == FUNDER:
        return True
    stored = select(Price.security_id).where(
        Price.security_id == security.id, Price.source == PriceSource.FUNDER
    )
    return session.scalar(stored.limit(1)) is not None


def takes_price_file(session: Session, security: Security) -> bool:
    """Whether Maya has a price file for it: a fund with a TASE number (a broker's own number gets
    none)."""
    return priced_like_a_fund(session, security) and tase_number(security) is not None


def price_gaps(
    session: Session,
    portfolio_id: int,
    accounts: list[Account],
    today: date | None = None,
    only: int | None = None,
) -> list[PriceGap]:
    """Funds with a TASE number held on days whose price is estimated or missing, by name (with
    `only`, that security alone)."""
    today = today or local_today()
    held: dict[int, set[date]] = defaultdict(set)
    needed: dict[int, set[date]] = defaultdict(set)
    for account in accounts:
        data = checked(session, account)  # the data the figures count, also when a check fails
        if data is None:
            continue
        for sid, days in held_days(data, today).items():
            held[sid] |= days
        for sid, days in held_days(data, today, needed=True).items():
            needed[sid] |= days
    out = []
    cuts = early_cuts(session, portfolio_id)
    for security_id, days in held.items():
        if only is not None and security_id != only:
            continue
        security = session.get(Security, security_id)
        if security is None or not takes_price_file(session, security):
            continue
        table = load_table(session, security, portfolio_id, cuts)
        wanted: list[date] = []
        missing: list[date] = []
        for day in sorted(days):
            try:
                if table.quote(day).estimated:
                    wanted.append(day)
            except PriceError:
                if day in needed[security_id]:
                    wanted.append(day)
                    missing.append(day)
        if wanted:
            out.append(PriceGap(security.id, security.name, security.tase_number or "",
                                len(wanted), wanted[0], wanted[-1], len(missing),
                                missing[0] if missing else None, missing[-1] if missing else None,
                                security.kind is SecurityKind.MONEY_MARKET))  # fmt: skip
    return sorted(out, key=lambda g: (g.name, g.security_id))
