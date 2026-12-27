"""Per-account data health: coverage, start date T, opening position, completeness.

Status is OK, warning or fail. XIRR is shown only for OK accounts (or with a prominent label).
See docs/plan/07-anchoring-and-start-date.md, "Anchoring and start date".
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import cached_property
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.property_value import load_home
from tik.db.enums import (
    AccountKind,
    CashModel,
    CashSource,
    ClaimField,
    ImportStatus,
    Institution,
    PriceUnit,
    ReportCadence,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    CashSnapshot,
    HoldingsSnapshot,
    Import,
    Security,
    SecuritySplit,
    Transaction,
    reported_accounts,
)
from tik.importers.kraken import CASH_ASSETS, FEE_ASSET, LOCAL_TZ, _asset, _timestamp
from tik.importers.manual import CORRECTION_VERSION
from tik.ingest.claims import checked_note, open_claims
from tik.marketdata.report_tickers import default_tickers
from tik.marketdata.splits import Bonus, bonus_events, unexplained
from tik.notes import Note, Param
from tik.reconcile.cadence import detected_cadence
from tik.reconcile.chains import Step, check_chain
from tik.reconcile.coverage import Coverage, Window, coverage
from tik.reconcile.quiet import windows as quiet_windows
from tik.reconcile.rollback import (
    Movement,
    Opening,
    quantity_gaps,
    roll_back,
    roll_forward,
)
from tik.reconcile.track_estimate import TrackEstimate, track_estimate
from tik.reconcile.transfers import DERIVED_ARRIVAL
from tik.reconcile.unreported import EMPTY, OWNER, DerivedGap, derived_gaps

Level = Literal["warning", "fail"]
# What coverage() says about a chosen start date, by its text.
COVERAGE_NOTES = {
    "no transactions imported": "no_transactions",
    "the chosen start date is before the covered period; using its start": "start_before_covered",
    "the chosen start date is after the covered period; using its start": "start_after_covered",
}
SPARK_BALANCE = "יתרה שקלית"


@dataclass(frozen=True)
class Message:
    """One note on an account: its English text (the CLI, and the UI's fallback) and the code
    and parameters the UI translates it from (see tik/notes.py)."""

    level: Level
    text: str
    code: str
    params: dict[str, Param] = field(default_factory=dict)


@dataclass
class AccountHealth:
    account: Account
    coverage: Coverage
    anchor: date | None = None
    opening: Opening | None = None
    messages: list[Message] = field(default_factory=list)
    # The last day the account's value is known (a pension: its latest report's end), when its
    # value isn't known up to any day asked for. Analytics end the account there.
    valued_to: date | None = None
    # The months after a pension's latest report estimated from its linked track
    # (reconcile/track_estimate.py): valued_to is then the last of them. Never a coverage window.
    estimate: TrackEstimate | None = None
    # The day the data ends, when it ends with nothing in it (reconcile/closed.py); None when it
    # doesn't, or that can't be established.
    empty_on: date | None = None
    # The earliest day a row or a pension report breaks the checks, when the failure has one: the
    # data before it may still pass them (reconcile/last_state.py).
    broken_on: date | None = None
    # The expected report its source gives (`reconcile/cadence.py`); None on a health made without
    # looking at its reports: the institution's.
    detected: ReportCadence | None = None
    # Every transaction of the account (loaded once for the checks, reused by `empty_on`).
    transactions: list[Transaction] = field(default_factory=list)
    # Everything the checks read of the account, for checking an earlier state of the same data.
    rows: AccountRows | None = field(default=None, repr=False, compare=False)

    @property
    def cadence(self) -> ReportCadence:
        account = self.account
        return account.report_cadence or self.detected or account.institution.default_cadence

    @property
    def status(self) -> Literal["ok", "warning", "fail"]:
        if any(m.level == "fail" for m in self.messages):
            return "fail"
        return "warning" if self.messages else "ok"

    def fail(self, code: str, text: str, *, breaks: date | None = None, **params: object) -> None:
        """`breaks`: the day the failure begins (`broken_on`), when it has one."""
        note = Note(code, text, **params)
        self.messages.append(Message("fail", text, code, note.params))
        if breaks is not None:
            self.broken_on = min(breaks, self.broken_on or breaks)

    def warn(self, code: str, text: str, **params: object) -> None:
        note = Note(code, text, **params)
        self.messages.append(Message("warning", text, code, note.params))


def _adjustment_notes(health: AccountHealth, gap: DerivedGap) -> None:
    """How the fund's restated opening after `gap` was told from the rows typed inside it: the
    amounts alone can't always settle it, so the user can correct the rows."""
    if gap.typed is not None:
        day, amount = gap.typed
        way = "in" if amount > 0 else "out"
        health.warn(
            "adjustment_typed",
            f"the ₪{abs(amount):,.2f} {way} typed by hand on {day:%d/%m/%Y} is exactly what "
            "the fund then restated its balance by, so it is taken for that and not booked again; "
            "if it was another movement, type it as two rows",
            date=day,
            amount=abs(amount),
            direction=way,
        )
    elif gap.adjustment and gap.basis == OWNER:
        way = "in" if gap.adjustment > 0 else "out"
        health.warn(
            "adjustment_beside_typed",
            f"the fund restated its balance after {gap.end:%d/%m/%Y}: ₪{abs(gap.adjustment):,.2f} "
            f"{way}, booked beside the rows typed by hand from {gap.start:%d/%m/%Y}; if some of "
            "them are that restatement, replace them with one row of exactly that, or it counts "
            "twice",
            start=gap.start,
            end=gap.end,
            amount=abs(gap.adjustment),
            direction=way,
        )


ROUNDING = Decimal("0.01")  # reported amounts are rounded to the cent


def _up_to(windows: list[Window], until: date | None) -> list[Window]:
    """The windows clipped to `until` (None: as they are)."""
    if until is None:
        return windows
    return [Window(w.start, min(w.end, until)) for w in windows if w.start <= until]


def _file_windows(session: Session, account_id: int) -> list[Window]:
    imports = session.scalars(
        select(Import).where(
            Import.account_id == account_id,
            Import.report_kind == ReportKind.TRANSACTIONS,
            Import.status == ImportStatus.COMMITTED,
        )
    )
    return [
        Window(i.period_from, i.period_to)
        for i in imports
        if i.period_from
        and i.period_to
        # It adds rows only. So does a batch of added rows, which has a period only for the days
        # it says it is the whole record of.
        and i.parser_version != CORRECTION_VERSION
    ]


def _movements(transactions: list[Transaction]) -> list[Movement]:
    return [
        Movement(t.value_date, t.security_id, t.quantity, t.currency, t.amount_ccy)
        for t in transactions
    ]


class AccountRows:
    """What the checks read of an account, each kind of row read once, when first asked for.
    `last_state.last_checked` checks an account once per report it leaves out: over the same rows,
    that costs no more queries. It also keeps the securities in memory, which the session alone
    doesn't: naming one in a message would otherwise read it again. For one computation only: a
    change to the account's data isn't seen."""

    def __init__(self, session: Session, account: Account) -> None:
        self.session = session
        self.account = account
        self._crypto: dict[str, int | None] = {}

    @cached_property
    def transactions(self) -> list[Transaction]:
        return list(
            self.session.scalars(
                select(Transaction)
                .where(Transaction.account_id == self.account.id)
                .order_by(Transaction.value_date, Transaction.ts_utc, Transaction.id)
            )
        )

    @cached_property
    def holdings(self) -> dict[date, list[HoldingsSnapshot]]:
        """The lines of its holdings reports, by their day."""
        out: dict[date, list[HoldingsSnapshot]] = defaultdict(list)
        for h in self.session.scalars(
            select(HoldingsSnapshot).where(HoldingsSnapshot.account_id == self.account.id)
        ):
            out[h.as_of].append(h)
        return dict(out)

    @cached_property
    def snapshots(self) -> dict[date, dict[int, Decimal]]:
        """The units each holdings report lists."""
        out: dict[date, dict[int, Decimal]] = {}
        for day, lines in self.holdings.items():
            held = out.setdefault(day, {})
            for h in lines:
                held[h.security_id] = held.get(h.security_id, Decimal(0)) + h.quantity
        return out

    @cached_property
    def reported_cash(self) -> dict[date, dict[str, Decimal]]:
        out: dict[date, dict[str, Decimal]] = defaultdict(dict)
        for c in self.session.scalars(
            select(CashSnapshot).where(
                CashSnapshot.account_id == self.account.id,
                CashSnapshot.source == CashSource.REPORTED,
            )
        ):
            out[c.as_of][c.currency] = c.amount
        return dict(out)

    @cached_property
    def quiet(self) -> list[Window]:
        return quiet_windows(self.session, self.account.id)

    @cached_property
    def gaps(self) -> list[DerivedGap]:
        return derived_gaps(self.session, self.account.id)

    @cached_property
    def windows(self) -> list[Window]:
        # An estimated unreported period joins the reports around it into one covered stretch.
        gaps = [Window(g.start, g.end) for g in self.gaps]
        return _file_windows(self.session, self.account.id) + gaps + self.quiet

    @cached_property
    def statements(self) -> list[tuple[date, date, dict[str, Any]]]:
        return statements(self.session, self.account.id)

    @cached_property
    def estimate(self) -> TrackEstimate | None:
        return track_estimate(self.session, self.account.id)

    @cached_property
    def cadence(self) -> ReportCadence:
        return detected_cadence(self.session, self.account)

    @cached_property
    def securities(self) -> dict[int, Security]:
        """Every security in its transactions and holdings reports, by id."""
        ids = {t.security_id for t in self.transactions if t.security_id is not None}
        ids |= {h.security_id for lines in self.holdings.values() for h in lines}
        if not ids:
            return {}
        found = self.session.scalars(
            select(Security).where(Security.id.in_(ids)).order_by(Security.id)
        )
        return {s.id: s for s in found}

    @cached_property
    def tickers(self) -> dict[int, str | None]:
        """The ticker each of its securities is priced by."""
        return default_tickers(self.session, self.securities.values())

    @cached_property
    def splits(self) -> dict[int, list[tuple[date, Decimal]]]:
        """The recorded splits of its securities."""
        out: dict[int, list[tuple[date, Decimal]]] = defaultdict(list)
        for sp in self.session.scalars(
            select(SecuritySplit).where(SecuritySplit.security_id.in_(self.securities))
        ):
            out[sp.security_id].append((sp.date, sp.ratio))
        return dict(out)

    @cached_property
    def checked_currencies(self) -> list[Note]:
        """Only what makes a value uncertain: an ISIN or a symbol that is checked shows in the
        security's details, and an unknown currency has its own warning."""
        out = []
        for claim in open_claims(self.session, self.account.portfolio_id, self.account.id):
            security = self.session.get_one(Security, claim.security_id)
            if claim.field is ClaimField.CURRENCY and security.currency is not None:
                out.append(checked_note(security.name, security.id, claim.field, claim.value))
        return out

    def crypto_security(self, asset: str) -> int | None:
        if asset not in self._crypto:
            self._crypto[asset] = _crypto_security(self.session, asset)
        return self._crypto[asset]

    def label(self, security_id: int) -> str:
        s = self.securities.get(security_id)
        return f"{s.tase_number or s.symbol} {s.name}" if s else str(security_id)

    def params(self, security_id: int) -> dict[str, Any]:
        s = self.securities.get(security_id)
        return {"security_id": security_id, "security_name": s.name if s else str(security_id)}


def account_bonuses(
    session: Session, account: Account, health: AccountHealth | None = None
) -> dict[int, list[Bonus]]:
    """Zero-cost purchases that multiplied the account's holding of a security priced from
    Yahoo, per security: evidence of a stock split. The holding before the rows is the opening
    position (from a holdings report, or an account that opened empty); when it isn't known
    nothing is inferred, rather than a wrong ratio."""
    health = health or account_health(session, account)
    opening = health.opening
    known = health.anchor is not None or (
        account.opened_at is not None and health.coverage.start == account.opened_at
    )
    if opening is None or not known:
        return {}
    data = health.rows or AccountRows(session, account)
    by_security: dict[int, list[Transaction]] = defaultdict(list)
    for t in health.transactions:
        if t.security_id is not None and t.value_date >= opening.start:
            by_security[t.security_id].append(t)
    out: dict[int, list[Bonus]] = {}
    for security_id, rows in sorted(by_security.items()):
        found = bonus_events(
            ((t.value_date, t.type, t.quantity, t.amount_ccy) for t in rows),
            opening.quantities.get(security_id, Decimal(0)),
        )
        if not found or data.securities[security_id].price_unit is PriceUnit.CRYPTO:
            continue
        if data.tickers[security_id] in (None, "FUNDER"):
            continue  # not priced from Yahoo: its prices are as traded
        out[security_id] = found
    return out


def _split_warnings(rows: AccountRows, health: AccountHealth) -> None:
    """Yahoo's closes are split-adjusted, so a stock split it doesn't list would value the units
    before it far too low. The refresh fetches the splits Yahoo lists; this names the rest."""
    for security_id, found in sorted(account_bonuses(rows.session, health.account, health).items()):
        security = rows.securities[security_id]
        known = rows.splits.get(security_id, [])
        key = security.tase_number or security.isin or security.symbol
        for bonus in unexplained(found, known):
            health.warn(
                "split_unlisted",
                f"{rows.label(security_id)}: on {bonus.day:%d/%m/%Y} the units multiplied "
                f"by {bonus.ratio} at no cost, which looks like a stock split. Yahoo doesn't "
                f"list this split: record it with `tik split {key} {bonus.day:%d/%m/%Y} "
                f"{bonus.ratio}`, or set a ticker that has it; prices before it may be wrong",
                **rows.params(security_id),
                date=bonus.day,
                ratio=bonus.ratio,
            )


def account_health(
    session: Session,
    account: Account,
    until: date | None = None,
    without: frozenset[date] = frozenset(),
    rows: AccountRows | None = None,
) -> AccountHealth:
    """The account's checks. `until` and `without` ask about an earlier state of its data
    (`last_state.last_checked`): only what is dated up to that day (rows, holdings reports, a
    pension's reports by their end, covered days), and without the holdings reports of the given
    days. `rows`: the account's data when it was read already (`AccountHealth.rows`)."""
    from tik.reconcile.closed import empty_on  # closed imports this module

    if account.account_kind is AccountKind.PROPERTY:
        return _property_health(session, account)
    rows = rows or AccountRows(session, account)
    health = _account_health(rows, until, without)
    _currency_warnings(rows, health)
    for note in rows.checked_currencies:
        health.warn(note.code, str(note), **note.params)
    health.empty_on = empty_on(session, health)
    health.detected = rows.cadence
    return health


def _property_health(session: Session, account: Account) -> AccountHealth:
    """A property has no report to check: it is known from its first value on, which the analytics
    count as money put in that day (`property_value.bought_in`)."""
    home = load_home(session, account)
    start = None if home is None else home.start
    health = AccountHealth(account, Coverage([], None, start))
    if start is not None:
        health.opening = Opening(start, {}, {})
    return health


def _currency_warnings(rows: AccountRows, health: AccountHealth) -> None:
    """A security the account holds or traded, whose currency no report stated: it can't be
    valued until the user says it (or its transactions are imported)."""
    segment = health.coverage.segment
    # A statement from before the transactions counts at its own values (old#285).
    since = segment.start if health.account.cash_model is CashModel.OUTSIDE and segment else None
    ids = {t.security_id for t in rows.transactions}
    for day, held in rows.snapshots.items():
        if since is None or day >= since or day == health.anchor:
            ids |= held.keys()
    for security in rows.securities.values():
        if (
            security.id in ids
            and security.currency is None
            and security.kind is not SecurityKind.CASH
        ):
            health.warn(
                "currency_unknown",
                f"{rows.label(security.id)}: its currency isn't known",
                **rows.params(security.id),
            )


def _account_health(
    rows: AccountRows, until: date | None, without: frozenset[date]
) -> AccountHealth:
    account = rows.account
    transactions = [t for t in rows.transactions if until is None or t.value_date <= until]
    snapshots = {
        day: held
        for day, held in rows.snapshots.items()
        if day not in without and (until is None or day <= until)
    }
    anchor = max(snapshots) if snapshots else None
    cov = coverage(
        _up_to(rows.windows, until),
        anchor,
        account.manual_start_date,
        account.opened_at,
    )
    health = AccountHealth(account, cov, anchor, transactions=transactions, rows=rows)
    for note in cov.notes:
        code = COVERAGE_NOTES.get(note)
        if code is None:  # pragma: no cover - every coverage note has a code
            raise ValueError(f"coverage note without a code: {note}")
        health.warn(code, note)
    later = {s.start for s in cov.segments if cov.segment and s.start > cov.segment.end}
    for missing in cov.missing:
        follows = missing.end + timedelta(days=1)
        health.fail(
            "transactions_missing",
            f"transactions missing from {missing.start:%d/%m/%Y} to {missing.end:%d/%m/%Y}",
            breaks=follows if follows in later else None,
            start=missing.start,
            end=missing.end,
        )
    if cov.start is None or cov.segment is None:
        health.fail("no_transactions", "no transactions imported")
        return health
    start, covered_from = cov.start, cov.segment.start
    opened = account.opened_at
    if opened is not None and cov.start == opened:
        early = [t for t in transactions if covered_from <= t.value_date < opened]
        if early:  # the history starts on the opening day: these would count nowhere
            first = min(t.value_date for t in early)
            health.fail(
                "transactions_before_opened",
                f"{len(early)} transaction(s) dated before the account opened "
                f"({opened:%d/%m/%Y}), from {first:%d/%m/%Y}",
                count=len(early),
                opened=opened,
                first=first,
            )
    covered = [t for t in transactions if t.value_date >= covered_from]
    for quiet in _up_to(rows.quiet, until):
        inside = [t for t in transactions if quiet.start <= t.value_date <= quiet.end]
        if inside:
            health.warn(
                "transactions_in_quiet",
                f"{len(inside)} transaction(s) between {quiet.start:%d/%m/%Y} and "
                f"{quiet.end:%d/%m/%Y}, which were confirmed as quiet",
                count=len(inside),
                start=quiet.start,
                end=quiet.end,
            )

    if account.institution is Institution.KRAKEN:
        _kraken(rows, health, covered, start)
        return health
    if account.institution.is_pension:
        left_out = [s for s in cov.segments if s.end < covered_from]
        if left_out:  # a gap too long to estimate: the reports before it don't count
            health.warn(
                "reports_left_out_of_coverage",
                f"the reports from {left_out[0].start:%d/%m/%Y} to {left_out[-1].end:%d/%m/%Y} "
                f"are left out: no report covers the time before {covered_from:%d/%m/%Y}",
                start=left_out[0].start,
                end=left_out[-1].end,
                gap_start=left_out[-1].end + timedelta(days=1),
                gap_end=covered_from - timedelta(days=1),
            )
        _statements(rows, health, covered, covered_from, start, until)
        return health

    moves = _movements(covered)
    chain_cash: dict[str, Decimal] | None = None  # cash at T straight from a running balance
    cash_at_anchor: dict[str, Decimal] | None = None  # cash at the anchor, rolled to T
    if account.cash_model is CashModel.INSIDE:
        if account.institution is Institution.SPARK:
            chain_cash = _spark_cash_at(health, covered, start)
        if chain_cash is None and anchor is not None:
            cash_at_anchor = reported_or_assumed_cash(rows.session, health, anchor)
    if anchor is None:
        health.warn(
            "no_holdings_positions", "no holdings report: opening positions assumed to be zero"
        )
        if account.cash_model is CashModel.INSIDE and chain_cash is None:
            health.warn("no_holdings_cash", "no holdings report: opening cash unknown, assumed 0")
        opening = Opening(start, {}, chain_cash or {}, [])
    elif cov.missing:
        return health  # can't roll across missing transactions
    else:
        opening = roll_back(start, anchor, snapshots[anchor], moves, cash_at_anchor)
        if chain_cash is not None:
            opening.cash = chain_cash
    for sec, quantity in sorted(opening.quantities.items()):
        if quantity < 0:
            health.fail(
                "negative_opening_quantity",
                f"{rows.label(sec)}: negative opening quantity (missing transactions or a "
                "parser bug)",
                **rows.params(sec),
            )
    for ccy, amount in sorted(opening.cash.items()):
        if amount < -ROUNDING:  # a cent short is the reports' own rounding
            health.fail(
                "negative_opening_cash",
                f"negative opening {ccy} cash: transactions or a cash balance are missing",
                currency=ccy,
            )
    health.opening = opening
    _split_warnings(rows, health)

    # Completeness: every holdings snapshot from T on must be reproduced.
    for as_of, held in sorted(snapshots.items()):
        if as_of < start:
            continue
        gaps = quantity_gaps(held, roll_forward(opening, moves, as_of))
        for sec, gap in sorted(gaps.items()):
            health.fail(
                "holdings_differ",
                f"{rows.label(sec)}: the holdings report of {as_of:%d/%m/%Y} differs from "
                f"the transactions by {gap} units",
                **rows.params(sec),
                date=as_of,
                units=abs(gap),
                direction="more" if gap > 0 else "less",
            )
    return health


ROUNDED = Decimal(1)  # a report rounded to the shekel, against exact rows


def statements(session: Session, account_id: int) -> list[tuple[date, date, dict[str, Any]]]:
    """What the account's committed reports state: each period's first and last day and its
    statement (the balances before and after it), by its first day. A report whose period lies
    inside a later-imported one's was replaced by it and isn't here."""
    imports = list(
        session.scalars(
            select(Import)
            .where(
                Import.account_id == account_id,
                Import.report_kind == ReportKind.TRANSACTIONS,
                Import.status == ImportStatus.COMMITTED,
            )
            .order_by(Import.imported_at, Import.id)
        )
    )
    stated: list[tuple[date, date, dict[str, Any]]] = []
    for i, imp in enumerate(imports):
        statement = (imp.summary_json or {}).get("statement")
        if not statement or imp.period_from is None or imp.period_to is None:
            continue
        replaced = any(
            later.period_from is not None
            and later.period_to is not None
            and later.period_from <= imp.period_from
            and imp.period_to <= later.period_to
            for later in imports[i + 1 :]
        )
        if not replaced:
            stated.append((imp.period_from, imp.period_to, statement))
    return sorted(stated, key=lambda s: s[0])


def _statements(
    rows: AccountRows,
    health: AccountHealth,
    transactions: list[Transaction],
    covered_from: date,
    start: date,
    until: date | None,
) -> None:
    """A pension fund states its balance before and after each report's period, and holds no
    units. The report the covered segment starts with gives the cash at its start; rolled forward
    over the rows, the cash must then reach every report's closing balance (within a shekel for
    a rounded one). A report whose period lies inside a later-imported one's was replaced by it
    (the current-balance page by the yearly report) and isn't checked."""
    stated = [
        s for s in rows.statements if s[1] >= covered_from and (until is None or s[1] <= until)
    ]
    first = next((s for s in stated if s[0] == covered_from), None)
    if first is None:
        health.warn(
            "no_statement_at_start",
            "no report states the balance where the transactions begin: assumed 0",
        )
        at_cover = Decimal(0)
    else:
        at_cover = Decimal(first[2]["opening"])
    cash = at_cover + sum((t.amount_ccy for t in transactions if t.value_date < start), Decimal(0))
    health.opening = Opening(start, {}, {"ILS": cash} if cash else {}, [])
    if cash < -ROUNDING:
        health.fail(
            "negative_opening_cash",
            "negative opening ILS cash: transactions or a balance are missing",
            currency="ILS",
        )
    health.valued_to = max((end for _, end, _ in stated), default=None)
    estimate = rows.estimate
    if estimate is not None and estimate.after == health.valued_to:
        health.estimate = estimate
        health.valued_to = estimate.to
    for hole in rows.gaps:
        if hole.start >= covered_from:
            if hole.basis == EMPTY:
                health.warn(
                    "account_empty_between",
                    f"the fund was empty from {hole.start:%d/%m/%Y} to {hole.end:%d/%m/%Y}: "
                    "no report covers it, and none is needed",
                    start=hole.start,
                    end=hole.end,
                )
                _adjustment_notes(health, hole)
                continue
            owner = hole.basis == OWNER
            health.warn(
                "unreported_period_gain_estimated" if owner else "unreported_period_estimated",
                f"no report covers {hole.start:%d/%m/%Y} to {hole.end:%d/%m/%Y}: "
                + (
                    "the deposits are yours and only the gain is estimated"
                    if owner
                    else "its deposits and gain are estimated"
                ),
                start=hole.start,
                end=hole.end,
            )
            _adjustment_notes(health, hole)
    below_zero = False  # one warning per account is enough
    for begin, end, statement in stated:
        tolerance = ROUNDED if statement.get("rounded") else ROUNDING
        before = at_cover + sum(
            (t.amount_ccy for t in transactions if t.value_date < begin), Decimal(0)
        )
        jump = Decimal(statement["opening"]) - before
        if abs(jump) > tolerance:
            # The report starts from another balance than the previous one ended with: a report
            # is missing in between (a restated opening right after a report is booked on
            # import; see ingest/staging.py, `_restate`). Its own rows then can't reach its
            # closing either, so that isn't reported twice.
            health.fail(
                "report_starts_away",
                f"the report from {begin:%d/%m/%Y} starts ₪{jump} away from the balance the "
                "previous report ended with (is a report missing in between?)",
                breaks=begin,
                date=begin,
                amount=abs(jump),
                direction="above" if jump > 0 else "below",
            )
            continue
        if not below_zero:
            below_zero = _below_zero(health, transactions, before, begin, end, tolerance)
        rolled = before + sum(
            (t.amount_ccy for t in transactions if begin <= t.value_date <= end), Decimal(0)
        )
        gap = rolled - Decimal(statement["closing"])
        if abs(gap) > tolerance:
            health.fail(
                "rows_miss_balance",
                f"the rows miss the balance the report states for {end:%d/%m/%Y} by ₪{gap}: "
                "transactions are missing or misread",
                breaks=begin,
                date=end,
                amount=abs(gap),
                direction="more" if gap > 0 else "less",
            )


def _below_zero(
    health: AccountHealth,
    transactions: list[Transaction],
    before: Decimal,
    begin: date,
    end: date,
    tolerance: Decimal,
) -> bool:
    """Warn when the fund's running balance goes below zero inside a report's period: a transfer
    out dated before the deposits that funded it, say. The period's gains are dated at its end
    but credited through it, so they count as available from its start (like the rounding)."""
    rows = [t for t in transactions if begin <= t.value_date <= end]
    gains = sum(
        (t.amount_ccy for t in rows if t.type is TransactionType.FUND_RETURN and t.amount_ccy > 0),
        Decimal(0),
    )
    running = before + gains
    for t in sorted(rows, key=lambda t: (t.value_date, -t.amount_ccy)):
        if t.type is TransactionType.FUND_RETURN and t.amount_ccy > 0:
            continue
        running += t.amount_ccy
        if running < -max(tolerance, Decimal("0.05")):  # a few agorot of the report's rounding
            health.warn(
                "balance_below_zero",
                f"the balance goes below zero on {t.value_date:%d/%m/%Y} (by ₪{-running:,.0f}): "
                "a withdrawal is dated before the deposits that funded it",
                date=t.value_date,
                amount=-running,
            )
            return True
    return False


def reported_or_assumed_cash(
    session: Session, health: AccountHealth, anchor: date | None
) -> dict[str, Decimal]:
    """Cash at the anchor date: reported, else the manual balance, else assumed 0."""
    account = health.account
    reported = (health.rows or AccountRows(session, account)).reported_cash
    if anchor is not None and anchor in reported:
        return reported[anchor]
    if account.manual_cash_balance is not None:
        health.warn(
            "manual_cash_balance", "cash at the holdings date is the manual balance from settings"
        )
        return {account.base_currency: account.manual_cash_balance}
    health.warn(
        "no_cash_reported",
        "no cash balance reported at the holdings date: assumed 0 (import a report with cash, "
        "or set it in settings)",
    )
    return {}


def _spark_cash_at(
    health: AccountHealth, transactions: list[Transaction], start: date
) -> dict[str, Decimal] | None:
    """Spark's running balance over the covered rows gives the ILS cash at the start of T: the
    balance before the first covered row plus every movement before T."""
    steps = []
    for t in transactions:
        if t.raw_action == DERIVED_ARRIVAL:
            continue  # units only, derived from another account: no balance to check
        raw = (t.raw_json or {}).get(SPARK_BALANCE)
        if t.currency != "ILS":
            health.warn(
                "row_not_shekels",
                "a row isn't in shekels; cash comes from the holdings date instead",
            )
            return None
        if raw is None:
            health.warn(
                "row_no_balance",
                "a row has no running balance; cash comes from the holdings date instead",
            )
            return None
        steps.append(Step(t.value_date, t.amount_ccy, Decimal(str(raw))))
    if not steps:
        return None
    result = check_chain(steps)
    if not result.ok or result.opening is None:
        day = f" on {result.broken_on:%d/%m/%Y}" if result.broken_on else ""
        health.fail(
            "cash_chain_breaks" if result.broken_on else "cash_chain_breaks_undated",
            f"the running cash balance breaks{day}: rows are missing or misread",
            breaks=result.broken_on,
            date=result.broken_on,
        )
        return None
    before = sum((s.delta for s in steps if s.day < start), Decimal(0))
    return {"ILS": result.opening + before}


def spark_balance(transactions: list[Transaction]) -> Decimal | None:
    """Spark's own running balance after the last of the given rows (in date order); None when
    none states one."""
    steps = [
        Step(t.value_date, t.amount_ccy, Decimal(str(raw)))
        for t in transactions
        if t.currency == "ILS" and (raw := (t.raw_json or {}).get(SPARK_BALANCE)) is not None
    ]
    if not steps:
        return None
    day = [s for s in steps if s.day == steps[-1].day]
    closing = check_chain(day).closing  # the day's rows may be listed in any order
    return day[-1].balance if closing is None else closing


def _kraken_legs(t: Transaction) -> list[tuple[str, dict[str, str]]]:
    raw = t.raw_json or {}
    if "receive.txid" in raw:
        return [
            (side, {k.split(".", 1)[1]: v for k, v in raw.items() if k.startswith(side + ".")})
            for side in ("spend", "receive")
        ]
    return [("row", {k: v for k, v in raw.items() if v is not None})]


def _ledger_step(leg: dict[str, str]) -> tuple[datetime, Step]:
    ts = _timestamp(leg["time"], leg.get("txid", ""))
    delta = Decimal(leg["amount"]) - Decimal(leg.get("fee") or 0)
    return ts, Step(ts.astimezone(LOCAL_TZ).date(), delta, Decimal(leg["balance"]))


def ledger_days(
    session: Session, transactions: list[Transaction]
) -> list[tuple[date, dict[int, Decimal], dict[str, Decimal]]]:
    """What Kraken's ledger itself says is held at the end of each day with a row, in order: each
    asset's last balance in each wallet, added up (coins by security, and cash). An asset under two
    names in one wallet counts once, by the later one. No chain is checked (`_kraken` does)."""
    rows: dict[date, list[Transaction]] = defaultdict(list)
    for t in transactions:
        rows[t.value_date].append(t)
    last: dict[tuple[str, str], tuple[datetime, Decimal]] = {}
    securities: dict[str, int | None] = {}
    out = []
    for day in sorted(rows):
        for t in rows[day]:
            for _, leg in _kraken_legs(t):
                if leg.get("asset") == FEE_ASSET or not leg.get("balance"):
                    continue
                asset = CASH_ASSETS.get(leg["asset"]) or _asset(leg["asset"])
                ts, step = _ledger_step(leg)
                key = (asset, leg.get("wallet", ""))
                if key not in last or ts >= last[key][0]:
                    last[key] = (ts, step.balance)
        coins: dict[int, Decimal] = defaultdict(Decimal)
        cash: dict[str, Decimal] = defaultdict(Decimal)
        for (asset, _), (_, balance) in last.items():
            if asset in CASH_ASSETS.values():
                cash[asset] += balance
                continue
            if asset not in securities:
                securities[asset] = _crypto_security(session, asset)
            if (security := securities[asset]) is not None:
                coins[security] += balance
        out.append((day, {s: q for s, q in coins.items() if q},
                    {c: a for c, a in cash.items() if a}))  # fmt: skip
    return out


def _kraken(
    rows: AccountRows, health: AccountHealth, transactions: list[Transaction], start: date
) -> None:
    """Kraken: ledger balances are per asset and wallet. Each chain gives the balance at the start
    of T (before the first covered row, plus movements before T); per asset the wallets add up
    to the opening coins and USD cash. The parsed quantities must then reach the chains' final
    balances. Kraken needs no holdings report, and doesn't consult one."""
    steps: dict[tuple[str, str], list[tuple[datetime, Step]]] = defaultdict(list)
    for t in transactions:
        for side, leg in _kraken_legs(t):
            if leg.get("asset") == FEE_ASSET:
                continue
            if not leg.get("balance"):
                health.fail(
                    "ledger_no_balance",
                    f"transaction {t.external_id or t.id} ({side}): no ledger balance",
                    breaks=t.value_date,
                    transaction=str(t.external_id or t.id),
                )
                continue
            steps[(leg["asset"], leg.get("wallet", ""))].append(_ledger_step(leg))
    # One asset under two raw names in one wallet (e.g. XXBT and XBT): adding both chains could
    # count a carried-over balance twice, so don't guess.
    names: dict[tuple[str, str], set[str]] = defaultdict(set)
    for raw_asset, wallet in steps:
        names[(CASH_ASSETS.get(raw_asset) or _asset(raw_asset), wallet)].add(raw_asset)
    for (asset, wallet), raw_names in sorted(names.items()):
        if len(raw_names) > 1:
            health.fail(
                "asset_several_names" if wallet else "asset_several_names_nowallet",
                f"{asset} ({wallet or 'no wallet'}) appears under several names "
                f"({', '.join(sorted(raw_names))}); can't tell whether the balance carried over",
                breaks=sorted(min(s.day for _, s in steps[n, wallet]) for n in raw_names)[1],
                asset=asset,
                wallet=wallet,
                names=", ".join(sorted(raw_names)),
            )
    opening = Opening(start, {}, {})
    closing: dict[str, Decimal] = defaultdict(Decimal)
    for (raw_asset, wallet), items in sorted(steps.items()):
        ordered = [step for _, step in sorted(items, key=lambda x: x[0])]
        chain = check_chain(ordered)
        if not chain.ok or chain.opening is None or chain.closing is None:
            health.fail(
                "ledger_chain_breaks" if wallet else "ledger_chain_breaks_nowallet",
                f"{raw_asset} ({wallet or 'no wallet'}): the ledger balance chain breaks; rows "
                "are missing or misread",
                breaks=chain.broken_on,
                asset=CASH_ASSETS.get(raw_asset) or _asset(raw_asset),
                wallet=wallet,
            )
            continue
        at_start = chain.opening + sum((s.delta for s in ordered if s.day < start), Decimal(0))
        asset = CASH_ASSETS.get(raw_asset) or _asset(raw_asset)
        closing[asset] += chain.closing
        if raw_asset in CASH_ASSETS or asset in CASH_ASSETS.values():
            opening.cash[asset] = opening.cash.get(asset, Decimal(0)) + at_start
            continue
        security = rows.crypto_security(asset)
        if security is not None and at_start:
            opening.quantities[security] = opening.quantities.get(security, Decimal(0)) + at_start
    for ccy, amount in sorted(opening.cash.items()):
        if amount < 0:
            health.fail(
                "negative_opening_cash_ledger",
                f"negative opening {ccy} cash: ledger rows are missing",
                currency=ccy,
            )
    health.opening = opening
    moves = _movements(transactions)
    last = max((t.value_date for t in transactions), default=start)
    rolled = roll_forward(opening, moves, last)
    for asset, final in sorted(closing.items()):
        if asset in CASH_ASSETS.values():
            continue
        security = rows.crypto_security(asset)
        if security is not None and rolled.get(security, Decimal(0)) != final:
            health.fail(
                "ledger_final_mismatch",
                f"{asset}: parsed movements don't reach the ledger's final balance",
                asset=asset,
            )


def _crypto_security(session: Session, asset: str) -> int | None:
    return session.scalar(
        select(Security.id).where(
            Security.tase_number.is_(None),
            Security.isin.is_(None),
            Security.price_unit == PriceUnit.CRYPTO,
            Security.symbol == asset,
        )
    )


def portfolio_health(session: Session, portfolio_id: int) -> list[AccountHealth]:
    accounts = session.scalars(reported_accounts(portfolio_id))
    return [account_health(session, a) for a in accounts]
