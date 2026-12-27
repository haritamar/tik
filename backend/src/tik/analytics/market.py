"""Market data for analytics: prices, FX and CPI, read from the DB only (never fetched here).
See docs/plan/08-market-data.md, "Market data" (caching rules). The demo portfolio alone falls back
to invented rates and an invented index where none are stored (`tik.demo.standins`)."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import PriceSource, SecurityKind
from tik.db.models import Cpi, FxRate, Portfolio, RiskFreeRate, Security
from tik.demo import standins
from tik.ingest.claims import currencies_in_doubt
from tik.marketdata import risk_free
from tik.marketdata.cpi import Convention, CpiError, CpiPoint, CpiSeries, period_of, shift
from tik.marketdata.fx import FxError, FxTable
from tik.marketdata.prices import (
    MONEY_MARKET_GAP_MONTHS,
    PriceError,
    PricePoint,
    PriceQuote,
    PriceTable,
    load_table,
    within_months,
)
from tik.notes import Note
from tik.reconcile.early_reports import Cut, early_cuts

# One way a price or rate was approximate: what, name, kind, security id, and the day of the last
# known price or rate (or of the cost or first price held back).
type ApproximateKey = tuple[str, str, str, int | None, date | None]


@dataclass(frozen=True)
class ApproximateValue:
    """Every day one security's price (or one currency's rate) was approximate, one way."""

    what: str  # "price" or "rate"
    name: str
    # estimated, trade, fx_fallback, last_price, last_rate, currency_checked, cost or first_price
    kind: str
    days: int
    first: date
    last: date
    # For the last known price or rate, a cost or a first price held back (old#444): the security
    # (its price) and the day it is from.
    security_id: int | None = None
    as_of: date | None = None
    # The value at the end rests on it: used that day, or by the value of an account valued only
    # to an earlier day.
    in_value: bool = False


LAST_KNOWN_KINDS = ("last_price", "last_rate")
# A price held for want of one before the day (`PriceQuote.held`): a cost, or a later first price,
# and what its label says before the day it is from.
HELD_SAID = {
    "cost": "estimated from what was paid on",
    "first_price": "estimated from its first known price, of",
}
LAST_KNOWN_MARK = "(last known "  # in the per-day label of a last known price or rate
CHECKED_MARK = "(its currency is checked)"  # ends the per-day label of a checked currency


class MarketError(RuntimeError):
    """A value can't be computed from the stored market data. Carries a coded `note`."""

    def __init__(self, text: str, code: str = "problem", **params: object) -> None:
        super().__init__(text)
        self.note = Note(code, text, **params)


@dataclass(frozen=True)
class _Described:
    """What wording a price needs of its security, kept with its loaded prices: a fund unpriced
    or estimated for years is worded on every day of them, which must cost no query."""

    name: str
    label: str  # the name with its number or symbol
    kind: SecurityKind


def _label(security: Security) -> str:
    return f"{security.name} ({security.tase_number or security.symbol or security.id})"


def _small_money_market_gap(kind: SecurityKind, quote: PriceQuote) -> bool:
    """A money-market fund's day estimated between two known prices close enough together that
    the estimate is as good as exact (by the stored kind, never by the fund's name)."""
    if kind is not SecurityKind.MONEY_MARKET:
        return False
    if quote.estimated_between is None:
        return False
    lo, hi = quote.estimated_between
    return within_months(lo, hi, MONEY_MARKET_GAP_MONTHS)


STANDIN_FROM = "2010-01"  # long before any demo starts


def _standin_index(stored: list[CpiPoint]) -> list[CpiPoint]:
    """The demo's index for the months before the first stored one (all, when none is)."""
    today = date.today()
    months = [STANDIN_FROM]
    while months[-1] < period_of(today.year, today.month):
        months.append(shift(months[-1], 1))
    first = min(stored, key=lambda p: p.period, default=None)
    known = {} if first is None else {first.period: first.value}
    base = "2010" if first is None else first.base
    found = standins.index_before(known, months)
    return [CpiPoint(period, value, base) for period, value in found.items()]


@dataclass
class Market:
    session: Session
    portfolio_id: int  # whose holdings-report and trade prices may price a security
    convention: Convention = Convention.KNOWN
    _prices: dict[int, PriceTable] = field(default_factory=dict)
    _described: dict[int, _Described] = field(default_factory=dict)  # each security in `_prices`
    # Each price looked up, by security and day: a page values the same days several times (per
    # account, year and scope), and an estimate between two prices is slow to compute.
    _quotes: dict[tuple[int, date], PriceQuote] = field(default_factory=dict)
    _fx: dict[str, FxTable] = field(default_factory=dict)
    _cpi: CpiSeries | None = None
    _risk_free: dict[str, dict[str, Decimal]] = field(default_factory=dict)  # by currency, month
    _demo: bool | None = None
    approximate: set[str] = field(default_factory=set)  # what was estimated, for labels
    _recording: bool = True
    # Each account's history from before its transactions, worked out once (analytics/early.py).
    early: dict[object, object] = field(default_factory=dict)
    # Each account's days on which rough estimates make up much of its value (known.py), the same.
    estimated_shares: dict[object, object] = field(default_factory=dict)
    # Each account but a property (known.py `_kept`) as loaded, and with the data that passes its
    # checks, the same: a page may settle an account more than once. Shared by the page: `replace`
    # one, never change it.
    accounts: dict[object, object] = field(default_factory=dict)
    _cuts: dict[int, Cut] | None = None  # the accounts' early reports (reconcile/early_reports.py)
    _doubtful: set[int] | None = None  # securities whose currency an admin is asked about (old#335)
    # The same, grouped -> the days it applied to.
    _approximate_days: dict[ApproximateKey, set[date]] = field(default_factory=dict)

    @contextmanager
    def unrecorded(self) -> Iterator[None]:
        """Quotes inside don't count as approximate values: a valuation made only for an
        estimate (fund fees) isn't a price the user's numbers rest on."""
        before, self._recording = self._recording, False
        try:
            yield
        finally:
            self._recording = before

    @contextmanager
    def recorded_apart(self) -> Iterator[set[ApproximateKey]]:
        """What the quotes inside find approximate, in the set given (filled at the end) and not
        among the page's approximate values: for what one account's value rests on."""
        before = self.approximate, self._approximate_days, self._recording
        self.approximate, self._approximate_days, self._recording = set(), {}, True
        found: set[ApproximateKey] = set()
        try:
            yield found
        finally:
            found.update(self._approximate_days)
            self.approximate, self._approximate_days, self._recording = before

    def mark(self) -> tuple[set[str], dict[ApproximateKey, set[date]]]:
        """What has been recorded so far, to `forget_since` what a failed valuation recorded."""
        return set(self.approximate), {k: set(v) for k, v in self._approximate_days.items()}

    def forget_since(self, mark: tuple[set[str], dict[ApproximateKey, set[date]]]) -> None:
        """Discard what was recorded since `mark`: the values of an account that then failed
        aren't ones the page's numbers rest on (what a counted account recorded before it, or
        records again, stays)."""
        self.approximate, self._approximate_days = (
            set(mark[0]),
            {k: set(v) for k, v in mark[1].items()},
        )

    def approximate_values(
        self, end: date | None = None, earlier: Collection[ApproximateKey] = ()
    ) -> list[ApproximateValue]:
        """What was approximate, grouped by security or currency and kind, sorted by name.
        `in_value` says which of them the value at `end` rests on: those used that day, and
        `earlier`, what the accounts counted at an earlier day's value rest on
        (`known.values_rest_on`). A price only another account used that day isn't one."""
        return sorted(
            (ApproximateValue(what, name, kind, len(days), min(days), max(days), sid, as_of,
                              end in days or (what, name, kind, sid, as_of) in earlier)
             for (what, name, kind, sid, as_of), days in self._approximate_days.items()),
            key=lambda v: (v.name, v.kind, v.as_of or date.min),
        )  # fmt: skip

    @property
    def doubtful(self) -> set[int]:
        """Securities whose stored currency one of the portfolio's own reports disputes, until an
        admin answers: every value of them is uncertain."""
        if self._doubtful is None:
            self._doubtful = currencies_in_doubt(self.session, self.portfolio_id)
        return self._doubtful

    def record_doubt(self, security_id: int, day: date) -> None:
        """A value of `day` that rests on the security's stored currency: approximate while that
        is in doubt (also one priced from old statements, not by `quote`: analytics/early.py)."""
        if not self._recording or security_id not in self.doubtful:
            return
        name = _label(self.session.get_one(Security, security_id))
        self.approximate.add(f"price of {name} on {day:%d/%m/%Y} {CHECKED_MARK}")
        group = ("price", name, "currency_checked", security_id, None)
        self._approximate_days.setdefault(group, set()).add(day)

    def _table(self, security_id: int) -> PriceTable:
        if security_id not in self._prices:
            security = self.session.get(Security, security_id)
            if security is None:
                raise MarketError(f"no security {security_id}", "no_security")
            if self._cuts is None:
                self._cuts = early_cuts(self.session, self.portfolio_id)
            self._prices[security_id] = load_table(
                self.session, security, self.portfolio_id, self._cuts
            )
            self._described[security_id] = _Described(
                security.name, _label(security), security.kind
            )
        return self._prices[security_id]

    def suppose(self, security_id: int, point: PricePoint) -> None:
        """Price the security by this one price alone, to work out what a price would change.
        Only on a market made for that: every later lookup uses it."""
        self._table(security_id)
        self._prices[security_id] = PriceTable([point])

    def never_rough(self, security_id: int, first: date, last: date) -> bool:
        """Whether the security's prices are close enough together that no value of it from
        `first` to `last` is a rough estimate (`PriceTable.never_rough`)."""
        return self._table(security_id).never_rough(first, last)

    def rough(self, security_id: int, day: date) -> bool:
        """Whether the security's price on `day` is a rough estimate (`PriceQuote.rough`: held
        from a cost or a later price, or between two prices far apart). A money-market fund's
        gap may be a little longer (`_small_money_market_gap`). The price itself is worked out only
        where the days of the prices around it leave that open (`PriceTable.maybe_rough`)."""
        if not self._table(security_id).maybe_rough(day):
            return False
        quote = self.quote(security_id, day)
        kind = self._described[security_id].kind
        return quote.rough and not _small_money_market_gap(kind, quote)

    def quote(self, security_id: int, day: date) -> PriceQuote:
        table = self._table(security_id)
        try:
            quote = self._quotes.get((security_id, day))
            if quote is None:
                quote = table.quote(day)
                self._quotes[security_id, day] = quote
        except PriceError as e:
            name = self._described[security_id].name
            raise MarketError(
                f"{name}: {e}", "no_price", security_id=security_id, security_name=name
            ) from e
        self.record_doubt(security_id, day)
        # A fund's listing abroad, checked to track the Tel Aviv one, is a verified source: no
        # caveat unless the day itself was estimated between two of its closes.
        # (a last known price, from any source, never is.)
        verified = (
            quote.source is PriceSource.OTHER_LISTING
            and not quote.estimated
            and not quote.last_known
        )
        if quote.approximate and not verified and self._recording:
            described = self._described[security_id]
            if _small_money_market_gap(described.kind, quote):
                return quote
            name = described.label
            label = f"price of {name} on {day:%d/%m/%Y}"
            key: tuple[int | None, date | None]
            if quote.last_known:
                label += f" {LAST_KNOWN_MARK}price, from {quote.day:%d/%m/%Y})"
                kind, key = "last_price", (security_id, quote.day)
            elif quote.held is not None:
                label += f" ({HELD_SAID[quote.held]} {quote.day:%d/%m/%Y})"
                kind, key = quote.held, (security_id, quote.day)
            else:
                if quote.estimated_between:
                    lo, hi = quote.estimated_between
                    label += f" (estimated between {lo:%d/%m/%Y} and {hi:%d/%m/%Y})"
                kind, key = "estimated" if quote.estimated_between else "trade", (None, None)
            self.approximate.add(label)
            self._approximate_days.setdefault(("price", name, kind, *key), set()).add(day)
        return quote

    @property
    def demo(self) -> bool:
        """Whether this is the demo portfolio (or one being built), whose data is invented."""
        if self._demo is None:
            found = self.session.get(Portfolio, self.portfolio_id)
            self._demo = found is not None and (found.is_demo or found.hidden_since is not None)
        return self._demo

    def _standin_rate(self, currency: str, day: date) -> Decimal:
        """The demo's rate on a day before the first stored one: invented, and marked so."""
        table = self._fx[currency]
        first = (table.days[0], table.best[table.days[0]][1]) if table.days else None
        if self._recording:
            self.approximate.add(f"{currency} rate on {day:%d/%m/%Y}")
            group = ("rate", currency, "fx_fallback", None, None)
            self._approximate_days.setdefault(group, set()).add(day)
        return standins.rate(currency, day, first)

    def _fx_table(self, currency: str) -> FxTable:
        if currency not in self._fx:
            rows = self.session.execute(
                select(FxRate.date, FxRate.source, FxRate.rate_to_ils).where(
                    FxRate.currency == currency
                )
            )
            self._fx[currency] = FxTable(currency, [(d, s, r) for d, s, r in rows])
        return self._fx[currency]

    def first_rate_day(self, currency: str) -> date | None:
        """The first day with a stored rate of `currency`; None when there is none at all."""
        days = self._fx_table(currency).days
        return days[0] if days else None

    def rate(self, currency: str, day: date) -> Decimal:
        """Shekels per unit of `currency` on `day`."""
        if currency == "ILS":
            return Decimal(1)
        try:
            quote = self._fx_table(currency).quote(day)
        except FxError as e:
            if self.demo:
                return self._standin_rate(currency, day)
            if self.first_rate_day(currency) is None:  # no day to name: none would have one
                said = f"there is no {currency} exchange rate at all"
                raise MarketError(said, "no_rate_at_all", currency=currency) from e
            raise MarketError(str(e), "no_rate", currency=currency) from e
        if quote.approximate and self._recording:
            group: ApproximateKey
            if quote.last_known:
                self.approximate.add(
                    f"{currency} rate on {day:%d/%m/%Y} {LAST_KNOWN_MARK}rate, "
                    f"from {quote.day:%d/%m/%Y})"
                )
                group = ("rate", currency, "last_rate", None, quote.day)
            else:
                self.approximate.add(f"{currency} rate on {day:%d/%m/%Y}")
                group = ("rate", currency, "fx_fallback", None, None)
            self._approximate_days.setdefault(group, set()).add(day)
        return quote.rate

    def convert(self, amount: Decimal, currency: str, day: date, to: str) -> Decimal:
        """`amount` of `currency` on `day`, in `to`, through shekels."""
        if currency == to:
            return amount
        return amount * self.rate(currency, day) / self.rate(to, day)

    def value(self, security_id: int, quantity: Decimal, day: date, to: str) -> Decimal:
        quote = self.quote(security_id, day)
        return self.convert(quantity * quote.price, quote.currency, day, to)

    @property
    def cpi(self) -> CpiSeries:
        if self._cpi is None:
            rows = self.session.execute(select(Cpi.period, Cpi.value, Cpi.base_period))
            points = [CpiPoint(p, v, b) for p, v, b in rows]
            if self.demo:
                points += _standin_index(points)
            self._cpi = CpiSeries(points)
        return self._cpi

    def inflation(self, start: date, end: date) -> Decimal:
        """How much prices rose from `start` to `end` (a factor, e.g. 1.03)."""
        try:
            return self.cpi.ratio(start, end, self.convention)
        except CpiError as e:
            covered = self.cpi.covered(self.convention)
            if covered is not None and start < covered[0]:
                raise MarketError(
                    f"real returns are only for periods that start on {covered[0]:%d/%m/%Y} or "
                    "later: the stored consumer price index starts there",
                    "cpi_starts_later",
                    since=covered[0],
                ) from e
            if covered is not None and end > covered[1]:
                raise MarketError(
                    f"real returns are only for periods that end by {covered[1]:%d/%m/%Y}: the "
                    "stored consumer price index ends there",
                    "cpi_ends_earlier",
                    until=covered[1],
                ) from e
            raise MarketError(
                "the consumer price index for the period is not stored", "no_cpi"
            ) from e

    def risk_free(self, currency: str, month: str) -> Decimal:
        """What money in `currency` earned without risk in a month (YYYY-MM), in percent a year."""
        if currency not in risk_free.SERIES:
            raise MarketError(
                f"tik has no risk-free rate for {currency}", "risk_no_series", currency=currency
            )
        if currency not in self._risk_free:
            rows = self.session.execute(
                select(RiskFreeRate.month, RiskFreeRate.rate).where(
                    RiskFreeRate.currency == currency
                )
            )
            self._risk_free[currency] = {row.month: row.rate for row in rows}
        stored = self._risk_free[currency]
        if month in stored:
            return stored[month]
        if self.demo and not stored:
            return standins.risk_free(currency, month)
        year, number = month.split("-")
        raise MarketError(
            f"the {currency} risk-free rate for {number}/{year} isn't stored",
            "risk_no_rate",
            currency=currency,
            month=f"{number}/{year}",
        )
