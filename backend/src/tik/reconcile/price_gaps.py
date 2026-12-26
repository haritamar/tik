"""Funds and bonds whose old prices are estimated or missing: the days a portfolio held an Israeli
mutual fund or a bond that tik priced between two known prices (`PriceTable._interpolate`), held
from a cost or a later price where nothing priced it before (`PriceTable._held`, old#444), or
couldn't price at all (which cuts its account's history, #39), for Data Health to suggest a
price file: from Maya for a fund (`tik.marketdata.maya`), from TASE's site for a bond
(`tik.marketdata.tase_history`). Reads the DB only."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

from sqlalchemy.orm import Session

from tik.analytics.flows import TRANSFERS, AccountData
from tik.analytics.known import checked
from tik.db.enums import SecurityKind
from tik.db.models import Account, Security
from tik.marketdata import tase_history
from tik.marketdata.kinds import priced_as_a_fund
from tik.marketdata.maya import history_range, maya_history_url
from tik.marketdata.prices import PriceError, known_not_a_fund, load_table
from tik.marketdata.tase import tase_number
from tik.reconcile.early_reports import early_cuts
from tik.reconcile.freshness import local_today
from tik.reconcile.rollback import ZERO

FUND_KINDS = (SecurityKind.MUTUAL_FUND, SecurityKind.MONEY_MARKET)


class Site(StrEnum):
    """Where a security's price history can be downloaded by hand."""

    MAYA = "maya"
    TASE = "tase"


@dataclass(frozen=True)
class FilePage:
    url: str
    start: date  # the dates to choose there
    end: date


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
    site: Site = Site.MAYA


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
    """A mutual fund by kind, or by what prices it: its own ticker is Funder, or it has prices from
    Funder or a Maya file (the kind may still be the default, ETF, until the rule next runs).
    Never what is known not to be a fund, nor a TASE number only by Funder being its default
    ticker: that one is asked about (`kind_questions`)."""
    if security.kind in FUND_KINDS:
        return True
    return not known_not_a_fund(security) and priced_as_a_fund(session, security)


def price_site(session: Session, security: Security) -> Site | None:
    """The site that has a price file for it: Maya for a fund, TASE's market site for a bond, both
    only with a TASE number (a broker's own number gets none)."""
    if tase_history.takes_file(security):
        return Site.TASE
    if priced_like_a_fund(session, security) and tase_number(security) is not None:
        return Site.MAYA
    return None


def file_page(site: Site, number: str, first: date, last: date, today: date) -> FilePage:
    """The page to download the file from, for a gap from `first` to `last`."""
    start, end = history_range(first, last, today)
    url = tase_history.history_url if site is Site.TASE else maya_history_url
    return FilePage(url(number, start, end), start, end)


def price_gaps(
    session: Session,
    portfolio_id: int,
    accounts: list[Account],
    today: date | None = None,
    only: int | None = None,
) -> list[PriceGap]:
    """Funds and bonds with a TASE number held on days whose price is estimated or missing, by
    name (with `only`, that security alone)."""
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
        if security is None or (site := price_site(session, security)) is None:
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
                                security.kind is SecurityKind.MONEY_MARKET, site))  # fmt: skip
    return sorted(out, key=lambda g: (g.name, g.security_id))
