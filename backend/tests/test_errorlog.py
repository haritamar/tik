"""`tik.errorlog.record_error` on its own: what a row holds, deduplication and reopening,
retention, a failing capture, and the privacy of every stored column. Invented values only."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import TextClause

from tik import errorlog
from tik.db.enums import ErrorKind, FeedbackStatus
from tik.db.models import ErrorLog
from tik.diagnostics import GridLocation, JsonLocation
from tik.errorlog import (
    RETENTION_DAYS,
    classify_import_failure,
    clean_codes,
    keep_file,
    purge_closed,
    record_error,
)
from tik.importers.base import Gap, ParseError, ReportFile
from tik.importers.detect import UnrecognizedFormatError, parse_file
from tik.importers.workbook import WorkbookError
from tik.ingest.raw_store import LocalRawStore, sha256_hex

from .synthetic import make_synthetic as ms


def rows(session: Session) -> list[ErrorLog]:
    session.expire_all()
    return list(session.scalars(select(ErrorLog).order_by(ErrorLog.id)))


def broken_kraken(**extra: str) -> ReportFile:
    data = list(ms.KRAKEN_ROWS)
    row = list(data[0])
    row[2] = "not a time"
    row[6] = extra.get("wallet", row[6])
    data[0] = tuple(row)
    return ReportFile("kraken.csv", ms.kraken_csv(data).encode())


def parse_failure(file: ReportFile) -> ParseError:
    with pytest.raises(ParseError) as caught:
        parse_file(file, [])
    return caught.value


def test_a_parse_failure_is_stored_with_its_place_and_a_masked_excerpt(session: Session) -> None:
    file = broken_kraken()
    exc = parse_failure(file)
    record_error(session, kind=ErrorKind.IMPORT_PARSE, stage="parse", exc=exc, user_id=None,
                 file=file)  # fmt: skip
    (row,) = rows(session)
    assert (row.kind, row.stage, row.count, row.status) == (
        ErrorKind.IMPORT_PARSE, "parse", 1, FeedbackStatus.OPEN,
    )  # fmt: skip
    assert row.code == "ParseError:kraken"
    assert row.location == GridLocation(1).to_dict()
    assert row.file_sha256 == sha256_hex(file.data)
    assert row.app_version
    assert row.context is not None
    assert row.context["format"] == "grid" and row.context["parser"] == "KrakenLedgers"
    assert row.trace is not None and row.trace[0]["type"].endswith("ParseError")
    assert "not a time" not in json.dumps(row.context)


def test_a_failed_check_stores_its_gap_as_a_band(session: Session) -> None:
    exc = ParseError("off by 12.34", gap=Gap(D("12.34"), "ILS"))
    record_error(session, kind=ErrorKind.IMPORT_PARSE, stage="parse", exc=exc)
    (row,) = rows(session)
    assert row.context == {"gap": {"band": "up_to_100", "currency": "ILS"}}
    assert "12.34" not in json.dumps(row.context)


def test_a_location_found_in_the_cause_chain_counts(session: Session) -> None:
    inner = ParseError("bad")
    inner.location = GridLocation(5, "S")
    try:
        raise RuntimeError("wrapped 12-345678") from inner
    except RuntimeError as outer:
        record_error(session, kind=ErrorKind.REBUILD_FAILED, stage="rebuild", exc=outer)
    (row,) = rows(session)
    assert row.location == GridLocation(5, "\u20391\u203a").to_dict() and row.code == "RuntimeError"


@pytest.mark.postgres
def test_the_same_failure_counts_instead_of_repeating(session: Session) -> None:
    file = broken_kraken()
    for _ in range(3):
        record_error(session, kind=ErrorKind.IMPORT_PARSE, stage="parse",
                     exc=parse_failure(file), user_id=None, file=file)  # fmt: skip
    (row,) = rows(session)
    assert row.count == 3 and row.last_seen_at >= row.first_seen_at


def test_each_user_file_and_place_has_its_own_row(session: Session) -> None:
    from tik.db.models import Portfolio, User

    users = [User(name="a", email="a@example.test"), User(name="b", email="b@example.test")]
    session.add_all(users)
    session.add(Portfolio(name="P"))
    session.commit()
    file = broken_kraken()
    other = ReportFile("kraken.csv", file.data + b"\n")
    for user, f in ((users[0], file), (users[1], file), (users[0], other)):
        exc = ParseError("x")
        exc.location = GridLocation(1)
        record_error(session, kind=ErrorKind.IMPORT_PARSE, stage="parse", exc=exc,
                     user_id=user.id, file=f)  # fmt: skip
    assert len(rows(session)) == 3
    elsewhere = ParseError("x")
    elsewhere.location = GridLocation(2)
    record_error(session, kind=ErrorKind.IMPORT_PARSE, stage="parse", exc=elsewhere,
                 user_id=users[0].id, file=file)  # fmt: skip
    assert len(rows(session)) == 4


def test_a_closed_error_that_comes_back_is_open_again(session: Session) -> None:
    exc = RuntimeError("x")
    record_error(session, kind=ErrorKind.SERVER_ERROR, stage="request", exc=exc)
    (row,) = rows(session)
    row.status, row.pr, row.closed_at = FeedbackStatus.DONE, 12, datetime.now(UTC)
    session.commit()
    record_error(session, kind=ErrorKind.SERVER_ERROR, stage="request", exc=exc)
    (row,) = rows(session)
    assert (row.status, row.pr, row.reason, row.closed_at, row.count) == (
        FeedbackStatus.OPEN, None, None, None, 2,
    )  # fmt: skip
    row.status, row.reason, row.closed_at = FeedbackStatus.WONT_FIX, "why", datetime.now(UTC)
    row.pr = None
    session.commit()
    record_error(session, kind=ErrorKind.SERVER_ERROR, stage="request", exc=exc)
    (row,) = rows(session)
    assert (row.status, row.reason, row.count) == (FeedbackStatus.OPEN, None, 3)


@pytest.mark.postgres
def test_a_duplicate_found_only_at_insert_is_counted(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another request records the same error between this one's look and its insert."""
    exc = RuntimeError("x")
    record_error(session, kind=ErrorKind.SERVER_ERROR, stage="request", exc=exc)
    real = Session.execute
    seen = {"n": 0}

    def blind(self: Session, *args: Any, **kwargs: Any) -> Any:
        if isinstance(args[0], TextClause):  # the busy-timeout pragmas
            return real(self, *args, **kwargs)
        seen["n"] += 1
        if seen["n"] == 1:
            return SimpleNamespace(rowcount=0)  # the first count finds no row: the insert collides
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Session, "execute", blind)
    record_error(session, kind=ErrorKind.SERVER_ERROR, stage="request", exc=exc)
    monkeypatch.undo()
    (row,) = rows(session)
    assert row.count == 2


def make_closed(session: Session, days: int, status: FeedbackStatus, n: int) -> None:
    session.add(
        ErrorLog(
            first_seen_at=datetime.now(UTC),
            last_seen_at=datetime.now(UTC),
            count=1,
            fingerprint=f"{n:064d}",
            kind=ErrorKind.SERVER_ERROR,
            status=status,
            pr=3 if status is FeedbackStatus.DONE else None,
            reason="no" if status is FeedbackStatus.WONT_FIX else None,
            closed_at=datetime.now(UTC) - timedelta(days=days),
        )
    )


def test_retention_deletes_only_closed_errors_older_than_180_days(session: Session) -> None:
    make_closed(session, RETENTION_DAYS + 1, FeedbackStatus.DONE, 1)
    make_closed(session, RETENTION_DAYS + 30, FeedbackStatus.WONT_FIX, 2)
    make_closed(session, RETENTION_DAYS - 1, FeedbackStatus.DONE, 3)
    session.add(
        ErrorLog(
            first_seen_at=datetime(2020, 1, 1, tzinfo=UTC),
            last_seen_at=datetime(2020, 1, 1, tzinfo=UTC),
            count=1,
            fingerprint="4" * 64,
            kind=ErrorKind.SERVER_ERROR,
        )
    )  # open and ancient: kept
    session.commit()
    assert purge_closed(session) == 2
    session.commit()
    assert sorted(r.fingerprint[-1] for r in rows(session)) == ["3", "4"]


def test_recording_runs_the_retention(session: Session) -> None:
    make_closed(session, RETENTION_DAYS + 5, FeedbackStatus.DONE, 1)
    session.commit()
    record_error(session, kind=ErrorKind.SERVER_ERROR, stage="request", exc=RuntimeError("x"))
    assert [r.kind for r in rows(session)] == [ErrorKind.SERVER_ERROR]
    assert all(r.fingerprint != f"{1:064d}" for r in rows(session))


def test_a_failing_capture_never_raises(
    session: Session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise RuntimeError("secret 12-345678 in a message")

    monkeypatch.setattr(errorlog, "_write", boom)
    record_error(session, kind=ErrorKind.SERVER_ERROR, stage="request", exc=ValueError("x"))
    assert rows(session) == []
    assert "secret" not in caplog.text and "RuntimeError" in caplog.text  # the type only


def test_a_target_that_is_not_a_database_never_raises() -> None:
    record_error(object(), kind=ErrorKind.SERVER_ERROR, stage="request")  # type: ignore[arg-type]


def test_the_off_switch_stops_every_capture(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(errorlog, "enabled", lambda: False)
    record_error(session, kind=ErrorKind.SERVER_ERROR, stage="request", exc=ValueError("x"))
    assert rows(session) == []


def test_codes_keep_only_the_shape_of_a_broker_code() -> None:
    assert clean_codes(["EAPI:Invalid key", "ibkr:1018", "http:503", "type:KeyError"]) == [
        "EAPI:Invalid key", "ibkr:1018", "http:503", "type:KeyError",
    ]  # fmt: skip
    assert clean_codes(["no colon", "EAPI:" + "x" * 80, "has\nnewline:x", 5, "a:b:c:d"]) == []
    assert clean_codes("EAPI:Invalid key") == [] and clean_codes(None) == []
    assert len(clean_codes([f"EGeneral:Code {n}" for n in range(30)])) == 10


def test_classifying_a_failed_file() -> None:
    assert classify_import_failure(UnrecognizedFormatError("x")) == (
        ErrorKind.IMPORT_READ,
        "detect",
    )
    assert classify_import_failure(WorkbookError("x")) == (ErrorKind.IMPORT_READ, "read")
    assert classify_import_failure(ParseError("x")) == (ErrorKind.IMPORT_PARSE, "parse")
    assert classify_import_failure(ValueError("x")) is None


def test_a_kept_file_goes_to_the_raw_store_under_a_safe_suffix(tmp_path: Path) -> None:
    store = LocalRawStore(tmp_path / "raw")
    file = ReportFile("Dana Levi 12-345678.XLS", b"abc")
    sha = keep_file(store, file)
    assert store.list() == [f"{sha}.xls"] and sha == sha256_hex(b"abc")
    odd = ReportFile("a.b c;d", b"zz")
    assert keep_file(store, odd) == sha256_hex(b"zz")
    assert sorted(store.list()) == sorted([f"{sha}.xls", sha256_hex(b"zz")])
    assert keep_file(store, ReportFile("empty.csv", b"")) == sha256_hex(b"")
    assert len(store.list()) == 2  # nothing is kept for an empty file


def test_each_file_type_has_its_masked_excerpt() -> None:
    from tik.errorlog import _excerpt

    xml = _excerpt(ReportFile("a.xml", ms.ibkr_flex_xml()), None)
    assert xml["format"] == "xml" and xml["excerpt"]["root"]
    pdf = _excerpt(
        ReportFile("a.pdf", (Path(ms.__file__).parent / "phoenix_yearly.pdf").read_bytes()), None
    )
    assert pdf["format"] == "pdf" and pdf["excerpt"]["pages"] >= 1
    js = _excerpt(ReportFile("a.json", b'{"result": {"name": "Dana Levi", "n": 12345}}'), None)
    assert js["format"] == "json" and "Dana" not in json.dumps(js)
    zipped = _excerpt(ReportFile("a.zip", ms.kraken_zip()), None)
    assert zipped["format"] == "grid" and zipped["excerpt"]["members"]
    assert _excerpt(ReportFile("a.dat", b"junk"), None)["format"] == "grid"


# --- privacy -------------------------------------------------------------------------------------

NAME, EMAIL, ACCOUNT, AMOUNT, DAY = (
    "Dana Levi", "dana.levi@example.com", "12-3456789", "48213.77", "17/03/2024",
)  # fmt: skip
SECRETS = [NAME, "Dana", "Levi", EMAIL, "example.com", ACCOUNT, "3456789", "48213", AMOUNT, DAY]


def dump(row: ErrorLog) -> str:
    """Every column that can carry text, serialised (not the ids, times and version)."""
    return json.dumps(
        {
            c.key: getattr(row, c.key)
            for c in ErrorLog.__table__.columns
            if c.key not in ("id", "first_seen_at", "last_seen_at", "app_version", "closed_at")
        },
        default=str,
        ensure_ascii=False,
    )


@pytest.mark.postgres
def test_nothing_of_a_file_or_a_message_is_stored(session: Session, tmp_path: Path) -> None:
    wallet = f"{NAME} {EMAIL} {ACCOUNT}"
    file = broken_kraken(wallet=wallet)
    assert wallet.encode() in file.data
    try:
        try:
            parse_file(file, [])
        except ParseError as inner:
            raise RuntimeError(f"{NAME} {EMAIL} acct {ACCOUNT} paid {AMOUNT} on {DAY}") from inner
    except RuntimeError as exc:
        exc.add_note(f"note {NAME} {ACCOUNT}")
        record_error(
            session, kind=ErrorKind.IMPORT_PARSE, stage="parse", exc=exc, file=file,
            store=LocalRawStore(tmp_path / "raw"), route="/api/imports/{import_id}",
            codes=[f"{NAME} {ACCOUNT}", f"EAPI:{ACCOUNT}!", "EAPI:Invalid key"],
        )  # fmt: skip
    (row,) = rows(session)
    text = dump(row)
    for secret in [*SECRETS, "not a time"]:
        assert secret not in text, secret
    assert "EAPI:Invalid key" in text  # a broker code of the allowed shape is kept
    # no digit run of the file's values, in any shape or split
    secret_digits = {run for secret in SECRETS for run in re.findall(r"\d{3,}", secret)}
    assert not secret_digits & set(re.findall(r"\d{3,}", text)), secret_digits
    assert row.location == GridLocation(1).to_dict()  # where it failed, not what was there


def test_a_collision_that_repeats_is_given_up_without_raising(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    def collide(self: Session, *args: Any, **kwargs: Any) -> None:
        raise IntegrityError("insert", {}, Exception("UNIQUE constraint failed"))

    monkeypatch.setattr(Session, "flush", collide)
    record_error(session, kind=ErrorKind.SERVER_ERROR, stage="request", exc=ValueError("x"))
    monkeypatch.undo()
    assert rows(session) == []


def test_names_in_a_location_are_masked(session: Session) -> None:
    member, sheet = "ledgers_JaneDoe_ACC98765.csv", "Jane Doe ACC98765"
    grid = ParseError("x")
    grid.location = GridLocation(3, sheet, 2, member)
    record_error(session, kind=ErrorKind.IMPORT_PARSE, stage="parse", exc=grid)
    keyed = ParseError("y")
    keyed.location = JsonLocation(("result", "JaneDoe", 4, "ACC98765"))
    record_error(session, kind=ErrorKind.IMPORT_PARSE, stage="parse", exc=keyed)
    first, second = rows(session)
    assert (first.location or {})["row"] == 3 and (first.location or {})["column"] == 2
    assert (second.location or {})["path"][2] == 4
    for row in (first, second):
        body = dump(row)
        for secret in ("Jane", "Doe", "98765", "ACC"):
            assert secret not in body, secret


# --- a busy database (old#215) ---------------------------------------------------------------


def _busy_timeouts(engine: Engine, idle: int = 3) -> list[int]:
    """The busy timeout of `idle` pooled connections, opened together so each is another one."""
    conns = [engine.connect() for _ in range(idle)]
    try:
        return [int(c.exec_driver_sql("PRAGMA busy_timeout").scalar_one()) for c in conns]
    finally:
        for c in conns:
            c.close()


def _busy_timeout(engine: Engine) -> int:
    (first, *_) = _busy_timeouts(engine, 1)
    return first


@pytest.mark.sqlite_only
def test_a_capture_gives_up_quickly_when_the_database_is_locked(
    session: Session, tmp_path: Path
) -> None:
    engine = session.get_bind()
    assert isinstance(engine, Engine)
    before = _busy_timeout(engine)
    assert before >= 2000  # the connection's own wait is longer than the capture's
    holder = sqlite3.connect(tmp_path / "models.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        record_error(engine, kind=ErrorKind.SERVER_ERROR, stage="request", code="KeyError")
        assert time.monotonic() - started < 2
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert rows(session) == []  # nothing recorded, nothing raised
    assert _busy_timeout(engine) == before  # the pooled connection is as it was


@pytest.mark.sqlite_only
def test_every_pooled_connection_keeps_its_busy_timeout(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The capture's short timeout never stays on any connection of the pool, whether the write
    is counted at once or retried after a collision at insert."""
    engine = session.get_bind()
    assert isinstance(engine, Engine)
    before = _busy_timeouts(engine)  # three idle connections now sit in the pool
    assert len(set(before)) == 1 and before[0] >= 2000
    exc = RuntimeError("x")
    record_error(engine, kind=ErrorKind.SERVER_ERROR, stage="request", exc=exc)
    assert _busy_timeouts(engine) == before
    real = Session.execute
    seen = {"n": 0}

    def blind(self: Session, *args: Any, **kwargs: Any) -> Any:
        seen["n"] += 1
        if seen["n"] == 1:
            return SimpleNamespace(rowcount=0)  # the insert collides: the write is retried
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Session, "execute", blind)
    record_error(engine, kind=ErrorKind.SERVER_ERROR, stage="request", exc=exc)
    monkeypatch.undo()
    assert seen["n"] >= 2 and rows(session)[0].count == 2
    assert _busy_timeouts(engine) == before


@pytest.mark.sqlite_only
def test_a_failed_write_also_restores_every_busy_timeout(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = session.get_bind()
    assert isinstance(engine, Engine)
    before = _busy_timeouts(engine)

    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("disk")

    monkeypatch.setattr(errorlog, "purge_closed", broken)
    record_error(engine, kind=ErrorKind.SERVER_ERROR, stage="request", code="KeyError")
    monkeypatch.undo()
    assert rows(session) == [] and _busy_timeouts(engine) == before


@pytest.mark.sqlite_only
def test_a_capture_that_succeeds_also_restores_the_busy_timeout(session: Session) -> None:
    engine = session.get_bind()
    assert isinstance(engine, Engine)
    before = _busy_timeout(engine)
    record_error(engine, kind=ErrorKind.SERVER_ERROR, stage="request", code="KeyError")
    assert len(rows(session)) == 1
    assert _busy_timeout(engine) == before


def test_a_screen_crash_path_and_route_are_kept_and_make_it_a_different_error(
    session: Session,
) -> None:
    for path in ("shell > page:home", "shell > page:home", "shell"):
        record_error(session, kind=ErrorKind.CLIENT_CRASH, stage="render", code="TypeError",
                     route="/returns", path=path)  # fmt: skip
    first, second = rows(session)
    assert (first.count, second.count) == (2, 1)
    assert first.context == {"path": "shell > page:home"} and first.route == "/returns"
