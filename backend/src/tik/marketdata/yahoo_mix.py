"""A foreign ETF's asset mix (stocks, bonds, cash) from Yahoo, stored by the refresh job as a dated
`FundYahooMix` row. See docs/plan/09-fund-metadata.md, "Fund metadata" (old#261).

Which funds: the held ETFs the fee job asks a ticker for as "bought abroad"
(`yahoo_ter.foreign_etf_ticker`: no TASE catalog entry, a price ticker that is not a TASE one) that
no better source classifies (a manual equity entry, or the catalog by ISIN: the resolver's
`FundFacts.equity`). The same session helper, throttling (one request per ticker per day, whatever
the answer, logged in `marketdata_fetches` as source `yahoo_mix`), failure notes and injectable
fetch function as `yahoo_ter`. A missing, malformed or failed answer stores nothing (a note for the
first two, a warning for a failure) and never fails the refresh.

Yahoo's field is `Ticker(symbol).funds_data.asset_classes`: fractions of 1 under cashPosition,
stockPosition, bondPosition, preferredPosition, convertiblePosition and otherPosition. A key Yahoo
leaves out is unknown, never 0. Stored as percent points (exact Decimal); only stocks, bonds and
cash are used (preferred and convertible are not stocks).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.db.enums import FetchStatus
from tik.db.models import FundMetadata, FundYahooMix, MarketdataFetch, Security
from tik.marketdata.failure import OTHER, reason_of
from tik.marketdata.yahoo_ter import _held_today, foreign_etf_ticker
from tik.notes import Note

if TYPE_CHECKING:
    from tik.marketdata.refresh import RefreshReport

# Symbol -> Yahoo's raw `asset_classes` (None: Yahoo has none); raises on a network or Yahoo error.
MixFetch = Callable[[str], object]

SOURCE = "yahoo_mix"
MARK = "yahoo_mix_for"  # fetch-log rows saying which ticker a security's Yahoo mix came from
KEYS = (
    "cashPosition",
    "stockPosition",
    "bondPosition",
    "preferredPosition",
    "convertiblePosition",
    "otherPosition",
)
SUM_MIN, SUM_MAX = Decimal("0.95"), Decimal("1.05")  # the positions' sum, as fractions


def yahoo_asset_classes(symbol: str) -> object:
    import yfinance  # heavy; only the refresh job needs it

    from tik.marketdata import yahoo_http

    yfinance.config.debug.hide_exceptions = False
    client = yahoo_http.session()  # remembers Yahoo's HTTP status, which yfinance hides
    yahoo_http.forget(client)
    yahoo_http.clear_cache()
    try:
        # The raw answer, not `funds_data.asset_classes`: with `hide_exceptions` off yfinance
        # parses three modules in a fixed order and a KeyError for any absent one hides the
        # others (a fund with no `fundProfile` would read as having no mix).
        answer = yfinance.Ticker(symbol, session=client).funds_data._fetch()
    except Exception as e:
        raise yahoo_http.failure_status(
            client, e, yahoo_http.SUMMARY, yahoo_http.TIMESERIES, unknown_ok=False
        ) from e
    return positions_of(answer)


def _plain(value: object) -> object:
    """A number as Yahoo's unformatted answer gives it: plain, or `{"raw": n, "fmt": "..."}`."""
    return value.get("raw") if isinstance(value, Mapping) else value


def positions_of(answer: object) -> dict[str, object] | None:
    """The six positions of `topHoldings` in a quoteSummary answer, plus the fund's category name
    when `fundProfile` has one; None when the answer has no `topHoldings` (no mix: not a failure).
    A missing `fundProfile` or `summaryProfile` changes nothing."""
    try:
        first = answer["quoteSummary"]["result"][0]  # type: ignore[index]
        top = first["topHoldings"]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(top, Mapping) or not top:
        return None
    out: dict[str, object] = {k: _plain(top.get(k)) for k in KEYS}
    profile = first.get("fundProfile")
    category = profile.get("categoryName") if isinstance(profile, Mapping) else None
    if isinstance(category, str):
        out[CATEGORY] = category
    return out


# A leveraged or inverse fund (a swap fund can report an ordinary basket as 100% stocks, so the
# positions can't tell): by its category or name. "Short term", "short duration", "ultrashort bond",
# "short corp bond" and the like are bond funds and pass. "Short high yield" and "short gilt" are
# how inverse bond funds are named, so they don't (a short high yield muni fund is an ordinary one).
# A false refusal only means no figure.
_SHORT_BOND = re.compile(
    r"\b(?:ultra[\s-]*)?short[\s-]*(?:term|duration|dur|maturity|dated|bonds?|treasury|government|"
    r"govt|federal|provincial|corporate|corp|credit|(?:fixed[\s-])?income|(?:high[\s-]yield[\s-]+)?muni(?:cipal)?)\b"
    r"|\bmuni (?:national|single state) short\b"  # Yahoo's (Morningstar's) categories
)
# Words that follow a factor with no space ("3xLong"), and indices fused to "Lev" ("LevDAX": a list,
# because "level" and names start with the same letters).
_AFTER_FACTOR = r"(?:\b|(?=long|short|lev|bull|bear|daily|inverse))"
_INDEX = (
    r"(?:(?:m|s|tec|div)?dax|cac|ibex|aex|smi|mib|ftse|(?:euro)?stoxx|nasdaq|msci|s&p|bund|btp)"
)
_LEVERAGED = re.compile(
    r"\b(?:leverag\w*|levered|lev|inverse|bear|ultra|ultrapro|double|triple)\b"
    rf"|\blev{_INDEX}"
    r"|\b(?:ultra)?short(?!er\b)"  # also fused: "ShortDAX"
    rf"|(?<![\w.])\d{{1,2}}(?:[.,]\d{{1,2}})?\s?x{_AFTER_FACTOR}"  # 2x, -1x, 1.5X, 3xLong
    rf"|\bx\s?[-+]?\d{{1,2}}{_AFTER_FACTOR}"
)


def leveraged_text(text: str | None) -> bool:
    """Whether a category or fund name says leveraged or inverse."""
    low = _SHORT_BOND.sub(" ", (text or "").lower())
    return _LEVERAGED.search(low) is not None


@dataclass(frozen=True)
class Mix:
    stock: Decimal  # percent points
    bond: Decimal | None
    cash: Decimal | None


MISSING, MALFORMED = "missing", "malformed"
CATEGORY = "categoryName"
CASH_FLOOR = Decimal("-0.05")  # a slightly negative cash position (a fund's pending trades)
SCALE = Decimal("0.000001")  # percent points stored: 6 places, so a residue never breaks `Money`


def _fraction(raw: object, floor: Decimal = Decimal(0)) -> Decimal | str | None:
    """One position as a fraction: a Decimal, None for a key Yahoo has no value for, or MALFORMED
    (not a plain finite number, below `floor` or above the sum's limit: a leveraged or inverse
    fund)."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int | float | Decimal):
        return MALFORMED
    try:
        value = Decimal(f"{raw:.9g}") if isinstance(raw, float) else Decimal(raw)
    except (InvalidOperation, ValueError):
        return MALFORMED
    if not value.is_finite() or not floor <= value <= SUM_MAX:
        return MALFORMED
    return value


def parse_mix(raw: object) -> Mix | str:
    """The usable mix, or MISSING (no answer, nothing in it, all zeros, or no stock figure: nothing
    to classify by) or MALFORMED (not numbers, a position negative or above 1.05, or the positions
    present not adding up to 0.95 to 1.05)."""
    if raw is None:
        return MISSING
    if not isinstance(raw, Mapping):
        return MALFORMED
    if not raw:
        return MISSING
    if leveraged_text(raw.get(CATEGORY) if isinstance(raw.get(CATEGORY), str) else None):
        return MALFORMED
    found: dict[str, Decimal] = {}
    for key in KEYS:
        value = _fraction(raw.get(key), CASH_FLOOR if key == "cashPosition" else Decimal(0))
        if value == MALFORMED:
            return MALFORMED
        if isinstance(value, Decimal):
            found[key] = value
    if not found or all(v == 0 for v in found.values()):
        return MISSING
    if not SUM_MIN <= sum(found.values(), Decimal(0)) <= SUM_MAX:
        return MALFORMED
    if "stockPosition" not in found:
        return MISSING

    def pct(key: str) -> Decimal | None:
        return (found[key] * 100).quantize(SCALE) if key in found else None

    stock = pct("stockPosition")
    assert stock is not None
    cash = pct("cashPosition")
    return Mix(stock, pct("bondPosition"), None if cash is None else max(cash, Decimal(0)))


def _entered_by_hand(session: Session, security: Security) -> bool:
    row = session.get(FundMetadata, security.id)
    return row is not None and row.is_manual and row.equity_exposure_pct is not None


def _asked_today(session: Session, ticker: str, today: date) -> list[FetchStatus]:
    return list(session.scalars(
        select(MarketdataFetch.status).where(MarketdataFetch.source == SOURCE,
                                             MarketdataFetch.key == ticker,
                                             MarketdataFetch.range_to == today)
        .order_by(MarketdataFetch.id)))  # fmt: skip


def _mark_key(ticker: str, security_id: int) -> str:
    return f"{ticker}|{security_id}"


def _marks(session: Session) -> dict[int, list[MarketdataFetch]]:
    out: dict[int, list[MarketdataFetch]] = {}
    for row in session.scalars(select(MarketdataFetch).where(MarketdataFetch.source == MARK)):
        out.setdefault(int(row.key.rsplit("|", 1)[1]), []).append(row)
    return out


def forget_yahoo_mix(session: Session, security_id: int) -> None:
    """Drop a security's Yahoo mix rows, whatever their days, and where they came from: its ticker
    changed, so they belong to another fund. Doesn't commit."""
    session.execute(delete(FundYahooMix).where(FundYahooMix.security_id == security_id))
    session.execute(
        delete(MarketdataFetch).where(
            MarketdataFetch.source == MARK, MarketdataFetch.key.endswith(f"|{security_id}")
        )
    )


def _stored_today(session: Session, ticker: str, today: date) -> Mix | None:
    """What today's answer for this ticker stored for a security that has it as its source."""
    marked = select(MarketdataFetch.key).where(
        MarketdataFetch.source == MARK,
        MarketdataFetch.range_to == today,
        MarketdataFetch.key.startswith(f"{ticker}|", autoescape=True),
    )
    ids = [int(k.rsplit("|", 1)[1]) for k in session.scalars(marked)]
    row = session.scalars(
        select(FundYahooMix).where(FundYahooMix.security_id.in_(ids), FundYahooMix.date == today,
                                   FundYahooMix.stock_pct.is_not(None))
        .order_by(FundYahooMix.security_id).limit(1)).first() if ids else None  # fmt: skip
    if row is None or row.stock_pct is None:
        return None
    return Mix(row.stock_pct, row.bond_pct, row.cash_pct)


def _store(session: Session, security: Security, ticker: str, mix: Mix, today: date) -> None:
    row = session.get(FundYahooMix, (security.id, today))
    if row is None:
        session.add(FundYahooMix(security_id=security.id, date=today, stock_pct=mix.stock,
                                 bond_pct=mix.bond, cash_pct=mix.cash))  # fmt: skip
    else:
        row.stock_pct, row.bond_pct, row.cash_pct = mix.stock, mix.bond, mix.cash
    mark = session.scalars(
        select(MarketdataFetch).where(
            MarketdataFetch.source == MARK, MarketdataFetch.key.endswith(f"|{security.id}")
        )
    ).first()
    if mark is None:
        mark = MarketdataFetch(source=MARK, key="", status=FetchStatus.OK, rows_received=1,
                               fetched_at=datetime.now(UTC))  # fmt: skip
        session.add(mark)
    mark.key, mark.range_from, mark.range_to = _mark_key(ticker, security.id), today, today
    session.flush()


def _store_all(session: Session, group: list[Security], ticker: str, mix: Mix, today: date,
               report: RefreshReport) -> None:  # fmt: skip
    """One security's failure to store doesn't undo the others' rows or the fetch log row."""
    from tik.marketdata.refresh import WARNING, _describe

    for security in group:
        try:
            with session.begin_nested():
                _store(session, security, ticker, mix, today)
        except Exception as e:
            note = Note("mix_failed", f"Yahoo's asset mix failed ({_describe(e)})",
                        provider="yahoo", reason=OTHER)  # fmt: skip
            report.about(security, note, WARNING)


def _drop_stale(session: Session, securities: list[Security], tickers: dict[int, str | None]
                ) -> None:  # fmt: skip
    """A security whose ticker is not the one its stored mix came from loses it (another fund's),
    and so does one whose name says leveraged or inverse (stored before the name was recognised)."""
    names = {s.id: s.name for s in securities}
    for security_id, marks in _marks(session).items():
        if security_id in names and (
            leveraged_text(names[security_id])
            or all(m.key.rsplit("|", 1)[0] != tickers.get(security_id) for m in marks)
        ):
            forget_yahoo_mix(session, security_id)


def _wanted(session: Session, security: Security, today: date, facts: object) -> str | None:
    """The ticker to ask for the security's mix, else None (not a fund bought abroad, or a
    better source already gives its equity: entered by hand, or the catalog by ISIN)."""
    from tik.analytics.fund_metadata import Basis, FundFacts

    ticker = foreign_etf_ticker(session, security)
    if ticker is None or _entered_by_hand(session, security):
        return None
    assert isinstance(facts, FundFacts)
    figure = facts.equity(security.id, today)
    return None if figure is not None and figure.basis is not Basis.YAHOO else ticker


def refresh_mix(
    session: Session,
    securities: list[Security],
    today: date,
    report: RefreshReport,
    fetch: MixFetch,
    retry_failed: bool = False,
) -> None:
    """Of `securities`, the funds held today that need Yahoo's mix, grouped by ticker: one request
    per ticker per day (whatever its answer), its figure stored for every such security (also for
    one that has none yet when the ticker was already asked today, from the stored answer),
    committed before the next request. After one good answer with nothing stored to reuse, one
    more request is made that day; after a missing, malformed or failed one, none, except that a
    refresh the user started (`retry_failed`) asks again when every request today failed
    (old#494)."""
    from tik.analytics.fund_metadata import FundFacts
    from tik.marketdata.refresh import WARNING, _commit, _describe, _log, label

    held = _held_today(session, today)
    facts = FundFacts(session)
    tickers = {s.id: foreign_etf_ticker(session, s) for s in securities}
    _drop_stale(session, securities, tickers)
    by_ticker: dict[str, list[Security]] = {}
    for security in securities:
        if security.id in held and (ticker := _wanted(session, security, today, facts)):
            if leveraged_text(security.name):
                text = f"{label(security)} looks leveraged or inverse: no asset mix taken"
                report.about(security, Note("mix_malformed", text), WARNING)
                continue
            by_ticker.setdefault(ticker, []).append(security)
    _commit(session, report)
    for ticker, group in by_ticker.items():
        if asked := _asked_today(session, ticker, today):
            mix = _stored_today(session, ticker, today)
            if mix is not None:
                _store_all(session, group, ticker, mix, today, report)
                _commit(session, report)
                continue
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
                note = Note("mix_failed", f"Yahoo's asset mix failed ({_describe(e)})",
                            provider="yahoo", reason=reason_of(e))  # fmt: skip
                report.about(security, note, WARNING)
            _commit(session, report)
            continue
        parsed = parse_mix(raw)
        if isinstance(parsed, str):
            _log(session, SOURCE, ticker, span, 0, FetchStatus.EMPTY)
            for security in group:
                text = f"Yahoo has no usable asset mix for {label(security)}"
                report.about(security, Note(f"mix_{parsed}", text), WARNING)
            _commit(session, report)
            continue
        _log(session, SOURCE, ticker, span, 1, FetchStatus.OK)
        _store_all(session, group, ticker, parsed, today, report)
        _commit(session, report)
