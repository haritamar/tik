"""`tik copy-db` (old#297): a local SQLite database and raw folder copied into an empty Postgres
database and the bucket. Invented data only; the output must hold counts, never values."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, Table, delete, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from tests.demo.shared import SharedDemo
from tests.demo.test_build import bank_only
from tests.fake_storage import FakeBucket, FakeObjects
from tests.synthetic import make_synthetic as ms
from tik import copy_db
from tik.cli import main
from tik.config import GOOGLE_ISSUER, Settings, get_settings, sqlite_url
from tik.copy_db import CopyDbError, run_copy
from tik.db.base import Base
from tik.db.enums import (
    AccountKind,
    CashModel,
    ErrorKind,
    FeedbackStatus,
    FetchStatus,
    FxSource,
    Institution,
    JobKind,
    JobStatus,
    Occupancy,
    PriceSource,
    PriceUnit,
    PropertyValueKind,
    SecurityKind,
)
from tik.db.migrate import migrate
from tik.db.models import (
    Account,
    ActionMapping,
    AllowedPerson,
    ConnectorClient,
    Cpi,
    ErrorLog,
    FundMetadata,
    FxRate,
    Import,
    Job,
    LoanNotice,
    LoanYear,
    MarketdataFetch,
    Portfolio,
    Price,
    PriceFile,
    Property,
    PropertyValue,
    Security,
    Transaction,
    User,
    UserSecret,
)
from tik.db.models import (
    Connection as ConnectionRow,
)
from tik.db.session import make_engine, open_database
from tik.db.types import Money
from tik.demo import build
from tik.demo.build import build_demo
from tik.demo.delete import _rows_of, delete_portfolio, note_raw_file, rows_of_others
from tik.importers.base import ReportFile
from tik.ingest.raw_store import (
    UNREADABLE_PREFIX,
    BucketRawStore,
    LocalRawStore,
    raw_store,
    sha256_hex,
)
from tik.ingest.staging import ImportService
from tik.objects import StorageError

NAME = "Zebra Family Trust"  # an invented portfolio name that must never be printed
PRICE = D("123456.123456789012")  # 12 decimal places: money stays exact
FX = D("3.5")
MANUAL_ACTION = "invented manual action"

postgres = pytest.mark.postgres_only


@dataclass
class Source:
    db: Path
    raw: Path
    settings: Settings


@pytest.fixture
def source(tmp_path: Path) -> Source:
    """A local database at head with an import, a price and an answer, and its raw folder."""
    data = tmp_path / "local"
    settings = Settings(
        data_dir=data,
        db_url=sqlite_url(data / "tik.db"),
        raw_store=data / "raw",
        auto_refresh=False,
    )
    migrate(settings)
    db = open_database(settings)
    with db.sessions.begin() as session:
        portfolio = Portfolio(name=NAME)
        session.add(portfolio)
        session.flush()
        svc = ImportService(session, settings, portfolio.id, today=date(2026, 11, 1))
        imp = svc.stage(ReportFile("e.xlsx", ms.excellence_transactions_xlsx(ms.EXC_TXS[:3])))
        svc.create_account(imp.id, "Excellence")
        svc.commit(imp.id)
        security = Security(
            name="Invented Fund",
            price_unit=PriceUnit.MAJOR,
            kind=SecurityKind.ETF,
            symbol="INV",
        )
        session.add(security)
        session.flush()
        session.add(
            Price(
                security_id=security.id,
                date=date(2026, 10, 30),
                source=PriceSource.MANUAL,
                close=PRICE,
                currency="USD",
                unit=PriceUnit.MAJOR,
            )
        )
        session.add(
            FxRate(currency="USD", date=date(2026, 10, 30), source=FxSource.BOI, rate_to_ils=FX)
        )
        session.add(Portfolio(name="Second invented portfolio"))
        home = Account(
            portfolio_id=portfolio.id, institution=Institution.MANUAL, display_name="Home",
            account_kind=AccountKind.PROPERTY, cash_model=CashModel.INSIDE, base_currency="ILS",
        )  # fmt: skip
        session.add(home)
        session.flush()
        session.add(Property(account_id=home.id, country="IL", occupancy=Occupancy.LIVED_IN))
        session.flush()
        session.add(
            PropertyValue(
                account_id=home.id,
                date=date(2020, 5, 1),
                month_only=True,
                amount=PRICE,
                kind=PropertyValueKind.PURCHASE,
            )
        )
        session.add(
            LoanNotice(
                account_id=home.id,
                import_id=session.scalars(select(Import.id)).first(),
                bank_account="123456",
                month=date(2025, 5, 1),
                interest=PRICE,
                fees=PRICE,
            )
        )
        session.add(
            LoanYear(
                account_id=home.id,
                import_id=session.scalars(select(Import.id)).first(),
                number="1",
                year=2025,
                **dict.fromkeys(
                    (c.name for c in LoanYear.__table__.columns if isinstance(c.type, Money)), PRICE
                ),
            )
        )
    db.close()
    assert any(settings.raw_store.iterdir())
    return Source(data / "tik.db", settings.raw_store, settings)


def target_counts() -> dict[str, int]:
    out: dict[str, int] = {}
    db = open_database(get_settings())
    with db.engine.connect() as conn:
        for table in copy_db._tables():
            out[table.name] = conn.scalar(select(func.count()).select_from(table)) or 0
    db.close()
    return out


def source_counts(src: Source) -> dict[str, int]:
    db = open_database(src.settings)
    with db.engine.connect() as conn:
        out = {
            t.name: conn.scalar(select(func.count()).select_from(t)) or 0 for t in copy_db._tables()
        }
    db.close()
    return out


def copy_args(src: Source) -> list[str]:
    return ["copy-db", "--source", str(src.db), "--raw-dir", str(src.raw)]


@pytest.fixture
def raw_bucket(bucket: FakeBucket) -> FakeBucket:
    return bucket


@postgres
def test_copies_every_table_exactly(
    source: Source, raw_bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(copy_args(source)) == 0
    out = capsys.readouterr().out

    # Counts equal on every table, and the data is really there.
    expected = source_counts(source)
    assert target_counts() == expected
    assert expected["transactions"] > 0 and expected["portfolios"] == 2
    assert expected["import_securities"] > 0
    assert expected["users"] == 1 and expected["action_mappings"] > 0

    # Counts only: no name, amount, rate or date from the data.
    assert "transactions: " in out and "database copied" in out
    for secret in (NAME, "Invented", "123456", "789012", "2026-10-30", "Excellence"):
        assert secret not in out

    # Money exact, to 12 places, and the built-in local user is the migrated one.
    db = open_database(get_settings())
    with db.sessions() as session:
        assert session.scalar(select(Price.close)) == PRICE
        assert session.scalar(select(PropertyValue.amount)) == PRICE
        assert session.scalar(select(LoanYear.owed_principal)) == PRICE
        assert session.scalar(select(LoanNotice.interest)) == PRICE
        assert session.scalar(select(FxRate.rate_to_ils)) == FX
        assert session.scalar(select(User.is_local)) is True
        imported = session.scalars(select(Transaction.amount_ccy)).all()
    db.close()
    src_db = open_database(source.settings)
    with src_db.sessions() as session:
        assert sorted(session.scalars(select(Transaction.amount_ccy)).all()) == sorted(imported)
    src_db.close()

    # The raw files are in the bucket's raw store, by their hash.
    names = sorted(p.name for p in source.raw.iterdir())
    assert raw_bucket.names("raw/") == [f"raw/{n}" for n in names]
    assert f"raw files: {len(names)} copied, 0 already there" in out


@postgres
def test_the_connection_that_sent_rows_is_left_out(source: Source, raw_bucket: FakeBucket) -> None:
    """Connections aren't copied, so the copied batch names none."""
    db = open_database(source.settings)
    with db.sessions.begin() as session:
        client = ConnectorClient(
            address="https://assistant.example/client.json", name="Helper", redirect_uris=[],
            fresh_until=datetime.now(UTC),
        )  # fmt: skip
        session.add(client)
        session.flush()
        sent = ConnectionRow(
            user_id=session.scalars(select(User.id)).one(), client_id=client.id,
            portfolio_id=session.scalars(select(Portfolio.id).order_by(Portfolio.id)).first(),
            host="assistant.example", allowed="read prepare", session_version=1,
            agreed_at=datetime.now(UTC),
        )  # fmt: skip
        session.add(sent)
        session.flush()
        session.scalars(select(Import)).one().connection_id = sent.id
    db.close()
    assert main(copy_args(source)) == 0
    db = open_database(get_settings())
    with db.sessions() as session:
        assert session.scalars(select(Import.connection_id)).all() == [None]
    db.close()


@postgres
def test_sequences_continue_after_the_copied_ids(source: Source, raw_bucket: FakeBucket) -> None:
    assert main(copy_args(source)) == 0
    db = open_database(get_settings())
    with db.sessions.begin() as session:
        top = session.scalar(select(func.max(Portfolio.id)))
        fresh = Portfolio(name="After the copy")
        session.add(fresh)
        session.flush()
        assert top is not None and fresh.id == top + 1
        imp_top = session.scalar(select(func.max(Import.id)))
        assert imp_top is not None
        session.add(
            ActionMapping(  # a table that also had seed rows
                portfolio_id=fresh.id,
                institution=session.scalar(select(ActionMapping.institution)),
                raw_action=MANUAL_ACTION,
                normalized_type=session.scalar(select(ActionMapping.normalized_type)),
            )
        )
    db.close()


@postgres
def test_refuses_a_target_with_data(source: Source, raw_bucket: FakeBucket) -> None:
    settings = get_settings()
    migrate(settings)
    db = open_database(settings)
    with db.sessions.begin() as session:
        session.add(Portfolio(name="Already here"))
    db.close()
    with pytest.raises(CopyDbError, match=r"already holds data \(portfolios\)"):
        run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert raw_bucket.names() == []  # nothing was copied either


@postgres
def test_second_copy_is_refused(source: Source, raw_bucket: FakeBucket) -> None:
    assert main(copy_args(source)) == 0
    assert main(copy_args(source)) == 1


KEPT = ("users", "user_secrets", "allowed_people", "push_devices", "notifications")


def hosted_user(
    settings: Settings, email: str = "owner@example.invalid", secret: bool = True
) -> int:
    migrate(settings)
    db = open_database(settings)
    with db.sessions.begin() as session:
        user = User(
            email=email, name="Invented Owner", oidc_issuer=GOOGLE_ISSUER, oidc_sub="sub-invented"
        )
        session.add(user)
        session.flush()
        if secret:
            now = datetime(2026, 12, 1, tzinfo=UTC)
            session.add(
                UserSecret(
                    user_id=user.id, kind="kraken", ciphertext="invented", created_at=now,
                    updated_at=now,
                )
            )  # fmt: skip
            session.add(AllowedPerson(email="family@example.invalid", created_at=now))
        uid = user.id
    db.close()
    return uid


@postgres
def test_a_signed_in_user_and_their_key_are_kept(
    source: Source, raw_bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = hosted_user(get_settings())
    assert main(copy_args(source)) == 0
    capsys.readouterr()
    counts = target_counts()
    expected = source_counts(source)
    assert counts["users"] == expected["users"] + 1
    assert counts["user_secrets"] == 1 and counts["allowed_people"] == 1
    assert {k: v for k, v in counts.items() if k not in KEPT} == {
        k: v for k, v in expected.items() if k not in KEPT
    }
    db = open_database(get_settings())
    with db.sessions() as session:
        owner = session.scalar(select(User).where(User.oidc_sub == "sub-invented"))
        assert owner is not None and owner.id == uid and owner.email == "owner@example.invalid"
        assert session.scalar(select(User.is_local).where(User.is_local.is_(True))) is True
        assert session.scalar(select(UserSecret.ciphertext)) == "invented"
        fresh = User(email="next@example.invalid", name="Next")
        session.add(fresh)
        session.flush()
        assert fresh.id > max(uid, 1)
    db.close()


@postgres
def test_a_user_colliding_with_a_hosted_one_is_refused(
    source: Source, raw_bucket: FakeBucket
) -> None:
    src_db = open_database(source.settings)
    with src_db.sessions.begin() as session:
        session.add(User(email="owner@example.invalid", name="Same email"))
    src_db.close()
    hosted_user(get_settings(), secret=False)
    with pytest.raises(CopyDbError, match=r"collide with users already in the target \(users: 1"):
        run_copy(get_settings(), source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    counts = target_counts()
    assert counts["portfolios"] == 0 and counts["users"] == 2  # the local user and the hosted one


@postgres
def test_refuses_a_source_behind_head(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    con = sqlite3.connect(source.db)
    con.execute("UPDATE alembic_version SET version_num = '000000000000'")
    con.commit()
    con.close()
    with pytest.raises(CopyDbError, match="run `tik migrate`"):
        run_copy(get_settings(), source=source.db, raw_dir=source.raw, from_bucket_prefix=None)


def test_refuses_a_source_with_other_seed_mappings(source: Source) -> None:
    con = sqlite3.connect(source.db)
    con.execute("DELETE FROM action_mappings WHERE id = (SELECT MIN(id) FROM action_mappings)")
    con.commit()
    con.close()
    with pytest.raises(CopyDbError, match="seed mappings differ"):
        engine = make_engine(sqlite_url(source.db), read_only=True)
        try:
            copy_db.check_source(engine, source.settings)
        finally:
            engine.dispose()


def test_refuses_a_sqlite_target(source: Source, raw_bucket: FakeBucket) -> None:
    with pytest.raises(CopyDbError, match="not a Postgres"):
        run_copy(source.settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)


def test_refuses_without_a_bucket_or_a_source(source: Source) -> None:
    settings = get_settings()
    with pytest.raises(CopyDbError, match="does not exist"):
        run_copy(settings, source=source.db.with_name("none.db"), raw_dir=source.raw,
                 from_bucket_prefix=None)  # fmt: skip
    with pytest.raises(CopyDbError, match="give --source"):
        run_copy(settings, source=None, raw_dir=None, from_bucket_prefix=None)
    assert main(["copy-db"]) == 1


def break_a_table(table_name: str, damage: Callable[[Connection, Table], None]) -> Any:
    real = copy_db._copy_table

    def copy(src: Connection, dst: Connection, table: Table) -> int:
        n = real(src, dst, table)
        if table.name == table_name:
            damage(dst, table)
        return n

    return copy


@postgres
@pytest.mark.parametrize(
    ("table_name", "damage", "message"),
    [
        (
            "prices",
            lambda c, t: c.execute(update(t).values(close=D("123456.123456789013"))),
            r"prices: 1 rows differ",
        ),
        (
            "transactions",
            lambda c, t: c.execute(
                delete(t).where(t.c.id == select(func.min(t.c.id)).scalar_subquery())
            ),
            r"transactions: \d+ rows in the source, \d+ copied",
        ),
    ],
)
def test_a_mismatch_fails_and_rolls_everything_back(
    source: Source,
    raw_bucket: FakeBucket,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    table_name: str,
    damage: Callable[[Connection, Table], None],
    message: str,
) -> None:
    real = copy_db._copy_table
    monkeypatch.setattr(copy_db, "_copy_table", break_a_table(table_name, damage))
    assert main(copy_args(source)) == 1
    out = capsys.readouterr().out
    assert "nothing was written" in out
    assert "123456" not in out and NAME not in out
    import re

    assert re.search(message, out)
    # Rolled back: only what `tik migrate` made is there.
    counts = target_counts()
    assert {k: v for k, v in counts.items() if v} == {
        "users": 1,
        "action_mappings": counts["action_mappings"],
    }
    # ... and the local user and the seed rows are the migrated ones, so a retry works.
    monkeypatch.setattr(copy_db, "_copy_table", real)
    assert main(copy_args(source)) == 0


@postgres
def test_an_existing_raw_file_is_skipped(source: Source, raw_bucket: FakeBucket) -> None:
    first = sorted(source.raw.iterdir())[0]
    raw_bucket.put(f"raw/{first.name}", first.read_bytes())
    settings = get_settings()
    report = run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert report.raw.skipped == 1
    assert report.raw.copied == len(list(source.raw.iterdir())) - 1
    assert raw_bucket.refused == 0


@postgres
def test_a_raw_file_that_is_not_its_hash_stops_the_copy(
    source: Source, raw_bucket: FakeBucket
) -> None:
    (source.raw / ("0" * 64 + ".xlsx")).write_bytes(b"not its hash")
    with pytest.raises(CopyDbError, match="1 named other than their hash"):
        run_copy(get_settings(), source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert {k: v for k, v in target_counts().items() if v}.keys() == {"users", "action_mappings"}


@postgres
def test_a_differing_file_already_in_the_bucket_is_an_error(
    source: Source, raw_bucket: FakeBucket
) -> None:
    first = sorted(source.raw.iterdir())[0]
    raw_bucket.put(f"raw/{first.name}", b"something else")
    with pytest.raises(CopyDbError, match="differs from the source file"):
        run_copy(get_settings(), source=source.db, raw_dir=source.raw, from_bucket_prefix=None)


@postgres
def test_the_job_reads_the_upload_from_the_bucket(
    source: Source, raw_bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    raw_bucket.put("copy-db/tik.db", source.db.read_bytes())
    for path in source.raw.iterdir():
        raw_bucket.put(f"copy-db/raw/{path.name}", path.read_bytes())
    assert main(["copy-db", "--from-bucket-prefix", "copy-db"]) == 0
    assert target_counts() == source_counts(source)
    store = LocalRawStore(source.raw)
    for name in store.list():
        assert raw_bucket.objects[f"raw/{name}"].data == store.get(name)
        assert sha256_hex(store.get(name)) == name.partition(".")[0]
    assert NAME not in capsys.readouterr().out


def test_the_bucket_upload_must_exist(raw_bucket: FakeBucket) -> None:
    with pytest.raises(CopyDbError, match=r"copy-db/tik\.db is not in the bucket"):
        run_copy(get_settings(), source=None, raw_dir=None, from_bucket_prefix="copy-db/")


@pytest.mark.parametrize(
    ("failure", "reason"),
    [(StorageError("SECRET", "Forbidden"), "Forbidden"), (RuntimeError("SECRET"), "RuntimeError")],
)
def test_a_bucket_that_cannot_be_read_is_named_by_its_error_only(
    raw_bucket: FakeBucket, failure: Exception, reason: str
) -> None:
    raw_bucket.fail_reads = failure
    with pytest.raises(CopyDbError) as e:
        run_copy(get_settings(), source=None, raw_dir=None, from_bucket_prefix="copy-db")
    assert str(e.value) == f"the bucket can't be read ({reason})"


def test_every_table_has_a_primary_key_to_compare_rows_by() -> None:
    tables = copy_db._tables()
    assert {t.name for t in tables} >= {"users", "transactions", "prices", "imports"}
    assert all(t.primary_key.columns for t in tables)


def refresh_leftovers(settings: Settings, status: JobStatus) -> None:
    """What the daily refresh and trying the app out leave in a hosted database."""
    migrate(settings)
    now = datetime(2026, 12, 6, 7, 0, tzinfo=UTC)
    db = open_database(settings)
    with db.sessions.begin() as session:
        session.add(Job(kind=JobKind.MARKETDATA_REFRESH, status=status, created_at=now))
        # The same keys as the source's rows: they must be replaced, not collide.
        session.add(
            FxRate(currency="USD", date=date(2026, 10, 30), source=FxSource.BOI, rate_to_ils=D(4))
        )
        session.add(Cpi(period="2026-10", value=D("101.5"), base_period="2024-01"))
        session.add(
            MarketdataFetch(
                source="boi", key="USD", rows_received=1, status=FetchStatus.OK, fetched_at=now
            )
        )
        session.add(
            ErrorLog(
                first_seen_at=now,
                last_seen_at=now,
                fingerprint="f" * 64,
                kind=ErrorKind.IMPORT_READ,
            )
        )
    db.close()


@postgres
def test_refresh_and_testing_leftovers_are_replaced(
    source: Source, raw_bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    refresh_leftovers(get_settings(), JobStatus.SUCCEEDED)
    assert main(copy_args(source)) == 0
    out = capsys.readouterr().out
    for name in ("jobs", "fx_rates", "cpi", "marketdata_fetches", "error_log"):
        assert f"{name}: 1 rows of the target replaced" in out
    assert target_counts() == source_counts(source)
    db = open_database(get_settings())
    with db.sessions() as session:
        assert session.scalar(select(FxRate.rate_to_ils)) == FX  # the source's, not the target's
    db.close()


@postgres
@pytest.mark.parametrize("status", [JobStatus.RUNNING, JobStatus.PENDING])
def test_a_refresh_in_progress_refuses(
    source: Source, raw_bucket: FakeBucket, status: JobStatus
) -> None:
    refresh_leftovers(get_settings(), status)
    with pytest.raises(CopyDbError, match=r"jobs \(pending or running\)"):
        run_copy(get_settings(), source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert target_counts()["jobs"] == 1 and target_counts()["portfolios"] == 0


SETTLED: dict[str, Any] = {
    "status": FeedbackStatus.DONE,
    "pr": 1,
    "closed_at": datetime(2026, 12, 7, tzinfo=UTC),
}


def error_naming(settings: Settings, sha: str, **fields: Any) -> None:
    """An error with no portfolio whose kept file is `sha`."""
    migrate(settings)
    now = datetime(2026, 12, 6, 7, 0, tzinfo=UTC)
    db = open_database(settings)
    with db.sessions.begin() as session:
        session.add(
            ErrorLog(
                first_seen_at=now, last_seen_at=now, fingerprint=sha256_hex(sha.encode()),
                kind=ErrorKind.IMPORT_READ, file_sha256=sha, **fields,
            )
        )  # fmt: skip
    db.close()


def kept_for_an_error(bucket: FakeBucket, data: bytes, *folders: str, **fields: Any) -> str:
    """A file the target kept for an error, in each of the bucket's folders."""
    sha = sha256_hex(data)
    for folder in folders:
        bucket.put(f"{folder}/{sha}.xlsx", data)
    error_naming(get_settings(), sha, **fields)
    return sha


@postgres
def test_the_files_of_replaced_errors_are_deleted(
    source: Source, raw_bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    kept_for_an_error(raw_bucket, b"an unreadable report", "unreadable")
    kept_for_an_error(raw_bucket, b"a demo's file", "raw")
    kept_for_an_error(raw_bucket, b"a demo's file, its error settled", "raw", **SETTLED)
    raw_bucket.put("unreadable/" + "a" * 64 + ".xlsx", b"of no error")
    assert main(copy_args(source)) == 0
    assert "files of the target's replaced errors deleted: 3" in capsys.readouterr().out
    assert raw_bucket.names("raw/") == sorted(f"raw/{p.name}" for p in source.raw.iterdir())
    assert raw_bucket.names("unreadable/") == ["unreadable/" + "a" * 64 + ".xlsx"]


@postgres
def test_an_error_file_the_source_has_stays_in_the_raw_store_only(
    source: Source, raw_bucket: FakeBucket
) -> None:
    """The source read the report that the target couldn't: its raw copy stays, whether or not a
    row names it, and the one kept for the error goes."""
    (source.raw / f"{sha256_hex(b'in no row')}.xlsx").write_bytes(b"in no row")
    files = sorted(source.raw.iterdir())
    assert len(files) == 2
    for path in files:
        kept_for_an_error(raw_bucket, path.read_bytes(), "raw", "unreadable")
    report = run_copy(get_settings(), source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert (report.error_files, report.error_files_left) == (2, 0)
    assert raw_bucket.names() == [f"raw/{p.name}" for p in files]


@postgres
def test_an_error_file_that_only_the_copied_rows_need_stays(
    source: Source, raw_bucket: FakeBucket
) -> None:
    """The source's own raw folder lacks them, and the target's copies are the only ones."""
    (imported,) = source.raw.iterdir()
    kept_for_an_error(raw_bucket, imported.read_bytes(), "raw")
    imported.unlink()
    maya = kept_for_an_error(raw_bucket, b"an invented price file", "raw")
    both = kept_for_an_error(raw_bucket, b"unreadable on both sides", "raw", "unreadable")
    error_naming(source.settings, both)
    db = open_database(source.settings)
    with db.sessions.begin() as session:
        session.add(
            PriceFile(
                sha256=maya,
                portfolio_id=session.scalar(select(func.min(Portfolio.id))),
                security_id=session.scalar(select(func.min(Security.id))),
                committed_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
    db.close()
    before = raw_bucket.names()
    assert len(before) == 4
    report = run_copy(get_settings(), source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert (report.error_files, report.error_files_left) == (0, 0)
    assert raw_bucket.names() == before


@postgres
@pytest.mark.parametrize("failing", ["raw files", "database"])
def test_a_failed_copy_deletes_no_error_file(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    sha = kept_for_an_error(raw_bucket, b"an unreadable report", "raw", "unreadable")
    names = {f"raw/{sha}.xlsx", f"unreadable/{sha}.xlsx"}
    bad = source.raw / ("0" * 64 + ".xlsx")
    with monkeypatch.context() as broken:
        if failing == "raw files":
            bad.write_bytes(b"not its hash")
        else:
            broken.setattr(copy_db, "verify", lambda *_: 1 / 0)
        assert main(copy_args(source)) == 1
    assert names <= set(raw_bucket.names())
    bad.unlink(missing_ok=True)
    assert main(copy_args(source)) == 0  # the error is still there to name them
    assert not names & set(raw_bucket.names())


@postgres
@pytest.mark.parametrize("failing", ["list", "delete"])
def test_an_error_file_that_cannot_be_deleted_is_counted(
    source: Source,
    raw_bucket: FakeBucket,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failing: str,
) -> None:
    kept_for_an_error(raw_bucket, b"an unreadable report", "raw", "unreadable")

    real = getattr(FakeObjects, failing)

    def refused(store: FakeObjects, *args: str) -> Any:
        if store.prefix == UNREADABLE_PREFIX:
            raise OSError("invented")
        return real(store, *args)

    monkeypatch.setattr(FakeObjects, failing, refused)
    assert main(copy_args(source)) == 0
    out = capsys.readouterr().out
    assert "replaced errors deleted: 1" in out  # the raw store's still goes
    assert "that couldn't be deleted: 1." in out
    assert target_counts() == source_counts(source)


@postgres
def test_an_error_file_uploaded_again_meanwhile_is_put_back(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = kept_for_an_error(raw_bucket, b"an unreadable report", "unreadable")
    delete_file = BucketRawStore.delete

    def deleting(store: BucketRawStore, key: str) -> None:
        delete_file(store, key)
        error_naming(get_settings(), sha)

    monkeypatch.setattr(BucketRawStore, "delete", deleting)
    report = run_copy(get_settings(), source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert report.error_files == 0
    assert raw_bucket.names("unreadable/") == [f"unreadable/{sha}.xlsx"]


@postgres
def test_an_error_file_gone_meanwhile_is_not_counted_as_left(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept_for_an_error(raw_bucket, b"an unreadable report", "unreadable")
    read = BucketRawStore.get

    def getting(store: BucketRawStore, key: str) -> bytes:
        if f"/{UNREADABLE_PREFIX}" in store.where(key):
            store.delete(key)
        return read(store, key)

    monkeypatch.setattr(BucketRawStore, "get", getting)
    report = run_copy(get_settings(), source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert (report.error_files, report.error_files_left) == (0, 0)
    assert raw_bucket.names("unreadable/") == []


@postgres
def test_an_error_file_stays_when_the_check_after_its_delete_fails(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = kept_for_an_error(raw_bucket, b"an unreadable report", "unreadable")
    answers = [False]  # the check before the delete; the next one raises
    monkeypatch.setattr(copy_db, "_error_wants", lambda *_: answers.pop())
    report = run_copy(get_settings(), source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert not answers
    assert (report.error_files, report.error_files_left) == (0, 1)
    assert raw_bucket.names("unreadable/") == [f"unreadable/{sha}.xlsx"]


@postgres
def test_a_settled_error_of_the_source_does_not_keep_the_file(
    source: Source, raw_bucket: FakeBucket
) -> None:
    sha = kept_for_an_error(raw_bucket, b"an unreadable report", "unreadable")
    error_naming(source.settings, sha, **SETTLED)
    assert main(copy_args(source)) == 0
    assert raw_bucket.names("unreadable/") == []


@postgres
def test_a_demo_file_that_an_error_kept_goes_with_the_copy(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    demo = with_demo(settings, monkeypatch)
    db = open_database(settings)
    with db.sessions() as session:
        key = session.scalar(select(func.min(Import.raw_path)).where(Import.raw_path != ""))
    db.close()
    assert key is not None and f"raw/{key}" in raw_bucket.names()
    error_naming(settings, key[:64], portfolio_id=demo)
    report = run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert report.error_files == 1  # deleting the demo left it for the error
    assert raw_bucket.names("raw/") == sorted(f"raw/{p.name}" for p in source.raw.iterdir())


@postgres
def test_a_portfolio_scoped_error_log_row_refuses(source: Source, raw_bucket: FakeBucket) -> None:
    settings = get_settings()
    refresh_leftovers(settings, JobStatus.SUCCEEDED)
    db = open_database(settings)
    with db.sessions.begin() as session:
        portfolio = Portfolio(name="Hosted")
        session.add(portfolio)
        session.flush()
        session.execute(update(ErrorLog).values(portfolio_id=portfolio.id))
    db.close()
    with pytest.raises(CopyDbError, match="portfolios, error_log"):
        run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)


@postgres
def test_values_postgres_cannot_take_are_refused_by_count(
    source: Source, raw_bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    con = sqlite3.connect(source.db)
    con.execute("UPDATE portfolios SET name = ? WHERE id = 1", ("LONGSECRET" + "x" * 250,))
    con.execute("UPDATE portfolios SET name = ? WHERE id = 2", ("NULSECRET\x00tail",))
    con.commit()
    con.close()
    assert main(copy_args(source)) == 1
    out = capsys.readouterr().out
    assert "portfolios.name: 1 values longer than 200" in out
    assert "portfolios.name: 1 values with a NUL character" in out
    assert "SECRET" not in out
    assert raw_bucket.names() == [] and target_counts()["portfolios"] == 0


@postgres
def test_a_database_error_names_only_its_class(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    from sqlalchemy.exc import IntegrityError

    def fail(*args: object) -> int:
        raise IntegrityError(
            "INSERT ...", {"name": "ROWSECRET"}, Exception("Key (name)=(ROWSECRET)")
        )

    monkeypatch.setattr(copy_db, "_copy_table", fail)
    assert main(copy_args(source)) == 1
    out = capsys.readouterr().out
    assert "IntegrityError" in out and "ROWSECRET" not in out
    assert target_counts()["portfolios"] == 0


@postgres
def test_an_unreadable_raw_file_is_counted(source: Source, raw_bucket: FakeBucket) -> None:
    class Gone(LocalRawStore):
        def get(self, key: str) -> bytes:
            raise FileNotFoundError(key)

    with pytest.raises(CopyDbError, match=r"0 named other than their hash, 0 failed.*unreadable"):
        copy_db.copy_database(source.db, Gone(source.raw), get_settings())


def mark_fetched(source: Source) -> None:
    """The source's one import was fetched through a broker's API (as `tik fetch` does)."""
    con = sqlite3.connect(source.db)
    con.execute("UPDATE accounts SET institution = 'kraken'")
    con.execute("UPDATE imports SET summary_json = ?", ('{"fetched": "kraken", "rows": 3}',))
    con.commit()
    con.close()


def target_summaries() -> list[Any]:
    db = open_database(get_settings())
    with db.sessions() as session:
        found = list(session.scalars(select(Import.summary_json)))
    db.close()
    return found


@postgres
def test_fetched_imports_get_the_hosted_user(
    source: Source, raw_bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    mark_fetched(source)
    uid = hosted_user(get_settings())
    assert main([*copy_args(source), "--fetched-by", " Owner@Example.invalid "]) == 0
    assert "fetched imports given the hosted user: 1" in capsys.readouterr().out
    assert target_summaries() == [{"fetched": "kraken", "rows": 3, "fetched_by": uid}]


@postgres
def test_without_the_flag_nothing_is_stamped(
    source: Source, raw_bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    mark_fetched(source)
    assert main(copy_args(source)) == 0
    assert "left without an owner (no --fetched-by): 1" in capsys.readouterr().out
    assert target_summaries() == [{"fetched": "kraken", "rows": 3}]


@postgres
def test_an_unknown_fetched_by_user_refuses(
    source: Source, raw_bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    mark_fetched(source)
    assert main([*copy_args(source), "--fetched-by", "nobody@example.invalid"]) == 1
    out = capsys.readouterr().out
    assert "sign in to the hosted app" in out and "nobody@example.invalid" not in out
    assert target_counts()["portfolios"] == 0


def mark_fetched_by_name(source: Source, summary: str | None) -> None:
    """Fetched before the flag existed: only the file name says so (`ingest.fetch.was_fetched`)."""
    con = sqlite3.connect(source.db)
    con.execute("UPDATE accounts SET institution = 'ibkr'")
    con.execute(
        "UPDATE imports SET file_name = 'ibkr-flex-20250601-20250630.xml', summary_json = ?",
        (summary,),
    )
    con.commit()
    con.close()


@postgres
@pytest.mark.parametrize("summary", [None, "{}"])
def test_a_fetched_import_without_the_flag_is_stamped(
    source: Source, raw_bucket: FakeBucket, summary: str | None
) -> None:
    mark_fetched_by_name(source, summary)
    uid = hosted_user(get_settings())
    assert main([*copy_args(source), "--fetched-by", "owner@example.invalid"]) == 0
    assert target_summaries() == [{"fetched_by": uid}]


@postgres
@pytest.mark.parametrize("summary", [None, "{}"])
def test_a_fetched_import_without_the_flag_is_counted_unowned(
    source: Source, raw_bucket: FakeBucket, capsys: pytest.CaptureFixture[str], summary: str | None
) -> None:
    mark_fetched_by_name(source, summary)
    assert main(copy_args(source)) == 0
    assert "left without an owner (no --fetched-by): 1" in capsys.readouterr().out


# --- a target that holds the demo (#127) ----------------------------------------------------------

DEMO_DAY = date(2026, 11, 18)


def with_demo(settings: Settings, monkeypatch: pytest.MonkeyPatch, day: date = DEMO_DAY) -> int:
    """Build a small demo (the bank's files and the fund's prices); returns its portfolio."""
    monkeypatch.setattr(build, "generate", bank_only)
    return demo_in(settings, day)


def demo_in(settings: Settings, day: date = DEMO_DAY) -> int:
    migrate(settings)
    db = open_database(settings)
    built = build_demo(db.sessions, settings, day)
    db.close()
    return built.portfolio_id


def target_portfolios() -> list[tuple[str, bool]]:
    db = open_database(get_settings())
    with db.sessions() as session:
        found = [(p.name, p.is_demo) for p in session.scalars(select(Portfolio))]
    db.close()
    return found


@postgres
def test_a_target_with_only_the_demo_is_copied_into(
    source: Source,
    raw_bucket: FakeBucket,
    lay_demo: Callable[[date], SharedDemo],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The whole demo: whatever its files write must go, or be replaced."""
    settings = get_settings()
    laid = lay_demo(date.today())  # the day the connector's tests ask for too
    for file in (p for p in (laid.folder / "raw").rglob("*") if p.is_file()):
        raw_store(settings).put(file.read_bytes(), file.suffix)
    db = open_database(settings)
    with db.sessions.begin() as session:  # what an admin entered about one of its securities
        session.add(FundMetadata(security_id=session.scalars(select(Security.id)).first()))
    db.close()
    assert len(raw_bucket.names("raw/")) > 1
    assert main(copy_args(source)) == 0
    out = capsys.readouterr().out
    assert "the target's demo portfolio was deleted" in out
    assert "securities: " in out and "fund_metadata: 1 rows of the target replaced" in out
    assert target_counts() == source_counts(source)
    assert all(not demo for _, demo in target_portfolios())
    # None of the demo's raw files stays.
    assert raw_bucket.names("raw/") == sorted(f"raw/{p.name}" for p in source.raw.iterdir())


@postgres
def test_the_sources_own_demo_comes_with_the_copy(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both demos are of one day, so their raw files are the same ones, but for the rows that an
    assistant sent, which name an account of their own demo."""
    with monkeypatch.context() as local:
        local.delenv("TIK_RAW_BUCKET")
        with_demo(source.settings, monkeypatch)
    with_demo(get_settings(), monkeypatch)
    names = sorted(f"raw/{p.name}" for p in source.raw.iterdir())
    there = {n for n in raw_bucket.names("raw/") if not n.endswith(".json")}
    assert there < set(names)
    assert main(copy_args(source)) == 0
    assert target_counts() == source_counts(source)
    assert [demo for _, demo in target_portfolios()].count(True) == 1
    assert raw_bucket.names("raw/") == names


@postgres
def test_what_a_build_left_hidden_is_deleted_too(
    source: Source, raw_bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = get_settings()
    migrate(settings)
    db = open_database(settings)
    with db.sessions.begin() as session:
        session.add(Portfolio(name="Demo", hidden_since=datetime(2026, 12, 1, tzinfo=UTC)))
    db.close()
    assert main(copy_args(source)) == 0
    assert "the target's demo portfolio was deleted" in capsys.readouterr().out
    assert target_counts() == source_counts(source)


@postgres
@pytest.mark.parametrize("name", ["Already here", "Demo"])
def test_another_portfolio_beside_the_demo_refuses_and_both_stay(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    settings = get_settings()
    with_demo(settings, monkeypatch)
    db = open_database(settings)
    with db.sessions.begin() as session:  # an ordinary one, whatever its name
        session.add(Portfolio(name=name))
    db.close()
    before, files = target_counts(), raw_bucket.names()
    with pytest.raises(CopyDbError, match=r"already holds data \(portfolios\)"):
        run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert target_counts() == before and raw_bucket.names() == files


@postgres
def test_a_copy_refused_for_a_user_leaves_the_demo(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_db = open_database(source.settings)
    with src_db.sessions.begin() as session:
        session.add(User(email="owner@example.invalid", name="Same email"))
    src_db.close()
    settings = get_settings()
    with_demo(settings, monkeypatch)
    before = target_counts()
    with pytest.raises(CopyDbError, match="no user with the --fetched-by email"):
        run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None,
                 fetched_by="nobody@example.invalid")  # fmt: skip
    assert target_counts() == before
    hosted_user(settings, secret=False)
    with pytest.raises(CopyDbError, match="collide with users"):
        run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert target_counts() == {**before, "users": 2}


@postgres
def test_a_copy_that_fails_after_the_demo_is_gone_says_so_and_can_be_retried(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    with_demo(settings, monkeypatch)
    bad = source.raw / ("0" * 64 + ".xlsx")
    bad.write_bytes(b"not its hash")
    with pytest.raises(CopyDbError, match=r"raw files failed.*demo portfolio was deleted"):
        run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    left = target_counts()
    assert left["portfolios"] == 0 and left["securities"] > 0  # the demo leaves its securities
    bad.unlink()
    assert main(copy_args(source)) == 0
    assert target_counts() == source_counts(source)


@postgres
@pytest.mark.parametrize("failing", ["raw files", "database"])
def test_a_retry_works_when_both_sides_had_a_demo(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """The failed copy left the source's Maya file beside the target demo's stored prices, so the
    retry's `tik migrate` records it with no portfolio."""
    with monkeypatch.context() as local:
        local.delenv("TIK_RAW_BUCKET")
        with_demo(source.settings, monkeypatch)
    settings = get_settings()
    with_demo(settings, monkeypatch)
    bad = source.raw / ("f" * 64 + ".xlsx")
    with monkeypatch.context() as broken:
        if failing == "raw files":
            bad.write_bytes(b"not its hash")
        else:
            broken.setattr(copy_db, "_reset_sequences", lambda *_: 1 / 0)
        assert main(copy_args(source)) == 1
    bad.unlink(missing_ok=True)
    migrate(settings)
    assert target_counts()["price_files"] == 1
    assert main(copy_args(source)) == 0
    assert target_counts() == source_counts(source)


@postgres
def test_a_demo_that_cannot_be_deleted_stops_the_copy(
    source: Source,
    raw_bucket: FakeBucket,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = get_settings()
    with_demo(settings, monkeypatch)

    def refused(*_: object) -> None:
        raise RuntimeError("BUCKETSECRET")

    with monkeypatch.context() as broken:
        broken.setattr(FakeObjects, "delete", refused)
        assert main(copy_args(source)) == 1
    out = capsys.readouterr().out
    assert "couldn't be deleted" in out and "nothing was copied" in out
    assert "The demo is hidden now" in out
    assert "running the copy again finishes the deletion" in out
    assert "`tik demo build` makes a new demo" in out
    assert "BUCKETSECRET" not in out
    assert [is_demo for _, is_demo in target_portfolios()] == [False]  # there, but hidden
    assert main(copy_args(source)) == 0  # the retry finishes the deletion
    assert target_counts() == source_counts(source)
    assert raw_bucket.names("raw/") == sorted(f"raw/{p.name}" for p in source.raw.iterdir())


@postgres
@pytest.mark.parametrize(
    ("answers", "said"),
    [(True, "The demo is still there: run the copy again"), (False, "The demo may be hidden now")],
)
def test_a_demo_not_known_to_be_hidden_is_not_called_hidden(
    source: Source,
    raw_bucket: FakeBucket,
    monkeypatch: pytest.MonkeyPatch,
    answers: bool,
    said: str,
) -> None:
    """The deletion failed before it hid the demo; then the database answers, or doesn't."""
    settings = get_settings()
    with_demo(settings, monkeypatch)
    before = target_counts()

    def lost(sessions: sessionmaker[Session], _settings: Settings) -> int:
        if not answers:
            monkeypatch.setattr(sessions.kw["bind"], "connect", lambda: 1 / 0)
        raise RuntimeError("DBSECRET")

    monkeypatch.setattr(copy_db, "delete_demo", lost)
    with pytest.raises(CopyDbError) as failed:
        run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    assert said in str(failed.value) and "is hidden now" not in str(failed.value)
    assert "DBSECRET" not in str(failed.value)
    assert target_counts() == before


@postgres
def test_a_build_at_work_refuses(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    with_demo(settings, monkeypatch)
    before = target_counts()
    db = open_database(settings)
    with (
        build._only_build(db.sessions, settings),
        pytest.raises(CopyDbError, match="a build of the demo portfolio is at work"),
    ):
        run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    db.close()
    assert target_counts() == before


def deleted_during_the_copy(monkeypatch: pytest.MonkeyPatch, names: list[str]) -> None:
    """A demo build that lost its lock deletes these files of its portfolio, which another build
    deleted, once the rows that name them are copied but not committed."""

    def failing_build(_conn: Connection, _table: Table) -> None:
        db = open_database(get_settings())
        with db.sessions() as session:
            delete_portfolio(session, get_settings(), 12345, names)
        db.close()

    monkeypatch.setattr(copy_db, "_copy_table", break_a_table("price_files", failing_build))


@postgres
def test_a_file_that_a_failing_build_deletes_before_the_commit_is_copied_again(
    source: Source,
    raw_bucket: FakeBucket,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#168: the source's demo has the failing build's files, so the copy had skipped them."""
    with monkeypatch.context() as local:
        local.delenv("TIK_RAW_BUCKET")
        with_demo(source.settings, monkeypatch)
        db = open_database(source.settings)
        with db.sessions() as session:
            demos = select(Portfolio.id).where(Portfolio.is_demo.is_(True))
            paths = select(Import.raw_path).where(Import.portfolio_id.in_(demos))
            keys = sorted({key for key in session.scalars(paths) if key})
        db.close()
    assert keys
    for key in keys:
        raw_bucket.put(f"raw/{key}", (source.raw / key).read_bytes())
    deleted_during_the_copy(monkeypatch, keys)
    restore = copy_db.restore_raw

    def restoring(*args: Any) -> tuple[int, int]:
        assert not {f"raw/{key}" for key in keys} & set(raw_bucket.names())  # they did go
        assert target_counts() == source_counts(source)  # and the rows are committed
        return restore(*args)

    monkeypatch.setattr(copy_db, "restore_raw", restoring)
    assert main(copy_args(source)) == 0
    out = capsys.readouterr().out
    assert f", {len(keys)} already there" in out
    assert f"raw files deleted during the copy and copied again: {len(keys)}" in out
    files = {name: found.data for name, found in raw_bucket.objects.items()}
    assert files == {f"raw/{p.name}": p.read_bytes() for p in source.raw.iterdir()}


@postgres
def test_a_file_that_a_failing_build_deletes_after_the_copy_is_put_back(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The build looked for rows that need the file before the copy, and deletes it after."""
    settings = get_settings()
    migrate(settings)
    path = sorted(source.raw.iterdir())[0]
    raw_bucket.put(f"raw/{path.name}", path.read_bytes())
    delete_file = BucketRawStore.delete
    reports: list[copy_db.CopyReport] = []

    def deleting(store: BucketRawStore, key: str) -> None:
        monkeypatch.setattr(BucketRawStore, "delete", delete_file)
        reports.append(
            run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
        )
        delete_file(store, key)
        assert f"raw/{key}" not in raw_bucket.objects

    monkeypatch.setattr(BucketRawStore, "delete", deleting)
    db = open_database(settings)
    with db.sessions() as session:
        delete_portfolio(session, settings, 12345, [path.name])
    db.close()
    assert [(r.raw.skipped, r.raw_restored, r.raw_lost) for r in reports] == [(1, 0, 0)]
    assert raw_bucket.objects[f"raw/{path.name}"].data == path.read_bytes()


@postgres
def test_a_build_still_deleting_the_id_of_a_copied_portfolio_takes_nothing_of_it(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#187: the build lost its lock and stalled over its files. The copy finished its portfolio,
    which had the source portfolio's id and files, and committed the source's."""
    settings = get_settings()
    migrate(settings)
    src_db = open_database(source.settings)
    with src_db.sessions() as session:
        paths = select(Import.portfolio_id, Import.raw_path).order_by(Import.raw_path)
        found = [(owner, key) for owner, key in session.execute(paths) if key]
    src_db.close()
    copied = found[0][0]
    keys = sorted({key for owner, key in found if owner == copied})
    delete_file = BucketRawStore.delete
    reports: list[copy_db.CopyReport] = []

    def deleting(store: BucketRawStore, key: str) -> None:
        monkeypatch.setattr(BucketRawStore, "delete", delete_file)
        reports.append(
            run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
        )
        delete_file(store, key)

    db = open_database(settings)
    with db.sessions() as session:
        session.add(Portfolio(id=copied, name="Demo", hidden_since=datetime.now(UTC)))
        session.flush()
        for key in keys:
            raw_bucket.put(f"raw/{key}", (source.raw / key).read_bytes())
            session.add(note_raw_file(copied, key))
        session.commit()
        monkeypatch.setattr(BucketRawStore, "delete", deleting)
        delete_portfolio(session, settings, copied)
    db.close()
    assert [(r.demos, r.raw_lost) for r in reports] == [(1, 0)]
    assert target_counts() == source_counts(source)
    files = {name: found.data for name, found in raw_bucket.objects.items()}
    assert files == {f"raw/{p.name}": p.read_bytes() for p in source.raw.iterdir()}


@postgres
@pytest.mark.parametrize("failing", ["has", "source", "changed", "put"])
def test_a_file_that_cannot_be_copied_again_is_counted_and_fails_the_command(
    source: Source,
    raw_bucket: FakeBucket,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failing: str,
) -> None:
    names = sorted(p.name for p in source.raw.iterdir())
    deleted_during_the_copy(monkeypatch, names[:1])
    restore = copy_db.restore_raw

    def refused(*_: Any) -> Any:
        raise OSError("invented")

    def restoring(*args: Any) -> tuple[int, int]:
        if failing == "source":
            (source.raw / names[0]).unlink()
        elif failing == "changed":
            (source.raw / names[0]).write_bytes(b"other bytes")
        else:
            monkeypatch.setattr(BucketRawStore, failing, refused)
        return restore(*args)

    monkeypatch.setattr(copy_db, "restore_raw", restoring)
    assert main(copy_args(source)) == 1
    out = capsys.readouterr().out
    lost = len(names) if failing == "has" else 1
    assert f"raw files that couldn't be checked or copied again: {lost}." in out
    assert "database copied" in out and "invented" not in out and names[0] not in out
    assert target_counts() == source_counts(source)  # the copy stands


@postgres
@pytest.mark.parametrize("finished", [True, False])
def test_a_build_that_starts_during_the_copy_refuses(
    source: Source, raw_bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch, finished: bool
) -> None:
    """While the raw files are copied: at work still, or done with a new demo in place."""
    settings = get_settings()
    migrate(settings)
    db = open_database(settings)
    real = copy_db.copy_raw
    held = db.sessions()

    def copying(*args: Any) -> copy_db.RawReport:
        report = real(*args)
        if finished:
            with db.sessions.begin() as session:
                session.add(Portfolio(name="Demo", is_demo=True))
        else:
            build.keep_builds_out(held)
        return report

    monkeypatch.setattr(copy_db, "copy_raw", copying)
    message = (
        "a demo portfolio was built in the target meanwhile"
        if finished
        else "build of the demo .* at work"
    )
    with pytest.raises(CopyDbError, match=message):
        run_copy(settings, source=source.db, raw_dir=source.raw, from_bucket_prefix=None)
    held.close()
    db.close()
    counts = target_counts()
    assert counts["transactions"] == 0 and counts["portfolios"] == int(finished)


def test_everything_about_a_security_is_replaced() -> None:
    """A new table about a security is added to SECURITY_TABLES, or the demo's rows of it would
    refuse the copy."""
    tied = {
        t.name
        for t in Base.metadata.sorted_tables
        if any(key.column.table.name == "securities" for key in t.foreign_keys)
        and _rows_of(t, 1) is None
    }
    replaced = set(copy_db.REPLACED_TABLES)
    assert tied - copy_db.NOT_COPIED <= replaced  # (those that aren't copied go with the security)
    own = replaced - tied - {"securities", "security_pair_answers"}
    assert own == set(copy_db.REFRESH_TABLES) - {"prices"}


def test_rows_of_others_counts_a_row_without_a_portfolio(source: Source) -> None:
    db = open_database(source.settings)
    with db.sessions() as session:
        ids = list(session.scalars(select(Portfolio.id)))
        mine = session.scalars(select(Account.portfolio_id).distinct()).one()
        other = next(i for i in ids if i != mine)
        session.add(ErrorLog(first_seen_at=datetime(2026, 12, 1, tzinfo=UTC),
                             last_seen_at=datetime(2026, 12, 1, tzinfo=UTC),
                             fingerprint="f", kind=ErrorKind.IMPORT_READ))  # fmt: skip
        session.flush()

        def left(table: str, *portfolios: int) -> int:
            rows = rows_of_others(Base.metadata.tables[table], portfolios)
            return (
                session.scalar(
                    select(func.count()).select_from(Base.metadata.tables[table]).where(rows)
                )
                or 0
            )

        assert left("portfolios") == 2 and left("portfolios", mine) == 1
        assert left("portfolios", *ids) == 0
        assert left("transactions", other) == left("transactions") > 0
        assert left("transactions", mine) == 0
        assert left("error_log", *ids) == 1  # its NULL link is nobody's
        assert left("securities", *ids) == left("securities") > 0
    db.close()
