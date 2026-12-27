"""The import flow: stage → (assign account, period, map actions) → preview → commit.

Nothing reaches `transactions` or snapshots before `commit`. Every step re-parses the stored raw
file through `parse_file` (parse → classify with the current mappings → finalize), so mapping
an action and re-running always applies every parser check. See docs/plan/06-import-pipeline.md,
"Import pipeline". Which security each row goes to is in ingest/matching.py.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from tik.access import lock_portfolio
from tik.analytics.market import Market, MarketError
from tik.analytics.property_value import (
    FOR_PURCHASE,
    Home,
    cash_moved,
    fits_currency,
    load_home,
)
from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import (
    AccountKind,
    CashModel,
    CashSource,
    ClaimField,
    ClaimStatus,
    CurrencySource,
    ImportStatus,
    Institution,
    KindSource,
    MappingCondition,
    PriceUnit,
    PropertyItem,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    ActionMapping,
    CashSnapshot,
    HoldingsSnapshot,
    Import,
    LoanNotice,
    LoanYear,
    Portfolio,
    PropertyRow,
    Security,
    StagedTransaction,
    Transaction,
)
from tik.file_codes import FileCode
from tik.importers.added import VERSION as ADDED_VERSION
from tik.importers.added import is_added
from tik.importers.added_mortgage import is_added_mortgage, loan_key
from tik.importers.added_sales import VERSION as SALES_VERSION
from tik.importers.added_sales import read as read_sales
from tik.importers.added_values import BATCH_VERSIONS, PROPERTY_VERSIONS
from tik.importers.added_values import SUFFIX as VALUES_SUFFIX
from tik.importers.added_values import VERSION as VALUES_VERSION
from tik.importers.added_values import read as read_values
from tik.importers.base import (
    MORTGAGE_PREFIX,
    PREPARED_MORTGAGE,
    AddedBatch,
    ParsedTransaction,
    ParseError,
    ParseResult,
    PreparedMortgage,
    ReportFile,
    SecurityRef,
    Statement,
    UnreadReportError,
    bank_account_key,
    is_mortgage,
)
from tik.importers.base import LoanNotice as NoticeRead
from tik.importers.detect import UnrecognizedFormatError, parse_file
from tik.importers.kraken import LOCAL_TZ
from tik.importers.manual import (
    CORRECTION_ACTION,
    CORRECTION_VERSION,
    HISTORY_ACTION,
    MANUAL_PREFIX,
    unpaired_conversions,
)
from tik.importers.manual import VERSION as HISTORY_VERSION
from tik.importers.mapping import MappingRule, classify_row, matches, unknown_actions
from tik.importers.phoenix import RESTATED, TRACK_REPORTS
from tik.importers.workbook import WorkbookError
from tik.ingest import (
    account_match,
    added_checks,
    added_rows,
    added_sales,
    added_values,
    claims,
    stored_matches,
)
from tik.ingest.errors import ImportError_ as ImportError_
from tik.ingest.estimates import MATCHED, dated_rows, match_estimated_dates
from tik.ingest.fingerprint import CASH_KEY, RowIdentity, fingerprints
from tik.ingest.matching import Matching, Plan, Proposal
from tik.ingest.merge_securities import merged_currency, merged_symbol
from tik.ingest.queue import mark_previews_due, release_raw
from tik.ingest.raw_store import raw_store, sha256_hex
from tik.ingest.window_replace import Diff, Keyed, diff, in_window
from tik.notes import Note
from tik.properties import EARLIEST
from tik.reconcile.chains import Step
from tik.reconcile.coverage import Window, segments
from tik.reconcile.freshness import local_today
from tik.reconcile.quiet import MAX_DAYS
from tik.reconcile.track_estimate import TRACK_ACTIONS, derive_track_estimates
from tik.reconcile.transfers import DERIVED_ARRIVAL, clear_outcome, remove_derived
from tik.reconcile.typed_rows import (
    TYPED_ACTIONS,
    costs_of,
    derive_typed_rows,
    payments_of,
    stated_by_file,
)
from tik.reconcile.unreported import (
    COMMITTED_SEQ,
    UNREPORTED_PARSER,
    derive_unreported,
    live_reports,
)
from tik.text import normalize_text, plain_name

USER_PRIORITY = 10  # a user's mapping wins over seed rows (priority 0)
GAP_PRIORITY = -1  # one that only fills in what no seed row knows (`_answer_scopes`)
SIGN_CONDITIONS = (MappingCondition.AMOUNT_POSITIVE, MappingCondition.AMOUNT_NEGATIVE)


EXPORT_LAG = timedelta(days=7)  # a last row this close to the upload: exported to that day
STALE_AFTER = timedelta(days=7)  # a staged import nobody finished is discarded after this
LONG_BEFORE = timedelta(days=365)  # a cost paid so long before the purchase: a wrong year?
ADDED_STALE_AFTER = timedelta(days=30)  # a batch an assistant prepared, see `stale_after`


MAPPING_KEY_BYTES = 1200  # each of a mapping's action and escaped description, in UTF-8


class AlreadyImportedError(ImportError_):
    """The same file was imported already. `restored`: its copy in the raw store was missing and
    this upload put it back."""

    def __init__(self, message: str, restored: bool = False) -> None:
        super().__init__(message)
        self.restored = restored


class AlreadyWaitingError(ImportError_):
    """The same file is already staged in the portfolio, waiting to be saved: `import_id`, the
    copy that stays (it may hold answers the user gave)."""

    def __init__(self, message: str, import_id: int) -> None:
        super().__init__(message)
        self.import_id = import_id


class ReplacedError(ImportError_):
    """A refresh whose earlier import a newer one replaced while it was staged."""


class RowsDontFitError(ImportError_):
    """The file's rows don't fit the account or the period it was given. `note` says why, and
    `unknown` is what the file has left to ask besides (its unknown actions)."""

    def __init__(self, note: Note, unknown: list[tuple[str, str | None]]) -> None:
        super().__init__(note)
        self.note, self.unknown = note, unknown


class SecurityTwiceError(ImportError_):
    """A holdings report has two rows of one security."""

    def __init__(self, name: str, security_id: int) -> None:
        super().__init__(_twice_note(name, security_id))
        self.name, self.security_id = name, security_id


class PreviewChangedError(ImportError_):
    """It would change a security for every holder, which the preview that was approved didn't
    say."""


# What a file imported again keeps from its first import: what the user gave it.
REFRESH_KEEPS = ("period_source", "row_dates", added_rows.ADDED)
FETCHED = "fetched"  # in summary_json: "kraken" / "ibkr" for a report tik fetched itself
FETCHED_BY = "fetched_by"  # hosted: the id of the user whose keys fetched it
RAW_RESTORED = "raw_restored"  # an upload put back a missing raw copy of an imported file
CREATED_ACCOUNT = "created_account_id"  # in summary_json: the account made for this file
# In summary_json: the account whose number this file set, and the number it had before.
NUMBER_BEFORE = "number_before"
MORTGAGE_KEYS = "mortgage_keys"  # in summary_json: whose mortgage the file is of
# In summary_json of an assistant's: what of it a document that a person removed since had replaced.
MORTGAGE_DROPPED = "mortgage_dropped"
MORTGAGE_NOTICE = "mortgage_notice"  # in summary_json: a notice's month and its interest


# Defaults when an account is created from a file.
ACCOUNT_DEFAULTS: dict[Institution, tuple[AccountKind | None, CashModel, str]] = {
    Institution.OTSAR: (AccountKind.BANK_SECURITIES, CashModel.OUTSIDE, "ILS"),
    Institution.EXCELLENCE: (AccountKind.BROKERAGE, CashModel.INSIDE, "ILS"),
    # Spark offers provident funds, study funds and ordinary taxable accounts: the user says.
    Institution.SPARK: (None, CashModel.INSIDE, "ILS"),
    Institution.KRAKEN: (AccountKind.CRYPTO, CashModel.INSIDE, "USD"),
    Institution.PHOENIX: (AccountKind.PENSION, CashModel.INSIDE, "ILS"),
    Institution.IBKR: (AccountKind.BROKERAGE, CashModel.INSIDE, "USD"),
    Institution.CLAL: (AccountKind.PENSION, CashModel.INSIDE, "ILS"),
}


# Warnings that say a commit changes what other portfolios see (an admin's import).
FOR_ALL_NOTES = {
    "security_changes_for_all",
    "securities_merge_for_all",
    "merge_changes_for_all",
}
# And those of what a person picked, and of dividends that move: a commit whose preview didn't say
# them is shown again.
UNSEEN_REFUSED = FOR_ALL_NOTES | {"currency_replaced", "kind_replaced", "dividends_move"}

# Warnings that say a commit rewrites something stored that the diff doesn't show: rows typed by
# hand, a currency or a kind picked by hand, the next report's restated opening, a fact or a merge
# that also changes what other portfolios see (an admin's import: committing it confirms that).
REPLACING_NOTES = FOR_ALL_NOTES | {
    "dividends_move",
    "corrections_replaced_by_report",
    "currency_replaced",
    "kind_replaced",
    "next_restated",
    "next_restatement_goes",
}
# Warnings that only tell of another file, and change nothing this one does: one that came after the
# preview was seen is no reason to ask again.
ONLY_TOLD = {"mortgage_notice_added"}


@dataclass(frozen=True)
class Estimated:
    """A row the report gives only a period for (a pension's transfer), dated by an estimate the
    portfolio may replace: its day, and why ("first deposit", "mid-period")."""

    file_row_index: int
    raw_action: str
    amount: Decimal
    within: tuple[date, date]
    day: date
    basis: str


@dataclass
class Preview:
    import_id: int
    institution: Institution
    report_kind: ReportKind
    account_id: int | None
    period: tuple[date, date] | None
    as_of: date | None
    unknown_actions: list[tuple[str, str | None]]
    warnings: list[Note]
    matches: list[account_match.Match] = field(default_factory=list)
    diff: Diff[Transaction, ParsedTransaction] | None = None
    holdings_replaced: int = 0
    holdings_new: int = 0
    cash_replaced: int = 0  # cash the account already has reported for that day
    conflicts: list[Note] = field(default_factory=list)
    estimated: list[Estimated] = field(default_factory=list)
    account_name: str | None = None  # the file's own name for a new account
    redated: int = 0  # after commit: rows whose date matching moved (ingest/estimates.py)
    added: bool = False  # a batch an assistant prepared: with no `covers` it has no period to set
    batch: AddedBatch | None = None  # what the batch says beside its rows ...
    # ... and what is checked while it waits; of a manual file, only its rows beside added ones
    check: added_checks.BatchCheck | None = None
    values: added_values.ValueCheck | None = None  # of a batch of a property's values instead
    sales: added_sales.SalesCheck | None = None  # or of similar homes' sales
    mortgage: PreparedMortgage | None = None  # or a mortgage's document

    @property
    def blockers(self) -> list[str]:
        out: list[str] = [*self.conflicts]
        if self.account_id is None:
            out.append("assign an account")
        if self.report_kind is ReportKind.TRANSACTIONS and self.period is None and not self.added:
            out.append("set the period")
        if self.report_kind is ReportKind.HOLDINGS and self.as_of is None:
            out.append("set the holdings date (as_of)")
        if self.unknown_actions:
            out.append("map the unknown actions")
        return out

    @property
    def replaces_rows(self) -> bool:
        """Whether committing removes or rewrites something already stored: rows (a corrected field
        too), the holdings or cash of the same day, or what a warning in REPLACING_NOTES names."""
        d = self.diff
        return (
            (d is not None and bool(d.removed or d.changed or d.refreshed))
            or self.holdings_replaced > 0
            or self.cash_replaced > 0
            or any(w.code in REPLACING_NOTES for w in self.warnings)
        )

    @property
    def token(self) -> str:
        """What this preview says the file does, for `still_as_seen`: a digest of where it goes and
        the rows it holds (new or already stored alike), then one of each warning."""
        d = self.diff
        rows = (
            []
            if d is None
            else [*d.added, *(new for _, new in (*d.changed, *d.refreshed, *d.unchanged))]
        )
        content = [
            [self.account_id, self.period, self.as_of, self.holdings_new],
            # An added row's fingerprint doesn't say whether it is history or a correction.
            sorted(
                [k.fingerprint, k.identity.type, *([k.identity.raw_action] if self.added else [])]
                for k in rows
            ),
        ]
        if self.values is not None:
            content.append(
                [[n, v.day, v.amount, v.kind, v.month_only] for n, v in self.values.kept]
            )
        if self.sales is not None and (made := self.sales.comparison) is not None:
            content.append(
                [self.sales.counted, made.amount, made.low, made.high, [c.key for c in made.checks]]
            )
        return ".".join([_digest(content), *sorted({_digest([w.code, w]) for w in self.warnings})])

    def changes_unseen(self, token: str) -> bool:
        """Whether it would change a security for every holder, or a kind or currency the user
        picked, or move dividends, which the preview with this token didn't say (someone has
        imported something, or the user has answered, since)."""
        seen = set(token.split(".")[1:])
        return any(
            w.code in UNSEEN_REFUSED and _digest([w.code, w]) not in seen for w in self.warnings
        )

    def still_as_seen(self, token: str) -> bool:
        """Whether the file does what the preview with this token said: the same rows to the same
        place, with no warning that wasn't shown (but for ONLY_TOLD). One that is gone, or rows
        another file has added meanwhile, don't matter."""
        seen_content, *seen = token.split(".")
        content = self.token.split(".")[0]
        warnings = {_digest([w.code, w]) for w in self.warnings if w.code not in ONLY_TOLD}
        return content == seen_content and warnings <= set(seen)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, default=str).encode()).hexdigest()[:16]


def _is_priced_trade(row: ParsedTransaction) -> bool:
    return row.type in (TransactionType.BUY, TransactionType.SELL) and row.price is not None


def mapping_rules(session: Session, portfolio_id: int) -> list[MappingRule]:
    """The rules for one portfolio's imports: the seed rows and that portfolio's own, never
    another's. Its own row outranks the seed row with the same key (`USER_PRIORITY`)."""
    return _rules(
        session,
        ActionMapping.portfolio_id.is_(None) | (ActionMapping.portfolio_id == portfolio_id),
    )


def _rules(session: Session, which: ColumnElement[bool]) -> list[MappingRule]:
    m = ActionMapping
    found = session.execute(
        select(
            m.institution,
            m.raw_action,
            m.normalized_type,
            m.condition,
            m.description_regex,
            m.priority,
        ).where(which)
    )
    return [MappingRule(*row) for row in found]


def _as_parsed(row: StagedTransaction) -> ParsedTransaction:
    """What the mapping rules look at in a staged row. Its amount has the sign the rules saw when
    it was parsed, except in Excellence files, which no sign rule ever matches."""
    return ParsedTransaction(
        file_row_index=row.file_row_index or 0,
        value_date=row.value_date,
        raw_action=row.raw_action,
        raw_description=row.raw_description,
        currency=row.currency,
        amount_ccy=row.amount_ccy,
        raw={},
        security=(
            SecurityRef(row.security_key, None, row.price_unit or PriceUnit.MAJOR)
            if row.security_key
            else None
        ),
    )


def waiting_imports(session: Session, portfolio_id: int) -> dict[int, int]:
    """Per account, how many staged files wait for an answer (`held_files`)."""
    return dict(Counter(held_files(session, portfolio_id).values()))


def held_files(session: Session, portfolio_id: int) -> dict[int, int]:
    """The staged files waiting for an answer, each with its account: an action no rule knows now.
    Stored rows stay UNKNOWN until their file is staged again, so each is looked up again: a later
    release's seed rows, or an answer given for another file, may know it by now."""
    unknown = session.execute(
        select(Import, StagedTransaction)
        .join(StagedTransaction, StagedTransaction.import_id == Import.id)
        .where(
            Import.portfolio_id == portfolio_id,
            Import.status == ImportStatus.STAGED,
            Import.account_id.is_not(None),
            StagedTransaction.type == TransactionType.UNKNOWN,
        )
    ).all()
    rules = mapping_rules(session, portfolio_id) if unknown else []
    return {
        imp.id: imp.account_id
        for imp, row in unknown
        if imp.account_id is not None
        and (
            imp.institution is None
            or classify_row(rules, imp.institution, _as_parsed(row)) is TransactionType.UNKNOWN
        )
    }


class PeriodBasis(StrEnum):
    """How a suggested period's dates were chosen (the API's `period_basis`)."""

    ROWS = "rows"  # the first row to the last
    UPLOAD = "upload"  # the first row to the day the file was uploaded
    CONTINUES = "continues"  # from the day after what the account already covers


def suggest_period(
    first: date, last: date, uploaded: date, covered_to: date | None
) -> tuple[date, date, PeriodBasis]:
    """The period of a file that doesn't state it, from its first and last rows: never much more
    than they show, as confirming it says the file is complete for all of it. It ends on the
    upload day when the last row is at most a week before it (an export usually runs to the day
    it is made), and starts right after `covered_to`, the account's latest committed period,
    when the first row comes soon enough after that."""
    start, end, basis = first, last, PeriodBasis.ROWS
    if last < uploaded <= last + EXPORT_LAG:
        end, basis = uploaded, PeriodBasis.UPLOAD
    if covered_to is not None:
        following = covered_to + timedelta(days=1)
        if following < first <= following + timedelta(days=MAX_DAYS):
            start, basis = following, PeriodBasis.CONTINUES
    return start, end, basis


def _restated_gap(
    opening: Decimal, rounded: bool, previous_closing: Decimal, previous_rounded: bool
) -> Decimal | None:
    """How far a report's opening is from the previous report's closing, when beyond their
    rounding (₪1 when either is rounded): the restated amount."""
    gap = opening - previous_closing
    return gap if abs(gap) > (1 if rounded or previous_rounded else 0) else None


def _has_snapshot(result: ParseResult) -> bool:
    """A transactions report that also states the positions and cash at its end (Interactive
    Brokers' Flex report): committing it records them as a holdings snapshot on its date."""
    return result.report_kind is ReportKind.TRANSACTIONS and bool(
        result.holdings or [c for c in result.cash if not c.display_only]
    )


def _statement_json(result: ParseResult) -> Any:
    """The balances a report states, for account matching and health; with a restated opening,
    the previous report's closing (the row books the difference) and the opening as stated. A
    report that restates its opening with no report right before it also keeps the opening it
    prints before the adjustment, for the unreported period (reconcile/unreported.py)."""
    statement = result.statement
    if statement is None:
        return None
    stated_opening = next(
        (
            Decimal(str(r.raw["stated_opening"]))
            for r in result.transactions
            if r.raw_action == RESTATED and "stated_opening" in r.raw
        ),
        None,
    )
    out = {
        "opening": format(statement.opening, "f"),
        "closing": format(statement.closing, "f"),
        "rounded": statement.rounded,
    }
    if stated_opening is not None:
        out["stated_opening"] = format(stated_opening, "f")
    if statement.printed_opening is not None:
        out["printed_opening"] = format(statement.printed_opening, "f")
    return out


class ImportService(Matching):
    def __init__(
        self,
        session: Session,
        settings: Settings,
        portfolio_id: int,
        today: date | None = None,
        *,
        admin: bool = False,
        holders: dict[int, set[int]] | None = None,
        were_on: dict[int, set[claims.RowOn]] | None = None,
    ):
        """`today`: the upload day of the files it suggests a period for, instead of each one's
        own (tests). The rest: `Matching`."""
        super().__init__(session, portfolio_id, admin=admin, holders=holders, were_on=were_on)
        self.settings = settings
        self.raw = raw_store(settings)
        self.today = today
        self._replaying: int | None = None  # the import a rebuild is committing again

    # --- helpers -------------------------------------------------------------------------------

    def _import(self, import_id: int) -> Import:
        imp = self.session.get(Import, import_id)
        if imp is None or imp.portfolio_id != self.portfolio_id:
            raise ImportError_(f"import {import_id} not found")
        if imp.status is not ImportStatus.STAGED:
            raise ImportError_(f"import {import_id} is {imp.status.value}, not staged")
        return imp

    def _account(self, account_id: int) -> Account:
        account = self.session.get(Account, account_id)
        if account is None or account.portfolio_id != self.portfolio_id:
            raise ImportError_(f"account {account_id} not found")
        return account

    def _parse(self, imp: Import, *, dated: bool = True) -> ParseResult:
        """The file parsed again, with the days the user gave to rows it dates only by period
        (unless `dated` is False)."""
        file = ReportFile(imp.file_name, self.raw.get(imp.raw_path))
        result = parse_file(file, mapping_rules(self.session, self.portfolio_id))
        for row in result.transactions:
            ref = row.security
            if ref is not None and ref.currency_stated and not _is_priced_trade(row):
                # A fee, tax or dividend row states the currency it was paid in, which isn't
                # necessarily the security's own: only a priced trade does.
                row.security = replace(ref, currency_stated=False)
        given = (self._summary(imp).get("row_dates") or {}) if dated else {}
        moved = False
        for row in result.transactions:
            day = given.get(str(row.file_row_index))
            if row.date_range is not None and day is not None:
                row.value_date = date.fromisoformat(day)
                row.date_range = None
                row.raw["date_basis"] = "owner"
                moved = True
        if moved:
            result.transactions.sort(key=lambda t: (t.value_date, t.file_row_index))
        self._restate(imp, result)
        self._as_answered(imp, result)
        if self._replaying is not None and self._replaying == imp.id:
            self._leave_out_inside_reports(imp, result)
        if result.prepared is not None and imp.account_id is not None:
            self._as_known(imp.account_id, result)
            if self._replaying == imp.id:
                self._leave_out_replaced(imp, result)
        return result

    def _inside_reports(
        self, account_id: int, result: ParseResult
    ) -> list[tuple[Import, list[ParsedTransaction]]]:
        """The file's rows inside a period whose balances a committed report of the account
        states, by that report."""
        found = []
        for report in live_reports(self.session, account_id):
            assert report.period_from and report.period_to
            inside = [
                r
                for r in result.transactions
                if report.period_from <= r.value_date <= report.period_to
            ]
            if inside:
                found.append((report, inside))
        return found

    def _leave_out_inside_reports(self, imp: Import, result: ParseResult) -> None:
        """A corrections file saved before `corrections_inside_report` existed can have rows
        inside a report's period. A rebuild leaves them out, as saving the report after the file
        does: its own figures already hold them."""
        if imp.parser_version != CORRECTION_VERSION or imp.account_id is None:
            return
        out = {id(r) for _, rows in self._inside_reports(imp.account_id, result) for r in rows}
        result.transactions = [r for r in result.transactions if id(r) not in out]

    def _as_answered(self, imp: Import, result: ParseResult) -> None:
        """A batch's rows as answered: without those left out, each as history or a correction.
        A saved batch recorded which; until then each row's day says it (a row that can't be added
        there stays history: the preview refuses it). A manual file goes only without the rows
        left out as the same as an added one."""
        given = added_rows.answers(imp)
        left_out = set(given.get(added_rows.LEFT_OUT) or ())
        if result.added is None:
            if left_out and imp.parser_version in added_rows.FILE_VERSIONS:
                out = [t for t in result.transactions if t.file_row_index in left_out]
                result.left_out = out
                result.transactions = [
                    t for t in result.transactions if t.file_row_index not in left_out
                ]
            return
        result.added.left_out = [t for t in result.transactions if t.file_row_index in left_out]
        result.transactions = [t for t in result.transactions if t.file_row_index not in left_out]
        result.added.unclear = [u for u in result.added.unclear if u.file_row_index not in left_out]
        saved: dict[str, str] = given.get(added_rows.KINDS) or {}
        reports = None if added_rows.KINDS in given else self._reports(imp, result)
        for row in result.transactions:
            if reports is None:
                kind = added_rows.Kind(saved[str(row.file_row_index)])
            else:
                decided = reports.decide(row.value_date)
                kind = decided if isinstance(decided, added_rows.Kind) else added_rows.Kind.HISTORY
            action = row.raw_action.removeprefix(HISTORY_ACTION)
            row.raw_action = f"{added_rows.PREFIXES[kind]}{action}"

    def _reports(self, imp: Import, result: ParseResult) -> added_rows.Reports:
        assert imp.account_id is not None  # a batch names its account
        covers = (
            (result.period_from, result.period_to)
            if result.period_from and result.period_to
            else None
        )
        return added_rows.reports_of(self.session, self._account(imp.account_id), covers)

    def _live_statements(self, account_id: int, **period: date) -> list[Import]:
        """The account's committed reports that state balances and weren't replaced, with the
        given period_from/period_to."""
        return [
            report
            for report in live_reports(self.session, account_id)
            if all(getattr(report, name) == day for name, day in period.items())
        ]

    def _previous_closing(self, imp: Import, day: date) -> tuple[Decimal, bool] | None:
        """The closing balance the account's report ending on `day` states (one that
        wasn't replaced; an exact one first), and whether it is rounded."""
        assert imp.account_id is not None
        found = [
            (Decimal(stated["closing"]), bool(stated["rounded"]))
            for other in self._live_statements(imp.account_id, period_to=day)
            if other.id != imp.id and (stated := (other.summary_json or {})["statement"])
        ]
        return min(found, key=lambda f: f[1]) if found else None

    def _restate(self, imp: Import, result: ParseResult) -> None:
        """A report that starts its period away from the closing the account's previous report
        states: the fund restated the balance in between. Book the difference as a row at the
        period's start (money in or out, labelled), so the reports chain; the stated opening is
        kept in the row and the summary."""
        statement = result.statement
        if imp.account_id is None or statement is None or result.period_from is None:
            return
        previous = self._previous_closing(imp, result.period_from - timedelta(days=1))
        if previous is None:
            return
        closing, rounded = previous
        gap = _restated_gap(statement.opening, statement.rounded, closing, rounded)
        if gap is None:
            return
        row = ParsedTransaction(
            file_row_index=-1,
            value_date=result.period_from,
            raw_action=RESTATED,
            currency="ILS",
            amount_ccy=gap,
            amount_ils=gap,
            raw={
                "label": RESTATED,
                "basis": "restated opening",
                "previous_closing": format(closing, "f"),
                "stated_opening": format(statement.opening, "f"),
            },
        )
        assert result.institution is not None
        row.type = classify_row(
            mapping_rules(self.session, self.portfolio_id), result.institution, row
        )
        result.transactions.insert(0, row)
        result.statement = Statement(closing, statement.closing, statement.rounded)
        where = "below" if gap < 0 else "above"
        result.warnings.append(
            Note(
                "statement_restated",
                f"starts {result.period_from:%d/%m/%Y} ₪{abs(gap):,} {where} the previous "
                f"report's closing: the fund restated it (an overpaid deposit refunded, say); "
                f"booked as money {'out' if gap < 0 else 'in'} on that day",
                date=result.period_from,
                amount=abs(gap),
                direction="out" if gap < 0 else "in",
            )
        )

    def _ensure_number_free(self, institution: Institution, number: str) -> None:
        holder = self.session.scalar(
            select(Account).where(
                Account.portfolio_id == self.portfolio_id,
                Account.institution == institution,
                Account.external_account_no == number,
            )
        )
        if holder is not None:  # another portfolio's number is none of this one's business
            raise ImportError_(f"account number {number} belongs to your account {holder.id}")

    def _take_number(self, imp: Import, account: Account, number: str) -> None:
        """The account gets the file's number, until the file is discarded or given another."""
        self._ensure_number_free(account.institution, number)
        before = {"account_id": account.id, "number": account.external_account_no}
        imp.summary_json = {**self._summary(imp), NUMBER_BEFORE: before}
        account.external_account_no = number
        # The other files with this number, which asked too, have their account now.
        mark_previews_due(self.session, self.portfolio_id, accountless=True, except_id=imp.id)

    def _takes_number(self, imp: Import, account: Account) -> bool:
        """Whether the account chosen for the file gets the number it states: it has none, or a
        typed one like it."""
        number = self._summary(imp).get("external_account_no")
        has = account.external_account_no
        if not number or has == number:
            return False
        typed = (imp.parser_version or "").startswith(MANUAL_PREFIX)
        return has is None or (
            not typed and account_match.may_take_number(self.session, account, number)
        )

    def _same_number(self, imp: Import, account_id: int) -> list[Import]:
        """The account's other files, waiting or saved, that state this file's number."""
        number = self._summary(imp).get("external_account_no")
        return [
            i
            for i in self.session.scalars(
                select(Import)
                .where(
                    Import.account_id == account_id,
                    Import.id != imp.id,
                    Import.status != ImportStatus.DISCARDED,
                )
                .order_by(Import.id)
            )
            if self._summary(i).get("external_account_no") == number
        ]

    def _number_moves_from(self, imp: Import) -> list[Import]:
        """The other waiting files that go with this one when it leaves an account that got its
        number from one of them: a number is of one account, so none could move alone. This file
        then holds what the account had before. None go once a file with the number is saved, or
        is being saved: the number stays then."""
        if imp.account_id is None:
            return []
        others = self._same_number(imp, imp.account_id)
        if any(i.status is not ImportStatus.STAGED or i.commit_run_id is not None for i in others):
            return []
        if NUMBER_BEFORE not in self._summary(imp):
            holder = next((i for i in others if NUMBER_BEFORE in self._summary(i)), None)
            if holder is None:  # the account's own number, which no answer gave it
                return []
            summary = self._summary(holder)
            imp.summary_json = {**self._summary(imp), NUMBER_BEFORE: summary.pop(NUMBER_BEFORE)}
            holder.summary_json = summary
        return others

    def _release_number(self, imp: Import) -> None:
        """Put back the number an account had before this file set it, or a wrong answer would
        send every later report with it there. While other files of the account state it, it stays,
        and the last of those that wait puts it back."""
        summary = self._summary(imp)
        before = summary.pop(NUMBER_BEFORE, None)
        if before is None:
            return
        imp.summary_json = summary
        number = summary.get("external_account_no")
        account = self.session.get(Account, before["account_id"])
        if account is None or account.external_account_no != number:
            return
        others = self._same_number(imp, account.id)
        if others:
            if all(i.status is ImportStatus.STAGED for i in others):
                others[0].summary_json = {**self._summary(others[0]), NUMBER_BEFORE: before}
            return
        old = before["number"]
        taken = old is not None and self.session.scalar(
            select(Account.id).where(
                Account.portfolio_id == self.portfolio_id,
                Account.institution == account.institution,
                Account.external_account_no == old,
            )
        )
        account.external_account_no = None if taken else old
        self.session.flush()
        mark_previews_due(self.session, self.portfolio_id, accountless=True, except_id=imp.id)

    def _summary(self, imp: Import) -> dict[str, Any]:
        return dict(imp.summary_json or {})

    def _period(self, imp: Import) -> tuple[date, date] | None:
        if imp.period_from and imp.period_to:
            return imp.period_from, imp.period_to
        return None

    # --- steps ---------------------------------------------------------------------------------

    def _reads_differently(self, done: Import) -> bool:
        """Whether a committed transactions file, read again as tik reads it now (after an
        importer fix, say), would change the account's rows: then importing it again refreshes
        them rather than being refused as a duplicate. With the period, account and dates the
        user gave it the first time. Only while its period's rows are still its own: a newer
        import that replaced it isn't undone by importing the old file again. Changes to a
        row's raw data alone don't count (the diff doesn't compare it)."""
        d = self._reread(done)
        if d is None or _replaced(done, d):
            return False
        if self._lost_its_same(done):
            return True
        return bool(d.added or d.removed or d.changed or d.refreshed)

    def _lost_its_same(self, done: Import) -> bool:
        """Whether a saved manual file left a row out as the same as an added one that is gone
        since, with no report or later file for its day: then it can be imported again, to keep
        the row."""
        same = set((added_rows.answers(done).get(added_rows.SAME) or {}).values())
        if done.parser_version not in added_rows.FILE_VERSIONS or not same:
            return False
        assert done.account_id is not None
        there = set(
            self.session.scalars(
                select(Transaction.fingerprint).where(
                    Transaction.account_id == done.account_id, Transaction.fingerprint.in_(same)
                )
            )
        )
        given: dict[str, str] = added_rows.answers(done)[added_rows.SAME]
        result = self._parse(done)
        reports = self._reports(done, result)
        return any(
            given[str(row.file_row_index)] not in there
            and added_rows.takes_file_row(reports, row)
            and done in added_rows.files_in_force(self.session, done.account_id, row.value_date)
            for row in result.left_out
        )

    def _restore_raw(self, done: Import, data: bytes) -> bool:
        """Put back the raw file of a committed import whose copy is missing from the raw store,
        from the same bytes uploaded again (a rebuild needs it). Nothing is imported again."""
        key = done.raw_path
        if not key or self.raw.has(key) or not key.startswith(done.file_sha256):
            return False
        return self.raw.put(data, key.removeprefix(done.file_sha256)) == key

    def _reread(self, done: Import) -> Diff[Transaction, ParsedTransaction] | None:
        """A committed transactions file read again and diffed against its period; None when it
        isn't one, or can't be read now or its rows fall outside its stored period. Also for a
        batch of added rows: its rows left out, or that a report replaced, would look like ones
        it reads differently."""
        if (
            done.report_kind is not ReportKind.TRANSACTIONS
            or done.parser_version == ADDED_VERSION
            or done.account_id is None
            or done.period_from is None
            or done.period_to is None
        ):
            return None
        probe = Import(
            portfolio_id=self.portfolio_id,
            account_id=done.account_id,
            institution=done.institution,
            report_kind=done.report_kind,
            file_name=done.file_name,
            raw_path=done.raw_path,
            period_from=done.period_from,
            period_to=done.period_to,
            parser_version=done.parser_version,
            summary_json=done.summary_json,
        )  # not added to the session: nothing is written
        window = (
            (date.min, date.max)
            if done.parser_version == CORRECTION_VERSION
            else (done.period_from, done.period_to)
        )
        plan, recorded = self._plan, self._recorded
        try:
            result = self._parse(probe)
            self._decide(probe, result, before=done.id)  # each name where the import has it
            return self._diff(done.account_id, result, *window)
        except Exception:  # unreadable now, or rows outside its period: refused as before
            return None
        finally:
            self._plan, self._recorded = plan, recorded

    def _check_refresh(self, imp: Import) -> None:
        """A file staged to refresh an earlier import of itself must still find that import's
        rows in its period when it commits: a newer export committed since (while this file
        was held for an answer, say) replaced them, and importing the old file must not undo
        it. The same check staging made."""
        earlier = self._summary(imp).get("refreshes")
        if earlier is None:
            return
        done = self.session.get(Import, earlier)
        d = self._reread(done) if done is not None else None
        if done is None or d is None:
            raise ReplacedError(
                f"{imp.file_name}: tik can no longer read the import this file was to refresh, "
                "so it can't check that nothing newer replaced it. Discard it."
            )
        if _replaced(done, d):
            raise ReplacedError(
                f"{imp.file_name}: a newer import has replaced this file's period since it was "
                "staged; importing it again would undo that. Discard it."
            )

    def stage(
        self,
        file: ReportFile,
        fetched: str | None = None,
        fetched_by: int | None = None,
        *,
        into: Import | None = None,
        added: bool = False,
    ) -> Import:
        """Stage a file. `fetched` ("kraken"/"ibkr") marks a report tik fetched through the
        broker's API: the flag `ingest.fetch.fetchable` reads. `fetched_by` (hosted) is the user
        whose keys fetched it: only they may fetch that account again. `into`: the row an upload
        queued (its raw file is kept already, its upload time and uploader stay): it is filled
        in and becomes staged, instead of a new row. `added`: a batch of added rows, which tik
        writes itself and an upload can't be."""
        if is_added(file) is not added or is_added_mortgage(file):
            raise UnrecognizedFormatError(f"unrecognized format: {file.name}")
        sha = sha256_hex(file.data)
        result: ParseResult | None = None
        waiting = self.session.scalar(
            select(Import)
            .where(
                Import.portfolio_id == self.portfolio_id,
                Import.file_sha256 == sha,
                Import.status == ImportStatus.STAGED,
                *([] if into is None else [Import.id != into.id]),
            )
            .order_by(Import.id.desc())
            .limit(1)
        )
        replaces: Import | None = None
        if waiting is not None:
            # Already waiting to be saved: the older copy stays, as it may hold answers. Unless
            # these bytes name a later period (Kraken's fetch): that copy is then replaced, as a
            # committed one is extended below.
            with contextlib.suppress(ParseError, UnrecognizedFormatError, WorkbookError):
                result = parse_file(file, mapping_rules(self.session, self.portfolio_id))
            later = (
                result is not None
                and result.period_to is not None
                and waiting.period_to is not None
                and result.period_to > waiting.period_to
            )
            if not later:
                raise AlreadyWaitingError(
                    f"{file.name}: already waiting to be saved (import {waiting.id})", waiting.id
                )
            with contextlib.suppress(ImportError_):  # being saved: the new copy extends it then
                self.discard(waiting.id)
                replaces = waiting
                self._say_ended(waiting, "replaced")
        done = self.session.scalar(
            select(Import)
            .where(
                Import.portfolio_id == self.portfolio_id,
                Import.file_sha256 == sha,
                Import.status == ImportStatus.COMMITTED,
            )
            .order_by(Import.id.desc())
            .limit(1)
        )
        if done is not None and added_rows.is_removed(done):
            done = None  # its rows were removed: sent again, it is a new batch
        extends = False
        if done is not None:
            # The same bytes with a later period (Kraken's fetch names its period only in the
            # file name): nothing new, but the account is now checked through that day, so it
            # is staged as a no-op and committing records the longer period. A file that can't
            # be read any more can't extend anything.
            if result is None:
                with contextlib.suppress(ParseError, UnrecognizedFormatError, WorkbookError):
                    result = parse_file(file, mapping_rules(self.session, self.portfolio_id))
            extends = (
                result is not None
                and result.period_to is not None
                and done.period_to is not None
                and result.period_to > done.period_to
            )
            if extends:
                done = None
            elif not self._reads_differently(done):
                restored = self._restore_raw(done, file.data) or bool(
                    ((into.summary_json if into is not None else None) or {}).get(RAW_RESTORED)
                )
                raise AlreadyImportedError(
                    f"{file.name}: already imported (import {done.id}), no changes"
                    + ("; the copy tik keeps of it was missing and is back" if restored else ""),
                    restored,
                )
        if result is None:
            result = parse_file(file, mapping_rules(self.session, self.portfolio_id))
        if (
            result.added is not None
            and self._account(result.added.account_id).institution is not result.institution
        ):
            raise ImportError_("that account belongs to a different institution")
        fields: dict[str, Any] = {
            "institution": result.institution,
            "report_kind": result.report_kind,
            "file_name": file.name,
            "file_sha256": sha,
            "period_from": result.period_from,
            "period_to": result.period_to,
            "as_of": result.as_of,
            "parser_version": result.parser_version,
            "status": ImportStatus.STAGED,
            "summary_json": {
                "period_source": "file" if result.period_from else None,
                "external_account_no": result.external_account_no,
                FETCHED: fetched,  # None for an upload, whatever its name
                **_sender(into),
            },
        }
        if into is None:
            imp = Import(
                portfolio_id=self.portfolio_id,
                raw_path=self.raw.put(file.data, Path(file.name).suffix),
                imported_at=datetime.now(UTC),
                **fields,
            )
        else:
            imp = into
            for name, value in fields.items():
                setattr(imp, name, value)
        if fetched_by is not None:
            imp.summary_json = {**(imp.summary_json or {}), FETCHED_BY: fetched_by}
        if extends:
            imp.summary_json = {**(imp.summary_json or {}), "extends_same_content": True}
        if result.external_account_no:
            imp.account_id = self.session.scalar(
                select(Account.id).where(
                    Account.portfolio_id == self.portfolio_id,
                    Account.institution == result.institution,
                    Account.external_account_no == result.external_account_no,
                )
            )
        if result.added is not None:
            imp.account_id = result.added.account_id
        elif result.institution is Institution.MANUAL:
            imp.account_id = self._property_named(result.account_name or "")
        elif is_mortgage(result.parser_version):
            imp.account_id = self._property_of_mortgage(mortgage_keys(result))
        carried = replaces is not None and imp.account_id is None
        if replaces is not None and imp.account_id in (None, replaces.account_id):
            # The account the replaced copy was given (or made for it) goes on with this one.
            imp.account_id = replaces.account_id
            made = (replaces.summary_json or {}).get(CREATED_ACCOUNT)
            if made is not None:
                imp.summary_json = {**(imp.summary_json or {}), CREATED_ACCOUNT: made}
        if done is not None:
            # Read differently now: the same account, period and dates as the first time.
            imp.account_id = done.account_id
            imp.period_from, imp.period_to = done.period_from, done.period_to
            given = {k: v for k, v in (done.summary_json or {}).items() if k in REFRESH_KEEPS}
            imp.summary_json = {**(imp.summary_json or {}), **given, "refreshes": done.id}
        self.session.add(imp)
        self.session.flush()
        if carried and done is None and imp.account_id is not None:
            # Discarding the replaced copy put the account's number back: this one gives it again.
            account = self._account(imp.account_id)
            if self._takes_number(imp, account):
                self._take_number(imp, account, result.external_account_no or "")
        self._as_answered(imp, result)
        self._restage(imp, result)
        self._suggest_period(imp)
        return imp

    def _properties(self) -> Sequence[Account]:
        """The portfolio's properties, for a file that only one of them can take. A portfolio with
        none has nothing to pick from."""
        homes = self.session.scalars(
            select(Account).where(
                Account.portfolio_id == self.portfolio_id,
                Account.account_kind == AccountKind.PROPERTY,
            )
        ).all()
        if not homes:
            raise UnreadReportError(
                FileCode.PROPERTY_NOT_ADDED,
                "this file is of a property, and the portfolio has none yet: add the property "
                "first",
            )
        return homes

    def _property_of_mortgage(self, keys: list[str]) -> int | None:
        """The property whose files say the same loans, or the same bank account (a notice names
        no loan); None when there is none yet, or several: the user picks, once."""
        self._properties()
        wanted = _plain_keys(keys)
        known = {
            other.account_id
            for other in self.session.scalars(
                select(Import).where(
                    Import.portfolio_id == self.portfolio_id,
                    Import.account_id.is_not(None),
                    or_(
                        and_(
                            Import.parser_version.startswith(MORTGAGE_PREFIX),
                            Import.status.in_((ImportStatus.STAGED, ImportStatus.COMMITTED)),
                        ),
                        # An assistant's pick counts once a person approved it.
                        and_(
                            Import.parser_version == PREPARED_MORTGAGE,
                            Import.status == ImportStatus.COMMITTED,
                        ),
                    ),
                )
            )
            if wanted & _plain_keys((other.summary_json or {}).get(MORTGAGE_KEYS))
        }
        return known.pop() if len(known) == 1 else None

    def _answer_alike(self, imp: Import, account_id: int) -> None:
        """The user said which property a mortgage's file is of: so are the other waiting files of
        the same loans, or of the same bank account, with those an earlier answer put on the same
        property as this one."""
        before = imp.account_id
        keys = _plain_keys(self._summary(imp).get(MORTGAGE_KEYS))
        for other in self.session.scalars(
            select(Import).where(
                Import.portfolio_id == self.portfolio_id,
                Import.id != imp.id,
                or_(Import.account_id.is_(None), Import.account_id == before),
                Import.commit_run_id.is_(None),  # one being saved is only read
                Import.parser_version.startswith(MORTGAGE_PREFIX),
                Import.status == ImportStatus.STAGED,
            )
        ).all():
            if keys & _plain_keys(self._summary(other).get(MORTGAGE_KEYS)):
                try:
                    result = self._parse(other)
                except (ParseError, OSError):  # its own trouble, said when it is looked at
                    continue
                other.account_id = account_id
                self._restage(other, result)
                mark_previews_due(self.session, self.portfolio_id, accounts=[account_id])

    def _property_named(self, name: str) -> int | None:
        """The one property of that name, for a file that names it; None when none or several
        have it: the user picks."""
        homes = self._properties()
        wanted = plain_name(name).casefold()
        named = [a.id for a in homes if plain_name(a.display_name).casefold() == wanted]
        return named[0] if len(named) == 1 else None

    def _property_conflicts(self, account: Account, result: ParseResult) -> list[Note]:
        """Why a property can't take these rows: its amounts are in its own currency, but for what
        the owner of one abroad paid in shekels (`fits_currency`), and nothing counts before the day
        it is known from."""
        out = []

        def listed(rows: list[ParsedTransaction]) -> str:
            return ", ".join(str(r.file_row_index) for r in rows)

        if is_mortgage(result.parser_version):
            if account.base_currency != "ILS":
                out.append(
                    Note(
                        "mortgage_currency",
                        "the mortgage is in shekels, and the property's amounts are all in "
                        f"{account.base_currency}: is this the right property?",
                        currency=account.base_currency,
                    )
                )
            return out  # rows from before the property's first day count in nothing
        currency = account.base_currency
        if other := [r for r in result.transactions if not fits_currency(r, currency)]:
            abroad = currency != "ILS"
            out.append(
                Note(
                    "property_currency_abroad" if abroad else "property_currency",
                    f"row(s) {listed(other)} have to be in {currency}: of this property, only "
                    "running costs, income tax, its refund and the costs of buying can be in "
                    "shekels, and only when the owner paid or received them directly"
                    if abroad
                    else f"the property's amounts are all in {currency}: convert the row(s) "
                    f"{listed(other)}",
                    currency=currency,
                    rows=listed(other),
                )
            )
        home = load_home(self.session, account)
        if home is None:
            return out
        paid = [r for r in result.transactions if r.property_item is PropertyItem.PURCHASE_PAYMENT]
        if paid and home.price is None:
            out.append(
                Note(
                    "property_payments_without_purchase",
                    f"row(s) {listed(paid)} pay a price, and the property has no purchase: enter "
                    "its purchase first",
                    rows=listed(paid),
                )
            )
        elif paid and home.price is not None:
            total = sum((r.amount_ccy for r in paid), Decimal(0))
            in_all = total + self._payments_beside(account, result)
            if total > home.price:
                out.append(
                    Note(
                        "property_payments_above_price",
                        f"the file's payments of the price come to {total:,.2f} "
                        f"{account.base_currency}, more than the price of {home.price:,.2f}: index "
                        "linkage paid on top of the contract price is a cost of buying",
                        amount=total,
                        price=home.price,
                        currency=account.base_currency,
                    )
                )
            elif in_all > home.price:
                out.append(
                    Note(
                        "property_payments_with_saved_above_price",
                        f"these payments of the price, {total:,.2f} {account.base_currency}, come "
                        f"to {in_all:,.2f} with those saved before, more than the price of "
                        f"{home.price:,.2f}: one may be saved already, and index linkage paid on "
                        "top of the contract price is a cost of buying",
                        amount=total,
                        total_amount=in_all,
                        price=home.price,
                        currency=account.base_currency,
                    )
                )
        if home.has_purchase:
            out += self._paid_too_early(home, result)
        early = [
            r
            for r in result.transactions
            if r.value_date < home.start
            and not (home.has_purchase and r.property_item in FOR_PURCHASE)
        ]
        if early:
            out.append(
                Note(
                    "property_rows_early",
                    f"the property is known from {home.start:%d/%m/%Y}, and row(s) "
                    f"{listed(early)} are before it: remove them, or correct the day "
                    "the property is known from",
                    start=home.start,
                    rows=listed(early),
                )
            )
        return out

    @staticmethod
    def _paid_too_early(home: Home, result: ParseResult) -> list[Note]:
        """What was paid for the purchase on a day no property there can have, as its form refuses
        it: a misread year, or a price in an older currency."""
        first = EARLIEST[home.country]
        found = [
            str(r.file_row_index)
            for r in result.transactions
            if r.property_item in FOR_PURCHASE and r.value_date < first
        ]
        if not found:
            return []
        rows = ", ".join(found)
        return [
            Note(
                "property_paid_too_early",
                f"row(s) {rows} are from before {first:%d/%m/%Y}, too far back for a property: "
                "correct their day, or remove them",
                earliest=first,
                rows=rows,
            )
        ]

    def _paid_early(self, account: Account, result: ParseResult) -> list[Note]:
        """That what was paid for the purchase before its day counts on that day (#458), and which
        of it is so long before that its year may be wrong."""
        home = load_home(self.session, account)
        if home is None or not home.has_purchase:
            return []
        early = [
            r
            for r in result.transactions
            if r.property_item in FOR_PURCHASE
            and EARLIEST[home.country] <= r.value_date < home.start
        ]
        long_before = [r for r in early if home.start - r.value_date > LONG_BEFORE]

        def listed(rows: list[ParsedTransaction]) -> str:
            return ", ".join(str(r.file_row_index) for r in rows)

        out = []
        if early:
            out.append(
                Note(
                    "property_paid_early",
                    f"row(s) {listed(early)} were paid before the purchase: they keep their day, "
                    f"and count on the purchase day, {home.start:%d/%m/%Y}; only the return since "
                    "the start goes by the day they were paid",
                    start=home.start,
                    rows=listed(early),
                )
            )
        if long_before:
            out.append(
                Note(
                    "property_paid_long_before",
                    f"row(s) {listed(long_before)} are from more than a year before the purchase "
                    f"({home.start:%d/%m/%Y}): check their year",
                    start=home.start,
                    rows=listed(long_before),
                )
            )
        return out

    def _payments_beside(self, account: Account, result: ParseResult) -> Decimal:
        """What the property's saved payments of its price come to, that will count beside those of
        this file: not the typed ones, nor those of a file that this one replaces. A rebuild asks
        nothing new of a file it saves again."""
        if self._replaying is not None:
            return Decimal(0)
        saved = select(Transaction.amount_ccy).where(
            Transaction.account_id == account.id,
            Transaction.property_item == PropertyItem.PURCHASE_PAYMENT,
            Transaction.raw_action.not_in(TYPED_ACTIONS),
        )
        if result.added is None and result.period_from and result.period_to:
            saved = saved.where(
                or_(
                    ~added_rows.not_added(),
                    ~Transaction.value_date.between(result.period_from, result.period_to),
                )
            )
        return sum(self.session.scalars(saved).all(), Decimal(0))

    def _typed_replaced(self, account: Account, result: ParseResult) -> list[Note]:
        """That the file's costs of buying, or its payments of the price, will count instead of all
        those typed in the property's form, unless a saved row of a file already does. Each is
        converted at the rate of the day it counts on, as in the figures. (A row in a currency the
        property can't have is a conflict of its own.)"""
        home = load_home(self.session, account)
        if home is None or not home.has_purchase:  # the typed ones count only with a purchase
            return []
        start, currency = home.start, account.base_currency
        market = Market(self.session, self.portfolio_id)
        batch = result.added is not None
        rest = (
            "If these aren't all of them, the missing ones have to be sent too"
            if batch
            else "If the file doesn't list them all, add the missing ones to it"
        )

        def replaced(item: PropertyItem, typed: list[PropertyRow]) -> tuple[Decimal, Decimal, str]:
            """What the file's come to and what the typed ones do, and both in words; nothing where
            none is replaced."""
            given = sum(
                (
                    market.convert(r.amount_ccy, r.currency, max(r.value_date, start), currency)
                    for r in result.transactions
                    if r.property_item is item and fits_currency(r, currency)
                ),
                Decimal(0),
            )
            entered = sum((r.amount for r in typed), Decimal(0))
            if not given or not entered or stated_by_file(self.session, account.id, item):
                return Decimal(0), Decimal(0), ""
            return (
                given,
                entered,
                (
                    f"{given:,.2f} {currency}, will count instead of the {entered:,.2f} {currency} "
                    f"entered with the property. {rest}"
                ),
            )

        out = []
        typed_costs = costs_of(self.session, account.id)
        try:
            given, entered, said = replaced(PropertyItem.PURCHASE_COSTS, typed_costs)
        except MarketError:  # some are in shekels, and no rate is stored for their day
            said = ""
            if typed_costs and not stated_by_file(self.session, account.id):
                out.append(
                    Note(
                        "property_costs_replaced_no_rate",
                        "the costs of buying here will count instead of those entered with the "
                        "property. What they come to isn't known yet, as an exchange rate is "
                        f"missing. {rest}",
                    )
                )
        if said:
            out.append(
                Note(
                    "added_costs_replaced" if batch else "property_costs_replaced",
                    f"the costs of buying in {'these rows' if batch else 'this file'}, {said}",
                    amount=given,
                    typed_amount=entered,
                    currency=account.base_currency,
                )
            )
        given, entered, said = replaced(
            PropertyItem.PURCHASE_PAYMENT, payments_of(self.session, account.id)
        )
        if said:
            out.append(
                Note(
                    "added_payments_replaced" if batch else "property_payments_replaced",
                    f"the payments of the price in {'these rows' if batch else 'this file'}, "
                    f"{said}",
                    amount=given,
                    typed_amount=entered,
                    currency=account.base_currency,
                )
            )
        return out

    def _manager_owed(
        self, account: Account, result: ParseResult, d: Diff[Transaction, ParsedTransaction]
    ) -> Note | None:
        """That more was paid out of a manager's cash than went in: a row is missing, or the manager
        advanced the money."""
        gone = {k.item.id for k in d.removed} | {
            old.item.id for old, _ in (*d.changed, *d.refreshed, *d.unchanged)
        }
        kept = self.session.scalars(
            select(Transaction).where(Transaction.account_id == account.id)
        ).all()
        days: dict[date, Decimal] = defaultdict(Decimal)
        rows: list[Transaction | ParsedTransaction] = [t for t in kept if t.id not in gone]
        for t in (*rows, *result.transactions):
            days[t.value_date] += cash_moved(t)
        held = Decimal(0)
        for day in sorted(days):
            held += days[day]
            if held < 0:
                return Note(
                    "property_cash_negative",
                    f"on {day:%d/%m/%Y} more has left the manager's cash than came in: "
                    f"{-held:,.2f} {account.base_currency}. Check that no rent or deposit is "
                    "missing; if the manager advanced it, all is well",
                    day=day,
                    amount=-held,
                    currency=account.base_currency,
                )
        return None

    def _suggest_period(self, imp: Import) -> None:
        """Suggest the period of a staged file that states none, until the user sets it: again
        whenever its account, or what that account already covers, changes."""
        summary = self._summary(imp)
        if (
            imp.report_kind is not ReportKind.TRANSACTIONS
            or imp.parser_version == ADDED_VERSION  # it covers only what it says it does
            or summary.get("refreshes") is not None  # keeps the period it was first given
            or (imp.period_from is not None and summary.get("period_source") != "suggested")
        ):
            return
        first, last = self.session.execute(
            select(
                func.min(StagedTransaction.value_date), func.max(StagedTransaction.value_date)
            ).where(StagedTransaction.import_id == imp.id)
        ).one()
        if first is None or last is None:
            return
        uploaded = self.today or imp.imported_at.astimezone(LOCAL_TZ).date()
        covered_to = None if imp.account_id is None else self._covered_to(imp.account_id)
        imp.period_from, imp.period_to, basis = suggest_period(first, last, uploaded, covered_to)
        imp.summary_json = {**summary, "period_source": "suggested", "period_basis": basis.value}
        self.session.flush()

    def _covered_to(self, account_id: int) -> date | None:
        """The last day of the account's latest committed transactions period (corrections only
        add rows: they cover nothing, and a batch of added rows has a period only for its
        `covers`)."""
        return self.session.scalar(
            select(func.max(Import.period_to)).where(
                Import.account_id == account_id,
                Import.report_kind == ReportKind.TRANSACTIONS,
                Import.status == ImportStatus.COMMITTED,
                Import.parser_version.is_distinct_from(CORRECTION_VERSION),
            )
        )

    def create_account(
        self,
        imp_id: int,
        display_name: str,
        account_kind: AccountKind | None = None,
        account_number: str | None = None,
    ) -> Account:
        """Create an account for this import's institution. The file's account number is used
        when it has one; otherwise an optional number the user typed (for display)."""
        imp = self._import(imp_id)
        assert imp.institution is not None
        if imp.institution is Institution.MANUAL or is_mortgage(imp.parser_version):
            raise ImportError_("a property is added with its details, not from a file")
        kind, cash_model, currency = ACCOUNT_DEFAULTS[imp.institution]
        kind = account_kind or kind
        if kind is None:
            raise ImportError_(
                "choose the account kind (gemel, gemel_lehashkaa, hishtalmut or brokerage)"
            )
        if (kind is AccountKind.PENSION) != imp.institution.is_pension:
            raise ImportError_(
                "a pension account comes from a pension fund's reports (Phoenix, Clal), and those "
                "reports make only pension accounts"
            )
        result = self._parse(imp)
        number = result.external_account_no or (account_number or "").strip() or None
        if number:
            self._ensure_number_free(imp.institution, number)
        account = Account(
            portfolio_id=self.portfolio_id,
            institution=imp.institution,
            external_account_no=number,
            display_name=display_name,
            account_kind=kind,
            cash_model=cash_model,
            base_currency=currency,
            opened_at=result.opened,
        )
        self.session.add(account)
        self.session.flush()
        # The account question of the files with no account lists this one now.
        mark_previews_due(self.session, self.portfolio_id, accountless=True, except_id=imp_id)
        self.update(imp_id, account_id=account.id)
        # Discarding the import removes an account made only for it (`drop_created_account`).
        imp.summary_json = {**(imp.summary_json or {}), CREATED_ACCOUNT: account.id}
        return account

    def update(
        self,
        imp_id: int,
        *,
        account_id: int | None = None,
        period: tuple[date, date] | None = None,
        as_of: date | None = None,
        mappings: list[tuple[str, str | None, TransactionType]] | None = None,
        row_dates: dict[int, date] | None = None,
    ) -> Import:
        """Change the account, period, holdings date, the day of rows the report dates only by
        period, or add action mappings, then re-parse."""
        imp = self._import(imp_id)
        if imp.parser_version in BATCH_VERSIONS:
            raise ImportError_("what an assistant prepared names its own account and days")
        if account_id is not None:
            account = self._account(account_id)
            if is_mortgage(imp.parser_version):
                if account.account_kind is not AccountKind.PROPERTY:
                    raise ImportError_("a mortgage's file is of a property")
                self._answer_alike(imp, account.id)
            elif account.institution is not imp.institution:
                raise ImportError_("that account belongs to a different institution")
            number = self._summary(imp).get("external_account_no")
            typed = (imp.parser_version or "").startswith(MANUAL_PREFIX)
            has = account.external_account_no
            # A typed number like the account's is let in, and changes nothing.
            alike = typed and account_match.like_number(has, number)
            takes = self._takes_number(imp, account)
            moving: list[Import] = []
            if account.id != imp.account_id:
                if takes:
                    moving = self._number_moves_from(imp)
                    for other in moving:
                        other.account_id = account.id
                    self.session.flush()
                self._release_number(imp)  # of the account it was given before
            if number and has != number and not takes and not alike:
                raise ImportError_(
                    f"the file is for account number {number}, not this account's "
                    f"{account.external_account_no}"
                )
            if takes:
                self._take_number(imp, account, number or "")
            imp.account_id = account.id
            for other in moving:
                try:
                    self._restage(other, self._parse(other))
                except (ParseError, UnrecognizedFormatError, WorkbookError, OSError):
                    raise ImportError_(
                        f"{other.file_name} has the same account number and can't be read any "
                        "more: discard it first"
                    ) from None
                self._suggest_period(other)
            if moving:
                mark_previews_due(self.session, self.portfolio_id, imports=[i.id for i in moving])
        if period is not None:
            if period[0] > period[1]:
                raise ImportError_("the period starts after it ends")
            imp.period_from, imp.period_to = period
            imp.summary_json = {
                **self._summary(imp), "period_source": "user", "period_basis": None,
            }  # fmt: skip
        if as_of is not None:
            imp.as_of = as_of
        if row_dates:
            undated = {
                r.file_row_index: r
                for r in self._parse(imp, dated=False).transactions
                if r.date_range is not None
            }
            given = dict(self._summary(imp).get("row_dates") or {})
            for index, day in row_dates.items():
                row = undated.get(index)
                if row is None:
                    raise ImportError_(f"row {index} doesn't need a date")
                assert row.date_range is not None
                start, end = row.date_range
                if not start <= day <= end:
                    raise ImportError_(
                        f"row {index} must be dated between {start:%d/%m/%Y} and "
                        f"{end:%d/%m/%Y}, the report's period"
                    )
                given[str(index)] = day.isoformat()
            imp.summary_json = {**self._summary(imp), "row_dates": given}
        for raw_action, description, ttype in mappings or []:
            assert imp.institution is not None
            regex = f"^{_escape(normalize_text(description))}$" if description else ""
            action = normalize_text(raw_action)
            if len(action.encode()) > MAPPING_KEY_BYTES or len(regex.encode()) > MAPPING_KEY_BYTES:
                # Both are in a unique index, whose rows Postgres bounds (2704 bytes in all).
                raise ImportError_("an action or its description is too long to map")
            for condition, priority in self._answer_scopes(imp, action, regex):
                self._save_mapping(imp.institution, action, regex, ttype, condition, priority)
        if mappings:  # the institution's other staged files read their rows with these rules
            mark_previews_due(
                self.session, self.portfolio_id, institution=imp.institution, except_id=imp.id
            )
        self.session.flush()
        self._restage(imp, self._parse(imp))
        self._suggest_period(imp)
        return imp

    def _answer_scopes(
        self, imp: Import, action: str, regex: str
    ) -> list[tuple[MappingCondition, int]]:
        """The condition and priority to save an answer with. Where the seed rows of the action
        depend on the amount's sign, the answer is only for the sign of the rows it was given for
        (those no seed knows, if any): a correction's answer never retypes the original row with
        the same description. No condition says "zero", so an answer for a row of 0 matches any
        amount but ranks below the seeds. Otherwise the answer is for any amount."""
        assert imp.institution is not None
        seeds = [
            rule
            for rule in _rules(self.session, ActionMapping.portfolio_id.is_(None))
            if rule.institution is imp.institution and rule.raw_action == action
        ]
        if not any(rule.condition in SIGN_CONDITIONS for rule in seeds):
            return [(MappingCondition.ANY, USER_PRIORITY)]
        key = MappingRule(imp.institution, action, TransactionType.UNKNOWN, description_regex=regex)
        staged = self.session.scalars(
            select(StagedTransaction).where(
                StagedTransaction.import_id == imp.id, StagedTransaction.raw_action == action
            )
        )
        rows = [r for r in map(_as_parsed, staged) if matches(key, imp.institution, r)]
        asked = [
            r for r in rows if classify_row(seeds, imp.institution, r) is TransactionType.UNKNOWN
        ]
        amounts = [r.amount_ccy for r in asked or rows]
        scopes = []
        if any(a > 0 for a in amounts):
            scopes.append((MappingCondition.AMOUNT_POSITIVE, USER_PRIORITY))
        if any(a < 0 for a in amounts):
            scopes.append((MappingCondition.AMOUNT_NEGATIVE, USER_PRIORITY))
        if not scopes or any(a == 0 for a in amounts):
            scopes.append((MappingCondition.ANY, GAP_PRIORITY))
        return scopes

    def _find_mapping(
        self, institution: Institution, action: str, regex: str, condition: MappingCondition
    ) -> ActionMapping | None:
        return self.session.scalar(
            select(ActionMapping).where(
                ActionMapping.portfolio_id == self.portfolio_id,
                ActionMapping.institution == institution,
                ActionMapping.raw_action == action,
                ActionMapping.description_regex == regex,
                ActionMapping.condition == condition,
            )
        )

    def _save_mapping(
        self,
        institution: Institution,
        action: str,
        regex: str,
        ttype: TransactionType,
        condition: MappingCondition,
        priority: int,
    ) -> None:
        """This portfolio's choice for the key: remap its row, or add one. A seed row is never
        changed: overriding it is the portfolio's row with the seed's key. Two confirmations at
        once may both find no row; the insert then does nothing for the second, which updates the
        row the first one made."""
        existing = self._find_mapping(institution, action, regex, condition)
        if existing is None:
            # Not a savepoint: pysqlite's would commit what the request has written so far.
            insert = (
                postgresql_insert
                if self.session.get_bind().dialect.name == "postgresql"
                else sqlite_insert
            )
            added = self.session.execute(
                insert(ActionMapping)
                .values(
                    portfolio_id=self.portfolio_id,
                    institution=institution,
                    raw_action=action,
                    description_regex=regex,
                    condition=condition,
                    normalized_type=ttype,
                    priority=priority,
                    is_seed=False,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        "portfolio_id",
                        "institution",
                        "raw_action",
                        "description_regex",
                        "condition",
                    ],
                    index_where=text("portfolio_id IS NOT NULL"),
                )
                .returning(ActionMapping.id)
            )
            if added.scalar_one_or_none() is not None:
                return
            existing = self._find_mapping(institution, action, regex, condition)
            assert existing is not None  # the row that made the insert do nothing
        existing.normalized_type = ttype
        existing.priority = priority

    def _restage(self, imp: Import, result: ParseResult) -> None:
        self.session.execute(delete(StagedTransaction).where(StagedTransaction.import_id == imp.id))
        identities = [RowIdentity.of(r) for r in result.transactions]
        fps = fingerprints(imp.account_id or 0, identities)
        for row, fp in zip(result.transactions, fps, strict=True):
            self.session.add(
                StagedTransaction(
                    import_id=imp.id,
                    account_id=imp.account_id,
                    security_key=row.security.key if row.security else None,
                    **_transaction_fields(row, fp),
                )
            )
        unknown = [list(u) for u in unknown_actions(result)]
        answered = {}
        if self._summary(imp).get("unknown_actions") and not unknown:
            # The last unknown action answered: the 7 days before a stale discard start now.
            answered = {"answered_at": datetime.now(UTC).isoformat()}
        imp.summary_json = {
            **self._summary(imp),
            **answered,
            "warnings": result.warnings,
            "unknown_actions": unknown,
            "rows": len(result.transactions),
            "holdings": len(result.holdings),
            "checking_balance": next(
                (format(c.amount, "f") for c in result.cash if c.display_only), None
            ),
            "statement": _statement_json(result),
            "account_name": result.account_name,
            **({MORTGAGE_KEYS: keys} if (keys := mortgage_keys(result)) else {}),
            **(
                {
                    MORTGAGE_NOTICE: {
                        "bank_account": notice.bank_account,
                        "month": str(notice.month),
                        "interest": format(notice.interest, "f"),
                    }
                }
                if (notice := result.notice)
                else {}
            ),
            **(
                {"track_name": result.track_name}
                if result.parser_version.startswith(TRACK_REPORTS)
                else {}
            ),
        }
        self.session.flush()
        self._mark_mortgage_alike(imp)

    def _manual_end(self, account_id: int, version: str) -> date | None:
        """Where the account's committed manual history ends, if it has any: its files, or the
        batches of added rows that say which days they cover, by the parser's `version`."""
        return self.session.scalar(
            select(func.max(Import.period_to)).where(
                Import.account_id == account_id,
                Import.status == ImportStatus.COMMITTED,
                Import.parser_version == version,
            )
        )

    def _official_start(self, account_id: int) -> date | None:
        """Where the account's official transaction reports begin (manual files aside)."""
        return self.session.scalar(
            select(func.min(Import.period_from)).where(
                Import.account_id == account_id,
                Import.report_kind == ReportKind.TRANSACTIONS,
                Import.status == ImportStatus.COMMITTED,
                ~Import.parser_version.startswith(MANUAL_PREFIX),
                # A mortgage's file reports only the loan, beside the property's typed rows.
                ~Import.parser_version.startswith(MORTGAGE_PREFIX),
            )
        )

    def _as_known(self, account_id: int, result: ParseResult) -> None:
        """A loan of a prepared statement by its number as the property has it already, when the two
        differ only in how they are written: the years of one loan are told by it."""
        known: defaultdict[str, set[str]] = defaultdict(set)
        for number in self.session.scalars(
            select(LoanYear.number).where(LoanYear.account_id == account_id).distinct()
        ):
            known[loan_key(number)].add(number)
        named = {}
        for loan in result.loans:
            stored = known[loan_key(loan.number)]
            if len(stored) == 1:
                named[loan.number] = next(iter(stored))
        result.loans = [replace(x, number=named.get(x.number, x.number)) for x in result.loans]
        for row in result.transactions:
            row.raw_description = named.get(row.raw_description or "", row.raw_description)
            row.raw["loan"] = row.raw_description

    def _in_bank_files(
        self, account_id: int, result: ParseResult
    ) -> tuple[list[LoanYear], LoanNotice | None]:
        """What of a mortgage's document the bank's own files already say: the loans' year, or the
        bank account's month."""
        return self._saved_mortgage(account_id, result, prepared=False)

    def _saved_mortgage(
        self, account_id: int, result: ParseResult, *, prepared: bool
    ) -> tuple[list[LoanYear], LoanNotice | None]:
        """What is saved of the same loans' year, or of the same bank account's month: from an
        assistant's document (`prepared`) or from the bank's own file. A prepared loan is the same
        one also when its number is only written otherwise."""
        of = (
            Import.parser_version == PREPARED_MORTGAGE
            if prepared
            else Import.parser_version.startswith(MORTGAGE_PREFIX)
        )
        years = []
        for loan in result.loans:
            same = self.session.scalars(
                select(LoanYear)
                .join(Import, Import.id == LoanYear.import_id)
                .where(LoanYear.account_id == account_id, LoanYear.year == loan.year, of)
                .order_by(LoanYear.id)
            )
            years += [
                y
                for y in same
                if y.number == loan.number
                or (
                    (prepared or result.prepared is not None)
                    and loan_key(y.number) == loan_key(loan.number)
                )
            ]
        notice = None
        if result.notice is not None:
            notice = next(iter(self._same_notices(account_id, result.notice, of)), None)
        return years, notice

    def _same_notices(
        self, account_id: int, notice: NoticeRead, *of: ColumnElement[bool]
    ) -> list[LoanNotice]:
        """What is saved of the notice's bank account and month, also when the account's number is
        only written otherwise. Several only when saved before the two were known to be one: the
        one that counts (`load_home`) first."""
        saved = self.session.scalars(
            select(LoanNotice)
            .join(Import, Import.id == LoanNotice.import_id)
            .where(LoanNotice.account_id == account_id, LoanNotice.month == notice.month, *of)
            .order_by(Import.parser_version == PREPARED_MORTGAGE, LoanNotice.id.desc())
        )
        key = bank_account_key(notice.bank_account)
        return [n for n in saved if bank_account_key(n.bank_account) == key]

    def _leave_out_replaced(self, imp: Import, result: ParseResult) -> None:
        """A rebuild never lets a prepared document replace what the bank's own file says, also
        when that one reads differently now: it goes without those loans, or that month. Nor does
        it bring back what a document that a person removed since had replaced."""
        assert imp.account_id is not None
        years, notice = self._in_bank_files(imp.account_id, result)
        there = {loan_said(y.number, y.year) for y in years}
        there |= {_plain_said(x) for x in (imp.summary_json or {}).get(MORTGAGE_DROPPED) or ()}
        if notice is not None or there & set(said_of_mortgage(result)):
            left = [x for x in result.loans if loan_said(x.number, x.year) not in there]
            kept = {x.number for x in left}
            result.loans = left
            result.transactions = [t for t in result.transactions if t.raw_description in kept]
            result.notice = None

    def _prepared_conflicts(self, account: Account, result: ParseResult) -> list[Note]:
        """Why a prepared document can't be saved: a figure the assistant couldn't read, or the
        bank's own file, which is the better source, says it already."""
        assert result.prepared is not None
        if result.prepared.unclear:
            return [
                Note(
                    "prepared_mortgage_unclear",
                    "some figures couldn't be read with confidence, so this can't be saved: ask "
                    "the assistant to read them again and to send the document again",
                )
            ]
        assert result.period_to is not None
        if result.period_to > (self.today or local_today()):
            return [
                Note(
                    "prepared_mortgage_future",
                    f"it is of days that haven't come yet, until {result.period_to:%d/%m/%Y}: was "
                    "its year or month misread?",
                    day=result.period_to,
                )
            ]
        return self.in_bank_files(account, result)

    def in_bank_files(self, account: Account, result: ParseResult) -> list[Note]:
        """What of a prepared document the bank's own files say already, so it can't be saved."""
        self._as_known(account.id, result)
        years, notice = self._in_bank_files(account.id, result)
        out = [
            Note(
                "prepared_loan_in_bank_file",
                f"the bank's own statement of loan {y.number} for {y.year} is saved already, and "
                "it counts",
                loan=y.number,
                year=str(y.year),
            )
            for y in years
        ]
        if notice is not None:
            out.append(
                Note(
                    "prepared_notice_in_bank_file",
                    f"the bank's own notice for {notice.month:%m/%Y} is saved already, and it "
                    "counts",
                    month=notice.month,
                )
            )
        return out

    def _prepared_replaced(self, account: Account, result: ParseResult) -> list[Note]:
        """What an assistant's documents said of the same, which this file replaces."""
        years, notice = self._saved_mortgage(account.id, result, prepared=True)
        out = [
            Note(
                "prepared_loan_replaced",
                f"this replaces what an assistant prepared of loan {y.number} for {y.year}",
                loan=y.number,
                year=str(y.year),
            )
            for y in years
        ]
        if notice is not None:
            out.append(
                Note(
                    "prepared_notice_replaced",
                    f"this replaces the notice for {notice.month:%m/%Y} that an assistant prepared",
                    month=notice.month,
                )
            )
        return out

    def _loans_beside(self, account: Account, result: ParseResult) -> list[Note]:
        """The property's other loans of the statement's year, when an assistant prepared either
        side: a number it misread looks like another loan, and both would be owed."""
        if not result.loans:
            return []
        mine = {loan_key(x.number) for x in result.loans}
        saved = self.session.execute(
            select(LoanYear.number, LoanYear.year, Import.parser_version)
            .join(Import, Import.id == LoanYear.import_id)
            .where(LoanYear.account_id == account.id, LoanYear.year == result.loans[0].year)
            .order_by(LoanYear.number)
        )
        # The bank's own can't be removed: only this document can be the misread one.
        return [
            Note(
                "mortgage_loan_beside"
                if version == PREPARED_MORTGAGE
                else "mortgage_loan_beside_banks",
                f"loan {number} is saved for {year} too and isn't in this document, so both "
                "count: is it another loan, or was a number misread?",
                loan=number,
                year=str(year),
            )
            for number, year, version in saved
            if loan_key(number) not in mine
            and (result.prepared is not None or version == PREPARED_MORTGAGE)
        ]

    def preview(self, imp_id: int) -> Preview:
        self._held.clear()
        self._backed.clear()
        imp = self._import(imp_id)
        if imp.parser_version in PROPERTY_VERSIONS:
            return self._preview_property(imp)
        result = self._parse(imp)
        self._decide(imp, result)
        self._settles = self._own_currencies(result)
        assert imp.institution is not None and imp.report_kind is not None
        preview = Preview(
            import_id=imp.id,
            institution=imp.institution,
            report_kind=imp.report_kind,
            account_id=imp.account_id,
            period=self._period(imp),
            as_of=imp.as_of,
            unknown_actions=unknown_actions(result),
            warnings=self._refresh_note(imp) + self._resolve_notes(result),
            estimated=[
                Estimated(
                    r.file_row_index,
                    r.raw_action,
                    r.amount_ccy,
                    r.date_range,
                    r.value_date,
                    str(r.raw["date_basis"]),
                )
                for r in result.transactions
                if r.date_range is not None and r.raw.get("date_basis")  # an unmapped row has none
            ],
            account_name=result.account_name,
            added=result.added is not None or result.prepared is not None,
            batch=result.added,
            mortgage=result.prepared,
        )
        if imp.account_id is None:
            if result.statement is not None and preview.period is not None:
                preview.matches = account_match.match_statement(
                    self.session,
                    self.portfolio_id,
                    imp.institution,
                    result.statement,
                    preview.period,
                    result.account_name,
                )
            elif result.institution is Institution.MANUAL or is_mortgage(result.parser_version):
                pass  # named, never recognised: two flats can have the same rent on the same days
            elif result.report_kind is ReportKind.TRANSACTIONS:
                preview.matches = account_match.match_transactions(
                    self.session,
                    self.portfolio_id,
                    imp.institution,
                    [RowIdentity.of(r) for r in result.transactions],
                    _running_balance(result),
                )
            else:
                preview.matches = account_match.match_holdings(
                    self.session,
                    self.portfolio_id,
                    imp.institution,
                    {h.security.key for h in result.holdings},
                    {h.security.key: h.quantity for h in result.holdings},
                )
            return preview
        self._security_notes(preview, result)
        account = self.session.get(Account, imp.account_id)
        if result.opened and account and account.opened_at not in (None, result.opened):
            preview.warnings.append(
                Note(
                    "opened_differs",
                    f"the report says the account opened on {result.opened:%d/%m/%Y}; keeping "
                    f"{account.opened_at:%d/%m/%Y}, from its first report",
                    reported=result.opened,
                    kept=account.opened_at,
                )
            )
        if result.added is not None:
            assert account is not None
            self._preview_added(preview, imp, account, result)
        elif result.report_kind is ReportKind.TRANSACTIONS and preview.period:
            if is_mortgage(imp.parser_version):
                assert account is not None
                preview.conflicts += self._property_conflicts(account, result)
                if result.prepared is not None and self._replaying != imp.id:
                    preview.conflicts += self._prepared_conflicts(account, result)
                if not preview.conflicts and (result.loans or result.notice):
                    preview.warnings += self._mortgage_notes(account, result)
                    preview.warnings += self._prepared_replaced(account, result)
                    preview.warnings += self._loans_beside(account, result)
            elif (imp.parser_version or "").startswith(MANUAL_PREFIX):
                account = self.session.get(Account, imp.account_id)
                if account is not None:
                    preview.conflicts += self._row_conflicts(account, result)
                    preview.warnings += self._typed_replaced(account, result)
                    preview.warnings += self._paid_early(account, result)
                if imp.parser_version == CORRECTION_VERSION:
                    blocked = len(preview.conflicts)
                    for report, inside in self._inside_reports(imp.account_id, result):
                        rows = ", ".join(str(r.file_row_index) for r in inside)
                        preview.conflicts.append(
                            Note(
                                "corrections_inside_report",
                                f"rows {rows} fall inside {report.file_name} "
                                f"({report.period_from:%d/%m/%Y}-{report.period_to:%d/%m/%Y}), "
                                "which already gives the fund's balances and deposits for "
                                "those days: remove them from this file",
                                rows=rows,
                                file_name=report.file_name,
                                first=report.period_from,
                                last=report.period_to,
                            )
                        )
                    if len(preview.conflicts) > blocked:
                        return preview
                official = self._official_start(imp.account_id)
                history = imp.parser_version == HISTORY_VERSION  # corrections may be inside
                if not history and (official is None or preview.period[0] < official):
                    where = f" (from {official:%d/%m/%Y})" if official else ""
                    preview.conflicts.append(
                        Note(
                            "corrections_outside_reports"
                            if official
                            else "corrections_need_reports",
                            f"corrections go inside the account's official reports{where}; rows "
                            "before them belong in a manual history file",
                            official_from=official,
                        )
                    )
                    return preview
                if history and official is not None and preview.period[1] >= official:
                    preview.conflicts.append(
                        Note(
                            "manual_history_overlaps",
                            "manual history must end before the account's official reports "
                            f"begin ({official:%d/%m/%Y}); set its 'covers' dates to end earlier",
                            official_from=official,
                        )
                    )
                    return preview
            else:
                added_end = self._manual_end(imp.account_id, ADDED_VERSION)
                manual_end = self._manual_end(imp.account_id, HISTORY_VERSION)
                if manual_end is not None and manual_end >= preview.period[0]:
                    preview.warnings.append(
                        Note(
                            "manual_history_runs_past",
                            f"the account's manual history runs to {manual_end:%d/%m/%Y}, past "
                            f"this file's start ({preview.period[0]:%d/%m/%Y}): official rows "
                            "replace manual ones in this file's period, but shorten the manual "
                            "file's 'covers' and re-import it",
                            manual_end=manual_end,
                            start=preview.period[0],
                        )
                    )
                elif added_end is not None and added_end >= preview.period[0]:
                    preview.warnings.append(
                        Note(
                            "added_history_runs_past",
                            "rows that an assistant prepared say they are the whole record up to "
                            f"{added_end:%d/%m/%Y}, past this file's start "
                            f"({preview.period[0]:%d/%m/%Y}): this file's rows replace them for "
                            "the days in its period, and there is nothing else to do",
                            added_end=added_end,
                            start=preview.period[0],
                        )
                    )
            if result.statement is not None:
                covering = self._covering_statement(imp, result.statement.rounded)
                if covering:
                    preview.conflicts.append(
                        Note(
                            "covered_by_report",
                            f"{covering} already covers this file's period with exact figures "
                            "or later ones; importing this file would replace its rows",
                            file_name=covering,
                        )
                    )
                    return preview
            if result.statement is not None:
                change = self._next_restatement(
                    imp, result.statement.closing, result.statement.rounded
                )
                if change:
                    preview.warnings.append(change)
            # A corrections file is the account's whole set of corrections: it replaces them all.
            window = (
                (date.min, date.max) if imp.parser_version == CORRECTION_VERSION else preview.period
            )
            preview.diff = self._diff(imp.account_id, result, *window)
            d = preview.diff
            if (imp.parser_version or "").startswith(MANUAL_PREFIX):
                preview.warnings += self._same_removed(imp.account_id, d)
                if self._replaying != imp.id:  # a rebuild repeats the answers and asks nothing
                    assert account is not None
                    self._preview_file_beside_added(preview, imp, account, result, d)
            if (
                account is not None
                and account.account_kind is AccountKind.PROPERTY
                and (owed := self._manager_owed(account, result, d)) is not None
            ):
                preview.warnings.append(owed)
            # A typed row on the day of one of the report's own rows pairs with it (changed,
            # refreshed or unchanged) and is overwritten in place: replaced all the same.
            taken = [*d.removed, *(o for o, _ in (*d.changed, *d.refreshed, *d.unchanged))]
            typed = sorted(
                old.item.value_date
                for old in taken
                if (old.item.raw_action or "").startswith(CORRECTION_ACTION)
            )
            if typed and result.statement is not None:
                preview.warnings.append(
                    Note(
                        "corrections_replaced_by_report",
                        f"{len(typed)} row(s) entered by hand between {typed[0]:%d/%m/%Y} and "
                        f"{typed[-1]:%d/%m/%Y} fall inside this report; its own figures replace "
                        "them",
                        count=len(typed),
                        first=typed[0],
                        last=typed[-1],
                    )
                )
            if (
                self._summary(imp).get("extends_same_content")
                and not (d.added or d.removed or d.changed)
                and preview.period
            ):
                preview.warnings.append(
                    Note(
                        "no_new_rows",
                        "no new rows: the data is now checked through "
                        f"{preview.period[1]:%d/%m/%Y}",
                        through=preview.period[1],
                    )
                )
            if _has_snapshot(result) and imp.as_of:
                self._snapshot_preview(preview, imp, result)
        elif result.report_kind is ReportKind.HOLDINGS and imp.as_of:
            self._snapshot_preview(preview, imp, result)
        preview.warnings += self._move_notes(preview.diff)
        return preview

    def stage_values(self, file: ReportFile) -> Import:
        """Keep a batch of a property's values (`importers/added_values.py`), which tik writes
        itself, until a person saves it."""
        return self._stage_property(file, read_values(file.data).account_id, VALUES_VERSION)

    def stage_sales(self, file: ReportFile) -> Import:
        """The same of similar homes' sales (`importers/added_sales.py`)."""
        return self._stage_property(file, read_sales(file.data).account_id, SALES_VERSION)

    def stage_mortgage(self, file: ReportFile) -> Import:
        """The same of a mortgage's document (`importers/added_mortgage.py`), whose payments are
        rows: a rebuild reads it again."""
        result = parse_file(file, [])
        if result.prepared is None:
            raise UnrecognizedFormatError(f"unrecognized format: {file.name}")
        imp = self._stage_property(file, result.prepared.account_id, PREPARED_MORTGAGE)
        imp.period_from, imp.period_to = result.period_from, result.period_to
        imp.summary_json = {"period_source": "file"}
        self._restage(imp, self._parse(imp))
        return imp

    def _stage_property(self, file: ReportFile, account_id: int, version: str) -> Import:
        account = self._account(account_id)
        if account.account_kind is not AccountKind.PROPERTY:
            raise ImportError_("only a property has values or a mortgage")
        imp = Import(
            portfolio_id=self.portfolio_id,
            account_id=account.id,
            institution=account.institution,
            report_kind=ReportKind.TRANSACTIONS,  # of the two, the one that states no holdings
            file_name=file.name,
            file_sha256=sha256_hex(file.data),
            raw_path=self.raw.put(file.data, VALUES_SUFFIX),
            imported_at=datetime.now(UTC),
            parser_version=version,
            status=ImportStatus.STAGED,
        )
        self.session.add(imp)
        self.session.flush()
        return imp

    def _preview_property(self, imp: Import) -> Preview:
        assert imp.institution is not None and imp.report_kind is not None
        content, today = self.raw.get(imp.raw_path), self.today or local_today()
        preview = Preview(
            import_id=imp.id,
            institution=imp.institution,
            report_kind=imp.report_kind,
            account_id=imp.account_id,
            period=None,
            as_of=None,
            unknown_actions=[],
            warnings=[],
            added=True,
        )
        if imp.parser_version == SALES_VERSION:
            preview.sales = added_sales.check(self.session, imp, read_sales(content), today)
            preview.conflicts = list(preview.sales.conflicts)
        else:
            preview.values = added_values.check(self.session, imp, read_values(content), today)
            preview.warnings = list(preview.values.warnings)
            preview.conflicts = list(preview.values.conflicts)
        return preview

    def _commit_property(self, imp: Import, *, backup: bool) -> Preview:
        preview = self._preview_property(imp)
        if preview.blockers:
            raise ImportError_("can't commit yet: " + "; ".join(preview.blockers))
        if backup:
            self.backup()
        today = self.today or local_today()
        if preview.sales is not None:
            added_sales.save(self.session, imp, preview.sales, today)
        else:
            assert preview.values is not None
            added_values.save(self.session, imp, preview.values, today)
        return preview

    def _row_conflicts(self, account: Account, result: ParseResult) -> list[Note]:
        """The manual rows that this kind of account can't have."""
        out = []
        cash_rows = [
            r.file_row_index
            for r in result.transactions
            if r.type in (TransactionType.CASH_DEPOSIT, TransactionType.CASH_WITHDRAWAL)
        ]
        if account.cash_model is CashModel.OUTSIDE and cash_rows:
            out.append(
                Note(
                    "cash_outside_account",
                    "this account's cash is outside it, so its buys and sells are the "
                    "money going in and out: remove the deposit/withdrawal row(s) "
                    + ", ".join(map(str, cash_rows)),
                    rows=", ".join(map(str, cash_rows)),
                )
            )
        if account.account_kind is AccountKind.PROPERTY:
            out += self._property_conflicts(account, result)
        return out

    def _preview_added(
        self, preview: Preview, imp: Import, account: Account, result: ParseResult
    ) -> None:
        """A batch of added rows only inserts: whatever is stored, nothing is removed, changed or
        refreshed. Where its rows may go is checked until it is saved; a rebuild repeats what was
        decided then and asks nothing."""
        preview.diff = self._only_new(account.id, result)
        if added_rows.KINDS in added_rows.answers(imp):
            return
        preview.check = added_checks.check(self.session, imp, account, result)
        preview.conflicts += self._added_conflicts(imp, account, result)
        preview.conflicts += self._unanswered(preview.check, result)
        preview.warnings += self._twice(preview.check)
        if account.account_kind is AccountKind.PROPERTY:
            preview.warnings += self._typed_replaced(account, result)
            preview.warnings += self._paid_early(account, result)
            if (owed := self._manager_owed(account, result, preview.diff)) is not None:
                preview.warnings.append(owed)

    def _preview_file_beside_added(
        self,
        preview: Preview,
        imp: Import,
        account: Account,
        result: ParseResult,
        d: Diff[Transaction, ParsedTransaction],
    ) -> None:
        """A manual file doesn't replace the rows that saved batches added, so of each row that
        looks like one of them it is asked whether it is the same movement."""
        coming = [(k.fingerprint, k.item) for k in [*d.added, *(new for _, new in d.changed)]]
        preview.check = check = added_checks.check_file(
            self.session, imp, account, result.left_out, coming
        )
        if alike := [n for n, r in check.rows.items() if r.alike]:
            preview.conflicts.append(self._alike_note(alike))
        if gone := [n for n, r in check.rows.items() if r.same_gone]:
            rows = ", ".join(map(str, gone))
            preview.conflicts.append(
                Note(
                    "file_rows_same_gone",
                    f"row(s) {rows} were left out as the same as a movement that isn't in tik any "
                    "more: keep them",
                    rows=rows,
                )
            )
        if result.left_out:  # the parser has checked the file as it is written
            preview.conflicts += [
                Note(
                    "file_conversion_unpaired",
                    f"{day:%d/%m/%Y}: only one of the conversion's two rows is left out: say the "
                    "same of both, or correct the file so that both agree with what tik has",
                    day=day,
                )
                for day in unpaired_conversions(result.transactions)
            ]
        preview.warnings += self._twice(check)

    @staticmethod
    def _alike_note(alike: list[int]) -> Note:
        rows = ", ".join(map(str, alike))
        return Note(
            "added_rows_alike",
            f"row(s) {rows} look like movements that tik has, or that wait to be "
            "saved: say of each whether it is the same one",
            rows=rows,
        )

    @staticmethod
    def _half_conversions(result: ParseResult) -> list[Note]:
        return [
            Note(
                "added_conversion_unpaired",
                f"{day:%d/%m/%Y}: a conversion needs both its rows, the currency paid and the "
                "currency received: keep both or leave both out",
                day=day,
            )
            for day in unpaired_conversions(result.transactions)
        ]

    def _same_removed(self, account_id: int, d: Diff[Transaction, ParsedTransaction]) -> list[Note]:
        """The file drops rows that a saved batch left its own out for, as the same movement: then
        neither has it. (An official report that replaces one holds the movement itself.)"""
        removed = {old.item.fingerprint for old in d.removed}
        out = []
        for batch in added_rows.batches(self.session, account_id) if removed else ():
            same: dict[str, str] = added_rows.answers(batch).get(added_rows.SAME) or {}
            numbers = ", ".join(sorted((n for n, key in same.items() if key in removed), key=int))
            if numbers:
                source = added_checks.source_of(batch)
                out.append(
                    Note(
                        "added_same_removed",
                        f'row(s) {numbers} of "{source}" were left out as the same as rows that '
                        "this file removes: make sure it still has those movements",
                        rows=numbers,
                        source=source,
                    )
                )
        return out

    @staticmethod
    def _twice(check: added_checks.BatchCheck) -> list[Note]:
        """Rows that were all left out as one and the same movement: a document can list one twice,
        or two that are equal."""
        of: defaultdict[str, list[int]] = defaultdict(list)
        for n, row in check.rows.items():
            if row.same is not None:
                of[row.same.key].append(n)
        out = []
        for numbers in of.values():
            if len(numbers) > 1:
                rows = ", ".join(map(str, numbers))
                out.append(
                    Note(
                        "added_rows_same_twice",
                        f"rows {rows} were all left out as the same one movement: if the document "
                        "has more than one, keep the others",
                        rows=rows,
                    )
                )
        return out

    @staticmethod
    def _unanswered(check: added_checks.BatchCheck, result: ParseResult) -> list[Note]:
        """What a person still has to say about a batch: whether a row is a movement tik has, and
        whether to save it though a total of its document doesn't agree."""
        out = []

        def rows(of: list[int]) -> str:
            return ", ".join(map(str, of))

        if alike := [n for n, r in check.rows.items() if r.alike]:
            out.append(ImportService._alike_note(alike))
        if gone := [n for n, r in check.rows.items() if r.same_gone]:
            out.append(
                Note(
                    "added_rows_same_gone",
                    f"row(s) {rows(gone)} were left out as the same as a movement that isn't in "
                    "tik any more: keep them, or leave them out",
                    rows=rows(gone),
                )
            )
        waiting: defaultdict[str, list[int]] = defaultdict(list)
        for n, row in check.rows.items():
            if row.same is not None and row.same.where is added_checks.Where.WAITING:
                waiting[row.same.source].append(n)
        for source, numbers in waiting.items():
            out.append(
                Note(
                    "added_rows_same_waiting",
                    f'row(s) {rows(numbers)} were left out as the same as rows of "{source}", '
                    "which still waits: save that one first",
                    rows=rows(numbers),
                    source=source,
                )
            )
        if check.differences and not check.totals_confirmed:
            out.append(
                Note(
                    "added_totals_differ",
                    f"{len(check.differences)} total(s) that the document states don't agree "
                    "with its rows: check them, then confirm or ask for the batch again",
                    count=len(check.differences),
                )
            )
        assert result.added is not None
        if not (result.transactions or result.added.unclear or out):
            out.append(
                Note("added_nothing_left", "every row is left out: discard it, or keep a row")
            )
        return out

    def _only_new(
        self, account_id: int, result: ParseResult
    ) -> Diff[Transaction, ParsedTransaction]:
        identities = [RowIdentity.of(r) for r in result.transactions]
        fps = fingerprints(account_id, identities)
        stored = select(Transaction.id).where(
            Transaction.account_id == account_id, Transaction.external_id.in_(fps)
        )
        if self.session.scalar(stored.limit(1)) is not None:  # a second copy staged at once
            raise ImportError_("these rows were already added")
        return Diff(
            added=[
                Keyed(fp, identity, row)
                for fp, identity, row in zip(fps, identities, result.transactions, strict=True)
            ]
        )

    def _added_conflicts(self, imp: Import, account: Account, result: ParseResult) -> list[Note]:
        assert result.added is not None
        out = []
        if unclear := [u.file_row_index for u in result.added.unclear]:
            rows = ", ".join(map(str, unclear))
            out.append(
                Note(
                    "added_rows_unclear",
                    f"row(s) {rows} have a figure that couldn't be read with confidence: leave "
                    "them out, or ask for the batch to be sent again",
                    rows=rows,
                )
            )
        out += self._row_conflicts(account, result)
        reports = self._reports(imp, result)
        start = reports.official_start
        if result.period_to is not None and start is not None and result.period_to >= start:
            out.append(
                Note(
                    "added_covers_overlaps",
                    "the days this batch says it covers must end before the account's official "
                    f"reports begin ({start:%d/%m/%Y})",
                    official_from=start,
                )
            )
            return out
        refused: defaultdict[added_rows.Refusal, list[int]] = defaultdict(list)
        for row in result.transactions:
            decided = reports.decide(row.value_date)
            if isinstance(decided, added_rows.Refusal):
                refused[decided].append(row.file_row_index)
        for why, indexes in refused.items():
            rows = ", ".join(map(str, indexes))
            if why is added_rows.Refusal.IN_REPORT:
                note = Note(
                    "added_rows_in_report",
                    f"row(s) {rows} fall inside an imported report that already holds the "
                    "account's movements for those days: leave them out",
                    rows=rows,
                )
            elif why is added_rows.Refusal.NEEDS_REPORT:
                note = Note(
                    "added_rows_need_report",
                    f"row(s) {rows} fall between the account's reports or after the latest one: "
                    "leave them out, and import the report of those days",
                    rows=rows,
                )
            else:
                note = Note(
                    "added_rows_need_covers",
                    f"row(s) {rows} are on days that no report or manual history covers: leave "
                    "them out, or ask for the batch to be sent again with the days that the "
                    "document is the full record of",
                    rows=rows,
                )
            out.append(note)
        return out + self._half_conversions(result)

    def _snapshot_preview(self, preview: Preview, imp: Import, result: ParseResult) -> None:
        """What committing the report's holdings and cash on its date replaces. Holdings or cash
        equal to what is stored for that day replace nothing (the same report saved again)."""
        preview.conflicts += self._twice_notes(imp, result, preview)
        held = self.session.scalars(
            select(HoldingsSnapshot).where(
                HoldingsSnapshot.account_id == imp.account_id,
                HoldingsSnapshot.as_of == imp.as_of,
            )
        ).all()
        preview.holdings_new = len(result.holdings)
        if held and not self._same_holdings(held, result):
            preview.holdings_replaced = len(held)
        stored = {
            c.currency: c.amount
            for c in self.session.scalars(
                select(CashSnapshot).where(
                    CashSnapshot.account_id == imp.account_id,
                    CashSnapshot.as_of == imp.as_of,
                    CashSnapshot.source == CashSource.REPORTED,
                )
            )
        }
        reported = {c.currency: c.amount for c in result.cash if not c.display_only}
        preview.cash_replaced = sum(
            1 for ccy, amount in reported.items() if ccy in stored and stored[ccy] != amount
        )
        kept = sorted(stored.keys() - reported.keys())
        if kept:
            preview.warnings.append(
                Note(
                    "cash_kept",
                    f"this report has no {', '.join(kept)} cash; keeping the cash already "
                    f"reported for {imp.as_of:%d/%m/%Y}",
                    currencies=", ".join(kept),
                    as_of=imp.as_of,
                )
            )

    def _same_holdings(self, held: Sequence[HoldingsSnapshot], result: ParseResult) -> bool:
        """Whether the report's holdings are exactly the stored ones (what `_write_snapshot`
        would write again), each to a security already stored."""
        reported: Counter[tuple[object, ...]] = Counter()
        for h in result.holdings:
            found = self._find_security(h.security)
            if found is None:
                return False
            reported[
                (found.id, h.quantity, h.price, h.security.price_unit, h.value_ils, h.value_ccy,
                 h.cost_basis_ils)
            ] += 1  # fmt: skip
        stored = Counter(
            (s.security_id, s.quantity, s.price, s.price_unit, s.value_ils, s.value_ccy,
             s.cost_basis_ils)
            for s in held
        )  # fmt: skip
        return reported == stored

    def _bond_note(self, security: Security, ref: SecurityRef) -> Note | None:
        """That the report's kind waits for an admin. Not while its currency does: that note says
        so, and the kind is part of that question."""
        if not self._says_bond(security, ref) or (
            self._becomes_bond(security, ref) and self._may_change(security)
        ):
            return None
        proposals = self._proposals(security, ref)
        if ref.currency_stated and self._currency_waits(security, proposals):
            return None
        kind = SecurityKind.BOND.value
        claim = self._kind_claim(security, proposals)
        if claim is not None and claim.status is not ClaimStatus.PENDING:
            return None  # answered: nothing in this import depends on it
        return claims.checked_note(security.name, security.id, ClaimField.KIND, kind)

    def _security_notes(self, preview: Preview, result: ParseResult) -> None:
        """What the report says about securities that isn't what is stored. A currency the user
        picked yields to a stated one (a warning says so); one a report stated before is a
        conflict, never silently kept or replaced, unless an admin decides it. A fact of a
        security others hold waits for an admin (the import doesn't), or, for an admin importing,
        is said here as a change for everyone, and so is what a merge itself fills in."""
        said: set[tuple[object, ...]] = set()
        merges: dict[int, tuple[Security, Security]] = {}
        taken: set[tuple[int, ClaimField]] = set()  # what the report gives, also over the merge's
        for ref in self._refs(result):
            if stored_matches.name_of(ref) in self._recorded:
                continue  # a rebuild changes nothing about it
            security = self._find_security(ref)
            if security is None:
                if self._is_second(ref) and (ref.key, ref.currency) not in said:
                    said.add((ref.key, ref.currency))
                    preview.warnings.append(
                        self._two_currencies_note(ref.name or ref.key, None, ref)
                    )
                other = self._shared_isin(ref)
                if other is not None and (ref.key, ref.isin) not in said:
                    said.add((ref.key, ref.isin))
                    preview.warnings.append(
                        claims.checked_note(
                            ref.name or ref.key, None, ClaimField.ISIN, ref.isin or ""
                        )
                    )
                continue
            numbered = ref.key.isdigit() and security.tase_number is None
            if numbered and (security.id, ref.key) not in said and self._others_hold(security):
                # Only an admin's import gets here (`_find_security`): their number for it.
                said.add((security.id, ref.key))
                preview.warnings.append(self._for_all_note(security, "tase_number", ref.key))
            proposals = self._proposals(security, ref)
            for p in proposals:
                if not self._waits(security, p) and not self._conflicts(security, p):
                    taken.add((security.id, p.field))
                key = (security.id, p.field, p.value, ref.currency_stated)
                if key in said:
                    continue
                said.add(key)
                note = self._fact_note(security, ref, p, preview)
                if note is not None and note not in preview.warnings:
                    preview.warnings.append(note)
            merged = self._merging(security, proposals)
            if merged is not None:
                merges[security.id] = (security, merged)
            waits = self._bond_note(security, ref)
            if waits is not None and waits not in preview.warnings:
                preview.warnings.append(waits)
            if (
                self._becomes_bond(security, ref)
                and (security.id, "kind") not in said
                and self.admin
                # merged into it: its holders get the kind too
                and any(self._others_hold(s) for s in (security, merged) if s is not None)
            ):
                said.add((security.id, "kind"))
                preview.warnings.append(
                    self._for_all_note(security, "kind", SecurityKind.BOND.value)
                )
            elif (
                security.kind_source is KindSource.MANUAL
                and (security.id, "kind") not in said
                and self._becomes_bond(security, ref)
                and self._may_change(security)
            ):
                said.add((security.id, "kind"))
                preview.warnings.append(
                    Note(
                        "kind_replaced",
                        f"{security.name}: the report lists it as a bond; replacing the answer "
                        f"that it is {security.kind.value.replace('_', ' ')}",
                        security_id=security.id,
                        security_name=security.name,
                        stored=security.kind.value,
                        reported=SecurityKind.BOND.value,
                    )
                )
        for security, merged in merges.values():
            for fact, value in (
                (ClaimField.SYMBOL, merged_symbol(merged, security)),
                (ClaimField.CURRENCY, merged_currency(merged, security)),
            ):
                if (
                    value is not None
                    and (security.id, fact) not in taken
                    and self._changes_for_others(fact, value, security, merged)
                ):
                    preview.warnings.append(self._merge_note(security, merged, fact, value))

    def _changes_for_others(
        self, field: ClaimField, value: str, security: Security, merged: Security | None
    ) -> bool:
        """Whether the value is new to another portfolio's security: the one that stays, or the
        one this import merges into it."""
        return any(
            self._others_hold(s) and claims.stored_value(s, field) != value
            for s in (security, merged)
            if s is not None
        )

    def _twice_notes(self, imp: Import, result: ParseResult, preview: Preview) -> list[Note]:
        """The securities the report's holdings have on more than one row (#163). A day holds one
        row per security, and no layout is known to mean rows to add up, so the file can't be
        saved. A TASE number on two rows is one security whatever else they say. Rows that share
        another name may be one or several listings, and what saving makes of them depends on
        what is stored and on the rows before them: so they are written, and taken back."""
        if self._taken_over(imp):
            return []
        if self._plan.refused:
            return self._plan.refused
        rows = Counter(h.security.key for h in result.holdings if h.security.key.isdigit())
        out = []
        for ref in {h.security.key: h.security for h in result.holdings}.values():
            if rows[ref.key] > 1:
                security = self._find_security(ref)
                name = security.name if security else ref.name or ref.key
                out.append(_twice_note(name, security.id if security else None))
        if out or not self._share_a_name([h.security for h in result.holdings]):
            return out
        d = preview.diff
        written = [*d.changed, *d.refreshed, *d.unchanged] if d else []
        held, backed, plan = dict(self._held), dict(self._backed), self._plan
        self._plan = plan.copy()
        twice = None
        trial = self.session.begin_nested()
        try:  # as `_commit` does
            self._lock_changed(imp)  # in its order, so two imports never wait for each other
            claims.forget_import(self.session, imp.id)
            self._agreed.clear()
            self._settle_currencies(result, imp.id)
            for new in [*(n for _, n in written), *(d.added if d else [])]:
                self._security_id(new.item.security, imp.id)
            self._write_snapshot(imp, result)
        except SecurityTwiceError as e:
            twice = e
        except (ImportError_, DBAPIError):
            # Something else stops it, or another import is adding the same security right now:
            # not known here, and saving checks again.
            pass
        finally:
            trial.rollback()
            self.session.expire_all()  # also what the trial's bulk updates changed
            self._held, self._backed, self._plan = held, backed, plan
        if twice is None:
            return []
        # A security only the trial stored is gone: its id is nobody's, or soon another's.
        stored = self.session.get(Security, twice.security_id)
        return [_twice_note(twice.name, stored.id if stored else None)]

    def _share_a_name(self, refs: list[SecurityRef]) -> bool:
        """Whether two of them, not both by TASE number, could name one security: by the same
        symbol or ISIN, or because the same one is stored."""
        if all(ref.key.isdigit() for ref in refs):
            return False
        seen: set[tuple[str, object]] = set()
        for ref in refs:
            names: set[tuple[str, object]] = {
                ("symbol", ref.symbol or ref.key),
                ("isin", ref.isin or ref.key),
            }
            security = self._find_security(ref)
            if security is not None:
                names |= {("id", security.id), ("isin", security.isin or ref.key)}
            if names & seen:
                return True
            seen |= names
        return False

    def _fact_note(
        self, security: Security, ref: SecurityRef, p: Proposal, preview: Preview
    ) -> Note | None:
        params = {
            "security_id": security.id,
            "security_name": security.name,
            "stored": security.currency,
            "reported": p.value,
        }
        if p.merged is not None and security.currency is None:
            params["stored"] = p.merged.currency  # the merge fills it in
        if p.second and params["stored"] != self._settles[ref.key]:
            first = replace(p, value=self._settles[ref.key], second=False)
            if not self._waits(security, first) and not self._conflicts(security, first):
                params["stored"] = first.value  # the same file sets it
        if self._waits(security, p):
            if p.field is ClaimField.CURRENCY and not ref.currency_stated:
                return None
            claim = self._claim(security, p)
            if claim is None or claim.status is ClaimStatus.PENDING:
                if p.second:
                    return self._two_currencies_note(security.name, security.id, ref)
                return claims.checked_note(security.name, security.id, p.field, p.value)
            if p.field is not ClaimField.CURRENCY or params["stored"] is None:
                return None  # answered: nothing in this import depends on it
            return Note(
                "currency_kept",
                f"{security.name}: the report says {p.value}; keeping {params['stored']}, as "
                "the administrator decided",
                **params,
            )
        if self._conflicts(security, p):
            preview.conflicts.append(
                Note(
                    "currency_conflict",
                    f"{security.name}: this report states {p.value}, an earlier one "
                    f"{params['stored']}. That can happen when it trades on two exchanges: "
                    "check which listing this report is for",
                    **params,
                )
            )
            return None
        if p.other is not None and (self._others_hold(security) or self._others_hold(p.other)):
            moved = claims.moves(self.session, p.other)
            return Note(
                "securities_merge_for_all",
                f"{security.name} and {p.other.name} have the same ISIN ({p.value}): importing "
                "this makes them one security in every portfolio that holds either "
                f"({moved.transactions} transactions and {moved.holdings} holdings move), which "
                "can't be undone",
                security_id=security.id,
                security_name=security.name,
                other_id=p.other.id,
                other_name=p.other.name,
                isin=p.value,
                transactions=moved.transactions,
                holdings=moved.holdings,
            )
        if self._changes_for_others(p.field, p.value, security, p.merged):
            return self._for_all_note(security, p.field.value, p.value)
        if p.field is ClaimField.CURRENCY and security.currency_source is CurrencySource.MANUAL:
            return Note(
                "currency_replaced",
                f"{security.name}: the report says {p.value}; replacing the "
                f"{security.currency} picked by hand",
                **params,
            )
        return None

    def _two_currencies_note(self, name: str, security_id: int | None, ref: SecurityRef) -> Note:
        first = self._settles[ref.key]
        return Note(
            "two_currencies",
            f"{name}: this report states it both in {first} and in {ref.currency}. tik keeps one "
            "currency for a security; the administrator is asked which is right",
            security_id=security_id,
            security_name=name,
            first=first,
            second=ref.currency,
        )

    @staticmethod
    def _for_all_note(security: Security, field: str, value: str) -> Note:
        return Note(
            "security_changes_for_all",
            f"{security.name}: the report gives its {claims.FIELD_NAMES[field]} as {value}; "
            "importing this changes it in every portfolio that holds it",
            security_id=security.id,
            security_name=security.name,
            field=field,
            value=value,
        )

    @staticmethod
    def _merge_note(security: Security, merged: Security, field: ClaimField, value: str) -> Note:
        return Note(
            "merge_changes_for_all",
            f"{security.name}: merging {merged.name} into it makes the {claims.FIELD_NAMES[field]} "
            f"{value} in every portfolio that holds either",
            security_id=security.id,
            security_name=security.name,
            other_id=merged.id,
            other_name=merged.name,
            field=field.value,
            value=value,
        )

    def _resolve_notes(self, result: ParseResult) -> list[Note]:
        """The parse's warnings, settled against what is stored. A parser can't know whether a
        security's currency is already known (Excellence's holdings report doesn't state it), so
        that warning stays only for a security whose currency is still unknown after this
        import; a note about a security gets its id (the UI links its name)."""
        refs = {h.security.key: h.security for h in result.holdings}
        out = []
        for note in result.warnings:
            key = note.params.get("security_key")
            if key is None:
                out.append(note)
                continue
            ref = refs.get(str(key))
            security = None if ref is None else self._find_security(ref)
            if note.code == "foreign_currency_unknown" and security and security.currency:
                continue
            params = {k: v for k, v in note.params.items() if k != "security_key"}
            if security is not None:
                params["security_id"] = security.id
                params["security_name"] = security.name
            out.append(Note(note.code, str(note), **params))
        return out

    def _refresh_note(self, imp: Import) -> list[Note]:
        earlier = self._summary(imp).get("refreshes")
        if earlier is None:
            return []
        return [
            Note(
                "reimport_reads_differently",
                f"imported before (import {earlier}), but tik now reads this file differently: "
                "importing it again updates the rows below",
                import_id=earlier,
            )
        ]

    def _covering_statement(self, imp: Import, rounded: bool) -> str | None:
        """For a rounded report (a pension's current-balance page): a committed report of the
        account whose period holds this file's and that is exact (the yearly report) or ends
        later (a newer page). Importing this file would replace its better rows."""
        assert imp.period_from is not None and imp.period_to is not None
        if not rounded:
            return None
        for other in self.session.scalars(
            select(Import).where(
                Import.account_id == imp.account_id,
                Import.report_kind == ReportKind.TRANSACTIONS,
                Import.status == ImportStatus.COMMITTED,
                Import.period_from <= imp.period_from,
                Import.period_to >= imp.period_to,
            )
        ):
            stated = (other.summary_json or {}).get("statement")
            if stated and (not stated.get("rounded") or other.period_to != imp.period_to):
                return other.file_name
        return None

    def _diff(
        self, account_id: int, result: ParseResult, start: date, end: date
    ) -> Diff[Transaction, ParsedTransaction]:
        outside = [r for r in result.transactions if not in_window(r.value_date, start, end)]
        if outside:
            days = [r.value_date for r in result.transactions]
            raise RowsDontFitError(
                Note(
                    "rows_outside_period",
                    f"{len(outside)} row(s) fall outside the period {start}..{end}; "
                    "widen the period",
                    first=min(days),
                    last=max(days),
                ),
                unknown_actions(result),
            )
        txids = [r.external_id for r in result.transactions if r.external_id]
        elsewhere = self.session.scalar(
            select(Transaction.id)
            .join(Account, Account.id == Transaction.account_id)
            .where(
                Transaction.external_id.in_(txids),
                Transaction.account_id != account_id,
                Account.portfolio_id == self.portfolio_id,
            )
            .limit(1)
        )
        # Within the portfolio only: another one may hold the same account, and is never hinted at.
        if elsewhere is not None:
            raise RowsDontFitError(
                Note(
                    "rows_in_another_account",
                    "this file's transaction ids already belong to another account of this "
                    "portfolio; is this the right account?",
                ),
                unknown_actions(result),
            )
        conditions = [Transaction.value_date.between(start, end)]
        if txids:
            conditions.append(Transaction.external_id.in_(txids))
        # A file replaces its own kind of rows: corrections only corrections, everything else
        # everything but corrections and derived arrivals (which no report contains). No file
        # replaces a property's typed rows: a file's costs of buying (or payments) count instead, by
        # `derive_typed_rows` after the commit.
        if result.parser_version == CORRECTION_VERSION:
            own = Transaction.raw_action.startswith(CORRECTION_ACTION)
        else:
            own = and_(
                Transaction.raw_action != DERIVED_ARRIVAL,
                Transaction.raw_action.not_in(TYPED_ACTIONS),
                # By import, not by action: one of its rows can be a restated opening.
                Transaction.import_id.not_in(
                    select(Import.id).where(
                        Import.account_id == account_id,
                        Import.parser_version == UNREPORTED_PARSER,
                    )
                ),
                Transaction.raw_action.not_in(TRACK_ACTIONS),
            )
            paid = Transaction.property_item == PropertyItem.MORTGAGE_PAYMENT
            if is_mortgage(result.parser_version):  # only its own loans' payments
                years, _ = self._saved_mortgage(account_id, result, prepared=True)
                numbers = [*(x.number for x in result.loans), *(y.number for y in years)]
                own = and_(own, paid, Transaction.raw_description.in_(numbers))
            else:
                own = and_(own, or_(Transaction.property_item.is_(None), ~paid))
            if result.statement is None:
                own = and_(own, ~Transaction.raw_action.startswith(CORRECTION_ACTION))
            # else: a report that states the fund's balances and deposits replaces any
            # correction typed inside its window: the rows would break its chain.
        if result.parser_version.startswith(MANUAL_PREFIX):
            own = and_(own, added_rows.not_added())  # only a report replaces an added row
        existing = self.session.scalars(
            select(Transaction).where(Transaction.account_id == account_id, or_(*conditions), own)
        ).all()
        incoming_ids = [RowIdentity.of(r) for r in result.transactions]
        incoming_fps = fingerprints(account_id, incoming_ids)
        # A stored row compares under the key the file names its security by (an ISIN, say,
        # for a security stored by its symbol or TASE number).
        refs = {r.security.key: r.security for r in result.transactions if r.security}
        file_keys = {
            security.id: key
            for key, ref in refs.items()
            if (security := self._find_security(ref)) is not None
        }
        found = diff(
            [
                Keyed(t.fingerprint, _stored_identity(self.session, t, file_keys), t)
                for t in existing
            ],
            [
                Keyed(fp, ident, row)
                for fp, ident, row in zip(
                    incoming_fps, incoming_ids, result.transactions, strict=True
                )
            ],
            start,
            end,
        )
        # Same identity, other fields differ (a fee, a tax, a price, the raw row after a parser
        # fix): a refresh, applied in place on commit.
        Pair = tuple[Keyed[Transaction], Keyed[ParsedTransaction]]
        same: list[Pair] = []
        refreshed: list[Pair] = []
        for old, new in found.unchanged:
            fields = _transaction_fields(new.item, new.fingerprint)
            fields["security_id"] = self._lookup_security_id(new.item.security)
            compared = fields
            old_raw = old.item.raw_json or {}
            refolded = old_raw.get("self") and old.item.value_date != date.fromisoformat(
                str(old_raw.get("parsed_date", old.item.value_date.isoformat()))
            )
            if old_raw.get("date_basis") == MATCHED or refolded:
                # Dated by its other side since: the same row as the file's estimate. Commit
                # writes the estimate back and matching runs again.
                compared = {**fields, "value_date": old.item.value_date}
                compared["raw_json"] = old.item.raw_json
            (refreshed if _differs(old.item, compared) else same).append((old, new))
        found.unchanged, found.refreshed = same, refreshed
        return found

    def commit(self, imp_id: int, *, backup: bool = True, seen: str | None = None) -> Preview:
        """`backup=False` only for the later files of one approval, whose first file's commit
        took the backup (30 are kept: one per file would push out every earlier one).
        `seen`: the token of the approved preview (PreviewChangedError, see `changes_unseen`).

        Commits of a portfolio run one at a time, whoever calls (the app, the CLI): no constraint
        stops the same transaction ids landing in two of its accounts, only the check in `_diff`,
        so the lock is taken before it and held until the caller's commit or rollback."""
        self.session.flush()  # expiring would drop unsaved changes
        lock_portfolio(self.session, self.session.get_one(Portfolio, self.portfolio_id))
        self.session.expire_all()  # what was read before the lock may have changed since
        imp = self._import(imp_id)
        account_id = imp.account_id
        if imp.parser_version in PROPERTY_VERSIONS:
            done = self._commit_property(imp, backup=backup)
        else:
            done = self._commit(imp_id, nested=False, backup=backup, seen=seen)
        # The account's other files with a period tik suggested may now continue this one.
        for other in self.session.scalars(
            select(Import).where(
                Import.portfolio_id == self.portfolio_id,
                Import.account_id == account_id,
                Import.status == ImportStatus.STAGED,
            )
        ).all():
            self._suggest_period(other)
        # What this account now holds changes what its other staged files and the ones with no
        # account say (the window they replace, the account they match): their previews are due.
        # Not recomputed here: an approval of many files would do it once per file.
        mark_previews_due(
            self.session,
            self.portfolio_id,
            accounts=[] if account_id is None else [account_id],
            accountless=True,
            other_accounts=True,
            except_id=imp_id,
        )
        return done

    def _commit(
        self,
        imp_id: int,
        *,
        nested: bool,
        replay: bool = False,
        backup: bool = True,
        seen: str | None = None,
    ) -> Preview:
        """Commit an import; `nested` when committing a report again from another's commit
        (its backup and re-dating are the outer commit's); `replay` for a rebuild, which took
        one backup for everything and has no newer import to protect from an old file."""
        if not nested and not replay:  # the outer commit's, or nobody else writes
            imp = self._import(imp_id)
            self._decide(imp, self._parse(imp))
            self._lock_changed(imp)
        preview = self.preview(imp_id)
        if seen is not None and preview.changes_unseen(seen):  # known only once they are held
            raise PreviewChangedError(
                "it now changes a security that others hold, or what you picked, or moves dividends"
            )
        if preview.blockers:
            raise ImportError_("can't commit yet: " + "; ".join(preview.blockers))
        imp = self._import(imp_id)
        if not nested and not replay:
            self._check_refresh(imp)
        result = self._parse(imp)
        assert imp.account_id is not None
        if backup and not nested and not replay:
            self.backup()
        if result.opened is not None:  # the report states the account's opening day
            account = self.session.get(Account, imp.account_id)
            if account is not None and account.opened_at is None:
                account.opened_at = result.opened
        dated_before = dated_rows(self.session, self.portfolio_id)
        claims.forget_import(self.session, imp.id, but=self._still_said(result))
        self._agreed.clear()
        if result.report_kind is ReportKind.TRANSACTIONS:
            assert preview.diff is not None
            # Window replacement: removed rows go and added rows come in. Every matched row
            # (changed, refreshed or unchanged) is updated in place with the file's fields, keeping
            # its id and notes, so nothing attached to it is lost and nothing goes stale.
            d = preview.diff
            for old in d.removed:
                self.remove_row(old.item)
            self.session.flush()
            self._settle_currencies(result, imp.id)
            for old, new in [*d.changed, *d.refreshed, *d.unchanged]:
                stored = old.item
                before = (stored.value_date, stored.type, stored.quantity, stored.security_id)
                for name, value in _transaction_fields(new.item, new.fingerprint).items():
                    setattr(stored, name, value)
                stored.security_id = self._security_id(new.item.security, imp.id)
                after = (stored.value_date, stored.type, stored.quantity, stored.security_id)
                if before != after:
                    # The user answered about another row: the question returns.
                    clear_outcome(stored)
                if stored.transfer_ref is not None and before != after:
                    # Matched in place with other units (or type): a derived arrival copied the
                    # old ones, so drop it; it is suggested again if still needed.
                    for other in self.session.scalars(
                        select(Transaction).where(Transaction.transfer_ref == stored.transfer_ref)
                    ):
                        if other is not stored and remove_derived(self.session, other):
                            stored.transfer_ref = None
                stored.security_id = self._security_id(new.item.security, imp.id)
                stored.import_id = imp.id
            self.session.flush()
            for new in d.added:
                self._add_row(imp, new.item, new.fingerprint)
        if result.report_kind is ReportKind.HOLDINGS or _has_snapshot(result):
            self._write_snapshot(imp, result)
        if is_mortgage(result.parser_version):
            self._write_mortgage(imp, result)
        self._move_dividends(preview.diff)
        stored_matches.record(self.session, imp, result)
        self.session.execute(delete(StagedTransaction).where(StagedTransaction.import_id == imp.id))
        imp.status = ImportStatus.COMMITTED
        # The balances as committed: a restated opening depends on reports committed since staging.
        # So does its count of rows, by which `live_reports` knows a replaced report.
        imp.summary_json = {
            **self._summary(imp),
            "statement": _statement_json(result),
            "rows": len(result.transactions),
        }
        if result.added is not None:
            # What each row was saved as: the account's reports may differ when a rebuild reads it.
            assert preview.diff is not None
            kinds = {
                str(k.item.file_row_index): added_rows.Kind.CORRECTION.value
                if k.item.raw_action.startswith(CORRECTION_ACTION)
                else added_rows.Kind.HISTORY.value
                for k in preview.diff.added
            }
            given = {**added_rows.answers(imp), added_rows.KINDS: kinds}
            imp.summary_json = {**imp.summary_json, added_rows.ADDED: given}
        if not (nested or replay):  # a recommit or a rebuild keeps the order it first had
            imp.summary_json = {**imp.summary_json, COMMITTED_SEQ: self._next_seq()}
        self.session.flush()
        self._plan, self._recorded = Plan(), {}
        self._restate_next(imp)
        if nested:
            return preview
        self.derive()
        if not replay and imp.account_id is not None:  # a report may have replaced the last of them
            added_rows.end_unneeded(self.session, imp.account_id)
        dated_after = dated_rows(self.session, self.portfolio_id)
        # Rows whose date moved: an estimate matched (this file's or an earlier one's), or put
        # back. A re-imported row matched again, as before, didn't move.
        preview.redated = sum(
            1
            for i, (day, basis) in dated_after.items()
            if dated_before.get(i) != (day, basis) and (i in dated_before or basis == MATCHED)
        )
        return preview

    def _add_row(self, imp: Import, row: ParsedTransaction, fingerprint: str) -> None:
        self.session.add(
            Transaction(
                account_id=imp.account_id,
                import_id=imp.id,
                security_id=self._security_id(row.security, imp.id),
                **_transaction_fields(row, fingerprint),
            )
        )

    def read_again(self, imp: Import) -> ParseResult:
        """A saved batch of added rows, or a manual file, with its answers
        (`ingest/added_answers.py`)."""
        return self._parse(imp)

    def reports_for(self, imp: Import, result: ParseResult) -> added_rows.Reports:
        return self._reports(imp, result)

    def save_row(self, imp: Import, row: ParsedTransaction, fingerprint: str) -> None:
        """Save one more row of an import that was saved: its security as the import's own commit
        finds it."""
        one = ParseResult(imp.institution or Institution.OTSAR, ReportKind.TRANSACTIONS, "")
        one.transactions = [row]
        self._decide(imp, one)
        self._settle_currencies(one, imp.id)
        self._add_row(imp, row, fingerprint)
        self._plan, self._recorded = Plan(), {}
        self.session.flush()

    def record_matches(self, imp: Import) -> None:
        """Which security each name of a saved batch is on, again after its rows changed."""
        stored_matches.record(self.session, imp, self._parse(imp))

    def remove_row(self, row: Transaction) -> None:
        """Delete a saved row, with what hung on it: the other side of a confirmed pair is free
        again, and an arrival tik made for it goes."""
        if row.transfer_ref is not None:  # the other side is no longer paired
            for other in self.session.scalars(
                select(Transaction).where(Transaction.transfer_ref == row.transfer_ref)
            ).all():
                if other is not row and not remove_derived(self.session, other):
                    other.transfer_ref = None
        self.session.delete(row)

    def derive(self) -> None:
        """What tik works out from all the saved rows, again after they change."""
        derive_unreported(self.session, self.portfolio_id)
        derive_track_estimates(self.session, self.portfolio_id)
        derive_typed_rows(self.session, self.portfolio_id)
        match_estimated_dates(self.session, self.portfolio_id)

    def _lock_changed(self, imp: Import) -> None:
        """Hold the import's securities before who else holds them is decided: another portfolio's
        import that is adding one finishes first. All of them, in one order, also those it only
        adds rows of, so two imports never wait for each other. Also the one that has a report's
        ISIN when the report is for another listing: an admin who is accepting its currency waits
        for a listing this import creates, or the import sees the answer."""
        self._held.clear()
        ids: set[int] = set()
        for ref in self._refs(self._parse(imp)):
            if ref.isin:
                ids.update(
                    self.session.scalars(select(Security.id).where(Security.isin == ref.isin))
                )
            security = self._find_security(ref)
            if security is None:
                continue
            ids.add(security.id)
            ids |= {p.other.id for p in self._proposals(security, ref) if p.other}
        ids |= {move.old for move in self._plan.moves}
        if ids:
            claims.lock_securities(self.session, *ids)
            self._held.clear()

    def _next_seq(self) -> int:
        """The next commit number: imports commit in any order, and a rebuild replays them in
        that order (an older import without one was committed before all of these)."""
        return 1 + max(
            (int((j or {}).get(COMMITTED_SEQ, 0)) for j in self.session.scalars(
                select(Import.summary_json)
            )), default=0)  # fmt: skip

    def _write_snapshot(self, imp: Import, result: ParseResult) -> None:
        """Replace the account's holdings on the report's date, and its reported cash in the
        currencies the report has."""
        assert imp.as_of is not None
        self.session.execute(
            delete(HoldingsSnapshot).where(
                HoldingsSnapshot.account_id == imp.account_id,
                HoldingsSnapshot.as_of == imp.as_of,
            )
        )
        # Reported cash is replaced only for the currencies this report has: a holdings
        # report without cash lines must not wipe another report's cash for the same date.
        reported = {c.currency for c in result.cash if not c.display_only}
        self.session.execute(
            delete(CashSnapshot).where(
                CashSnapshot.account_id == imp.account_id,
                CashSnapshot.as_of == imp.as_of,
                CashSnapshot.source == CashSource.REPORTED,
                CashSnapshot.currency.in_(reported),
            )
        )
        self._settle_currencies(result, imp.id)
        taken_over = self._taken_over(imp)
        for h in result.holdings:
            if taken_over:  # no row, nor an empty security, but what it says is still said
                if self._find_security(h.security) is not None:
                    self._security_id(h.security, imp.id)
                continue
            security_id = self._security_id(h.security, imp.id)
            assert security_id is not None
            # Asked of the database: a row written before may have moved here in a merge.
            if self.session.scalar(
                select(HoldingsSnapshot.id).where(
                    HoldingsSnapshot.account_id == imp.account_id,
                    HoldingsSnapshot.as_of == imp.as_of,
                    HoldingsSnapshot.security_id == security_id,
                )
            ):
                security = self.session.get_one(Security, security_id)
                raise SecurityTwiceError(security.name, security_id)
            self.session.add(
                HoldingsSnapshot(
                    account_id=imp.account_id,
                    import_id=imp.id,
                    as_of=imp.as_of,
                    security_id=security_id,
                    quantity=h.quantity,
                    price=h.price,
                    price_unit=h.security.price_unit,
                    value_ils=h.value_ils,
                    value_ccy=h.value_ccy,
                    cost_basis_ils=h.cost_basis_ils,
                )
            )
        for c in result.cash:
            if not c.display_only:
                self.session.add(
                    CashSnapshot(
                        account_id=imp.account_id,
                        import_id=imp.id,
                        as_of=imp.as_of,
                        currency=c.currency,
                        amount=c.amount,
                        source=CashSource.REPORTED,
                    )
                )

    def _write_mortgage(self, imp: Import, result: ParseResult) -> None:
        """Keep what a statement says of each loan's year, or a notice of its month, in place of
        what an earlier file said of the same."""
        assert imp.account_id is not None
        # A prepared year goes also when its loan's number is only written otherwise, as its
        # payments did (`_diff`): the bank itself may write one loan in two ways.
        years, _ = self._saved_mortgage(imp.account_id, result, prepared=True)
        self.session.execute(delete(LoanYear).where(LoanYear.id.in_({y.id for y in years})))
        if result.prepared is None:
            self._name_prepared(imp.account_id, result)
        for loan in result.loans:
            self.session.execute(
                delete(LoanYear).where(
                    LoanYear.account_id == imp.account_id,
                    LoanYear.number == loan.number,
                    LoanYear.year == loan.year,
                )
            )
            self.session.add(LoanYear(account_id=imp.account_id, import_id=imp.id, **asdict(loan)))
        if (notice := result.notice) is not None:
            same = [n.id for n in self._same_notices(imp.account_id, notice)]
            self.session.execute(delete(LoanNotice).where(LoanNotice.id.in_(same)))
            self.session.add(
                LoanNotice(
                    account_id=imp.account_id,
                    import_id=imp.id,
                    bank_account=notice.bank_account,
                    month=notice.month,
                    interest=notice.interest,
                    fees=notice.fees,
                )
            )

    def _name_prepared(self, account_id: int, result: ParseResult) -> None:
        """The bank's own spelling of a loan's number, also on the prepared years of that loan."""
        keys = Counter(loan_key(x.number) for x in result.loans)
        official = {k: x.number for x in result.loans if keys[k := loan_key(x.number)] == 1}
        prepared = self.session.scalars(
            select(LoanYear)
            .join(Import, Import.id == LoanYear.import_id)
            .where(LoanYear.account_id == account_id, Import.parser_version == PREPARED_MORTGAGE)
        ).all()
        # Two of one loan's year were saved before the second replaced the first (#477): they
        # keep their spellings until a rebuild, since a year can't have the same number twice.
        of_year = Counter((loan_key(y.number), y.year) for y in prepared)
        for stored in prepared:
            key = loan_key(stored.number)
            number = official.get(key, stored.number)
            if number == stored.number or of_year[key, stored.year] > 1:
                continue
            for row in self.session.scalars(
                select(Transaction).where(
                    Transaction.account_id == account_id,
                    Transaction.import_id == stored.import_id,
                    Transaction.raw_description == stored.number,
                )
            ):
                row.raw_description = number
                row.raw_json = {**(row.raw_json or {}), "loan": number}
            stored.number = number
        self.session.flush()

    def _mortgage_notes(self, account: Account, result: ParseResult) -> list[Note]:
        """What a mortgage's file says, as it has no rows of its own to show (a notice) or they
        don't say it (a statement's balance), and where it doesn't fit what is stored."""
        ccy = account.base_currency
        if (notice := result.notice) is not None:
            notes = [
                Note(
                    "mortgage_notice",
                    f"interest of {notice.interest:,.2f} {ccy} on the mortgage in "
                    f"{notice.month:%m/%Y}",
                    month=notice.month,
                    amount=notice.interest,
                    currency=ccy,
                )
            ]
            for amount in self._other_notices(account, notice):
                notes.append(
                    Note(
                        "mortgage_notice_added",
                        f"another bank account's notice has {amount:,.2f} {ccy} for that month, "
                        "and the two add up",
                        month=notice.month,
                        amount=amount,
                        currency=ccy,
                    )
                )
            old = next(iter(self._same_notices(account.id, notice)), None)
            if old is not None and old.interest != notice.interest:
                notes.append(
                    Note(
                        "mortgage_notice_replaced",
                        f"this replaces the saved notice's {old.interest:,.2f} {ccy} for that "
                        "month",
                        month=notice.month,
                        amount=old.interest,
                        currency=ccy,
                    )
                )
            if old is not None and old.fees != notice.fees:
                notes.append(
                    Note(
                        "mortgage_notice_fees_replaced",
                        f"its fees of {notice.fees:,.2f} {ccy} replace the saved notice's "
                        f"{old.fees:,.2f} {ccy} for that month",
                        month=notice.month,
                        amount=notice.fees,
                        old_amount=old.fees,
                        currency=ccy,
                    )
                )
            return notes
        year = result.loans[0].year
        owed = sum(
            (
                x.owed_principal + x.owed_indexation + x.owed_arrears + x.owed_late_interest
                for x in result.loans
            ),
            Decimal(0),
        )
        return [
            Note(
                "mortgage_statement",
                f"{owed:,.2f} {ccy} owed on {date(year, 12, 31):%d/%m/%Y}",
                day=date(year, 12, 31),
                amount=owed,
                currency=ccy,
            ),
            *self._loans_elsewhere(account, result),
        ]

    def _waiting_mortgage_files(self) -> Sequence[Import]:
        return self.session.scalars(
            select(Import)
            .where(
                Import.portfolio_id == self.portfolio_id,
                Import.account_id.is_not(None),
                or_(
                    Import.parser_version.startswith(MORTGAGE_PREFIX),
                    Import.parser_version == PREPARED_MORTGAGE,
                ),
                Import.status == ImportStatus.STAGED,
            )
            .order_by(Import.id)
        ).all()

    def _other_notices(self, account: Account, notice: NoticeRead) -> list[Decimal]:
        """The interest on the same month's notices of the property's other bank accounts, saved
        or waiting. One for each account: a waiting notice replaces the saved one."""
        found = {
            bank_account_key(old.bank_account): old.interest
            for old in self.session.scalars(
                select(LoanNotice)
                .join(Import, Import.id == LoanNotice.import_id)
                .where(LoanNotice.account_id == account.id, LoanNotice.month == notice.month)
                # Of one account's two, the one that counts last, as in `load_home`.
                .order_by((Import.parser_version == PREPARED_MORTGAGE).desc(), LoanNotice.id)
            )
        }
        for other in self._waiting_mortgage_files():
            said = (other.summary_json or {}).get(MORTGAGE_NOTICE)
            if said and other.account_id == account.id and said["month"] == str(notice.month):
                found[bank_account_key(said["bank_account"])] = Decimal(said["interest"])
        mine = bank_account_key(notice.bank_account)
        return [amount for bank, amount in sorted(found.items()) if bank != mine]

    def _loans_elsewhere(self, account: Account, result: ParseResult) -> list[Note]:
        """The statement's loans that another property's files have too, saved or waiting: both
        properties would owe them."""
        keys = {f"loan {loan_key(x.number)}": x.number for x in result.loans}
        saved = self.session.execute(
            select(LoanYear.number, Account.id, Account.display_name)
            .join(Account, Account.id == LoanYear.account_id)
            .where(Account.portfolio_id == self.portfolio_id, Account.id != account.id)
        )
        found = {
            (keys[key], home, name)
            for number, home, name in saved
            if (key := f"loan {loan_key(number)}") in keys
        }
        for other in self._waiting_mortgage_files():
            if other.account_id != account.id and other.account_id is not None:
                name = self._account(other.account_id).display_name
                shared = keys.keys() & _plain_keys((other.summary_json or {}).get(MORTGAGE_KEYS))
                found |= {(keys[key], other.account_id, name) for key in shared}
        return [
            Note(
                "mortgage_loan_elsewhere",
                f"loan {number} is also on a statement of {name}: both would owe it. Is this the "
                "right property?",
                loan=number,
                property_name=name,
            )
            for number, _, name in sorted(found)
        ]

    def _mark_mortgage_alike(self, imp: Import) -> None:
        """Other waiting mortgage files may say something of this one, which was just read, moved
        or discarded: a notice of the same month, a statement with one of its loans."""
        if not is_mortgage(imp.parser_version):
            return
        mine = self._summary(imp)
        keys = _plain_keys(mine.get(MORTGAGE_KEYS))
        month = (mine.get(MORTGAGE_NOTICE) or {}).get("month")
        alike = []
        for other in self._waiting_mortgage_files():
            theirs = self._summary(other)
            if other.id != imp.id and (
                keys & _plain_keys(theirs.get(MORTGAGE_KEYS))
                or (month and (theirs.get(MORTGAGE_NOTICE) or {}).get("month") == month)
            ):
                alike.append(other.id)
        mark_previews_due(self.session, self.portfolio_id, imports=alike)

    def _taken_over(self, imp: Import) -> bool:
        """Whether this is a rebuild and a report still to be read again replaces all of this
        one's holdings, as it did before. Nothing then says where its rows were, and an answer or
        a merge since may have made two of its listings one (#184): it was saved and leaves no
        rows, so that stops nothing. Also when the later one has no holdings at all (#209)."""
        were_on = self.were_on or {}

        def had_holdings(import_id: int) -> bool:
            return any(currency is None for _, currency in were_on.get(import_id, ()))

        if self.were_on is None or had_holdings(imp.id):
            return False

        def replaces(other: Import) -> bool:
            if had_holdings(other.id):
                return True
            if COMMITTED_SEQ not in (other.summary_json or {}):
                return False  # a held file: never saved
            result = self._read_before(other)
            return result is not None and (
                result.report_kind is ReportKind.HOLDINGS or _has_snapshot(result)
            )

        later = select(Import).where(
            Import.id != imp.id,
            Import.account_id == imp.account_id,
            Import.as_of == imp.as_of,
            Import.status == ImportStatus.STAGED,
        )
        return any(replaces(other) for other in self.session.scalars(later))

    def _next_report(self, imp: Import) -> Import | None:
        """The account's report starting the day after this one ends, unless replaced."""
        if imp.account_id is None or imp.period_to is None:
            return None
        later = self._live_statements(imp.account_id, period_from=imp.period_to + timedelta(days=1))
        return max(later, key=lambda o: (o.period_to or date.min, o.id)) if later else None

    def _restated_rows(self, account_id: int, day: date) -> list[Decimal]:
        return list(
            self.session.scalars(
                select(Transaction.amount_ccy).where(
                    Transaction.account_id == account_id,
                    Transaction.raw_action == RESTATED,
                    Transaction.value_date == day,
                )
            )
        )

    def _next_restatement(self, imp: Import, closing: Decimal, rounded: bool) -> Note | None:
        """What committing this report, closing at `closing`, does to the next report's restated
        opening, when it changes it (for the preview)."""
        nxt = self._next_report(imp)
        if nxt is None or nxt.period_from is None:
            return None
        assert imp.account_id is not None
        stated = (nxt.summary_json or {})["statement"]
        opening = Decimal(stated.get("stated_opening") or stated["opening"])
        gap = _restated_gap(opening, bool(stated["rounded"]), closing, rounded)
        have = self._restated_rows(imp.account_id, nxt.period_from)
        if [gap] == have or (gap is None and not have):
            return None
        day = f"{nxt.period_from:%d/%m/%Y}"
        if gap is None:
            return Note(
                "next_restatement_goes",
                f"{nxt.file_name} then starts where this file ends: its restated row on {day} goes",
                file_name=nxt.file_name,
                date=nxt.period_from,
            )
        return Note(
            "next_restated",
            f"{nxt.file_name} starts ₪{abs(gap):,} {'below' if gap < 0 else 'above'} this "
            f"file's closing: the fund restated it; booked as money "
            f"{'out' if gap < 0 else 'in'} on {day}",
            file_name=nxt.file_name,
            date=nxt.period_from,
            amount=abs(gap),
            direction="out" if gap < 0 else "in",
        )

    def _restate_next(self, imp: Import) -> None:
        """The account's report that starts the day after this one ends, if committed before
        it: whether its opening is restated depends on this report's closing, so it is committed
        again when its restated row should change. Imports in any order end up the same."""
        nxt = self._next_report(imp)
        if nxt is None or nxt.period_from is None:
            return
        result = self._parse(nxt)
        want = [r.amount_ccy for r in result.transactions if r.raw_action == RESTATED]
        assert imp.account_id is not None
        if want == self._restated_rows(imp.account_id, nxt.period_from):
            return
        nxt.status = ImportStatus.STAGED
        self._restage(nxt, result)
        self._commit(nxt.id, nested=True)

    def replay(self, imp: Import, *, commit: bool) -> None:
        """Read a staged import again from its raw file, for a rebuild (its transactions are gone):
        with the account, period, holdings date and row dates it already has, and no backup.
        The rebuild sets the imports it commits again to staged first, so each one sees only
        what was committed before it, as when it was first imported. `commit`: commit it (a
        blocker or a read error raises, ImportError_ or the parser's error); else it stays held.
        A corrections file committed again goes without its rows inside a report's period; a
        held one still says so in its preview."""
        if imp.portfolio_id != self.portfolio_id:
            raise ImportError_(f"import {imp.id} belongs to another portfolio")
        self._replaying = imp.id if commit else None
        try:
            self._restage(self._import(imp.id), self._parse(imp))
            if commit:
                self._commit(imp.id, nested=False, replay=True)
            else:  # its rows may read differently now: a period tik suggested follows them
                self._suggest_period(imp)
        finally:
            self._replaying = None

    def discard(self, imp_id: int) -> None:
        """Discard a staged file. The change is conditional on it still being staged in the
        database (not on what this session read), and out of any run: a worker that saved it
        meanwhile is never overwritten, nor a file just approved (ImportError_)."""
        imp = self._import(imp_id)
        taken = self.session.execute(
            update(Import)
            .where(
                Import.id == imp.id,
                Import.status == ImportStatus.STAGED,
                Import.commit_run_id.is_(None),  # approved meanwhile: the run's to handle
            )
            .values(status=ImportStatus.DISCARDED)
            .execution_options(synchronize_session="fetch")
        )
        if taken.rowcount != 1:  # type: ignore[attr-defined]
            raise ImportError_(f"import {imp_id} is no longer staged")
        self.session.execute(delete(StagedTransaction).where(StagedTransaction.import_id == imp.id))
        self.session.flush()
        self._release_number(imp)
        self._mark_mortgage_alike(imp)
        if imp.parser_version == ADDED_VERSION and imp.account_id is not None:
            # A batch sent later may have left a row out as one of this one's.
            mark_previews_due(self.session, self.portfolio_id, accounts=[imp.account_id])

    def _say_ended(self, imp: Import, why: str) -> None:
        """Keep why a discarded import ended, when no person discarded it: what the assistant that
        sent it, or asked for the fetch that found it, is told of it."""
        summary = self._summary(imp)
        if (
            imp.parser_version in BATCH_VERSIONS
            or added_rows.is_sent(imp)
            or summary.get(FETCHED) is not None
        ):
            imp.summary_json = {**summary, added_rows.ENDED: why}

    def end_older_asked(self, imp: Import) -> None:
        """End the reports that assistants had tik fetch and that still wait, now that a fetch with
        the same keys brought `imp`, of the same account, when `imp` and the account's saved reports
        have all their days. Typed rows aren't a report, also where they cover a period: the waiting
        report's official rows would replace them. (Interactive Brokers writes the time into a
        report, so its bytes always differ, and a report of the last 365 days starts a day later
        each day.)"""
        mine = self._summary(imp)
        if imp.account_id is None or imp.period_from is None or imp.period_to is None:
            return
        others = self.session.scalars(
            select(Import).where(
                Import.portfolio_id == self.portfolio_id,
                Import.account_id == imp.account_id,
                Import.institution == imp.institution,
                Import.status.in_((ImportStatus.STAGED, ImportStatus.COMMITTED)),
                Import.id != imp.id,
                Import.period_from.is_not(None),
                Import.period_to.is_not(None),
            )
        ).all()
        saved = [
            days
            for i in others
            if i.status is ImportStatus.COMMITTED
            and not (i.parser_version or "").startswith(MANUAL_PREFIX)
            and (days := self._period(i))
        ]
        known = segments(Window(*days) for days in [*saved, (imp.period_from, imp.period_to)])
        for old in others:
            days, said = self._period(old), self._summary(old)
            if (
                old.status is ImportStatus.STAGED
                and days is not None
                and any(w.start <= days[0] and days[1] <= w.end for w in known)
                and added_rows.is_sent(old)
                and said.get(FETCHED) is not None
                and all(said.get(key) == mine.get(key) for key in (FETCHED, FETCHED_BY))
                and CREATED_ACCOUNT not in said  # the account would lose the file that made it
            ):
                with contextlib.suppress(ImportError_):  # saved, discarded or approved meanwhile
                    self.discard(old.id)
                    self._say_ended(old, "replaced")

    def discard_unread(self, imp_id: int) -> bool:
        """Discard a file nothing has staged: queued (no worker has it) or failed (only a notice),
        and let go of its raw copy if no other import needs it. False when it is neither any
        more: a worker took a queued file just now (the claim and this are one update each, so
        exactly one wins)."""
        taken = self.session.execute(
            update(Import)
            .where(
                Import.id == imp_id,
                Import.portfolio_id == self.portfolio_id,
                Import.status.in_((ImportStatus.QUEUED, ImportStatus.FAILED)),
            )
            .values(status=ImportStatus.DISCARDED, processing_since=None)
            .execution_options(synchronize_session="fetch")
        )
        if taken.rowcount != 1:  # type: ignore[attr-defined]
            return False
        self.session.flush()
        return True

    def release_raw(self, imp_id: int) -> None:
        """Let go of the raw copy of a file that was discarded unread (call after the discard is
        committed: the copy is gone for good)."""
        found = self.session.get_one(Import, imp_id)
        release_raw(self.session, self.raw, found, errors_keep=not self.settings.raw_bucket)

    def discard_stale(self, now: datetime) -> list[int]:
        """Discard the portfolio's imports staged more than STALE_AFTER ago, and its failed
        ones (only notices) as long after they failed; their ids. A file held for an answer (it
        has UNKNOWN actions) stays until the user answers or discards it, and its STALE_AFTER
        starts again when the last one is answered. A queued or processing file is never
        discarded: it is waiting for tik, not for the user."""
        held = select(StagedTransaction.import_id).where(
            StagedTransaction.type == TransactionType.UNKNOWN
        )
        staged = self.session.scalars(
            select(Import).where(
                Import.portfolio_id == self.portfolio_id,
                Import.status == ImportStatus.STAGED,
                Import.commit_run_id.is_(None),  # one waiting in a run is the worker's
                Import.id.not_in(held),
            )
        )
        stale: list[int] = []
        for imp in list(staged):
            if staged_since(imp) < now - stale_after(imp):
                try:
                    self.discard(imp.id)
                except ImportError_:  # saved or discarded meanwhile
                    continue
                self._say_ended(imp, "stale")
                stale.append(imp.id)
        failed = self.session.scalars(
            select(Import).where(
                Import.portfolio_id == self.portfolio_id, Import.status == ImportStatus.FAILED
            )
        )
        gone = [imp for imp in failed if staged_since(imp) < now - STALE_AFTER]
        for imp in gone:
            imp.status = ImportStatus.DISCARDED
            self.session.flush()
            release_raw(self.session, self.raw, imp, errors_keep=not self.settings.raw_bucket)
        return [*stale, *(imp.id for imp in gone)]

    # --- backups -------------------------------------------------------------------------------

    def backup(self) -> Path | None:
        """Copy the SQLite DB to backups/ before a commit; keep 30."""
        return backup_database(self.session, self.settings)


# Where the row sat in its file and its raw form differ between exports of the same history, so
# they don't make a row "refreshed" (commit still stores the latest file's versions of them).
_PROVENANCE = {"file_row_index", "raw_json"}


def mortgage_keys(result: ParseResult) -> list[str]:
    """What tells whose mortgage a file is of: its loans' numbers, or a notice's bank account."""
    if result.notice is not None:
        return [f"bank {result.notice.bank_account}"]
    return [f"loan {loan.number}" for loan in result.loans]


def loan_said(number: str, year: int) -> str:
    return f"loan {loan_key(number)} {year}"


def notice_said(bank_account: str, month: date) -> str:
    return f"account {bank_account_key(bank_account)} {month}"


def _plain_said(said: str) -> str:
    """Of `said_of_mortgage`, also when it was kept with the account's leading zeros."""
    if not said.startswith("account "):
        return said
    return f"account {bank_account_key(said.removeprefix('account '))}"


def said_of_mortgage(result: ParseResult) -> list[str]:
    """What a prepared document says, to compare with another: its loans' year, or its month."""
    if (notice := result.notice) is not None:
        return [notice_said(notice.bank_account, notice.month)]
    return [loan_said(x.number, x.year) for x in result.loans]


def _plain_keys(keys: Iterable[str] | None) -> set[str]:
    """Those of `mortgage_keys` as they are compared: a loan's or a bank account's number however it
    is written."""
    plain = {"loan": loan_key, "bank": bank_account_key}
    split = (key.split(" ", 1) for key in keys or ())
    return {f"{of} {plain[of](number)}" for of, number in split}


def _twice_note(name: str, security_id: int | None) -> Note:
    return Note(
        "security_twice",
        f"{name}: this report has it on more than one row. tik keeps one row of a security for "
        "a day and can't tell whether these add up, so the file can't be saved",
        security_id=security_id,
        security_name=name,
    )


def _running_balance(result: ParseResult) -> list[Step] | None:
    """The file's running-balance steps (Spark), for matching it to an account."""
    steps = []
    for t in result.transactions:
        balance = account_match.balance_of(t.raw.get(account_match.RUNNING_BALANCE))
        if balance is None or t.currency != "ILS":
            return None
        steps.append(Step(t.value_date, t.amount_ccy, balance))
    return steps or None


def staged_since(imp: Import) -> datetime:
    """When the 7 days before a stale discard started: the answer to a held file's last unknown
    action, else when the file became ready (staged or failed; the upload for a file from before
    the queue)."""
    answered = (imp.summary_json or {}).get("answered_at")
    return datetime.fromisoformat(answered) if answered else imp.ready_at or imp.imported_at


def stale_after(imp: Import) -> timedelta:
    """How long a staged file waits before it is discarded. What an assistant prepared or sent waits
    longer, as the person has no file to add again."""
    theirs = imp.parser_version in BATCH_VERSIONS or added_rows.is_sent(imp)
    return ADDED_STALE_AFTER if theirs else STALE_AFTER


def _sender(imp: Import | None) -> dict[str, Any]:
    """What a queued file's row says of the assistant that sent it, if one did."""
    if imp is None or not added_rows.is_sent(imp):
        return {}
    return {k: (imp.summary_json or {}).get(k) for k in (added_rows.SENT, added_rows.ASSISTANT)}


def _replaced(done: Import, d: Diff[Transaction, ParsedTransaction]) -> bool:
    """Whether a newer import holds rows of `done`'s period: it replaced that file."""
    stored = [old.item for old in d.removed] + [
        old.item for old, _ in [*d.changed, *d.refreshed, *d.unchanged]
    ]
    return any(t.import_id != done.id for t in stored)


def _differs(stored: Transaction, fields: dict[str, Any]) -> bool:
    return any(
        getattr(stored, name) != value for name, value in fields.items() if name not in _PROVENANCE
    )


def _escape(text: str) -> str:
    import re

    return re.escape(text)


def _stored_identity(
    session: Session, t: Transaction, file_keys: dict[int, str] | None = None
) -> RowIdentity:
    """A stored row as its file reads it: a date matched to another account's movement since
    is compared as the estimate the file gives, and its security by the file's key for it."""
    key = CASH_KEY
    if t.security_id is not None:
        security = session.get(Security, t.security_id)
        assert security is not None
        key = (file_keys or {}).get(t.security_id) or (
            security.tase_number or security.symbol or CASH_KEY
        )
    raw = t.raw_json or {}
    matched = raw.get("date_basis") == MATCHED and raw.get("estimated_date")
    own = raw.get("self") and raw.get("parsed_date")  # dated by tik, moved with a transfer out
    return RowIdentity(
        value_date=date.fromisoformat(raw["estimated_date"])
        if matched
        else date.fromisoformat(raw["parsed_date"])
        if own
        else t.value_date,
        security_key=key,
        type=t.type.value,
        raw_action=t.raw_action,
        quantity=t.quantity,
        amount_ccy=t.amount_ccy,
        external_id=t.external_id,
        currency=t.currency,
        property_item=t.property_item,
        outside_cash=t.outside_cash,
    )


def _transaction_fields(row: ParsedTransaction, fingerprint: str) -> dict[str, Any]:
    return {
        "fingerprint": fingerprint,
        "external_id": row.external_id,
        "group_ref": row.group_ref,
        "file_row_index": row.file_row_index,
        "trade_date": row.trade_date,
        "value_date": row.value_date,
        "settle_date": row.settle_date,
        "ts_utc": row.ts_utc,
        "type": row.type,
        "raw_action": row.raw_action,
        "raw_description": row.raw_description,
        "quantity": row.quantity,
        "price": row.price,
        "price_unit": row.price_unit,
        "currency": row.currency,
        "amount_ccy": row.amount_ccy,
        "amount_ils": row.amount_ils,
        "fx_rate": row.fx_rate,
        "commission": row.commission,
        "custody_fee": row.custody_fee,
        "tax_il": row.tax_il,
        "tax_foreign": row.tax_foreign,
        "property_item": row.property_item,
        "outside_cash": row.outside_cash,
        "raw_json": row.raw,
    }
