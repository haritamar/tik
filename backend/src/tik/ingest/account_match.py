"""Suggest the account for a file that carries no account number (Spark, Kraken).

Per-account signals first, because fund names and fees can be shared between accounts:
1. Spark transactions: the file's running balance continues the account's stored balance (or
   meets it on a shared day). Two accounts practically never share a nonzero balance on a
   date; zero is ignored.
2. Holdings: the file's quantities equal the account's position (rolled forward from its
   opening, else its latest snapshot).
3. Pension reports (Phoenix, Clal): the balances a file states (before and after its period) meet a
   balance the account's reports state for the same day (within a shekel when either side is
   rounded). Zero is ignored.
Fallbacks:
4. Transactions: the share of the file's fingerprints already stored for the account, over the
   rows in the period both cover; >= 50% with at least 3 rows is confident.
5. Holdings: Jaccard similarity of security sets; >= 0.8 is a suggestion.
When more than one account would be confident, none is: the user chooses.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.db.enums import ImportStatus, Institution, ReportKind
from tik.db.models import Account, HoldingsSnapshot, Import, Security, Transaction
from tik.importers import clal_policy, phoenix_policy
from tik.importers.base import ParseError, Statement, number
from tik.importers.manual import MANUAL_PREFIX
from tik.ingest.fingerprint import RowIdentity, fingerprints
from tik.reconcile.chains import Step, check_chain
from tik.reconcile.transfers import DERIVED_ARRIVAL

CONFIDENT_OVERLAP = 0.5
MIN_OVERLAP_ROWS = 3  # one coincidentally identical row must not make a match confident
SUGGEST_JACCARD = 0.8
# The reports' names for managers' insurance policies: another product than the same company's
# pension funds, so neither's file ever belongs to the other's account.
POLICY_NAMES = frozenset({clal_policy.ACCOUNT_NAME, phoenix_policy.ACCOUNT_NAME})


@dataclass(frozen=True)
class Match:
    account_id: int
    score: float
    method: str  # a key of `assign.MATCH_REASONS` or `CONFIRM_REASONS`
    confident: bool


def _candidates(session: Session, portfolio_id: int, institution: Institution) -> list[Account]:
    return list(
        session.scalars(
            select(Account).where(
                Account.portfolio_id == portfolio_id, Account.institution == institution
            )
        )
    )


RUNNING_BALANCE = "יתרה שקלית"  # Spark


def _stored_steps(session: Session, account_id: int) -> list[Step]:
    steps = []
    for t in session.scalars(
        select(Transaction)
        .where(Transaction.account_id == account_id)
        .order_by(Transaction.value_date, Transaction.id)
    ):
        if t.raw_action == DERIVED_ARRIVAL:
            continue  # units only, derived from another account's transfer out
        balance = balance_of((t.raw_json or {}).get(RUNNING_BALANCE))
        if balance is None or t.currency != "ILS":
            return []
        steps.append(Step(t.value_date, t.amount_ccy, balance))
    return steps


def balance_of(raw: object) -> Decimal | None:
    """A stored running-balance cell, or None when it's missing or unreadable."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return number(raw if isinstance(raw, str) else Decimal(str(raw)))
    except (ParseError, ArithmeticError, ValueError):
        return None


def _balance_continues(file_steps: Sequence[Step], stored: Sequence[Step]) -> bool:
    """The file's running balance picks up where the account's left off, ends where the
    account's begins, or meets it (same day, same balance) where they overlap. A zero balance is
    no evidence: an emptied account and a new one both sit at zero."""
    if not file_steps or not stored:
        return False
    first, last = file_steps[0].day, file_steps[-1].day
    file_chain = check_chain(file_steps)
    before = [s for s in stored if s.day < first]
    after = [s for s in stored if s.day > last]
    if (
        before
        and file_chain.opening is not None
        and file_chain.opening != 0
        and check_chain(before).closing == file_chain.opening
    ):
        return True
    if (
        after
        and file_chain.closing is not None
        and file_chain.closing != 0
        and check_chain(after).opening == file_chain.closing
    ):
        return True
    shared = {(s.day, s.balance) for s in stored if s.balance != 0}
    return any((s.day, s.balance) in shared for s in file_steps)


def balance_points(
    statement: Statement, period: tuple[date, date]
) -> list[tuple[date, Decimal, bool]]:
    """(day, balance at that day's end, rounded) for a report's stated opening and closing."""
    before = period[0] - timedelta(days=1)
    return [
        (before, statement.opening, statement.rounded),
        (period[1], statement.closing, statement.rounded),
    ]


def stated_points(session: Session, account_id: int) -> list[tuple[date, Decimal, bool]]:
    """The balance points of every committed report of the account that states its balances."""
    points = []
    for imp in session.scalars(
        select(Import).where(
            Import.account_id == account_id,
            Import.report_kind == ReportKind.TRANSACTIONS,
            Import.status == ImportStatus.COMMITTED,
        )
    ):
        stated: dict[str, Any] | None = (imp.summary_json or {}).get("statement")
        if stated and imp.period_from and imp.period_to:
            statement = Statement(
                Decimal(stated["opening"]), Decimal(stated["closing"]), bool(stated["rounded"])
            )
            points += balance_points(statement, (imp.period_from, imp.period_to))
            if "stated_opening" in stated:  # restated: its own opening is a balance it states too
                before = imp.period_from - timedelta(days=1)
                points.append((before, Decimal(stated["stated_opening"]), bool(stated["rounded"])))
    return points


def _fund_names(
    session: Session, account_id: int, status: ImportStatus = ImportStatus.COMMITTED
) -> set[str]:
    """The fund names the account's committed (or staged) reports give (a pension fund's)."""
    return {
        str(name)
        for summary in session.scalars(
            select(Import.summary_json).where(
                Import.account_id == account_id, Import.status == status
            )
        )
        if (name := (summary or {}).get("account_name"))
    }


LEAST_PART = 4  # characters of a number that say it may be the end of a longer one


def like_number(one: str | None, other: str | None) -> bool:
    """Whether two account numbers can be one, written otherwise: a document may leave out the
    branch."""
    short, long = sorted(
        ("".join(c for c in (n or "").casefold() if c.isalnum()) for n in (one, other)), key=len
    )
    return bool(short) and (short == long or (len(short) >= LEAST_PART and long.endswith(short)))


def may_take_number(session: Session, account: Account, number: str) -> bool:
    """Whether a report with this number, which no account has, may be of the account: it has no
    number, or one like it that was typed and that no report of the institution's states."""
    if account.external_account_no is None:
        return True
    if not like_number(account.external_account_no, number):
        return False
    return not any(
        (i.summary_json or {}).get("external_account_no") == account.external_account_no
        and not (i.parser_version or "").startswith(MANUAL_PREFIX)
        for i in session.scalars(
            select(Import).where(
                Import.account_id == account.id, Import.status != ImportStatus.DISCARDED
            )
        )
    )


def other_product(session: Session, account_id: int, account_name: str | None) -> bool:
    """The account's reports are an insurance policy's and the file is a pension fund's, or the
    other way round. False when either doesn't say. An account with nothing committed yet goes by
    its staged files: both products may be uploaded together."""
    names = _fund_names(session, account_id) or _fund_names(
        session, account_id, ImportStatus.STAGED
    )
    if not names or not account_name:
        return False
    return not any((name in POLICY_NAMES) == (account_name in POLICY_NAMES) for name in names)


def match_statement(
    session: Session,
    portfolio_id: int,
    institution: Institution,
    statement: Statement,
    period: tuple[date, date],
    account_name: str | None = None,
) -> list[Match]:
    """The accounts whose stated balances meet the file's on the same day. Failing that, the
    one account whose reports are for the same fund, to confirm with the portfolio: a fund that
    restated a balance (see staging's `_restate`) starts a report where none of its earlier
    ones ended. A policy's report is never matched to a pension fund's account, whatever their
    balances, nor the other way round."""
    accounts = [
        a
        for a in _candidates(session, portfolio_id, institution)
        if not other_product(session, a.id, account_name)
    ]
    mine = [(d, v, r) for d, v, r in balance_points(statement, period) if v]
    found = []
    for account in accounts:
        theirs = stated_points(session, account.id)
        if any(
            day == other_day and abs(value - other) <= (1 if rounded or other_rounded else 0)
            for day, value, rounded in mine
            for other_day, other, other_rounded in theirs
        ):
            found.append(account.id)
    confident = len(found) == 1
    if not found and account_name:
        same = [a.id for a in accounts if account_name in _fund_names(session, a.id)]
        return [Match(same[0], 1.0, "fund", True)] if len(same) == 1 else []
    return [Match(a, 1.0, "balances", confident) for a in found]


def match_transactions(
    session: Session,
    portfolio_id: int,
    institution: Institution,
    rows: Sequence[RowIdentity],
    balances: Sequence[Step] | None = None,
) -> list[Match]:
    if not rows:
        return []
    if balances:
        continuing = [
            a.id
            for a in _candidates(session, portfolio_id, institution)
            if _balance_continues(balances, _stored_steps(session, a.id))
        ]
        if len(continuing) == 1:
            return [Match(continuing[0], 1.0, "running balance", True)]
    matches = []
    for account in _candidates(session, portfolio_id, institution):
        first, last = session.execute(
            select(func.min(Transaction.value_date), func.max(Transaction.value_date)).where(
                Transaction.account_id == account.id
            )
        ).one()
        if first is None:
            continue
        overlap = [
            (r, fp)
            for r, fp in zip(rows, fingerprints(account.id, rows), strict=True)
            if first <= r.value_date <= last
        ]
        if not overlap:
            continue
        stored = set(
            session.scalars(
                select(Transaction.fingerprint).where(
                    Transaction.account_id == account.id,
                    Transaction.fingerprint.in_([fp for _, fp in overlap]),
                )
            )
        )
        hits = sum(fp in stored for _, fp in overlap)
        score = hits / len(overlap)
        confident = score >= CONFIDENT_OVERLAP and hits >= MIN_OVERLAP_ROWS
        matches.append(Match(account.id, score, "fingerprints", confident))
    return _unambiguous(matches)


def _unambiguous(matches: list[Match]) -> list[Match]:
    """Best first; when more than one account is confident, none is."""
    ordered = sorted(matches, key=lambda m: -m.score)
    if sum(m.confident for m in ordered) > 1:
        return [Match(m.account_id, m.score, m.method, False) for m in ordered]
    return ordered


def _file_key(security: Security) -> str:
    """What a holdings report names the security by (`SecurityRef.key`): its TASE number, else its
    ISIN, else (a coin) its symbol."""
    return security.tase_number or security.isin or security.symbol or ""


def _account_securities(session: Session, account_id: int) -> set[str]:
    latest: date | None = session.scalar(
        select(func.max(HoldingsSnapshot.as_of)).where(HoldingsSnapshot.account_id == account_id)
    )
    if latest is not None:
        query = (
            select(Security)
            .join(HoldingsSnapshot, HoldingsSnapshot.security_id == Security.id)
            .where(HoldingsSnapshot.account_id == account_id, HoldingsSnapshot.as_of == latest)
        )
    else:
        query = (
            select(Security)
            .join(Transaction, Transaction.security_id == Security.id)
            .where(Transaction.account_id == account_id)
        )
    return {_file_key(s) for s in session.scalars(query)} - {""}


def _position(session: Session, account: Account) -> dict[str, Decimal]:
    """The account's current position by security key: its opening rolled forward to the latest
    transaction, else its latest snapshot."""
    from tik.reconcile.health import _movements, account_health
    from tik.reconcile.rollback import roll_forward

    health = account_health(session, account)
    position: dict[int, Decimal] = {}
    if health.opening is not None:
        transactions = list(
            session.scalars(select(Transaction).where(Transaction.account_id == account.id))
        )
        last = max((t.value_date for t in transactions), default=health.opening.start)
        position = roll_forward(health.opening, _movements(transactions), last)
    elif health.anchor is not None:
        position = {
            h.security_id: h.quantity
            for h in session.scalars(
                select(HoldingsSnapshot).where(
                    HoldingsSnapshot.account_id == account.id,
                    HoldingsSnapshot.as_of == health.anchor,
                )
            )
        }
    out = {}
    for security_id, quantity in position.items():
        s = session.get(Security, security_id)
        if s is not None:
            out[_file_key(s)] = quantity
    return out


def match_holdings(
    session: Session,
    portfolio_id: int,
    institution: Institution,
    keys: set[str],
    quantities: dict[str, Decimal] | None = None,
) -> list[Match]:
    if quantities:
        same = [
            a.id
            for a in _candidates(session, portfolio_id, institution)
            if _position(session, a) == quantities
        ]
        if len(same) == 1:
            return [Match(same[0], 1.0, "quantities", True)]
    matches = []
    for account in _candidates(session, portfolio_id, institution):
        theirs = _account_securities(session, account.id)
        if not theirs or not keys:
            continue
        score = len(keys & theirs) / len(keys | theirs)
        matches.append(Match(account.id, score, "securities", score >= SUGGEST_JACCARD))
    return _unambiguous(matches)
