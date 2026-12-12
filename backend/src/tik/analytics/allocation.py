"""Where the value is: by security, account and currency, and how much of it is in stocks. See
docs/plan/10-analytics.md, "Allocation" and "Fund metadata"."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable, Mapping, Set
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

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
from tik.db.enums import Institution, SecurityKind
from tik.db.models import Security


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
        """A negative cash balance: the account's (margin) loan. Net worth counts it, exposure
        doesn't."""
        return h.security_id is None and h.value < 0

    @property
    def margin(self) -> Decimal:
        """The loans, as a negative amount (zero without any)."""
        return sum((h.value for h in self.holdings if self.is_loan(h)), ZERO)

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
    (cash, crypto: 0; a stock: 100), or "track_mix" for a pension balance's track (its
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
