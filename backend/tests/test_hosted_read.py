"""Reading the hosted database from a session (old#581): the read-only setting, the allowlist guard
and the two entry points of `tik.hosted_read`. Runs on SQLite and, under `just test-pg`, on
Postgres, where the read-only transactions are the server's own."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Connection, Engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from tik import hosted_read
from tik.config import GOOGLE_ISSUER, get_settings
from tik.db.migrate import ReadOnlyError, migrate
from tik.db.models import Portfolio, User
from tik.db.session import make_engine, open_database

pytestmark = pytest.mark.postgres  # the server refuses writes

ALLOWED = "One@Example.com, two@example.com"


@pytest.fixture
def db_url() -> Iterator[str]:
    """A migrated database (the test's own SQLite file or Postgres copy) with two people and a
    portfolio; the environment names both people in the allowlist."""
    settings = get_settings()
    migrate(settings)
    engine = make_engine(settings.db_url)
    with Session(engine) as session:
        session.add_all(
            [
                User(email="one@example.com", name="One", oidc_issuer=GOOGLE_ISSUER, oidc_sub="g1"),
                User(email="two@example.com", name="Two", oidc_issuer=GOOGLE_ISSUER, oidc_sub="g2"),
                Portfolio(name="Family"),
            ]
        )
        session.commit()
    engine.dispose()
    yield settings.db_url


@pytest.fixture
def allowlisted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(hosted_read.ALLOWLIST_ENV, ALLOWED)
    monkeypatch.setattr(hosted_read, "DOTENV", tmp_path / "no.env")
    # Recorded, so the "1" that `main` sets is undone after the test.
    monkeypatch.setenv(hosted_read.READ_ONLY_ENV, "0")


def run(argv: list[str]) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = hosted_read.main(argv, lines.append)
    return code, lines


def add_user(db_url: str, email: str) -> None:
    engine = make_engine(db_url)
    with Session(engine) as session:
        session.add(User(email=email, name="Other", oidc_issuer=GOOGLE_ISSUER, oidc_sub=email))
        session.commit()
    engine.dispose()


# The allowlist


def test_the_allowlist_comes_from_the_environment_first(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text("TIK_HOSTED_READ_USERS=file@example.com\n", encoding="utf-8")
    env = {hosted_read.ALLOWLIST_ENV: " A@Example.com ,, b@example.com "}
    assert hosted_read.allowlist(env, dotenv) == {"a@example.com", "b@example.com"}


def test_the_allowlist_falls_back_to_the_dotenv_line(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "# keys\nKRAKEN_API_KEY=secret\n"
        "TIK_HOSTED_READ_USERS=old@example.com\n"
        'export TIK_HOSTED_READ_USERS = "New@Example.com,x@example.com"\n'
        "TIK_HOSTED_READ_USERS_EXTRA=no@example.com\n",
        encoding="utf-8",
    )
    assert hosted_read.allowlist({}, dotenv) == {"new@example.com", "x@example.com"}


def test_no_allowlist_anywhere_is_empty(tmp_path: Path) -> None:
    assert hosted_read.allowlist({}, tmp_path / "missing.env") == frozenset()
    (tmp_path / ".env").write_text("OTHER=1\n", encoding="utf-8")
    assert hosted_read.allowlist({}, tmp_path / ".env") == frozenset()


def test_the_guard_passes_allowlisted_users_and_ignores_the_local_one(db_url: str) -> None:
    engine = make_engine(db_url, read_only=True)
    try:
        allowed = hosted_read.allowlist({hosted_read.ALLOWLIST_ENV: ALLOWED})
        assert hosted_read.users_outside(engine, allowed) == 0
        assert hosted_read.refusal(engine, allowed) is None
        assert hosted_read.users_outside(engine, frozenset({"one@example.com"})) == 1
    finally:
        engine.dispose()


def test_an_extra_user_refuses_with_a_count_only(db_url: str, allowlisted: None) -> None:
    add_user(db_url, "stranger@example.com")
    add_user(db_url, "another@example.com")
    code, lines = run(["sql", "SELECT name FROM portfolios"])
    assert code == 1
    assert lines == [
        "Refused: 2 user(s) of this database are not in TIK_HOSTED_READ_USERS. Reads stop until "
        "whoever runs tik decides how to scope them (per portfolio, or masked)."
    ]
    assert "stranger" not in lines[0]
    code, lines = run(["tik", "health", "--portfolio", "Family"])
    assert code == 1 and lines[0].startswith("Refused: 2 user(s)")


def test_an_empty_allowlist_refuses(
    db_url: str, allowlisted: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(hosted_read.ALLOWLIST_ENV, " , ")
    code, lines = run(["sql", "SELECT 1"])
    assert code == 1
    assert lines[0].startswith("TIK_HOSTED_READ_USERS is empty or not set")


# one SQL statement


def test_sql_prints_the_rows_under_a_header(db_url: str, allowlisted: None) -> None:
    code, lines = run(
        ["sql", "SELECT email, name FROM users WHERE email LIKE '%example.com' ORDER BY email;  "]
    )
    assert code == 0
    assert lines == [
        "email\tname",
        "one@example.com\tOne",
        "two@example.com\tTwo",
        "(2 rows)",
    ]
    code, lines = run(["sql", "SELECT NULL AS a, 'x\ty' AS b"])
    assert (code, lines) == (0, ["a\tb", "\tx y", "(1 row)"])


@pytest.mark.parametrize(
    "sql",
    [
        "",
        " ; ",
        "SELECT 1; SELECT 2",
        "SELECT 1; DELETE FROM users",
        "SELECT ';'",
        "prepare p AS SELECT 1",
        " DEALLOCATE ALL",
        "DISCARD ALL",
        "LOAD 'x'",
        "DO E'BEGIN EXECUTE ''PREPARE p AS SELECT 1''\\073 END'",
        "COPY users TO STDOUT",
        "-- a note\n/* and another */ ( PREPARE p AS SELECT 1",
        "/* /* */ */ PREPARE p AS SELECT 1",
        "/* a /* b */ /* c /* d */ */ */ -- e\n /**/ PREPARE p AS SELECT 1",
        "/* SELECT 1 /* */ PREPARE p AS SELECT 1",
        "-- a carriage return ends it\rPREPARE p AS\nSELECT 1",
        "PREPARE/**/p AS SELECT 1",
        'PREPARE"p" AS SELECT 1',
        "-- only a comment",
    ],
)
def test_sql_refuses_anything_but_one_statement(db_url: str, allowlisted: None, sql: str) -> None:
    code, lines = run(["sql", sql])
    assert code == 2
    assert len(lines) == 1 and lines[0].startswith("Give exactly one SQL statement")


@pytest.mark.parametrize(
    "sql",
    [
        "/* a */ -- b\n ( SELECT 1 )",
        "/* /* */ */ SELECT 1",
        "/* a /* b */ PREPARE */ SELECT 1",
        "/*/ PREPARE */ SELECT 1",
        "SELECT 1 /* PREPARE",
        '"prepare"',
    ],
)
def test_comments_before_another_statement_are_fine(sql: str) -> None:
    assert hosted_read.one_statement(sql) == sql


def test_a_write_is_refused_by_the_database(db_url: str, allowlisted: None) -> None:
    code, lines = run(["sql", "DELETE FROM portfolios"])
    assert code == 1
    assert lines[0].startswith("The database refused the statement: ")
    assert "read-only" in lines[0] or "readonly" in lines[0]
    engine = make_engine(db_url)
    with engine.connect() as connection:
        assert connection.scalar(select(Portfolio.name)) == "Family"
    engine.dispose()


def test_a_bad_statement_says_what_the_database_said(db_url: str, allowlisted: None) -> None:
    code, lines = run(["sql", "SELECT x FROM nowhere"])
    assert code == 1
    assert lines[0].startswith("The database refused the statement: ")
    assert "nowhere" in lines[0]


def test_a_failure_while_reading_the_rows_is_the_statements(db_url: str, allowlisted: None) -> None:
    sql = (
        "SELECT 'infinity'::date"  # valid in Postgres, beyond Python's dates
        if is_postgres(db_url)
        else "SELECT abs(column1) FROM (VALUES (1), (-9223372036854775807 - 1))"
    )
    code, lines = run(["sql", sql])
    assert code == 1
    assert len(lines) == 1 and lines[0].startswith("The database refused the statement: ")


def test_a_statement_without_rows(db_url: str, allowlisted: None) -> None:
    sql = "SET LOCAL statement_timeout = 1000" if is_postgres(db_url) else "PRAGMA foreign_keys=ON"
    assert run(["sql", sql]) == (0, ["(the statement returned no rows)"])


@pytest.mark.parametrize("argv", [[], ["sql"], ["sql", "a", "b"], ["drop"]])
def test_usage(argv: list[str]) -> None:
    assert run(argv) == (2, [hosted_read.USAGE])


def test_a_failed_connection_prints_one_fixed_sentence(
    allowlisted: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A Postgres address on a port nothing listens on: the connection fails before any query.
    monkeypatch.setenv(
        "TIK_DB_URL", "postgresql+psycopg://user:secret-password@127.0.0.1:1/tik?connect_timeout=2"
    )
    code, lines = run(["sql", "SELECT 1"])
    assert (code, lines) == (1, [hosted_read.CONNECT_FAILED])
    assert "secret-password" not in lines[0]


# a tik command on the read-only database


def test_a_read_command_runs_once_the_guard_passes(
    db_url: str, allowlisted: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code, lines = run(["tik", "health", "--portfolio", "Family"])
    assert lines == []
    assert code == 0
    assert "no accounts yet" in capsys.readouterr().out
    assert os.environ[hosted_read.READ_ONLY_ENV] == "1"


def test_a_command_that_writes_is_refused(
    db_url: str, allowlisted: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = run(["tik", "accounts", "--portfolio", "Family", "1", "--name", "New"])
    assert code == 1
    assert "open read-only (TIK_DB_READ_ONLY); can't change accounts" in capsys.readouterr().out


# The setting itself


def test_the_setting_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for value, expected in [("1", True), ("yes", True), ("0", False), ("off", False), ("", False)]:
        monkeypatch.setenv("TIK_DB_READ_ONLY", value)
        assert get_settings().db_read_only is expected
    monkeypatch.delenv("TIK_DB_READ_ONLY")
    assert get_settings().db_read_only is False


def test_a_read_only_database_refuses_migrate_and_writes(
    db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TIK_DB_READ_ONLY", "1")
    settings = get_settings()
    with pytest.raises(ReadOnlyError, match="TIK_DB_READ_ONLY"):
        migrate(settings)
    db = open_database(settings)
    try:
        assert db.read_only and db.lock_path is None
        with db.sessions() as session:
            assert session.scalar(select(Portfolio.name)) == "Family"
            session.add(Portfolio(name="New"))
            with pytest.raises(DBAPIError):
                session.flush()
    finally:
        db.close()


def is_postgres(url: str) -> bool:
    return not url.startswith("sqlite")


@pytest.mark.postgres_only
def test_postgres_transactions_are_read_only_in_the_server(db_url: str) -> None:
    engine: Engine = make_engine(db_url, read_only=True)
    try:
        with engine.connect() as connection:
            assert connection.scalar(text("SHOW transaction_read_only")) == "on"
            with pytest.raises(DBAPIError, match="read-only transaction"):
                connection.execute(text("UPDATE portfolios SET name = 'x'"))
        # The transaction's snapshot is taken, so it can't be made read-write again.
        with engine.connect() as connection, pytest.raises(DBAPIError, match="before any query"):
            connection.execute(text("SET TRANSACTION READ WRITE"))
        with engine.connect() as connection, pytest.raises(DBAPIError):
            connection.execute(text("SELECT nextval(pg_get_serial_sequence('users', 'id'))"))
        # Explicit transactions and the session API are covered alike.
        with Session(engine) as session:
            session.add(Portfolio(name="New"))
            with pytest.raises(DBAPIError, match="read-only transaction"):
                session.commit()
        # Nothing is left at the session level: a plain engine on the same server writes.
        writer = make_engine(db_url)
        with writer.begin() as connection:
            assert connection.scalar(text("SHOW transaction_read_only")) == "off"
        writer.dispose()
    finally:
        engine.dispose()


def test_the_drivers_own_connection_error_prints_the_fixed_sentence(
    db_url: str, allowlisted: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(connection: Connection, *_: object) -> int:
        raise connection.dialect.loaded_dbapi.OperationalError("to secret-host failed")

    monkeypatch.setattr(hosted_read, "_execute", fail)
    assert run(["sql", "SELECT 1"]) == (1, [hosted_read.CONNECT_FAILED])


@pytest.mark.postgres_only
def test_a_session_the_server_timed_out_prints_the_fixed_sentence(
    db_url: str, allowlisted: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def idle(connection: Connection, *_: object) -> int:
        connection.execute(text("SET LOCAL idle_in_transaction_session_timeout = 50"))
        time.sleep(1)  # the server ends the session; the caller's rollback finds out
        return 0

    monkeypatch.setattr(hosted_read, "_execute", idle)
    assert run(["sql", "SELECT 1"]) == (1, [hosted_read.CONNECT_FAILED])


@pytest.mark.postgres_only
def test_another_database_error_is_not_called_a_connection_failure(
    db_url: str, allowlisted: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(connection: Connection, *_: object) -> int:
        connection.execute(text("SELECT 1 / 0"))
        return 0

    monkeypatch.setattr(hosted_read, "_execute", fail)
    with pytest.raises(DBAPIError, match="division by zero"):
        run(["sql", "SELECT 1"])


@pytest.mark.postgres_only
def test_a_connection_dropped_mid_statement_prints_the_fixed_sentence(
    db_url: str, allowlisted: None
) -> None:
    code, lines = run(["sql", "SELECT pg_terminate_backend(pg_backend_pid())"])
    assert (code, lines) == (1, [hosted_read.CONNECT_FAILED])


@pytest.mark.postgres_only
def test_sql_leaves_nothing_on_the_server_session(db_url: str) -> None:
    """Through Neon's pooler a server connection outlives the command and serves the app next:
    a SET, a set_config or an advisory lock the statement took must not stay on it."""
    engine = make_engine(db_url, read_only=True)
    engine.pool.dispose()
    try:
        lines: list[str] = []
        for sql in (
            "SET statement_timeout = '1234ms'",
            "SELECT set_config('search_path', 'nowhere', false)",
            "SELECT pg_advisory_lock(4242)",
        ):
            assert hosted_read.run_sql(engine, sql, lines.append) == 0
        # A failed statement after taking a lock: the lock goes too.
        assert (
            hosted_read.run_sql(
                engine, "SELECT pg_advisory_lock(7), 1 / (id - id) FROM users", lines.append
            )
            == 1
        )
        assert "division by zero" in lines[-1]
        # The pool keeps one connection: the same server session as the statements above.
        with engine.connect() as connection:
            assert connection.scalar(text("SHOW statement_timeout")) == "0"
            assert connection.scalar(text("SHOW search_path")) == '"$user", public'
            held = (
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
            )
            assert connection.scalar(text(held)) == 0
            assert lines[-4:-1] == ["pg_advisory_lock", "", "(1 row)"]  # the lock was taken
    finally:
        engine.dispose()
