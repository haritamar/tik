"""`tik members`: who may open a portfolio, by email (invented addresses)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from tik.cli import main
from tik.config import get_settings
from tik.db.enums import Role
from tik.db.models import LOCAL_USER_EMAIL, AllowedPerson, Membership, Portfolio, User
from tik.db.session import open_database


@pytest.fixture
def portfolio() -> None:
    assert main(["migrate"]) == 0
    db = open_database(get_settings())
    with db.sessions() as session:
        session.add(Portfolio(name="Family"))
        session.commit()
    db.close()


def run(*args: str) -> int:
    return main(["members", *args])


def rows() -> list[tuple[str, str | None, Role]]:
    db = open_database(get_settings())
    with db.sessions() as session:
        found = session.execute(
            select(User.email, User.google_sub, Membership.role)
            .join(Membership, Membership.user_id == User.id)
            .order_by(User.email)
        ).all()
    db.close()
    return [(e, s, r) for e, s, r in found]


@pytest.mark.usefixtures("portfolio")
def test_add_creates_the_user_without_a_google_account(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run("add", "  Noa@Example.COM ", "--portfolio", "Family", "--role", "manage") == 0
    assert rows() == [("noa@example.com", None, Role.MANAGE)]
    capsys.readouterr()
    assert run("list", "--portfolio", "Family") == 0
    assert capsys.readouterr().out == "noa@example.com: manage (not signed in yet)\n"


@pytest.mark.usefixtures("portfolio")
def test_add_again_changes_the_role_and_keeps_the_user() -> None:
    assert run("add", "dan@example.com", "--portfolio", "Family", "--role", "view") == 0
    assert run("add", "dan@example.com", "--portfolio", "Family", "--role", "manage") == 0
    assert rows() == [("dan@example.com", None, Role.MANAGE)]


@pytest.mark.usefixtures("portfolio")
def test_add_needs_an_email_and_a_role(capsys: pytest.CaptureFixture[str]) -> None:
    assert run("add", "--portfolio", "Family", "--role", "view") == 1
    assert run("add", "dan@example.com", "--portfolio", "Family") == 1
    assert run("add", "not-an-email", "--portfolio", "Family", "--role", "view") == 1
    assert run("remove", "--portfolio", "Family") == 1
    assert rows() == []


@pytest.mark.usefixtures("portfolio")
def test_an_unknown_portfolio_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    assert run("list", "--portfolio", "Nope") == 1
    assert "no portfolio named 'Nope'" in capsys.readouterr().out


@pytest.mark.usefixtures("portfolio")
def test_remove_and_the_last_manager_stays() -> None:
    run("add", "noa@example.com", "--portfolio", "Family", "--role", "manage")
    run("add", "dan@example.com", "--portfolio", "Family", "--role", "view")
    assert run("remove", "noa@example.com", "--portfolio", "Family") == 1  # the only manager
    assert run("remove", "dan@example.com", "--portfolio", "Family") == 0
    assert run("remove", "dan@example.com", "--portfolio", "Family") == 1  # not a member now
    assert [r[0] for r in rows()] == ["noa@example.com"]
    run("add", "eli@example.com", "--portfolio", "Family", "--role", "manage")
    assert run("remove", "noa@example.com", "--portfolio", "Family") == 0
    assert [r[0] for r in rows()] == ["eli@example.com"]


@pytest.mark.usefixtures("portfolio")
def test_add_warns_when_the_email_is_not_allowed_to_sign_in(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run("add", "a@example.com", "--portfolio", "Family", "--role", "view") == 0
    assert "warning" not in capsys.readouterr().out  # no lists set: nothing to compare with
    monkeypatch.setenv("TIK_AUTH", "google")  # the lists only count hosted
    monkeypatch.setenv("TIK_ALLOWED_EMAILS", "b@example.com")
    assert run("add", "a@example.com", "--portfolio", "Family", "--role", "view") == 0
    assert "warning: a@example.com can't sign in yet" in capsys.readouterr().out
    assert run("add", "b@example.com", "--portfolio", "Family", "--role", "view") == 0
    assert "warning" not in capsys.readouterr().out
    db = open_database(get_settings())
    with db.sessions.begin() as session:  # an admin added them in the app
        session.add(AllowedPerson(email="a@example.com", created_at=datetime.now(UTC)))
    db.close()
    assert run("add", "a@example.com", "--portfolio", "Family", "--role", "view") == 0
    assert "warning" not in capsys.readouterr().out


@pytest.mark.sqlite_only  # the Postgres harness hands out databases already at head
def test_a_database_behind_head_is_one_line_hosted(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in {
        "TIK_AUTH": "google",
        "TIK_OAUTH_CLIENT_ID": "i",
        "TIK_OAUTH_CLIENT_SECRET": "s",
        "TIK_SESSION_KEY": "k" * 40,
        "TIK_PUBLIC_URL": "https://tik.example",
    }.items():
        monkeypatch.setenv(name, value)
    assert run("list", "--portfolio", "Family") == 1
    assert "latest revision" in capsys.readouterr().out


@pytest.mark.usefixtures("portfolio")
def test_the_built_in_user_cannot_be_added(capsys: pytest.CaptureFixture[str]) -> None:
    assert run("add", LOCAL_USER_EMAIL, "--portfolio", "Family", "--role", "view") == 1
    assert capsys.readouterr().out == (
        f"{LOCAL_USER_EMAIL} is the built-in local user, which can't be a member\n"
    )
    assert rows() == []


@pytest.mark.usefixtures("portfolio")
def test_the_last_manager_cannot_be_made_a_viewer(capsys: pytest.CaptureFixture[str]) -> None:
    assert run("add", "noa@example.com", "--portfolio", "Family", "--role", "manage") == 0
    capsys.readouterr()
    assert run("add", "noa@example.com", "--portfolio", "Family", "--role", "view") == 1
    assert capsys.readouterr().out == (
        "noa@example.com is the only manager of Family; add another first\n"
    )
    assert rows() == [("noa@example.com", None, Role.MANAGE)]
