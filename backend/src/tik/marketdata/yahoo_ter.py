"""A foreign ETF's yearly expense ratio (TER) from Yahoo, stored by the refresh job as a dated
`FundFee` row (source YAHOO, `mgmt_fee_pct` = the whole TER in percent points). See
docs/plan/09-fund-metadata.md, "Fund metadata".

Which funds: held ETFs the TASE catalog doesn't list, priced from a Yahoo ticker that is not a
TASE listing (so a fund bought abroad), and the foreign ETFs listed in Tel Aviv, through the
listing abroad of the same ISIN (`fee_listings`; prices stay the Tel Aviv listing's). Israeli
funds' fees come from TASE and Maya only. Asked at most once per refresh day per ticker, whatever
the number of held securities with that ticker: the answer is stored for each of them, also for one
that has none yet when the ticker was asked earlier that day (the stored answer is reused). A
missing, malformed or failed answer stores nothing (a note for the first two, a warning for a
failure) and never fails the refresh. Yahoo's field is `info["netExpenseRatio"]`, already in
percent points (0.07 means 0.07%).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.db.enums import FeeSource, FetchStatus, SecurityKind
from tik.db.models import FundFee, FundMetadata, MarketdataFetch, Portfolio, Security
from tik.marketdata import fee_listings, fund_catalog, funder
from tik.marketdata.failure import OTHER, reason_of
from tik.marketdata.report_tickers import default_ticker
from tik.marketdata.tase import tase_number
from tik.notes import Note

if TYPE_CHECKING:
    from tik.marketdata.refresh import RefreshReport

# Symbol -> Yahoo's raw value (None: Yahoo has none); raises on a network or Yahoo error.
TerFetch = Callable[[str], object]

SOURCE = "yahoo_ter"
TER_MAX = Decimal(10)  # percent points a year: anything above is not an expense ratio


def yahoo_expense_ratio(symbol: str) -> object:
    import yfinance  # heavy; only the refresh job needs it

    from tik.marketdata import yahoo_http

    yfinance.config.debug.hide_exceptions = False
    client = yahoo_http.session()  # remembers Yahoo's HTTP status, which yfinance hides
    yahoo_http.forget(client)
    yahoo_http.clear_cache()
    try:
        return yfinance.Ticker(symbol, session=client).info.get("netExpenseRatio")
    except Exception as e:
        raise yahoo_http.failure_status(
            client, e, yahoo_http.SUMMARY, yahoo_http.TIMESERIES, unknown_ok=False
        ) from e


def parse_ter(raw: object) -> Decimal | None:
    """The value as percent points, or None when it is not a plain number in [0, TER_MAX]."""
    if raw is None or isinstance(raw, bool) or not isinstance(raw, int | float | str | Decimal):
        return None
    try:
        value = Decimal(f"{raw:.6g}") if isinstance(raw, float) else Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or not 0 <= value <= TER_MAX:
        return None
    return value


def fee_ticker(session: Session, security: Security) -> str | None:
    """The Yahoo ticker to ask for the security's fee, else None: a Tel Aviv foreign ETF's listing
    abroad of the same ISIN (none when the file withholds it or carries the issuer's figure), or
    the price ticker of a fund bought abroad."""
    if security.kind is SecurityKind.ETF and (
        listing := fee_listings.listing_for(tase_number(security))
    ):
        return listing.ticker if listing.issuer is None else None
    return foreign_etf_ticker(session, security)


def foreign_etf_ticker(session: Session, security: Security) -> str | None:
    """The Yahoo ticker of an ETF bought abroad, else None."""
    if security.kind is not SecurityKind.ETF or security.currency == "ILS":
        return None  # bought in Tel Aviv, whatever ticker it was given
    if (number := tase_number(security)) and fund_catalog.lookup(number) is not None:
        return None
    ticker = default_ticker(session, security)
    if ticker is None or ticker == funder.FUNDER or ticker.endswith((".TA", "=X", "-USD")):
        return None
    return ticker


def _held_today(session: Session, today: date) -> set[int]:
    from tik.reconcile.fund_questions import held_security_ids

    held: set[int] = set()
    for portfolio_id in session.scalars(select(Portfolio.id)):
        held |= held_security_ids(session, portfolio_id, today)
    return held


def _entered_by_hand(session: Session, security: Security) -> bool:
    row = session.get(FundMetadata, security.id)
    return row is not None and row.is_manual and (
        row.ter_pct is not None or row.mgmt_fee_pct is not None
    )  # fmt: skip


def _asked_today(session: Session, ticker: str, today: date) -> list[FetchStatus]:
    """The statuses of today's requests for the ticker (none: not asked yet)."""
    return list(session.scalars(
        select(MarketdataFetch.status).where(MarketdataFetch.source == SOURCE,
                                             MarketdataFetch.key == ticker,
                                             MarketdataFetch.range_to == today)
        .order_by(MarketdataFetch.id)))  # fmt: skip


MARK = "yahoo_ter_for"  # fetch-log rows saying which ticker a security's Yahoo fee rows came from


def _mark_key(ticker: str, security_id: int) -> str:
    return f"{ticker}|{security_id}"


def _marks(session: Session) -> dict[int, list[MarketdataFetch]]:
    """Per security, the log rows that say which ticker its stored Yahoo fees came from."""
    out: dict[int, list[MarketdataFetch]] = {}
    for row in session.scalars(select(MarketdataFetch).where(MarketdataFetch.source == MARK)):
        out.setdefault(int(row.key.rsplit("|", 1)[1]), []).append(row)
    return out


def forget_yahoo_fees(session: Session, security_id: int) -> None:
    """Drop a security's Yahoo fee rows, whatever their days, and where they came from: its fee
    ticker changed, so they belong to another fund. A manual fee (fund_metadata) is not touched.
    Doesn't commit."""
    session.execute(delete(FundFee).where(FundFee.security_id == security_id,
                                          FundFee.source == FeeSource.YAHOO))  # fmt: skip
    session.execute(
        delete(MarketdataFetch).where(
            MarketdataFetch.source == MARK, MarketdataFetch.key.endswith(f"|{security_id}")
        )
    )


def _stored_today(session: Session, ticker: str, today: date) -> Decimal | None:
    """What today's answer for this ticker stored for a security that has it as its source."""
    marked = select(MarketdataFetch.key).where(
        MarketdataFetch.source == MARK,
        MarketdataFetch.range_to == today,
        MarketdataFetch.key.startswith(f"{ticker}|", autoescape=True),
    )
    ids = [int(k.rsplit("|", 1)[1]) for k in session.scalars(marked)]
    if not ids:
        return None
    return session.scalar(
        select(FundFee.mgmt_fee_pct).where(FundFee.security_id.in_(ids),
                                           FundFee.source == FeeSource.YAHOO,
                                           FundFee.date_to == today,
                                           FundFee.mgmt_fee_pct.is_not(None))
        .order_by(FundFee.security_id).limit(1))  # fmt: skip


def _store(session: Session, security: Security, ticker: str, ter: Decimal, today: date) -> None:
    last = session.scalars(
        select(FundFee).where(FundFee.security_id == security.id,
                              FundFee.source == FeeSource.YAHOO)
        .order_by(FundFee.date_from.desc()).limit(1)).first()  # fmt: skip
    if last is not None and last.mgmt_fee_pct == ter:
        last.date_to = max(last.date_to, today)  # same figure: one run, as for Maya's rows
    elif last is not None and last.date_from == today:
        last.mgmt_fee_pct, last.date_to = ter, today  # asked again today: the row is replaced
    else:
        session.add(FundFee(security_id=security.id, date_from=today, date_to=today,
                            source=FeeSource.YAHOO, mgmt_fee_pct=ter))  # fmt: skip
    key = _mark_key(ticker, security.id)
    mark = session.scalars(
        select(MarketdataFetch).where(
            MarketdataFetch.source == MARK, MarketdataFetch.key.endswith(f"|{security.id}")
        )
    ).first()
    if mark is None:
        mark = MarketdataFetch(source=MARK, key=key, status=FetchStatus.OK, rows_received=1,
                               fetched_at=datetime.now(UTC))  # fmt: skip
        session.add(mark)
    mark.key, mark.range_from, mark.range_to = key, today, today
    session.flush()


def _store_all(session: Session, group: list[Security], ticker: str, ter: Decimal, today: date,
               report: RefreshReport) -> None:  # fmt: skip
    """One security's failure to store doesn't undo the others' rows or the fetch log row."""
    from tik.marketdata.refresh import WARNING, _describe

    for security in group:
        try:
            with session.begin_nested():
                _store(session, security, ticker, ter, today)
        except Exception as e:
            note = Note(
                "ter_failed",
                f"Yahoo's expense ratio failed ({_describe(e)})",
                provider="yahoo",
                reason=OTHER,
            )
            report.about(security, note, WARNING)


def _drop_stale(session: Session, securities: list[Security], tickers: dict[int, str | None]
                ) -> None:  # fmt: skip
    """A security whose fee ticker is not the one its stored Yahoo fees came from (a report gave
    it another, the mapping changed or was withdrawn) loses them: they were another fund's."""
    for security_id, marks in _marks(session).items():
        if any(s.id == security_id for s in securities) and all(
            m.key.rsplit("|", 1)[0] != tickers.get(security_id) for m in marks
        ):
            forget_yahoo_fees(session, security_id)


def refresh_ter(
    session: Session,
    securities: list[Security],
    today: date,
    report: RefreshReport,
    fetch: TerFetch,
    retry_failed: bool = False,
) -> None:
    """Of `securities`, the funds held today with no fee entered by hand, grouped by the ticker
    their fee is asked for: one request per ticker per day (whatever its answer, logged in
    marketdata_fetches), its figure stored for every such security, committed before the next
    request so no write lock is held through the network. A security that has no row yet when its
    ticker was already asked today (imported after the refresh, or the first one's turn passed)
    gets the figure the earlier answer stored; after a failed or empty answer there is nothing
    to reuse and no second request. After one good answer with nothing stored to reuse, one more
    request is made that day. A refresh the user started (`retry_failed`) also asks again when
    every request today failed (old#494)."""
    from tik.marketdata.refresh import WARNING, _commit, _describe, _log, label

    held = _held_today(session, today)
    tickers = {s.id: fee_ticker(session, s) for s in securities}
    _drop_stale(session, securities, tickers)
    by_ticker: dict[str, list[Security]] = {}
    for security in securities:
        ticker = tickers[security.id]
        if ticker is not None and security.id in held and not _entered_by_hand(session, security):
            by_ticker.setdefault(ticker, []).append(security)
    _commit(session, report)
    for ticker, group in by_ticker.items():
        if asked := _asked_today(session, ticker, today):
            ter = _stored_today(session, ticker, today)
            if ter is not None:
                _store_all(session, group, ticker, ter, today, report)
                _commit(session, report)
                continue
            # One good answer and nothing stored to reuse (a fee dropped after a ticker change,
            # or the day of the upgrade): ask once more. Every other history stops for the day.
            if asked != [FetchStatus.OK] and not (
                retry_failed and all(s is FetchStatus.ERROR for s in asked)
            ):
                continue
        span = (today, today)
        try:
            raw = fetch(ticker)
        except Exception as e:
            _log(session, SOURCE, ticker, span, 0, FetchStatus.ERROR, _describe(e))
            for security in group:
                note = Note(
                    "ter_failed",
                    f"Yahoo's expense ratio failed ({_describe(e)})",
                    provider="yahoo",
                    reason=reason_of(e),
                )
                report.about(security, note, WARNING)
            _commit(session, report)
            continue
        ter = parse_ter(raw)
        if ter is None:
            _log(session, SOURCE, ticker, span, 0, FetchStatus.EMPTY)
            code = "ter_missing" if raw is None else "ter_malformed"
            for security in group:
                report.about(security, Note(code, f"Yahoo has no usable expense ratio for "
                                                  f"{label(security)}"), WARNING)  # fmt: skip
            _commit(session, report)
            continue
        _log(session, SOURCE, ticker, span, 1, FetchStatus.OK)
        _store_all(session, group, ticker, ter, today, report)
        _commit(session, report)
