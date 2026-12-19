"""Where the value is: by security, account and currency, and how much of it is in stocks. See
docs/plan/10-analytics.md, "Allocation" and "Fund metadata"."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable, Mapping, Set
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.classification import (
    NOT_SET,
    Classifier,
    HoldingClass,
    manual_stock_figure,
)
from tik.analytics.flows import ZERO, AccountData
from tik.analytics.fund_metadata import FUND_KINDS, FundFacts
from tik.analytics.known import Holding, has_begun, holdings_by
from tik.analytics.market import Market
from tik.analytics.pension_mix import pick_month
from tik.db.enums import Institution, SecurityKind
from tik.db.models import PensionTrackMonth, Security


@dataclass
class Allocation:
    day: date
    currency: str
    holdings: list[Holding] = field(default_factory=list)

    @property
    def total(self) -> Decimal:
        return sum((h.value for h in self.holdings), ZERO)

    def by(self, key: Callable[[Holding], Hashable]) -> dict[Hashable, Decimal]:
        """Value per key, largest first."""
        out: dict[Hashable, Decimal] = defaultdict(Decimal)
        for h in self.holdings:
            out[key(h)] += h.value
        return dict(sorted(out.items(), key=lambda kv: kv[1], reverse=True))

    def weight(self, value: Decimal) -> float | None:
        total = self.total
        return float(value / total) if total > 0 else None

    @staticmethod
    def is_loan(h: Holding) -> bool:
        """A negative cash balance: the account's (margin) loan, or a property's mortgage. Net
        worth counts it, exposure doesn't."""
        return h.security_id is None and h.value < 0

    @property
    def margin(self) -> Decimal:
        """The loans, as a negative amount (zero without any)."""
        return sum((h.value for h in self.holdings if self.is_loan(h)), ZERO)

    @property
    def mortgages(self) -> Decimal:
        """The part of the loans owed on properties, as a negative amount."""
        return sum((h.value for h in self.holdings if h.mortgage), ZERO)

    @property
    def exposure(self) -> Decimal:
        """What is held in the market, including what was bought with borrowed money."""
        return self.total - self.margin

    def exposure_share(self, h: Holding) -> float | None:
        """A holding's share of the exposure; None for a loan, or with nothing exposed."""
        exposure = self.exposure
        return None if self.is_loan(h) or exposure <= 0 else float(h.value / exposure)

    def exposure_by(self, key: Callable[[Holding], Hashable]) -> dict[Hashable, Decimal]:
        """Exposure per key (loans left out), largest first."""
        out: dict[Hashable, Decimal] = defaultdict(Decimal)
        for h in self.holdings:
            if not self.is_loan(h):
                out[key(h)] += h.value
        return dict(sorted(out.items(), key=lambda kv: kv[1], reverse=True))


def allocation(
    loaded: list[AccountData], market: Market, day: date, currency: str = "ILS"
) -> Allocation:
    """Holdings at the end of `day`, over the accounts that have started by then; an account
    valued only to an earlier day counts with its last known holdings (`known.holdings_by`)."""
    out = Allocation(day, currency)
    for d in loaded:
        if has_begun(d, day):
            out.holdings += holdings_by(d, market, day, currency)
    return out


@dataclass(frozen=True)
class StockFigure:
    """A holding's stock percent (percent points; above 100 for a leveraged fund) and where it
    came from: a `fund_metadata.Basis` value, or "kind" for what the holding's kind settles
    (cash, crypto, a property: 0; a stock: 100), or "track_mix" for a pension balance's track (its
    stock exposure, else its stocks line)."""

    pct: Decimal
    basis: str
    estimated: bool


@dataclass(frozen=True)
class StockShare:
    """Stocks as a share of what is held (loans left out), over the holdings that have a figure.
    `share` and `coverage` are fractions; None when nothing is held or nothing has a figure."""

    share: Decimal | None
    coverage: Decimal | None


def stock_figure(
    h: Holding,
    session: Session,
    facts: FundFacts,
    day: date,
    fund_balances: Set[int],
    classifier: Classifier | None = None,
    tracks: Mapping[int, int | None] | None = None,
) -> StockFigure | None:
    """A holding's stock percent on `day`; None is unknown (never 0): a fund the resolver has
    no figure for, or a fund's balance (`fund_balances`: the ids of the accounts whose cash is a
    pension, gemel or hishtalmut balance) without a usable track mix (one linked to a track with
    a mix gets the mix's stock share, an estimate). Other cash is 0% by its kind. A loan has none
    either (it is not exposure)."""
    if h.property_country is not None:
        return StockFigure(Decimal(0), "kind", False)
    if h.security_id is None:
        if h.value < 0:
            return None
        if h.account_id in fund_balances:
            track_id = (tracks or {}).get(h.account_id)
            if track_id is None:
                return None
            mix = (classifier or Classifier(session, facts)).track_mix(track_id, day)
            return None if mix is None else StockFigure(mix.stocks, "track_mix", True)
        return StockFigure(Decimal(0), "kind", False)
    security = session.get(Security, h.security_id)
    if security is None:
        return None
    manual = (
        classifier.manual_stock_figure(h.security_id)
        if classifier
        else manual_stock_figure(session, h.security_id)
    )  # the user's class tag wins
    if manual is not NOT_SET:
        return None if manual is None else StockFigure(manual, "manual", False)
    if security.kind in (SecurityKind.CRYPTO, SecurityKind.CASH, SecurityKind.BOND):
        return StockFigure(Decimal(0), "kind", False)
    if security.kind is SecurityKind.STOCK:
        return StockFigure(Decimal(100), "kind", False)
    if security.kind is SecurityKind.MONEY_MARKET:  # money market is whole, whatever a figure says
        return StockFigure(Decimal(0), "kind", False)
    if security.kind in FUND_KINDS and (fig := facts.equity(h.security_id, day)) is not None:
        return StockFigure(fig.pct, fig.basis.value, fig.estimated)
    return None


def stock_figures(
    found: Allocation,
    session: Session,
    fund_balances: Set[int],
    facts: FundFacts | None = None,
    classifier: Classifier | None = None,
    tracks: Mapping[int, int | None] | None = None,
) -> list[StockFigure | None]:
    """Each holding's stock percent on the allocation's day, in the order of `found.holdings`.
    A `classifier` brings the tags already loaded; `tracks` says each account's linked track."""
    facts = facts or FundFacts(session)
    classifier = classifier or Classifier(session, facts)
    return [stock_figure(h, session, facts, found.day, fund_balances, classifier, tracks)
            for h in found.holdings]  # fmt: skip


def classify_holdings(
    found: Allocation,
    session: Session,
    fund_balances: Set[int],
    institutions: dict[int, Institution],
    facts: FundFacts | None = None,
    classifier: Classifier | None = None,
    tracks: Mapping[int, int | None] | None = None,
) -> list[HoldingClass | None]:
    """Each holding's classification on the allocation's day, in the order of `found.holdings`
    (None for a loan: not exposure)."""
    classifier = classifier or Classifier(session, facts)
    return [
        classifier.property_class(h.account_id, h.value, h.property_country)
        if h.property_country is not None else
        classifier.of(h.security_id, h.value, h.account_id in fund_balances, found.day,
                      institutions.get(h.account_id), (tracks or {}).get(h.account_id))
        for h in found.holdings
    ]  # fmt: skip


def stock_share(pairs: Iterable[tuple[Holding, StockFigure | None]]) -> StockShare:
    """Σ(value x stock %) / Σ(value) over the holdings with a figure, and their value over the
    exposure (all the holdings given, loans left out)."""
    held = [(h, f) for h, f in pairs if not Allocation.is_loan(h)]
    exposure = sum((h.value for h, _ in held), ZERO)
    known = [(h.value, f.pct) for h, f in held if f is not None]
    covered = sum((v for v, _ in known), ZERO)
    if exposure <= 0 or covered <= 0:
        return StockShare(None, None)
    return StockShare(sum((v * p for v, p in known), ZERO) / covered / 100, covered / exposure)


FOREIGN = "foreign"
UNKNOWN = "unknown"
LEVERAGE = "leverage"
_HUNDRED = Decimal(100)
_MONEY_STEP = Decimal("1e-12")  # the Money type's scale
_LAST_KEYS = (UNKNOWN, LEVERAGE)


@dataclass(frozen=True)
class CurrencySlice:
    """One line of the currency exposure: a currency code, `foreign` (every currency but the
    shekel, not told apart), `unknown` or `leverage` (negative: the excess above 100)."""

    key: str
    value: Decimal
    estimated: bool


def _fx_split(value: Decimal, fx_pct: Decimal, estimated: bool) -> list[CurrencySlice]:
    """A fund's value as foreign currency and shekels from its FX percent; above 100 the excess
    is a negative `leverage` line, below 0 counts as 0, so the lines add up to `value`."""
    fx = max(Decimal(0), fx_pct)
    # at the Money scale, and the rest by subtraction, so the lines add up to `value` exactly
    foreign = (value * fx / _HUNDRED).quantize(_MONEY_STEP)
    shekel = value - foreign if fx <= _HUNDRED else Decimal(0)
    out = [CurrencySlice(FOREIGN, foreign, estimated), CurrencySlice("ILS", shekel, estimated)]
    if fx > _HUNDRED:
        out.append(CurrencySlice(LEVERAGE, value - foreign, estimated))
    return out


def _track_fx_pct(
    session: Session, track_id: int, day: date, cache: dict[int, Decimal | None]
) -> Decimal | None:
    """A track's foreign-currency percent of its assets for the month nearest `day` that has
    both figures (`pension_mix.pick_month`); None without one."""
    if track_id not in cache:
        rows = {
            m.month: m.fx_exposure_m / m.total_assets_m * _HUNDRED
            for m in session.scalars(
                select(PensionTrackMonth).where(PensionTrackMonth.track_id == track_id)
            )
            if m.fx_exposure_m is not None and m.total_assets_m is not None and m.total_assets_m > 0
        }
        month = pick_month(set(rows), day)
        cache[track_id] = None if month is None else rows[month]
    return cache[track_id]


def currency_exposure(
    found: Allocation,
    session: Session,
    fund_balances: Set[int],
    facts: FundFacts | None = None,
    tracks: Mapping[int, int | None] | None = None,
) -> list[CurrencySlice]:
    """The exposure (loans left out) by currency, largest first, `unknown` then `leverage` last,
    zero lines left out. Cash and a share, bond or coin count in the currency they are held or
    quoted in; a fund by its FX figure (`FundFacts.fx`) as foreign and shekels, else foreign when
    quoted abroad and `unknown` when quoted in shekels; a fund's balance by its track's published
    FX exposure (an estimate), else `unknown`. The lines add up to `found.exposure`."""
    facts = facts or FundFacts(session)
    cache: dict[int, Decimal | None] = {}
    kinds: dict[int, SecurityKind | None] = {}
    values: dict[tuple[str, bool], Decimal] = defaultdict(Decimal)

    def add(lines: list[CurrencySlice]) -> None:
        for line in lines:
            values[(line.key, line.estimated)] += line.value

    for h in found.holdings:
        if Allocation.is_loan(h):
            continue
        if h.security_id is None:
            track_id = (tracks or {}).get(h.account_id)
            if h.account_id not in fund_balances:
                add([CurrencySlice(h.currency, h.value, False)])
            elif (
                track_id is None
                or (pct := _track_fx_pct(session, track_id, found.day, cache)) is None
            ):
                add([CurrencySlice(UNKNOWN, h.value, False)])
            else:
                add(_fx_split(h.value, pct, True))
            continue
        if h.security_id not in kinds:
            sec = session.get(Security, h.security_id)
            kinds[h.security_id] = None if sec is None else sec.kind
        kind = kinds[h.security_id]
        if kind not in FUND_KINDS:
            add([CurrencySlice(h.currency, h.value, False)])
        elif (fig := facts.fx(h.security_id, found.day)) is not None:
            add(_fx_split(h.value, fig.pct, fig.estimated))
        elif h.currency == "ILS":
            add([CurrencySlice(UNKNOWN, h.value, False)])
        else:
            add([CurrencySlice(FOREIGN, h.value, False)])
    # one line per key: an estimated and a firm part of one key merge, estimated if any part is
    merged: dict[str, CurrencySlice] = {}
    for (k, e), v in values.items():
        line = CurrencySlice(k, v, e)
        prev = merged.get(line.key)
        merged[line.key] = (
            line
            if prev is None
            else CurrencySlice(line.key, prev.value + line.value, prev.estimated or line.estimated)
        )
    return sorted(
        (x for x in merged.values() if x.value != 0),
        key=lambda x: (
            x.key in _LAST_KEYS,
            _LAST_KEYS.index(x.key) if x.key in _LAST_KEYS else 0,
            -x.value,
        ),
    )
