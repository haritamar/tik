"""Security prices: tickers, unit calibration and lookup. See docs/plan/08-market-data.md, "Prices".

Yahoo has Tel Aviv securities by symbol, not by security number, so each security gets a ticker
once (`securities.ticker`) unless the catalog has one. People often know the Google Finance form
(`TLV:IS.FF201`), so that is accepted and converted (`IS-FF201.TA`). Crypto defaults to
`<asset>-USD`.
"""

from __future__ import annotations

import bisect
import calendar
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, localcontext

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import KindSource, PriceSource, PriceUnit, SecurityKind, TransactionType
from tik.db.models import Account, HoldingsSnapshot, Price, Security, SecuritySplit, Transaction
from tik.marketdata.catalog import BOND, catalog, listing_kind
from tik.marketdata.splits import Split, split_factor
from tik.marketdata.tase import tase_number
from tik.reconcile.early_reports import Cut, early_cuts

# Google Finance exchange prefix -> Yahoo suffix.
GOOGLE_EXCHANGES = {
    "TLV": ".TA",
    "LON": ".L",
    "ETR": ".DE",
    "FRA": ".F",
    "AMS": ".AS",
    "EPA": ".PA",
    "BIT": ".MI",
    "SWX": ".SW",
    "TSE": ".TO",
    "NASDAQ": "",
    "NYSE": "",
    "NYSEARCA": "",
    "NYSEAMERICAN": "",
    "BATS": "",
}
TICKER_RE = re.compile(r"^\^?[A-Z0-9][A-Z0-9.\-=]{0,30}$")


class PriceError(RuntimeError):
    pass


class NoPrices(PriceError):
    """The source has no prices for the ticker at all."""


class QuoteMismatch(PriceError):
    """The source quotes the security in another currency or unit than tik holds for it."""


def yahoo_ticker(text: str) -> str:
    """A Yahoo ticker from either a Yahoo ticker or a Google Finance one (`EXCHANGE:SYMBOL`), or
    "FUNDER" for an Israeli mutual fund priced from Funder."""
    text = text.strip().upper()
    if text == "FUNDER":
        return text
    if ":" in text:
        exchange, _, symbol = text.partition(":")
        if exchange not in GOOGLE_EXCHANGES:
            raise PriceError(f"unknown Google Finance exchange {exchange!r}; give the Yahoo ticker")
        # Yahoo writes share classes and series with a dash: TLV:IS.FF201 -> IS-FF201.TA,
        # NYSE:BRK.B -> BRK-B, LON:BT.A -> BT-A.L.
        text = symbol.strip().replace(".", "-") + GOOGLE_EXCHANGES[exchange]
    if not TICKER_RE.match(text):
        raise PriceError(f"{text!r} doesn't look like a ticker")
    return text


def known_not_a_fund(security: Security) -> bool:
    """Whether it is known not to be a mutual fund, so that neither Funder nor Maya has a page for
    it: a bond or a share (never a default kind), or an ETF because the user said so."""
    return security.kind in (SecurityKind.BOND, SecurityKind.STOCK) or (
        security.kind is SecurityKind.ETF and security.kind_source is KindSource.MANUAL
    )


def ticker_for(security: Security) -> str | None:
    """The security's ticker: the one it was given, else `<asset>-USD` for crypto, else for a
    shekel TASE security the catalog's (ETFs, shares and bonds, `tik.marketdata.catalog`) or Funder
    (Israeli mutual funds; never for what is known not to be one, which without a catalog ticker
    is priced from its reports)."""
    if security.ticker:
        return security.ticker
    if security.price_unit is PriceUnit.CRYPTO:
        return f"{security.symbol.split('.')[0]}-USD" if security.symbol else None
    if number := tase_number(security):
        return catalog().get(number, None if known_not_a_fund(security) else "FUNDER")
    return None


# Yahoo's minor-unit currencies: prices in hundredths. PriceUnit.AGOROT means "hundredths of the
# currency" (agorot, pence).
MINOR_CURRENCIES = {"ILA": "ILS", "GBp": "GBP", "GBX": "GBP"}


def source_unit(ticker: str, currency: str | None) -> tuple[str | None, PriceUnit]:
    """The currency and unit of a ticker's prices, from the currency Yahoo reports."""
    if ticker.endswith("-USD"):
        return "USD", PriceUnit.CRYPTO
    if currency in ("ILA", "GBp", "GBX"):
        return MINOR_CURRENCIES[currency], PriceUnit.AGOROT
    if currency is None and ticker.endswith(".TA"):
        return "ILS", PriceUnit.AGOROT
    return currency, PriceUnit.MAJOR


# How far a source close may be from a report price on (about) the same day and still be the
# same security: a couple of days of market moves.
CALIBRATION_TOLERANCE = Decimal("0.05")
# The same for a bond priced by its catalog ticker: Yahoo has the day's last trade, a report TASE's
# closing price, and for a thinly traded bond they can be several percent apart. The catalog already
# checked the ticker by a day's trading (by its exact close, if it had no trades). No wider than
# `splits.MEDIAN_TOLERANCE`, the next check, which would refuse a lone report's price further off.
BOND_TOLERANCE = Decimal("0.10")


def report_tolerance(security: Security, ticker: str) -> Decimal:
    """How far `ticker`'s close may be from the security's holdings report price."""
    number = tase_number(security)
    if number and listing_kind(number) == BOND and catalog().get(number) == ticker:
        return BOND_TOLERANCE
    return CALIBRATION_TOLERANCE


def calibrate(
    source_close: Decimal,
    report_price: Decimal,
    report_unit: PriceUnit,
    tolerance: Decimal = CALIBRATION_TOLERANCE,
) -> PriceUnit:
    """The unit of the source's prices, from a report price on (about) the same day: same unit
    (ratio ≈ 1), agorot vs shekels (≈ 100 or ≈ 1/100). Anything else is the wrong ticker."""
    if report_price <= 0:
        raise PriceError("the holdings report price isn't positive")
    ratio = source_close / report_price
    if abs(ratio - 1) <= tolerance:
        return report_unit
    if report_unit is PriceUnit.MAJOR and abs(ratio / 100 - 1) <= tolerance:
        return PriceUnit.AGOROT
    if report_unit is PriceUnit.AGOROT and abs(ratio * 100 - 1) <= tolerance:
        return PriceUnit.MAJOR
    off = (ratio - 1) * 100
    raise PriceError(f"the source price is {off:+.1f}% off the holdings report: wrong ticker?")


def in_major(price: Decimal, unit: PriceUnit) -> Decimal:
    """Shekels (or dollars) per unit; agorot are hundredths."""
    return price / 100 if unit is PriceUnit.AGOROT else price


# Same date: a manual price wins, then fetched closes (Funder, then the files from Maya and
# from TASE's site: the same TASE data), then the report, then the same fund's listing abroad, then
# a nearby trade.
PRIORITY = {
    PriceSource.MANUAL: 0,
    PriceSource.YFINANCE: 1,
    PriceSource.FUNDER: 2,
    PriceSource.MAYA_FILE: 3,
    PriceSource.TASE_FILE: 4,
    PriceSource.GSHEET: 5,
    PriceSource.HOLDINGS_REPORT: 6,
    PriceSource.OTHER_LISTING: 7,
    PriceSource.TRANSACTION: 8,
}
ADJUSTED_SOURCES = (PriceSource.YFINANCE, PriceSource.OTHER_LISTING)
MAX_STALE_DAYS = 10
STALE_REPORT_DAYS = 7  # a bank statement may print a price from up to a week earlier
# A money-market fund grows with the Bank of Israel rate less its fees, so a day estimated between
# two known prices at most this many calendar months apart is off by hundredths of a percent: no
# caveat (decided with the maintainer, 21/11/2026). A longer gap keeps it.
MONEY_MARKET_GAP_MONTHS = 2
# An estimate between two prices at most this many days apart (a fund priced by its monthly
# statements) is close enough; over a longer gap it is rough, and counts towards the warning about
# an account's estimated prices (decided with the maintainer, 11/12/2026).
SHORT_GAP_DAYS = 45
TRADE_WINDOW_DAYS = 7  # a trade's price stands in for about 5 business days around it


def within_months(earlier: date, later: date, months: int) -> bool:
    """`later` is at most `months` calendar months after `earlier` (31/12 plus two months is the
    last day of February)."""
    years, month = divmod(earlier.month - 1 + months, 12)
    year = earlier.year + years
    day = min(earlier.day, calendar.monthrange(year, month + 1)[1])
    return later <= date(year, month + 1, day)


@dataclass(frozen=True)
class PriceQuote:
    price: Decimal  # in major units (shekels, dollars)
    currency: str
    day: date
    source: PriceSource
    # An estimate between two real prices (the days of the earlier and the later); never stored.
    estimated_between: tuple[date, date] | None = None
    # The newest price before the day, however old (nothing nearer applied); never stored.
    # `day` is then the day that price is from.
    last_known: bool = False
    # Nothing priced it before the day (old#444): "cost", what was paid per unit for it then (a
    # purchase without a price), or "first_price", its first price after the day, held back.
    # `day` is then the day that cost or price is from. Never stored.
    held: str | None = None

    @property
    def interpolated(self) -> bool:
        return self.estimated_between is not None

    @property
    def estimated(self) -> bool:
        """Estimated rather than read (between two prices, or held from a cost or a later
        price): the days Data suggests a price file for."""
        return self.interpolated or self.held is not None

    @property
    def rough(self) -> bool:
        """An estimate that may be far off: held from a cost or a later price, or between two
        prices more than SHORT_GAP_DAYS apart."""
        if self.estimated_between is None:
            return self.held is not None
        lo, hi = self.estimated_between
        return hi - lo > timedelta(days=SHORT_GAP_DAYS)

    @property
    def approximate(self) -> bool:
        return (
            self.estimated
            or self.last_known
            or self.source
            in (
                PriceSource.TRANSACTION,
                PriceSource.OTHER_LISTING,
            )
        )


@dataclass(frozen=True)
class PricePoint:
    day: date
    source: PriceSource
    price: Decimal
    unit: PriceUnit
    currency: str
    # A transfer's price may be a cost basis, not a market price: it is used only when there is
    # no market price (a close, a report or manual price, a buy or sell) to use. Set only on
    # `PriceSource.TRANSACTION` points.
    basis: bool = False
    # What a purchase without a price paid per unit (its amount over its units): a cost, used
    # only on a day nothing priced before (old#444). Set only on `PriceSource.TRANSACTION` points.
    cost: bool = False


def _first_of_newest_day(trades: list[PricePoint], day: date) -> PricePoint | None:
    """The newest of `trades` (sorted by day) before `day`, the first of its day when several
    share it."""
    end = bisect.bisect_left(trades, day, key=lambda t: t.day)
    if not end:
        return None
    return trades[bisect.bisect_left(trades, trades[end - 1].day, key=lambda t: t.day)]


def _first_after(trades: list[PricePoint], day: date) -> PricePoint | None:
    """The first of `trades` (sorted by day) after `day`."""
    start = bisect.bisect_right(trades, day, key=lambda t: t.day)
    return trades[start] if start < len(trades) else None


def _nearest(trades: list[PricePoint], day: date) -> PricePoint | None:
    """The one of `trades` nearest `day` within the trade window (the earlier on a tie)."""
    near = [t for t in trades if abs((t.day - day).days) <= TRADE_WINDOW_DAYS]
    return min(near, key=lambda t: (abs((t.day - day).days), t.day), default=None)


class PriceTable:
    """One security's prices from every source, looked up by day."""

    def __init__(
        self,
        points: Iterable[PricePoint],
        splits: Iterable[Split] = (),
        early: Sequence[PricePoint] = (),
    ) -> None:
        """`early`: prices of reports from before an account's transactions, used only for a day
        that nothing else prices (so adding such a report never changes a figure)."""
        points, splits = list(points), list(splits)
        self.with_early = PriceTable([*points, *early], splits) if early else None
        best: dict[date, PricePoint] = {}
        # Trades at zero or below (a bonus issue's) say nothing about the price and are left out.
        self.trades: list[PricePoint] = []  # buys and sells: market prices
        self.transfers: list[PricePoint] = []  # maybe cost bases
        self.costs: list[PricePoint] = []  # what purchases without a price paid per unit
        self.splits = splits
        for p in points:
            if splits and p.source in ADJUSTED_SOURCES:
                # Yahoo's closes are split-adjusted, and so are the other listing's prices, fitted
                # to them; every other source is as traded.
                p = replace(p, price=p.price * split_factor(p.day, splits))
            if p.source is PriceSource.TRANSACTION:
                if p.price > 0:
                    (self.costs if p.cost else self.transfers if p.basis else self.trades).append(p)
            elif p.day not in best or PRIORITY[p.source] < PRIORITY[best[p.day].source]:
                best[p.day] = p
        self.days = sorted(best)
        self.best = best
        self.trades.sort(key=lambda p: p.day)
        self.transfers.sort(key=lambda p: p.day)
        self.costs.sort(key=lambda p: p.day)

    def quote(self, day: date) -> PriceQuote:
        """The price on `day` (`_quote`); from the early reports too when there is no other; else,
        when nothing prices the day, held from a cost or a later price (`_held`)."""
        try:
            return self._quote(day)
        except PriceError:
            if self.with_early is not None:
                try:
                    return self.with_early._quote(day)
                except PriceError:
                    pass
        try:
            return self._held(day)
        except PriceError:
            if self.with_early is None:
                raise
            return self.with_early._held(day)

    def _held(self, day: date) -> PriceQuote:
        """A day with nothing priced before it (decided with the maintainer, 11/12/2026, old#444):
        what it was bought for, per unit, on or before the day (a purchase without a price), held
        flat until its first price; failing that, its first price after the day (any source, a
        transfer's only when there is no other), held back. So one security never cuts an
        account's history. Labelled as its own kind; fails only when there is neither."""
        if self._before(day) is not None:
            raise PriceError(f"no price on or shortly before {day}")
        i = bisect.bisect_right(self.costs, day, key=lambda p: p.day)
        p = self.costs[i - 1] if i else self._after(day, transfers=True)
        if p is None or p.price <= 0:
            raise PriceError(f"no price on or shortly before {day}")
        held = "cost" if p.cost else "first_price"
        return PriceQuote(self._carried(p, day), p.currency, p.day, p.source, held=held)

    def never_rough(self, first: date, last: date) -> bool:
        """Whether the closes, report and manual prices alone show that no day from `first` to
        `last` has a rough estimate (`PriceQuote.rough`): one on or before `first`, and none more
        than SHORT_GAP_DAYS after the one before it (after the last price of all there is nothing
        to estimate towards: it is carried). Computes no estimate; False only means that the days
        have to be looked at (`maybe_rough`)."""
        i = bisect.bisect_right(self.days, first)
        if not i:
            return False
        previous = self.days[i - 1]
        for current in self.days[i:]:
            if last - previous <= timedelta(days=MAX_STALE_DAYS):
                break
            if current - previous > timedelta(days=SHORT_GAP_DAYS):
                return False
            previous = current
        return last - previous <= timedelta(days=MAX_STALE_DAYS) or (
            self.best[previous].price >= 0 and _first_after(self.trades, previous) is None
        )

    def maybe_rough(self, day: date) -> bool:
        """Whether the estimate on `day` may be a rough one, from the days of the prices around it
        alone: a logarithm less than `quote`. False is certain; True still has to be looked at
        (a trade may stand in for the day, or split the gap)."""
        i = bisect.bisect_right(self.days, day)
        if not i:
            return True
        before = self.days[i - 1]
        if day - before <= timedelta(days=MAX_STALE_DAYS):
            return False
        if self.best[before].price < 0:  # never carried: an early report's may stand in
            return True
        if i < len(self.days):
            return self.days[i] - before > timedelta(days=SHORT_GAP_DAYS)
        return _first_after(self.trades, day) is not None  # else the last price is carried

    def _quote(self, day: date) -> PriceQuote:
        """The price on `day`: its own or the last one before it, else a buy or sell near it, else
        an estimate between the prices around it, else the last known price. A transfer's price
        is used only when no market price is before the day (old#405)."""
        i = bisect.bisect_right(self.days, day)
        if i and day - self.days[i - 1] <= timedelta(days=MAX_STALE_DAYS):
            p = self.best[self.days[i - 1]]
            return PriceQuote(self._carried(p, day), p.currency, p.day, p.source)
        near = _nearest(self.trades, day)
        before = self._before(day)
        if near is None and (before is None or before.basis or before.price < 0):
            near = _nearest(self.transfers, day)
        if near is not None:
            return PriceQuote(self._carried(near, day), near.currency, near.day, near.source)
        if before is None or before.price < 0:
            raise PriceError(f"no price on or shortly before {day}")
        return self._interpolate(before, day) or self._last_known(before, day)

    def _carried(self, p: PricePoint, day: date) -> Decimal:
        """`p`'s price (major units) standing in for `day`: one a split away is first put in
        the terms of `day` (a close from before a 1:100 split is divided by 100)."""
        price = in_major(p.price, p.unit)
        if self.splits:
            price = price * split_factor(day, self.splits) / split_factor(p.day, self.splits)
        return price

    def _before(self, day: date) -> PricePoint | None:
        """The newest market price before `day` (a close, a report or manual price, a buy or
        sell), however old; a transfer's only when there is none."""
        i = bisect.bisect_left(self.days, day)
        close = self.best[self.days[i - 1]] if i else None
        found = [p for p in (close, _first_of_newest_day(self.trades, day)) if p is not None]
        if not found:
            return _first_of_newest_day(self.transfers, day)
        return max(found, key=lambda p: (p.day, -PRIORITY[p.source]))

    def _after(self, day: date, transfers: bool) -> PricePoint | None:
        """The first market price after `day`; with `transfers`, a transfer's when there is none."""
        i = bisect.bisect_right(self.days, day)
        close = self.best[self.days[i]] if i < len(self.days) else None
        found = [p for p in (close, _first_after(self.trades, day)) if p is not None]
        if not found:
            return _first_after(self.transfers, day) if transfers else None
        return min(found, key=lambda p: (p.day, PRIORITY[p.source]))

    def _last_known(self, p: PricePoint, day: date) -> PriceQuote:
        """`p`, the newest price before `day` (`_before`), however old, as an approximate value of
        its own kind (decided 07/12/2026, old#393): it stands in where nothing nearer applies, so a
        holding is never left out of a total for want of a fresh price. Put in the terms of `day`.
        A close, report or manual price of exactly 0 (a worthless security) is itself the last
        known price; a negative one is never carried (`quote` fails)."""
        return PriceQuote(self._carried(p, day), p.currency, p.day, p.source, last_known=True)

    def _interpolate(self, p0: PricePoint, day: date) -> PriceQuote | None:
        """Between `p0`, the newest price before `day` (`_before`), and the first after it,
        growing at a constant rate per calendar day. None where that can't be done (none after
        it, another currency, a price not positive). Between two market prices only, unless `p0`
        is itself a transfer's (there is no market price before the day)."""
        p1 = self._after(day, transfers=p0.basis)
        if p1 is None or p0.currency != p1.currency:
            return None
        a, b = in_major(p0.price, p0.unit), in_major(p1.price, p1.unit)
        if a <= 0 or b <= 0:
            return None
        # A split inside the gap makes as-traded prices jump, so interpolate adjusted ones (as
        # if every split had already happened, which is smooth) and convert back.
        fa, fb = split_factor(p0.day, self.splits), split_factor(p1.day, self.splits)
        a, b = a / fa, b / fb
        share = Decimal((day - p0.day).days) / Decimal((p1.day - p0.day).days)
        with localcontext() as ctx:
            ctx.prec = 40
            price = a * ((b / a).ln() * share).exp() * split_factor(day, self.splits)
            price = price.quantize(Decimal(1).scaleb(-12))
        return PriceQuote(price, p0.currency, day, p0.source, (p0.day, p1.day))


TRADE_TYPES = (
    TransactionType.BUY,
    TransactionType.SELL,
    TransactionType.SECURITY_TRANSFER_IN,
    TransactionType.SECURITY_TRANSFER_OUT,
    TransactionType.CRYPTO_BUY,
)


TRANSFER_TYPES = (TransactionType.SECURITY_TRANSFER_IN, TransactionType.SECURITY_TRANSFER_OUT)
BUY_TYPES = (TransactionType.BUY, TransactionType.CRYPTO_BUY)


def load_table(
    session: Session,
    security: Security,
    portfolio_id: int,
    cuts: Mapping[int, Cut] | None = None,
) -> PriceTable:
    """Every stored price of a security as one portfolio sees it: fetched and manual closes
    (public data, shared), and the holdings report prices and trade prices of that portfolio's own
    accounts only (another portfolio's reports and trades never price this one's holdings).
    `cuts`: the portfolio's `early_cuts`, when already known. Reads the DB only."""
    if cuts is None:
        cuts = early_cuts(session, portfolio_id)
    early: list[PricePoint] = []
    own_accounts = select(Account.id).where(Account.portfolio_id == portfolio_id)
    points = [
        PricePoint(p.date, p.source, p.close, p.unit, p.currency)
        for p in session.scalars(select(Price).where(Price.security_id == security.id))
    ]
    for h in session.scalars(
        select(HoldingsSnapshot).where(
            HoldingsSnapshot.security_id == security.id,
            HoldingsSnapshot.price.is_not(None),
            HoldingsSnapshot.account_id.in_(own_accounts),
        )
    ):
        assert h.price is not None
        unit = h.price_unit or security.price_unit
        if security.currency is not None:  # a foreign holding whose currency isn't known yet
            point = PricePoint(h.as_of, PriceSource.HOLDINGS_REPORT, h.price, unit,
                               security.currency)  # fmt: skip
            cut = cuts.get(h.account_id)
            (early if cut is not None and cut.covers(h.as_of) else points).append(point)
    for t in session.scalars(
        select(Transaction).where(
            Transaction.security_id == security.id,
            Transaction.account_id.in_(own_accounts),
            Transaction.type.in_(TRADE_TYPES),
        )
    ):
        if t.price is None or (t.price <= 0 and t.type in BUY_TYPES):
            # A purchase without a price: what it paid per unit, a cost (old#444).
            if t.type in BUY_TYPES and t.quantity and t.quantity > 0 and t.amount_ccy < 0:
                points.append(PricePoint(t.value_date, PriceSource.TRANSACTION,
                                         -t.amount_ccy / t.quantity, PriceUnit.MAJOR, t.currency,
                                         cost=True))  # fmt: skip
            continue
        unit = t.price_unit or security.price_unit
        points.append(PricePoint(t.value_date, PriceSource.TRANSACTION, t.price, unit, t.currency,
                                 t.type in TRANSFER_TYPES))  # fmt: skip
    splits = [
        (sp.date, sp.ratio)
        for sp in session.scalars(
            select(SecuritySplit).where(SecuritySplit.security_id == security.id)
        )
    ]
    return PriceTable(points, splits, early)
