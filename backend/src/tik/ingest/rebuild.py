"""Rebuild every portfolio's imported data from the raw store, so a parser fix reaches all history.

In place, in one transaction after one backup, all portfolios at once (securities are shared):
the transactions, holdings and reported cash, derived arrivals and price files' prices are deleted,
each committed import is read again from its raw file (reusing its `Import` row: its id, account,
period, row dates and refresh links) with each row on the security its stored matches say
(`ingest/stored_matches.py`), and the user's answers come back onto the rows that match
them. Answers are carried by `(account_id, fingerprint)`, never by transaction id (ids change):
confirmed pairs (securities and cash), derived arrivals, transfer outcomes (and "not a
transfer"). One that no longer matches (the row is gone, or its units, type or dates changed with
the parser) is dropped and counted, and its question returns on Data. Quiet periods, accounts,
securities, action mappings, manual prices, FX, CPI, splits and jobs are kept as they are
(none refers to a transaction id), and so are the admin's answers about what reports say of shared
securities (`ingest/claims.py`): each import goes on saying what its file still says.

Known limit: imports replay in id order, which is the order they were staged in; a held file
committed after a later one (an unknown action answered late) replays first. See
docs/plan/13-storage-backup-and-hosting-readiness.md.
"""

from __future__ import annotations

import contextlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import (
    AccountKind,
    CashModel,
    CashSource,
    FeeSource,
    ImportStatus,
    Institution,
    JobStatus,
    TransactionType,
    TransferOutcome,
)
from tik.db.models import (
    Account,
    CashSnapshot,
    FundFee,
    HoldingsSnapshot,
    Import,
    ImportSecurity,
    Job,
    LoanNotice,
    LoanYear,
    Portfolio,
    Price,
    Security,
    SecurityClassification,
    StagedTransaction,
    Transaction,
)
from tik.importers.added_values import PROPERTY_VERSIONS
from tik.importers.manual import CORRECTION_ACTION, MANUAL_PREFIX
from tik.ingest.claims import holders, rows_on
from tik.ingest.estimates import match_estimated_dates
from tik.ingest.queue import mark_all_previews_due
from tik.ingest.staging import ImportError_, ImportService
from tik.marketdata.price_files import (
    FILE_SOURCES,
    PriceFileIssue,
    count_price_files,
    price_file_issues,
    price_file_problems,
    replay_price_files,
)
from tik.reconcile.raw_audit import raw_audit
from tik.reconcile.rebuild_notes import manual_coin_rows, same_symbol_pairs, securities_with_rows
from tik.reconcile.track_estimate import DERIVED_PARSERS, derive_track_estimates
from tik.reconcile.transfers import (
    DERIVED_ARRIVAL,
    OUT_TYPES,
    confirm_arrival,
    confirm_pair,
    set_outcome,
)
from tik.reconcile.typed_rows import derive_typed_rows
from tik.reconcile.unreported import COMMITTED_SEQ, commit_order, derive_unreported, live_reports

Key = tuple[int, str]  # an account and a row's fingerprint: what stays when ids change
# Told how far a rebuild is: the files read, and all there are to read (every portfolio's). Equal:
# they are all read, and what follows them is left. It mustn't raise, nor write through the
# rebuild's session.
Progress = Callable[[int, int], None]


class RebuildRefused(RuntimeError):
    """Nothing was written: a rebuild can't start (`lines` say why). `coded` says it again as
    codes with parameters (`code`, and `file` for a missing report file) that the app words."""

    def __init__(self, lines: list[str], coded: list[dict[str, str]] | None = None) -> None:
        super().__init__("; ".join(lines))
        self.lines = lines
        self.coded = coded if coded is not None else [{"code": "other"} for _ in lines]


class RebuildFailed(RuntimeError):
    """A file couldn't be read again; everything was rolled back."""


@dataclass
class RebuildResult:
    imports_replayed: int = 0
    held_restaged: int = 0
    held_kept: int = 0  # held files that couldn't be read again, left as they were
    answers_reapplied: int = 0
    answers_dropped: int = 0
    maya_files: int = 0
    securities_merged: int = 0  # had rows before, none after: merged into one with the symbol
    # Typed rows that counted before and are now left out: a report states their days' figures.
    corrections_left_out: int = 0
    backup: Path | None = None


def preflight(
    session: Session,
    settings: Settings,
    ignore_job_id: int | None = None,
    portfolio_id: int | None = None,
) -> None:
    """Raise RebuildRefused, naming what is wrong, unless a rebuild can start: every committed
    import's raw file (and every committed price file) is in the raw store and no job is running.
    (A read-only database is the caller's check: it holds the lock.) With `portfolio_id` (the web
    job's), a missing file of another portfolio is said once, without its name or a count: the
    rebuild covers every portfolio's files, but nothing shown may reveal another's."""
    missing = raw_audit(session, settings)
    mine = [m for m in missing if portfolio_id is None or m.portfolio_id == portfolio_id]
    problems = [
        f"import {m.import_id}: {m.institution}, {m.file_name} is missing from the raw store"
        for m in mine
    ]
    coded = [{"code": "file_missing", "file": m.file_name} for m in mine]
    if len(mine) < len(missing):
        problems.append("a report file that isn't in this portfolio is missing from the raw store")
        coded.append({"code": "file_missing_other"})
    all_issues = price_file_issues(session, settings)
    unheld: list[PriceFileIssue] = []
    if portfolio_id is None:
        own_issues = all_issues
    else:
        # As `file_notes` decides: the portfolio's own files, and what the backfill found (or
        # no file reproduces) on a security it holds. What the backfill found on a security no
        # portfolio holds any more is no portfolio's: no Data page lists it (old#275). The rest is
        # another's: said once.
        held = securities_with_rows(session, portfolio_id)
        held_anywhere = securities_with_rows(session)
        own_issues = [
            i
            for i in all_issues
            if (i.portfolio_id == portfolio_id)
            or (i.portfolio_id is None and i.security_id in held)
        ]
        unheld = [
            i for i in all_issues if i.portfolio_id is None and i.security_id not in held_anywhere
        ]
    prices = price_file_problems(session, settings, own_issues)
    problems += prices
    coded += [{"code": "price_file"} for _ in prices]
    if unheld:
        problems.append("a price file of a security no portfolio holds is missing or can't be read")
        coded.append({"code": "price_file_unheld"})
    if len(own_issues) + len(unheld) < len(all_issues):
        problems.append("a price file that isn't in this portfolio is missing or can't be read")
        coded.append({"code": "price_file_other"})
    busy = select(Job.id).where(Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]))
    if ignore_job_id is not None:
        busy = busy.where(Job.id != ignore_job_id)
    if session.scalars(busy).first() is not None:
        problems.append("a job is running; wait for it to finish")
        coded.append({"code": "job_running"})
    if problems:
        raise RebuildRefused(problems, coded)


def take_write_lock(session: Session) -> None:
    """SQLite: take the database's write lock now (readers still read), so that a write already
    in flight finishes before the rebuild reads anything, and any other waits until it ends:
    nothing can commit between what the rebuild reads and what it deletes. Held until the
    session's commit or rollback. Other databases lock row by row; nothing to do here."""
    conn = session.connection()
    if conn.dialect.name != "sqlite":
        return
    raw = conn.connection.dbapi_connection
    if raw is None or raw.in_transaction:
        return  # a write of this session already holds it
    try:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    except OperationalError as e:
        session.rollback()
        raise RebuildRefused(
            ["the data is being changed; try again in a moment"], [{"code": "data_busy"}]
        ) from e


@dataclass
class _Answers:
    pairs: list[tuple[Key, Key]] = field(default_factory=list)  # out, in
    arrivals: list[tuple[Key, int, datetime]] = field(default_factory=list)  # out, account, when
    outcomes: list[tuple[Key, TransferOutcome, datetime | None, str | None]] = field(
        default_factory=list
    )
    unkeyed: int = 0  # answers that can't be told apart from other rows: dropped


def _capture(session: Session) -> _Answers:
    """The user's answers on transaction rows, by stable identity."""
    taken = Counter(
        (a, f) for a, f in session.execute(select(Transaction.account_id, Transaction.fingerprint))
    )

    def key(t: Transaction) -> Key | None:
        found = (t.account_id, t.fingerprint)
        return found if taken[found] == 1 else None

    found = _Answers()
    answered = session.scalars(
        select(Transaction)
        .where(Transaction.transfer_ref.is_not(None) | Transaction.transfer_outcome.is_not(None))
        .order_by(Transaction.id)
    ).all()
    refs: dict[str, list[Transaction]] = {}
    for t in answered:
        if t.transfer_ref is not None:
            refs.setdefault(t.transfer_ref, []).append(t)
        elif t.transfer_outcome is not None:
            k = key(t)
            if k is None:
                found.unkeyed += 1
            else:
                found.outcomes.append(
                    (k, t.transfer_outcome, t.transfer_outcome_at, t.transfer_outcome_in_key)
                )
    for rows in refs.values():
        outs = [t for t in rows if t.type in OUT_TYPES]
        others = [t for t in rows if t.type not in OUT_TYPES]
        if len(rows) != 2 or len(outs) != 1:
            found.unkeyed += 1
            continue
        out, other = outs[0], others[0]
        out_key, other_key = key(out), key(other)
        if out_key is None or other_key is None:
            found.unkeyed += 1
        elif other.raw_action == DERIVED_ARRIVAL:
            derived = session.get(Import, other.import_id)
            assert derived is not None
            found.arrivals.append((out_key, other.account_id, derived.imported_at))
        else:
            found.pairs.append((out_key, other_key))
    return found


def _delete_imported(session: Session) -> None:
    """Everything the imports produced, in foreign-key order. Manual cash balances stay."""
    committed = select(Import.id).where(Import.status == ImportStatus.COMMITTED)
    session.execute(delete(StagedTransaction).where(StagedTransaction.import_id.in_(committed)))
    session.execute(delete(HoldingsSnapshot))
    session.execute(delete(CashSnapshot).where(CashSnapshot.source != CashSource.MANUAL))
    session.execute(delete(Transaction))
    session.execute(delete(LoanYear))
    session.execute(delete(LoanNotice))
    session.execute(delete(Import).where(Import.parser_version.in_(DERIVED_PARSERS)))
    session.execute(delete(Price).where(Price.source.in_(FILE_SOURCES)))
    session.execute(delete(FundFee).where(FundFee.source == FeeSource.MAYA_FILE))
    session.flush()


def _reapply(session: Session, answers: _Answers) -> tuple[int, int]:
    """Put the answers back on the rows that match; (reapplied, dropped)."""
    count = Counter(
        (a, f) for a, f in session.execute(select(Transaction.account_id, Transaction.fingerprint))
    )
    rows = {
        (t.account_id, t.fingerprint): t
        for t in session.scalars(select(Transaction))
        if count[(t.account_id, t.fingerprint)] == 1
    }
    portfolios = {a.id: a.portfolio_id for a in session.scalars(select(Account))}
    kept, dropped = 0, answers.unkeyed

    def portfolio_of(t: Transaction) -> int:
        return portfolios[t.account_id]

    for out_key, in_key in answers.pairs:
        out, inn = rows.get(out_key), rows.get(in_key)
        try:
            if out is None or inn is None:
                raise ValueError("a side is gone")
            confirm_pair(session, portfolio_of(out), out.id, inn.id)
            kept += 1
        except ValueError:
            dropped += 1
    for out_key, account_id, imported_at in answers.arrivals:
        out = rows.get(out_key)
        try:
            if out is None:
                raise ValueError("the sender's row is gone")
            ref = confirm_arrival(session, portfolio_of(out), out.id, account_id)
            arrival = session.scalars(
                select(Transaction).where(
                    Transaction.transfer_ref == ref, Transaction.raw_action == DERIVED_ARRIVAL
                )
            ).one()
            derived = session.get(Import, arrival.import_id)
            assert derived is not None
            derived.imported_at = imported_at
            kept += 1
        except ValueError:
            dropped += 1
    for out_key, outcome, answered_at, deposit_key in answers.outcomes:
        out = rows.get(out_key)
        try:
            if out is None:
                raise ValueError("the row is gone")
            if deposit_key is not None:  # tied to a deposit: kept only while that row is still here
                in_account, _, fingerprint = deposit_key.partition(":")
                if (int(in_account), fingerprint) not in rows:
                    raise ValueError("the deposit is gone")
            set_outcome(session, portfolio_of(out), out.id, outcome, in_key=deposit_key)
            out.transfer_outcome_at = answered_at
            kept += 1
        except ValueError:
            dropped += 1
    session.flush()
    return kept, dropped


# SQLite's page cache for the rebuild's connection, in KiB (negative means KiB): large enough that
# the rebuild's writes stay in memory until the commit. A cache that fills makes SQLite spill dirty
# pages to the file, which takes the exclusive lock early and fails other requests with "database
# is locked" for the rest of the rebuild.
REBUILD_CACHE_KIB = 200_000


def _page_cache(dbapi: Any, size: int | None = None) -> int:
    """Set the DBAPI connection's page cache (`size` as `PRAGMA cache_size` takes it) and return
    the one it had. Directly on the connection, so it works whatever state the session is in."""
    cursor = dbapi.cursor()
    try:
        previous = int(cursor.execute("PRAGMA cache_size").fetchone()[0])
        if size is not None:
            cursor.execute(f"PRAGMA cache_size = {int(size)}")
    finally:
        cursor.close()
    return previous


def rebuild(
    session: Session,
    settings: Settings,
    ignore_job_id: int | None = None,
    portfolio_id: int | None = None,
    progress: Progress = lambda _done, _total: None,
) -> RebuildResult:
    """Rebuild everything imported, in one transaction (committed at the end; rolled back, and
    the error raised, if anything fails). `ignore_job_id` is the caller's own job row;
    `portfolio_id` the portfolio asking (for what a refusal may name). `progress` is told how far
    it is, before the first file and after each."""
    take_write_lock(session)
    try:
        preflight(session, settings, ignore_job_id, portfolio_id)
    except RebuildRefused:
        session.rollback()  # lets go of the lock
        raise
    result = RebuildResult()
    # Raised for this rebuild only, on the connection the session holds; put back (directly on
    # that connection) just before the commit or rollback, which hand the connection back to the
    # pool, so it never goes back raised.
    dbapi = (
        session.connection().connection.dbapi_connection
        if session.get_bind().dialect.name == "sqlite"
        else None
    )
    previous_cache = None if dbapi is None else _page_cache(dbapi, -REBUILD_CACHE_KIB)

    def restore_cache() -> None:
        if dbapi is not None and previous_cache is not None:
            _page_cache(dbapi, previous_cache)

    try:
        result.backup = backup_database(session, settings, "rebuild")
        _run(session, settings, result, progress)
        restore_cache()
        session.commit()
    except BaseException as e:
        # The error may have left the connection unusable: the rollback (and this error) matter
        # more than putting the cache size back.
        with contextlib.suppress(Exception):
            restore_cache()
        session.rollback()
        if isinstance(e, Exception) and not isinstance(e, RebuildFailed):
            raise RebuildFailed(f"{type(e).__name__}: {e}") from e
        raise
    return result


def _hold_ids(session: Session, floor: int | None) -> tuple[Portfolio, Import] | None:
    """Keep new transaction ids above every old one (SQLite hands out the largest id plus one, so
    after the delete they would start again at 1, and a page loaded before the rebuild could then
    answer about another row): a placeholder row at the old largest id, in a throwaway portfolio no
    query reaches, until the end."""
    if floor is None:
        return None
    temp = Portfolio(name="rebuild: placeholder")
    session.add(temp)
    session.flush()
    account = Account(
        portfolio_id=temp.id,
        institution=Institution.OTSAR,
        display_name="placeholder",
        account_kind=AccountKind.BANK_SECURITIES,
        cash_model=CashModel.OUTSIDE,
        base_currency="ILS",
    )
    session.add(account)
    session.flush()
    imp = Import(
        portfolio_id=temp.id,
        account_id=account.id,
        file_name="placeholder",
        file_sha256="0" * 64,
        raw_path="",
        imported_at=datetime.now(UTC),
        status=ImportStatus.DISCARDED,
    )
    session.add(imp)
    session.flush()
    session.add(
        Transaction(
            id=floor,
            account_id=account.id,
            import_id=imp.id,
            fingerprint="placeholder",
            value_date=date(2000, 1, 1),
            type=TransactionType.UNKNOWN,
            raw_action="placeholder",
            currency="ILS",
            amount_ccy=Decimal(0),
            raw_json={},
        )
    )
    session.flush()
    return temp, imp


def _release_ids(session: Session, held: tuple[Portfolio, Import] | None) -> None:
    if held is None:
        return
    temp, imp = held
    session.execute(delete(Transaction).where(Transaction.import_id == imp.id))
    session.execute(delete(Import).where(Import.id == imp.id))
    session.execute(delete(Account).where(Account.portfolio_id == temp.id))
    session.execute(delete(Portfolio).where(Portfolio.id == temp.id))
    session.flush()


def _replay_all(
    session: Session,
    service: Callable[[Import], ImportService],
    again: list[Import],
    result: RebuildResult,
    read: Callable[[], None] = lambda: None,
) -> None:
    """Replay in commit order. An import older than the commit numbers is replayed by id, which
    was the order the web app staged them in, not always the order they were committed in: one
    that is blocked (a correction before the account's first official report, say) waits, with
    what it wrote undone, and is tried again after the others, until a pass makes no progress;
    then the first one still waiting fails the rebuild. `read` is called after each replayed."""
    waiting = sorted(again, key=commit_order)
    while waiting:
        later: list[Import] = []
        errors: dict[int, ImportError_] = {}
        for imp in waiting:
            try:
                with session.begin_nested():
                    service(imp).replay(imp, commit=True)
            except ImportError_ as e:
                if COMMITTED_SEQ in (imp.summary_json or {}):
                    raise RebuildFailed(f"import {imp.id} ({imp.file_name}): {e}") from e
                errors[imp.id] = e
                later.append(imp)
                continue
            except Exception as e:
                raise RebuildFailed(f"import {imp.id} ({imp.file_name}): {e}") from e
            result.imports_replayed += 1
            read()
        if later and len(later) == len(waiting):
            first = later[0]
            raise RebuildFailed(
                f"import {first.id} ({first.file_name}): {errors[first.id]}"
            ) from errors[first.id]
        waiting = later


def _corrections(session: Session) -> dict[Key, date]:
    """The stored rows typed as corrections, with their days."""
    rows = session.execute(
        select(Transaction.account_id, Transaction.fingerprint, Transaction.value_date).where(
            Transaction.raw_action.startswith(CORRECTION_ACTION)
        )
    )
    return {(account_id, fingerprint): day for account_id, fingerprint, day in rows}


def _gone_inside_reports(session: Session, before: dict[Key, date]) -> int:
    """How many typed rows that were stored before aren't now, as a report states the figures of
    their days: left out when their file was replayed, or replaced when the report was."""
    now = _corrections(session)
    gone = [(account_id, day) for (account_id, f), day in before.items()
            if (account_id, f) not in now]  # fmt: skip
    periods = {
        account_id: [(r.period_from, r.period_to) for r in live_reports(session, account_id)]
        for account_id in {account_id for account_id, _ in gone}
    }
    return sum(
        any(start and end and start <= day <= end for start, end in periods[account_id])
        for account_id, day in gone
    )


def _match_again(session: Session, settings: Settings, portfolio_ids: set[int]) -> None:
    """Before the rows go: every import's stored matches, which say where its rows go back to, as
    the rows say now. Without those that the two repairs Data Health announces
    (`reconcile/rebuild_notes.py`) are about: the rules decide again about these names."""
    for portfolio_id in sorted(portfolio_ids):
        ImportService(session, settings, portfolio_id).fill_matches(every=True)
        coins = [coin.id for coin, _ in manual_coin_rows(session, portfolio_id)]
        twins = [newer.id for _, newer in same_symbol_pairs(session, portfolio_id)]
        theirs = select(Import.id).where(Import.portfolio_id == portfolio_id)
        manual = theirs.where(Import.parser_version.startswith(MANUAL_PREFIX))
        for ids, of in ((coins, manual), (twins, theirs)):
            session.execute(
                delete(ImportSecurity)
                .where(ImportSecurity.security_id.in_(ids), ImportSecurity.import_id.in_(of))
                .execution_options(synchronize_session=False)
            )
    session.expire_all()


def _remove_empty(session: Session, created: set[int]) -> None:
    """Remove the securities that this rebuild stored for a file whose rows a later one replaced.
    Nobody else knows them yet: only the rebuild's own records and questions are about them."""
    empty = created - securities_with_rows(session)
    session.execute(
        delete(SecurityClassification).where(SecurityClassification.security_id.in_(empty))
    )
    session.execute(delete(Security).where(Security.id.in_(empty)))
    session.expire_all()


def _run(session: Session, settings: Settings, result: RebuildResult, progress: Progress) -> None:
    answers = _capture(session)
    typed = _corrections(session)
    imports = list(
        session.scalars(
            select(Import)
            .where(
                Import.status != ImportStatus.DISCARDED,
                # A property's values and similar sales wait beside those typed in the app: no rows.
                Import.parser_version.not_in((*DERIVED_PARSERS, *PROPERTY_VERSIONS)),
            )
            .order_by(Import.id)
        )
    )
    floor = session.scalar(select(func.max(Transaction.id)))
    had_rows = securities_with_rows(session)
    # Who holds what can't be read from the rows while they are replayed: a file read differently
    # now still changes no shared fact of a security another portfolio holds (old#335).
    held_before = holders(session)
    # A name that a file didn't have before a parser fix stays with the import's other rows (#161).
    were_on = rows_on(session)
    _match_again(session, settings, {i.portfolio_id for i in imports})
    stored = set(session.scalars(select(Security.id)))
    _delete_imported(session)
    held_ids = _hold_ids(session, floor)
    # Each import sees only what was committed before it, as when it was first imported: the
    # ones to commit again are staged until their turn.
    again = [i for i in imports if i.status is ImportStatus.COMMITTED]
    held = [i for i in imports if i.status is ImportStatus.STAGED]
    for imp in again:
        imp.status = ImportStatus.STAGED
    session.flush()
    total, done = len(again) + len(held) + count_price_files(session), 0
    progress(done, total)

    def read() -> None:
        nonlocal done
        done += 1
        progress(done, total)

    services: dict[int, ImportService] = {}

    def service(imp: Import) -> ImportService:
        if imp.portfolio_id not in services:
            services[imp.portfolio_id] = ImportService(
                session, settings, imp.portfolio_id, holders=held_before, were_on=were_on
            )
        return services[imp.portfolio_id]

    _replay_all(session, service, again, result, read)
    result.corrections_left_out = _gone_inside_reports(session, typed)
    for imp in held:
        try:
            service(imp).replay(imp, commit=False)  # writes only after the file parsed
            result.held_restaged += 1
        except Exception:
            result.held_kept += 1  # the file can't be read now: its rows stay as they were
        read()
    result.answers_reapplied, result.answers_dropped = _reapply(session, answers)
    result.maya_files = replay_price_files(session, settings, read)
    if done < total:  # two securities with the same price file became one: read once
        progress(total, total)
    result.securities_merged = len(had_rows - securities_with_rows(session))
    _release_ids(session, held_ids)
    for portfolio_id in sorted({i.portfolio_id for i in imports}):
        derive_unreported(session, portfolio_id)
        derive_track_estimates(session, portfolio_id)
        match_estimated_dates(session, portfolio_id)
    # Every portfolio's: a property with no file has typed rows all the same.
    for portfolio_id in session.scalars(select(Portfolio.id).order_by(Portfolio.id)).all():
        derive_typed_rows(session, portfolio_id)
    _remove_empty(session, set(session.scalars(select(Security.id))) - stored)
    # Every staged file's stored preview was computed from what the rebuild has just rewritten.
    mark_all_previews_due(session)
    session.flush()
