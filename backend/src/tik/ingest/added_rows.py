"""Where a row of a batch may be added, and what it is then: history or a correction, by its day
(docs/plan/21-connector-for-ai-assistants.md, "Adding never replaces"). Asked while a batch waits
and as it is saved; the saved import records the answers (`ADDED` in its `summary_json`), which a
rebuild repeats without deciding again."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.orm import Session

from tik.db.enums import AccountKind, ImportStatus, ReportKind
from tik.db.models import Account, Import, Transaction
from tik.importers.added import ID_PREFIX
from tik.importers.added import VERSION as ADDED_VERSION
from tik.importers.base import ParsedTransaction, is_mortgage
from tik.importers.manual import (
    CORRECTION_ACTION,
    CORRECTION_VERSION,
    HISTORY_ACTION,
    MANUAL_PREFIX,
)
from tik.importers.manual import VERSION as HISTORY_VERSION
from tik.reconcile.unreported import commit_order

# The manual files whose period counts as covered: a history file's, and a batch's `covers`.
COVERING_VERSIONS = (HISTORY_VERSION, ADDED_VERSION)
# The manual files a person writes. Of their rows it is only asked whether one is a movement that a
# saved batch added, so their answers are only `same` (with `left_out`) and `different`, below.
FILE_VERSIONS = (HISTORY_VERSION, CORRECTION_VERSION)

# In an added import's summary_json, the answers about its rows, by their number in the file:
# {"left_out": [3, 4], "same": {"4": "a fingerprint"}, "different": {"2": ["a fingerprint"]},
#  "totals_confirmed": "a digest", "kinds": {"1": "history"}, "removed": true}.
# `left_out` holds every row that isn't added, so also those in `same`: left out as the same
# movement as the named row of the account. `different`: rows a person said aren't the same one.
# `totals_confirmed` names the differences that were shown (`added_checks.BatchCheck.digest`).
# `kinds` is written when it is saved, and holds every saved row. `removed`: its rows were removed
# after it was saved, and only the days it covers stay.
ADDED = "added"
LEFT_OUT, KINDS = "left_out", "kinds"
SAME, DIFFERENT = "same", "different"
TOTALS_CONFIRMED, REMOVED = "totals_confirmed", "removed"
# Beside them in summary_json: who sent it, by the name it gave itself, and why it ended when no
# person discarded it.
ASSISTANT, ENDED = "assistant", "ended"
# Of an original file that an assistant sent (`tik.sent_files`), with `ASSISTANT`: it is a report
# like any other, but is previewed with nobody's rights as an admin, and says who sent it. Also of a
# report that tik fetched because an assistant asked (then with `staging.FETCHED`): it always waits
# for a person (`ingest.fetch.auto_saves`).
SENT = "sent"


def is_sent(imp: Import) -> bool:
    return bool((imp.summary_json or {}).get(SENT))


class Kind(StrEnum):
    HISTORY = "history"
    CORRECTION = "correction"


class Refusal(StrEnum):
    IN_REPORT = "in_report"  # a report that states balances already holds it
    NEEDS_REPORT = "needs_report"  # between two reports or after the latest: import that one
    NEEDS_COVERS = "needs_covers"  # history on a day no manual history covers


PREFIXES = {Kind.HISTORY: HISTORY_ACTION, Kind.CORRECTION: CORRECTION_ACTION}


@dataclass(frozen=True)
class Reports:
    """What the rule looks at: the periods of the account's official transaction reports and of its
    manual history (the batch's own `covers` too)."""

    official: tuple[tuple[date, date], ...] = ()
    manual: tuple[tuple[date, date], ...] = ()
    states_balances: bool = False  # the account's reports state the fund's balances (a pension)
    is_property: bool = False

    @property
    def official_start(self) -> date | None:
        return min((start for start, _ in self.official), default=None)

    def decide(self, day: date) -> Kind | Refusal:
        start = self.official_start
        inside = any(first <= day <= last for first, last in self.official)
        if self.is_property:  # no gap to close: a bill paid directly is in no statement
            return Refusal.IN_REPORT if inside else Kind.HISTORY
        if inside:
            return Refusal.IN_REPORT if self.states_balances else Kind.CORRECTION
        if start is not None and day > start:
            return Kind.CORRECTION if self.states_balances else Refusal.NEEDS_REPORT
        if any(first <= day <= last for first, last in self.manual):
            return Kind.HISTORY
        return Refusal.NEEDS_COVERS


def takes_file_row(reports: Reports, row: ParsedTransaction) -> bool:
    """Whether a row of a saved manual file may be in the account on its day, by what the preview
    asks of such a file. A correction isn't refused after the latest report or between two, as a
    batch's row is."""
    if not row.raw_action.startswith(CORRECTION_ACTION):
        return reports.decide(row.value_date) is Kind.HISTORY
    start = reports.official_start
    return (
        start is not None
        and row.value_date >= start
        and reports.decide(row.value_date) is not Refusal.IN_REPORT
    )


def reports_of(session: Session, account: Account, covers: tuple[date, date] | None) -> Reports:
    official: list[tuple[date, date]] = []
    manual = [covers] if covers else []
    for version, start, end in session.execute(
        select(Import.parser_version, Import.period_from, Import.period_to).where(
            Import.account_id == account.id,
            Import.report_kind == ReportKind.TRANSACTIONS,
            Import.status == ImportStatus.COMMITTED,
        )
    ):
        if start is None or end is None:
            continue
        if version in COVERING_VERSIONS:
            manual.append((start, end))
        # A mortgage's file reports only the loan: a property's other rows are beside it.
        elif not ((version or "").startswith(MANUAL_PREFIX) or is_mortgage(version)):
            official.append((start, end))
    return Reports(
        tuple(official),
        tuple(manual),
        states_balances=account.institution.is_pension,
        is_property=account.account_kind is AccountKind.PROPERTY,
    )


def answers(imp: Import) -> dict[str, Any]:
    return dict((imp.summary_json or {}).get(ADDED) or {})


def is_removed(imp: Import) -> bool:
    return bool(answers(imp).get(REMOVED))


def batches(session: Session, account_id: int) -> list[Import]:
    """The account's saved batches, oldest first."""
    return list(
        session.scalars(
            select(Import)
            .where(
                Import.account_id == account_id,
                Import.status == ImportStatus.COMMITTED,
                Import.parser_version == ADDED_VERSION,
            )
            .order_by(Import.id)
        )
    )


def files(session: Session, account_id: int) -> list[Import]:
    """The account's saved manual files, oldest first."""
    return list(
        session.scalars(
            select(Import)
            .where(
                Import.account_id == account_id,
                Import.status == ImportStatus.COMMITTED,
                Import.parser_version.in_(FILE_VERSIONS),
            )
            .order_by(Import.id)
        )
    )


def files_in_force(session: Session, account_id: int, day: date) -> list[Import]:
    """The account's saved manual files whose rows of that day none saved later replaced: at most
    one of each kind. A corrections file replaces all the corrections before it, a history file the
    history of the days it covers."""
    latest: dict[str | None, Import] = {}
    for imp in sorted(files(session, account_id), key=commit_order):
        assert imp.period_from is not None and imp.period_to is not None
        if imp.parser_version == CORRECTION_VERSION or imp.period_from <= day <= imp.period_to:
            latest[imp.parser_version] = imp
    return list(latest.values())


def needing(session: Session, imp: Import) -> list[tuple[Import, int]]:
    """The other batches with history rows on days that only this one's period covers, and how
    many rows each."""
    if imp.period_from is None or imp.period_to is None or imp.account_id is None:
        return []
    account = session.get_one(Account, imp.account_id)
    covered = list(reports_of(session, account, None).manual)
    covered.remove((imp.period_from, imp.period_to))
    out = []
    for other in batches(session, imp.account_id):
        if other.id == imp.id:
            continue
        days = session.scalars(
            select(Transaction.value_date).where(
                Transaction.import_id == other.id,
                Transaction.value_date.between(imp.period_from, imp.period_to),
                Transaction.raw_action.startswith(HISTORY_ACTION, autoescape=True),
            )
        )
        if count := sum(not any(a <= day <= b for a, b in covered) for day in days):
            out.append((other, count))
    return out


def end_unneeded(session: Session, account_id: int) -> None:
    """A batch whose rows were removed stays for the days it covers only while other added rows need
    them. One at a time, as two may cover the same days."""
    for imp in batches(session, account_id):
        if is_removed(imp) and not needing(session, imp):
            imp.status = ImportStatus.DISCARDED
            session.flush()


def not_added() -> ColumnElement[bool]:
    """Every stored row but the added ones, which no other manual input replaces."""
    return or_(
        Transaction.external_id.is_(None),
        ~Transaction.external_id.startswith(ID_PREFIX, autoescape=True),
    )
