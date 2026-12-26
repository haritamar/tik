"""A one-off copy of a local database and its raw files into a hosted tik's empty ones (old#297).

`tik copy-db` runs where the hosted database is reachable (a job beside the app, say, so the
database password never lands on a laptop). It:

1. checks the source SQLite file is at this code's alembic head, with the seed mappings this code
   ships (otherwise: run `tik migrate` locally first);
2. upgrades the target Postgres to head and syncs seed data (`tik migrate`'s code path);
3. refuses unless the target holds no portfolio data but the demo's (and what a build of it left
   hidden), which it then deletes (`tik.demo.build.delete_demo`). Users other than the built-in
   local one, their saved keys and the people allowed to sign in (`KEPT_TABLES`) may be there
   (someone already signed in) and are kept untouched; a source row colliding
   with one of them (id or unique value) is refused;
4. copies every raw file into the raw store (hash checked after writing; a file already there
   with the same hash is skipped);
5. in ONE transaction: removes the rows `tik migrate` made (the built-in local user and the seed
   action mappings), copies every table in foreign-key order with the source's ids, resets every
   id sequence past the largest id (of both sides), and compares both sides (row counts, then
   every column of every row, money exactly as Decimal) before committing. Any mismatch rolls
   it all back;
6. once that is committed, looks for each raw file again and puts back one that went meanwhile
   (`restore_raw`), then deletes the files that only the target's replaced errors named
   (`drop_error_files`).

Output is counts only: table names and numbers, never a value. Every failure is a `CopyDbError`
whose message is safe to show.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import (
    JSON,
    Connection,
    Dialect,
    Engine,
    Integer,
    MetaData,
    String,
    Table,
    TypeDecorator,
    UniqueConstraint,
    column,
    delete,
    func,
    select,
    text,
    update,
)
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from tik import access
from tik.config import Settings, sqlite_url
from tik.db.base import Base
from tik.db.enums import FeedbackStatus, Institution, JobStatus
from tik.db.migrate import alembic_config, migrate
from tik.db.models import Account, ActionMapping, ErrorLog, Import, Job, Portfolio, PriceFile, User
from tik.db.seed import SEED_MAPPINGS
from tik.db.session import make_engine
from tik.demo.build import DemoBusyError, delete_demo, keep_builds_out
from tik.demo.delete import rows_of_others
from tik.ingest.fetch import was_fetched
from tik.ingest.raw_store import (
    BucketRawStore,
    LocalRawStore,
    RawStore,
    raw_store,
    sha256_hex,
    unreadable_store,
)
from tik.ingest.staging import FETCHED_BY
from tik.objects import StorageError, open_bucket

BATCH = 2000
SOURCE_DB_NAME = "tik.db"
SOURCE_RAW_DIR = "raw/"
DEMO_BUSY = "a build of the demo portfolio is at work in the target: run the copy again after it"


class CopyDbError(RuntimeError):
    """A refusal or a failed check; the message never holds a value from the data."""


@dataclass
class RawReport:
    copied: int = 0
    skipped: int = 0  # already in the store with the same hash
    bad_name: int = 0  # a name that is not its content's SHA-256
    bad_copy: int = 0  # written, but not read back as the same bytes
    missing: int = 0  # listed, but gone or unreadable when read
    names: list[str] = field(default_factory=list)  # the source's files, now all in the target

    @property
    def shas(self) -> set[str]:
        return {name.partition(".")[0] for name in self.names}

    @property
    def failed(self) -> int:
        return self.bad_name + self.bad_copy + self.missing

    def describe(self) -> str:
        return (
            f"{self.bad_name} named other than their hash, {self.bad_copy} failed the check "
            f"after copying, {self.missing} unreadable"
        )


@dataclass
class CopyReport:
    counts: dict[str, int] = field(default_factory=dict)  # rows per table (equal on both sides)
    raw: RawReport = field(default_factory=RawReport)
    raw_restored: int = 0  # raw files gone from the target by the commit, and put back
    raw_lost: int = 0  # those that couldn't be looked for or put back (the copy stands)
    demos: int = 0  # the target's demo, and portfolios a build left, deleted before the copy
    removed: dict[str, int] = field(default_factory=dict)  # target rows replaced, per table
    stamped: int = 0  # fetched imports given `fetched_by` (with --fetched-by)
    unowned: int = 0  # fetched imports left without one (without it)
    error_files: int = 0  # files of the target's replaced errors, deleted after the copy
    error_files_left: int = 0  # those that couldn't be deleted (the copy stands)

    @property
    def rows(self) -> int:
        return sum(self.counts.values())


# Not copied: the target's own data version (its triggers move it with the copy) and the stored
# figures (computed from the target's data, never carried over), and the connected assistants, as a
# connection belongs to the address it was made at, with what they proposed, changed and sent. A
# local tik has no suggestions: its one user is the admin.
NOT_COPIED = frozenset(
    {
        "data_version",
        "analytics_cache",
        "connector_clients",
        "connector_requests",
        "connections",
        "connector_codes",
        "connector_tokens",
        "proposals",
        "connector_changes",
        "connector_files",
        "security_suggestions",
        "security_suggestion_links",
        "security_suggestion_senders",
    }
)


class _LeftOut(TypeDecorator[int]):
    """A reference to a table that isn't copied (the connection a batch was sent through): read as
    NULL, so it is copied as NULL."""

    impl = Integer
    cache_ok = True

    def process_result_value(self, value: int | None, dialect: Dialect) -> None:
        return None


def _tables() -> list[Table]:
    """The schema's tables in foreign-key order, without NOT_COPIED, with JSON columns that keep
    a missing value as SQL NULL (the default would write the JSON `null` for a None), so the copy
    is exact but for references to NOT_COPIED, which are left out."""
    metadata = MetaData()
    copies = {
        t.name: t.to_metadata(metadata)
        for t in Base.metadata.tables.values()
        if t.name not in NOT_COPIED
    }
    for table in copies.values():
        for col in table.columns:
            if isinstance(col.type, JSON):
                col.type = JSON(none_as_null=True)
        for constraint in list(table.foreign_key_constraints):
            if constraint.elements[0].target_fullname.partition(".")[0] in NOT_COPIED:
                for col in constraint.columns:
                    col.type = _LeftOut()
                for key in constraint.elements:  # it names a table that isn't in this schema
                    key.parent.foreign_keys.discard(key)
                    table.foreign_keys.discard(key)
                table.constraints.discard(constraint)
    return [copies[t.name] for t in Base.metadata.sorted_tables if t.name in copies]


def check_source(engine: Engine, settings: Settings) -> None:
    """Refuse a source that is not at this code's head with this code's seed mappings."""
    head = ScriptDirectory.from_config(alembic_config(settings.db_url)).get_current_head()
    with engine.connect() as conn:
        if MigrationContext.configure(conn).get_current_revision() != head:
            raise CopyDbError(
                "the source database is not at this version's schema: run `tik migrate` on it "
                "(locally) first"
            )
        rows = conn.execute(
            select(
                ActionMapping.institution,
                ActionMapping.raw_action,
                ActionMapping.description_regex,
                ActionMapping.condition,
                ActionMapping.normalized_type,
                ActionMapping.priority,
            ).where(ActionMapping.is_seed.is_(True))
        ).all()
    have = {(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows}
    want = {(*m.key, m.normalized_type, m.priority) for m in SEED_MAPPINGS}
    if have != want or len(rows) != len(want):
        raise CopyDbError(
            "the source database's seed mappings differ from this version's: run `tik migrate` "
            "on it (locally) first"
        )


# Per-user rows that are not portfolio data: the hosted database may already hold a
# signed-in user, saved API keys, the people allowed to sign in, the devices that get
# notifications and what was told there. They are kept untouched; the copy refuses if a source row
# collides with one of them. (Feedback and the error log are not listed: they may point at
# portfolios, so they count as data.)
KEPT_TABLES = ("users", "user_secrets", "allowed_people", "push_devices", "notifications")


# Rows the hosted database may already hold that are not portfolio data, and that the source's
# rows replace (deleted from the target inside the copy transaction, counts printed):
# - what only the refresh job fills (the daily refresh runs from the first deploy): shared
#   re-fetchable market data and its fetch log;
# - the securities and everything about one (what a refresh found, what an admin entered). Only an
#   import makes a security, and any other portfolio refuses the copy, so they are the demo's,
#   which leaves them when it is deleted. Pension tracks are not here: a person uploads them;
# - finished jobs (a pending or running one refuses the copy);
# - error_log and feedback rows with no portfolio (from trying the app out, the demo included);
# - Maya files recorded with no portfolio: only `backfill_price_files` does that, for a file whose
#   prices are stored. Here it is a demo's: a copy that failed may have left the source's file.
REFRESH_TABLES = ("cpi", "risk_free_rates", "fx_rates", "house_index", "prices",
                  "marketdata_fetches")  # fmt: skip
SECURITY_TABLES = (
    "securities",
    "security_splits",
    "security_classifications",
    "security_claims",
    "security_pair_answers",
    "fund_fees",
    "fund_exposure",
    "fund_yahoo_mix",
    "fund_metadata",
)
REPLACED_TABLES = REFRESH_TABLES + SECURITY_TABLES
PORTFOLIO_LESS_TABLES = ("error_log", "feedback", "price_files")
ACTIVE_JOBS = (JobStatus.PENDING, JobStatus.RUNNING)


def non_empty_tables(
    conn: Connection, tables: list[Table], demos: Collection[int] = ()
) -> list[str]:
    """The tables that hold portfolio data or anything else the copy would mix with: every table
    except KEPT_TABLES (per-user rows), REPLACED_TABLES and finished jobs, portfolio-less
    PORTFOLIO_LESS_TABLES rows (all replaced by the copy) and the seed action mappings that
    `tik migrate` makes. Rows of the portfolios `demos` don't count. A pending or running job is
    listed as `jobs (pending or running)`. Empty list: no portfolio data."""
    found: list[str] = []
    for table in tables:
        if table.name in KEPT_TABLES or table.name in REPLACED_TABLES:
            continue
        query = select(func.count()).select_from(table).where(rows_of_others(table, demos))
        name = table.name
        if table.name == ActionMapping.__tablename__:
            query = query.where(
                ~(table.c.is_seed.is_(True) & table.c.portfolio_id.is_(None)),
            )
        elif table.name == Job.__tablename__:
            query = query.where(table.c.status.in_(ACTIVE_JOBS))
            name = "jobs (pending or running)"
        elif table.name in PORTFOLIO_LESS_TABLES:
            query = query.where(table.c.portfolio_id.is_not(None))
        if conn.scalar(query):
            found.append(name)
    return found


def clear_replaced(conn: Connection, tables: list[Table]) -> tuple[dict[str, int], set[str]]:
    """Delete the target rows the source's replace (see REPLACED_TABLES): the rows deleted per
    table, and the files (by hash) that the deleted errors named. Settled errors' too: settling one
    deletes its file under `unreadable/`, not a demo's kept in the raw store."""
    removed: dict[str, int] = {}
    files: set[str] = set()
    for table in reversed(tables):  # a security goes after what points at it
        if table.name in REPLACED_TABLES:
            statement = delete(table)
        elif table.name == Job.__tablename__:
            statement = delete(table).where(table.c.status.not_in(ACTIVE_JOBS))
        elif table.name in PORTFOLIO_LESS_TABLES:
            statement = delete(table).where(table.c.portfolio_id.is_(None))
        else:
            continue
        if table.name == ErrorLog.__tablename__:
            # From the delete itself: an error recorded just before it is among them.
            named = conn.scalars(statement.returning(table.c.file_sha256)).all()
            removed[table.name] = len(named)
            files = {sha for sha in named if sha}
        else:
            removed[table.name] = conn.execute(statement).rowcount
    return {k: v for k, v in removed.items() if v}, files


def _error_wants(conn: Connection, sha: str) -> bool:
    """Whether an open error names the file."""
    query = select(ErrorLog.id).where(
        ErrorLog.file_sha256 == sha, ErrorLog.status == FeedbackStatus.OPEN
    )
    return conn.scalar(query.limit(1)) is not None


def _data_wants(conn: Connection, sha: str) -> bool:
    """Whether an import, a Maya file's record or an open error names the file."""
    queries = (
        select(Import.id).where(Import.file_sha256 == sha),
        select(PriceFile.id).where(PriceFile.sha256 == sha),
    )
    return _error_wants(conn, sha) or any(conn.scalar(q.limit(1)) is not None for q in queries)


def drop_error_files(
    engine: Engine, settings: Settings, shas: Collection[str], copied: Collection[str]
) -> tuple[int, int]:
    """Delete the files of the errors the copy replaced (`shas`), once it is committed: how many
    files went, and of how many errors' files some couldn't be deleted. Never raises, as the copy
    stands whatever happens here.

    Such a file is under `unreadable/` (an upload tik couldn't read), or in the raw store: a demo's,
    which deleting the demo left for the open error that named it. One that the target's rows, now
    the source's, need stays; so does a raw file the source has (`copied`), in a row or not."""
    gone, failed = 0, set[str]()
    places: tuple[tuple[RawStore, Callable[[Connection, str], bool], set[str]], ...] = (
        (unreadable_store(settings), _error_wants, set(shas)),
        (raw_store(settings), _data_wants, set(shas) - set(copied)),
    )
    for store, wants, candidates in places:
        if not candidates:
            continue
        try:
            keys = [k for k in store.list() if k.partition(".")[0] in candidates]
        except Exception:
            failed |= candidates
            continue
        for key in keys:
            sha = key.partition(".")[0]
            try:
                with engine.connect() as conn:
                    if wants(conn, sha):
                        continue
                try:
                    data = store.get(key)
                except FileNotFoundError:  # gone meanwhile: declined, or the bucket's rule
                    continue
                store.delete(key)
                try:
                    with engine.connect() as conn:
                        back = wants(conn, sha)
                except Exception:  # can't tell: it stays, and is counted
                    store.put(data, key[len(sha) :])
                    raise
                if back:  # uploaded again meanwhile: put it back
                    store.put(data, key[len(sha) :])
                else:
                    gone += 1
            except Exception:
                failed.add(sha)
    return gone, len(failed)


def kept_counts(conn: Connection, tables: list[Table]) -> dict[str, int]:
    """Rows of KEPT_TABLES that stay in the target (every user but the built-in local one)."""
    out: dict[str, int] = {}
    for table in tables:
        if table.name not in KEPT_TABLES:
            continue
        query = select(func.count()).select_from(table)
        if table.name == "users":
            query = query.where(table.c.is_local.is_(False))
        out[table.name] = conn.scalar(query) or 0
    return out


def check_collisions(
    source: Connection, target: Connection, tables: list[Table], demos: Collection[int] = ()
) -> None:
    """Refuse when a source row of a kept table has the id or a unique value of a target row that
    stays (counts only). Rows of the portfolios `demos` don't stay."""
    bad: list[str] = []
    for table in tables:
        if table.name not in KEPT_TABLES:
            continue
        unique = [
            tuple(c.name for c in con.columns)
            for con in table.constraints
            if isinstance(con, UniqueConstraint)
        ] + [(c.name,) for c in table.columns if c.unique]
        keys = [tuple(c.name for c in table.primary_key.columns), *unique]
        stay = select(table).where(rows_of_others(table, demos))
        if table.name == "users":
            stay = stay.where(table.c.is_local.is_(False))
        kept = [dict(r._mapping) for r in target.execute(stay)]
        n = 0
        for row in (dict(r._mapping) for r in source.execute(select(table))):
            if any(
                all(row[c] is not None for c in key)
                and any(all(k[c] == row[c] for c in key) for k in kept)
                for key in keys
            ):
                n += 1
        if n:
            bad.append(f"{table.name}: {n} rows")
    if bad:
        raise CopyDbError(
            "rows of the source collide with users already in the target ("
            + "; ".join(bad)
            + "); remove the hosted user first (and its keys), then run the copy again"
        )


def scan_source(source: Connection, tables: list[Table]) -> None:
    """Refuse, before anything is written, a source value Postgres would not take: text longer
    than its column's length, or containing NUL. Counts per column only, never a value."""
    bad: list[str] = []
    for table in tables:
        for col in table.columns:
            if not isinstance(col.type, String):
                continue
            limit = getattr(col.type, "length", None)
            long = nul = 0
            # Untyped, so an unknown enum value is read as text, not raised with its value.
            rows: Any = source.execute(select(column(col.name)).select_from(table))
            for row in rows:
                value: Any = row[0]
                if isinstance(value, str):
                    long += limit is not None and len(value) > limit
                    nul += "\x00" in value
            if long:
                bad.append(f"{table.name}.{col.name}: {long} values longer than {limit}")
            if nul:
                bad.append(f"{table.name}.{col.name}: {nul} values with a NUL character")
    if bad:
        raise CopyDbError(
            "the source holds values Postgres cannot take (fix them locally first): "
            + "; ".join(bad)
        )


def _copy_table(source: Connection, target: Connection, table: Table) -> int:
    count = 0
    result = source.execution_options(stream_results=True).execute(select(table))
    for part in result.partitions(BATCH):
        rows = [dict(row._mapping) for row in part]
        target.execute(table.insert(), rows)
        count += len(rows)
    return count


def _is_unowned_fetch(name: str, summary: Any, institution: Institution | None) -> bool:
    """A fetched import (by `ingest.fetch.was_fetched`'s own rule: its flag, else, with no flag,
    its file name; a NULL summary included) that has no `fetched_by`."""
    if institution is None or not was_fetched(name, summary, institution):
        return False
    return FETCHED_BY not in (summary or {})


def _stamped(name: str, summary: Any, institution: Institution | None, user_id: int | None) -> Any:
    """The import summary as the copy leaves it: a fetched import without `fetched_by` gets the
    hosted user's id (a local fetch has none; hosted, such an import is nobody's and its account
    could not be fetched again)."""
    if user_id is not None and _is_unowned_fetch(name, summary, institution):
        return {**(summary or {}), FETCHED_BY: user_id}
    return summary


def _institutions(conn: Connection) -> dict[int, Institution]:
    return {int(i): inst for i, inst in conn.execute(select(Account.id, Account.institution))}


def hosted_user_id(conn: Connection, email: str) -> int:
    row = conn.scalar(
        select(User.id).where(User.email == email.strip().lower(), User.is_local.is_(False))
    )
    if row is None:
        raise CopyDbError(
            "no user with the --fetched-by email exists in the target: sign in to the hosted "
            "app with that account first"
        )
    return int(row)


def stamp_fetched(conn: Connection, table: Table, user_id: int | None) -> tuple[int, int]:
    """(stamped, unowned): with a user, give every copied fetched import without `fetched_by`
    that id; without, only count them."""
    done = left = 0
    institutions = _institutions(conn)
    rows = conn.execute(
        select(table.c.id, table.c.file_name, table.c.account_id, table.c.summary_json)
    ).all()
    for imp_id, name, account_id, summary in rows:
        institution = institutions.get(account_id)
        if not _is_unowned_fetch(name, summary, institution):
            continue
        if user_id is None:
            left += 1
            continue
        conn.execute(
            update(table)
            .where(table.c.id == imp_id)
            .values(summary_json=_stamped(name, summary, institution, user_id))
        )
        done += 1
    return done, left


def _reset_sequences(conn: Connection, tables: list[Table]) -> None:
    """Every id sequence continues after the largest copied id (a new row gets a fresh id)."""
    quote = conn.dialect.identifier_preparer.quote
    for table in tables:
        pk = list(table.primary_key.columns)
        if len(pk) != 1 or not isinstance(pk[0].type, Integer):
            continue
        sequence = conn.scalar(
            text("SELECT pg_get_serial_sequence(:t, :c)"),
            {"t": quote(table.name), "c": pk[0].name},
        )
        if sequence is None:  # the key is not generated (a foreign key, say)
            continue
        column = quote(pk[0].name)
        conn.execute(
            text(
                "SELECT setval(CAST(:s AS regclass), "
                f"COALESCE((SELECT MAX({column}) FROM {quote(table.name)}), 0) + 1, false)"
            ),
            {"s": sequence},
        )


def _rows_by_key(conn: Connection, table: Table) -> dict[tuple[Any, ...], tuple[Any, ...]]:
    keys = [c.name for c in table.primary_key.columns]
    out: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    for row in conn.execution_options(stream_results=True).execute(select(table)):
        mapping = row._mapping
        out[tuple(mapping[k] for k in keys)] = tuple(row)
    return out


def verify(
    source: Connection,
    target: Connection,
    tables: list[Table],
    kept: dict[str, int],
    fetched_by: int | None = None,
) -> dict[str, int]:
    """Row counts per table and then every row's every column (Decimal money compared exactly,
    since the values are read back through the same types), on both sides. Raises with table
    names and counts only. A kept table's target also holds its kept rows. Returns the source's
    row counts."""
    counts: dict[str, int] = {}
    bad: list[str] = []
    for table in tables:
        if not table.primary_key.columns:
            raise CopyDbError(f"{table.name} has no primary key to compare rows by")
        n_source = source.scalar(select(func.count()).select_from(table)) or 0
        n_target = target.scalar(select(func.count()).select_from(table)) or 0
        if n_source + kept.get(table.name, 0) != n_target:
            bad.append(f"{table.name}: {n_source} rows in the source, {n_target} copied")
            continue
        counts[table.name] = n_source
        want = _rows_by_key(source, table)
        if table.name == Import.__tablename__ and fetched_by is not None:
            names = [c.name for c in table.columns]
            at, name_at, acct_at = (
                names.index(n) for n in ("summary_json", "file_name", "account_id")
            )
            institutions = _institutions(source)
            want = {
                k: (
                    *row[:at],
                    _stamped(row[name_at], row[at], institutions.get(row[acct_at]), fetched_by),
                    *row[at + 1 :],
                )
                for k, row in want.items()
            }
        have = _rows_by_key(target, table)
        differ = sum(1 for key, row in want.items() if have.get(key) != row)
        if differ:
            bad.append(f"{table.name}: {differ} rows differ")
    if bad:
        raise CopyDbError(
            "the copy does not match the source (nothing was written): " + "; ".join(bad)
        )
    return counts


def copy_raw(source: RawStore, target: RawStore) -> RawReport:
    """Every file of `source` into `target` under its hash key, checked after copying."""
    report = RawReport()
    try:
        names = source.list()
    except Exception as e:
        raise CopyDbError(f"raw store: listing failed ({type(e).__name__})") from None
    for name in names:
        digest = name.partition(".")[0]
        try:
            data = source.get(name)
        except (OSError, ValueError):  # gone, or unreadable (the store words it as OSError)
            report.missing += 1
            continue
        if sha256_hex(data) != digest:  # not the content-addressed name tik gave it
            report.bad_name += 1
            continue
        report.names.append(name)
        try:
            key = (
                target.put(data, name[len(digest) :])
                if not _present(target, name, digest)
                else None
            )
            if key is None:
                report.skipped += 1
            elif key == name.lower() and sha256_hex(target.get(key)) == digest:
                report.copied += 1
            else:
                report.bad_copy += 1
        except CopyDbError:
            raise
        except Exception as e:
            raise CopyDbError(f"raw store: writing failed ({type(e).__name__})") from None
    return report


def _present(target: RawStore, name: str, digest: str) -> bool:
    key = name.lower()
    if not target.has(key):
        return False
    if sha256_hex(target.get(key)) != digest:
        raise CopyDbError("a file in the raw store differs from the source file of its name")
    return True


def restore_raw(source: RawStore, target: RawStore, names: Collection[str]) -> tuple[int, int]:
    """Put back the raw files that went from the target since `copy_raw` found or wrote them: how
    many were, and how many couldn't be looked for or put back. Never raises, as the copy stands.

    Only once the copied rows are committed. A demo build that lost its lock can be deleting its
    files during the copy, and the source's own demo can have the same ones. A file it deleted
    before the commit, when no row it could see named it, is put back here; one it deletes later it
    puts back itself, as it looks for such a row after each delete (`demo/delete.py`)."""
    restored = lost = 0
    for name in names:
        digest = name.partition(".")[0]
        try:
            if target.has(name.lower()):
                continue
            data = source.get(name)
            if sha256_hex(data) != digest:  # changed since it was copied
                lost += 1
                continue
            target.put(data, name[len(digest) :])
            restored += 1
        except Exception:
            lost += 1
    return restored, lost


def refuse_used(conn: Connection, tables: list[Table], demos: Collection[int] = ()) -> None:
    if used := non_empty_tables(conn, tables, demos):
        raise CopyDbError(
            "the target database already holds data (" + ", ".join(used) + "); "
            "the copy needs a fresh one"
        )


def _demo_left(engine: Engine) -> str:
    """What a deletion that failed did to the demo. It is hidden before anything is deleted, so
    only a failure before that (the connection lost, say) leaves it as it was."""
    try:
        with engine.connect() as conn:
            shown = conn.scalar(select(Portfolio.id).where(Portfolio.is_demo.is_(True)).limit(1))
    except Exception:  # the database doesn't answer
        state = "may be hidden now"
    else:
        if shown is not None:
            return "The demo is still there: run the copy again"
        state = "is hidden now"
    return (
        f"The demo {state}: running the copy again finishes the deletion, or `tik demo build` "
        "makes a new demo"
    )


def _delete_demo(engine: Engine, settings: Settings) -> int:
    try:
        return delete_demo(sessionmaker(engine, expire_on_commit=False), settings)
    except DemoBusyError:
        raise CopyDbError(DEMO_BUSY) from None
    except Exception as e:  # what is left of it is hidden: a retry deletes it
        raise CopyDbError(
            f"the target's demo portfolio couldn't be deleted ({type(e).__name__}); "
            f"nothing was copied. {_demo_left(engine)}"
        ) from None


def copy_database(
    source_db: Path,
    source_raw: RawStore,
    settings: Settings,
    *,
    migrate_target: Callable[[Settings], object] = migrate,
    fetched_by: str | None = None,
) -> CopyReport:
    if not source_db.is_file():
        raise CopyDbError("the source database file does not exist")
    if make_url(settings.db_url).get_backend_name() != "postgresql":
        raise CopyDbError("the target (TIK_DB_URL) is not a Postgres database")
    if not settings.raw_bucket:
        raise CopyDbError("TIK_RAW_BUCKET must name the bucket the raw files are copied to")

    source_engine = make_engine(sqlite_url(source_db), read_only=True)
    target_engine = make_engine(
        settings.db_url, read_only=settings.db_read_only, hide_parameters=True
    )
    try:
        check_source(source_engine, settings)
        tables = _tables()
        with source_engine.connect() as src:
            scan_source(src, tables)
        migrate_target(settings)
        # Before the demo is deleted: a copy refused for what the target holds leaves it as it was.
        with source_engine.connect() as src, target_engine.connect() as conn:
            demos = access.demo_ids(Session(conn))
            refuse_used(conn, tables, demos)
            if fetched_by:
                hosted_user_id(conn, fetched_by)
            check_collisions(src, conn, tables, demos)
        # Before the raw files: the source's own demo can have the same ones.
        deleted = _delete_demo(target_engine, settings) if demos else 0
        try:
            report = _copy(source_engine, target_engine, source_raw, settings, tables, fetched_by)
        except CopyDbError as e:
            if not deleted:
                raise
            raise CopyDbError(
                f"{e}. The target's demo portfolio was deleted before that: `tik demo build` "
                "makes a new one"
            ) from None
        report.demos = deleted
        return report
    finally:
        source_engine.dispose()
        target_engine.dispose()


def _copy(
    source_engine: Engine,
    target_engine: Engine,
    source_raw: RawStore,
    settings: Settings,
    tables: list[Table],
    fetched_by: str | None,
) -> CopyReport:
    """The raw files, then every table in one transaction, into a target without a portfolio."""
    target_raw = raw_store(settings)
    report = CopyReport(raw=copy_raw(source_raw, target_raw))
    if report.raw.failed:
        raise CopyDbError(
            f"raw files failed ({report.raw.describe()}); the database was not copied"
        )
    step = "the copy"
    try:
        with source_engine.connect() as src, target_engine.begin() as dst:
            # Again, now that nothing can start a demo: the raw files took a while.
            keep_builds_out(dst)
            demos = access.demo_ids(Session(dst))
            refuse_used(dst, tables, demos)
            if demos:
                raise CopyDbError(
                    "a demo portfolio was built in the target meanwhile: run the copy again"
                )
            # What `tik migrate` made: the source has the same rows (checked above for the
            # seed; the local user is the same fixed row), with the ids its own tables refer
            # to.
            # The replaced rows go first: a portfolio-less error or feedback row may name the
            # target's local user.
            owner = hosted_user_id(dst, fetched_by) if fetched_by else None
            report.removed, error_files = clear_replaced(dst, tables)
            dst.execute(delete(ActionMapping).where(ActionMapping.is_seed.is_(True)))
            dst.execute(delete(User).where(User.is_local.is_(True)))
            kept = kept_counts(dst, tables)
            check_collisions(src, dst, tables)
            for table in tables:
                step = table.name
                _copy_table(src, dst, table)
            step = "the fetched imports"
            imports = next(t for t in tables if t.name == Import.__tablename__)
            report.stamped, report.unowned = stamp_fetched(dst, imports, owner)
            step = "the id sequences"
            _reset_sequences(dst, tables)
            step = "the final check"
            report.counts = verify(src, dst, tables, kept, owner)
    except CopyDbError:
        raise
    except DemoBusyError:
        raise CopyDbError(DEMO_BUSY) from None
    except Exception as e:  # a driver's message can hold a row's values: the class only
        raise CopyDbError(
            f"database error in {step} ({type(e).__name__}); nothing was written"
        ) from None
    report.raw_restored, report.raw_lost = restore_raw(source_raw, target_raw, report.raw.names)
    report.error_files, report.error_files_left = drop_error_files(
        target_engine, settings, error_files, report.raw.shas
    )
    return report


def local_source(source: Path, raw_dir: Path) -> tuple[Path, RawStore]:
    return source, LocalRawStore(raw_dir)


def bucket_source(settings: Settings, prefix: str, scratch: Path) -> tuple[Path, RawStore]:
    """Download `<prefix>tik.db` to `scratch`; the raw files are read in place."""
    if not settings.raw_bucket:
        raise CopyDbError("TIK_RAW_BUCKET must name the bucket that holds the upload")
    prefix = prefix if prefix.endswith("/") else prefix + "/"
    try:
        data = open_bucket(settings.raw_bucket, prefix).read(SOURCE_DB_NAME)
    except FileNotFoundError:
        raise CopyDbError(f"{prefix}{SOURCE_DB_NAME} is not in the bucket") from None
    except StorageError as e:
        raise CopyDbError(f"the bucket can't be read ({e.reason})") from None
    except Exception as e:
        raise CopyDbError(f"the bucket can't be read ({type(e).__name__})") from None
    path = scratch / SOURCE_DB_NAME
    path.write_bytes(data)
    return path, BucketRawStore(settings.raw_bucket, prefix + SOURCE_RAW_DIR)


def run_copy(
    settings: Settings,
    *,
    source: Path | None,
    raw_dir: Path | None,
    from_bucket_prefix: str | None,
    fetched_by: str | None = None,
) -> CopyReport:
    if from_bucket_prefix is not None:
        with tempfile.TemporaryDirectory(prefix="tik-copy-db-") as scratch:
            db, raw = bucket_source(settings, from_bucket_prefix, Path(scratch))
            return copy_database(db, raw, settings, fetched_by=fetched_by)
    if source is None or raw_dir is None:
        raise CopyDbError("give --source and --raw-dir, or --from-bucket-prefix")
    db, raw = local_source(source, raw_dir)
    return copy_database(db, raw, settings, fetched_by=fetched_by)
