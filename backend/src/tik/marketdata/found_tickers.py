"""Finding a Yahoo ticker for a foreign security bought through Otsar (old#547). Otsar's reports
name such a security by a number of its own and carry no ticker, so prices came only from the
reports and no fee came from Yahoo. See docs/plan/08-market-data.md, "Prices" (found tickers).

The refresh job tries two routes, for each held security in a foreign currency that has no ticker
by any other means (its own, the catalog's, a holdings report's) and isn't known as a bond
(`foreign_bonds.py` looks first), at most once a week:

1. its ISIN (its own, else the one that the import records of every portfolio holding it state,
   `stated_isin.py`: a ticker is seen by all of them), searched on Yahoo (`yfinance.Search`):
   listings in Tel Aviv (`.TA`) and Singapore (`.SG`) are dropped, and exactly one of the first
   few remaining must be quoted in the security's currency with prices (two or more: ambiguous,
   the route finds nothing);
2. Otsar's own symbol, when it looks like a ticker (one to five capital letters) and the security
   is in an Otsar account: a US listing, as is. The name is never read: Otsar cuts it short.

A candidate is accepted only when its closes match the security's holdings report prices on the
last few report days to within 2%, split-adjustment undone and agorot or pence read as hundredths.
Nothing matching: nothing stored, the Data question "What is NAME's ticker?" asks the user. The
ticker is stored as `Security.found_ticker`, a default below a ticker a report names and below
anything the user sets; the ordinary refresh then prices it and checks its closes against the
reports like any default ticker. A failing search never fails the refresh.

Nobody chose a found ticker, so when every holding portfolio's reports later refuse its prices,
the refresh drops it (`drop_found_ticker`, old#566): what it brought goes as when a ticker is set,
the Data question comes back, and the symbol is never found again for that security.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.access import is_invented
from tik.db.enums import FetchStatus, Institution, PriceUnit, SecurityKind
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    MarketdataFetch,
    Portfolio,
    Security,
    Transaction,
)
from tik.marketdata import prices
from tik.marketdata.report_tickers import default_ticker
from tik.marketdata.splits import split_factor
from tik.marketdata.stated_isin import holders_of, isin_of
from tik.notes import Note

if TYPE_CHECKING:
    from tik.marketdata.refresh import History, Quotes, RefreshReport

# A query (an ISIN) -> Yahoo's symbols for it, best first.
Search = Callable[[str], list[str]]

SOURCE = "ticker_search"
REFUSED = "ticker_refused"  # a found ticker the reports refused: key the security's id and symbol
WEEK_DAYS = 7
MAX_CANDIDATES = 5  # each listing asked is two Yahoo requests (closes, splits)
REPORT_DAYS = 3  # the latest report days compared
LOOKBACK_DAYS = 3  # a report day without a close takes the latest one this many days before
TOLERANCE = Decimal("0.02")
EXCLUDED_SUFFIXES = (".TA", ".SG")  # Tel Aviv: the number is not foreign; Singapore: other units
TICKER_SHAPE = re.compile(r"^[A-Z]{1,5}$")


def yahoo_search(query: str) -> list[str]:  # pragma: no cover - network
    import yfinance  # heavy; only the refresh job needs it

    found = yfinance.Search(query, max_results=15).quotes
    return [str(q["symbol"]) for q in found if q.get("symbol")]


def _eligible(session: Session, security: Security) -> bool:
    return (
        security.price_unit is not PriceUnit.CRYPTO
        and security.kind
        not in (SecurityKind.CASH, SecurityKind.BOND)  # Yahoo has no foreign bonds
        and security.currency is not None
        and security.currency != "ILS"
        and default_ticker(session, security) is None
    )


def _isin(session: Session, security: Security) -> str | None:
    """The ISIN to search by. From the records only when every portfolio that holds the security
    states it: the others would learn it from the ticker."""
    return security.isin or isin_of(session, security, holders_of(session, security))


def _key(security: Security, isin: str | None) -> str:
    """The fetch-log key of a search: a new ISIN or symbol (a later import adds one) is searched
    without waiting for the week to pass. Hashed: the key column holds 64 characters, and Otsar's
    symbol column can hold a long description."""
    digest = hashlib.sha256(f"{isin or ''}|{security.symbol or ''}".encode()).hexdigest()
    return f"{security.id}|{digest[:16]}"


def _refused_key(security: Security, symbol: str) -> str:
    key = f"{security.id}|{symbol}"
    if len(key) <= 64:
        return key
    return f"{security.id}|{hashlib.sha256(symbol.encode()).hexdigest()[:16]}"


def _refused(session: Session, security: Security, symbols: list[str]) -> set[str]:
    """The symbols among `symbols` once found for the security and later refused."""
    keys = {_refused_key(security, s): s for s in symbols}
    if not keys:
        return set()
    logged = session.scalars(
        select(MarketdataFetch.key).where(
            MarketdataFetch.source == REFUSED, MarketdataFetch.key.in_(list(keys))
        )
    )
    return {keys[k] for k in logged}


def is_found(session: Session, security: Security, ticker: str) -> bool:
    """Whether the security is priced by its found ticker, `ticker` (nothing outranks it)."""
    from tik.marketdata.edit import ticker_origin

    return security.found_ticker == ticker and ticker_origin(session, security) == (ticker, "found")


def drop_found_ticker(session: Session, security: Security, today: date) -> None:
    """Clear a found ticker every holding portfolio's reports refuse: its Yahoo prices, splits,
    fee and asset mix go as when a ticker is set, and the refusal is logged so the search never
    finds that symbol again for this security. Doesn't commit."""
    from tik.marketdata.edit import replace_ticker
    from tik.marketdata.refresh import _log

    symbol = security.found_ticker
    assert symbol is not None  # called once `is_found` said so
    # Closes another ticker brought (one a report named for a while) aren't what was refused.
    others = security.priced_ticker not in (None, symbol)
    replace_ticker(
        session, security, lambda: setattr(security, "found_ticker", None), keep_prices=others
    )
    _log(session, REFUSED, _refused_key(security, symbol), (today, today), 0, FetchStatus.ERROR,
         "its prices don't match the reports")  # fmt: skip


def _searched_lately(session: Session, key: str, today: date) -> bool:
    return session.scalar(
        select(MarketdataFetch.id).where(
            MarketdataFetch.source == SOURCE,
            MarketdataFetch.key == key,
            MarketdataFetch.range_to >= today - timedelta(days=WEEK_DAYS - 1),
        ).limit(1)
    ) is not None  # fmt: skip


def _in_otsar_account(session: Session, security: Security) -> bool:
    for model in (Transaction, HoldingsSnapshot):
        if session.scalar(
            select(model.id)
            .join(Account, Account.id == model.account_id)
            .where(model.security_id == security.id, Account.institution == Institution.OTSAR)
            .limit(1)
        ) is not None:  # fmt: skip
            return True
    return False


def report_prices(session: Session, security: Security) -> list[tuple[date, Decimal]]:
    """The security's holdings report prices (per unit, major units) on its latest few report
    days, from every portfolio: only a ticker comes out of the check, no figure of anyone's. Not
    from the demo, whose prices may be invented."""
    demo = select(Account.id).join(Portfolio).where(is_invented())
    rows = [
        (h.as_of, prices.in_major(h.price, h.price_unit or security.price_unit))
        for h in session.scalars(
            select(HoldingsSnapshot).where(
                HoldingsSnapshot.security_id == security.id,
                HoldingsSnapshot.account_id.not_in(demo),
            )
        )
        if h.price is not None and h.price > 0
    ]
    days = sorted({d for d, _ in rows}, reverse=True)[:REPORT_DAYS]
    return sorted(r for r in rows if r[0] in days)


def verify(security: Security, quotes: Quotes, reports: list[tuple[date, Decimal]]) -> bool:
    """At least one report day has a close (that day's, else the latest within a few days
    before), and every such day is within 2% of the report price as traded."""
    _, unit = prices.source_unit("", quotes.currency)
    splits = list(quotes.splits.items())
    compared = 0
    for day, price in reports:
        near = [d for d in quotes.closes if day - timedelta(days=LOOKBACK_DAYS) <= d <= day]
        if not near:
            continue
        when = max(near)
        close = quotes.closes[when] * split_factor(when, splits)
        if unit is PriceUnit.AGOROT:
            close /= 100
        compared += 1
        if abs(close / price - 1) > TOLERANCE:
            return False
    return compared > 0


def _candidates(
    session: Session, security: Security, isin: str | None, search: Search
) -> list[tuple[str, bool]]:
    """(symbol, must be the only one of its route) in the order tried; the second route's
    symbol is a single candidate. A symbol the reports once refused for it is left out."""
    listed: list[str] = []
    if isin:
        listed = [s for s in search(isin) if not s.upper().endswith(EXCLUDED_SUFFIXES)]
    symbol = security.symbol or ""
    own = TICKER_SHAPE.match(symbol) is not None and _in_otsar_account(session, security)
    refused = _refused(session, security, listed + ([symbol] if own else []))
    out = [(s, True) for s in listed if s not in refused][:MAX_CANDIDATES]
    if own and symbol not in refused:
        out.append((symbol, False))
    return out


def _quoted_like(security: Security, symbol: str, quotes: Quotes) -> bool:
    currency, _ = prices.source_unit(symbol, quotes.currency)
    return bool(quotes.closes) and currency == security.currency


def _find(
    session: Session,
    security: Security,
    isin: str | None,
    reports: list[tuple[date, Decimal]],
    history: History,
    search: Search,
) -> str | None:
    start = min(d for d, _ in reports) - timedelta(days=LOOKBACK_DAYS + 2)
    end = max(d for d, _ in reports)
    candidates = _candidates(session, security, isin, search)
    by_isin = [s for s, from_isin in candidates if from_isin]
    own = [s for s, from_isin in candidates if not from_isin]
    for route in (by_isin, own):
        listings = []
        for symbol in route:
            quotes = history(symbol, start, end)
            if _quoted_like(security, symbol, quotes):
                listings.append((symbol, quotes))
        if len(listings) == 1 and verify(security, listings[0][1], reports):
            return listings[0][0]
    return None


def find_tickers(
    session: Session,
    securities: list[Security],
    today: date,
    report: RefreshReport,
    history: History,
    search: Search,
) -> None:
    """Find and store a ticker for each eligible security (see the module's docstring). Commits
    after each, so no write lock is held over the network."""
    from tik.marketdata.refresh import _commit, _describe, _log

    for security in securities:
        if not _eligible(session, security):
            continue
        isin = _isin(session, security)
        key, span = _key(security, isin), (today, today)
        if _searched_lately(session, key, today):
            continue
        reports = report_prices(session, security)
        if not reports:
            continue  # nothing to check a ticker against: tried again once a report comes
        try:
            symbol = _find(session, security, isin, reports, history, search)
        except Exception as e:  # never fails the refresh; asked again in a week
            _log(session, SOURCE, key, span, 0, FetchStatus.ERROR, _describe(e))
        else:
            if symbol is None:
                _log(session, SOURCE, key, span, 0, FetchStatus.EMPTY)
            else:
                security.found_ticker = symbol
                _log(session, SOURCE, key, span, 1, FetchStatus.OK)
                report.about(security, Note(
                    "ticker_found",
                    f"Found its ticker {symbol} and checked it against a holdings report",
                    ticker=symbol,
                ))  # fmt: skip
        _commit(session, report)
