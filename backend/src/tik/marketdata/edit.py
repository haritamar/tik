"""The portfolio's edits to market data: a security's ticker and manual prices. Shared by the CLI
and the API, so both apply the same checks."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, and_, delete, func, not_, select
from sqlalchemy.orm import Session

from tik.db.enums import PriceSource, PriceUnit, SecurityKind, SplitSource
from tik.db.models import Price, Security, SecuritySplit
from tik.marketdata.catalog import catalog
from tik.marketdata.funder import FUNDER
from tik.marketdata.kinds import reclassify
from tik.marketdata.prices import (
    ADJUSTED_SOURCES,
    PRIORITY,
    PriceError,
    in_major,
    ticker_for,
    yahoo_ticker,
)
from tik.marketdata.report_tickers import default_ticker, report_tickers
from tik.marketdata.splits import split_factor
from tik.marketdata.tase import tase_number
from tik.marketdata.yahoo_mix import forget_yahoo_mix
from tik.marketdata.yahoo_ter import fee_ticker, foreign_etf_ticker, forget_yahoo_fees


def ticker_origin(session: Session, security: Security) -> tuple[str | None, str | None]:
    """The ticker prices are fetched with, and where it comes from: "set" (by the user),
    "catalog", "default" (crypto or Funder), "reports" (named in a holdings report) or "found"
    (found by the refresh job and checked against report prices, old#547)."""
    return ticker_origins(session, [security])[security.id]


def ticker_origins(
    session: Session, securities: Iterable[Security]
) -> dict[int, tuple[str | None, str | None]]:
    """`ticker_origin` for many securities in a fixed number of queries, by security id."""
    found: dict[int, tuple[str | None, str | None]] = {}
    unset: dict[int, Security] = {}
    for security in securities:
        current = ticker_for(security)
        if current is None:
            unset[security.id] = security
        elif security.ticker:
            found[security.id] = current, "set"
        else:
            in_catalog = catalog().get(tase_number(security) or "") == current
            found[security.id] = current, "catalog" if in_catalog else "default"
    for security_id, from_reports in report_tickers(session, list(unset.values())).items():
        if from_reports:
            found[security_id] = from_reports, "reports"
        elif (own := unset[security_id].found_ticker) is not None:
            found[security_id] = own, "found"
        else:
            found[security_id] = None, None
    return found


def needs_reset(security: Security, ticker: str | None) -> bool:
    """Whether `ticker`, the one in use, gives prices in another unit than the stored ones, which
    came from it: the refresh refuses them until it is reset. Closes another ticker brought (a
    default that changed since) aren't in its way: the refresh replaces them once its own pass."""
    return ticker is not None and security.unit_changed and security.priced_ticker in (None, ticker)


def set_ticker(session: Session, security: Security, given: str | None) -> str | None:
    """Set (or clear, with None or blank) the ticker; a Google Finance form is converted. Prices
    fetched with the old ticker are dropped, since they belong to another symbol; when the symbol
    in use is still the same one they stay (`replace_ticker`). When the ticker's unit changed
    (`needs_reset`), giving what is already set (None when nothing is) is the reset: the
    prices go. Raises PriceError for a ticker that can't be used. Doesn't commit."""
    given = (given or "").strip()
    ticker = yahoo_ticker(given) if given else None
    if ticker == FUNDER and tase_number(security) is None:
        raise PriceError("Funder prices need a TASE security number (a shekel security's)")
    if ticker is not None:
        security.no_ticker = False  # a ticker answers the question the "no ticker" answer settled
    # The same ticker again changes nothing, but for the reset the refresh asks for.
    if ticker != security.ticker or needs_reset(security, default_ticker(session, security)):
        replace_ticker(session, security, lambda: setattr(security, "ticker", ticker))
    return ticker


# What a security's ticker brings: its own closes, and the ones fitted to them.
TICKER_SOURCES = (PriceSource.YFINANCE, PriceSource.FUNDER, PriceSource.OTHER_LISTING)


def ticker_sources(security: Security) -> tuple[PriceSource, ...]:
    """`TICKER_SOURCES`, without Funder for a bond: its page is found by the security number,
    whatever the ticker, so another ticker says nothing against those prices."""
    if security.kind is SecurityKind.BOND:
        return tuple(s for s in TICKER_SOURCES if s is not PriceSource.FUNDER)
    return TICKER_SOURCES


def has_fetched_prices(session: Session, security: Security) -> bool:
    """Whether any close its ticker brought is stored."""
    found = select(Price.date).where(
        Price.security_id == security.id, Price.source.in_(ticker_sources(security))
    )
    return session.scalar(found.limit(1)) is not None


def forget_prices(session: Session, security: Security) -> None:
    """Drop what the security's ticker brought: its fetched closes and Yahoo's splits. Manual prices
    and splits, a Maya file's prices and a bond's from Funder stay. Doesn't commit."""
    session.execute(
        delete(Price).where(
            Price.security_id == security.id, Price.source.in_(ticker_sources(security))
        )
    )
    session.execute(
        delete(SecuritySplit).where(
            SecuritySplit.security_id == security.id, SecuritySplit.source == SplitSource.YFINANCE
        )
    )
    security.priced_ticker = None
    security.unit_changed = False
    session.flush()


def replace_ticker(
    session: Session, security: Security, change: Callable[[], None], *, keep_prices: bool = False
) -> None:
    """Apply `change` (which changes where the security's ticker comes from) and drop what the
    old symbol brought: fetched prices, Yahoo's splits, and its Yahoo fee and asset mix when the
    fee or fund ticker changes; then reclassify it. When the prices came from the symbol now in
    use (the catalog's, now set by hand), they and the splits stay, since the source may not give
    them again (Yahoo has only a bond's latest day and nothing of a delisted share, Funder about a
    year), unless its unit changed: they block new ones. `keep_prices`: they stay
    whatever the symbol. Doesn't commit."""
    # The symbol the prices came from: a default that changed since the last refresh isn't it.
    ticker_before = security.priced_ticker or default_ticker(session, security)
    fee_before = fee_ticker(session, security)
    mix_before = foreign_etf_ticker(session, security)
    reset = needs_reset(security, default_ticker(session, security))
    change()
    session.flush()
    if not keep_prices and (reset or default_ticker(session, security) != ticker_before):
        forget_prices(session, security)
    if fee_ticker(session, security) != fee_before:
        forget_yahoo_fees(session, security.id)  # another symbol: not this fund's ratio
    if foreign_etf_ticker(session, security) != mix_before:
        forget_yahoo_mix(session, security.id)  # nor its asset mix
    reclassify(session, security)


ISRAEL = ZoneInfo("Asia/Jerusalem")
EARLIEST_PRICE = date(1970, 1, 1)
# A price this many times above or below the stored price nearest its day is almost surely in
# the wrong unit (shekels typed as agorot, or the reverse: 100x), so it is only stored when
# confirmed. Nearest, not latest: a fund that grew 20x over the years isn't flagged for its old
# prices, and one wrong price confirmed by mistake only sways the days around it.
MISMATCH_FACTOR = 20


class PriceDateError(PriceError):
    """A manual price's day is in the future (in Israel) or implausibly early."""

    def __init__(self, message: str, future: bool) -> None:
        self.future = future
        super().__init__(message)


class UnitMismatchError(PriceError):
    """A manual price far from the stored price nearest its day: confirm it, or fix it."""

    def __init__(self, nearest: Price, unit: PriceUnit) -> None:
        self.nearest = nearest
        # Agorot against shekels is the likely slip; otherwise it's the price or its unit.
        self.agorot = PriceUnit.AGOROT in (unit, nearest.unit)
        question = (
            "the wrong unit (agorot or shekels)?" if self.agorot else "check the price and its unit"
        )
        super().__init__(
            f"far from the stored price nearest that day, {nearest.close} ({nearest.unit}) on "
            f"{nearest.date:%d/%m/%Y}: {question}"
        )


def nearest_price(
    session: Session,
    security: Security,
    day: date,
    besides: tuple[date, PriceSource] | None = None,
    currency: str | None = None,
) -> Price | None:
    """The stored price nearest `day`: the latest on or before it, else the earliest after it
    (on its day, the source that wins), leaving out `besides`; only `currency`'s when given."""
    keep: ColumnElement[bool] = Price.security_id == security.id
    if currency is not None:
        keep = and_(keep, Price.currency == currency)
    if besides is not None:
        keep = and_(keep, not_(and_(Price.date == besides[0], Price.source == besides[1])))
    found = session.scalar(select(func.max(Price.date)).where(keep, Price.date <= day))
    if found is None:
        found = session.scalar(select(func.min(Price.date)).where(keep, Price.date > day))
    if found is None:
        return None
    rows = session.scalars(select(Price).where(keep, Price.date == found))
    return min(rows, key=lambda p: PRIORITY[p.source])


def check_manual_price(security: Security, day: date, close: Decimal) -> str:
    """The currency a manual price is in, once it can be stored (PriceError when it can't)."""
    if security.currency is None:
        raise PriceError("the security has no currency yet")
    if not close.is_finite() or close <= 0:
        raise PriceError("give a positive price")
    if close.normalize().as_tuple().exponent < -12:  # type: ignore[operator]
        raise PriceError("at most 12 decimal places")
    if day > datetime.now(ISRAEL).date():
        raise PriceDateError("the date can't be in the future", future=True)
    if day < EARLIEST_PRICE:
        raise PriceDateError(f"the date can't be before {EARLIEST_PRICE:%d/%m/%Y}", future=False)
    return security.currency


def far_from(
    session: Session, security: Security, day: date, close: Decimal, unit: PriceUnit
) -> Price | None:
    """The stored price nearest `day`, when this one is more than MISMATCH_FACTOR times off it."""
    nearest = nearest_price(
        session, security, day, besides=(day, PriceSource.MANUAL), currency=security.currency
    )
    if nearest is None:
        return None
    # The nearest price in the terms of `day`: Yahoo's closes are split-adjusted (as of today),
    # everything else as traded on its own day.
    splits = [(sp.date, sp.ratio) for sp in session.scalars(
        select(SecuritySplit).where(SecuritySplit.security_id == security.id))]  # fmt: skip
    factor = split_factor(day, splits)
    if nearest.source not in ADJUSTED_SOURCES:
        factor /= split_factor(nearest.date, splits)
    ratio = in_major(close, unit) / (in_major(nearest.close, nearest.unit) * factor)
    return nearest if ratio > MISMATCH_FACTOR or ratio * MISMATCH_FACTOR < 1 else None


def set_manual_price(
    session: Session,
    security: Security,
    day: date,
    close: Decimal,
    unit: PriceUnit | None = None,
    confirm: bool = False,
) -> Price:
    """Record (or replace) the portfolio's price for a day, in the security's currency. Raises
    PriceError when it can't be stored, and UnitMismatchError, unless `confirm`, when it is more
    than MISMATCH_FACTOR times off the stored price nearest `day`. Doesn't commit."""
    currency = check_manual_price(security, day, close)
    unit = unit or security.price_unit
    if not confirm and (nearest := far_from(session, security, day, close, unit)) is not None:
        raise UnitMismatchError(nearest, unit)
    price = session.get(Price, (security.id, day, PriceSource.MANUAL))
    if price is None:
        price = Price(security_id=security.id, date=day, source=PriceSource.MANUAL,
                      close=close, currency=currency, unit=unit)  # fmt: skip
        session.add(price)
    else:
        price.close, price.unit, price.currency = close, unit, currency
    return price


class SplitRefused(PriceError):
    """A split tik won't record by hand; `code` says why, for the UI to word."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


def check_manual_split(
    session: Session, security: Security, day: date, ratio: Decimal
) -> SecuritySplit | None:
    """The split stored on the day, once this one can be recorded there (PriceError when not)."""
    if security.kind in (SecurityKind.CRYPTO, SecurityKind.CASH) or (
        security.price_unit is PriceUnit.CRYPTO
    ):
        raise SplitRefused("a coin or a currency has no stock splits", "split_not_supported")
    if not ratio.is_finite() or ratio <= 0 or ratio == 1:
        raise PriceError(
            "give a positive ratio other than 1 (100 for 1:100, 0.1 for a reverse split)"
        )
    if ratio.normalize().as_tuple().exponent < -12:  # type: ignore[operator]
        raise PriceError("at most 12 decimal places")
    if day < EARLIEST_PRICE or day > datetime.now(ISRAEL).date():
        raise PriceDateError("the date must be a past day", future=day >= EARLIEST_PRICE)
    split = session.get(SecuritySplit, (security.id, day))
    if split is not None and split.source is SplitSource.YFINANCE and split.ratio != ratio:
        raise SplitRefused(
            f"the price source already lists a split on that day, of {split.ratio}. If that "
            "ratio is wrong, tell us through the app's feedback button",
            "split_listed",
        )
    return split


def set_manual_split(session: Session, security: Security, day: date, ratio: Decimal) -> None:
    """Record (or replace) a split by hand: `ratio` new units per old one, from `day`, the first
    day trading at the new terms. For one Yahoo doesn't list: a day Yahoo lists a split for keeps
    that one (the same ratio is fine, another is refused: removing the override would otherwise
    leave the day without the listed split until the next refresh). Not for crypto or cash, which
    have no splits. Doesn't commit."""
    split = check_manual_split(session, security, day, ratio)
    if split is None:
        session.add(SecuritySplit(security_id=security.id, date=day, ratio=ratio,
                                  source=SplitSource.MANUAL))  # fmt: skip
    elif split.source is not SplitSource.YFINANCE:
        split.ratio, split.source = ratio, SplitSource.MANUAL


def remove_manual_split(session: Session, security: Security, day: date) -> None:
    """Remove a split recorded by hand. Fetched ones are Yahoo's, and the refresh keeps them in
    step with its list. Doesn't commit."""
    split = session.get(SecuritySplit, (security.id, day))
    if split is None or split.source is not SplitSource.MANUAL:
        raise PriceError("no split recorded by hand on that date")
    session.delete(split)
