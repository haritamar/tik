"""An estimated stretch after a pension's latest report, from its linked track's monthly returns.

A pension account's reports end at some day, but its track (the regulator's public monthly
returns, linked on Data: `reconcile/track_link.py`) is published for the months after it. Rather
than holding the value flat from the latest report, tik estimates the months in between, all
labelled as estimates and replaced when the next report arrives:

- **The stretch** starts the day after the latest report R ends (E). A month R ends inside gets
  the rest of it (the track's return pro rata by days, no fee or insurance: R charged them, and
  a deposit only if R has none in that month); then whole months, while the track has a return
  for the month and the month has ended. The first month without a return stops the stretch
  there ("estimated to <month>"); an account whose first month has none has no stretch.
- **Each month**, from the balance (R's closing at first): the return
  (`balance x r / 100`, Pensia-net's return is before management fees, as `FUND_RETURN` at the
  month's end), a deposit, a management fee and insurance, each R's monthly average (its total
  over the distinct months its rows fall in; a fee refund isn't a fee). The rows the owner
  typed after E (corrections, manual history) replace the estimated deposit of the month they fall
  in, and count in the balance.
- **Storage**: one derived import per account (no file, no period: no coverage window of its
  own; `report_kind` is None) holding the rows, whose `raw_json` says `estimate: "track months"`.
  Like `unreported.py`, it is derived afresh after every change that can alter it (a report is
  committed, a rebuild, a track file, a link answered or undone) and what is already right stays,
  so the order of those doesn't matter. Reports and health read the stretch back from it.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.db.enums import ImportStatus, ReportKind, TransactionType
from tik.db.models import Account, Import, PensionTrack, PensionTrackMonth, Portfolio, Transaction
from tik.reconcile.transfers import DERIVED_PARSER
from tik.reconcile.typed_rows import TYPED_PARSER
from tik.reconcile.unreported import (
    DEPOSITS,
    ONE_DAY,
    TRACK_ESTIMATE,
    UNREPORTED_PARSER,
    _month_end,
    live_reports,
    typed_by_hand,
)

TRACK_PARSER = "derived-track-1"
TRACK_RETURN = "tik: estimated return from the linked track"
TRACK_DEPOSIT = "tik: estimated deposits after the latest report"
TRACK_FEE = "tik: estimated management fees after the latest report"
TRACK_INSURANCE = "tik: estimated insurance after the latest report"
TRACK_ACTIONS = (TRACK_RETURN, TRACK_DEPOSIT, TRACK_FEE, TRACK_INSURANCE)
# The imports tik derives itself: they have no raw file, and a rebuild makes them afresh (a
# property's typed rows from what was typed, which it never touches).
DERIVED_PARSERS = (DERIVED_PARSER, UNREPORTED_PARSER, TRACK_PARSER, TYPED_PARSER)
CENT = Decimal("0.01")
HUNDRED = Decimal(100)


@dataclass(frozen=True)
class TrackEstimate:
    after: date  # the latest report's last day
    start: date  # the first estimated day (the day after)
    to: date  # the last estimated month's end
    track_id: int
    track_name: str | None


@dataclass(frozen=True)
class _Row:
    action: str
    type: TransactionType
    day: date
    amount: Decimal
    raw: dict[str, Any]


def _today() -> date:
    from tik.reconcile.freshness import local_today  # freshness imports health, which imports us

    return local_today()


def _average(rows: list[Transaction]) -> Decimal:
    """The rows' total over the distinct months they fall in (zero with no rows)."""
    if not rows:
        return Decimal(0)
    months = {(t.value_date.year, t.value_date.month) for t in rows}
    return sum((t.amount_ccy for t in rows), Decimal(0)) / len(months)


def _quantized(amount: Decimal) -> Decimal:
    return amount.quantize(CENT, ROUND_HALF_EVEN)


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _stated_end(session: Session, account_id: int) -> date | None:
    """The latest end of the account's committed reports that state balances, with or without
    rows (as health's `valued_to`)."""
    ends = [
        imp.period_to
        for imp in session.scalars(
            select(Import).where(
                Import.account_id == account_id,
                Import.report_kind == ReportKind.TRANSACTIONS,
                Import.status == ImportStatus.COMMITTED,
            )
        )
        if imp.period_from and imp.period_to and (imp.summary_json or {}).get("statement")
    ]
    return max(ends, default=None)


def _plan(
    session: Session, account: Account, today: date
) -> tuple[dict[str, Any], list[_Row]] | None:
    """The stretch's summary and rows, or None when the account has none: not linked, no report,
    its fund empty, or no usable first month."""
    track_id = account.pension_track_id
    reports = live_reports(session, account.id)
    if track_id is None or not reports:
        return None
    latest = max(reports, key=lambda i: (i.period_to, i.period_from, i.id))
    assert latest.period_to
    held = list(session.scalars(select(Transaction).where(Transaction.import_id == latest.id)))
    if not held or _stated_end(session, account.id) != latest.period_to:
        # The last report to state balances holds no rows: all its figures round to 0, or other
        # files took them over. There are no averages to go by, and health values the account to
        # that report, so a stretch from the one before would overlap it.
        return None
    statement = (latest.summary_json or {})["statement"]
    closing = Decimal(statement["closing"])
    if abs(closing) <= (Decimal(1) if statement.get("rounded") else CENT):
        return None
    returns = {
        m.month: m.monthly_return_pct
        for m in session.scalars(
            select(PensionTrackMonth).where(
                PensionTrackMonth.track_id == track_id,
                PensionTrackMonth.monthly_return_pct.is_not(None),
            )
        )
        if m.monthly_return_pct is not None
    }
    end = latest.period_to
    deposit_rows = [
        t for t in held if t.type is TransactionType.CASH_DEPOSIT and t.raw_action in DEPOSITS
    ]
    deposit = _average(deposit_rows)
    fee = _average([t for t in held if t.type is TransactionType.FEE_MGMT and t.amount_ccy < 0])
    insurance = _average([t for t in held if t.type is TransactionType.INSURANCE])
    deposited = {(t.value_date.year, t.value_date.month) for t in deposit_rows}
    owner = sorted(
        (
            t
            for t in session.scalars(
                select(Transaction).where(
                    typed_by_hand(account),
                    Transaction.value_date > end,
                )
            )
        ),
        key=lambda t: (t.value_date, t.id),
    )
    owned: dict[tuple[int, int], Decimal] = {}
    owner_deposits: set[tuple[int, int]] = set()
    for t in owner:
        key = (t.value_date.year, t.value_date.month)
        owned[key] = owned.get(key, Decimal(0)) + t.amount_ccy
        if t.type is TransactionType.CASH_DEPOSIT:
            owner_deposits.add(key)

    year, month = end.year, end.month
    partial = end != _month_end(year, month)
    if not partial:
        year, month = _next_month(year, month)
    balance = closing
    rows: list[_Row] = []
    last: date | None = None
    while True:
        first = date(year, month, 1)
        month_end = _month_end(year, month)
        rate = returns.get(first)
        if rate is None or month_end > today:
            break
        month_days = month_end.day
        begin = end + ONE_DAY if partial else first
        days = (month_end - begin).days + 1
        raw: dict[str, Any] = {
            "estimate": TRACK_ESTIMATE,
            "month": f"{year:04d}-{month:02d}",
            "track_id": track_id,
            "return_pct": format(rate, "f"),
            "start": format(balance, "f"),
            "days": days,
            "month_days": month_days,
            "date_within": f"{begin.isoformat()}/{month_end.isoformat()}",
        }
        month_rows: list[_Row] = []
        gain = _quantized(balance * rate / HUNDRED * days / month_days)
        if gain:
            month_rows.append(
                _Row(
                    TRACK_RETURN,
                    TransactionType.FUND_RETURN,
                    month_end,
                    gain,
                    {**raw, "basis": "track return"},
                )
            )
        owner_here = (year, month) in owner_deposits
        wanted = [
            (
                TRACK_DEPOSIT,
                TransactionType.CASH_DEPOSIT,
                deposit,
                "average deposits",
                not owner_here and not (partial and (year, month) in deposited),
            ),
            (TRACK_FEE, TransactionType.FEE_MGMT, fee, "average fees", not partial),
            (
                TRACK_INSURANCE,
                TransactionType.INSURANCE,
                insurance,
                "average insurance",
                not partial,
            ),
        ]
        for action, ttype, average, basis, allowed in wanted:
            amount = _quantized(average)
            if allowed and amount:
                month_rows.append(_Row(action, ttype, month_end, amount, {**raw, "basis": basis}))
        balance += sum((r.amount for r in month_rows), Decimal(0)) + owned.get(
            (year, month), Decimal(0)
        )
        rows.extend(month_rows)
        last = month_end
        partial = False
        year, month = _next_month(year, month)
    if last is None:
        return None
    summary = {
        "account_id": account.id,
        "after": end.isoformat(),
        "start": (end + ONE_DAY).isoformat(),
        "end": last.isoformat(),
        "track_id": track_id,
        "closing": format(closing, "f"),
        "averages": {
            "deposits": format(deposit, "f"),
            "fees": format(fee, "f"),
            "insurance": format(insurance, "f"),
        },
        "owner": [[t.value_date.isoformat(), format(t.amount_ccy, "f")] for t in owner],
        "rows": hashlib.sha256(
            "|".join(f"{r.action}/{r.day}/{r.amount}" for r in rows).encode()
        ).hexdigest(),
    }
    return summary, rows


def _write(
    session: Session, portfolio_id: int, account: Account, summary: dict[str, Any], rows: list[_Row]
) -> None:
    key = f"derived-track-{account.id}-{summary['after']}"
    imp = Import(
        portfolio_id=portfolio_id,
        account_id=account.id,
        institution=account.institution,
        report_kind=None,
        file_name=f"derived: track months after {summary['after']}",
        file_sha256=hashlib.sha256(key.encode()).hexdigest(),
        raw_path="",
        imported_at=datetime.now(UTC),
        parser_version=TRACK_PARSER,
        status=ImportStatus.COMMITTED,
        summary_json=summary,
    )
    session.add(imp)
    session.flush()
    for n, row in enumerate(rows):
        session.add(
            Transaction(
                account_id=account.id,
                import_id=imp.id,
                fingerprint=hashlib.sha256(f"{key}-{n}".encode()).hexdigest(),
                value_date=row.day,
                type=row.type,
                raw_action=row.action,
                currency=account.base_currency,
                amount_ccy=row.amount,
                amount_ils=row.amount,
                raw_json=row.raw,
            )
        )


def _remove(session: Session, imp: Import) -> None:
    session.execute(delete(Transaction).where(Transaction.import_id == imp.id))
    session.delete(imp)


def derive_track_estimates(session: Session, portfolio_id: int, today: date | None = None) -> int:
    """Derive every pension account's estimated stretch afresh: what is already right stays,
    the rest is replaced, and one with no stretch goes. Returns how many accounts changed.
    `today` only caps the months (a month counts once it has ended)."""
    today = today or _today()
    have: dict[int, list[Import]] = {}
    for imp in session.scalars(
        select(Import).where(
            Import.portfolio_id == portfolio_id, Import.parser_version == TRACK_PARSER
        )
    ):
        have.setdefault(int((imp.summary_json or {})["account_id"]), []).append(imp)
    changed = 0
    for account in session.scalars(select(Account).where(Account.portfolio_id == portfolio_id)):
        if not account.institution.is_pension:
            continue
        old = have.pop(account.id, [])
        plan = _plan(session, account, today)
        if plan is not None and len(old) == 1 and old[0].summary_json == plan[0]:
            continue
        for imp in old:
            _remove(session, imp)
        if plan is not None:
            _write(session, portfolio_id, account, *plan)
        if plan is not None or old:
            changed += 1
    for leftover in have.values():  # an account that is gone, or no longer a pension
        for imp in leftover:
            _remove(session, imp)
        changed += 1
    session.flush()
    return changed


def derive_all_track_estimates(session: Session, today: date | None = None) -> int:
    """`derive_track_estimates` for every portfolio (a track file is shared by all of them)."""
    return sum(
        derive_track_estimates(session, pid, today) for pid in session.scalars(select(Portfolio.id))
    )


def track_estimate(session: Session, account_id: int) -> TrackEstimate | None:
    """The stretch currently estimated for an account, if any."""
    imp = session.scalars(
        select(Import).where(
            Import.account_id == account_id,
            Import.parser_version == TRACK_PARSER,
            Import.status == ImportStatus.COMMITTED,
        )
    ).first()
    if imp is None:
        return None
    s = imp.summary_json or {}
    track = session.get(PensionTrack, int(s["track_id"]))
    return TrackEstimate(
        date.fromisoformat(s["after"]),
        date.fromisoformat(s["start"]),
        date.fromisoformat(s["end"]),
        int(s["track_id"]),
        track.label if track else None,
    )
