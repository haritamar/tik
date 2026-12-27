"""The history before an account's transactions begin, from its monthly holdings statements
(old#285, docs/plan/05-parsers/19-history-before-the-transactions.md).

An account with no cash of its own pays for purchases from the bank, so a change in a security's
units between two statements is money in or out of it; only its price and day are unknown.

- On a statement's day the account is worth what the statement says: a fact. Except a security
  with a Maya price for that day (a mutual fund): its statement price may be days old, so it is
  valued at the statement's units times Maya's price (old#575).
- Between two consecutive statements each change is one estimated trade, in the middle of the days
  between them: at the midpoint of the two prices for a security in both, at its first price for
  one that appears, at its last for one that disappears. Between the days a price moves in a
  straight line through the trade's, so the value doesn't jump on the trade's day.
- The last "statement" is the position the transactions start from, at that day's market price.

It is worked out from the statements on every use and never stored, so importing, replacing or
removing a statement, or transactions that reach further back, change it by themselves. It is added
before T (`AccountData.early`): T, the opening position and everything after them stay as they are.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.flows import AccountData, Position
from tik.analytics.market import Market, MarketError
from tik.db.enums import CashModel, ImportStatus, PriceSource, ReportKind, TransactionType
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    Price,
    Security,
    StatementChange,
    Transaction,
)
from tik.marketdata.prices import in_major
from tik.notes import Note, note_of
from tik.reconcile.early_reports import early_cuts
from tik.reconcile.unreported import STATEMENT_ESTIMATE

ZERO = Decimal(0)
DAY = timedelta(days=1)
# Up to about a quarter between two statements is estimated (quarterly statements, or two months
# missing). Over a longer gap the history starts after it.
MAX_GAP_DAYS = 100
# What looks like a split or a bonus: the units change by at least a quarter (a quarter more, or a
# fifth fewer, the same the other way round) and the change is nearer to a split, which keeps the
# value, than to a trade, which keeps the price (`_looks_split`, #19).
SPLIT_UNITS = Decimal("1.25")
ESTIMATED_TRADE = "tik: estimated trade between two statements"


@dataclass(frozen=True)
class Held:
    """A security's line in a statement."""

    quantity: Decimal
    price: Decimal  # per unit, in `currency`
    currency: str
    value_ils: Decimal | None  # as the statement says, or units times Maya's price (old#575)


@dataclass(frozen=True)
class Statement:
    day: date
    held: dict[int, Held]


@dataclass(frozen=True)
class SplitQuestion:
    """A change in units that may be a split or bonus: only the user can tell it from a trade."""

    account_id: int
    security_id: int
    start: date  # the statement before the change
    end: date  # and the one after it
    units_before: Decimal
    units_after: Decimal


@dataclass(frozen=True)
class _Path:
    """A security's price from one statement (day a) to the next (day b), in one currency: a
    straight line up to the middle day and another from it on."""

    currency: str
    first: tuple[Decimal, Decimal]  # at a, and reaching the middle day
    second: tuple[Decimal, Decimal]  # at the middle day, and reaching b


def _middle(a: date, b: date) -> date:
    """The day a change between two statements is dated: never the first one's own day, whose
    holdings are known."""
    return a + timedelta(days=((b - a).days + 1) // 2)


def _line(start: Decimal, end: Decimal, done: int, days: int) -> Decimal:
    return start if start == end or not days else start + (end - start) * done / days


@dataclass(frozen=True)
class _Between:
    """The days from one statement to the day before the next."""

    before: Statement
    after: Statement
    middle: date
    paths: dict[int, _Path]
    trades: list[Transaction]

    def price(self, security_id: int, day: date) -> tuple[Decimal, str]:
        p, a, m = self.paths[security_id], self.before.day, self.middle
        if day < m:
            return _line(*p.first, (day - a).days, (m - a).days), p.currency
        return _line(*p.second, (day - m).days, (self.after.day - m).days), p.currency


@dataclass(frozen=True)
class Early:
    """An account's estimated history: from `start`, the day after the first statement (valued at
    that statement, like any opening), up to the day before `exact_from` (its T)."""

    start: date
    exact_from: date
    parts: list[_Between]  # in order, each ending where the next begins

    def _at(self, day: date) -> _Between:
        i = bisect.bisect_right(self.parts, day, key=lambda p: p.before.day)
        return self.parts[max(i - 1, 0)]

    @property
    def trades(self) -> list[Transaction]:
        return [t for p in self.parts for t in p.trades if t.value_date >= self.start]

    def securities(self, start: date, end: date) -> set[int]:
        """Those in the statements around the days [start, end]."""
        return {
            s for p in self.parts if p.after.day >= start and p.before.day <= end for s in p.paths
        }

    def position(self, day: date) -> Position:
        """Holdings at the end of a day before `exact_from`."""
        part = self._at(day)
        held = (part.before if day < part.middle else part.after).held
        return Position({s: h.quantity for s, h in held.items()}, {}, self)

    def price(self, security_id: int, day: date) -> tuple[Decimal, str]:
        return self._at(day).price(security_id, day)

    def value(
        self, market: Market, security_id: int, quantity: Decimal, day: date, currency: str
    ) -> Decimal:
        part = self._at(day)
        price, quoted = part.price(security_id, day)
        stated = part.before.held.get(security_id) if day == part.before.day else None
        if (
            stated is not None
            and stated.value_ils is not None
            and (currency == "ILS" or quoted != currency)
        ):
            return market.convert(stated.value_ils, "ILS", day, currency)
        market.record_doubt(security_id, day)
        return market.convert(quantity * price, quoted, day, currency)

    def stretches(self) -> list[tuple[date, date, Position]]:
        """The days over which the holdings don't change (first, last), up to the day before the
        one the opening position is valued on."""
        out = []
        for p in self.parts:
            for begins, stop in ((p.before.day, p.middle), (p.middle, p.after.day)):
                first = max(begins, self.start - DAY)
                if first < stop:
                    out.append((first, stop - DAY, self.position(first)))
        return out


@dataclass(frozen=True)
class Found:
    early: Early | None
    note: Note | None  # why older statements don't count
    questions: list[SplitQuestion]  # still to answer


NOTHING = Found(None, None, [])


# ---- What the statements say


def _statements(
    session: Session, account_id: int, before: date, ignored: frozenset[date]
) -> tuple[list[Statement], dict[date, int]]:
    """The account's statements dated before a day, in order, and those with a security that has
    neither a price nor a value (its id). One that lists nothing counts: nothing was held."""
    empty = session.scalars(
        select(Import.as_of).where(
            Import.account_id == account_id,
            Import.report_kind == ReportKind.HOLDINGS,
            Import.status == ImportStatus.COMMITTED,
            Import.as_of < before,
        )
    )
    held: dict[date, dict[int, Held]] = {d: {} for d in empty if d is not None}
    unpriced: dict[date, int] = {}
    maya = _maya_prices(session, account_id, before)
    for h, currency, unit in session.execute(
        select(HoldingsSnapshot, Security.currency, Security.price_unit)
        .join(Security, Security.id == HoldingsSnapshot.security_id)
        .where(HoldingsSnapshot.account_id == account_id, HoldingsSnapshot.as_of < before)
    ):
        lines = held.setdefault(h.as_of, {})
        if not h.quantity:
            continue
        if (found := maya.get((h.security_id, h.as_of))) is not None:
            lines[h.security_id] = Held(h.quantity, found, "ILS", h.quantity * found)
        elif h.price is not None and currency is not None:
            price = in_major(h.price, h.price_unit or unit)
            lines[h.security_id] = Held(h.quantity, price, currency, h.value_ils)
        elif h.value_ils is not None:
            lines[h.security_id] = Held(h.quantity, h.value_ils / h.quantity, "ILS", h.value_ils)
        else:
            unpriced[h.as_of] = h.security_id
    return [Statement(d, held[d]) for d in sorted(held) if d not in ignored], unpriced


def _maya_prices(
    session: Session, account_id: int, before: date
) -> dict[tuple[int, date], Decimal]:
    """Maya's price (shekels per unit: a Maya file is always in shekels) for the account's
    statement lines dated before a day, where one is stored for the statement's own day. For a
    mutual fund it is the price the fund published for that day; the bank's statement copies it,
    sometimes days late, so it wins over the statement's price and value (decided with the
    maintainer, 11/12/2026, old#575)."""
    lines = select(HoldingsSnapshot.security_id, HoldingsSnapshot.as_of).where(
        HoldingsSnapshot.account_id == account_id, HoldingsSnapshot.as_of < before
    )
    wanted = {(s, day) for s, day in session.execute(lines)}
    if not wanted:
        return {}
    return {
        (p.security_id, p.date): in_major(p.close, p.unit)
        for p in session.scalars(
            select(Price).where(
                Price.source == PriceSource.MAYA_FILE,
                Price.security_id.in_({s for s, _ in wanted}),
                Price.date < before,
            )
        )
        if (p.security_id, p.date) in wanted and p.currency == "ILS"
    }


def _opening(d: AccountData, market: Market) -> Statement:
    """The position the transactions start from, the day before them, at that day's prices."""
    assert d.health.opening is not None
    day = d.health.opening.start - DAY
    held = {}
    for security_id, quantity in d.health.opening.quantities.items():
        quote = market.quote(security_id, day)
        held[security_id] = Held(quantity, quote.price, quote.currency, None)
    return Statement(day, held)


def _same_currency(a: Held, b: Held, a_day: date, b_day: date, market: Market) -> tuple[Held, Held]:
    """Both lines priced in one currency (they differ only where a line has just a shekel value,
    or the market quotes the security in another one than the statements)."""
    if a.currency == b.currency:
        return a, b

    def in_shekels(h: Held, day: date) -> Held:
        return replace(h, price=market.convert(h.price, h.currency, day, "ILS"), currency="ILS")

    return in_shekels(a, a_day), in_shekels(b, b_day)


def _in_one_currency(a: Statement, b: Statement, market: Market) -> tuple[int, MarketError] | None:
    """None when every security in both can be priced in one currency, else one that can't, and
    the missing rate."""
    for security_id in sorted({*a.held} & {*b.held}):
        try:
            _same_currency(a.held[security_id], b.held[security_id], a.day, b.day, market)
        except MarketError as e:
            return security_id, e
    return None


def _looks_split(a: Held, b: Held) -> bool:
    """Whether the value changed by a smaller factor than the price (half is as far as double), so
    the price moved against the units by more than the square root of their change: doubled units
    are asked about once the price is down by about 30%."""
    before, after = a.quantity * a.price, b.quantity * b.price
    if before <= 0 or after <= 0 or a.quantity <= 0 or b.quantity <= 0:
        return False
    value, price = after / before, b.price / a.price
    nearer_to_a_split = max(value, 1 / value) < max(price, 1 / price)
    return _units_like_a_split(a, b) and nearer_to_a_split


def _units_like_a_split(a: Held, b: Held) -> bool:
    units = b.quantity / a.quantity
    return units > 0 and max(units, 1 / units) >= SPLIT_UNITS


# ---- The trades between them


def _trade(
    account_id: int, security_id: int, day: date, units: Decimal, price: Decimal, currency: str
) -> Transaction:
    """An estimated trade, never added to the session."""
    amount = -units * price
    return Transaction(
        account_id=account_id, security_id=security_id, value_date=day,
        type=TransactionType.BUY if units > 0 else TransactionType.SELL,
        raw_action=ESTIMATED_TRADE, quantity=units, price=price, currency=currency,
        amount_ccy=amount, commission=ZERO, custody_fee=ZERO, tax_il=ZERO, tax_foreign=ZERO,
        raw_json={"estimate": STATEMENT_ESTIMATE},
    )  # fmt: skip


def _between(
    account_id: int,
    before: Statement,
    after: Statement,
    splits: set[tuple[int, date, date]],
    market: Market,
) -> _Between:
    """The trades and the prices between two consecutive statements."""
    a, b = before.day, after.day
    middle = _middle(a, b)
    paths: dict[int, _Path] = {}
    trades: list[Transaction] = []
    for security_id in sorted({*before.held, *after.held}):
        x, y = before.held.get(security_id), after.held.get(security_id)
        if x is None or y is None:  # it appears (at its first price) or disappears (at its last)
            h = x or y
            assert h is not None
            paths[security_id] = _Path(h.currency, (h.price, h.price), (h.price, h.price))
            units, price, currency = (h.quantity if x is None else -h.quantity), h.price, h.currency
            trades.append(_trade(account_id, security_id, middle, units, price, currency))
            continue
        x, y = _same_currency(x, y, a, b, market)
        units = y.quantity - x.quantity
        if (security_id, a, b) in splits:  # the units changed at no cost
            ratio = y.quantity / x.quantity
            at = _line(x.price / ratio, y.price, (middle - a).days, (b - a).days)
            paths[security_id] = _Path(x.currency, (x.price, at * ratio), (at, y.price))
            trades.append(_trade(account_id, security_id, middle, units, ZERO, x.currency))
            continue
        if units:
            at = (x.price + y.price) / 2
            trades.append(_trade(account_id, security_id, middle, units, at, x.currency))
        else:
            at = _line(x.price, y.price, (middle - a).days, (b - a).days)
        paths[security_id] = _Path(x.currency, (x.price, at), (at, y.price))
    return _Between(before, after, middle, paths, trades)


def _answers(session: Session, account_id: int) -> dict[tuple[int, date, date], bool]:
    return {
        (c.security_id, c.start, c.end): c.split
        for c in session.scalars(
            select(StatementChange).where(StatementChange.account_id == account_id)
        )
    }


def early_history(market: Market, d: AccountData) -> Found:
    """The account's history before its transactions, as far back as its statements allow. Nothing
    for an account that holds cash, one with no history of its own, or one whose start the user
    chose (or that opened then): its transactions may reach further back than its T."""
    opening, segment = d.health.opening, d.health.coverage.segment
    if (
        d.account.cash_model is not CashModel.OUTSIDE
        or opening is None
        or segment is None
        or opening.start != segment.start
        or (d.account.opened_at is not None and d.account.opened_at >= opening.start)
        or not d.history
        or d.health.status == "fail"
    ):
        return NOTHING
    key = (d.account.id, opening.start, d.ignored)
    if key not in market.early:
        with market.unrecorded():  # the opening's own valuation says what is approximate
            market.early[key] = _find(market, d)
    found = market.early[key]
    assert isinstance(found, Found)
    return found


def _not_counted(
    session: Session, account: str, day: date, security_id: int, rate: MarketError | None
) -> Note:
    """That the statements up to `day` don't count: the security has no price in that one, or
    (`rate`) the rate to compare it with the next is missing. A currency with no rate at all is
    what is said then, not the security: the same lack may be behind others."""
    said = f"{account}: its statements up to {day:%d/%m/%Y} don't count: "
    if rate is not None and rate.note.code == "no_rate_at_all":
        currency = rate.note.params["currency"]
        return Note(
            "statement_no_rate_at_all",
            f"{said}there is no {currency} exchange rate at all",
            account=account, date=day, currency=currency,
        )  # fmt: skip
    name = session.get_one(Security, security_id).name
    return Note(
        "statement_unpriced" if rate is None else "statement_no_rate",
        f"{said}{name} has no {'price' if rate is None else 'exchange rate'} there",
        account=account, date=day, security_id=security_id, security_name=name,
    )  # fmt: skip


def _find(market: Market, d: AccountData) -> Found:
    opening = d.health.opening
    assert opening is not None
    session, name = market.session, d.account.display_name
    # A statement of the opening's own day says nothing the opening doesn't.
    statements, unpriced = _statements(session, d.account.id, opening.start - DAY, d.ignored)
    if not statements:
        return NOTHING
    try:
        chain = [*statements, _opening(d, market)]
    except MarketError:  # the exact history can't be valued at its start either
        return NOTHING
    first, note = 0, None
    for i in range(len(chain) - 1, 0, -1):
        a, b = chain[i - 1], chain[i]
        without = unpriced.get(a.day)
        if without is not None:
            first, note = i, _not_counted(session, name, a.day, without, None)
            break
        if (apart := _in_one_currency(a, b, market)) is not None:
            first, note = i, _not_counted(session, name, a.day, *apart)
            break
        if (b.day - a.day).days > MAX_GAP_DAYS:
            first = i
            note = Note(
                "statements_gap",
                f"{name}: its statements up to {a.day:%d/%m/%Y} don't count: there is none between "
                f"{a.day:%d/%m/%Y} and {b.day:%d/%m/%Y}",
                account=name, start=a.day, end=b.day,
            )  # fmt: skip
            break
    chain = chain[first:]
    answers = _answers(session, d.account.id)
    splits: set[tuple[int, date, date]] = set()  # only while the statements still look like one
    questions: list[SplitQuestion] = []
    first = 0
    for i in range(1, len(chain)):
        a, b = chain[i - 1], chain[i]
        for security_id in sorted({*a.held} & {*b.held}):
            x, y = a.held[security_id], b.held[security_id]
            if x.quantity == y.quantity:
                continue
            if _looks_split(*_same_currency(x, y, a.day, b.day, market)):
                key = (security_id, a.day, b.day)
                if key in answers:
                    if answers[key]:
                        splits.add(key)
                    continue
                questions.append(SplitQuestion(d.account.id, security_id, a.day, b.day,
                                               x.quantity, y.quantity))  # fmt: skip
                first = i
    if questions:
        last = questions[-1]
        security = session.get(Security, last.security_id)
        assert security is not None
        note = Note(
            "statements_wait_for_answer",
            f"{name}: its statements up to {last.start:%d/%m/%Y} don't count until you say on the "
            f"Data page whether {security.name} was split",
            account=name, date=last.start, security_id=security.id, security_name=security.name,
        )  # fmt: skip
    chain = chain[first:]
    parts = [_between(d.account.id, a, b, splits, market) for a, b in pairwise(chain)]
    early = Early(chain[0].day + DAY, opening.start, parts) if parts else None
    return Found(early, note, questions)


# An account's history that starts late for want of a rate (`history_from`).
RATE_CUTS = frozenset({"history_from_rate", "history_from_no_rate"})
# What `Market.rate` raises: none by that day, or none on any day.
NO_RATE = frozenset({"no_rate", "no_rate_at_all"})


def history_from(account: str, day: date, cause: Note | None, rate_from: date | None) -> Note:
    """That an account's history counts only from `day`, naming what it held before then that can't
    be valued: a security with no price at all, or a currency with no rate. `rate_from` is the
    first day with a rate of that currency; None (none at all) is said, so that `day` doesn't read
    as the one where rates begin."""
    said = f"{account}: its history counts from {day:%d/%m/%Y}: "
    if cause is not None and cause.code == "no_price":
        name = cause.params["security_name"]
        return Note(
            "history_from_price",
            f"{said}{name}, which it held before then, has no price for that time, nor a "
            "price it was bought at by then",
            account=account, date=day, security_id=cause.params["security_id"],
            security_name=name,
        )  # fmt: skip
    if cause is not None and cause.code in NO_RATE:
        currency = cause.params["currency"]
        if rate_from is None:
            return Note(
                "history_from_no_rate",
                f"{said}before then it needed an exchange rate for {currency}, and there is "
                "none at all",
                account=account, date=day, currency=currency,
            )  # fmt: skip
        return Note(
            "history_from_rate",
            f"{said}there is no {currency} exchange rate before then",
            account=account, date=day, currency=currency,
        )  # fmt: skip
    return Note("history_from", f"{said}something it held before then can't be valued",
                account=account, date=day)  # fmt: skip


def first_rate_of(market: Market, cause: Note | None) -> date | None:
    """The first day with a rate of the currency a missing rate is about; None with no such rate at
    all, and for any other cause."""
    if cause is None or cause.code not in NO_RATE:
        return None
    return market.first_rate_day(str(cause.params["currency"]))


def no_rate_before(account: str, currency: str, day: date | None) -> Note:
    """A missing rate that isn't what the account's history starts at: something else cuts it
    later, and says from which day. `day` is the first one with a rate; None when the currency has
    no rate at all, said without a day (any would read as the one where rates begin)."""
    if day is None:
        return Note(
            "no_rate_at_all",
            f"{account}: there is no {currency} exchange rate at all",
            account=account, currency=currency,
        )  # fmt: skip
    return Note(
        "no_rate_before",
        f"{account}: there is also no {currency} exchange rate before {day:%d/%m/%Y}",
        account=account, currency=currency, date=day,
    )  # fmt: skip


def price_may_ask(market: Market, d: AccountData, security_id: int, *, all_prices: bool) -> bool:
    """Whether a price for the security could raise (or settle) the question whether it was split,
    so that the day its account's history starts can't be told without the price: its units
    changed like a split's between the last statement that counts and the opening, the one line
    valued at a market price. With `all_prices` (a Maya file, whose prices replace the
    statements' own) between any two statements. An answered change asks nothing."""
    assert d.health.opening is not None
    opening = d.health.opening.start - DAY
    if any(
        q.security_id == security_id and (all_prices or q.end == opening)
        for q in early_history(market, d).questions
    ):
        return True
    if d.early is None:
        return False
    answers = _answers(market.session, d.account.id)
    for p in d.early.parts if all_prices else d.early.parts[-1:]:
        a, b = p.before.held.get(security_id), p.after.held.get(security_id)
        answered = (security_id, p.before.day, p.after.day) in answers
        if a is not None and b is not None and not answered and _units_like_a_split(a, b):
            return True
    return False


def _rates_from(market: Market, early: Early, currency: str) -> tuple[date, Note | None]:
    """The first day from which every rate the estimated days need exists (a rate, once there is
    one, stays known), and the rate missing the day before it."""

    def missing_on(currencies: list[str], day: date) -> Note | None:
        for ccy in currencies:
            try:
                market.rate(ccy, day)
            except MarketError as e:
                return note_of(e)
        return None

    for p in reversed(early.parts):
        used = sorted({path.currency for path in p.paths.values()} | {currency})
        if len(used) > 1 and missing_on(used, p.before.day) is not None:
            low, high = p.before.day + DAY, p.after.day
            while low < high:
                middle = low + (high - low) // 2
                if missing_on(used, middle) is None:
                    high = middle
                else:
                    low = middle + DAY
            return low, missing_on(used, low - DAY)
    return early.parts[0].before.day, None


def _with_rates(market: Market, early: Early, currency: str) -> tuple[Early | None, Note | None]:
    """The estimated history from the first day it can be valued on in `currency` (None when only
    the exact one can), and the rate missing before it. The same for an account, a security and a
    tag: a missing rate before T never takes a figure away."""
    with market.unrecorded():
        first, missing = _rates_from(market, early, currency)
    if first >= early.exact_from - DAY:
        return None, missing
    if first < early.start:
        return early, None
    parts = [p for p in early.parts if p.after.day > first]
    return replace(early, start=first + DAY, parts=parts), missing


def with_early(market: Market, d: AccountData, currency: str) -> AccountData:
    """The account with its estimated history in front, if it has one, for figures in
    `currency`."""
    found = early_history(market, d)
    whole, early, note = found.early, found.early, found.note
    rate_from: date | None = None
    if whole is not None:
        early, missing = _with_rates(market, whole, currency)
        if early is not whole:
            start = whole.exact_from if early is None else early.start
            rate_from = first_rate_of(market, missing)
            note = history_from(d.account.display_name, start, missing, rate_from)
    if early is None:
        return replace(d, early_note=note, early_rate_from=rate_from) if note is not None else d
    exact = [t for t in d.transactions if t.value_date >= early.exact_from]
    return replace(d, early=early, early_note=note, early_rate_from=rate_from,
                   transactions=[*early.trades, *exact])  # fmt: skip


# ---- The questions on Data


def split_questions(session: Session, portfolio_id: int) -> list[SplitQuestion]:
    """The changes between the portfolio's old statements that only the user can explain."""
    from tik.analytics.known import checked  # known imports this module

    market = Market(session, portfolio_id)
    out: list[SplitQuestion] = []
    for account in session.scalars(
        select(Account)
        .where(Account.id.in_(early_cuts(session, portfolio_id)))
        .order_by(Account.id)
    ):
        d = checked(session, account, market)
        if d is not None:
            out += early_history(market, d).questions
    return out


def answer_split(
    session: Session, portfolio_id: int, account_id: int, security_id: int,
    start: date, end: date, split: bool,
) -> None:  # fmt: skip
    """Record what the change was. Only a current question can be answered."""
    asked = {(q.account_id, q.security_id, q.start, q.end)
             for q in split_questions(session, portfolio_id)}  # fmt: skip
    if (account_id, security_id, start, end) not in asked:
        raise ValueError("not a change tik asks about")
    session.add(StatementChange(account_id=account_id, security_id=security_id, start=start,
                                end=end, split=split, answered_at=datetime.now(UTC)))  # fmt: skip
    session.flush()


def answered_splits(session: Session, portfolio_id: int) -> list[StatementChange]:
    """The portfolio's answers, by account and date (to change one)."""
    return list(
        session.scalars(
            select(StatementChange)
            .join(Account, Account.id == StatementChange.account_id)
            .where(Account.portfolio_id == portfolio_id)
            .order_by(StatementChange.account_id, StatementChange.start, StatementChange.id)
        )
    )


def undo_split(session: Session, portfolio_id: int, change_id: int) -> None:
    """Take an answer back: the question returns when it still applies."""
    found = next((c for c in answered_splits(session, portfolio_id) if c.id == change_id), None)
    if found is None:
        raise ValueError(f"no answer {change_id}")
    session.delete(found)
    session.flush()
