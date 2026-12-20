"""Suggest transfer pairs between a portfolio's accounts. See
docs/plan/07-anchoring-and-start-date.md, "Transfers between accounts".

A pair is a SECURITY_TRANSFER_OUT in one account and a SECURITY_TRANSFER_IN in another account
of the same portfolio, of the same security and quantity, at most 7 business days apart. Detection
only suggests pairs; the user confirms them, and a confirmed pair shares a transfer_ref (a
column importers never write, so re-imports keep it).

Each out row takes the nearest unpaired in row in turn. That greedy choice can miss an
assignment that pairs more rows; the user confirms every pair, so it only costs a suggestion.

Some brokers' exports leave out a transfer's arrival. Then the receiving account's roll back
puts the units there from its start.
`suggest_arrivals` finds such a case: an unpaired transfer out, after the receiving account's T,
whose units that account holds at T without any transaction bringing them in. Confirming it adds
the arrival, derived from the sender's official row (never typed in), already paired with it.

Cash moves the same way: a CASH_WITHDRAWAL in one account and a CASH_DEPOSIT in another of the
same portfolio's accounts, same currency, the deposit on or after the withdrawal and at most 7
business days later, amounts within 1% (`suggest_cash_pairs`). Only rows that are external flows
of their account count (cash deposits and withdrawals of an account whose cash lives inside it).
The portfolio's "no" is stored as the outcome `not_a_transfer` on the withdrawal, with the key of
the deposit it was given for (`transfer_outcome_in_key`: its account and fingerprint, which
survive a re-import and a rebuild): it covers that pair only, so a later deposit that fits is
suggested again. An answer with no deposit (given before this, or by `set_outcome` without one)
covers every deposit.

A transfer out that no account fits is asked about too ("what happened to them?"): the portfolio's
answer (sold, given, moved to an account not in tik) is stored on the out row as its
`transfer_outcome`. It only stops the question: the row stays a flow at market value. Every
answer (a pair, an arrival, an outcome) can be undone, which returns the suggestion.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from tik.db.enums import CashModel, ImportStatus, ReportKind, TransactionType, TransferOutcome
from tik.db.models import Account, Import, Transaction, reported_accounts
from tik.importers.phoenix import RESTATED
from tik.reconcile.unreported import is_estimate

if TYPE_CHECKING:
    from tik.reconcile.health import AccountHealth

MAX_BUSINESS_DAYS = 7
CASH_TOLERANCE = Decimal("0.01")  # cash amounts: equal within 1% of the larger


def business_days_between(a: date, b: date) -> int:
    """Weekdays strictly after the earlier date up to and including the later one (Mon-Fri,
    the Tel Aviv exchange's trading week since 2026)."""
    start, end = sorted((a, b))
    days = 0
    current = start
    while current < end:
        current += timedelta(days=1)
        if current.weekday() < 5:
            days += 1
    return days


@dataclass(frozen=True)
class PairSuggestion:
    out_id: int
    in_id: int
    security_id: int
    quantity: str
    business_days: int


class DepositError(ValueError):
    """The deposit an answer is tied to isn't valid; `code` is the API's error code."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code


def row_key(t: Transaction) -> str:
    """A row's identity that survives a re-import and a rebuild: its account and fingerprint."""
    return f"{t.account_id}:{t.fingerprint}"


def clear_outcome(out: Transaction) -> None:
    out.transfer_outcome = out.transfer_outcome_at = out.transfer_outcome_in_key = None


def suggest_pairs(session: Session, portfolio_id: int) -> list[PairSuggestion]:
    accounts = select(Account.id).where(Account.portfolio_id == portfolio_id)
    rows = session.scalars(
        select(Transaction).where(
            Transaction.account_id.in_(accounts),
            Transaction.type.in_(
                [TransactionType.SECURITY_TRANSFER_OUT, TransactionType.SECURITY_TRANSFER_IN]
            ),
            Transaction.security_id.is_not(None),
            Transaction.quantity.is_not(None),
        )
    ).all()
    unpaired = [r for r in rows if r.transfer_ref is None]
    outs = [r for r in unpaired if r.type is TransactionType.SECURITY_TRANSFER_OUT]
    ins = [r for r in unpaired if r.type is TransactionType.SECURITY_TRANSFER_IN]
    taken: set[int] = set()
    suggestions: list[PairSuggestion] = []
    for out in sorted(outs, key=lambda r: (r.value_date, r.id)):
        assert out.quantity is not None
        candidates = [
            i
            for i in ins
            if i.id not in taken
            and i.account_id != out.account_id
            and i.security_id == out.security_id
            and i.quantity is not None
            and i.quantity == -out.quantity
            and business_days_between(i.value_date, out.value_date) <= MAX_BUSINESS_DAYS
        ]
        if not candidates:
            continue
        best = min(candidates, key=lambda i: (abs((i.value_date - out.value_date).days), i.id))
        taken.add(best.id)
        assert out.security_id is not None
        suggestions.append(
            PairSuggestion(
                out.id,
                best.id,
                out.security_id,
                format(-out.quantity, "f"),
                business_days_between(best.value_date, out.value_date),
            )
        )
    return suggestions


@dataclass(frozen=True)
class CashPairSuggestion:
    out_id: int
    in_id: int
    sender_id: int  # the account the money left
    account_id: int  # the account that received it
    currency: str
    out_amount: str  # what left (positive)
    in_amount: str  # what arrived (within 1% of it)
    out_date: date
    in_date: date
    business_days: int


def _external_cash(rows: list[Transaction], accounts: dict[int, Account]) -> list[Transaction]:
    """Cash deposits and withdrawals that cross their account's boundary: those of an account
    that keeps its cash inside (in an outside account they're not external flows), except a
    restated opening, which isn't a movement between accounts. None of an account that isn't in
    `accounts` (a property's: `reported_accounts`)."""
    return [
        r
        for r in rows
        if r.account_id in accounts
        and accounts[r.account_id].cash_model is CashModel.INSIDE
        and r.raw_action != RESTATED
        and not is_estimate(r)
    ]


def cash_pair_fits(out: Transaction, inn: Transaction) -> bool:
    """The amount, currency, account and date rules of a cash pair (not answers or models)."""
    sent, got = -out.amount_ccy, inn.amount_ccy
    return (
        out.account_id != inn.account_id
        and out.currency == inn.currency
        and sent > 0
        and got > 0
        and abs(sent - got) <= max(sent, got) * CASH_TOLERANCE
        and out.value_date <= inn.value_date
        and business_days_between(out.value_date, inn.value_date) <= MAX_BUSINESS_DAYS
    )


def suggest_cash_pairs(session: Session, portfolio_id: int) -> list[CashPairSuggestion]:
    """A cash withdrawal and a deposit in another of the portfolio's accounts, same currency, the
    deposit on or after the withdrawal within 7 business days, amounts within 1%. Rows already
    paired, and withdrawals the user said weren't a transfer, aren't suggested. Each
    withdrawal takes the nearest fitting deposit (greedy); a deposit fits only one."""
    accounts = {a.id: a for a in session.scalars(reported_accounts(portfolio_id))}
    rows = session.scalars(
        select(Transaction).where(
            Transaction.account_id.in_(list(accounts)),
            Transaction.type.in_([TransactionType.CASH_WITHDRAWAL, TransactionType.CASH_DEPOSIT]),
            Transaction.transfer_ref.is_(None),
        )
    ).all()
    rows = _external_cash(list(rows), accounts)
    outs = [
        r
        for r in rows
        if r.type is TransactionType.CASH_WITHDRAWAL
        # an answer with a deposit covers that pair only; one without covers every deposit
        and (r.transfer_outcome is None or r.transfer_outcome_in_key is not None)
    ]
    ins = [r for r in rows if r.type is TransactionType.CASH_DEPOSIT]
    taken: set[int] = set()
    suggestions: list[CashPairSuggestion] = []
    for out in sorted(outs, key=lambda r: (r.value_date, r.id)):
        candidates = [
            i
            for i in ins
            if i.id not in taken
            and cash_pair_fits(out, i)
            and not (
                out.transfer_outcome is not None
                and out.transfer_outcome_in_key is not None
                and out.transfer_outcome_in_key == row_key(i)
            )
        ]
        if not candidates:
            continue
        best = min(candidates, key=lambda i: ((i.value_date - out.value_date).days, i.id))
        taken.add(best.id)
        suggestions.append(
            CashPairSuggestion(
                out.id, best.id, out.account_id, best.account_id, out.currency,
                format(-out.amount_ccy, "f"), format(best.amount_ccy, "f"),
                out.value_date, best.value_date,
                business_days_between(best.value_date, out.value_date),
            )
        )  # fmt: skip
    return suggestions


def confirm_pair(session: Session, portfolio_id: int, out_id: int, in_id: int) -> str:
    """Link a pair (securities or cash) with a shared transfer_ref; returns it. The pair must
    meet the suggestion rules, and neither row may already be paired."""
    out, inn = session.get(Transaction, out_id), session.get(Transaction, in_id)
    if out is None or inn is None:
        raise ValueError("transaction not found")
    for t in (out, inn):
        account = session.get(Account, t.account_id)
        if account is None or account.portfolio_id != portfolio_id:
            raise ValueError("transaction not found")
    if (out.type, inn.type) == (TransactionType.CASH_WITHDRAWAL, TransactionType.CASH_DEPOSIT):
        return _confirm_cash_pair(session, portfolio_id, out, inn)
    if (out.type, inn.type) != (
        TransactionType.SECURITY_TRANSFER_OUT,
        TransactionType.SECURITY_TRANSFER_IN,
    ):
        raise ValueError("not a transfer out and a transfer in")
    if out.security_id != inn.security_id or out.quantity is None or inn.quantity != -out.quantity:
        raise ValueError("the two sides don't move the same units")
    if out.account_id == inn.account_id:
        raise ValueError("both sides are in the same account")
    if business_days_between(out.value_date, inn.value_date) > MAX_BUSINESS_DAYS:
        raise ValueError(f"the two sides are more than {MAX_BUSINESS_DAYS} business days apart")
    if out.transfer_ref is not None or inn.transfer_ref is not None:
        raise ValueError("a side is already paired")
    ref = f"transfer-{out.id}-{inn.id}"
    out.transfer_ref = inn.transfer_ref = ref
    clear_outcome(out)  # where they went is now known
    session.flush()
    return ref


def _confirm_cash_pair(
    session: Session, portfolio_id: int, out: Transaction, inn: Transaction
) -> str:
    accounts = {a.id: a for a in session.scalars(reported_accounts(portfolio_id))}
    if len(_external_cash([out, inn], accounts)) != 2:
        raise ValueError("a side isn't money crossing its account's boundary")
    if out.account_id == inn.account_id:
        raise ValueError("both sides are in the same account")
    if out.currency != inn.currency:
        raise ValueError("the two sides are in different currencies")
    if not cash_pair_fits(out, inn):
        raise ValueError(
            "the amounts differ by more than 1%, or the deposit isn't within "
            f"{MAX_BUSINESS_DAYS} business days after the withdrawal"
        )
    if out.transfer_ref is not None or inn.transfer_ref is not None:
        raise ValueError("a side is already paired")
    ref = f"cash-{out.id}-{inn.id}"
    out.transfer_ref = inn.transfer_ref = ref
    clear_outcome(out)  # the portfolio changed their answer
    session.flush()
    return ref


# A derived arrival: its own import (no raw file, no period, so no coverage window) and one row.
# Importing the receiving account's files never replaces it (see ingest/staging.py).
DERIVED_ARRIVAL = "tik: arrival of a transfer"
DERIVED_PARSER = "derived-arrival-1"


@dataclass(frozen=True)
class ArrivalSuggestion:
    out_id: int
    sender_id: int  # the account the units left
    account_id: int  # a receiving account that fits
    security_id: int
    quantity: str
    value_date: date
    accounts: tuple[int, ...] = ()  # every account that fits this transfer (this one included)


def _transfer_outs(session: Session, portfolio_id: int) -> list[Transaction]:
    """The portfolio's unpaired transfers out with a security and units, oldest first."""
    accounts = select(Account.id).where(Account.portfolio_id == portfolio_id)
    return list(
        session.scalars(
            select(Transaction)
            .where(
                Transaction.account_id.in_(accounts),
                Transaction.type == TransactionType.SECURITY_TRANSFER_OUT,
                Transaction.transfer_ref.is_(None),
                Transaction.security_id.is_not(None),
                Transaction.quantity.is_not(None),
            )
            .order_by(Transaction.value_date, Transaction.id)
        )
    )


def healths_of(session: Session, portfolio_id: int) -> dict[int, AccountHealth]:
    """The health of each account, by id. Whoever keeps it across answers about transfers reads
    again the account that an arrival was added to (`confirm_arrival`): no other answer changes
    what a health is made of, as none reads a pair or an outcome."""
    from tik.reconcile.health import account_health  # health doesn't import this module

    accounts = session.scalars(reported_accounts(portfolio_id))
    return {a.id: account_health(session, a) for a in accounts}


def _report_starts(
    session: Session, account_ids: Iterable[int]
) -> dict[int, list[tuple[date, datetime]]]:
    """Each account's imported transaction reports: the first day and when it was imported."""
    found: dict[int, list[tuple[date, datetime]]] = defaultdict(list)
    for account_id, start, at in session.execute(
        select(Import.account_id, Import.period_from, Import.imported_at).where(
            Import.account_id.in_(list(account_ids)),
            Import.status == ImportStatus.COMMITTED,
            Import.report_kind == ReportKind.TRANSACTIONS,
        )
    ):
        if account_id is not None and start is not None:
            found[account_id].append((start, at))
    return found


def _reported_since(starts: list[tuple[date, datetime]], since: datetime, day: date) -> bool:
    """Whether the account's transactions (its `_report_starts`) first reached back to `day` after
    `since`: new evidence about a transfer that day (a newly added account, or its coverage
    extended back). The same period imported again (a later report, or an API source exporting from
    its first day on every fetch) is the evidence the portfolio already answered with."""
    first = min((at for start, at in starts if start <= day), default=None)
    return first is not None and first > since


def suggest_arrivals(
    session: Session,
    portfolio_id: int,
    pairs: list[PairSuggestion] | None = None,
    healths: dict[int, AccountHealth] | None = None,
) -> list[ArrivalSuggestion]:
    """Each unpaired transfer out that an account of the portfolio's fits, once per fitting account
    (the user says which one received them). An out the user answered (its outcome) is
    asked about again only for an account with a report imported since the answer: one that wasn't
    in tik then, say, and holds the units. `pairs` and `healths`, when given, are the portfolio's
    current pair suggestions and account health (computed once for several questions)."""
    outs = _transfer_outs(session, portfolio_id)
    if not outs:
        return []
    health = healths if healths is not None else healths_of(session, portfolio_id)
    accounts = [h.account for h in health.values()]
    paired = {
        p.out_id for p in (pairs if pairs is not None else suggest_pairs(session, portfolio_id))
    }
    # Arrivals with no sender known, as (account, security).
    unpaired = session.execute(
        select(Transaction.account_id, Transaction.security_id)
        .where(
            Transaction.account_id.in_([a.id for a in accounts]),
            Transaction.security_id.in_({o.security_id for o in outs}),
            Transaction.type == TransactionType.SECURITY_TRANSFER_IN,
            Transaction.transfer_ref.is_(None),
        )
        .distinct()
    )
    arrived = {(account_id, security_id) for account_id, security_id in unpaired}
    reported = _report_starts(session, health)
    suggestions = []
    # Units already suggested, per account and security, when only that account fits: the same
    # units can't have arrived twice. Several fitting accounts claim nothing (the user picks).
    claimed: dict[tuple[int, int], Decimal] = {}
    for out in outs:
        assert out.security_id is not None and out.quantity is not None
        if out.id in paired:
            continue
        units = -out.quantity
        fits = []
        for account in accounts:
            h = health[account.id]
            if account.id == out.account_id or h.opening is None or h.coverage.start is None:
                continue
            if not _within(out.value_date, h.coverage.start, h.anchor):
                # Before T the opening holds them, as it should; after the holdings report
                # they can't have been rolled back into the opening.
                continue
            answered = out.transfer_outcome_at
            if answered is not None and not _reported_since(
                reported.get(account.id, []), answered, out.value_date
            ):
                continue  # the portfolio already answered with this account's data in tik
            key = (account.id, out.security_id)
            held = h.opening.quantities.get(out.security_id, Decimal(0)) - claimed.get(key, 0)
            if held >= units and key not in arrived:
                fits.append(account.id)
        if len(fits) == 1:
            key = (fits[0], out.security_id)
            claimed[key] = claimed.get(key, Decimal(0)) + units
        suggestions += [
            ArrivalSuggestion(out.id, out.account_id, account_id, out.security_id,
                              format(units, "f"), out.value_date, tuple(fits))
            for account_id in fits
        ]  # fmt: skip
    return suggestions


@dataclass(frozen=True)
class Unmatched:
    """A transfer out that only its sender reported and that no account of the portfolio's fits:
    the portfolio is asked what happened to the units."""

    out_id: int
    sender_id: int
    security_id: int
    quantity: str
    value_date: date


def unmatched_outs(
    session: Session,
    portfolio_id: int,
    pairs: list[PairSuggestion] | None = None,
    arrivals: list[ArrivalSuggestion] | None = None,
    healths: dict[int, AccountHealth] | None = None,
) -> list[Unmatched]:
    """Unpaired transfers out with no pair or arrival to suggest and no answer yet. Not one
    dated inside another account's history whose opening can't be worked out yet (a gap before
    its holdings report, say): that account may hold them, so its data comes first, as quiet
    days come before arrivals."""
    outs = [o for o in _transfer_outs(session, portfolio_id) if o.transfer_outcome is None]
    if not outs:
        return []
    health = healths if healths is not None else healths_of(session, portfolio_id)
    pairs = pairs if pairs is not None else suggest_pairs(session, portfolio_id)
    if arrivals is None:
        arrivals = suggest_arrivals(session, portfolio_id, pairs, health)
    suggested = {p.out_id for p in pairs} | {a.out_id for a in arrivals}
    pending = [
        (h.account.id, h.coverage.start, h.anchor)
        for h in health.values()
        if h.opening is None and h.coverage.start is not None and h.anchor is not None
    ]
    out = []
    for t in outs:
        if t.id in suggested or any(
            account_id != t.account_id and _within(t.value_date, start, anchor)
            for account_id, start, anchor in pending
        ):
            continue
        assert t.security_id is not None and t.quantity is not None
        out.append(Unmatched(t.id, t.account_id, t.security_id, format(-t.quantity, "f"),
                             t.value_date))  # fmt: skip
    return out


@dataclass(frozen=True)
class Questions:
    pairs: list[PairSuggestion]
    arrivals: list[ArrivalSuggestion]
    unmatched: list[Unmatched]
    cash_pairs: list[CashPairSuggestion]


def transfer_questions(
    session: Session, portfolio_id: int, healths: dict[int, AccountHealth] | None = None
) -> Questions:
    """Every open transfer question, computing the suggestions and health once. `healths`, when
    given, is the accounts' health now."""
    healths = healths if healths is not None else healths_of(session, portfolio_id)
    pairs = suggest_pairs(session, portfolio_id)
    arrivals = suggest_arrivals(session, portfolio_id, pairs, healths)
    return Questions(
        pairs,
        arrivals,
        unmatched_outs(session, portfolio_id, pairs, arrivals, healths),
        suggest_cash_pairs(session, portfolio_id),
    )


def _own_out(session: Session, portfolio_id: int, out_id: int) -> Transaction:
    out = session.get(Transaction, out_id)
    account = session.get(Account, out.account_id) if out is not None else None
    if out is None or account is None or account.portfolio_id != portfolio_id:
        raise ValueError("transaction not found")
    return out


def set_outcome(
    session: Session,
    portfolio_id: int,
    out_id: int,
    outcome: TransferOutcome,
    in_id: int | None = None,
    in_key: str | None = None,
) -> None:
    """Record what happened to an unpaired transfer out's units (a cash withdrawal: that it
    wasn't a move to another of the portfolio's accounts). The row stays a flow; the answer only
    stops the question. For a withdrawal, `in_id` (the deposit the answer was given for) or
    `in_key` (its `row_key`, when the rows were read again) limits the answer to that pair; with
    neither it covers every deposit."""
    out = _own_out(session, portfolio_id, out_id)
    cash = out.type is TransactionType.CASH_WITHDRAWAL
    if out.type is not TransactionType.SECURITY_TRANSFER_OUT and not cash:
        raise ValueError("not a transfer out")
    if cash != (outcome is TransferOutcome.NOT_A_TRANSFER):
        raise ValueError(
            'a cash withdrawal can only be answered "not a transfer", and units not that'
        )
    if out.transfer_ref is not None:
        raise ValueError("the transfer is paired: undo that first")
    if in_id is not None:
        if not cash:
            raise DepositError(
                "deposit_not_for_units", "only a cash withdrawal's answer has a deposit"
            )
        inn = _own_out(session, portfolio_id, in_id)
        if inn.type is not TransactionType.CASH_DEPOSIT or not cash_pair_fits(out, inn):
            raise DepositError("deposit_does_not_fit", "that deposit doesn't fit the withdrawal")
        in_key = row_key(inn)
    if in_key is not None and not cash:
        raise DepositError("deposit_not_for_units", "only a cash withdrawal's answer has a deposit")
    out.transfer_outcome = outcome
    out.transfer_outcome_in_key = in_key
    out.transfer_outcome_at = datetime.now(UTC)
    session.flush()


OUT_TYPES = (TransactionType.SECURITY_TRANSFER_OUT, TransactionType.CASH_WITHDRAWAL)


@dataclass(frozen=True)
class Answer:
    """The portfolio's answer about a transfer out: a pair, an arrival or an outcome."""

    out_id: int
    kind: Literal["pair", "arrival", "outcome"]
    in_id: int | None  # the other side (pair, arrival)
    account_id: int | None  # the receiving account (pair, arrival)
    outcome: TransferOutcome | None
    security_id: int | None
    quantity: str | None
    value_date: date
    amount: str | None = None  # cash pairs and answers: what left
    currency: str | None = None
    # A "not a transfer" tied to a deposit: that deposit (when its row is still here).
    deposit_account_id: int | None = None
    deposit_date: date | None = None
    deposit_amount: str | None = None


def answers(session: Session, portfolio_id: int) -> list[Answer]:
    """Every answer the user gave about the transfers out, oldest first (to change one)."""
    accounts = select(Account.id).where(Account.portfolio_id == portfolio_id)
    outs = session.scalars(
        select(Transaction)
        .where(
            Transaction.account_id.in_(accounts),
            Transaction.type.in_(OUT_TYPES),
            (Transaction.transfer_ref.is_not(None)) | (Transaction.transfer_outcome.is_not(None)),
        )
        .order_by(Transaction.value_date, Transaction.id)
    )
    found = []
    for out in outs:
        cash = out.type is TransactionType.CASH_WITHDRAWAL
        units = None if cash or out.quantity is None else format(-out.quantity, "f")
        amount = format(-out.amount_ccy, "f") if cash else None
        currency = out.currency if cash else None
        other = _other_side(session, out)
        if other is None:
            dep = _keyed_deposit(session, out.transfer_outcome_in_key, accounts)
            found.append(Answer(out.id, "outcome", None, None, out.transfer_outcome,
                                out.security_id, units, out.value_date, amount, currency,
                                dep.account_id if dep else None,
                                dep.value_date if dep else None,
                                format(dep.amount_ccy, "f") if dep else None))  # fmt: skip
            continue
        kind: Literal["pair", "arrival"] = (
            "arrival" if other.raw_action == DERIVED_ARRIVAL else "pair"
        )
        found.append(Answer(out.id, kind, other.id, other.account_id, None, out.security_id,
                            units, out.value_date, amount, currency))  # fmt: skip
    return found


def _keyed_deposit(session: Session, key: str | None, accounts: Select[int]) -> Transaction | None:
    """The deposit a "not a transfer" answer was given for, among the portfolio's accounts."""
    if key is None:
        return None
    account_id, _, fingerprint = key.partition(":")
    return session.scalars(
        select(Transaction)
        .where(
            Transaction.account_id == int(account_id),
            Transaction.account_id.in_(accounts),
            Transaction.fingerprint == fingerprint,
        )
        .order_by(Transaction.id)
    ).first()


def _other_side(session: Session, out: Transaction) -> Transaction | None:
    if out.transfer_ref is None:
        return None
    return session.scalar(
        select(Transaction).where(
            Transaction.transfer_ref == out.transfer_ref, Transaction.id != out.id
        )
    )


def undo(session: Session, portfolio_id: int, out_id: int) -> Literal["pair", "arrival", "outcome"]:
    """Undo the portfolio's answer about a transfer out: unpair a pair, remove a derived arrival,
    or clear an outcome; the suggestion returns. Returns which it was."""
    out = _own_out(session, portfolio_id, out_id)
    if out.type not in OUT_TYPES:
        raise ValueError("not a transfer out: undo by the row the units or money left")
    if out.transfer_ref is not None:
        kind: Literal["pair", "arrival"] = "pair"
        for other in session.scalars(
            select(Transaction).where(Transaction.transfer_ref == out.transfer_ref)
        ):
            if other is out:
                continue
            if remove_derived(session, other):
                kind = "arrival"
            else:
                other.transfer_ref = None
        out.transfer_ref = None
        session.flush()
        return kind
    if out.transfer_outcome is not None:
        clear_outcome(out)
        session.flush()
        return "outcome"
    raise ValueError("no answer to undo for this transfer")


def confirm_arrival(
    session: Session,
    portfolio_id: int,
    out_id: int,
    account_id: int,
    health: AccountHealth | None = None,
) -> str:
    """Add the arrival of a transfer that only its sender reported, paired with it; returns the
    pair's transfer_ref. The receiving account must be another of the portfolio's accounts;
    `health`, when given, is its health now."""
    out = session.get(Transaction, out_id)
    account = session.get(Account, account_id)
    if out is None or account is None or account.portfolio_id != portfolio_id:
        raise ValueError("transaction or account not found")
    sender = session.get(Account, out.account_id)
    if sender is None or sender.portfolio_id != portfolio_id:
        raise ValueError("transaction or account not found")
    if (
        out.type is not TransactionType.SECURITY_TRANSFER_OUT
        or out.quantity is None
        or out.security_id is None
    ):
        raise ValueError("not a transfer out")
    if out.transfer_ref is not None:
        raise ValueError("the transfer is already paired")
    if account.id == out.account_id:
        raise ValueError("the arrival must be in another account")
    from tik.reconcile.health import account_health

    h = health if health is not None else account_health(session, account)
    if not _within(out.value_date, h.coverage.start, h.anchor):
        raise ValueError(
            "the transfer isn't between the receiving account's start date and holdings date"
        )
    imp = Import(
        portfolio_id=portfolio_id,
        account_id=account.id,
        institution=account.institution,
        report_kind=None,
        file_name=f"derived: arrival of transfer {out.id}",
        file_sha256=hashlib.sha256(f"derived-arrival-{out.id}".encode()).hexdigest(),
        raw_path="",
        imported_at=datetime.now(UTC),
        parser_version=DERIVED_PARSER,
        status=ImportStatus.COMMITTED,
        summary_json={"derived_from_transaction": out.id},
    )
    session.add(imp)
    session.flush()
    arrival = Transaction(
        account_id=account.id,
        import_id=imp.id,
        security_id=out.security_id,
        fingerprint=hashlib.sha256(f"arrival-{out.id}".encode()).hexdigest(),
        trade_date=out.trade_date,
        value_date=out.value_date,
        type=TransactionType.SECURITY_TRANSFER_IN,
        raw_action=DERIVED_ARRIVAL,
        quantity=-out.quantity,
        price=out.price,
        price_unit=out.price_unit,
        currency=account.base_currency,
        amount_ccy=Decimal(0),  # units only: no cash moves in the receiving account
        amount_ils=Decimal(0),
        raw_json={"derived_from_transaction": out.id},
    )
    session.add(arrival)
    session.flush()
    out.transfer_ref = arrival.transfer_ref = f"transfer-{out.id}-{arrival.id}"
    clear_outcome(out)  # where they went is now known
    session.flush()
    return out.transfer_ref


def _within(day: date, start: date | None, anchor: date | None) -> bool:
    return start is not None and anchor is not None and start <= day <= anchor


def remove_derived(session: Session, transaction: Transaction) -> bool:
    """Delete a derived arrival and its import (when its sender's row goes); False if the row
    came from a report."""
    if transaction.raw_action != DERIVED_ARRIVAL:
        return False
    imp = session.get(Import, transaction.import_id)
    session.delete(transaction)
    session.flush()
    if imp is not None:
        session.delete(imp)
    return True
