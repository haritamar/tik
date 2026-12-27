"""The market data refresh job: the only code that calls external sources. See
docs/plan/08-market-data.md, "Market data" (caching rules).

Each source is asked only for what is missing since its last stored value. Fetched values are
final: they are inserted, never overwritten (but for house-price indices, which are revised:
`house_index.py`), and a failure stores nothing. Every attempt is logged in marketdata_fetches.
"""

from __future__ import annotations

import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
import warnings
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import certifi
from sqlalchemy import Select, delete, func, select, true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik.access import demo_ids
from tik.config import tasks_in_process
from tik.db.enums import (
    FeeSource,
    FetchStatus,
    FxSource,
    ImportStatus,
    PriceSource,
    PriceUnit,
    ReportKind,
    SecurityKind,
    SplitSource,
    TransactionType,
)
from tik.db.models import (
    Account,
    Cpi,
    FundExposure,
    FundFee,
    FxRate,
    HoldingsSnapshot,
    Import,
    MarketdataFetch,
    Price,
    PriceFile,
    PropertyValue,
    Security,
    SecuritySplit,
    Transaction,
)
from tik.demo.catalog import INVENTED
from tik.ingest.queue import mark_no_rate_previews_due
from tik.marketdata import cpi, funder, fx, prices, splits
from tik.marketdata.edit import forget_prices, has_fetched_prices
from tik.marketdata.failure import MISMATCH, reason_of
from tik.marketdata.foreign_bonds import Post, find_bonds, http_post
from tik.marketdata.found_tickers import (
    Search,
    drop_found_ticker,
    find_tickers,
    is_found,
    yahoo_search,
)
from tik.marketdata.house_index import refresh_house_index
from tik.marketdata.kinds import reclassify
from tik.marketdata.other_listings import PLACES, OtherListing, other_listings, tracks
from tik.marketdata.report_tickers import default_ticker
from tik.marketdata.risk_free import refresh_risk_free
from tik.marketdata.splits import parse_splits
from tik.marketdata.tase import tase_number
from tik.marketdata.yahoo_http import HttpStatusError
from tik.marketdata.yahoo_mix import MixFetch, refresh_mix, yahoo_asset_classes
from tik.marketdata.yahoo_ter import TerFetch, refresh_ter, yahoo_expense_ratio
from tik.notes import Note
from tik.reconcile.early_reports import Cut, early_cuts, is_early, not_early

Get = Callable[[str], str]

# How a refresh's result reads in the UI: something done, something to look at, something broken.
INFO, WARNING, FAILURE = "info", "warning", "failure"
# The provider codes the UI names a source by (never a ticker).
PROVIDERS = {PriceSource.YFINANCE: "yahoo", PriceSource.FUNDER: "funder",
             PriceSource.GSHEET: "google", PriceSource.MAYA_FILE: "maya_file",
             PriceSource.TASE_FILE: "tase_file",
             PriceSource.OTHER_LISTING: "other_listing"}  # fmt: skip


BOND_PAGE = "bond"  # a note's `page`: Funder's prices from a bond's page, not a fund's


@dataclass(frozen=True)
class Quotes:
    """Daily closes for a symbol, and the currency Yahoo quotes them in ("ILA" is agorot)."""

    closes: dict[date, Decimal]
    currency: str | None = None
    # Yahoo's split events, all of them (not only the range's): the first day at the new terms
    # -> new units per old unit. Yahoo's closes are adjusted for them.
    splits: dict[date, Decimal] = field(default_factory=dict)
    # False when Yahoo has no history to list the splits from (a bond: only its latest day), so
    # a split missing from `splits` says nothing.
    splits_known: bool = True
    # A day whose trading may not be over, when Yahoo has only the latest days: its close would
    # never be corrected, since a later request can't give that day again.
    unfinished: date | None = None


# yfinance closes for a symbol between two dates (inclusive)
History = Callable[[str, date, date], Quotes]

TIMEOUT_SECONDS = 30
FX_LOOKBACK_DAYS = 10  # rates from a little before the first transaction, for weekends


class _NoRedirect(urllib.request.HTTPRedirectHandler):  # pragma: no cover - network
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None  # urllib then raises HTTPError with the 3xx code


def http_get(url: str, timeout: float = TIMEOUT_SECONDS) -> str:  # pragma: no cover - network
    """The body at `url`. A redirect is an HTTPError: no source tik reads redirects, and
    Funder answers an unknown fund with a redirect to its 404 page."""
    # certifi's CA bundle: some system stores lack the root the Bank of Israel chains to.
    context = ssl.create_default_context(cafile=certifi.where())
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context), _NoRedirect()
    )
    request = urllib.request.Request(url, headers={"User-Agent": "tik"})
    with opener.open(request, timeout=timeout) as response:
        body: bytes = response.read()
    return body.decode("utf-8-sig")


def yahoo_has_nothing(e: Exception) -> bool:
    """Yahoo has no prices for the ticker in the range (or no such ticker), as opposed to a
    failure such as a network error, an outage page or a rate limit. Judged from the exception
    alone: yfinance reports a 4xx or 5xx answer with chart-shaped JSON as missing prices too, so
    the caller looks at the HTTP status first (`yahoo_http.error_status`) and only a 404 or a
    200 can be "nothing"."""
    from yfinance import exceptions as yfe

    missing = (yfe.YFPricesMissingError, yfe.YFTzMissingError, yfe.YFTickerMissingError)
    status = getattr(getattr(e, "response", None), "status_code", None)
    return isinstance(e, missing) or status == 404  # an unknown ticker is a 404


# By this hour, in the exchange's time, Yahoo (15-20 minutes late) has the day's last trade: Tel
# Aviv, London and Xetra stop by about 17:40, New York at 16:00.
TRADING_OVER = 18


def _unfinished(stamps: Iterable[datetime], now: datetime) -> date | None:
    """The newest of a ticker's days (at midnight in its exchange's time) if it is today there and
    trading may still go on."""
    newest = max(stamps, default=None)
    if newest is None:
        return None
    there = now.astimezone(newest.tzinfo)
    return newest.date() if newest.date() == there.date() and there.hour < TRADING_OVER else None


def _now() -> datetime:
    return datetime.now(UTC)


def yfinance_history(symbol: str, start: date, end: date) -> Quotes:
    import yfinance  # heavy; only the refresh job needs it
    from yfinance.exceptions import YFInvalidPeriodError

    from tik.marketdata import yahoo_http

    # yfinance logs failures and returns an empty frame by default, which would make an outage
    # look like a ticker without prices.
    yfinance.config.debug.hide_exceptions = False
    client = yahoo_http.session()  # remembers Yahoo's HTTP status, which yfinance hides
    yahoo_http.forget(client)
    yahoo_http.clear_cache()  # yfinance would keep an earlier failure's answer for this ticker
    with warnings.catch_warnings():  # yfinance's own pandas deprecations
        warnings.filterwarnings("ignore", message="The inplace keyword")
        ticker = yfinance.Ticker(symbol, session=client)
        try:
            frame = ticker.history(
                start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                auto_adjust=False,
            )  # fmt: skip
        except Exception as e:
            status = yahoo_http.error_status(client, yahoo_http.CHART)
            if (status is None or status == 404) and yahoo_has_nothing(e):
                return Quotes({}, _currency(ticker))  # an unknown ticker is a 404 with JSON
            raise yahoo_http.failure_status(client, e, yahoo_http.CHART) from e
    status = yahoo_http.error_status(client, yahoo_http.CHART)
    if status is not None and status != 404:  # yfinance read an error answer as an empty one
        raise yahoo_http.HttpStatusError(status)
    closes = {
        # Yahoo's closes are float32 (28.96 arrives as 28.959999): keep 7 significant digits,
        # which also keeps tokens worth a millionth of a dollar, within the DB's 12 places.
        stamp.date(): Decimal(f"{float(close):.7g}").quantize(Decimal("1e-12"))
        for stamp, close in frame["Close"].items()
        if close == close  # not NaN
    }
    # Splits come as a full history, whatever the range: a split before the range still
    # divides the closes in it. Not for currencies and crypto, which don't split.
    splits: dict[date, Decimal] = {}
    splits_known = True
    if not symbol.endswith(("=X", "-USD")):
        try:
            found = ticker.splits  # a request of its own: without it the closes can't be trusted
        except YFInvalidPeriodError:
            # Yahoo has only the last days of it (a bond, or a new listing) and refuses to give
            # "max". A split in those days would still need the whole list: that fails.
            if parse_splits(frame.get("Stock Splits", {})):
                raise
            found, splits_known = {}, False
        except Exception as e:
            raise yahoo_http.failure_status(client, e, yahoo_http.CHART) from e
        splits = parse_splits(found)
    unfinished = None if splits_known else _unfinished(frame.index, _now())
    return Quotes(closes, _currency(ticker), splits, splits_known, unfinished)


def _currency(ticker: object) -> str | None:  # pragma: no cover - network
    """The currency Yahoo declared, kept even for an empty range (yfinance stores it first)."""
    try:
        currency = (getattr(ticker, "history_metadata", None) or {}).get("currency")
    except Exception:  # an unknown ticker has no metadata at all
        return None
    return currency if isinstance(currency, str) else None


@dataclass
class RefreshReport:
    lines: list[str] = field(default_factory=list)  # everything, in order (the CLI prints it)
    failed: bool = False
    general: list[str] = field(default_factory=list)  # lines about no one security
    # Lines about one security, by its id: securities are shared, so each portfolio is shown only
    # the lines about their own (the API).
    securities: list[tuple[int, str]] = field(default_factory=list)
    # The same, structured for the UI: (security id or None, level, coded note). The note's
    # English text is the line above; the UI words the code.
    results: list[tuple[int | None, str, Note]] = field(default_factory=list)
    # Lines caused by one portfolio's own rows (a check against its reports and trades): shown to
    # that portfolio only. (portfolio id, security id, level, coded note).
    scoped: list[tuple[int, int, str, Note]] = field(default_factory=list)

    def say(self, note: Note, level: str = INFO) -> None:
        self.lines.append(str(note))
        self.general.append(str(note))
        self.results.append((None, level, note))

    def about(self, security: Security, note: Note, level: str = INFO) -> None:
        self.lines.append(f"{label(security)}: {note}")
        self.securities.append((security.id, str(note)))
        self.results.append((security.id, level, note))

    def about_portfolio(
        self, portfolio_id: int, security: Security, note: Note, level: str = INFO
    ) -> None:
        self.lines.append(f"{label(security)}: {note}")
        self.scoped.append((portfolio_id, security.id, level, note))

    def about_holders(self, security: Security, total: Note, own: Mapping[int, Note]) -> None:
        """A line whose figure depends on whose rows are asked: each portfolio (`own`, by id) is
        shown its own, and only the CLI prints the `total` over all of them."""
        self.lines.append(f"{label(security)}: {total}")
        self.scoped += [(pid, security.id, INFO, note) for pid, note in sorted(own.items())]

    def for_others(self, security: Security, note: Note, level: str = INFO) -> None:
        """A figure-free line about a security whose holders each got their own scoped line
        with the reason or the count: only in the structured results, shown to a portfolio with
        no scoped line of the same code about it (one that imports the security later). Not in
        `lines` or `securities`: the scoped lines already say it there."""
        self.results.append((security.id, level, note))


def _log(
    session: Session,
    source: str,
    key: str,
    span: tuple[date | None, date | None],
    rows: int,
    status: FetchStatus,
    error: str | None = None,
) -> None:
    session.add(
        MarketdataFetch(
            source=source,
            key=key,
            range_from=span[0],
            range_to=span[1],
            rows_received=rows,
            status=status,
            error=error,
            fetched_at=datetime.now(UTC),
        )
    )


def _describe(e: Exception) -> str:
    return f"{type(e).__name__}: {e}"[:500]


def refresh_cpi(session: Session, get: Get, today: date, report: RefreshReport) -> None:
    stored = set(session.scalars(select(Cpi.period)))
    last = max(stored, default="")
    # A database whose index starts later than it can (it once started in 2000) gets the whole
    # series again, and keeps the months it has.
    whole = min(stored, default=None) != cpi.FIRST_PERIOD
    start = cpi.FIRST_PERIOD if whole else cpi.shift(last, 1)
    end = cpi.period_of(today.year, today.month)
    if start > end:
        return
    span = (date.fromisoformat(f"{start}-01"), today)
    try:
        points: list[cpi.CpiPoint] = []
        page, last_page = 1, 1
        while page <= last_page:
            found, last_page = cpi.parse_page(get(cpi.series_url(start, end, page)))
            points += found
            page += 1
        series = cpi.CpiSeries(points)  # rejects conflicting duplicates
    except Exception as e:  # any failure is logged and stores nothing
        _log(session, "cbs", str(cpi.CPI_CODE), span, 0, FetchStatus.ERROR, _describe(e))
        note = Note("cpi_failed", f"CPI: failed ({_describe(e)})", reason=reason_of(e))
        report.say(note, FAILURE)
        report.failed = True
        return
    new = [p for p in series.points.values() if start <= p.period <= end and p.period not in stored]
    for p in new:
        session.add(Cpi(period=p.period, value=p.value, base_period=p.base))
    status = FetchStatus.OK if new else FetchStatus.EMPTY
    _log(session, "cbs", str(cpi.CPI_CODE), span, len(new), status)
    up_to = max((p.period for p in new if p.period > last), default=None)
    report.say(Note("cpi_new", f"CPI: {len(new)} new month(s)" + (f", up to {up_to}" if up_to
                                                                   else ""),
                    count=len(new), up_to=up_to))  # fmt: skip


def fx_currencies(session: Session) -> set[str]:
    """The currencies the portfolios' data uses, other than shekels, and those of held securities'
    listings abroad (`other_listings`), which their early prices are converted from."""
    found: set[str] = set()
    for column in (Transaction.currency, Account.base_currency, Security.currency):
        found |= {c for c in session.scalars(select(column).distinct()) if c}
    listings = other_listings()
    for security in held_securities(session):
        ticker = prices.ticker_for(security)
        if ticker in listings:
            found.add(listings[ticker].currency)
    return found - {"ILS"}


def _stored_days(session: Session, currency: str, source: FxSource) -> set[date]:
    return set(
        session.scalars(
            select(FxRate.date).where(FxRate.currency == currency, FxRate.source == source)
        )
    )


def _no_rates_in(session: Session, currency: str, span: tuple[date, date]) -> bool:
    """Whether both sources already said they have no rates in the span: days before the currency's
    first published rate (an old property's, say). Asking again at each refresh would only warn."""

    def answers(source: str, key: str) -> list[MarketdataFetch]:
        return list(session.scalars(
            select(MarketdataFetch).where(
                MarketdataFetch.source == source, MarketdataFetch.key == key,
                MarketdataFetch.range_from == span[0], MarketdataFetch.range_to == span[1])
        ))  # fmt: skip

    # Yahoo answers 400 for a range before a symbol's first price.
    return any("HTTP Error 404" in (f.error or "") for f in answers("boi", currency)) and any(
        f.status is FetchStatus.EMPTY or "HTTP Error 400" in (f.error or "")
        for f in answers("yfinance", fx.yahoo_symbol(currency))
    )


def _refresh_currency(
    session: Session,
    currency: str,
    earliest: date,
    get: Get,
    history: History,
    today: date,
    report: RefreshReport,
) -> None:
    """Fetch the days before the first stored rate (an older import) and after the last one."""
    stored = _stored_days(session, currency, FxSource.BOI)
    spans = []
    if not stored:
        spans.append((earliest, today))
    else:
        # Backfill only when the first stored rate is after the first transaction: the lookback
        # days before it may just be a weekend or a holiday with no rate.
        if min(stored) - earliest > timedelta(days=FX_LOOKBACK_DAYS):
            before = (earliest, min(stored) - timedelta(days=1))
            if not _no_rates_in(session, currency, before):
                spans.append(before)
        if max(stored) < today:
            spans.append((max(stored) + timedelta(days=1), today))
    for span in spans:
        _fetch_boi(session, currency, span, stored, get, history, report)


def _fetch_boi(
    session: Session,
    currency: str,
    span: tuple[date, date],
    stored: set[date],
    get: Get,
    history: History,
    report: RefreshReport,
) -> None:
    try:
        try:
            text = get(fx.boi_url(currency, *span))
        except urllib.error.HTTPError as e:
            e.close()  # a temp file wrapper: warns when left open
            # The Bank of Israel answers 404 for a range with no rates yet (a weekend, a holiday,
            # the morning before publication), but also for a series it doesn't publish. Only the
            # days after its last stored rate can be the first; anything else falls back.
            if e.code != 404 or not stored or span[0] <= max(stored):
                raise
            text = None
        rates = {} if text is None else fx.parse_boi(text, currency)
    except Exception as e:  # logged, then the fallback is tried
        _log(session, "boi", currency, span, 0, FetchStatus.ERROR, _describe(e))
        failed = Note(
            "fx_boi_failed",
            f"{currency}: Bank of Israel failed ({_describe(e)}); trying yfinance",
            currency=currency,
            provider="boi",
            reason=reason_of(e),
        )
        # A 404 for the days before the first stored rate can mean that none was published yet. With
        # nothing stored it can't be told from a series the Bank of Israel doesn't publish.
        before_first = bool(stored) and span[1] < min(stored)
        no_rates = before_first and isinstance(e, urllib.error.HTTPError) and e.code == 404
        _fallback(session, currency, span, history, report, failed, no_rates)
        return
    new = {d: r for d, r in rates.items() if span[0] <= d <= span[1] and d not in stored}
    for day, rate in new.items():
        session.add(FxRate(currency=currency, date=day, source=FxSource.BOI, rate_to_ils=rate))
    _log(session, "boi", currency, span, len(new), FetchStatus.OK if new else FetchStatus.EMPTY)
    report.say(
        Note(
            "fx_new",
            f"{currency}: {len(new)} new Bank of Israel rate(s)",
            currency=currency,
            count=len(new),
            approximate=0,
        )
    )


def _fallback(
    session: Session,
    currency: str,
    span: tuple[date, date],
    history: History,
    report: RefreshReport,
    boi_failed: Note,
    boi_has_none: bool,
) -> None:
    """Ask yfinance for the span the Bank of Israel failed on. `boi_has_none`: its answer can mean
    that the span is before the currency's first published rate. When yfinance has nothing there
    either, nothing is wrong: the fetch log keeps both answers (`_no_rates_in` reads them, so the
    span isn't asked for again) and the report says nothing."""
    symbol = fx.yahoo_symbol(currency)
    try:
        rates = history(symbol, *span).closes
        if any(not r.is_finite() or r <= 0 for r in rates.values()):
            raise fx.FxError(f"unexpected {symbol} rates")
    except Exception as e:  # logged; existing data stays
        _log(session, "yfinance", symbol, span, 0, FetchStatus.ERROR, _describe(e))
        # Yahoo answers 400 for a range before a symbol's first price.
        if boi_has_none and isinstance(e, HttpStatusError) and e.status == 400:
            return
        report.say(boi_failed, WARNING)
        report.say(
            Note(
                "fx_failed",
                f"{currency}: yfinance failed too ({_describe(e)})",
                currency=currency,
                provider="yahoo",
                reason=reason_of(e),
            ),
            FAILURE,
        )
        report.failed = True
        return
    # An earlier span's rates may be pending (its days aren't in this one): see `_commit`.
    with session.no_autoflush:
        have = _stored_days(session, currency, FxSource.YFINANCE)
    new = {d: r for d, r in rates.items() if span[0] <= d <= span[1] and d not in have}
    for day, rate in new.items():
        session.add(FxRate(currency=currency, date=day, source=FxSource.YFINANCE, rate_to_ils=rate))
    _log(session, "yfinance", symbol, span, len(new), FetchStatus.OK if new else FetchStatus.EMPTY)
    if boi_has_none and not new:
        return
    report.say(boi_failed, WARNING)
    report.say(
        Note(
            "fx_new",
            f"{currency}: {len(new)} new yfinance rate(s) (approximate)",
            currency=currency,
            count=len(new),
            approximate=1,
        )
    )


def refresh(
    session: Session,
    today: date,
    get: Get | None = None,
    history: History | None = None,
    ter: TerFetch | None = None,
    mix: MixFetch | None = None,
    retry_failed: bool = False,
    search: Search | None = None,
    post: Post | None = None,
) -> RefreshReport:
    """Fetch what's missing from every source; the real network clients unless given others.
    `retry_failed`: a refresh the user started asks Yahoo again for a fund whose requests today
    all failed (old#494); the scheduled one never does."""
    get, history = get or http_get, history or yfinance_history
    report = RefreshReport()
    drop_other_funds_rows(session, report)
    _commit(session, report)
    refresh_cpi(session, get, today, report)
    _commit(session, report)  # don't hold the write lock through the FX requests
    refresh_house_index(session, get, today, report)
    refresh_risk_free(session, get, history, today, report)
    # From the first transaction, or the day before the earliest account start: an opening
    # position's price may be converted from a listing abroad at that day's rate.
    account_start = session.scalar(
        select(func.min(Import.period_from)).where(
            Import.report_kind == ReportKind.TRANSACTIONS,
            Import.status == ImportStatus.COMMITTED,
        )
    )
    starts = [
        session.scalar(select(func.min(Transaction.value_date))),
        # Statements from before the transactions need rates from the first one on (not prices).
        session.scalar(
            select(func.min(HoldingsSnapshot.as_of)).where(is_early(early_cuts(session)))
        ),
        account_start - timedelta(days=1) if account_start else None,
        session.scalar(select(func.min(PropertyValue.date))),  # a property has no rows or files
    ]
    first = min((d for d in starts if d is not None), default=None)
    if first is not None:
        for currency in sorted(fx_currencies(session)):
            _refresh_currency(session, currency, first - timedelta(days=FX_LOOKBACK_DAYS), get,
                              history, today, report)  # fmt: skip
            if any(isinstance(o, FxRate) for o in session.new):
                with session.no_autoflush:  # the new rates are pending: see `_commit`
                    mark_no_rate_previews_due(session)
            _commit(session, report)
    find_bonds(session, today, report, get, post or http_post)  # first: a bond has no ticker
    find_tickers(
        session, fetched_securities(session), today, report, history, search or yahoo_search
    )
    refresh_prices(session, history, today, report, get)
    held = fetched_securities(session)
    refresh_ter(session, held, today, report, ter or yahoo_expense_ratio, retry_failed)
    _commit(session, report)
    refresh_mix(
        session, held, today, report, mix or yahoo_asset_classes, retry_failed
    )  # after fees
    _commit(session, report)
    return report


def held_securities(session: Session) -> list[Security]:
    """Securities that appear in any transaction or holdings report, cash lines aside. One only in
    reports from before an account's transactions needs no market data: its history is worked out
    from those reports alone."""
    ids = set(session.scalars(select(Transaction.security_id).where(
        Transaction.security_id.is_not(None)).distinct()))  # fmt: skip
    ids |= set(session.scalars(select(HoldingsSnapshot.security_id).where(
        not_early(early_cuts(session))).distinct()))  # fmt: skip
    found = session.scalars(select(Security).where(Security.id.in_(ids)).order_by(Security.id))
    return [s for s in found if s.kind is not SecurityKind.CASH]


def fetched_securities(session: Session) -> list[Security]:
    """The held securities a refresh asks the sources about: all but the demo's invented ones
    (#162). No source has those, and nobody can act on a warning about them."""
    invented = {holding.key for holding in INVENTED}
    # `tase_number`: a broker's own number for a foreign security may equal an invented one.
    return [s for s in held_securities(session) if tase_number(s) not in invented]


def label(security: Security) -> str:
    return f"{security.name} ({security.tase_number or security.symbol or security.id})"


def _funder_page(get: Get, url: str, what: str) -> str:
    """The page, or `NotOnFunder` when Funder has none for `what` (it redirects to its 404 page)."""
    try:
        return get(url)
    except urllib.error.HTTPError as e:
        e.close()  # a temp file wrapper: warns when left open
        if 300 <= e.code < 400 or e.code == 404:
            to = urllib.parse.urlsplit((e.headers and e.headers.get("Location")) or "").path
            if to and to.rstrip("/") == urllib.parse.urlsplit(url).path:
                raise funder.FunderError("Funder moved its pages to another address") from e
            raise funder.NotOnFunder(f"Funder has no {what}") from e
        raise


def funder_history(get: Get, number: str, pages: list[str] | None = None) -> History:
    """Funder as a History: one page holds about a year of prices, whatever the range. The page
    is appended to `pages` (if given) so the caller can read more from it without a new request."""

    def fetch(_symbol: str, _start: date, _end: date) -> Quotes:
        html = _funder_page(get, funder.fund_url(number), f"fund {number}")
        if pages is not None:
            pages.append(html)
        return Quotes(funder.parse_fund_page(html), funder.CURRENCY)

    return fetch


def funder_bond_history(get: Get, number: str) -> History:
    """A bond's page on Funder as a History: about five years of closing prices."""

    def fetch(_symbol: str, _start: date, _end: date) -> Quotes:
        html = _funder_page(get, funder.bond_url(number), f"bond {number}")
        return Quotes(funder.parse_bond_page(html, number), funder.CURRENCY)

    return fetch


def price_ticker(session: Session, security: Security) -> str | None:
    """The ticker a security is priced by: its own, the catalog's or the default, the one its
    reports name, or the one found and checked (old#547)."""
    return default_ticker(session, security)


def funder_number(session: Session, security: Security) -> str | None:
    """The TASE number to ask Funder's fund page for when the security is priced from Funder: its
    ticker is `funder.FUNDER` (set, or by default for a number the catalog doesn't know) and its
    number is a TASE number (`tase.tase_number`). Never for a bond, which has another page
    (`funder_bond_number`). With it, the one place that decides it: the normal refresh, the hosted
    skip and `--funds` all use them."""
    if security.kind is SecurityKind.BOND:
        return None
    number = tase_number(security)  # never a broker's own number for a foreign security
    if number and price_ticker(session, security) == funder.FUNDER:
        return number
    return None


def funder_bond_number(security: Security) -> str | None:
    """The TASE number to ask Funder's bond page for: any bond's that has one, whatever its ticker,
    as Yahoo has only a bond's latest day. Those prices are kept beside Yahoo's."""
    return tase_number(security) if security.kind is SecurityKind.BOND else None


def drop_other_funds_rows(session: Session, report: RefreshReport) -> None:
    """Drop what Funder's page (prices and exposure), a Maya file (prices and fees) or a file from
    TASE's site (prices) gave to a security whose number isn't TASE's: a broker's own number for a
    foreign security can equal an Israeli security's, so the rows are that one's. No source is
    matched to one now (`funder_number`, `maya.is_fund`), but rows stay from before that rule
    (old#567), or from before the security's currency was known. A file's record (`price_files`)
    goes too, or a rebuild would store its rows again; the raw file is kept. Only when a report or a
    person says the currency: one tik assumed may prove wrong, and Funder serves only about a year,
    so the rows of a fund that turns out to be Israeli couldn't be fetched again. Doesn't commit."""
    sources = (PriceSource.FUNDER, PriceSource.MAYA_FILE, PriceSource.TASE_FILE)
    # Each table's rows that came from these sources (`FundExposure` is only Funder's).
    theirs = (
        (Price, Price.security_id, Price.source.in_(sources)),
        (FundExposure, FundExposure.security_id, true()),
        (FundFee, FundFee.security_id, FundFee.source == FeeSource.MAYA_FILE),
        (PriceFile, PriceFile.security_id, true()),
    )
    ids: set[int] = set()
    for _, security_id, which in theirs:
        ids |= set(session.scalars(select(security_id).where(which).distinct()))
    for security in session.scalars(
        select(Security).where(Security.id.in_(ids)).order_by(Security.id)
    ).all():
        if security.tase_number is None or tase_number(security) is not None:
            continue
        if security.currency_source is None:
            continue
        for table, security_id, which in theirs:
            session.execute(delete(table).where(security_id == security.id, which))
        reclassify(session, security)  # those prices may have made it a mutual fund
        report.about(security, Note("other_fund_dropped", "removed stored prices and figures: "
                                    "they were another fund's, with the same number"))  # fmt: skip


# Prices every portfolio shares and a refresh may rely on for a fund or a bond: not report or trade
# prices, which are one portfolio's own rows. (Only a bond has TASE's file.)
SHARED_FUND_SOURCES = (PriceSource.FUNDER, PriceSource.MAYA_FILE, PriceSource.TASE_FILE,
                       PriceSource.MANUAL)  # fmt: skip
SEPARATE = frozenset({"prices_separate", "prices_separate_none"})  # `separate_note`'s codes


def newest_shared_prices(session: Session, security_ids: Iterable[int]) -> dict[int, date]:
    """The day of each security's newest shared price; a security with none isn't in it."""
    rows = session.execute(
        select(Price.security_id, func.max(Price.date))
        .where(Price.security_id.in_(security_ids), Price.source.in_(SHARED_FUND_SOURCES))
        .group_by(Price.security_id)
    )
    return {row[0]: row[1] for row in rows}


def separate_note(newest: date | None) -> Note:
    """What a refresh that doesn't ask Funder says of a fund, with its newest shared price's day.
    The API words it again when it shows a stored refresh (`job_out`): the prices are updated
    without a refresh, so the stored day may be old."""
    if newest is None:
        return Note(
            "prices_separate_none", "its prices are updated separately; none are stored yet"
        )
    return Note("prices_separate", "its prices are updated separately; the newest is from "
                f"{newest:%d/%m/%Y}", date=newest)  # fmt: skip


def _funder_elsewhere(
    session: Session, security: Security, key: str, report: RefreshReport, missing: list[Security]
) -> None:
    """Hosted: Funder isn't asked (it may refuse a server; a command run elsewhere updates these
    prices, `refresh_funds`). The security says so, with the day of its newest shared price
    (Funder's, a file's or a manual one). `key`: its page's in the fetch log. A default ticker is
    "no ticker" only when the fetch log shows Funder was asked for this number and didn't have it
    (`NotOnFunder`, logged as an error whose text starts with it); a fund merely not priced yet
    isn't wrongly asked to be set."""
    newest = newest_shared_prices(session, [security.id]).get(security.id)
    if newest is not None:
        report.about(security, separate_note(newest))
        return
    unknown_to_funder = session.scalar(
        select(func.count()).select_from(MarketdataFetch).where(
            MarketdataFetch.source == PriceSource.FUNDER.value,
            MarketdataFetch.key == key,
            MarketdataFetch.status == FetchStatus.ERROR,
            MarketdataFetch.error.like("NotOnFunder%"),
        )
    )  # fmt: skip
    if security.ticker is None and unknown_to_funder:
        missing.append(security)
    else:
        report.about(security, separate_note(None))


def refresh_prices(
    session: Session,
    history: History,
    today: date,
    report: RefreshReport,
    get: Get | None = None,
    *,
    skip_funder: bool | None = None,
    only_funds: bool = False,
) -> None:
    """Each of `fetched_securities` from its source. A TASE security without a ticker of its own
    takes the catalog's, else is tried on Funder (most are Israeli mutual funds). A TASE bond is
    asked of Funder's bond pages too, besides its ticker (`_refresh_funder_bond`). A default the
    source doesn't have is listed for the user to set a ticker; any other failure fails the
    refresh.

    `skip_funder`: don't ask Funder at all (default: when a hosted job runs the refresh, apart from
    the app). Its
    securities are told their prices are updated separately (a bond that Yahoo prices isn't).
    `only_funds`: only what Funder has pages for (funds and bonds), and only reports about them."""
    skip = not tasks_in_process() if skip_funder is None else skip_funder
    missing: list[Security] = []
    dropped: list[tuple[Security, str]] = []
    for security in fetched_securities(session):
        ticker = price_ticker(session, security)
        number = funder_number(session, security)
        bond = funder_bond_number(security)
        if only_funds and number is None and bond is None:
            continue
        if ticker is None and security.kind is SecurityKind.BOND and tase_number(security) is None:
            continue  # a foreign bond: no source has its prices, so there is no ticker to set
        if bond is not None:
            on_yahoo = ticker is not None and ticker != funder.FUNDER
            if ticker is not None and on_yahoo and not only_funds:
                known = _refresh_security(session, security, ticker, history, today,
                                          report, PriceSource.YFINANCE,
                                          auto=security.ticker is None)  # fmt: skip
                if not known:
                    dropped.append((security, ticker))
                _commit(session, report)  # don't hold the write lock through the next fetch
            if not skip:
                _refresh_funder_bond(session, security, bond, get or http_get, today, report,
                                     None if on_yahoo else missing)  # fmt: skip
            elif not on_yahoo:
                _funder_elsewhere(session, security, funder.bond_key(bond), report, missing)
            _commit(session, report)
            continue
        if ticker is None or (ticker == funder.FUNDER and number is None):
            missing.append(security)
            continue
        if number is not None:
            if skip:
                _funder_elsewhere(session, security, funder.fund_key(number), report, missing)
                continue
            pages: list[str] = []
            feed = funder_history(get or http_get, number, pages)
            found = _refresh_security(session, security, funder.fund_key(number), feed,
                                      today, report, PriceSource.FUNDER,
                                      auto=security.ticker is None)  # fmt: skip
            if not found:
                missing.append(security)
            elif pages and not any(
                i == security.id and level == FAILURE for i, level, _ in report.results
            ):
                _store_exposure(session, security, pages[-1], today, report)
        elif not _refresh_security(session, security, ticker, history, today, report,
                                   PriceSource.YFINANCE, auto=security.ticker is None):  # fmt: skip
            dropped.append((security, ticker))
        elif (other := other_listings().get(ticker)) is not None:
            _commit(session, report)  # don't hold the write lock through the next fetch
            _refresh_other_listing(session, security, other, history, today, report)
        _commit(session, report)
    changed = most_without_exposure((i, n.code, n.params) for i, _, n in report.results)
    if changed is not None:  # about everyone's funds: for the CLI only, never kept with the job
        report.lines.append(str(changed))
    # One line each for the CLI; per security for the API.
    if missing:
        report.lines.append(f"no ticker for {len(missing)} security(ies), set with `tik ticker`: "
                            + "; ".join(label(s) for s in missing))  # fmt: skip
        for s in missing:
            note = Note("no_ticker", "no ticker: set one")
            report.securities.append((s.id, str(note)))
            report.results.append((s.id, WARNING, note))
    if dropped:
        report.lines.append(f"Yahoo has no prices for the default ticker of {len(dropped)} "
                            "security(ies), set one with `tik ticker`: "
                            + "; ".join(f"{label(s)} ({t})" for s, t in dropped))  # fmt: skip
        for s, t in dropped:
            note = Note("default_ticker_unknown", f"Yahoo has no prices for its default ticker "
                                                  f"{t}: set one")  # fmt: skip
            report.securities.append((s.id, str(note)))
            report.results.append((s.id, WARNING, note))


def _refresh_funder_bond(
    session: Session,
    security: Security,
    number: str,
    get: Get,
    today: date,
    report: RefreshReport,
    missing: list[Security] | None,
) -> None:
    """A bond's closing prices from its page on Funder. When Funder doesn't have it, it is listed as
    one with no price source (`missing`), or, when Yahoo prices it (None), only said."""
    feed = funder_bond_history(get, number)
    if _refresh_security(session, security, funder.bond_key(number), feed, today, report,
                         PriceSource.FUNDER, auto=True):  # fmt: skip
        return
    if missing is not None:
        missing.append(security)
    else:
        report.about(security, Note("funder_no_bond", "Funder has no prices for this bond"))


def most_without_exposure(
    results: Iterable[tuple[int | None, str, Mapping[str, object]]],
) -> Note | None:
    """A note when most of the funds priced from Funder in these results (security id, code,
    parameters) have no exposure figures, or else when most have no share figure (none at all, or
    only others): Funder has probably changed its labels. A fund with no shares doesn't count, as
    its page says 0. One fund alone has its own line. The API asks it of one portfolio's results,
    so that it says nothing of the funds others hold."""
    without: set[int] = set()
    without_shares: set[int] = set()
    funds: set[int] = set()
    for security_id, code, params in results:
        if security_id is None:
            continue
        if code == "funder_no_exposure":
            without.add(security_id)
        elif code == "funder_no_share_exposure":
            without_shares.add(security_id)
        elif (
            code == "prices_new"
            and params.get("provider") == PROVIDERS[PriceSource.FUNDER]
            and params.get("page") != BOND_PAGE  # a bond's page has no exposure
        ):
            funds.add(security_id)
    without_shares |= without
    funds |= without_shares
    if len(funds) < 2 or len(without_shares) * 2 <= len(funds):
        return None
    if len(without) * 2 > len(funds):
        return Note("funder_most_no_exposure", "Funder: most funds' pages have no exposure figures "
                    "tik can read; Funder may have changed them")  # fmt: skip
    return Note("funder_most_no_share_exposure", "Funder: most funds' pages have no share exposure "
                "tik can read; Funder may have changed them")  # fmt: skip


def fund_outcomes(session: Session, report: RefreshReport) -> list[str]:
    """What `refresh_funds` did, per fund, with nothing that comes from a portfolio's own rows
    (its report or trade prices and the percentages compared with them) and nothing about
    one portfolio: for a database other people's data is in. A fund's number, its outcome and a
    summary line, whose "failed" counts only what fails the command (`report.failed`): a default
    Funder doesn't have is counted apart."""
    order: list[int] = []
    outcome: dict[int, list[str]] = {}
    kinds: dict[int, str] = {}

    def add(security_id: int, kind: str, text: str) -> None:
        if security_id not in outcome:
            order.append(security_id)
            outcome[security_id] = []
        outcome[security_id].append(text)
        if kind != "extra":
            kinds[security_id] = kind

    general: list[str] = []
    last: int | None = None  # the fund whose results came last
    for sid, _level, note in report.results:
        if sid is None:
            if note.code == "stored_concurrently":
                general.append(str(note))  # about no security: no portfolio data in it
                # Each fund is committed right after its results, so this is the last one's
                # rollback: the prices it counted weren't stored by this run.
                if last is not None:
                    outcome[last] = ["nothing stored"]
                    kinds[last] = "same"
            continue
        last = sid
        if note.code == "prices_new":
            if note.params.get("count") == 0:
                add(sid, "same", "nothing new")
            else:  # with no count: how many comes from the holders' own rows
                add(sid, "new", "new price(s)")
        elif note.code == "prices_failed":
            text = str(note)
            if "its prices don't match the reports" in text:
                add(sid, "failed", "failed: its prices don't match the reports")
            else:
                described = text.partition("failed (")[2].rstrip(")")
                kind = described.partition(":")[0].strip() or "an error"
                status = re.search(r"HTTP Error (\d+)", described)
                add(
                    sid,
                    "failed",
                    f"failed: HTTP {status.group(1)}" if status else f"failed: {kind}",
                )
        elif note.code in ("no_ticker", "funder_no_bond"):
            add(sid, "absent", "Funder doesn't have it")
        elif note.code == "funder_no_exposure":
            add(sid, "extra", "no exposure figures on its page")
        elif note.code == "funder_no_share_exposure":
            add(sid, "extra", "no share exposure on its page")
    for _pid, sid, _level, note in report.scoped:  # one portfolio's rows reject its prices
        if note.code == "prices_failed":
            add(sid, "failed", "failed: its prices don't match the reports")
    lines = []
    bonds = 0
    for sid in order:
        security = session.get(Security, sid)
        bond = security is not None and security.kind is SecurityKind.BOND
        bonds += bond
        number = (security.tase_number if security else None) or str(sid)
        # A failed fund says only that; "nothing new" and a failure don't both stand.
        texts = list(dict.fromkeys(outcome[sid]))
        if kinds.get(sid) == "failed":
            texts = [t for t in texts if t.startswith("failed")]
        lines.append(f"{'bond' if bond else 'fund'} {number}: " + ", ".join(texts))
    lines += dict.fromkeys(general)
    changed = most_without_exposure((i, n.code, n.params) for i, _, n in report.results)
    if changed is not None:
        lines.append(str(changed))
    updated, failed, absent = (
        sum(1 for sid in order if kinds.get(sid) == kind) for kind in ("new", "failed", "absent")
    )
    same = len(order) - updated - failed - absent
    of = f"{len(order) - bonds} fund(s)" + (f" and {bonds} bond(s)" if bonds else "")
    lines.append(f"{of}: {updated} updated, {same} with nothing new, "
                 f"{failed} failed" + (f", {absent} not on Funder" if absent else ""))  # fmt: skip
    return lines


def refresh_funds(session: Session, today: date, get: Get | None = None) -> RefreshReport:
    """Only the held securities that Funder has pages for (funds' prices and exposure, bonds'
    prices, with the same checks and fetch log): nothing else is asked, nothing else is
    reported. Run from a computer for a hosted database, whose own refresh can't reach Funder."""

    def nothing_else(_symbol: str, _start: date, _end: date) -> Quotes:
        raise AssertionError("only Funder is asked")  # pragma: no cover

    report = RefreshReport()
    refresh_prices(session, nothing_else, today, report, get, skip_funder=False, only_funds=True)
    _commit(session, report)
    return report


def _store_exposure(
    session: Session, security: Security, html: str, today: date, report: RefreshReport
) -> None:
    """The fund's exposure from the page already fetched, dated `today` (Israel's day). Never
    fails the refresh: a page without it, or without the share figure, is listed. A day's first
    row is kept."""
    exposure = funder.parse_exposure(html)
    if exposure is None:
        report.about(security, Note("funder_no_exposure", "Funder's page has no exposure figures "
                                    "for this fund"))  # fmt: skip
        return
    if exposure.equity_pct is None:  # a fund with no shares says 0
        report.about(security, Note("funder_no_share_exposure", "Funder's page has no share "
                                    "exposure for this fund"))  # fmt: skip
    # The fund's new prices are pending: see `_commit`.
    with session.no_autoflush:
        known = session.get(FundExposure, (security.id, today))
    if known is None:
        session.add(FundExposure(
            security_id=security.id, date=today, equity_exposure_pct=exposure.equity_pct,
            fx_exposure_pct=exposure.fx_pct, bond_exposure_pct=exposure.bond_pct))  # fmt: skip


def first_needed_day(
    session: Session,
    security: Security,
    portfolio_id: int | None = None,
    cuts: Mapping[int, Cut] | None = None,
) -> date | None:
    """The first day a price is needed: the security's first transaction or holdings report, or
    the day before the start of any account that holds it, whose opening position is valued at
    that day's close (the units may predate its first transaction). `portfolio_id`: only that
    portfolio's accounts count (what the portfolio's own values need). Reports from before an
    account's transactions don't count (`cuts`: the scope's `early_cuts`, when already known); None
    for a security only they have."""
    return first_needed_days(session, [security.id], portfolio_id, cuts).get(security.id)


def first_needed_days(
    session: Session,
    security_ids: Iterable[int],
    portfolio_id: int | None = None,
    cuts: Mapping[int, Cut] | None = None,
) -> dict[int, date]:
    """`first_needed_day` for many securities in a fixed number of queries (the securities list
    asks it for every security). A security with no day is left out."""
    ids = set(security_ids)
    if not ids:
        return {}
    mine = (
        [Account.portfolio_id == portfolio_id] if portfolio_id is not None else []
    )  # the accounts considered
    in_scope = select(Account.id).where(*mine)
    counted = not_early(early_cuts(session, portfolio_id) if cuts is None else cuts)
    days: dict[int, list[date]] = {i: [] for i in ids}
    held: dict[int, set[int]] = {i: set() for i in ids}  # security -> its accounts in scope
    traded = session.execute(
        select(Transaction.security_id, Transaction.account_id, func.min(Transaction.value_date))
        .where(Transaction.security_id.in_(ids), Transaction.account_id.in_(in_scope))
        .group_by(Transaction.security_id, Transaction.account_id)
    )
    reported = session.execute(
        select(HoldingsSnapshot.security_id, HoldingsSnapshot.account_id,
               func.min(HoldingsSnapshot.as_of))
        .where(HoldingsSnapshot.security_id.in_(ids), counted,
               HoldingsSnapshot.account_id.in_(in_scope))
        .group_by(HoldingsSnapshot.security_id, HoldingsSnapshot.account_id)
    )  # fmt: skip
    for security_id, account_id, first in [*traded, *reported]:
        days[security_id].append(first)
        held[security_id].add(account_id)
    accounts = set().union(*held.values())
    starts: dict[int, date] = {}
    if accounts:
        starts = {
            account_id: start
            for account_id, start in session.execute(
                select(Import.account_id, func.min(Import.period_from))
                .where(
                    Import.account_id.in_(accounts),
                    Import.report_kind == ReportKind.TRANSACTIONS,
                    Import.status == ImportStatus.COMMITTED,
                )
                .group_by(Import.account_id)
            )
            if start is not None and account_id is not None
        }
    found: dict[int, date] = {}
    for security_id, its_days in days.items():
        begun = [starts[a] for a in held[security_id] if a in starts]
        if begun:
            its_days.append(min(begun) - timedelta(days=1))
        if its_days:
            found[security_id] = min(its_days)
    return found


CALIBRATION_WINDOW_DAYS = 5  # a report date may fall on a weekend or holiday


# A trade's execution price can be far from the day's close (crypto moves 5-10% in a day, and
# a Kraken trade's date is Israeli while Yahoo's crypto days are UTC), so against a trade only a
# unit error (100x) is caught.
TRADE_TOLERANCE = Decimal("0.5")

Reference = tuple[date, Decimal, PriceUnit, Decimal]  # day, price, unit, tolerance


def _own_accounts(portfolio_id: int) -> Select[int]:
    return select(Account.id).where(Account.portfolio_id == portfolio_id)


def holding_portfolios(session: Session, security: Security) -> list[int]:
    """The portfolios with a transaction or holdings report of the security, by id. Never the
    demo: its trades may be at stand-in prices (tik/demo), which must not judge a source."""
    return sorted(_portfolios_with(session, security) - demo_ids(session))


def _portfolios_with(session: Session, security: Security) -> set[int]:
    """`holding_portfolios`, the demo included."""
    ids = set(
        session.scalars(
            select(Account.portfolio_id).where(
                Account.id.in_(
                    select(Transaction.account_id).where(Transaction.security_id == security.id)
                )
            )
        )
    )
    ids |= set(
        session.scalars(
            select(Account.portfolio_id).where(
                Account.id.in_(
                    select(HoldingsSnapshot.account_id).where(
                        HoldingsSnapshot.security_id == security.id,
                        not_early(early_cuts(session)),
                    )
                )
            )
        )
    )
    return ids


def _own_new_days(
    session: Session, security: Security, new: Collection[date], until: date | None = None
) -> dict[int, int]:
    """How many of the `new` days each portfolio with rows of the security needs, by portfolio id:
    those from its own first needed day (and the lookback before it). A fetch starts at the first
    day any portfolio needs, or at the last close stored for whoever held it, so counting all of it
    would tell the others that someone held the security earlier. `until`: only
    portfolios that need a day before this one."""
    counts = {}
    with session.no_autoflush:  # the new prices may be pending: see `_commit`
        for portfolio_id in _portfolios_with(session, security):
            first = first_needed_day(session, security, portfolio_id)
            if first is not None and (until is None or first < until):
                since = first - timedelta(days=FX_LOOKBACK_DAYS)
                counts[portfolio_id] = sum(1 for day in new if day >= since)
    return counts


def _reference_price(
    session: Session, security: Security, portfolio_id: int, ticker: str
) -> Reference | None:
    """The price to check a source (`ticker`) against: the latest positive holdings report
    price, else the latest trade price, from the portfolio's own accounts only."""
    own = _own_accounts(portfolio_id)
    for snapshot in session.scalars(
        select(HoldingsSnapshot)
        .where(
            HoldingsSnapshot.security_id == security.id,
            HoldingsSnapshot.price.is_not(None),
            HoldingsSnapshot.account_id.in_(own),
            not_early(early_cuts(session, portfolio_id)),
        )
        .order_by(HoldingsSnapshot.as_of.desc())
    ):
        if snapshot.price:
            unit = snapshot.price_unit or security.price_unit
            tolerance = prices.report_tolerance(security, ticker)
            return snapshot.as_of, snapshot.price, unit, tolerance
    trade = session.scalars(
        select(Transaction)
        .where(Transaction.security_id == security.id, Transaction.price.is_not(None),
               Transaction.account_id.in_(own), Transaction.type.in_(prices.TRADE_TYPES))
        .order_by(Transaction.value_date.desc())
    ).first()  # fmt: skip
    if trade is not None and trade.price:
        unit = trade.price_unit or security.price_unit
        return trade.value_date, trade.price, unit, TRADE_TOLERANCE
    return None


def _check_unit(
    session: Session,
    security: Security,
    portfolio_id: int,
    ticker: str,
    closes: dict[date, Decimal],
    unit: PriceUnit,
) -> None:
    """Check the source's declared unit against one portfolio's own report or trade price, using
    the source's close (stored or just fetched) within a few days before it. Raises when the
    ticker looks wrong or the declared unit disagrees with the prices: a unit must never change
    between runs. Nothing to compare passes."""
    reference = _reference_price(session, security, portfolio_id, ticker)
    if reference is None:
        return
    day, price, reference_unit, tolerance = reference
    near = [d for d in closes if timedelta(0) <= day - d <= timedelta(days=CALIBRATION_WINDOW_DAYS)]
    if not near:
        return
    implied = prices.calibrate(closes[max(near)], price, reference_unit, tolerance)
    if implied is not unit and PriceUnit.CRYPTO not in (implied, unit):
        raise prices.PriceError(f"the source says its prices are in {unit}, but they match the "
                                f"report only in {implied}")  # fmt: skip


def _other_symbols(
    session: Session,
    security: Security,
    ticker: str,
    stored: Iterable[date],
    asked_from: date | None,
) -> bool:
    """Whether the security's fetched closes came from another ticker than `ticker`, the one now in
    use: its default changed by itself (a report named a listing, the catalog has a new symbol).
    Closes from before `priced_ticker` was recorded are judged by the fetch log: one from before
    any day this ticker was asked for (`asked_from`) isn't its own."""
    if security.priced_ticker is not None:
        return security.priced_ticker != ticker
    first = min(stored, default=None)
    return first is not None and (asked_from is None or first < asked_from)


def _refresh_security(
    session: Session,
    security: Security,
    ticker: str,
    history: History,
    today: date,
    report: RefreshReport,
    source: PriceSource,
    auto: bool = False,
) -> bool:
    """Fetch one security's closes from its source (`ticker` names it in logs and messages).
    `auto`: the source was chosen by default, not set by the user; then a source that doesn't
    have the security returns False instead of failing. Closes another ticker brought are replaced
    as a whole, once this one's pass every check (`_other_symbols`). A bond's from Funder are kept
    beside its ticker's (`beside`): they replace nothing, and say nothing of the ticker."""
    beside = source is PriceSource.FUNDER and security.kind is SecurityKind.BOND
    page = {"page": BOND_PAGE} if beside else {}
    first = first_needed_day(session, security)
    assert first is not None  # held securities appear somewhere
    earliest = first - timedelta(days=FX_LOOKBACK_DAYS)
    stored = {
        p.date: p
        for p in session.scalars(select(Price).where(
            Price.security_id == security.id, Price.source == source))
    }  # fmt: skip
    # From the last stored close, which may have been taken during trading; or from the start
    # when nothing is stored or an older import moved the first day back (unless an earlier
    # fetch already asked for that range: the source may simply have no older prices).
    asked_from = session.scalar(
        select(func.min(MarketdataFetch.range_from)).where(
            MarketdataFetch.source == source.value, MarketdataFetch.key == ticker,
            MarketdataFetch.status != FetchStatus.ERROR)
    )  # fmt: skip
    backfill = asked_from is None or earliest < asked_from
    in_use = funder.FUNDER if source is PriceSource.FUNDER else ticker
    moved = not beside and _other_symbols(session, security, in_use, stored, asked_from)
    if moved:
        stored = {}  # nothing to add to: start over
    if stored and (min(stored) - earliest <= timedelta(days=FX_LOOKBACK_DAYS) or not backfill):
        start = max(stored)
    else:
        start = earliest
    span = (start, today)
    known = {sp.date: sp for sp in session.scalars(select(SecuritySplit).where(
        SecuritySplit.security_id == security.id))
        if not beside  # its prices are as traded
        and not (moved and sp.source is SplitSource.YFINANCE)}  # fmt: skip
    changed: dict[date, Decimal] = {}
    removed: set[date] = set()
    replace_all = False
    odd_days: set[int] = set()
    disagreeing: dict[int, Exception] = {}
    try:
        quotes = history(ticker, start, today)
        if source is PriceSource.YFINANCE:
            changed = {
                d: r
                for d, r in quotes.splits.items()
                if d not in known
                or (known[d].ratio != r and known[d].source is not SplitSource.MANUAL)
            }
            # Yahoo's list is the whole history: a split of its own that it no longer lists goes.
            removed = {d for d, sp in known.items()
                       if sp.source is SplitSource.YFINANCE and d not in quotes.splits
                       and quotes.splits_known}  # fmt: skip
            if (changed or removed) and stored:
                # Closes fetched before a split was known aren't adjusted for it, those fetched
                # after are, and which is which isn't recorded: fetch them all again.
                start, span, replace_all = earliest, (earliest, today), True
                stored = {}
                quotes = history(ticker, start, today)
        closes = {d: c for d, c in quotes.closes.items() if start <= d <= today}
        if any(not c.is_finite() or c <= 0 for c in closes.values()):
            raise prices.PriceError(f"unexpected {ticker} prices")
        if not closes and not stored:
            raise prices.NoPrices(f"{ticker} returned no prices: check the ticker")
        if quotes.unfinished is not None:
            closes.pop(quotes.unfinished, None)
        if moved and not closes:
            # Only a day still trading (a bond): the old closes stay until there is one to keep.
            # Logged as a failure, so that the ticker doesn't count as asked for.
            _log(session, source.value, ticker, span, 0, FetchStatus.ERROR,
                 "only a day still trading")  # fmt: skip
            report.about(security, Note("prices_new", f"0 new price(s) from {ticker}", count=0,
                                        provider=PROVIDERS[source]))  # fmt: skip
            return True
        currency, unit = prices.source_unit(ticker, quotes.currency)
        currency = currency or security.currency
        if currency is None:
            raise prices.QuoteMismatch(f"{ticker}'s currency isn't known")
        if security.currency is not None and currency != security.currency:
            raise prices.QuoteMismatch(f"{ticker} is quoted in {currency}, the security in "
                                       f"{security.currency}")  # fmt: skip
        if stored and not closes and quotes.currency is None:
            unit = stored[max(stored)].unit  # an empty answer says nothing about the unit
        elif stored and not beside:  # (a bond's from Funder have one unit)
            # Kept on the security until its prices are dropped or the old unit is back: the fetch
            # log is by ticker, which another security may share.
            security.unit_changed = any(p.unit is not unit for p in stored.values())
            if security.unit_changed:
                security.priced_ticker = in_use  # whose unit it is
                raise prices.QuoteMismatch(f"{ticker}'s unit changed to {unit}; "
                                           "reset its ticker")  # fmt: skip
        # The report price is in the security's own currency, so it checks the source even
        # when that currency isn't recorded yet (foreign holdings).
        all_closes = {d: p.close for d, p in stored.items()} | closes
        all_splits = [(d, sp.ratio) for d, sp in known.items()]
        all_splits = [(d, r) for d, r in all_splits if d not in changed and d not in removed]
        all_splits += list(changed.items())
        traded = {d: c * splits.split_factor(d, all_splits) for d, c in all_closes.items()}
        odd_days, disagreeing = _check_portfolios(
            session, security, ticker, source, unit, traded, all_closes, all_splits
        )
    except Exception as e:  # logged; existing prices stay
        _log(session, source.value, ticker, span, 0, FetchStatus.ERROR, _describe(e))
        if auto and isinstance(e, funder.NotOnFunder | prices.NoPrices):
            return False
        if (
            isinstance(e, PortfolioRefusal)
            and source is PriceSource.YFINANCE
            and is_found(session, security, ticker)
        ):
            # Nobody chose a found ticker (old#566): it goes, and Data asks for one again. Not a
            # failure: the refresh did what it could. No figures: shared by every holder.
            drop_found_ticker(session, security, today)
            report.about(security, Note(
                "found_ticker_dropped",
                f"Dropped its found ticker {ticker}: its prices don't match the holdings reports",
                ticker=ticker,
            ), WARNING)  # fmt: skip
            return True
        if isinstance(e, PortfolioRefusal):
            # Each holder is told why from its own rows only (its figures stay its own); the
            # shared line, for a portfolio that holds the security later, gives no figures.
            for portfolio_id, error in sorted(e.errors.items()):
                report.about_portfolio(
                    portfolio_id, security,
                    Note("prices_failed", f"{ticker} failed ({_describe(error)})",
                         provider=PROVIDERS[source], reason=MISMATCH, **page),
                    FAILURE,
                )  # fmt: skip
            text = f"{ticker} failed (its prices don't match the reports)"
            report.for_others(
                security,
                Note("prices_failed", text, provider=PROVIDERS[source], reason=MISMATCH, **page),
                FAILURE,
            )
        else:
            text = f"{ticker} failed ({_describe(e)})"
            note = Note("prices_failed", text, provider=PROVIDERS[source], reason=reason_of(e),
                        **page)  # fmt: skip
            report.about(security, note, FAILURE)
        report.failed = True
        return True
    if moved:
        had_prices = has_fetched_prices(session, security)
        forget_prices(session, security)
        if had_prices:
            name = "Funder" if source is PriceSource.FUNDER else ticker
            report.about(security, Note("ticker_changed", f"its prices now come from {name}; "
                                        "replaced the earlier ticker's", ticker=name))  # fmt: skip
    if not beside:
        security.priced_ticker = in_use
        if not stored:
            security.unit_changed = False  # every close is new
    if replace_all:
        # The other listing's prices were fitted to the old closes: derived again afterwards.
        session.execute(delete(Price).where(
            Price.security_id == security.id,
            Price.source.in_([source, PriceSource.OTHER_LISTING])))  # fmt: skip
        session.flush()
        report.about(security, Note("splits_refetched", "the stock splits changed; refetched all "
                                    f"of {ticker}'s prices"))  # fmt: skip
    for day in sorted(removed):
        report.about(security, Note("split_removed", "Yahoo no longer lists the stock split on "
                                    f"{day:%d/%m/%Y} (ratio {known[day].ratio}); removed it",
                                    date=day, ratio=known[day].ratio))  # fmt: skip
        session.delete(known[day])
    for day, ratio in changed.items():
        if day in known:
            report.about(security, Note("split_changed", f"the stock split on {day:%d/%m/%Y} "
                                        f"changed from {known[day].ratio} to {ratio}",
                                        date=day, old=known[day].ratio, new=ratio))  # fmt: skip
            known[day].ratio = ratio
            known[day].source = SplitSource.YFINANCE
        else:
            session.add(SecuritySplit(security_id=security.id, date=day, ratio=ratio,
                                      source=SplitSource.YFINANCE))  # fmt: skip
    new: set[date] = set()
    for day, close in closes.items():
        old = stored.get(day)
        if old is None:
            session.add(Price(security_id=security.id, date=day, source=source, close=close,
                              currency=currency, unit=unit))  # fmt: skip
            new.add(day)
        elif day == max(stored) and old.close != close:
            old.close = close  # the last close may have been intraday
    _log(session, source.value, ticker, span, len(new),
         FetchStatus.OK if new else FetchStatus.EMPTY)  # fmt: skip

    def told(count: int) -> Note:
        return Note("prices_new", f"{count} new price(s) from {ticker}", count=count,
                    provider=PROVIDERS[source], **page)  # fmt: skip

    if new:
        # The range starts where the holders' rows, or an earlier holder's last refresh, put it:
        # each holder's own count, and none for a portfolio that holds the security later.
        own = _own_new_days(session, security, new)
        report.about_holders(security, told(len(new)), {p: told(n) for p, n in own.items()})
        report.for_others(security, Note("prices_new", f"new price(s) from {ticker}",
                                         provider=PROVIDERS[source], **page))  # fmt: skip
    else:
        report.about(security, told(0))
    differs = Note(
        "price_differs",
        "warning: a close differs a lot from your own price that day "
        "(the median is fine, so no failure): check your prices",
    )
    for portfolio_id, error in sorted(disagreeing.items()):
        # Stored because another holder's rows accept them. Its own reason, from its own rows:
        # nothing of the other holder's (that there is one follows from "stored anyway").
        reason = (f"warning: {ticker}'s prices don't match your own reports and trades "
                  f"({_describe(error)}); stored anyway: check your prices")  # fmt: skip
        rejected = (
            Note("prices_disagree_split", reason)
            if isinstance(error, splits.SplitError)
            else Note("prices_disagree", reason)
        )
        report.about_portfolio(portfolio_id, security, rejected, WARNING)
    if source is PriceSource.YFINANCE:
        for portfolio_id in odd_days:
            # No day or ratio: a refresh's lines are about securities, and `tik health` names them.
            report.about_portfolio(portfolio_id, security, differs, WARNING)
        # No dates or ratios here either: `tik health` names the day, account by account. Each
        # portfolio is told only about its own accounts.
        unlisted = Note("split_unlisted", "an account's units multiplied at no cost, which looks "
                        "like a stock split Yahoo doesn't list: see `tik health`")  # fmt: skip
        # The new prices are pending: see `_commit` for why these queries don't flush them.
        with session.no_autoflush:
            for portfolio_id in holding_portfolios(session, security):
                if unexplained_bonuses(session, security, all_splits, portfolio_id):
                    report.about_portfolio(portfolio_id, security, unlisted, WARNING)
    return True


class PortfolioRefusal(Exception):
    """Every holding portfolio's own rows reject the source's prices: each with its own reason."""

    def __init__(self, errors: dict[int, Exception]) -> None:
        super().__init__(str(next(iter(errors.values()))))
        self.errors = errors


def _check_portfolios(
    session: Session,
    security: Security,
    ticker: str,
    source: PriceSource,
    unit: PriceUnit,
    traded: dict[date, Decimal],
    all_closes: dict[date, Decimal],
    all_splits: list[splits.Split],
) -> tuple[set[int], dict[int, Exception]]:
    """Check the source against each holding portfolio's own reports and trades, never another's.
    A portfolio with nothing to compare accepts. The prices are stored unless every holding
    portfolio's own rows reject them, which raises `PortfolioRefusal`. Returns the
    portfolios with an odd single day, and those that disagree although the prices are stored
    (with each one's reason)."""
    odd: set[int] = set()
    errors: dict[int, Exception] = {}
    for portfolio_id in holding_portfolios(session, security):
        try:
            beside = source is PriceSource.FUNDER and security.kind is SecurityKind.BOND
            if not (beside and _check_report_days(session, security, portfolio_id, traded, unit)):
                _check_unit(session, security, portfolio_id, ticker, traded, unit)
            if source is PriceSource.YFINANCE and unit is not PriceUnit.CRYPTO:
                own = _own_prices(session, security, portfolio_id)
                if splits.check_against_own_prices(all_closes, unit, all_splits, own):
                    odd.add(portfolio_id)
        except (prices.PriceError, splits.SplitError) as e:
            errors[portfolio_id] = e
    holders = holding_portfolios(session, security)
    if errors and len(errors) == len(holders):
        raise PortfolioRefusal(errors)
    return odd, errors


def _check_report_days(
    session: Session,
    security: Security,
    portfolio_id: int,
    closes: dict[date, Decimal],
    unit: PriceUnit,
) -> bool:
    """Whether any of the portfolio's holdings reports could be compared with a bond's closes from
    Funder; raises when one has another price. Both are TASE's closing price, but a report may
    print one from up to `STALE_REPORT_DAYS` before it, so any of those days' may be its. Every
    report is checked, as the history is years long: closes lowered for the coupons paid since, say,
    would agree with the latest one only. A report whose days the closes don't all reach isn't
    compared: its price may be from a day that they lack."""
    compared = False
    window = timedelta(days=prices.STALE_REPORT_DAYS)
    for day, price, report_unit in _own_report_prices(session, security, portfolio_id):
        if price <= 0 or not closes or day - window < min(closes) or day > max(closes):
            continue
        near = [closes[d] for d in sorted(closes, reverse=True) if day - window <= d <= day]
        if not near:
            continue
        compared = True
        if not any(_agrees(close, price, report_unit, unit) for close in near):
            # Its reason: the last close's difference, or its unit.
            prices.calibrate(near[0], price, report_unit)
            raise prices.PriceError(f"the source says its prices are in {unit}, but they match a "
                                    "report only in another unit")  # fmt: skip
    return compared


def _agrees(close: Decimal, price: Decimal, report_unit: PriceUnit, unit: PriceUnit) -> bool:
    try:
        return prices.calibrate(close, price, report_unit) is unit
    except prices.PriceError:
        return False


def _own_report_prices(
    session: Session, security: Security, portfolio_id: int
) -> list[tuple[date, Decimal, PriceUnit]]:
    """The prices in the portfolio's own holdings reports (day, price, unit)."""
    own = []
    for h in session.scalars(
        select(HoldingsSnapshot).where(
            HoldingsSnapshot.security_id == security.id,
            HoldingsSnapshot.price.is_not(None),
            HoldingsSnapshot.account_id.in_(_own_accounts(portfolio_id)),
            not_early(early_cuts(session, portfolio_id)),
        )
    ):
        assert h.price is not None
        own.append((h.as_of, h.price, h.price_unit or security.price_unit))
    return own


def _own_prices(
    session: Session, security: Security, portfolio_id: int
) -> list[tuple[date, Decimal, PriceUnit]]:
    """The portfolio's own prices of a security (its accounts only): buys, sells and holdings
    reports (day, price, unit); not transfers, whose price can be a cost basis."""
    own = _own_report_prices(session, security, portfolio_id)
    for t in session.scalars(
        select(Transaction).where(
            Transaction.security_id == security.id,
            Transaction.account_id.in_(_own_accounts(portfolio_id)),
            Transaction.price.is_not(None),
            Transaction.type.in_((TransactionType.BUY, TransactionType.SELL)),
        )
    ):
        assert t.price is not None
        own.append((t.value_date, t.price, t.price_unit or security.price_unit))
    return own


def unexplained_bonuses(
    session: Session, security: Security, known: list[splits.Split], portfolio_id: int
) -> list[splits.Bonus]:
    """Zero-cost purchases that multiplied a holding of the portfolio's with no matching split,
    from its accounts whose holding before the rows is known (see
    `reconcile.health.account_bonuses`)."""
    from tik.reconcile.health import account_bonuses

    candidates = session.scalars(
        select(Transaction.account_id)
        .distinct()
        .where(
            Transaction.security_id == security.id,
            Transaction.account_id.in_(_own_accounts(portfolio_id)),
            Transaction.type == TransactionType.BUY,
            Transaction.amount_ccy == Decimal(0),
        )
    ).all()
    found: list[splits.Bonus] = []
    for account_id in candidates:
        account = session.get(Account, account_id)
        if account is not None:
            found += account_bonuses(session, account).get(security.id, [])
    return splits.unexplained(found, known)


def _refresh_other_listing(
    session: Session,
    security: Security,
    other: OtherListing,
    history: History,
    today: date,
    report: RefreshReport,
) -> None:
    """Fill the days before the main listing's first stored close from the same fund's listing
    abroad, converted at each day's rate (see `other_listings`). Checked to track the main listing
    first; a verified source."""
    main = {
        p.date: p
        for p in session.scalars(select(Price).where(
            Price.security_id == security.id, Price.source == PriceSource.YFINANCE))
    }  # fmt: skip
    first = first_needed_day(session, security)
    if not main or first is None:
        return
    if first >= min(main):
        return  # the main listing's own history reaches back far enough
    earliest = first - timedelta(days=FX_LOOKBACK_DAYS)
    stored = set(session.scalars(select(Price.date).where(
        Price.security_id == security.id, Price.source == PriceSource.OTHER_LISTING)))  # fmt: skip
    if stored and min(stored) <= first:
        return  # filled on an earlier refresh
    reference = next(iter(main.values()))
    span = (earliest, today)
    try:
        quotes = history(other.ticker, earliest, today)
        if not quotes.currency:
            raise prices.PriceError(f"{other.ticker}'s currency isn't known")
        rows = session.execute(
            select(FxRate.date, FxRate.source, FxRate.rate_to_ils).where(
                FxRate.currency == quotes.currency
            )
        )
        rates = fx.FxTable(quotes.currency, [(d, src, r) for d, src, r in rows])
        converted = {}
        for day, close in quotes.closes.items():
            try:
                quote = rates.quote(day)
            except fx.FxError:
                continue  # no rate that day: no price either
            if quote.last_known:
                continue  # an old rate stands in for a lookup, but is never stored as a price
            rate = quote.rate
            converted[day] = (close * rate * other.factor).quantize(PLACES)
        if not any(d <= first for d in converted):
            # Without the day: it comes from some portfolio's rows, and every holder sees the line.
            raise prices.PriceError(f"no {quotes.currency} price with a rate goes back far enough")
        if not tracks({d: p.close for d, p in main.items()}, converted):
            raise prices.PriceError("it doesn't track the Tel Aviv price closely enough")
    except Exception as e:  # logged; nothing stored
        _log(session, PriceSource.OTHER_LISTING.value, other.ticker, span, 0, FetchStatus.ERROR,
             _describe(e))  # fmt: skip
        report.about(
            security,
            Note(
                "earlier_prices_failed",
                f"earlier prices from {other.ticker} failed ({_describe(e)})",
                reason=reason_of(e),
            ),
            FAILURE,
        )
        report.failed = True
        return
    new: set[date] = set()
    for day, close in converted.items():
        if earliest <= day < min(main) and day not in stored:
            session.add(Price(security_id=security.id, date=day, source=PriceSource.OTHER_LISTING,
                              close=close, currency=reference.currency,
                              unit=reference.unit))  # fmt: skip
            new.add(day)
    _log(session, PriceSource.OTHER_LISTING.value, other.ticker, span, len(new),
         FetchStatus.OK if new else FetchStatus.EMPTY)  # fmt: skip

    def told(count: int) -> Note:
        return Note("earlier_prices_new", f"{count} earlier price(s) from {other.ticker} "
                    "(the same fund abroad)", count=count)  # fmt: skip

    # Only for the portfolios that need days before the main listing's, each with its own count:
    # that there are earlier prices at all comes from their rows.
    own = _own_new_days(session, security, new, until=min(main))
    report.about_holders(security, told(len(new)), {p: told(n) for p, n in own.items() if n})


def _commit(session: Session, report: RefreshReport) -> None:
    """Commit what one source fetched. A refresh running at the same time may have stored the
    same values first; theirs stay. A query made while new values are pending must not flush them
    (`session.no_autoflush`): the collision would be raised there instead of here, and end the
    refresh."""
    attempts = [o for o in session.new if isinstance(o, MarketdataFetch)]
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        report.say(
            Note(
                "stored_concurrently",
                "some values were already stored by another refresh; kept those",
            )
        )
        for a in attempts:  # the attempts still count, as failed
            _log(session, a.source, a.key, (a.range_from, a.range_to), 0, FetchStatus.ERROR,
                 "IntegrityError: stored by a concurrent refresh")  # fmt: skip
        session.commit()
