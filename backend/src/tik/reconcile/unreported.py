"""An unreported period: a pension account with no report for a stretch between two reports.

A pension's reports state balances, so when one report starts some days after the previous one
ended (a yearly report is missing, say), the balance jumped by what that stretch's deposits and
gains made. Rather than dropping the account (or all its history before the gap), tik books the
gap itself, labelled as an estimate, when the gap is at most 12 months:

- **Estimated deposits** (when the account has no rows typed by hand inside the gap): the
  previous report's deposits total over the number of distinct months its deposits fall in, times
  the number of calendar months in the gap: one CASH_DEPOSIT row per gap month, at that month's
  end (the last at the gap's end), equal shares to the agora, the remainder on the last. None when
  the previous report has no deposits.
- **The rest of the jump** (this report's opening minus the previous report's closing, less the
  deposits) is one FUND_RETURN row at the gap's last day; it may be negative.
- **Typed rows instead** (the gap's deposits typed by hand, from payslips say, as a manual
  corrections file, or manual history that an older report imported later left between two
  reports): their rows dated inside the gap are the gap's movements, no deposits are estimated,
  and only the residual (the jump less their sum) is the estimated FUND_RETURN row.
- **A restated opening** (this report prints an opening, an adjustment and the updated opening):
  the jump ends at the printed opening, and the adjustment is a row of its own at the gap's last
  day, money in or out like any restated opening (ingest/staging.py, `_restate`), never return.
  It is the report's own figure, so it isn't labelled as an estimate. One typed cash row
  of exactly its amount, typed inside the gap, already books it, so it isn't booked again; when
  it is the only row typed, the gap's deposits are still estimated. Health says when a typed row
  was taken for the adjustment, and when the adjustment is booked beside typed rows.

The rows are derived, like `ingest/estimates.py`'s dates: recomputed after every commit and on a
rebuild from the reports the account then holds, so the order of imports doesn't matter, and they
go when a report covering the gap arrives. Storage: one derived import per gap (no file, no
period, so no coverage window of its own; `report_kind` is None, like a derived arrival), holding
the rows; the estimated ones say `estimate: "unreported period"` in `raw_json`. Reports and health
read the gaps back from it. A gap over 12 months, or between reports that overlap, isn't estimated.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, or_, select
from sqlalchemy.orm import Session

from tik.db.enums import ImportStatus, ReportKind, TransactionType
from tik.db.models import Account, Import, Transaction
from tik.importers.manual import CORRECTION_ACTION, CORRECTION_VERSION, HISTORY_ACTION
from tik.importers.phoenix import CURRENT_DEPOSITS, RESTATED, YEARLY_DEPOSITS

UNREPORTED_PARSER = "derived-unreported-1"
UNREPORTED_DEPOSIT = "tik: estimated deposits in an unreported period"
UNREPORTED_RETURN = "tik: estimated return in an unreported period"
ESTIMATE = "unreported period"  # raw_json["estimate"] of the rows
TRACK_ESTIMATE = "track months"  # raw_json["estimate"] of a linked track's rows (track_estimate.py)
# raw_json["estimate"] of the trades estimated between two statements (analytics/early.py).
STATEMENT_ESTIMATE = "statements"
AVERAGE = "average deposits"  # basis: the deposits and the gains are both estimated
EMPTY = "account empty"  # basis: both ends are zero, so nothing happened in between
OWNER = "owner deposits"  # basis: the deposits are the owner's, only the gains are estimated
MAX_MONTHS = 12
COMMITTED_SEQ = "committed_seq"  # in summary_json: the order imports were committed in
CENT = Decimal("0.01")
ONE_DAY = timedelta(days=1)
DEPOSITS = (YEARLY_DEPOSITS, CURRENT_DEPOSITS)


def is_estimate(t: Transaction) -> bool:
    """A row tik derived as an estimate: for an unreported period, for the months after a pension's
    latest report from its linked track, or between two statements from before the transactions
    (never a report's row, never a transfer)."""
    return (t.raw_json or {}).get("estimate") in (
        ESTIMATE, TRACK_ESTIMATE, STATEMENT_ESTIMATE)  # fmt: skip


@dataclass(frozen=True)
class Gap:
    account_id: int
    start: date
    end: date
    basis: str
    jump: Decimal  # this report's opening (as printed) less the previous report's closing
    deposits: Decimal  # the estimated deposits (zero with the owner's)
    adjustment: Decimal = Decimal(0)  # what this report's restated opening adds to the printed one
    # The day and amount of the user's row that books the adjustment (which is then zero here).
    typed: tuple[date, Decimal] | None = None

    def summary(self) -> dict[str, Any]:
        out = {
            "account_id": self.account_id,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "basis": self.basis,
            "jump": format(self.jump, "f"),
            "deposits": format(self.deposits, "f"),
        }
        if self.adjustment:
            out["adjustment"] = format(self.adjustment, "f")
        if self.typed:
            day, amount = self.typed
            out["typed"] = {"date": day.isoformat(), "amount": format(amount, "f")}
        return out


def _months(start: date, end: date) -> list[tuple[int, int]]:
    out = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        out.append((year, month))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


def _month_end(year: int, month: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    return nxt - ONE_DAY


def commit_order(imp: Import) -> tuple[int, int]:
    """The order imports were committed in: by their commit number, and those older than it (no
    number) by id, first."""
    seq = (imp.summary_json or {}).get(COMMITTED_SEQ)
    return (1, int(seq)) if seq is not None else (0, imp.id)


def _covered(report: Import, others: list[Import]) -> bool:
    """Whether the others' periods together hold every day of the report's."""
    assert report.period_from and report.period_to
    day = report.period_from
    for start, end in sorted((o.period_from, o.period_to) for o in others
                             if o.period_from and o.period_to):  # fmt: skip
        if start > day:
            return False
        if end >= report.period_to:
            return True
        day = max(day, end + ONE_DAY)
    return False


def live_reports(session: Session, account_id: int) -> list[Import]:
    """The account's committed reports that state balances and weren't replaced, oldest first. A
    replaced report keeps its status but not its rows. One that had no movements never had any:
    it counts unless files committed after it took over every day of its period."""
    files = [
        imp
        for imp in session.scalars(
            select(Import).where(
                Import.account_id == account_id,
                Import.report_kind == ReportKind.TRANSACTIONS,
                Import.status == ImportStatus.COMMITTED,
            )
        )
        # Corrections only add rows: they never take over a report's period.
        if imp.period_from and imp.period_to and imp.parser_version != CORRECTION_VERSION
    ]
    holding = set(
        session.scalars(
            select(Transaction.import_id).where(Transaction.account_id == account_id).distinct()
        )
    )
    found = [
        imp
        for imp in files
        if (imp.summary_json or {}).get("statement")
        and (
            imp.id in holding
            or (
                not (imp.summary_json or {}).get("rows")  # it had some: another file took them
                and not _covered(imp, [o for o in files if commit_order(o) > commit_order(imp)])
            )
        )
    ]
    return sorted(found, key=lambda i: (i.period_from, i.period_to, i.id))


def _deposits_per_month(session: Session, report: Import) -> Decimal:
    rows = session.scalars(
        select(Transaction).where(
            Transaction.import_id == report.id,
            Transaction.type == TransactionType.CASH_DEPOSIT,
            Transaction.raw_action.in_(DEPOSITS),
        )
    ).all()
    if not rows:
        return Decimal(0)
    months = {(t.value_date.year, t.value_date.month) for t in rows}
    return sum((t.amount_ccy for t in rows), Decimal(0)) / len(months)


def typed_by_hand(account: Account) -> ColumnElement[bool]:
    """The account's rows that the user typed: corrections, and manual history (in between or after
    the reports when an older report arrived after it). Only in the fund's own currency, as the
    balances are: one in another can't be added to them, and health fails on it in a gap."""
    return and_(
        Transaction.account_id == account.id,
        Transaction.currency == account.base_currency,
        or_(
            Transaction.raw_action.startswith(CORRECTION_ACTION),
            Transaction.raw_action.startswith(HISTORY_ACTION),
        ),
    )


def _own_rows(session: Session, account: Account, start: date, end: date) -> list[Transaction]:
    return list(
        session.scalars(
            select(Transaction).where(
                typed_by_hand(account),
                Transaction.value_date.between(start, end),
            )
        )
    )


def _typed(adjustment: Decimal, own: list[Transaction]) -> Transaction | None:
    """The row in which the user typed the adjustment by hand: the only one of money in or out of
    exactly its amount. Several such rows are regular deposits, not the adjustment."""
    cash = (TransactionType.CASH_DEPOSIT, TransactionType.CASH_WITHDRAWAL)
    same = [t for t in own if t.type in cash and t.amount_ccy == adjustment]
    return same[0] if adjustment and len(same) == 1 else None


def find_gaps(session: Session, account: Account) -> list[Gap]:
    """The unreported periods of a pension account: between a report and the next one that
    starts more than a day after the previous reports end, up to 12 months."""
    gaps: list[Gap] = []
    previous: Import | None = None
    for report in live_reports(session, account.id):
        assert report.period_from and report.period_to
        if previous is not None:
            assert previous.period_to
            start, end = previous.period_to + ONE_DAY, report.period_from - ONE_DAY
            months = _months(start, end)
            before = (previous.summary_json or {})["statement"]
            after = (report.summary_json or {})["statement"]
            closing, updated = Decimal(before["closing"]), Decimal(after["opening"])
            slack = Decimal(1) if before.get("rounded") or after.get("rounded") else CENT
            own = _own_rows(session, account, start, end) if start <= end else []
            opening = Decimal(after.get("printed_opening") or updated)
            adjustment = updated - opening
            typed = _typed(adjustment, own)
            only_typed = typed is not None and len(own) == 1
            untouched = abs(closing) <= slack and min(abs(opening), abs(updated)) <= slack
            if adjustment and own:
                # Rows typed before an adjustment say the fund wasn't empty, so the gap is estimated
                # around them, unless the only one is the adjustment itself.
                empty = only_typed and max(abs(closing), abs(opening)) <= slack
            else:
                # Typed rows that don't cancel out need the return that takes the fund back to zero.
                # Too long a gap gets none: it stays bridged, and health says what is missing.
                moved = sum((t.amount_ccy for t in own), Decimal(0))
                empty = untouched and (abs(moved) <= slack or len(months) > MAX_MONTHS)
            by_hand = (typed.value_date, adjustment) if typed else None
            if typed or (empty and abs(updated) <= slack):
                # The user's row already books the adjustment, or it only takes the fund back to
                # empty: the gap ends at the updated opening.
                opening, adjustment = updated, Decimal(0)
            jump = opening - closing
            if start <= end and empty:
                # The fund was empty at both ends: no deposits, no gains, at any length.
                gaps.append(
                    Gap(account.id, start, end, EMPTY, Decimal(0), Decimal(0), adjustment, by_hand)
                )
            elif start <= end and len(months) <= MAX_MONTHS:
                # The adjustment says nothing of the gap's deposits: typed alone, they are estimated
                # as if nothing was typed (so none where the gap would then be empty).
                if own and not (only_typed and not untouched):
                    basis, deposits = OWNER, Decimal(0)
                else:
                    per_month = _deposits_per_month(session, previous)
                    basis = AVERAGE
                    deposits = (per_month * len(months)).quantize(CENT, ROUND_HALF_EVEN)
                gaps.append(Gap(account.id, start, end, basis, jump, deposits, adjustment, by_hand))
        if previous is None or (report.period_to or date.min) > (previous.period_to or date.min):
            previous = report
    return gaps


def _rows(gap: Gap, owner_sum: Decimal) -> list[tuple[str, TransactionType, date, Decimal]]:
    rows: list[tuple[str, TransactionType, date, Decimal]] = []
    if gap.adjustment:
        ttype = (
            TransactionType.CASH_DEPOSIT if gap.adjustment > 0 else TransactionType.CASH_WITHDRAWAL
        )
        rows.append((RESTATED, ttype, gap.end, gap.adjustment))
    if gap.basis == EMPTY:
        return rows
    months = _months(gap.start, gap.end)
    if gap.deposits:
        share = (gap.deposits / len(months)).quantize(CENT, ROUND_HALF_EVEN)
        for n, (year, month) in enumerate(months):
            last = n == len(months) - 1
            amount = gap.deposits - share * (len(months) - 1) if last else share
            day = gap.end if last else min(_month_end(year, month), gap.end)
            rows.append((UNREPORTED_DEPOSIT, TransactionType.CASH_DEPOSIT, day, amount))
    residual = gap.jump - gap.deposits - owner_sum
    rows.append((UNREPORTED_RETURN, TransactionType.FUND_RETURN, gap.end, residual))
    return rows


def _write(
    session: Session,
    portfolio_id: int,
    account: Account,
    gap: Gap,
    summary: dict[str, Any],
    owner_sum: Decimal,
) -> None:
    key = f"derived-unreported-{account.id}-{gap.start}-{gap.end}"
    imp = Import(
        portfolio_id=portfolio_id,
        account_id=account.id,
        institution=account.institution,
        report_kind=None,
        file_name=f"derived: unreported period {gap.start}..{gap.end}",
        file_sha256=hashlib.sha256(key.encode()).hexdigest(),
        raw_path="",
        imported_at=datetime.now(UTC),
        parser_version=UNREPORTED_PARSER,
        status=ImportStatus.COMMITTED,
        summary_json=summary,
    )
    session.add(imp)
    session.flush()
    for n, (action, ttype, day, amount) in enumerate(_rows(gap, owner_sum)):
        session.add(
            Transaction(
                account_id=account.id,
                import_id=imp.id,
                fingerprint=hashlib.sha256(f"{key}-{n}".encode()).hexdigest(),
                value_date=day,
                type=ttype,
                raw_action=action,
                currency=account.base_currency,
                amount_ccy=amount,
                amount_ils=amount,
                raw_json={"label": RESTATED, "basis": "restated opening"}
                if action == RESTATED
                else {
                    "estimate": ESTIMATE,
                    "basis": gap.basis,
                    "date_within": f"{gap.start.isoformat()}/{gap.end.isoformat()}",
                },
            )
        )


def _remove(session: Session, imp: Import) -> None:
    session.execute(delete(Transaction).where(Transaction.import_id == imp.id))
    session.delete(imp)


def derive_unreported(session: Session, portfolio_id: int) -> int:
    """Derive every pension account's unreported periods afresh: what is already right stays,
    the rest is replaced, and a gap a report now covers goes. Returns how many gaps changed."""
    have: dict[tuple[int, str, str], Import] = {}
    for imp in session.scalars(
        select(Import).where(
            Import.portfolio_id == portfolio_id, Import.parser_version == UNREPORTED_PARSER
        )
    ):
        s = imp.summary_json or {}
        have[(int(s["account_id"]), str(s["start"]), str(s["end"]))] = imp
    changed = 0
    wanted: set[tuple[int, str, str]] = set()
    for account in session.scalars(select(Account).where(Account.portfolio_id == portfolio_id)):
        if not account.institution.is_pension:
            continue
        for gap in find_gaps(session, account):
            owner_sum = sum(
                (t.amount_ccy for t in _own_rows(session, account, gap.start, gap.end)),
                Decimal(0),
            )
            summary = {**gap.summary(), "owner_sum": format(owner_sum, "f")}
            key = (account.id, summary["start"], summary["end"])
            wanted.add(key)
            old = have.get(key)
            if old is not None and old.summary_json == summary:
                continue
            if old is not None:
                _remove(session, old)
            _write(session, portfolio_id, account, gap, summary, owner_sum)
            changed += 1
    for key, imp in have.items():
        if key not in wanted:
            _remove(session, imp)
            changed += 1
    session.flush()
    return changed


@dataclass(frozen=True)
class DerivedGap:
    start: date
    end: date
    basis: str
    amount: Decimal  # the estimated return (the rest of the jump)
    adjustment: Decimal = Decimal(0)  # the restated opening booked at the gap's end
    typed: tuple[date, Decimal] | None = None  # the user's row taken for the adjustment instead


def derived_gaps(session: Session, account_id: int) -> list[DerivedGap]:
    """The unreported periods currently estimated for an account, oldest first."""
    out = []
    for imp in session.scalars(
        select(Import).where(
            Import.account_id == account_id,
            Import.parser_version == UNREPORTED_PARSER,
            Import.status == ImportStatus.COMMITTED,
        )
    ):
        s = imp.summary_json or {}
        ret = session.scalar(
            select(Transaction.amount_ccy).where(
                Transaction.import_id == imp.id, Transaction.raw_action == UNREPORTED_RETURN
            )
        )
        typed = s.get("typed")
        out.append(
            DerivedGap(
                date.fromisoformat(s["start"]),
                date.fromisoformat(s["end"]),
                str(s["basis"]),
                ret if ret is not None else Decimal(0),
                Decimal(s.get("adjustment", 0)),
                (date.fromisoformat(typed["date"]), Decimal(typed["amount"])) if typed else None,
            )
        )
    return sorted(out, key=lambda g: g.start)
