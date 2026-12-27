"""The value an account counts at when it can't be valued in full (old#393).

The rule (the maintainer, 07/12/2026): an account that ever had a value never leaves the total. At
worst its value is outdated, and the page says so. See docs/plan/10-analytics.md, "An account that
can't be valued today".

`settle` is the one way every page gets an account: complete, or narrowed to what is known of it.

- Its data fails a check: the latest state that passes, else what its newest report that can be
  valued states (reconcile/last_state.py).
- Something can't be priced: the last day everything can be (V, `known_to`), and the first day from
  which everything up to V can (J, `known_from`).

After V its value is the value at V plus the money known to have moved in or out since (`since`),
flat otherwise. The same money counts as contributions, so becoming outdated is neither a gain nor
a loss, and money moved to another account isn't counted twice or lost."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from tik.analytics.early import (
    RATE_CUTS,
    first_rate_of,
    history_from,
    no_rate_before,
    with_early,
)
from tik.analytics.flows import (
    DAY,
    INSIDE_EXTERNAL,
    TRANSFERS,
    ZERO,
    AccountData,
    AnalyticsError,
    Position,
    View,
    incomplete,
    position_value,
    scope_flows,
    transaction_flows,
)
from tik.analytics.loans import loan_of
from tik.analytics.market import ApproximateKey, Market, MarketError
from tik.analytics.property_value import cash_moved
from tik.db.enums import AccountKind, CashModel, PropertyItem, TransactionType
from tik.db.models import Account, Transaction
from tik.notes import Note, note_of
from tik.reconcile.last_state import last_checked, reported_since, stated
from tik.reconcile.unreported import is_estimate

EMPTY = Decimal(1)  # cash under one unit of its currency is what closing an account leaves
TRADES = {TransactionType.BUY, TransactionType.SELL}


@dataclass(frozen=True)
class Holding:
    account_id: int
    security_id: int | None  # None: cash
    currency: str  # what it's quoted in (the cash's own currency)
    value: Decimal  # in the allocation's currency
    # Units held, and the price per unit (in `currency`) the value used. None for cash, and for an
    # outdated holding whose value isn't units x price any more.
    quantity: Decimal | None = None
    price: Decimal | None = None
    property_country: str | None = None  # a property's, whose value isn't cash
    mortgage: bool = False  # what is owed on a property (negative)
    to_seller: bool = False  # of those, what of its price is still to pay to the seller (#397)


@dataclass(frozen=True)
class Outdated:
    """An account that counts in the total at a value that isn't today's."""

    account_id: int
    as_of: date  # the last day it could be valued
    value: Decimal  # what it counts at: the value that day plus the money moved since
    reason: Note
    # Counted up to the end, but without a holdings report that doesn't fit its other data.
    without_report: bool


# ---- What is known of an account


def _kept(account: Account) -> bool:
    """Whether a page works the account out once. Not a property: a trial
    (`property_value.trying`) changes what it is worth within one market, and it has no reports
    that could disagree."""
    return account.account_kind is not AccountKind.PROPERTY


def _loaded(session: Session, account: Account, market: Market | None) -> AccountData:
    """The account with all its data, read once per `market` (one page), but a property."""
    if market is None or not _kept(account):
        return AccountData.load(session, account)
    key = ("loaded", account.id)
    if key not in market.accounts:
        market.accounts[key] = AccountData.load(session, account)
    found = market.accounts[key]
    assert isinstance(found, AccountData)
    return found


def checked(session: Session, account: Account, market: Market | None = None) -> AccountData | None:
    """The account with the latest data that passes its checks (all of it, for a complete
    account); None when none does. For what is computed row by row (costs, a security's return),
    where one unpriced security mustn't cut the history of the others. Worked out once per `market`
    (one page), when it is given, but a property each time."""
    if market is None or not _kept(account):
        return _checked(session, account, None)
    key = ("checked", account.id)
    if key not in market.accounts:
        market.accounts[key] = _checked(session, account, market)
    found = market.accounts[key]
    assert found is None or isinstance(found, AccountData)
    return found


def _checked(session: Session, account: Account, market: Market | None) -> AccountData | None:
    d = _loaded(session, account, market)
    if account.account_kind is AccountKind.PROPERTY and d.home is None:
        return None  # no value was entered: no earlier state or report has one either
    if d.health.status != "fail" and d.health.opening is not None:
        return _reaching_start(d)
    found = last_checked(session, d.health)
    if found is None:
        return None
    return _reaching_start(replace(d, health=found.health, known_to=found.known_to,
                                   ignored=found.ignored, reason=_failure(d)))  # fmt: skip


def _reaching_start(d: AccountData) -> AccountData:
    """An account known only to a day before its start (the report that contradicts it is older)
    has a value that day and no history. Its opening is rolled back to there, so what moved between
    that day and its start counts once, as money moved since."""
    opening = d.health.opening
    last = min((x for x in (d.health.valued_to, d.known_to) if x is not None), default=None)
    if opening is None or last is None or last >= opening.start:
        return d
    quantities, cash = dict(opening.quantities), dict(opening.cash)
    for t in d.transactions:
        if not last < t.value_date < opening.start:
            continue
        if t.security_id is not None and t.quantity:
            quantities[t.security_id] = quantities.get(t.security_id, ZERO) - t.quantity
        if d.account.cash_model is CashModel.INSIDE:
            cash[t.currency] = cash.get(t.currency, ZERO) - t.amount_ccy
    start = replace(opening, start=last + DAY, quantities=quantities, cash=cash)
    return replace(d, health=replace(d.health, opening=start), known_to=last, history=False)


def _failure(d: AccountData) -> Note | None:
    """The first check the account's data fails."""
    m = next((m for m in d.health.messages if m.level == "fail"), None)
    return None if m is None else Note(m.code, m.text, **m.params)


def _named(note: Note, account: Account) -> Note:
    """The note with the account it is about, unless it already says so."""
    if "account" in note.params:
        return note
    name = account.display_name
    return Note(note.code, f"{name}: {note}", **{**note.params, "account": name})


def fit_homes(
    loaded: list[AccountData], market: Market, end: date, currency: str
) -> tuple[list[AccountData], list[tuple[Account, Note]]]:
    """The accounts for costs, where a property has only a value that the shares are of: each
    property from the first day it can be valued, as in the other figures, so that an old one
    doesn't leave every share out; and those that can't be valued at all, with why."""
    fitted: list[AccountData] = []
    without: list[tuple[Account, Note]] = []
    for d in loaded:
        found = d if d.home is None else settle(market.session, d.account, market, end, currency)
        if isinstance(found, AccountData):
            fitted.append(found if found.home is None else replace(found, whole=True))
        else:
            without.append((d.account, found))
    return fitted, without


def settle(
    session: Session,
    account: Account,
    market: Market,
    end: date,
    currency: str = "ILS",
    view: View = View.NET,
    daily: bool = False,
) -> AccountData | Note:
    """The account as far as it is known by `end`, or why nothing of it is. What comes back can
    be valued on its `last_day(end)`, and (with `history`) its flows computed up to there; with
    `daily` also its value on every day in between, for a chart or a time-weighted return (its
    value at `end` is the same either way, its history may start later)."""
    found = checked(session, account, market)
    with market.unrecorded():  # finding what can be valued isn't what the numbers rest on
        problem: Note | None = None
        if found is not None:
            found = with_early(market, found, currency)
            if not has_begun(found, end):
                return found
            fitted = _fit(found, market, end, currency, view, daily)
            if isinstance(fitted, AccountData):
                if _counts_at_nothing(fitted, found.last_day(end), market, end, currency):
                    # A newer report that says what came in since is worth beats 0.
                    newer = _stated(session, account, market, end, currency, fitted.reason,
                                    fitted.last_day(end))  # fmt: skip
                    if newer is not None:
                        return newer
                return _with_estimated(fitted, market, end, currency)
            problem = fitted
        return _stated(session, account, market, end, currency, problem) or _named(
            problem or incomplete(account), account
        )


def _counts_at_nothing(
    d: AccountData, last: date, market: Market, end: date, currency: str
) -> bool:
    """Whether the account was empty on its last valued day, before `last`, and nothing that came
    in since has a value."""
    known_to = d.last_day(end)
    if known_to >= last:
        return False
    held = d.position(known_to)
    empty = not held.quantities and all(abs(a) < EMPTY for a in held.cash.values())
    return empty and not since(d, market, end, currency).steps


def _stated(
    session: Session, account: Account, market: Market, end: date, currency: str,
    problem: Note | None, after: date = date.min,
) -> AccountData | None:  # fmt: skip
    """The account at what its newest statement that can be valued says (one of a day after
    `after`); None without any. The reason is the price a newer one lacks, or the rest of its data
    (`problem`), else the check that fails."""
    strict = _loaded(session, account, market)
    unpriced: Note | None = None
    for statement in stated(session, strict.health, end):
        if statement.day <= after:
            break
        d = replace(strict, health=statement.health, known_to=statement.day, history=False,
                    reason=unpriced or problem or _failure(strict) or incomplete(account),
                    stated_values=statement.values)  # fmt: skip
        try:
            # What it states is its position: a ledger can have thousands of days to try.
            opening = statement.health.opening
            assert opening is not None
            inside = account.cash_model is CashModel.INSIDE
            held = Position({s: q for s, q in opening.quantities.items() if q},
                            {c: a for c, a in opening.cash.items() if a and inside})  # fmt: skip
            holdings_at(d, market, statement.day, currency, held)
        except MarketError as e:
            unpriced = unpriced or note_of(e)
            continue
        return d
    return None


@dataclass(frozen=True)
class _Stretch:
    """Days [first, last] over which what the account holds doesn't change."""

    first: date
    last: date
    position: Position
    rows: list[Transaction]  # those of its first day, which made it


def _stretches(d: AccountData, last: date) -> list[_Stretch]:
    """From the day before its start to `last`, in order; rolled forward once."""
    opening = d.health.opening
    assert opening is not None
    if d.home is not None:
        return _home_stretches(d, opening.start, last)
    rows: dict[date, list[Transaction]] = defaultdict(list)
    estimated: dict[date, list[Transaction]] = defaultdict(list)  # before T, from its statements
    for t in d.transactions:
        if opening.start <= t.value_date <= last:
            rows[t.value_date].append(t)
        elif t.value_date < opening.start and d.early is not None:
            estimated[t.value_date].append(t)
    quantities, cash = dict(opening.quantities), dict(opening.cash)
    if d.account.cash_model is CashModel.OUTSIDE:
        cash = {}
    out: list[_Stretch] = []
    if d.early is not None:
        out = [
            _Stretch(first, min(until, last), position, estimated.get(first, []))
            for first, until, position in d.early.stretches()
            if first <= last
        ]
        if last < opening.start - DAY:
            return out
    days = sorted(rows)
    for first, after in zip([opening.start - DAY, *days], [*days, last + DAY], strict=True):
        for t in rows.get(first, []):
            _apply(t, quantities, cash, d.account.cash_model)
        position = Position({s: q for s, q in quantities.items() if q},
                            {c: a for c, a in cash.items() if a})  # fmt: skip
        made_by = rows.get(first) or estimated.get(first, [])
        out.append(_Stretch(first, after - DAY, position, made_by))
    return out


def _home_stretches(d: AccountData, start: date, last: date) -> list[_Stretch]:
    """A property's: from the day before its first value, the days its value changes."""
    assert d.home is not None
    made_by: dict[date, list[Transaction]] = defaultdict(list)
    for t in d.transactions:
        made_by[t.value_date].append(t)
    days = sorted(day for day in {start - DAY, *d.home.days, *made_by} if day <= last)
    return [
        _Stretch(first, after - DAY, d.position(first), made_by.get(first, []))
        for first, after in zip(days, [*days[1:], last + DAY], strict=True)
    ]


def _apply(
    t: Transaction, quantities: dict[int, Decimal], cash: dict[str, Decimal], model: CashModel
) -> None:
    if t.security_id is not None and t.quantity:
        quantities[t.security_id] = quantities.get(t.security_id, ZERO) + t.quantity
    if model is CashModel.INSIDE:
        moved = t.amount_ccy if t.property_item is None else cash_moved(t)
        if t.property_item is PropertyItem.IMPROVEMENT:
            moved += abs(t.amount_ccy)  # the property is worth it more
        cash[t.currency] = cash.get(t.currency, ZERO) + moved


def _fit(
    d: AccountData, market: Market, end: date, currency: str, view: View, daily: bool
) -> AccountData | Note:
    """`d` narrowed to the days it can be valued on: to V, the last one, and from J, the first day
    from which everything up to V can be (its opening is valued the day before). Whole when
    everything can, which costs one computation; the error when no day can be valued. Once a
    holding can be priced it stays so (the last known price and rate are kept), so only the days
    its holdings change, and one search inside a stretch, are tried."""
    last = d.last_day(end)
    if not d.history:
        try:
            holdings_at(d, market, last, currency)
        except MarketError as e:
            return note_of(e)
        return d
    stretches = _stretches(d, last)
    error: Note | None = None
    try:
        scope_flows([d], market, date.min, end, currency, view)
        if daily:
            for s in stretches:
                position_value(market, s.position, s.first, currency)
        return d
    except (MarketError, AnalyticsError) as e:
        error = note_of(e)

    def failure(s: _Stretch, day: date) -> Note | None:
        try:
            position_value(market, s.position, day, currency)
        except MarketError as e:
            return note_of(e)
        return None

    i = len(stretches) - 1
    first_failure: Note | None = None
    while i >= 0 and (found := failure(stretches[i], stretches[i].last)) is not None:
        first_failure = first_failure or found
        i -= 1
    if i < 0:
        return first_failure or error
    known_to, emptied = stretches[i].last, i
    outside = d.account.cash_model is CashModel.OUTSIDE

    def flow_failure(s: _Stretch) -> Note | None:
        try:
            for t in s.rows:
                transaction_flows(outside, t, market, currency, view, False, None)
        except (MarketError, AnalyticsError) as e:
            return note_of(e)
        return None

    cut_by: Note | None = None
    while True:
        s = stretches[i]
        low, high = s.first, s.last  # the first day of the stretch it can be valued on
        while low < high:
            middle = low + (high - low) // 2
            if failure(s, middle) is None:
                high = middle
            else:
                low = middle + DAY
        known_from = low + DAY
        if low > s.first:
            cut_by = failure(s, low - DAY)
            break
        if i == 0:
            break
        cut_by = flow_failure(s) or failure(stretches[i - 1], stretches[i - 1].last)
        if cut_by is not None:
            break
        i -= 1
    later = d.known_to is not None and d.known_to > end  # says nothing about a day by `end`
    narrowed = replace(
        d,
        known_from=known_from if known_from > d.start else None,
        cut_by=cut_by if known_from > d.start else None,
        cut_rate_from=first_rate_of(market, cut_by) if known_from > d.start else None,
        known_to=known_to if known_to < last else None if later else d.known_to,
        # What can't be priced, when that is what sets the day: a check that failed says less then.
        reason=first_failure if known_to < last else d.reason,
        history=known_from <= known_to,
    )
    # An account that was empty on that day, with nothing of a value since: it counts at 0 when it
    # once had a value, else it never had one.
    if _counts_at_nothing(narrowed, last, market, end, currency) and not any(
        ((s.position.quantities or s.position.cash) and failure(s, s.last) is None)
        or any(_came_in(d, t, market, currency) for t in s.rows)
        for s in stretches[: emptied + 1]
    ):
        return first_failure or error
    return narrowed


# ---- Estimated prices

ESTIMATED_SHARE = Decimal("0.2")  # more than this roughly estimated: said more strongly


def _with_estimated(d: AccountData, market: Market, end: date, currency: str) -> AccountData:
    note = estimated_prices(d, market, end, currency)
    return d if note is None else replace(d, estimated_note=note)


def estimated_prices(d: AccountData, market: Market, end: date, currency: str) -> Note | None:
    """That on some days of the account's history (from its transactions on) roughly estimated
    prices (held from a cost or a later price, or between two prices more than about a month and a
    half apart: `Market.rough`) make up more than a fifth of its value, from the first such day to
    the last. An estimate between two monthly statements is close enough not to count. Its figures
    still show; this says more strongly than the per-price labels that they rest on estimates."""
    if not d.history:
        return None
    last = d.last_day(end)
    key = (d.account.id, currency, d.start, last, len(d.transactions))
    if key not in market.estimated_shares:
        market.estimated_shares[key] = _estimated_days(d, market, last, currency)
    found = market.estimated_shares[key]
    assert found is None or isinstance(found, tuple)
    if found is None:
        return None
    first, until = found
    name = d.account.display_name
    return Note(
        "estimated_prices_large",
        f"{name}: from {first:%d/%m/%Y} to {until:%d/%m/%Y}, estimated prices make up more than "
        "a fifth of its value on some days, so its figures then are rough",
        account=name, start=first, end=until,
    )  # fmt: skip


SAMPLE_DAYS = 7  # how often the share is checked; the period's two ends are found to the day


def _estimated_days(
    d: AccountData, market: Market, last: date, currency: str
) -> tuple[date, date] | None:
    """The first and last day on which rough estimates make up more than ESTIMATED_SHARE of the
    account's value (holdings and cash counted gross, so a loan doesn't shrink it). Checked once
    a week (and on each stretch's first and last day), then day by day next to the first and the
    last week found: an estimate between two prices costs a logarithm, and a fund's prices can be
    estimated for years. So a day is valued only when something on it is rough, and only until
    enough of the rest is known to hold the rough part under the share."""
    begin = d.start - DAY  # its opening is valued the day before
    parts: list[tuple[date, date, Position, list[int]]] = []
    with market.unrecorded():
        for s in _stretches(d, last):
            first = max(s.first, begin)
            if s.position.early is not None or first > s.last:
                continue  # estimated from its statements: said by `estimated_history`
            unsure = [i for i in s.position.quantities if not market.never_rough(i, first, s.last)]
            if unsure:
                parts.append((first, s.last, s.position, unsure))

        def over(position: Position, unsure: list[int], day: date) -> bool:
            try:
                rough = [i for i in unsure if market.rough(i, day)]
                if not rough:
                    return False
                units = position.quantities
                estimated = sum((abs(market.value(i, units[i], day, currency)) for i in rough),
                                ZERO)  # fmt: skip
                whole = estimated + sum((abs(market.convert(a, c, day, currency))
                                         for c, a in position.cash.items()), ZERO)  # fmt: skip
                for i in units:
                    if i in rough:
                        continue
                    if estimated <= whole * ESTIMATED_SHARE:
                        return False  # the rest only makes the share smaller
                    whole += abs(market.value(i, units[i], day, currency))
            except MarketError:
                return False
            return estimated > whole * ESTIMATED_SHARE

        def samples(first: date, until: date) -> list[date]:
            out = [first + DAY * n for n in range(0, (until - first).days + 1, SAMPLE_DAYS)]
            return out if out[-1] == until else [*out, until]

        def found(forward: bool) -> date | None:
            for first, until, position, unsure in parts if forward else reversed(parts):
                days = samples(first, until)
                for n in range(len(days)) if forward else reversed(range(len(days))):
                    if not over(position, unsure, days[n]):
                        continue
                    # The days between it and the sample checked before it, nearest that one first.
                    if forward:
                        between = (
                            [days[n - 1] + DAY * k for k in range(1, (days[n] - days[n - 1]).days)]
                            if n
                            else []
                        )
                    else:
                        after = days[n + 1] if n + 1 < len(days) else days[n]
                        between = [after - DAY * k for k in range(1, (after - days[n]).days)]
                    return next((x for x in between if over(position, unsure, x)), days[n])
            return None

        first_day = found(forward=True)
        if first_day is None:
            return None
        last_day = found(forward=False)
    assert last_day is not None
    return first_day, last_day


# ---- Its value


def holdings_at(
    d: AccountData, market: Market, day: date, currency: str, position: Position | None = None
) -> list[Holding]:
    """What the account held at the end of `day`, valued that day. A security without a price
    counts at the value its report states, where there is one, also over an estimate held from
    a cost or a later price (old#444). `position`: what it held then, where that is known."""
    out = []
    position = d.position(day) if position is None else position
    for security_id, quantity in position.quantities.items():
        if position.early is not None:
            price, quoted = position.early.price(security_id, day)
            value = position.value(market, security_id, quantity, day, currency)
            out.append(Holding(d.account.id, security_id, quoted, value, quantity, price))
            continue
        try:
            if security_id in d.stated_values:
                with market.unrecorded():  # an estimate the stated value replaces isn't named
                    if market.quote(security_id, day).held is not None:
                        raise MarketError("a stated value beats an estimate held from elsewhere")
            quote = market.quote(security_id, day)
        except MarketError:
            if security_id not in d.stated_values:
                raise
            value = market.convert(d.stated_values[security_id], "ILS", day, currency)
            out.append(Holding(d.account.id, security_id, "ILS", value, quantity))
            continue
        value = market.convert(quantity * quote.price, quote.currency, day, currency)
        out.append(Holding(d.account.id, security_id, quote.currency, value, quantity, quote.price))
    cash = dict(position.cash)
    if d.home is not None:  # the property, what is owed on it, and the cash a manager holds
        ccy = d.home.currency
        worth, held = d.home.value(day), d.held_by_manager(day)
        if worth:
            out.append(Holding(d.account.id, None, ccy, market.convert(worth, ccy, day, currency),
                               property_country=d.home.country))  # fmt: skip
        if owed := d.home.on_mortgage(day):
            out.append(Holding(d.account.id, None, ccy, market.convert(-owed, ccy, day, currency),
                               mortgage=True))  # fmt: skip
        if unpaid := d.home.to_seller(day):
            out.append(Holding(d.account.id, None, ccy, market.convert(-unpaid, ccy, day, currency),
                               mortgage=True, to_seller=True))  # fmt: skip
        cash = {ccy: held} if held else {}
    for ccy, amount in cash.items():
        out.append(Holding(d.account.id, None, ccy, market.convert(amount, ccy, day, currency)))
    return out


@dataclass(frozen=True)
class Since:
    """An account's value on its last valued day, and the money moved after it."""

    day: date
    base: Decimal
    steps: tuple[tuple[date, Decimal], ...]  # into the account is positive
    emptied: bool  # everything it held has left since
    # Moves that couldn't be valued, so they aren't in `steps` (besides what `reason` says).
    unpriced: tuple[Note, ...]

    def moved(self, until: date, after: date = date.min) -> Decimal:
        """The money moved in after `after`, up to the end of `until`."""
        return sum((a for day, a in self.steps if after < day <= until), ZERO)

    def value(self, day: date) -> Decimal:
        """Its value on a day from `day` on."""
        return self.base + self.moved(day)


def _moved(d: AccountData, t: Transaction, market: Market, currency: str) -> Decimal | None:
    """The money (or the worth of the units) a row moves into the account, at its own day's rate;
    None for a row that moves none."""
    if t.type in TRANSFERS:
        if t.security_id is None or t.quantity is None:
            return None
        return market.value(t.security_id, t.quantity, t.value_date, currency)
    inside = d.account.cash_model is CashModel.INSIDE
    if t.type not in (INSIDE_EXTERNAL if inside else TRADES):
        return None
    if t.property_item is PropertyItem.PURCHASE_COSTS:
        return None  # money put in that adds no value
    if t.property_item is PropertyItem.MORTGAGE_PAYMENT:  # worth what it took off the loan
        assert d.home is not None
        loan = d.home.mortgage
        lowered = ZERO if loan is None else loan.lowered.get((loan_of(t), t.value_date), ZERO)
        return market.convert(lowered, t.currency, t.value_date, currency)
    return market.convert(t.amount_ccy if inside else -t.amount_ccy, t.currency, t.value_date,
                          currency)  # fmt: skip


def _came_in(d: AccountData, t: Transaction, market: Market, currency: str) -> bool:
    """Whether a row brought something of a value in: the account then counted at it, also while
    what else it held had no price."""
    try:
        return (_moved(d, t, market, currency) or ZERO) > 0
    except MarketError:
        return False


def _rows_after(d: AccountData, last: date, end: date) -> dict[date, list[Transaction]]:
    """The rows after its last known day, up to `end`, by day; not what tik estimated itself."""
    rows: dict[date, list[Transaction]] = defaultdict(list)
    for t in d.transactions:
        if last < t.value_date <= end and not is_estimate(t):
            rows[t.value_date].append(t)
    return rows


def _emptied(
    d: AccountData, last: date, rows: dict[date, list[Transaction]]
) -> Iterator[tuple[date, bool]]:
    """Each day of these rows, in order, with whether everything the account held on its last
    known day or since has left by the end of it."""
    position = d.position(last)
    quantities, cash = dict(position.quantities), dict(position.cash)

    def empty() -> bool:
        return not any(quantities.values()) and all(abs(a) < EMPTY for a in cash.values())

    held = not empty()
    for day in sorted(rows):
        for t in rows[day]:
            _apply(t, quantities, cash, d.account.cash_model)
        yield day, held and empty()
        held = held or not empty()


def ended_on(session: Session, d: AccountData, end: date) -> date | None:
    """The day of the last row of an account that everything left after its last known day; None
    while it still holds something at `end`, or when a report from the day it was emptied on says
    that it does (rows are missing, so it didn't end)."""
    last = d.last_day(end)
    days = list(_emptied(d, last, _rows_after(d, last, end)))
    if not days or not days[-1][1]:
        return None
    emptied_on = next(day for n, (day, _) in enumerate(days) if all(e for _, e in days[n:]))
    return None if reported_since(session, d.account, emptied_on) else days[-1][0]


def since(d: AccountData, market: Market, end: date, currency: str) -> Since:
    """The account's value on its last day by `end`, and the money known to have moved in or out
    from then to `end`, each at its own day's rate: deposits, withdrawals and insurance where the
    cash is inside the account, purchases and sales where it isn't, and securities transferred, at
    their market value. Fees, taxes, dividends and what tik estimated itself don't count: the
    value is held flat otherwise. Each account applies its own side, so a transfer between two
    accounts nets out whether it was confirmed or not."""
    last = d.last_day(end)
    base = sum((h.value for h in holdings_at(d, market, last, currency)), ZERO)
    rows = _rows_after(d, last, end)
    if not rows:
        return Since(last, base, (), False, ())
    amounts: list[tuple[date, int | str, Decimal]] = []
    unpriced: dict[int | str, Note] = {}
    for day in sorted(rows):
        for t in rows[day]:
            transfer = t.type in TRANSFERS and t.security_id is not None
            key: int | str = t.security_id if transfer and t.security_id else t.currency
            try:
                amount = _moved(d, t, market, currency)
            except MarketError as e:
                unpriced.setdefault(key, note_of(e, d.account.display_name))
                continue
            if amount is not None:
                amounts.append((day, key, amount))
    # One move of a security (or currency) can't be valued: none of its moves count, or one out
    # would take off what was never added.
    by_day: dict[date, Decimal] = defaultdict(Decimal)
    for day, key, amount in amounts:
        if key not in unpriced:
            by_day[day] += amount
    steps: list[tuple[date, Decimal]] = []
    value, emptied = base, False
    for day, emptied in _emptied(d, last, rows):
        step = by_day.get(day, ZERO)
        if emptied or (value >= 0 and value + step < 0):
            step = -value  # it left for more (or, emptied, for less) than it was last worth
        if step:
            steps.append((day, step))
            value += step
    said = None if d.reason is None else _about(d.reason)
    return Since(last, base, tuple(steps), emptied,
                 tuple(n for n in unpriced.values() if _about(n) != said))  # fmt: skip


def _about(note: Note) -> tuple[object, ...]:
    """What a missing price or rate is about, whoever says it."""
    return note.code, note.params.get("security_id"), note.params.get("currency")


def without_history(d: AccountData) -> Note:
    """Why an account that counts in the value has no returns: only its last value is known."""
    if d.reason is not None:
        return _named(d.reason, d.account)
    return late_history(d) or incomplete(d.account)


def has_begun(d: AccountData, end: date) -> bool:
    """Whether the account counts by `end` (it may start only later)."""
    if d.history:
        return d.start <= end
    return d.known_to is None or d.known_to <= end


def scale_of(found: Since, held: list[Holding], end: date) -> Decimal:
    """What to multiply the holdings of an account's last valued day by, for the money moved since.
    1 with a loan (or a short position; not a rounding leftover) or nothing to scale: the money is
    then cash, since scaling a loan with the rest would show holdings the account never had."""
    now = found.value(end)
    if found.emptied:
        return ZERO
    if now == found.base or found.base <= 0 or any(h.value <= -EMPTY for h in held):
        return Decimal(1)
    return now / found.base


def holdings_by(d: AccountData, market: Market, end: date, currency: str) -> list[Holding]:
    """What the account is counted as holding at `end`: its holdings that day, or those of its last
    valued day with the money moved since (`scale_of`): scaled to the value it counts at (then
    without units and price), or with the money in its cash, the largest loan first. They add up
    to `since(...).value(end)` exactly."""
    found = since(d, market, end, currency)
    held = holdings_at(d, market, found.day, currency)
    now = found.value(end)
    scale = scale_of(found, held, end)
    if scale == 0:
        return []
    if now == found.base:
        return held
    if scale == 1:
        cash = [h for h in held if h.security_id is None]
        if not cash:
            return [*held, Holding(d.account.id, None, d.account.base_currency, now - found.base)]
        loan = min(cash, key=lambda h: h.value)
        return [replace(h, value=h.value + now - found.base) if h is loan else h for h in held]
    out: list[Holding] = []
    left = now
    for n, h in enumerate(held):
        value = left if n == len(held) - 1 else h.value * now / found.base
        left -= value
        out.append(replace(h, value=value, quantity=None, price=None))
    return out


# ---- What to say about it


def outdated(d: AccountData, market: Market, end: date, currency: str) -> Outdated | None:
    """What the page must say about the account's value on `end`; None when it is as current as
    its reports (an account that has left everything behind isn't worth saying either)."""
    if d.reason is None or not has_begun(d, end):
        return None
    last = d.last_day(end)
    cut = d.known_to is not None and (d.known_to < end or not d.history)
    without_report = not cut and any(day <= end for day in d.ignored)
    if not cut and not without_report:
        return None
    found = since(d, market, end, currency)
    if found.emptied:
        return None
    return Outdated(d.account.id, last, found.value(end), d.reason, without_report)


def values_rest_on(
    settled: Iterable[AccountData], market: Market, end: date, currency: str
) -> set[ApproximateKey]:
    """The approximate prices and rates that these accounts' values at `end` are made of: those of
    the last day each is valued on, and of the later moves. That day can be before `end` also for
    an account that isn't outdated (a pension counts at its latest report's value)."""
    keys: set[ApproximateKey] = set()
    for d in settled:
        if not has_begun(d, end):
            continue
        with market.recorded_apart() as rests_on:
            found = since(d, market, end, currency)
        if not found.emptied:
            keys |= rests_on
    return keys


def late_history(d: AccountData) -> Note | None:
    """That the account's returns and chart don't go back to its start, because something it held
    before (named where it is known) had no price."""
    if d.known_from is None:
        return None
    return history_from(d.account.display_name, d.known_from, d.cut_by, d.cut_rate_from)


def history_notes(d: AccountData) -> list[Note]:
    """Why the account's history doesn't go back as far as its data. It starts on one day: where
    something cuts it later than its statements' missing rate does, the rate is said without one."""
    if not d.history:
        return []
    late, early = late_history(d), d.early_note
    if late is not None and early is not None and (currency := early.params.get("currency")):
        if late.params.get("currency") == currency:
            return [late]  # the same rate, missing for longer
        if early.code in RATE_CUTS:
            early = no_rate_before(d.account.display_name, str(currency), d.early_rate_from)
    return [n for n in (late, early) if n is not None]


def estimated_history(d: AccountData, end: date) -> Note | None:
    """That the account's figures up to `end` include days estimated from its statements."""
    exact = d.exact_from(date.min, end)
    if exact is None:
        return None
    return Note(
        "estimated_history",
        f"includes history estimated from its monthly statements ({d.start:%d/%m/%Y} to "
        f"{exact - DAY:%d/%m/%Y}): dividends and interest of that time are missing, so the returns "
        "are a little too low",
        start=d.start,
        exact_from=exact,
    )
