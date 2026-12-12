"""`tik feedback`: every command, status transitions and their CHECK, link groups, the kept
file and its consent rule, and that no unmasked value reaches `list` or `show`. Invented
values only."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from tik.cli import main
from tik.config import Settings, get_settings
from tik.db.enums import ErrorKind, FeedbackStatus, Locale
from tik.db.models import ErrorLog, Feedback, Portfolio, User
from tik.db.session import Database, open_database
from tik.ingest.raw_store import LocalRawStore, sha256_hex

NOW = datetime(2026, 11, 20, 9, 30, tzinfo=UTC)
SECRET_EMAIL = "zelda.invented@example.invalid"
SECRET_NAME = "Zelda Invented"
SECRET_PORTFOLIO = "Zelda family savings 99887766"
SECRET_FILE = "zelda_statement_99887766.xlsx"


@pytest.fixture
def db() -> Iterator[Database]:
    assert main(["migrate"]) == 0
    database = open_database(get_settings())
    with database.sessions() as session:
        local = session.scalar(select(User).where(User.is_local.is_(True)))
        assert local is not None
        portfolio = Portfolio(name=SECRET_PORTFOLIO)
        session.add(portfolio)
        session.flush()
        session.add_all(
            [
                Feedback(
                    created_at=NOW,
                    user_id=local.id,
                    portfolio_id=portfolio.id,
                    note="the total looks off",
                    element={"role": "region", "label": "\u20395\u203a", "key": "home.total"},
                    route="/",
                    params={"scope": "all"},
                    language=Locale.EN,
                ),
                Feedback(created_at=NOW, user_id=local.id, portfolio_id=None, note="second"),
                ErrorLog(
                    first_seen_at=NOW,
                    last_seen_at=NOW,
                    count=3,
                    fingerprint="fp1",
                    kind=ErrorKind.IMPORT_PARSE,
                    code="ParseError:kraken",
                    stage="parse",
                    location={"row": 4},
                    context={"format": "grid"},
                    trace=[["tik/importers/kraken.py", "parse", 10]],
                    route="/api/imports",
                    user_id=local.id,
                    portfolio_id=portfolio.id,
                ),
            ]
        )
        session.commit()
    yield database
    database.close()


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    capsys.readouterr()
    code = main(["feedback", *argv])
    return code, capsys.readouterr().out


def reload(db: Database, model: type[Feedback] | type[ErrorLog], id: int) -> Feedback | ErrorLog:
    with db.sessions() as session:
        item = session.get(model, id)
        assert item is not None
        session.expunge(item)
        return item


def test_list_shows_open_items_by_default(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "list")
    assert code == 0
    lines = out.strip().splitlines()
    assert [ln.split()[0] for ln in lines] == ["F1", "F2", "E1"]
    assert "feedback/region" in lines[0] and "route=/" in lines[0]
    assert "x3" in lines[2] and "code=ParseError:kraken" in lines[2] and "2026-11-20" in lines[2]
    assert "user=1" in lines[0] and "portfolio=1" in lines[0]


def test_list_filters(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "done", "F1", "--pr", "7", "--yes")[0] == 0
    assert [ln.split()[0] for ln in run(capsys, "list")[1].splitlines()] == ["F2", "E1"]
    assert [ln.split()[0] for ln in run(capsys, "list", "--all")[1].splitlines()] == [
        "F1", "F2", "E1"
    ]  # fmt: skip
    assert run(capsys, "list", "--status", "done")[1].split()[0] == "F1"
    assert run(capsys, "list", "--all", "--status", "done")[1].split()[0] == "F1"
    assert run(capsys, "list", "--kind", "error")[1].split()[0] == "E1"
    assert run(capsys, "list", "--kind", "feedback", "--status", "wont_fix")[1] == (
        "nothing to show\n"
    )


def test_show_prints_every_stored_field(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "show", "f1", "E1")
    assert code == 0
    assert "note: the total looks off" in out
    assert '"key": "home.total"' in out and "language: en" in out
    assert "count: 3" in out and "code: ParseError:kraken" in out
    assert 'location: {"row": 4}' in out and "trace: " in out


def test_unknown_and_malformed_ids(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "show", "F99") == (1, "no item F99\n")
    code, out = run(capsys, "show", "12")
    assert code == 1 and "not an item id" in out
    assert run(capsys, "show", "F0")[0] == 1
    assert run(capsys, "done", "F1", "F99", "--pr", "3", "--yes")[0] == 1
    assert reload(db, Feedback, 1).status == FeedbackStatus.OPEN  # nothing half-applied


def test_done_wontfix_reopen_cycle(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "done", "F1", "E1", "--pr", "42", "--yes")[0] == 0
    for model, n in ((Feedback, 1), (ErrorLog, 1)):
        item = reload(db, model, n)
        assert item.status == FeedbackStatus.DONE and item.pr == 42
        assert item.closed_at is not None and item.reason is None
    assert run(capsys, "wontfix", "F1", "--reason", " as designed ", "--yes")[0] == 0
    item = reload(db, Feedback, 1)
    assert item.status == FeedbackStatus.WONT_FIX and item.pr is None
    assert item.reason == "as designed" and item.closed_at is not None
    assert run(capsys, "reopen", "F1", "E1", "--yes")[0] == 0
    for model, n in ((Feedback, 1), (ErrorLog, 1)):
        item = reload(db, model, n)
        assert item.status == FeedbackStatus.OPEN
        assert item.pr is None and item.reason is None and item.closed_at is None


def test_bad_status_arguments_are_refused(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "done", "F1", "--pr", "0", "--yes")[0] == 2
    assert run(capsys, "wontfix", "F1", "--reason", "  ", "--yes")[0] == 2
    assert reload(db, Feedback, 1).status == FeedbackStatus.OPEN


def test_the_database_check_rejects_an_inconsistent_status(db: Database) -> None:
    with db.sessions() as session, pytest.raises(IntegrityError):
        item = session.get(Feedback, 1)
        assert item is not None
        item.status = FeedbackStatus.DONE  # no pr, no closed_at
        session.commit()


def test_changes_ask_first(
    db: Database, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("builtins.input", lambda _p: "n")
    code, out = run(capsys, "done", "F1", "--pr", "5")
    assert code == 1 and "nothing changed" in out
    assert reload(db, Feedback, 1).status == FeedbackStatus.OPEN
    monkeypatch.setattr("builtins.input", lambda _p: "y")
    assert run(capsys, "done", "F1", "--pr", "5")[0] == 0
    assert reload(db, Feedback, 1).status == FeedbackStatus.DONE


def test_link_makes_reuses_and_merges_groups(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "link", "F1")[0] == 2
    assert run(capsys, "link", "F1", "E1", "--yes")[0] == 0
    group = reload(db, Feedback, 1).link_group
    assert group and reload(db, ErrorLog, 1).link_group == group
    assert reload(db, Feedback, 2).link_group is None
    assert group in run(capsys, "list")[1]
    # F2 joins the existing group
    assert run(capsys, "link", "F2", "E1", "--yes")[0] == 0
    assert reload(db, Feedback, 2).link_group == group
    # two groups merge, members that were not named move too
    with db.sessions() as session:
        other = ErrorLog(
            first_seen_at=NOW, last_seen_at=NOW, fingerprint="fp2", kind=ErrorKind.SERVER_ERROR,
            link_group="gother",
        )  # fmt: skip
        session.add(other)
        session.commit()
    assert run(capsys, "link", "F1", "E2", "--yes")[0] == 0
    assert {reload(db, Feedback, 1).link_group, reload(db, ErrorLog, 2).link_group} == {group}
    assert run(capsys, "unlink-never", "x") if False else True
    assert run(capsys, "link", "F2", "--unlink", "--yes")[0] == 0
    assert reload(db, Feedback, 2).link_group is None
    assert reload(db, Feedback, 1).link_group == group


def test_link_asks_first(
    db: Database, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("builtins.input", lambda _p: "")
    assert run(capsys, "link", "F1", "F2")[0] == 1
    assert run(capsys, "link", "F1", "--unlink")[0] == 1
    assert reload(db, Feedback, 1).link_group is None


def keep(db: Database, data: bytes, suffix: str) -> str:
    sha = sha256_hex(data)
    LocalRawStore(get_settings().raw_store).put(data, suffix)
    with db.sessions() as session:
        err = session.get(ErrorLog, 1)
        assert err is not None
        err.file_sha256 = sha
        session.commit()
    return sha


def test_file_prints_the_kept_files_path_only(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "file", "E1") == (1, "E1 has no file\n")
    sha = keep(db, b"secret-bytes-for-test", ".xlsx")
    code, out = run(capsys, "file", "E1")
    assert code == 0
    assert out.strip() == str(get_settings().raw_store / f"{sha}.xlsx")
    assert "secret-bytes" not in out


def test_file_says_when_the_file_is_not_kept(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    with db.sessions() as session:
        err = session.get(ErrorLog, 1)
        assert err is not None
        err.file_sha256 = "a" * 64
        session.commit()
    assert run(capsys, "file", "E1") == (1, "E1 has no kept file\n")


def test_file_arguments(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "file", "F1")[0] == 1
    assert run(capsys, "file", "E9") == (1, "no item E9\n")
    assert run(capsys, "file", "nope")[0] == 1


def test_file_is_refused_when_another_user_exists(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    keep(db, b"other-bytes", ".csv")
    with db.sessions() as session:
        session.add(User(email="second@example.invalid", name="Second", is_local=False))
        session.commit()
    code, out = run(capsys, "file", "E1")
    assert code == 1 and "Phase 12" in out and str(get_settings().raw_store) not in out


def test_output_holds_no_name_email_or_file_name(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    with db.sessions() as session:
        user = User(email=SECRET_EMAIL, name=SECRET_NAME, is_local=False)
        session.add(user)
        session.flush()
        session.add(
            Feedback(created_at=NOW, user_id=user.id, portfolio_id=1, note="the column is wrong")
        )
        session.add(
            ErrorLog(
                first_seen_at=NOW, last_seen_at=NOW, fingerprint="fp9",
                kind=ErrorKind.IMPORT_READ, user_id=user.id, portfolio_id=1,
                context={"format": "grid"},
            )
        )  # fmt: skip
        session.commit()
    _, listing = run(capsys, "list", "--all")
    _, shown = run(capsys, "show", "F1", "F2", "F3", "E1", "E2")
    for text in (listing, shown):
        for secret in (SECRET_EMAIL, SECRET_NAME, SECRET_PORTFOLIO, SECRET_FILE, "99887766"):
            assert secret not in text
        assert "zelda" not in text.lower()
    assert "user=2" in listing and "portfolio=1" in listing


def test_the_note_is_printed_as_written(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    with db.sessions() as session:
        session.add(
            Feedback(created_at=NOW, user_id=1, note="the 2024 column is wrong: 1,234.50 שח")
        )
        session.commit()
    assert "note: the 2024 column is wrong: 1,234.50 שח" in run(capsys, "show", "F3")[1]


def test_a_locked_directory_refuses_writes(
    db: Database, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import tik.db.session as session_module

    real = session_module.open_database

    def locked(settings: Settings) -> Database:
        opened = real(settings)
        opened.read_only = True
        return opened

    monkeypatch.setattr(session_module, "open_database", locked)
    code, out = run(capsys, "done", "F1", "--pr", "1", "--yes")
    assert code == 1 and "locked by another machine" in out


def test_link_with_a_missing_item_changes_nothing(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "link", "F1", "F99", "--yes") == (1, "no item F99\n")
    assert run(capsys, "link", "F99", "--unlink", "--yes") == (1, "no item F99\n")
    assert reload(db, Feedback, 1).link_group is None


def test_link_counts_distinct_items(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "link", "F1", "f1", "--yes")[0] == 2
    assert reload(db, Feedback, 1).link_group is None


def test_link_is_refused_when_locked(
    db: Database, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import tik.db.session as session_module

    real = session_module.open_database

    def locked(settings: Settings) -> Database:
        opened = real(settings)
        opened.read_only = True
        return opened

    monkeypatch.setattr(session_module, "open_database", locked)
    code, out = run(capsys, "link", "F1", "F2", "--yes")
    assert code == 1 and "locked by another machine" in out
    assert reload(db, Feedback, 1).link_group is None


def test_show_neutralises_terminal_escapes(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    with db.sessions() as session:
        session.add(
            Feedback(
                created_at=NOW, user_id=1, note="a\x1b[31mred\x1b]0;x\x07\nnext\tok \u200f\u202e"
            )
        )
        session.commit()
    out = run(capsys, "show", "F3")[1]
    assert "\x1b" not in out and "\x07" not in out and "\u202e" not in out
    assert "\u200f" in out  # a direction mark is kept
    assert "a\\x1b[31mred" in out and "\n    next\tok" in out


@pytest.mark.sqlite_only
def test_no_command_migrates_or_creates_the_database(
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_file = get_settings().data_dir / "tik.db"
    assert not db_file.exists()
    for argv in (["list"], ["show", "F1"], ["done", "F1", "--pr", "1", "--yes"], ["file", "E1"]):
        code, out = run(capsys, *argv)
        assert code == 1 and "no database found" in out
    assert not db_file.exists()


@pytest.mark.sqlite_only
def test_an_out_of_date_schema_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    import sqlite3

    assert main(["migrate"]) == 0
    db_file = get_settings().data_dir / "tik.db"
    with closing(sqlite3.connect(db_file)) as conn:
        conn.execute("UPDATE alembic_version SET version_num = '8a876da34851'")
        conn.commit()
    for argv in (["list"], ["show", "F1"], ["reopen", "F1", "--yes"], ["file", "E1"]):
        code, out = run(capsys, *argv)
        assert code == 1 and "run tik migrate first" in out
    with closing(sqlite3.connect(db_file)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "8a876da34851",
        )
