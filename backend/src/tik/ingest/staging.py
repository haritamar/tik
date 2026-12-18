"""The import flow: stage → (assign account, period, map actions) → preview → commit.

Nothing reaches `transactions` or snapshots before `commit`. Every step re-parses the stored raw
file through `parse_file` (parse → classify with the current mappings → finalize), so mapping
an action and re-running always applies every parser check. See docs/plan/06-import-pipeline.md,
"Import pipeline".
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, exists, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from tik.access import demo_ids, lock_portfolio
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
    Portfolio,
    Security,
    SecurityClaim,
    StagedTransaction,
    Transaction,
)
from tik.importers.base import (
    ParsedTransaction,
    ParseError,
    ParseResult,
    ReportFile,
    SecurityRef,
    Statement,
)
from tik.importers.detect import UnrecognizedFormatError, parse_file
from tik.importers.kraken import LOCAL_TZ
from tik.importers.manual import CORRECTION_ACTION, CORRECTION_VERSION, MANUAL_PREFIX
from tik.importers.manual import VERSION as HISTORY_VERSION
from tik.importers.mapping import MappingRule, classify_row, matches, unknown_actions
from tik.importers.phoenix import RESTATED, TRACK_REPORTS
from tik.importers.workbook import WorkbookError
from tik.ingest import account_match, claims, stored_matches
from tik.ingest.estimates import MATCHED, dated_rows, match_estimated_dates
from tik.ingest.fingerprint import CASH_KEY, RowIdentity, fingerprints
from tik.ingest.merge_securities import (
    MergeConflictError,
    can_merge,
    held_together,
    merge_security,
    merged_currency,
    merged_symbol,
    real_symbol,
    same_listing,
    same_prices,
)
from tik.ingest.queue import mark_previews_due, release_raw
from tik.ingest.raw_store import raw_store, sha256_hex
from tik.ingest.window_replace import Diff, Keyed, diff, in_window
from tik.marketdata.kinds import DERIVED_KINDS, kind_from_catalog, reclassify
from tik.marketdata.tase import is_tase_number
from tik.notes import Note
from tik.reconcile.chains import Step
from tik.reconcile.quiet import MAX_DAYS
from tik.reconcile.track_estimate import TRACK_ACTIONS, derive_track_estimates
from tik.reconcile.transfers import DERIVED_ARRIVAL, clear_outcome, remove_derived
from tik.reconcile.unreported import UNREPORTED_PARSER, _live_reports, derive_unreported
from tik.text import normalize_text

USER_PRIORITY = 10  # a user's mapping wins over seed rows (priority 0)
GAP_PRIORITY = -1  # one that only fills in what no seed row knows (`_answer_scopes`)
SIGN_CONDITIONS = (MappingCondition.AMOUNT_POSITIVE, MappingCondition.AMOUNT_NEGATIVE)


EXPORT_LAG = timedelta(days=7)  # a last row this close to the upload: exported to that day
STALE_AFTER = timedelta(days=7)  # a staged import nobody finished is discarded after this


MAPPING_KEY_BYTES = 1200  # each of a mapping's action and escaped description, in UTF-8


class ImportError_(RuntimeError):
    """The import can't proceed; the message says why and what to do."""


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
REFRESH_KEEPS = ("period_source", "row_dates")
FETCHED = "fetched"  # in summary_json: "kraken" / "ibkr" for a report tik fetched itself
FETCHED_BY = "fetched_by"  # hosted: the id of the user whose keys fetched it
RAW_RESTORED = "raw_restored"  # an upload put back a missing raw copy of an imported file
CREATED_ACCOUNT = "created_account_id"  # in summary_json: the account made for this file
COMMITTED_SEQ = "committed_seq"  # in summary_json: the order imports were committed in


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
# And those of what a person picked: a commit whose preview didn't say them is shown again.
UNSEEN_REFUSED = FOR_ALL_NOTES | {"currency_replaced", "kind_replaced"}

# Warnings that say a commit rewrites something stored that the diff doesn't show: rows typed by
# hand, a currency or a kind picked by hand, the next report's restated opening, a fact or a merge
# that also changes what other portfolios see (an admin's import: committing it confirms that).
REPLACING_NOTES = FOR_ALL_NOTES | {
    "corrections_replaced_by_report",
    "currency_replaced",
    "kind_replaced",
    "next_restated",
    "next_restatement_goes",
}


@dataclass(frozen=True)
class Proposal:
    """What a report's reference says of a stored security that isn't stored: `other` is the
    security that already has the ISIN (the two are one), or for a currency, that same security
    when a report stated another currency for it. `merged`: for another fact than the ISIN, the
    security this import merges into the one the report names, whatever is known of it. `second`: a
    currency stated beside the one the same file settles (`_own_currencies`)."""

    field: ClaimField
    value: str
    other: Security | None = None
    merged: Security | None = None
    second: bool = False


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

    @property
    def blockers(self) -> list[str]:
        out: list[str] = [*self.conflicts]
        if self.account_id is None:
            out.append("assign an account")
        if self.report_kind is ReportKind.TRANSACTIONS and self.period is None:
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
            sorted([k.fingerprint, k.identity.type] for k in rows),
        ]
        return ".".join([_digest(content), *sorted({_digest([w.code, w]) for w in self.warnings})])

    def changes_unseen(self, token: str) -> bool:
        """Whether it would change a security for every holder, or a kind or currency the user
        picked, which the preview with this token didn't say (someone else has imported it, or
        the user has answered, since)."""
        seen = set(token.split(".")[1:])
        return any(
            w.code in UNSEEN_REFUSED and _digest([w.code, w]) not in seen for w in self.warnings
        )

    def still_as_seen(self, token: str) -> bool:
        """Whether the file does what the preview with this token said: the same rows to the same
        place, with no warning that wasn't shown. One that is gone, or rows another file has
        added meanwhile, don't matter."""
        seen_content, *seen = token.split(".")
        content, *warnings = self.token.split(".")
        return content == seen_content and set(warnings) <= set(seen)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, default=str).encode()).hexdigest()[:16]


def _default_kind(key: str, is_tase: bool, currency: str | None) -> SecurityKind:
    """The kind of a new security no report classified: crypto outside TASE; on TASE the fund
    catalog's (ETF when it isn't listed, or when the number is a broker's own for a foreign
    security; `reclassify` then looks at how it is priced)."""
    if not is_tase:
        return SecurityKind.CRYPTO
    return (kind_from_catalog(key) if is_tase_number(key, currency) else None) or SecurityKind.ETF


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
    return [
        MappingRule(
            m.institution,
            m.raw_action,
            m.normalized_type,
            m.condition,
            m.description_regex,
            m.priority,
        )
        for m in session.scalars(select(ActionMapping).where(which))
    ]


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


class ImportService:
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
        own (tests). `admin`: whoever imports may change shared facts of a security for
        everyone, and the preview says what committing changes. `holders` (a rebuild's, which
        deletes every row first): the portfolios that held each security before; `were_on`: the
        securities each import had rows of, with their currency."""
        self.session = session
        self.settings = settings
        self.portfolio_id = portfolio_id
        self.raw = raw_store(settings)
        self.today = today
        self.admin = admin
        self.holders = holders
        self.were_on = were_on
        self._held: dict[int, bool] = {}  # whether others hold a security, per preview
        self._backed: dict[int, bool] = {}  # whether a report states its currency, per preview
        # What `_record_agreed` has looked at in this import: a file repeats it on every row.
        self._agreed: set[tuple[object, ...]] = set()
        self._said: dict[int, list[SecurityRef] | None] = {}  # what live files say, per preview
        # TASE numbers the file states in several currencies -> the one it settles, per preview
        self._settles: dict[str, str] = {}
        # (ISIN, symbol, currency) -> whether reports by that ISIN stay on its security, likewise
        self._staying: dict[tuple[str, str, str | None], bool] = {}
        # A report's reference -> the listing of its own it stays on (`_listing_kept`), also under
        # a new symbol (`_renamed`, its keys start with "renamed"), likewise
        self._kept_on: dict[tuple[str | None, ...], Security | None] = {}
        self._importing: int | None = None  # the import of that preview
        # ISIN -> the currencies that preview's file names it in, without a TASE number
        self._named_in: dict[str, set[str | None]] = {}
        self._holding: list[SecurityRef] = []  # what its holdings name
        self._named: list[SecurityRef] = []  # what its file says about securities
        # What the portfolio's imports had rows of when that import was decided on, and those of
        # these securities (and of a rebuild's) that have neither a TASE number nor an ISIN.
        self._rows: dict[int, set[claims.RowOn]] | None = None
        self._bare: list[Security] = []
        self._with_rows: list[Import] = []  # those imports, the newest first
        # During a rebuild: the security of each name in that import's file (`stored_matches`)
        self._recorded: dict[stored_matches.Name, int] = {}
        # The committed files `_had_rows` read. Never cleared: files don't change.
        self._by_isin: dict[int, ParseResult | None] = {}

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
        return result

    def _live_statements(self, account_id: int, **period: date) -> list[Import]:
        """The account's committed reports that state balances and still hold its rows (a report
        another replaced keeps its status but no rows), with the given period_from/period_to."""
        conditions = [getattr(Import, name) == day for name, day in period.items()]
        holding = select(Transaction.id).where(Transaction.import_id == Import.id).exists()
        return [
            other
            for other in self.session.scalars(
                select(Import).where(
                    Import.account_id == account_id,
                    Import.report_kind == ReportKind.TRANSACTIONS,
                    Import.status == ImportStatus.COMMITTED,
                    holding,
                    *conditions,
                )
            )
            if (other.summary_json or {}).get("statement")
        ]

    def _previous_closing(self, imp: Import, day: date) -> tuple[Decimal, bool] | None:
        """The closing balance the account's report ending on `day` states (the one holding its
        rows; an exact one first), and whether it is rounded."""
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
        return bool(d.added or d.removed or d.changed or d.refreshed)

    def _restore_raw(self, done: Import, data: bytes) -> bool:
        """Put back the raw file of a committed import whose copy is missing from the raw store,
        from the same bytes uploaded again (a rebuild needs it). Nothing is imported again."""
        key = done.raw_path
        if not key or self.raw.has(key) or not key.startswith(done.file_sha256):
            return False
        return self.raw.put(data, key.removeprefix(done.file_sha256)) == key

    def _reread(self, done: Import) -> Diff[Transaction, ParsedTransaction] | None:
        """A committed transactions file read again and diffed against its period; None when it
        isn't one, or can't be read now or its rows fall outside its stored period."""
        if (
            done.report_kind is not ReportKind.TRANSACTIONS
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
        try:
            result = self._parse(probe)
            return self._diff(done.account_id, result, *window)
        except Exception:  # unreadable now, or rows outside its period: refused as before
            return None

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
    ) -> Import:
        """Stage a file. `fetched` ("kraken"/"ibkr") marks a report tik fetched through the
        broker's API: the flag `ingest.fetch.fetchable` reads. `fetched_by` (hosted) is the user
        whose keys fetched it: only they may fetch that account again. `into`: the row an upload
        queued (its raw file is kept already, its upload time and uploader stay): it is filled
        in and becomes staged, instead of a new row."""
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
        if replaces is not None and imp.account_id is None:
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
        self._restage(imp, result)
        self._suggest_period(imp)
        return imp

    def _suggest_period(self, imp: Import) -> None:
        """Suggest the period of a staged file that states none, until the user sets it: again
        whenever its account, or what that account already covers, changes."""
        summary = self._summary(imp)
        if (
            imp.report_kind is not ReportKind.TRANSACTIONS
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
        add rows: they cover nothing)."""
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
        if account_id is not None:
            account = self._account(account_id)
            if account.institution is not imp.institution:
                raise ImportError_("that account belongs to a different institution")
            number = self._summary(imp).get("external_account_no")
            if number and account.external_account_no not in (None, number):
                raise ImportError_(
                    f"the file is for account number {number}, not this account's "
                    f"{account.external_account_no}"
                )
            if number and account.external_account_no is None:
                self._ensure_number_free(account.institution, number)
                account.external_account_no = number
            imp.account_id = account.id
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
            **(
                {"track_name": result.track_name}
                if result.parser_version.startswith(TRACK_REPORTS)
                else {}
            ),
        }
        self.session.flush()

    def _manual_end(self, account_id: int) -> date | None:
        """Where the account's committed manual history ends, if it has any."""
        return self.session.scalar(
            select(func.max(Import.period_to)).where(
                Import.account_id == account_id,
                Import.status == ImportStatus.COMMITTED,
                Import.parser_version == HISTORY_VERSION,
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
            )
        )

    def preview(self, imp_id: int) -> Preview:
        self._held.clear()
        self._backed.clear()
        self._said.clear()
        imp = self._import(imp_id)
        result = self._parse(imp)
        self._decide_staying(imp, result)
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
        if result.report_kind is ReportKind.TRANSACTIONS and preview.period:
            if (imp.parser_version or "").startswith(MANUAL_PREFIX):
                account = self.session.get(Account, imp.account_id)
                cash_rows = [
                    r.file_row_index
                    for r in result.transactions
                    if r.type in (TransactionType.CASH_DEPOSIT, TransactionType.CASH_WITHDRAWAL)
                ]
                if account is not None and account.cash_model is CashModel.OUTSIDE and cash_rows:
                    preview.conflicts.append(
                        Note(
                            "cash_outside_account",
                            "this account's cash is outside it, so its buys and sells are the "
                            "money going in and out: remove the deposit/withdrawal row(s) "
                            + ", ".join(map(str, cash_rows)),
                            rows=", ".join(map(str, cash_rows)),
                        )
                    )
                if imp.parser_version == CORRECTION_VERSION:
                    blocked = len(preview.conflicts)
                    for report in _live_reports(self.session, imp.account_id):
                        assert report.period_from and report.period_to
                        inside = [
                            r.file_row_index
                            for r in result.transactions
                            if report.period_from <= r.value_date <= report.period_to
                        ]
                        if inside:
                            rows = ", ".join(map(str, inside))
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
                manual_end = self._manual_end(imp.account_id)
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
        return preview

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

    def _others_hold(self, security: Security) -> bool:
        """Whether another portfolio has rows of the security (now, or before a rebuild)."""
        if security.id not in self._held:
            before = (self.holders or {}).get(security.id, set())
            self._held[security.id] = bool(before - {self.portfolio_id}) or claims.others_hold(
                self.session, security.id, self.portfolio_id
            )
        return self._held[security.id]

    def _currency_backed(self, security: Security) -> bool:
        """Whether one of the portfolio's reports that still has rows of the security states its
        stored currency. `currency_source` outlives the rows of the report that set it (a later
        report replaced them, or they were another portfolio's), so the files are read again;
        one that can't be read counts as stating it, and so does any in a rebuild, which deleted
        the rows. Kept from the preview to the end of its commit, which changes the rows; a
        currency that the file being saved gives first is backed by it (`_security_id`)."""
        if self.holders is not None:
            return True
        if security.id not in self._backed:
            rows = [
                exists().where(model.import_id == Import.id, model.security_id == security.id)
                for model in (Transaction, HoldingsSnapshot)
            ]
            live = self.session.scalars(
                select(Import)
                .where(
                    Import.portfolio_id == self.portfolio_id,
                    Import.status == ImportStatus.COMMITTED,
                    Import.raw_path != "",  # what tik derives itself states nothing
                    or_(*rows),
                )
                .order_by(Import.id.desc())
            ).all()
            self._backed[security.id] = any(self._says_currency(imp, security) for imp in live)
        return self._backed[security.id]

    def _says_currency(self, imp: Import, security: Security) -> bool:
        if imp.id not in self._said:
            try:
                self._said[imp.id] = self._refs(self._parse(imp))
            except Exception:  # missing, or no parser reads it any more
                self._said[imp.id] = None
        refs = self._said[imp.id]
        if refs is None:  # not known, so it may
            return True
        return any(
            ref.currency_stated
            and ref.currency == security.currency
            and self._lookup_security_id(ref) == security.id
            for ref in refs
        )

    def _states_currency(self, security: Security, ref: SecurityRef) -> bool:
        """Whether the report states another currency than is stored. Only a stated one (the
        security's own quote currency) may replace it, and never a crypto asset's."""
        return bool(
            ref.currency
            and ref.currency_stated
            and security.currency not in (None, ref.currency)
            and security.price_unit is not PriceUnit.CRYPTO
        )

    def _proposals(self, security: Security, ref: SecurityRef) -> list[Proposal]:
        """The facts of a stored security this reference would fill or replace. A currency that
        contradicts the one a report stated for the security merged into it names that one. One
        the report only assumes doesn't replace the one the merge fills in, nor does any symbol
        (an ISIN in its place isn't one, stored or in the report)."""
        out = []
        if ref.isin and security.isin is None:
            other = self.session.scalar(select(Security).where(Security.isin == ref.isin))
            # An ISIN another listing has (another currency, another number) stays where it is.
            if other is None or can_merge(other, security):
                out.append(Proposal(ClaimField.ISIN, ref.isin, other))
        merged = self._merging(security, out)
        symbol = real_symbol(security) if merged is None else merged_symbol(merged, security)
        if ref.symbol and symbol is None and ref.symbol not in (ref.isin, security.isin):
            out.append(Proposal(ClaimField.SYMBOL, ref.symbol, merged=merged))
        unknown = security.currency is None and (
            ref.currency_stated or merged is None or merged.currency is None
        )
        if ref.currency and (unknown or self._states_currency(security, ref)):
            contradicted = (
                merged
                if merged is not None
                and merged.currency_source is CurrencySource.REPORT
                and self._states_currency(merged, ref)
                else None
            )
            second = self._is_second(ref)
            out.append(Proposal(ClaimField.CURRENCY, ref.currency, contradicted, merged, second))
        return out

    def _merging(self, security: Security, proposals: list[Proposal]) -> Security | None:
        """The security this import merges into the one the report names: it has the ISIN, and
        that isn't left to an admin."""
        for p in proposals:
            if p.field is ClaimField.ISIN and p.other and not self._waits(security, p):
                return p.other
        return None

    def _claim(self, security: Security, p: Proposal) -> SecurityClaim | None:
        """What an admin was asked, or answered, about the fact. A question about the duplicate
        counts too: the merge this import does first moves it to the security that stays, and of
        a question both have, "keep" for either one stands (`_merge_claims`). None about a
        symbol or currency the duplicate has: the merge brings it, whatever was answered."""
        claim = claims.find(self.session, security.id, p.field, p.value)
        if p.merged is None:
            return claim
        if claims.stored_value(p.merged, p.field) == p.value:
            return claim if p.field is ClaimField.KIND else None  # (a kind isn't brought)
        moved = claims.find(self.session, p.merged.id, p.field, p.value)
        if claim is None or (
            moved is not None
            and claim.status is ClaimStatus.PENDING
            and moved.status is ClaimStatus.KEPT
        ):
            return moved
        return claim

    def _waits(self, security: Security, p: Proposal) -> bool:
        """Whether the fact is left to an admin: another portfolio holds a security it changes
        and whoever imports isn't one (a currency another report stated has two answers, and
        securities an account holds together can't be merged, so then even an admin is asked, and
        for a listing of its own whoever holds it), or an admin was asked and something else is
        stored, or the currency stored is one that only a report with no rows left stated: the
        only holder has no such file to check, or the same file settles another currency: there
        is no other report to check either. A rebuild never merges two securities, and no
        contradiction stops it: the file was saved, and only reads differently now (#241)."""
        if p.second:
            return True
        claim = self._claim(security, p)
        if claim is not None and claim.status is not ClaimStatus.PENDING:
            return True
        conflict = self._conflicts(security, p)
        if self.were_on is not None and (conflict or p.other is not None):
            return True
        if conflict and claim is not None:
            return True
        shared = self._others_hold(security) or (p.other is not None and self._others_hold(p.other))
        if conflict and not shared:
            stated = [s for s in (security, p.other) if s and self._report_stated(s)]
            return not any(self._currency_backed(s) for s in stated)
        apart = p.other is not None and held_together(self.session, p.other.id, security.id)
        if apart and security.tase_number is None:  # its reports stay on it (`_listing_kept`)
            return True
        return shared and (conflict or apart or not self.admin)

    @staticmethod
    def _report_stated(security: Security) -> bool:
        return security.currency is not None and security.currency_source is CurrencySource.REPORT

    @classmethod
    def _conflicts(cls, security: Security, p: Proposal) -> bool:
        """Two reports state two currencies: never settled by importing one of them. The earlier
        one may be about the security this import merges into this one (`p.other`)."""
        return p.field is ClaimField.CURRENCY and (
            p.other is not None or cls._report_stated(security)
        )

    def _own_currencies(self, result: ParseResult) -> dict[str, str]:
        """The securities the file itself states in two currencies (priced trades in both), by
        TASE number, and the one currency it settles; the others wait for an admin (#122). That
        is the stored one if the file states it, so reading the file again changes nothing, else
        the first it states. Only a TASE number names one security whatever the currency: another
        currency of an ISIN or a symbol is another listing (`_find_security`). Not one that a
        holdings report has on two rows: a day holds one per security, so it can't be saved."""
        self._settles = {}
        stated: dict[str, dict[str, SecurityRef]] = {}
        rows = Counter(h.security.key for h in result.holdings)
        for ref in self._refs(result):
            if ref.key.isdigit() and ref.currency and ref.currency_stated and rows[ref.key] < 2:
                stated.setdefault(ref.key, {}).setdefault(ref.currency, ref)
        out = {}
        for key, refs in stated.items():
            if len(refs) < 2:
                continue
            known: list[Security] = []
            for ref in refs.values():
                security = self._find_security(ref)
                if security is not None:
                    merged = [p.merged for p in self._proposals(security, ref) if p.merged]
                    known += [security, *merged]
            known.sort(key=lambda s: not self._report_stated(s))  # stable: a report's first
            stored = (s.currency for s in known if s.currency in refs)
            out[key] = next(stored, None) or next(iter(refs))
        return out

    def _is_second(self, ref: SecurityRef) -> bool:
        return ref.currency_stated and self._settles.get(ref.key, ref.currency) != ref.currency

    def _settle_currencies(self, result: ParseResult, import_id: int) -> None:
        """Before the file's rows are written, in whatever order: the currency it settles for a
        security it states in two goes first, so the others are the ones that wait."""
        for ref in self._refs(result):
            if ref.currency_stated and self._settles.get(ref.key) == ref.currency:
                self._security_id(ref, import_id)

    def _take_facts(self, security: Security, ref: SecurityRef, import_id: int | None) -> None:
        """What a report says about a stored security: what nobody else is affected by is filled
        in (a currency the user picked, or tik assumed, yields to a stated one: the preview said
        so), the rest is kept as a claim for an admin. Only a stated currency is worth asking
        about: an assumed one leaves the question of an unknown currency as it is."""
        says_bond = self._says_bond(security, ref)
        bond = self._becomes_bond(security, ref) and self._may_change(security)
        agrees = (  # what another source said is now a report's: the kind rule leaves it alone
            ref.kind is SecurityKind.BOND
            and security.kind is SecurityKind.BOND
            and not self._currency_waits(security, self._proposals(security, ref))
            and (security.kind_source is not KindSource.MANUAL or self._may_change(security))
        )
        for p in self._proposals(security, ref):
            if self._waits(security, p):
                if import_id and (p.field is not ClaimField.CURRENCY or ref.currency_stated):
                    claims.record(
                        self.session, security.id, p.field, p.value, import_id, ref.price_unit
                    )
            elif p.field is ClaimField.ISIN:
                self._claim_isin(security, p)
            elif p.field is ClaimField.SYMBOL:
                security.symbol = p.value
            elif not self._conflicts(security, p):  # the preview refuses a conflict
                security.currency = p.value
                security.currency_source = CurrencySource.REPORT if ref.currency_stated else None
                if ref.currency_stated:  # the two go together (agorot, dollars)
                    security.price_unit = ref.price_unit
        if (
            ref.currency_stated
            and security.currency == ref.currency
            and security.currency_source is not CurrencySource.REPORT
            and security.price_unit is not PriceUnit.CRYPTO
            and (self._may_change(security) or self._only_assumed(security))
        ):  # the same currency, now stated by a report: it can't be picked by hand any more
            security.currency_source = CurrencySource.REPORT
        if bond or agrees:
            security.kind, security.kind_source = SecurityKind.BOND, KindSource.REPORT
        elif says_bond and import_id:
            # Also while the currency waits: accepting that one settles both (#61).
            claims.record(
                self.session, security.id, ClaimField.KIND, SecurityKind.BOND.value, import_id
            )
        if import_id:
            self._record_agreed(security, ref, import_id)

    def _record_agreed(self, security: Security, ref: SecurityRef, import_id: int) -> None:
        """What the report says and tik has by now, where it was a question once: the import says
        it as much as one that waits, so taking the answer back asks again (#167). A currency
        stated with a kind that was a question is kept even where it never was one itself: once
        another currency is accepted, the kind isn't a question (#257)."""
        said = self._said_by(ref)
        agreed = {f: v for f, v in said.items() if v == claims.stored_value(security, f)}
        key = (import_id, security.id, frozenset(said.items()), frozenset(agreed.items()))
        if key in self._agreed:
            return
        self._agreed.add(key)
        for claim in claims.about(self.session, security.id, agreed):
            claims.record(
                self.session, security.id, claim.field, claim.value, import_id, ref.price_unit
            )
        kind, currency = said.get(ClaimField.KIND), said.get(ClaimField.CURRENCY)
        if kind and currency and security.price_unit is not PriceUnit.CRYPTO:
            asked = claims.find(self.session, security.id, ClaimField.KIND, kind)
            if asked is not None and claims.says(self.session, asked, import_id):
                claims.record(
                    self.session, security.id, ClaimField.CURRENCY, currency, import_id,
                    ref.price_unit,
                )  # fmt: skip

    @staticmethod
    def _said_by(ref: SecurityRef) -> dict[ClaimField, str]:
        """The facts a report gives of a security that an admin may be asked about."""
        said = {
            ClaimField.ISIN: ref.isin,
            ClaimField.SYMBOL: ref.symbol,
            ClaimField.CURRENCY: ref.currency if ref.currency_stated else None,
            # the only kind a report is asked about
            ClaimField.KIND: ref.kind.value if ref.kind is SecurityKind.BOND else None,
        }
        return {field: value for field, value in said.items() if value}

    def _still_said(self, result: ParseResult) -> set[tuple[int, ClaimField, str]]:
        """What the import said of the securities it is matched to and still says: a rebuild asks
        about it, or not, as before (nothing is recorded outside one)."""
        return {
            (on, field, value)
            for ref in self._refs(result)
            if (on := self._recorded.get(stored_matches.name_of(ref))) is not None
            for field, value in self._said_by(ref).items()
        }

    @staticmethod
    def _says_bond(security: Security, ref: SecurityRef) -> bool:
        """Whether the report calls a security stored with a default kind a bond."""
        return ref.kind is SecurityKind.BOND and security.kind in DERIVED_KINDS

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

    def _kind_claim(self, security: Security, proposals: list[Proposal]) -> SecurityClaim | None:
        """What an admin was asked, or answered, about the security being a bond, or about the one
        this import merges into it."""
        merged = self._merging(security, proposals)
        return self._claim(
            security, Proposal(ClaimField.KIND, SecurityKind.BOND.value, merged=merged)
        )

    def _currency_waits(self, security: Security, proposals: list[Proposal]) -> bool:
        """Whether the report's currency isn't taken: the row may be about another security."""
        return any(
            p.field is ClaimField.CURRENCY
            and (self._conflicts(security, p) or self._waits(security, p))
            for p in proposals
        )

    def _becomes_bond(self, security: Security, ref: SecurityRef) -> bool:
        """Whether the report says that a security stored with a default kind is a bond (old#586): a
        file that doesn't say so (transactions, statements) may have stored it first. Not when
        the report's currency isn't taken: a broker's own number for a foreign bond may be some
        fund's TASE number, and then the row isn't about what is stored. Nor when an admin kept
        the stored kind, also of a security this import merges into it."""
        if not self._says_bond(security, ref):
            return False
        proposals = self._proposals(security, ref)
        asked = self._kind_claim(security, proposals)
        if asked is not None and asked.status is ClaimStatus.KEPT:
            return False
        return not self._currency_waits(security, proposals)

    def _refs(self, result: ParseResult) -> list[SecurityRef]:
        """Each distinct thing the file says about a security."""
        found = [*(t.security for t in result.transactions), *(h.security for h in result.holdings)]
        seen = {
            (r.key, r.isin, r.symbol, r.currency, r.currency_stated, r.price_unit, r.kind): r
            for r in found
            if r is not None
        }
        return list(seen.values())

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
        held, backed, kept_on = dict(self._held), dict(self._backed), dict(self._kept_on)
        rows_now = {k: set(v) for k, v in self._rows.items()} if self._rows is not None else None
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
            self._held, self._backed, self._kept_on = held, backed, kept_on
            self._rows = rows_now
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
        # everything but corrections and derived arrivals (which no report contains).
        if result.parser_version == CORRECTION_VERSION:
            own = Transaction.raw_action.startswith(CORRECTION_ACTION)
        else:
            own = and_(
                Transaction.raw_action != DERIVED_ARRIVAL,
                # By import, not by action: one of its rows can be a restated opening.
                Transaction.import_id.not_in(
                    select(Import.id).where(
                        Import.account_id == account_id,
                        Import.parser_version == UNREPORTED_PARSER,
                    )
                ),
                Transaction.raw_action.not_in(TRACK_ACTIONS),
            )
            if result.statement is None:
                own = and_(own, ~Transaction.raw_action.startswith(CORRECTION_ACTION))
            # else: a report that states the fund's balances and deposits replaces any
            # correction typed inside its window: the rows would break its chain.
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
        account_id = self._import(imp_id).account_id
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
            currency_conflicts=True,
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
            self._lock_changed(self._import(imp_id))
        preview = self.preview(imp_id)
        if seen is not None and preview.changes_unseen(seen):  # known only once they are held
            raise PreviewChangedError(
                "it now changes a security that others hold, or what you picked"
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
                if old.item.transfer_ref is not None:  # the other side is no longer paired
                    for other in self.session.scalars(
                        select(Transaction).where(Transaction.transfer_ref == old.item.transfer_ref)
                    ):
                        if other is not old.item and not remove_derived(self.session, other):
                            other.transfer_ref = None
                self.session.delete(old.item)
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
                row, fp = new.item, new.fingerprint
                self.session.add(
                    Transaction(
                        account_id=imp.account_id,
                        import_id=imp.id,
                        security_id=self._security_id(row.security, imp.id),
                        **_transaction_fields(row, fp),
                    )
                )
        if result.report_kind is ReportKind.HOLDINGS or _has_snapshot(result):
            self._write_snapshot(imp, result)
        stored_matches.record(self.session, imp, result)
        self.session.execute(delete(StagedTransaction).where(StagedTransaction.import_id == imp.id))
        imp.status = ImportStatus.COMMITTED
        # The balances as committed: a restated opening depends on reports committed since staging.
        imp.summary_json = {**self._summary(imp), "statement": _statement_json(result)}
        if not (nested or replay):  # a recommit or a rebuild keeps the order it first had
            imp.summary_json = {**imp.summary_json, COMMITTED_SEQ: self._next_seq()}
        self.session.flush()
        self._staying.clear()
        self._kept_on.clear()
        self._importing = None
        self._named = []
        self._recorded = {}
        self._rows = None
        self._restate_next(imp)
        if nested:
            return preview
        derive_unreported(self.session, self.portfolio_id)
        derive_track_estimates(self.session, self.portfolio_id)
        match_estimated_dates(self.session, self.portfolio_id)
        dated_after = dated_rows(self.session, self.portfolio_id)
        # Rows whose date moved: an estimate matched (this file's or an earlier one's), or put
        # back. A re-imported row matched again, as before, didn't move.
        preview.redated = sum(
            1
            for i, (day, basis) in dated_after.items()
            if dated_before.get(i) != (day, basis) and (i in dated_before or basis == MATCHED)
        )
        return preview

    def _lock_changed(self, imp: Import) -> None:
        """Hold the import's securities before who else holds them is decided: another portfolio's
        import that is adding one finishes first. All of them, in one order, also those it only
        adds rows of, so two imports never wait for each other. Also the one that has a report's
        ISIN when the report is for another listing: an admin who is accepting its currency waits
        for a listing this import creates (`_own_listing`), or the import sees the answer."""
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
        """The account's report starting the day after this one ends, holding its rows."""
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
        blocker or a read error raises, ImportError_ or the parser's error); else it stays held."""
        if imp.portfolio_id != self.portfolio_id:
            raise ImportError_(f"import {imp.id} belongs to another portfolio")
        self._restage(self._import(imp.id), self._parse(imp))
        if commit:
            self._commit(imp.id, nested=False, replay=True)
        else:  # its rows may read differently now: a period tik suggested follows them
            self._suggest_period(imp)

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
            if staged_since(imp) < now - STALE_AFTER:
                try:
                    self.discard(imp.id)
                except ImportError_:  # saved or discarded meanwhile
                    continue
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

    # --- securities and backups ----------------------------------------------------------------

    def _lookup_security_id(self, ref: SecurityRef | None) -> int | None:
        """The existing security's id, without creating one (for comparisons)."""
        security = None if ref is None else self._find_security(ref)
        return None if security is None else security.id

    def _find_security(self, ref: SecurityRef) -> Security | None:
        """The security a report's reference names: by TASE number, else by ISIN (a foreign
        security, or one another broker stored by its ISIN first) when it's the same listing,
        else by symbol among those with neither (crypto), so a stock's ticker never takes a
        coin's place. Another listing of an ISIN another security holds (IBKR's dollar shares
        of a company stored in shekels by its TASE number) is its own security, without the
        ISIN, found again by its symbol and price unit (or under a new symbol that the portfolio's
        reports there gave since, `_renamed`), unless the portfolio's reports in that
        currency are on the one with the ISIN already (`_stays`). Reports that name the symbol
        alone stay on a listing that got an ISIN since (`_named_alone`). One stored by its ISIN that
        others hold doesn't get its TASE number from this report: the number is its own security
        meanwhile, so all the portfolio's rows with that number stay together, and an admin is
        asked whether the two are one. A rebuild doesn't decide again: a name goes where the
        import's stored matches say, and only one that the file didn't have is looked for."""
        recorded = self._matched_to(ref)
        if recorded is not None:
            return self.session.get_one(Security, recorded)
        found = None
        if ref.key.isdigit():
            found = self.session.scalar(select(Security).where(Security.tase_number == ref.key))
        other_listing = False
        if found is None and ref.isin:
            found = self.session.scalar(select(Security).where(Security.isin == ref.isin))
            if found is not None and not (
                same_listing(found, ref.price_unit, ref.currency)
                if ref.key.isdigit()
                else same_prices(found, ref.price_unit, ref.currency)
                or claims.replaced_currency(self.session, found, ref.price_unit, ref.currency)
                or (self._stays(found, ref) and not self._held_beside(found, ref))
            ):
                found, other_listing = None, True
            elif found is not None and not ref.key.isdigit():
                found = self._own_listing(found, ref) or found
            elif found is not None and ref.key.isdigit() and not self._may_change(found):
                found = None
        if found is None and not ref.key.isdigit() and (other_listing or not ref.isin):
            found = self._renamed(ref) if other_listing else self._named_alone(ref)
            found = found or self._by_symbol(ref, other_listing)
        if found is not None and self._taken(found, ref):
            found = self._by_symbol(ref, True)
        return found

    def _matched_to(self, ref: SecurityRef) -> int | None:
        """During a rebuild: the security that the import's stored matches have for the name. One
        that only says another kind now (a parser fix) is still about the same security."""
        name = stored_matches.name_of(ref)
        if name in self._recorded:
            return self._recorded[name]
        same = {on for n, on in self._recorded.items() if n._replace(kind=name.kind) == name}
        return same.pop() if len(same) == 1 else None

    def _taken(self, found: Security, ref: SecurityRef) -> bool:
        """During a rebuild: whether another holding of the file is matched to the security, so
        that one which reads differently now has to be another listing: a day holds one row of a
        security. (A TASE number is one security, whatever else two rows say.)"""
        if self.were_on is None or not ref.isin or ref.key.isdigit():
            return False
        name = stored_matches.name_of(ref)
        held = {stored_matches.name_of(h): h for h in self._holding}
        if name not in held:
            return False
        before = True  # of two that both read differently, the first one stays
        for other, h in held.items():
            if other == name:
                before = False
            elif self._matched_to(h) == found.id or (
                before
                and h.isin == ref.isin
                and self._matched_to(h) is None
                and self._find_security(h) is found
            ):
                return True
        return False

    def _others_held(self, found: Security, ref: SecurityRef) -> list[SecurityRef]:
        """What else the file being imported holds of this ISIN, in other currencies: two
        listings on one day, of which a security has one row. None where this isn't held (its
        other rows' names may differ from its holding's)."""
        if not any(_same_listing_name(h, ref) for h in self._holding):
            return []
        return [
            r
            for r in self._holding
            if r.currency != ref.currency
            and (r.key == found.tase_number if r.key.isdigit() else r.isin == ref.isin)
        ]

    def _held_beside(self, found: Security, ref: SecurityRef) -> bool:
        """Whether the security itself is another of the file's holdings. Of two that would both
        only stay on it, the first. A stored currency that no report states may yield to this
        one, so a holding in it isn't a reason to leave."""
        for r in self._others_held(found, ref):
            if r.key.isdigit():
                return True
            first = self._holding.index(r) < min(
                i for i, h in enumerate(self._holding) if _same_listing_name(h, ref)
            )
            if (
                (self._report_stated(found) and same_prices(found, r.price_unit, r.currency))
                or claims.replaced_currency(self.session, found, r.price_unit, r.currency)
                or (first and self._stays(found, r))
            ) and self._own_listing(found, r) is None:
                return True
        return False

    def _own_listing(self, found: Security, ref: SecurityRef) -> Security | None:
        """The listing of its own that these reports were on before an admin accepted its currency
        for the security with the ISIN: they stay there, so an account's rows stay together.
        One stored after the answer takes none: such reports were on the one with the ISIN by
        then. So neither the order of imports nor who makes them changes where a report goes.
        Nor do reports take it that were on the one with the ISIN before the answer (`_stays`).
        With no such answer, the one that the portfolio's own reports are on (`_listing_kept`);
        that one first for a file that holds another currency of the ISIN too, or the two would
        be on one security once the answer to either changes."""
        if self._others_held(found, ref):
            kept = self._listing_kept(found, ref)
            if kept is not None:
                return kept
        own = self._listing_before(found, ref)
        if own is None:
            return self._listing_kept(found, ref)
        if self._stays(found, ref):
            return None
        return self._renamed(ref) or own  # (`own` may be somebody else's with the new symbol)

    def _listing_before(self, found: Security, ref: SecurityRef) -> Security | None:
        joined = claims.joined_by_currency(self.session, found, ref.price_unit, ref.currency)
        own = None if joined is None else self._by_symbol(ref, True)
        if joined is None or own is None or own.id > (joined.newest_security or 0):
            return None
        return own

    def _listing_kept(
        self, found: Security, ref: SecurityRef, *, deciding: bool = False
    ) -> Security | None:
        """The listing of its own that the portfolio's reports by this ISIN, in this currency, are
        on since the security with the ISIN had another currency. That one fits them again (an
        admin took its currency back, so none is stored, or accepted this one, #182), but they
        stay where they are, so an account's rows stay together. `deciding`: nothing of the
        import is written yet, so rows it has are an earlier commit's and count too. For a file
        that holds another currency of the ISIN too, also while this one doesn't fit, and
        wherever the portfolio's other reports are."""
        apart = bool(self._others_held(found, ref))
        if ref.currency is None or not (apart or same_prices(found, ref.price_unit, ref.currency)):
            return None
        key = (ref.isin, ref.symbol or ref.key, ref.currency, ref.price_unit)
        if key not in self._kept_on:
            own = self._by_symbol(ref, True)
            if (
                self._was_renamed(ref)
                or own is None
                or not self._is_on_own(own, found, ref, deciding=deciding, apart=apart)
            ):
                own = self._renamed(ref)
            self._kept_on[key] = own
        return self._kept_on[key]

    def _renamed(self, ref: SecurityRef) -> Security | None:
        """The listing of its own that the portfolio's reports by this ISIN, in this currency, are
        on under another symbol (#198): a listing has no ISIN, so it isn't found by the new one.
        A rebuild leaves an import where it was, whatever later files say; one whose rows were all
        replaced is decided on as it first was, from what was saved before it."""
        if not ref.isin or ref.currency is None or ref.key.isdigit():
            return None
        key = ("renamed", ref.isin, ref.symbol or ref.key, ref.currency, ref.price_unit)
        if key not in self._kept_on:
            found = self.session.scalar(select(Security).where(Security.isin == ref.isin))
            on = None
            if found is not None:
                on = self._was_renamed(ref)
                if on is None and not self._was_on(found, ref):
                    on = self._other_symbol(found, ref)
            self._kept_on[key] = on
        return self._kept_on[key]

    def _named_alone(self, ref: SecurityRef) -> Security | None:
        """The security with an ISIN or a TASE number that the portfolio's reports which name this
        symbol alone are on (#209): they were on a listing of its own when an admin, or an import,
        made the two one. A file's rows say so: one that has a listing without either too, or
        names the security by its ISIN or number, has the symbol alone for something else (unless
        no such listing is left). In a rebuild, an import's own rows before it come first. A
        holdings report that has the security on another row keeps the two apart: a day holds one
        row of each."""
        if ref.isin or ref.key.isdigit():
            return None
        key = _alone_key(ref)
        if key not in self._kept_on:
            self._kept_on[key] = self._on_alone(ref)
        return self._kept_on[key]

    def _on_alone(self, ref: SecurityRef) -> Security | None:
        symbol = ref.symbol or ref.key
        # (a listing with its ISIN for a symbol may have got a real one in the merge)
        named = or_(Security.symbol == symbol, Security.isin == symbol)
        numbered = or_(Security.isin.is_not(None), Security.tase_number.is_not(None))
        known = [
            s
            for s in self.session.scalars(
                select(Security).where(named, numbered).order_by(Security.id)
            )
            if (s.price_unit is PriceUnit.CRYPTO) == (ref.price_unit is PriceUnit.CRYPTO)
            and not self._held_with(s, ref)
        ]
        if not known:
            return None  # (no file to read)
        all_rows = self._rows_now() if self.were_on is None else self.were_on
        bare = self._by_symbol(ref, False)
        ids = {s.id for s in (*known, bare) if s is not None}
        imports = self.session.scalars(
            select(Import)
            .where(Import.id.in_([i for i, rows in all_rows.items() if ids & {s for s, _ in rows}]),
                   Import.portfolio_id == self.portfolio_id, Import.raw_path != "")
            .order_by(Import.id.desc())
        ).all()  # fmt: skip
        if self.were_on is not None and ref in self._named:
            own = [i for i in imports if i.id == self._importing]
            found = [self._alone_in(i, all_rows[i.id], known, bare, ref)[0] for i in own]
            if found and found[0] is not None:
                return found[0]
        # An account's reports of one layout name a security one way, or changed it once: the
        # newest and the oldest of each are read, not all.
        layouts: dict[tuple[object, ...], list[Import]] = {}
        for imp in imports:
            if any(s.id == on for s in known for on, _ in all_rows[imp.id]):
                layout = (imp.account_id, imp.institution, imp.report_kind, imp.parser_version)
                layouts.setdefault(layout, []).append(imp)
        maybe = None
        for imp in {i.id: i for same in layouts.values() for i in (same[0], same[-1])}.values():
            security, sure = self._alone_in(imp, all_rows[imp.id], known, bare, ref)
            if sure:
                return security
            maybe = maybe or security
        # (somebody else's listing with the symbol says nothing about this portfolio's rows)
        has_bare = bare and any(bare.id == s for imp in imports for s, _ in all_rows[imp.id])
        return None if has_bare else maybe

    def _held_with(self, security: Security, ref: SecurityRef) -> bool:
        """Whether the file being imported holds both the security, by its ISIN or number, and
        what it names by the symbol alone."""
        return any(_is_alone(h, ref) for h in self._holding) and any(
            _names(h, security) for h in self._holding
        )

    def _alone_in(
        self,
        imp: Import,
        rows: set[claims.RowOn],
        known: list[Security],
        bare: Security | None,
        ref: SecurityRef,
    ) -> tuple[Security | None, bool]:
        """Which of these securities the rows are on that an import's file gives the reference's
        symbol alone, and whether that is certain: the file doesn't name the security otherwise
        too. Its trades and its holdings are looked at apart, each by their own rows. None when
        those rows are on the listing that the symbol finds (`bare`)."""
        result = self._read_before(imp)
        if result is None:
            return None, False
        maybe = None
        for said, held in (
            ([t.security for t in result.transactions if t.security is not None], False),
            ([h.security for h in result.holdings], True),
        ):
            if not any(_is_alone(r, ref) for r in said):
                continue
            on = {
                s
                for s, currency in rows
                if (currency is None if held else currency and ref.currency in (None, currency))
            }
            # (a holding's currency isn't stored: the listing's own, unless it may be another's)
            if bare and bare.id in on and not (held and _other_currency(bare.currency, ref)):
                continue
            found = [s for s in known if s.id in on]
            alone = [s for s in found if not any(_names(r, s) for r in said)]
            if len(alone) == 1:
                return alone[0], True
            # (in another currency than its own, those rows are the other name's)
            if len(found) == 1 and not _other_currency(found[0].currency, ref):
                maybe = maybe or found[0]
        return maybe, False

    def _was_renamed(self, ref: SecurityRef) -> Security | None:
        """During a rebuild: the listing that the import being read had these rows on before it,
        under a symbol that isn't the listing's."""
        rows = (self.were_on or {}).get(self._importing or 0)
        if not rows or ref not in self._named:
            return None
        result = self._read_before(self.session.get_one(Import, self._importing))
        return None if result is None else self._renamed_in(result, rows, ref)

    def _was_on(self, found: Security, ref: SecurityRef) -> bool:
        """During a rebuild: whether that import had these rows on the one with the ISIN."""
        rows = (self.were_on or {}).get(self._importing or 0)
        if not rows or ref not in self._named:
            return False
        return self._had_rows(self.session.get_one(Import, self._importing), rows, found, ref)

    def _other_symbol(self, found: Security, ref: SecurityRef) -> Security | None:
        """Two listings of one ISIN in one currency are told apart only by their symbols, so a new
        symbol is taken for a renamed one only when nothing says that there are two: the
        portfolio has one such listing and no such rows on the security with the ISIN (`found`),
        and this file doesn't name the listing too. Where `found` has another currency, a new
        symbol is another listing, as ever; once reports with the new symbol are on the listing,
        though, the next ones are too."""
        symbol = ref.symbol or ref.key
        all_rows = self._rows_now()
        listings = self._listings(ref, {s for rows in all_rows.values() for s, _ in rows})
        names: dict[int, set[str]] = {}  # each listing of this ISIN -> its symbols
        for own in listings:
            for imp, result in self._files_with(own, all_rows, ref):
                if result is None:
                    return None  # whose rows these are isn't known
                rows = all_rows[imp.id]
                if self._named_own(imp, rows, own, ref, any(s == found.id for s, _ in rows)):
                    renamed = self._renamed_in(result, rows, ref) is own
                    said = self._symbols(self._refs(result), ref) if renamed else {own.symbol or ""}
                    names.setdefault(own.id, set()).update(said)
                    if own.symbol == symbol:  # found by it, not renamed: no need for the rest
                        return None
        if not names:
            return None
        on_found = False
        for imp, result in self._files_with(found, all_rows, ref):
            if result is None:
                return None
            rows = all_rows[imp.id]
            if self._had_rows(imp, rows, found, ref):
                on_found = True
                if symbol in self._symbols(self._refs(result), ref):
                    return None
        fits = [s for s in listings if symbol in names.get(s.id, ())]
        if not fits and not on_found and same_prices(found, ref.price_unit, ref.currency):
            fits = [s for s in listings if s.id in names]
        if len(fits) != 1:
            return None
        [own] = fits
        here = self._symbols(self._named, ref)
        if symbol in here and (len(here) > 1 or any(self._gives(r, own) for r in self._named)):
            return None
        return own

    def _files_with(
        self, security: Security, rows: dict[int, set[claims.RowOn]], ref: SecurityRef
    ) -> Iterator[tuple[Import, ParseResult | None]]:
        """The imports with rows of the security and what their files say, the newest first. An
        account's reports name a security one way (and manual history another): once one has it
        without the ISIN, the older ones aren't read."""
        otherwise: set[tuple[object, ...]] = set()
        for imp in self._with_rows:
            on = any(s == security.id for s, _ in rows[imp.id])
            manual = (imp.parser_version or "").startswith(MANUAL_PREFIX)
            source = (imp.account_id, imp.institution, manual)
            if not on or not imp.raw_path or source in otherwise:
                continue  # (what tik derives itself names nothing)
            result = self._read_before(imp)
            if result is not None:
                said = [r for r in self._refs(result) if not r.key.isdigit()]
                by_symbol = [r for r in said if (r.symbol or r.key) == security.symbol]
                if security.isin is None and by_symbol:  # (else a new symbol may be its)
                    said = by_symbol
                if not any(r.isin == ref.isin for r in said):
                    otherwise.add(source)
                    continue
            yield imp, result

    @staticmethod
    def _symbols(refs: list[SecurityRef], ref: SecurityRef) -> set[str]:
        """The symbols that these give the reference's ISIN in its currency."""
        return {r.symbol or r.key for r in refs if _same_name(r, ref)}

    def _gives(self, ref: SecurityRef, own: Security) -> bool:
        """Whether a reference has the listing's symbol, and means it."""
        return (ref.symbol or ref.key) == own.symbol and self._by_symbol(ref, True) is own

    def _rows_now(self) -> dict[int, set[claims.RowOn]]:
        """What the portfolio's imports have rows of, as the import being read found it."""
        if self._rows is None:
            self._rows = claims.rows_on(self.session, portfolio_id=self.portfolio_id)
            self._with_rows = list(
                self.session.scalars(
                    select(Import).where(Import.id.in_(self._rows)).order_by(Import.id.desc())
                )
            )
            ids = {s for rows in self._rows.values() for s, _ in rows}
            ids |= {s for rows in (self.were_on or {}).values() for s, _ in rows}
            self._bare = list(
                self.session.scalars(
                    select(Security)
                    .where(
                        Security.id.in_(ids),
                        Security.tase_number.is_(None),
                        Security.isin.is_(None),
                        Security.price_unit != PriceUnit.CRYPTO,
                    )
                    .order_by(Security.id)
                )
            )
        return self._rows

    def _listings(self, ref: SecurityRef, ids: set[int]) -> list[Security]:
        """Those of these securities that have neither a TASE number nor an ISIN and are priced
        like this."""
        self._rows_now()
        return [
            s
            for s in self._bare
            if s.id in ids
            and s.tase_number is None
            and s.isin is None  # (a merge in this import may have given it one)
            and (s.currency, s.price_unit) == (ref.currency, ref.price_unit)
        ]

    def _renamed_in(
        self, result: ParseResult, rows: set[claims.RowOn], ref: SecurityRef
    ) -> Security | None:
        """The listing on which a file with these rows has the reference's ISIN under a symbol
        that isn't the listing's."""
        on = {s for s, currency in rows if currency in (None, ref.currency)}
        found = self.session.scalar(select(Security).where(Security.isin == ref.isin))
        if found is not None and found.id in on:
            # Those rows are this reference's, unless the file names that security otherwise too
            # (not a listing of its own in another currency, which has its own rows).
            ids = {s for s, _ in rows}
            names = [
                r
                for r in self._refs(result)
                if not _same_name(r, ref) and (r.isin == ref.isin or r.key == found.tase_number)
            ]
            if all((s := self._by_symbol(r, True)) is not None and s.id in ids for r in names):
                return None
        return next(
            (own for own in self._listings(ref, on) if self._came_renamed(result, own, ref)), None
        )

    def _is_on_own(
        self, own: Security, found: Security, ref: SecurityRef, *, deciding: bool, apart: bool
    ) -> bool:
        """Whether the portfolio's reports that name the ISIN are on its own listing rather than
        on the security with the ISIN. On both (an earlier version split them): where the oldest
        one is, so a rebuild brings them together (`apart`: on the listing, if any is). During a
        rebuild, where they were before it."""
        rows: dict[int, set[claims.RowOn]] = {}
        for security in (own, found):
            for imp in claims.imports_on(self.session, security.id, self.portfolio_id):
                if deciding or imp.id != self._importing:
                    rows[imp.id] = claims.rows_on(self.session, imp.id)[imp.id]
        rows |= self.were_on or {}
        on = {i: {s for s, _ in r} & {own.id, found.id} for i, r in rows.items()}
        if not any(own.id in ids for ids in on.values()):
            return False  # (no file to read)
        imports = self.session.scalars(
            select(Import)
            .where(Import.id.in_([i for i, ids in on.items() if ids]),
                   Import.portfolio_id == self.portfolio_id)
            .order_by(Import.id)
        )  # fmt: skip
        for imp in imports:
            both = len(on[imp.id]) == 2
            if self._named_own(imp, rows[imp.id], own, ref, both):
                return True
            if apart:
                continue
            if self._had_rows(imp, rows[imp.id], found, ref) and self._names_so(imp, ref):
                return False
        return False

    def _named_own(
        self,
        imp: Import,
        rows: set[claims.RowOn],
        own: Security,
        ref: SecurityRef,
        both: bool,
    ) -> bool:
        """Whether some of these rows of an import are the listing's and its file names them by
        the ISIN too: one that names the symbol alone says nothing about the ISIN's security
        (nor does a file that names both ways, when it has rows of that security too: `both`, or
        of a listing that it names by a new symbol). A
        file that can't be read counts, so its portfolio's rows stay together."""
        traded, held = (own.id, ref.currency) in rows, (own.id, None) in rows
        if not (traded or held):
            return False
        result = self._read_before(imp)
        if result is None:
            return True
        said = [t.security for t in result.transactions] if traded else []
        said += [h.security for h in result.holdings] if held else []
        its_own = [r for r in said if r is not None and self._gives(r, own)]
        if not its_own:
            return self._renamed_in(result, rows, ref) is own
        if any(r.isin is None for r in its_own) and (
            both or self._renamed_in(result, rows, ref) is not None
        ):
            return False
        return any(_same_name(r, ref) for r in its_own)

    def _came_renamed(self, result: ParseResult, own: Security, ref: SecurityRef) -> bool:
        """Whether a file none of whose symbols is the listing's, but which has rows there, named
        it by the reference's ISIN under a new symbol (`_renamed`): another file of the portfolio,
        whose rows may all be replaced by now, names that ISIN with the listing's symbol. Not one
        with rows on the security that has the ISIN instead: it may have the same symbol."""
        refs = self._refs(result)
        if len(self._symbols(refs, ref)) != 1 or any(self._gives(r, own) for r in refs):
            return False
        with_isin = self.session.scalar(select(Security.id).where(Security.isin == ref.isin))
        saved = self.session.scalars(
            select(Import)
            .where(
                Import.portfolio_id == self.portfolio_id,
                Import.status.in_([ImportStatus.COMMITTED, ImportStatus.STAGED]),
                Import.raw_path != "",
            )
            .order_by(Import.id)
        ).all()
        for imp in saved:
            # (a rebuild makes those it reads again staged)
            if imp.status is ImportStatus.STAGED and COMMITTED_SEQ not in (imp.summary_json or {}):
                continue
            rows = (self.were_on or {}).get(imp.id) or self._rows_now().get(imp.id)
            ids = {s for s, currency in rows or () if currency in (None, ref.currency)}
            if own.id not in ids and with_isin in ids:
                continue
            before = self._read_before(imp)
            if before and any(
                _same_name(r, ref) and self._gives(r, own) for r in self._refs(before)
            ):
                return True
        return False

    def _names_so(self, imp: Import, ref: SecurityRef) -> bool:
        """Whether an import's file has the reference's ISIN, currency and symbol: rows under
        another symbol may be another listing's."""
        result = self._read_before(imp)
        return result is None or any(
            _same_name(r, ref) and (r.symbol or r.key) == (ref.symbol or ref.key)
            for r in self._refs(result)
        )

    def _read_before(self, imp: Import) -> ParseResult | None:
        """What a committed import's file says; None when it can't be read."""
        if imp.id not in self._by_isin:
            try:
                self._by_isin[imp.id] = self._parse(imp)
            except Exception:  # missing, or no parser reads it any more
                self._by_isin[imp.id] = None
        return self._by_isin[imp.id]

    def fill_matches(self, *, every: bool = False) -> None:
        """Work out, for the portfolio's imports that lack it (or for `every` one: a rebuild reads
        them all anyway), which security each name in their files was matched to
        (`stored_matches`), before the first use of it. No row moves. A file that can't be read
        now is left as it is."""
        # As a commit does: two at once would store a name twice.
        lock_portfolio(self.session, self.session.get_one(Portfolio, self.portfolio_id))
        of = stored_matches.with_rows if every else stored_matches.incomplete
        for imp in of(self.session, self.portfolio_id):
            result = self._read_before(imp)
            if result is not None:
                stored_matches.fill(self.session, imp, result, partial(self._as_saved, result))

    def _as_saved(self, result: ParseResult, name: stored_matches.Name, security_id: int) -> bool:
        """Whether a file that names the security so can have been saved on it: it names that one,
        and each fact it gives is stored or was asked about. Otherwise it reads differently since
        (a parser fix), and its rows may be on the security that it named before."""
        security = self.session.get_one(Security, security_id)
        numbered = name.key.isdigit()
        bare = security.isin is None and security.tase_number is None  # a listing of its own
        if numbered:
            named = security.tase_number == name.key
        elif name.isin:
            named = security.isin == name.isin or (bare and self._isin_known(name.isin))
        else:  # (a merge may have left another symbol)
            named = not bare or security.symbol == (name.symbol or name.key)
        if not named:
            return False
        # Another unit is another listing, unless an admin replaced a currency with its unit.
        if not numbered and name.isin and security.price_unit is not name.price_unit:
            return self._asked(security, ClaimField.CURRENCY, name.currency or "")
        refs = [r for r in self._refs(result) if stored_matches.name_of(r) == name]
        return not any(
            self._unsettled(security, field, value, numbered)
            for field, value in {item for r in refs for item in self._said_by(r).items()}
        )

    def _isin_known(self, isin: str) -> bool:
        """Whether a security has the ISIN, or had it until an admin took an answer back: only then
        can a report have been saved on a listing of its own, which has none."""
        claimed = select(SecurityClaim.id).where(
            SecurityClaim.field == ClaimField.ISIN, SecurityClaim.value == isin
        )
        return not self._isin_free(isin) or self.session.scalar(claimed.limit(1)) is not None

    def _asked(self, security: Security, field: ClaimField, value: str) -> bool:
        return claims.find(self.session, security.id, field, value) is not None

    def _unsettled(self, security: Security, field: ClaimField, value: str, numbered: bool) -> bool:
        """Whether a report that says this of the security would have changed it, or asked an admin
        (`_proposals`), and neither has happened."""
        stored = claims.stored_value(security, field)
        if stored == value or self._asked(security, field, value):
            return False
        if field is ClaimField.CURRENCY:
            return security.price_unit is not PriceUnit.CRYPTO
        if field is ClaimField.KIND:
            return security.kind in DERIVED_KINDS
        # (a missing symbol says nothing: taking an answer back leaves none and asks no one else)
        if stored is not None or field is ClaimField.SYMBOL:
            return False
        # (whether one that has the ISIN could be merged may have changed with a later answer)
        return numbered and self._isin_free(value)

    def _decide_staying(self, imp: Import, result: ParseResult) -> None:
        """Settle `_stays`, `_listing_kept` and `_renamed` for the whole import: its commit deletes
        what they are read from. In a rebuild, only for what its stored matches don't name."""
        self._staying.clear()
        self._kept_on.clear()
        self._importing = imp.id
        self._named = self._refs(result)
        self._recorded = (
            {} if self.were_on is None else stored_matches.recorded(self.session, imp.id)
        )
        self._rows = None
        self._named_in = {}
        self._holding = [h.security for h in result.holdings]
        for ref in self._named:
            if ref.isin and not ref.key.isdigit():
                self._named_in.setdefault(ref.isin, set()).add(ref.currency)
        for ref in self._named:
            if stored_matches.name_of(ref) in self._recorded:
                continue
            self._named_alone(ref)
            if ref.isin and not ref.key.isdigit():
                found = self.session.scalar(select(Security).where(Security.isin == ref.isin))
                if found is not None:
                    self._stays(found, ref)
                    self._listing_kept(found, ref, deciding=True)
                    self._renamed(ref)

    def _stays(self, security: Security, ref: SecurityRef) -> bool:
        """Whether a report that names the security by its ISIN is about this one although
        another currency is stored (an admin accepted another report's, and this one's waits or
        was kept out, #161, or none was asked about and it is as in `_waits_unasked`): this
        import was on it before a rebuild, or an earlier report of the portfolio that names it
        so, in that currency, is. Not one that names it by its TASE number: a bank's rows say
        nothing about where a broker's shares abroad are."""
        key = (ref.isin or "", ref.symbol or ref.key, ref.currency)
        if key not in self._staying:
            self._staying[key] = self._is_on(security, ref)
        return self._staying[key]

    def _is_on(self, security: Security, ref: SecurityRef) -> bool:
        if not ref.currency:
            return False
        asked = claims.asked_about(self.session, security.id, ref.currency)
        if not asked and not self._waits_unasked(security, ref):
            return False  # another currency is another listing
        were_on = self.were_on or {}
        current = self.session.get(Import, self._importing) if self._importing else None
        before = were_on.get(current.id, set()) if current else set()
        if current and self._had_rows(current, before, security, ref, held_too=asked):
            return True
        if (
            not asked
            and self.were_on is None  # (a rebuild knows where the rows were)
            and security.currency in self._named_in.get(ref.isin or "", set())
        ):
            return False  # the file has both listings
        own = self._listing_before(security, ref)
        if own is not None and claims.imports_on(self.session, own.id, self.portfolio_id):
            return False  # the portfolio has both: as it was
        # (its own rows, as they are written, aren't an earlier report's)
        earlier = [
            (imp, claims.rows_on(self.session, imp.id)[imp.id])
            for imp in claims.imports_on(self.session, security.id, self.portfolio_id)
            if imp.id != self._importing
        ]
        listing = self._was_renamed(ref) or self._by_symbol(ref, True)
        if current and (listing is None or all(s != listing.id for s, _ in before)):
            # A rebuild reads a report again whose rows of this were replaced (it may have others
            # left): they go where those that replaced them were.
            on = [i for i, rows in were_on.items() if any(s == security.id for s, _ in rows)]
            earlier += [
                (imp, were_on[imp.id])
                for imp in self.session.scalars(
                    select(Import).where(
                        Import.id.in_(on), Import.portfolio_id == self.portfolio_id
                    )
                )
            ]
        return any(
            self._had_rows(imp, rows, security, ref, held_too=asked)
            for imp, rows in earlier
            # A broker names its securities one way: no need to read another's files.
            if current is None or imp.institution is current.institution
        )

    def _waits_unasked(self, security: Security, ref: SecurityRef) -> bool:
        """Whether reports in a currency no admin was asked about may stay on the security, which
        got another one without a question (an admin's own import, or a merge) after a report that
        only assumes its currency, a dividend's, was there (#184). Not once the portfolio has a
        listing of its own for them: they are all there. And only where the next report that
        states the currency then asks an admin: not where the stored one is a pick by hand or
        assumed (an admin's import would change it), nor for an only holder whose own reports
        state it (it would block the import)."""
        if security.currency == ref.currency:  # (the price unit differs: another listing)
            return False
        if not self._report_stated(security) or self._on_listing(ref):
            return False
        return self._others_hold(security) or not self._currency_backed(security)

    def _on_listing(self, ref: SecurityRef) -> bool:
        """Whether the portfolio has rows on a listing of its own that the reference fits, or had
        before a rebuild."""
        if self._renamed(ref) is not None:
            return True
        own = self._by_symbol(ref, True)
        if own is None:
            return False
        if claims.imports_on(self.session, own.id, self.portfolio_id):
            return True
        on = [i for i, rows in (self.were_on or {}).items() if any(s == own.id for s, _ in rows)]
        mine = select(Import.id).where(Import.id.in_(on), Import.portfolio_id == self.portfolio_id)
        return self.session.scalar(mine.limit(1)) is not None

    def _had_rows(
        self,
        imp: Import,
        rows: set[claims.RowOn],
        security: Security,
        ref: SecurityRef,
        *,
        held_too: bool = True,
    ) -> bool:
        """Whether some of these rows of an import are the security's, in the reference's currency
        and named by its ISIN alone. The rows say it, not only the file: it may have two listings
        of the ISIN, and a later file may have taken over the rows of one. A holding has no
        currency stored, but a later report replaces all of a day's (`held_too`: whether one
        counts; a parser fix may have changed what its file says). A file that can't be read:
        whether it was recorded as stating the currency."""
        traded = (security.id, ref.currency) in rows
        held = held_too and (security.id, None) in rows
        if not (traded or held):
            return False
        result = self._read_before(imp)
        if result is None:
            claim = claims.find(self.session, security.id, ClaimField.CURRENCY, ref.currency or "")
            return claim is not None and claims.says(self.session, claim, imp.id)

        if traded and any(
            t.security is not None and _same_name(t.security, ref) for t in result.transactions
        ):
            return True
        if not held:
            return False
        listings = [
            self._by_symbol(h.security, True)
            for h in result.holdings
            if _same_name(h.security, ref)
        ]
        if not any(own is None or (own.id, None) not in rows for own in listings):
            return False
        # Not when it is on a listing of its own, under a new symbol.
        return self._renamed_in(result, {on for on in rows if on[1] is None}, ref) is None

    def _by_symbol(self, ref: SecurityRef, other_listing: bool) -> Security | None:
        """Among securities with neither a TASE number nor an ISIN: the same symbol and a
        compatible currency; a coin only a coin; IBKR's other listing only its own (same unit
        and currency). Several: the same unit first, then the oldest."""
        named = self.session.scalars(
            select(Security)
            .where(
                Security.tase_number.is_(None),
                Security.isin.is_(None),
                Security.symbol == (ref.symbol or ref.key),
            )
            .order_by(Security.id)
        ).all()
        crypto = ref.price_unit is PriceUnit.CRYPTO
        fits = [
            s
            for s in named
            # A coin is priced in dollars whatever bought it; a listing has its own currency.
            if (
                s.price_unit is PriceUnit.CRYPTO
                or len({s.currency, ref.currency} - {None}) <= 1
                # A currency the user picked, or tik assumed, isn't ruled out by a file that
                # states none (the file's rows say what tik assumed, not what the user chose).
                or (
                    not ref.currency_stated
                    and not other_listing
                    and s.currency_source is not CurrencySource.REPORT
                )
            )
            and (s.price_unit is PriceUnit.CRYPTO) == crypto  # a coin only a coin
            and (s.price_unit == ref.price_unit or not other_listing)
        ]
        fits.sort(key=lambda s: s.price_unit != ref.price_unit)  # stable: oldest first
        return fits[0] if fits else None

    def _isin_free(self, isin: str) -> bool:
        return self.session.scalar(select(Security.id).where(Security.isin == isin)) is None

    def _may_change(self, security: Security) -> bool:
        """Whether a report may change the security by itself (its TASE number, its kind): only
        an admin's when another portfolio holds it."""
        return self.admin or not self._others_hold(security)

    @staticmethod
    def _only_assumed(security: Security) -> bool:
        """Whether anyone's report that states the stored currency may become its source, also
        when others hold the security: the currency stays as it is. From then on it can't be
        picked by hand, and a refresh can drop another fund's prices (#85). Not a pick by hand:
        it counts as a source already, and an admin may still correct it. Nor a security found
        by its symbol alone: there the source decides which files' rows are its own
        (`_by_symbol`), so others' rows could move."""
        return security.currency_source is None and bool(security.tase_number or security.isin)

    def _shared_isin(self, ref: SecurityRef) -> Security | None:
        """The security that has the ISIN of a TASE number not stored yet, when only an admin may
        say that they are one."""
        if not (ref.isin and ref.key.isdigit()):
            return None
        other = self.session.scalar(select(Security).where(Security.isin == ref.isin))
        same = other is not None and same_listing(other, ref.price_unit, ref.currency)
        return other if same else None

    def _claim_isin(self, security: Security, p: Proposal) -> None:
        """Give a security the ISIN a report names for it. If another security holds it (IBKR's,
        stored by ISIN before this TASE number was linked to it), they are one: merged."""
        # What the file names by the symbol alone goes on with the listing, which has an ISIN now.
        for ref in self._named:
            if (
                not ref.isin
                and not ref.key.isdigit()
                and self._named_alone(ref) is None
                and self._by_symbol(ref, False) is security
                and not (
                    any(_is_alone(h, ref) for h in self._holding)
                    and any(h.isin == p.value for h in self._holding)
                )
            ):
                self._kept_on[_alone_key(ref)] = security
        if p.other is not None:
            old = p.other.id
            # Merged away, or the one with the ISIN now: either way the ISIN finds it.
            # (a symbol alone doesn't)
            self._kept_on = {
                k: own if own is not p.other else security if k[0] == "alone" else None
                for k, own in self._kept_on.items()
            }
            try:
                merge_security(self.session, p.other, security)
            except MergeConflictError as e:
                raise ImportError_(str(e)) from e
            self._held.clear()
            self._agreed.clear()  # the duplicate's claims are this one's now
            if old in self._backed:  # what the preview decided holds for the one that stays
                self._backed[security.id] = self._backed.pop(old)
            for on in (self._rows or {}).values():
                moved_rows = {row for row in on if row[0] == old}
                on -= moved_rows
                on |= {(security.id, currency) for _, currency in moved_rows}
        security.isin = p.value

    def _security_id(self, ref: SecurityRef | None, import_id: int | None = None) -> int | None:
        if ref is None:
            return None
        is_tase = ref.key.isdigit()
        security = self._find_security(ref)
        if security is not None and stored_matches.name_of(ref) in self._recorded:
            if import_id:  # a rebuild: what the file says was taken, or asked about, already
                self._record_agreed(security, ref, import_id)
            return security.id
        if security is None:
            security = Security(
                tase_number=ref.key if is_tase else None,
                symbol=ref.symbol or (None if is_tase else ref.key),
                # The ISIN may be another listing's already (see _find_security).
                isin=ref.isin if ref.isin and self._isin_free(ref.isin) else None,
                name=ref.name or ref.key,
                currency=ref.currency,
                currency_source=(
                    CurrencySource.REPORT if ref.currency and ref.currency_stated else None
                ),
                price_unit=ref.price_unit,
                kind=ref.kind or _default_kind(ref.key, is_tase, ref.currency),
                kind_source=KindSource.REPORT if ref.kind is SecurityKind.BOND else None,
            )
            self.session.add(security)
            self.session.flush()
            if is_tase:  # the rule `tik migrate` applies, so they agree
                reclassify(self.session, security)
        elif is_tase and security.tase_number is None:  # `_find_security` checked it may be given
            security.tase_number = ref.key
            reclassify(self.session, security)
        elif (
            not is_tase
            and ref.isin
            and security.isin == ref.isin
            and self.portfolio_id not in demo_ids(self.session)  # its reports rely on no answer
        ):
            for claim in claims.relied_on(
                self.session, security, ref.isin, ref.price_unit, ref.currency
            ):
                claim.final = True
        self._take_facts(security, ref, import_id)  # fill what earlier reports didn't say
        if ref.currency_stated and ref.currency == security.currency:
            # unless the preview decided: another row of this file may state another currency
            self._backed.setdefault(security.id, True)
        return security.id

    def backup(self) -> Path | None:
        """Copy the SQLite DB to backups/ before a commit; keep 30."""
        return backup_database(self.session, self.settings)


# Where the row sat in its file and its raw form differ between exports of the same history, so
# they don't make a row "refreshed" (commit still stores the latest file's versions of them).
_PROVENANCE = {"file_row_index", "raw_json"}


def _same_name(one: SecurityRef, other: SecurityRef) -> bool:
    """Whether a reference names its security by the other's ISIN, not by a TASE number, in the
    same currency."""
    return not one.key.isdigit() and (one.isin, one.currency) == (other.isin, other.currency)


def _alone_key(ref: SecurityRef) -> tuple[str | None, ...]:
    return ("alone", ref.symbol or ref.key, ref.currency, ref.price_unit)


def _other_currency(currency: str | None, ref: SecurityRef) -> bool:
    return len({currency, ref.currency} - {None}) > 1


def _is_alone(one: SecurityRef, other: SecurityRef) -> bool:
    """Whether a reference names its security by the other's symbol alone, in no other currency
    (the unit may differ, as in `_by_symbol`; a coin is only a coin)."""
    return (
        not one.isin
        and not one.key.isdigit()
        and (one.symbol or one.key) == (other.symbol or other.key)
        and not _other_currency(one.currency, other)
        and (one.price_unit is PriceUnit.CRYPTO) == (other.price_unit is PriceUnit.CRYPTO)
    )


def _names(ref: SecurityRef, security: Security) -> bool:
    """Whether a reference gives the security's ISIN or its TASE number."""
    return (ref.isin is not None and ref.isin == security.isin) or (
        ref.key.isdigit() and ref.key == security.tase_number
    )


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
        "raw_json": row.raw,
    }


def _same_listing_name(one: SecurityRef, other: SecurityRef) -> bool:
    """`_same_name`, with the same symbol and price unit too."""
    return _same_name(one, other) and (one.symbol or one.key, one.price_unit) == (
        other.symbol or other.key,
        other.price_unit,
    )
