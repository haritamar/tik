"""Positions, values and external flows. See
docs/plan/04-transaction-types-and-the-portfolio-boundary.md, "Transaction types and the portfolio
boundary" and "Analytics".

Every return is computed from `external_flows`: the opening value (negative), the external
flows in between, and the closing value (positive), from the portfolio's point of view and in one
currency. Each account starts at its own T (from its health); before that nothing is known.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.market import Market, MarketError
from tik.analytics.property_value import (
    Home,
    bought_in,
    cash_moved,
    counted,
    load_home,
    loan_moves,
    paid_by_mortgage,
    paid_on,
)
from tik.db.enums import CashModel, PropertyItem, TransactionType
from tik.db.models import Account, Portfolio, Transaction, portfolio_accounts
from tik.notes import Note
from tik.reconcile.health import AccountHealth, account_health
from tik.reconcile.rollback import Movement, net_cash, roll_forward
from tik.reconcile.transfers import cash_pair_fits
from tik.reconcile.unreported import STATEMENT_ESTIMATE

if TYPE_CHECKING:
    from tik.analytics.early import Early

T = TransactionType
TRANSFERS = {T.SECURITY_TRANSFER_IN, T.SECURITY_TRANSFER_OUT}
# Cash moved between two of the portfolio's accounts: a pair confirmed by the user cancels at a
# group or the total like a security transfer (see `cancelled_pairs`).
CASH_MOVES = {T.CASH_WITHDRAWAL, T.CASH_DEPOSIT}
# Money crossing the boundary, per cash model (transfers are handled on their own).
OUTSIDE_EXTERNAL = {
    T.BUY, T.SELL, T.DIVIDEND, T.INTEREST, T.FEE_MGMT, T.FEE_ACCOUNT, T.FEE_CUSTODY,
    T.FEE_OTHER, T.TAX, T.TAX_REFUND,
}  # fmt: skip
# Insurance a pension pays for is money leaving to buy cover, like a withdrawal (decided
# 2026-11-08): it doesn't lower the fund's return.
INSIDE_EXTERNAL = {T.CASH_DEPOSIT, T.CASH_WITHDRAWAL, T.INSURANCE}
FEES = {T.FEE_MGMT, T.FEE_ACCOUNT, T.FEE_CUSTODY, T.FEE_OTHER}
# Money moving in or out of one security, both cash models. Account-level fees aren't
# attributed to securities.
SECURITY_EXTERNAL = {
    T.BUY, T.SELL, T.DIVIDEND, T.INTEREST, T.TAX, T.TAX_REFUND, T.CRYPTO_BUY,
}  # fmt: skip
ZERO = Decimal(0)
DAY = timedelta(days=1)


SecurityScope = int | Collection[int] | None


def only(security_id: SecurityScope) -> frozenset[int] | None:
    """The securities a computation is limited to: one id, several, or None for the account."""
    if security_id is None:
        return None
    if isinstance(security_id, int):
        return frozenset({security_id})
    return frozenset(security_id)


def is_external(t: Transaction, cash_model: CashModel) -> bool:
    """Whether the row moves money (or securities) across its account's boundary."""
    if t.type in TRANSFERS or t.outside_cash:
        return True
    if t.type is T.INTERNAL_TRANSFER:  # only what it paid from checking: an exchange's fee
        return cash_model is CashModel.OUTSIDE and bool(t.amount_ccy)
    return t.type in (OUTSIDE_EXTERNAL if cash_model is CashModel.OUTSIDE else INSIDE_EXTERNAL)


class AnalyticsError(RuntimeError):
    """A figure can't be computed from the account's data. Carries a coded `note` for the UI."""

    def __init__(self, text: str, code: str = "problem", **params: object) -> None:
        super().__init__(text)
        self.note = Note(code, text, **params)


def incomplete(account: Account) -> Note:
    """That the account's data doesn't pass its checks."""
    name = account.display_name
    return Note(
        "account_incomplete",
        f"{name}: its data isn't complete (see `tik health`)",
        account=name,
    )


class View(StrEnum):
    NET = "net"  # actual flows
    PRE_TAX = "pre_tax"  # tax paid or withheld added back, as if paid to the portfolio
    GROSS_OF_FEES = "gross_of_fees"  # commissions and account fees added back


@dataclass(frozen=True)
class Flow:
    day: date
    amount: Decimal  # portfolio's point of view: into the portfolio is negative
    kind: str  # "opening", "closing", or the transaction type
    account_id: int
    # For money that counts on a later day than it moved (`property_value.counted`): the day it did,
    # and its amount at that day's rate. The return since the start alone uses it (#462).
    paid: tuple[date, Decimal] | None = None


@dataclass
class Position:
    quantities: dict[int, Decimal]
    cash: dict[str, Decimal]
    # A position from before the account's transactions is valued by its statements.
    early: Early | None = None

    def value(
        self, market: Market, security_id: int, quantity: Decimal, day: date, currency: str
    ) -> Decimal:
        if self.early is not None:
            return self.early.value(market, security_id, quantity, day, currency)
        return market.value(security_id, quantity, day, currency)


def _loans_payment(t: Transaction, home: Home) -> bool:
    """A payment of a property's price that is no money of the owner's: the mortgage's, once a
    statement of it is in, or any without a purchase, which has no price to pay."""
    if t.property_item is not PropertyItem.PURCHASE_PAYMENT:
        return False
    return not home.has_purchase or (paid_by_mortgage(t) and home.mortgage is not None)


@dataclass
class AccountData:
    """An account with its health and transactions, loaded once. The fields after them are set
    for an account that can't be valued in full (analytics/known.py)."""

    account: Account
    health: AccountHealth
    transactions: list[Transaction]
    # The first day of its usable history, when something it held before can't be priced.
    known_from: date | None = None
    # What can't be priced before `known_from` (a `no_price` or `no_rate` note, when it is known).
    cut_by: Note | None = None
    # With a missing rate as that: the first day there is one. None when there is none at all.
    cut_rate_from: date | None = None
    # The last day it can be valued, when its data fails a check or can't be priced after it.
    known_to: date | None = None
    # Why it isn't known in full up to any day (None: it is, as far as its reports go).
    reason: Note | None = None
    # False: only its value on `last_day` is known, so it has no flows, returns or costs.
    history: bool = True
    # The holdings reports left out because they don't fit the rest of its data.
    ignored: frozenset[date] = frozenset()
    # What the report it counts at says a security is worth (shekels), for one without a price.
    stated_values: dict[int, Decimal] = field(default_factory=dict)
    # Its estimated history before T, from its statements (analytics/early.py `with_early`);
    # `transactions` then begins with its trades, and has no other row before T. And why older
    # statements don't count.
    early: Early | None = None
    early_note: Note | None = None
    # With a missing rate (`early.RATE_CUTS`) as that note: the first day there is one, which may
    # be after T. None when there is no such rate at all.
    early_rate_from: date | None = None
    # That rough price estimates make up much of its value on some days (`known.estimated_prices`).
    estimated_note: Note | None = None
    # A property: its value makes the account's, as cash of its currency equal to it, beside the
    # rent a manager holds and less what is owed on it.
    # `transactions` then begins with its first value, as money put in (`bought_in`).
    home: Home | None = None
    # For costs: a property's count from its first day, also before its mortgage is known.
    whole: bool = False
    _moves: list[Movement] | None = field(default=None, init=False, repr=False, compare=False)
    _held: list[tuple[date, Decimal]] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @classmethod
    def load(cls, session: Session, account: Account) -> AccountData:
        health = account_health(session, account)
        transactions = list(
            session.scalars(
                select(Transaction)
                .where(Transaction.account_id == account.id)
                .order_by(Transaction.value_date, Transaction.id)
            )
        )
        home = load_home(session, account, transactions)
        if home is not None:
            # A payment of the price the mortgage paid is the loan's money, not the owner's
            # (`Home.counts`): the loan's balance and what is owed to the seller say it.
            # Without a purchase there is no price to pay, so a file's payments count in nothing.
            bought = home.start if home.has_purchase else None
            later = [t for t in (counted(row, bought) for row in transactions)
                     if t.value_date >= home.start and not _loans_payment(t, home)]  # fmt: skip
            later = sorted([*later, *loan_moves(account.id, home)], key=lambda t: t.value_date)
            transactions = [*bought_in(account.id, home), *later]
        return cls(account, health, transactions, home=home)

    @property
    def has_returns(self) -> bool:
        """Whether it takes part in returns: not when only its last value is known, nor a home its
        owner lives in (the rent it saves isn't recorded, so its gain alone would understate it)."""
        return self.history and not (self.home is not None and self.home.lived_in)

    @property
    def start(self) -> date:
        """T: the first day this account's positions are known (and can be valued); with an
        estimated history before it, the first day of that. A mortgaged property's is the first
        day what it owes is known."""
        if self.health.opening is None or self.health.status == "fail":
            note = incomplete(self.account)
            raise AnalyticsError(note, note.code, **note.params)
        start = self.health.opening.start if self.early is None else self.early.start
        if self.home is not None and self.home.mortgage is not None and not self.whole:
            start = max(start, self.home.mortgage.known_from)
        return start if self.known_from is None else max(start, self.known_from)

    def exact_from(self, start: date, end: date, security_id: SecurityScope = None) -> date | None:
        """T, when figures over [start, end] (of these securities) use days estimated before it."""
        if self.early is None or not self.history:
            return None
        ids = only(security_id)
        exact = self.early.exact_from
        first = max(start, self.start) - DAY  # valued the day before
        if ids is not None and not ids & self.early.securities(first, min(end, exact - DAY)):
            return None
        return exact if max(start, self.start) < exact and self.start <= end else None

    def last_day(self, end: date) -> date:
        """The day the account's computation ends: `end`, or earlier when its value is known only
        up to a day before it (a pension: its latest report; an outdated account: `known_to`)."""
        return min(d for d in (end, self.health.valued_to, self.known_to) if d is not None)

    def held_by_manager(self, day: date) -> Decimal:
        """A property's: the cash a manager holds for the owner at the end of `day`, in its currency
        (what moves it is in no other: `fits_currency`); negative when the manager is owed."""
        assert self.home is not None
        if self._held is None:
            self._held = []
            held = ZERO
            for t in sorted(self.transactions, key=lambda t: t.value_date):
                # the first value (`bought_in`) has no item
                if t.property_item is not None and (moved := cash_moved(t)):
                    held += moved
                    self._held.append((t.value_date, held))
        n = bisect.bisect_right(self._held, day, key=lambda h: h[0])
        return self._held[n - 1][1] if n else ZERO

    def position(self, day: date) -> Position:
        """Positions at the end of `day` (every movement through it); before T, the opening,
        or what the statements of the time say."""
        if self.home is not None:
            worth = self.home.value(day) - self.home.owed(day) + self.held_by_manager(day)
            return Position({}, {self.home.currency: worth} if worth else {})
        if self.early is not None and day < self.early.exact_from - DAY:
            return self.early.position(day)
        opening = self.health.opening
        assert opening is not None
        if self._moves is None:  # a page asks for thousands of days
            rows = [t for t in self.transactions if t.value_date >= opening.start]
            self._moves = [
                Movement(t.value_date, t.security_id, t.quantity, t.currency, t.amount_ccy)
                for t in sorted(rows, key=lambda t: t.value_date)
            ]
        moves = self._moves[: bisect.bisect_right(self._moves, day, key=lambda m: m.value_date)]
        quantities = {s: q for s, q in roll_forward(opening, moves, day).items() if q}
        cash: dict[str, Decimal] = {}
        if self.account.cash_model is CashModel.INSIDE:
            moved = net_cash(moves)
            for ccy in set(opening.cash) | set(moved):
                amount = opening.cash.get(ccy, ZERO) + moved.get(ccy, ZERO)
                if amount:
                    cash[ccy] = amount
        return Position(quantities, cash)


def positions_at(session: Session, account: Account, day: date) -> Position:
    """Quantities per security and cash at the end of `day`: the opening at T plus every
    transaction through `day`."""
    return AccountData.load(session, account).position(day)


def position_value(
    market: Market, position: Position, day: date, currency: str, security_id: SecurityScope = None
) -> Decimal:
    """The position's value at `day`'s prices; with `security_id` (one or several), those
    securities' only."""
    ids = only(security_id)
    if ids is not None:
        return sum(
            (
                position.value(market, s, q, day, currency)
                for s, q in position.quantities.items()
                if s in ids and q
            ),
            ZERO,
        )
    total = sum(
        (position.value(market, s, q, day, currency) for s, q in position.quantities.items()), ZERO
    )
    return total + sum(
        (market.convert(a, ccy, day, currency) for ccy, a in position.cash.items()), ZERO
    )


def fee_amount(t: Transaction) -> Decimal:
    """A fee row's fee: its fee columns when it has them (an Otsar fee row restates its fee
    there, and its amount also holds tax), else the amount itself."""
    fees = t.commission + t.custody_fee
    return fees if fees else -t.amount_ccy


def transaction_flows(
    outside: bool,
    t: Transaction,
    market: Market,
    currency: str,
    view: View,
    cancel: bool,
    security_id: SecurityScope,
    rate_on: date | None = None,
) -> list[Decimal]:
    """The external flows one transaction makes, in `currency` (its cash at the rate of its own
    day, or of `rate_on`). `cancel`: the row is half of
    a transfer pair both of whose sides are in the computation, or of a move within one security
    (`moves_within_security`), so its market value cancels.
    With `security_id`, the flows in and out of that security instead of the account."""

    def money(amount: Decimal) -> Decimal:
        return market.convert(amount, t.currency, rate_on or t.value_date, currency)

    out: list[Decimal] = []
    ids = only(security_id)
    if ids is not None and t.security_id not in ids:
        return out
    if t.type in TRANSFERS:
        if not cancel:
            if t.security_id is None or t.quantity is None:
                raise AnalyticsError(
                    f"transfer {t.id} has no security or quantity",
                    "transfer_without_security",
                    transaction=t.id,
                )
            out.append(-market.value(t.security_id, t.quantity, t.value_date, currency))
        if outside and t.amount_ccy and ids is None:  # the fee, paid from checking
            out.append(money(t.amount_ccy))
    elif t.type is T.INTERNAL_TRANSFER:
        # Units moving inside the account (an Otsar security exchange): no flow of the account.
        # What it paid in fees came from checking, like a transfer's fee. For a security's scope
        # each leg is a flow at market value, like a transfer (decided 06/12/2026, old#291); the fee
        # isn't attributed to it, so the views have nothing to add back either.
        if ids is not None:
            if t.security_id is not None and t.quantity and not cancel:
                out.append(-market.value(t.security_id, t.quantity, t.value_date, currency))
            return out
        if outside and t.amount_ccy:
            out.append(money(t.amount_ccy))
    elif ids is not None:
        if t.type not in SECURITY_EXTERNAL:
            return out  # not attributed (fee rows): the views have nothing to add back either
        out.append(money(t.amount_ccy))
    elif t.outside_cash or (outside and t.type in OUTSIDE_EXTERNAL):
        out.append(money(t.amount_ccy))
    elif (
        not outside
        and t.type in INSIDE_EXTERNAL
        and not (cancel and t.type in CASH_MOVES)  # a cancelled move is no external flow
    ):
        out.append(money(-(t.amount_ccy + t.commission)))
    if view is View.PRE_TAX:
        # A tax row is the tax itself (whatever its tax columns say); other rows carry it in
        # their tax columns.
        tax = -t.amount_ccy if t.type in (T.TAX, T.TAX_REFUND) else t.tax_il + t.tax_foreign
        if tax:
            out.append(money(tax))
    elif view is View.GROSS_OF_FEES:
        fees = transaction_cost(t)
        if fees:
            out.append(money(fees))
    if (
        out
        and t.security_id is not None
        and (t.raw_json or {}).get("estimate") == STATEMENT_ESTIMATE
    ):
        # A trade estimated from old statements is priced in the security's stored currency
        # (analytics/early.py): approximate while that is in doubt, like the days valued in it.
        market.record_doubt(t.security_id, t.value_date)
    return out


def transaction_flow(
    t: Transaction, cash_model: CashModel, market: Market, currency: str, cancel: bool = False
) -> Decimal:
    """The net external flow one row makes across its own account's boundary, in `currency`
    (the portfolio's point of view: into the portfolio is negative); zero for an internal row.
    Raises MarketError when a rate or price it needs isn't stored."""
    flows = transaction_flows(
        cash_model is CashModel.OUTSIDE, t, market, currency, View.NET, cancel, None
    )
    return sum(flows, ZERO)


def transaction_cost(t: Transaction) -> Decimal:
    """What one row paid in commissions and fees, in its own currency (as Costs counts it)."""
    return fee_amount(t) if t.type in FEES else t.commission + t.custody_fee


def cancelled_pairs(rows: Iterable[Transaction]) -> set[str]:
    """Transfer refs whose two sides are both here and still match. Securities: one out and one
    in, of the same security and units, in different accounts, on the same day. Between two
    days the units are in neither account, so cancelling would show a loss then a gain: such a
    pair stays two flows at market value. Cash: a withdrawal and a deposit in different accounts,
    same currency, amounts within 1%, the deposit on or after the withdrawal (the money in
    between is kept in the scope's value by `cash_in_transit`; a difference between the amounts
    is a cost, so it shows as return). A re-import can change a paired row; such a pair doesn't
    cancel, and each side stays a flow."""
    sides: dict[str, list[Transaction]] = defaultdict(list)
    for t in rows:
        if t.type in TRANSFERS | CASH_MOVES and t.transfer_ref:
            sides[t.transfer_ref].append(t)
    out = set()
    for ref, pair in sides.items():
        if len(pair) != 2:
            continue
        a, b = sorted(pair, key=lambda t: t.type in (T.SECURITY_TRANSFER_IN, T.CASH_DEPOSIT))
        if (
            (a.type, b.type) == (T.SECURITY_TRANSFER_OUT, T.SECURITY_TRANSFER_IN)
            and a.account_id != b.account_id
            and a.security_id == b.security_id
            and a.quantity is not None
            and b.quantity == -a.quantity
            and a.value_date == b.value_date
        ) or ((a.type, b.type) == (T.CASH_WITHDRAWAL, T.CASH_DEPOSIT) and cash_pair_fits(a, b)):
            out.add(ref)
    return out


def moves_within_security(rows: Iterable[Transaction]) -> set[int]:
    """The ids of internal moves whose value stayed in one security, so under its scope they are
    no flow: on one day in one account, its units net to zero (Kraken's spot and earn wallets),
    or they left and arrived with no other security moving (a consolidation that kept its
    number). Any other leg is an exchange's, even when a security receives in one exchange and
    gives in another that day."""
    days: dict[tuple[int, date], dict[int, list[tuple[int, Decimal]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for t in rows:
        if t.type is T.INTERNAL_TRANSFER and t.security_id is not None and t.quantity:
            days[t.account_id, t.value_date][t.security_id].append((t.id, t.quantity))
    out: set[int] = set()
    for securities in days.values():
        for legs in securities.values():
            units = [q for _, q in legs]
            alone = len(securities) == 1 and min(units) < 0 < max(units)
            if alone or not sum(units, ZERO):
                out |= {id_ for id_, _ in legs}
    return out


@dataclass(frozen=True)
class Transit:
    """Cash of a cancelled pair between its two days: `amount` (what left, in `currency`) is in
    neither account from `out_day` up to (not including) `in_day`, yet still the portfolio's."""

    out_day: date
    in_day: date
    currency: str
    amount: Decimal
    sender_id: int | None = None  # the account the cash left, when known
    receiver_id: int | None = None  # the account it arrived in, when known


def _in_range(
    loaded: list[AccountData], joined: dict[int, date], end: date | None
) -> dict[int, list[Transaction]]:
    """Each account's rows inside the computation: from when it joined to its last day."""
    return {
        d.account.id: [
            t
            for t in d.transactions
            if joined[d.account.id] <= t.value_date <= (d.last_day(end) if end else date.max)
        ]
        for d in loaded
    }


def cash_in_transit(
    loaded: list[AccountData], joined: dict[int, date], end: date | None = None
) -> list[Transit]:
    """The cancelled cash pairs whose two days differ (the same pairs `scope_flows` cancels,
    over the same rows). Added to the scope's value between their days, so a move that takes
    days is no dip."""
    return transits([t for found in _in_range(loaded, joined, end).values() for t in found])


def transits(rows: list[Transaction]) -> list[Transit]:
    """The confirmed cash pairs among the rows whose two days differ."""
    cancelled = cancelled_pairs(rows)
    sides = {t.transfer_ref: t for t in rows if t.type is T.CASH_WITHDRAWAL and t.transfer_ref}
    out = []
    for t in rows:
        if t.type is not T.CASH_DEPOSIT or t.transfer_ref not in cancelled:
            continue
        sent = sides[t.transfer_ref]
        if sent.value_date < t.value_date:
            out.append(
                Transit(
                    sent.value_date,
                    t.value_date,
                    sent.currency,
                    -sent.amount_ccy,
                    sent.account_id,
                    t.account_id,
                )
            )
    return out


def load_scope(session: Session, scope: Account | Portfolio | list[Account]) -> list[AccountData]:
    """The accounts of a scope with their health and transactions."""
    if isinstance(scope, Portfolio):
        accounts = list(session.scalars(portfolio_accounts(scope.id)))
    elif isinstance(scope, Account):
        accounts = [scope]
    else:
        accounts = scope
    return [AccountData.load(session, a) for a in accounts]


def with_securities(loaded: Iterable[AccountData]) -> list[AccountData]:
    """The accounts that can hold a security: for a security's own figures, which a property's
    days would otherwise stretch back to its purchase."""
    return [d for d in loaded if d.home is None]


def exact_from(
    loaded: Iterable[AccountData], start: date, end: date, security_id: SecurityScope = None
) -> date | None:
    """The day from which figures over [start, end] are exact, when an account in them has days
    estimated from its statements; None when there is nothing estimated."""
    found = (d.exact_from(start, end, security_id) for d in loaded)
    return max((day for day in found if day is not None), default=None)


def begins(loaded: list[AccountData], start: date) -> dict[int, date]:
    """When each account joins a computation from `start`: max(its T, start)."""
    return {d.account.id: max(d.start, start) for d in loaded}


def scope_value(
    loaded: list[AccountData],
    market: Market,
    day: date,
    currency: str,
    joined: dict[int, date],
    security_id: SecurityScope = None,
    end: date | None = None,
    transit: list[Transit] | None = None,
) -> Decimal:
    """The scope's value at the end of `day`, over the accounts that have joined by then, plus
    the cash of confirmed transfers between them still on its way (`transit`: pass the
    computation's `cash_in_transit` when valuing many days; a security's scope has none). With
    the computation's `end`, an account whose value is known only to an earlier day (a pension's
    latest report) has left by the end of that day: its closing is money out then."""

    def counted(d: AccountData) -> bool:
        if joined[d.account.id] > day:
            return False
        return end is None or not (d.last_day(end) < end and day >= d.last_day(end))

    if transit is None:
        transit = [] if security_id is not None else cash_in_transit(loaded, joined, end)
    on_its_way = (
        market.convert(t.amount, t.currency, day, currency)
        for t in transit
        if t.out_day <= day < t.in_day
    )
    return sum(
        (
            # after its last day an account holds what it held then (its later rows aren't flows)
            position_value(market, d.position(d.last_day(day)), day, currency, security_id)
            for d in loaded
            if counted(d)
        ),
        ZERO,
    ) + sum(on_its_way, ZERO)


def scope_flows(
    loaded: list[AccountData],
    market: Market,
    start: date,
    end: date,
    currency: str = "ILS",
    view: View = View.NET,
    security_id: SecurityScope = None,
    when_paid: bool = False,
) -> list[Flow]:
    """`external_flows` over accounts already loaded. `when_paid`: with `Flow.paid`, for the
    return since the start; else no rate of an earlier day is looked up."""
    joined = begins(loaded, start)
    in_range = _in_range(loaded, joined, end)
    cancelled = cancelled_pairs(t for rows in in_range.values() for t in rows)
    within = moves_within_security(t for rows in in_range.values() for t in rows)
    flows: list[Flow] = []
    for d in loaded:
        begin, last = joined[d.account.id], d.last_day(end)
        if begin > last:
            continue  # starts after the end, or nothing is known of it in the range
        account_id = d.account.id
        # Everything before `begin`, at the previous day's close, so a period's opening equals
        # the previous period's closing.
        before = begin - DAY
        opening = position_value(market, d.position(before), before, currency, security_id)
        flows.append(Flow(begin, -opening, "opening", account_id))
        outside = d.account.cash_model is CashModel.OUTSIDE
        for t in in_range[account_id]:
            cancel = t.transfer_ref in cancelled or t.id in within
            amounts = transaction_flows(outside, t, market, currency, view, cancel, security_id)
            day, then = paid_on(t), None
            if when_paid and day != t.value_date:
                mark = market.mark()
                try:
                    then = transaction_flows(
                        outside, t, market, currency, view, cancel, security_id, rate_on=day
                    )
                except MarketError:  # no rate stored that far back yet: it stays as it counts
                    market.forget_since(mark)
            for i, amount in enumerate(amounts):
                paid = None if then is None else (day, then[i])
                flows.append(Flow(t.value_date, amount, t.type.value, account_id, paid))
        closing = position_value(market, d.position(last), last, currency, security_id)
        flows.append(Flow(last, closing, "closing", account_id))
    return flows


def external_flows(
    session: Session,
    market: Market,
    scope: Account | Portfolio | list[Account],
    start: date,
    end: date,
    currency: str = "ILS",
    view: View = View.NET,
    security_id: SecurityScope = None,
) -> list[Flow]:
    """Opening value, external flows and closing value for an account, a portfolio's accounts or
    a list of accounts; with `security_id`, for that one security across them (before account
    fees).
    Each account joins at max(its T, start); confirmed transfer pairs between the portfolio's
    accounts cancel when both sides are in the computation."""
    return scope_flows(load_scope(session, scope), market, start, end, currency, view, security_id)
