"""The members of a portfolio: who may list, change and remove them, and the last manager's
protection. Inviting someone is in test_invitations.py."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik import access
from tik.api.main import create_app
from tik.db.enums import Role
from tik.db.models import Membership, Portfolio, User

from .test_access import as_user
from .test_routes import database, error

pytestmark = pytest.mark.postgres  # access control


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def pid(client: TestClient) -> int:
    return int(client.post("/api/portfolios", json={"name": "Dana"}).json()["id"])


def url(pid: int, user_id: int | None = None) -> str:
    return f"/api/portfolios/{pid}/members" + (f"/{user_id}" if user_id is not None else "")


def members(client: TestClient, pid: int) -> list[dict[str, object]]:
    resp = client.get(url(pid))
    assert resp.status_code == 200
    return list(resp.json())


def add(client: TestClient, pid: int, email: str, role: Role) -> int:
    """A member added by the operator (`tik members add`), who hasn't signed in."""
    with database(client).sessions() as session:
        portfolio = session.get_one(Portfolio, pid)
        user = access.add_member(session, email=email, portfolio=portfolio, role=role)
        session.commit()
        return user.id


def test_a_manager_lists_changes_and_removes(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    boss = as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    noa_id = add(client, pid, "noa@example.com", Role.VIEW)
    listed = members(client, pid)
    assert [(m["email"], m["role"], m["signed_in"], m["is_me"]) for m in listed] == [
        ("boss@example.com", "manage", True, True),
        ("noa@example.com", "view", False, False),
    ]
    assert client.patch(url(pid, noa_id), json={"role": "manage"}).status_code == 204
    assert members(client, pid)[1]["role"] == "manage"
    assert client.delete(url(pid, noa_id)).status_code == 204
    assert [m["email"] for m in members(client, pid)] == [boss.email]
    with database(client).sessions() as session:  # the user row stays, only the access goes
        assert session.scalars(select(User).where(User.email == "noa@example.com")).one()


def test_no_one_is_added_without_an_invitation(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    resp = client.post(url(pid), json={"email": "noa@example.com", "role": "view"})
    assert resp.status_code == 405
    assert [m["email"] for m in members(client, pid)] == ["boss@example.com"]


def test_a_viewer_reads_the_list_and_changes_nothing(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    add(client, pid, "noa@example.com", Role.VIEW)
    viewer = as_user(client, monkeypatch, "view@example.com", {pid: Role.VIEW})
    assert [(m["email"], m["is_me"]) for m in members(client, pid)] == [
        ("boss@example.com", False),
        ("noa@example.com", False),
        (viewer.email, True),
    ]
    error(client.patch(url(pid, viewer.id), json={"role": "manage"}), 403, "forbidden")
    error(client.delete(url(pid, viewer.id)), 403, "forbidden")
    with database(client).sessions() as session:
        assert (
            session.scalars(select(Membership.role).where(Membership.user_id == viewer.id)).one()
            is Role.VIEW
        )


def test_a_non_member_gets_the_answer_of_a_missing_portfolio(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = client.post("/api/portfolios", json={"name": "Mine"}).json()["id"]
    as_user(client, monkeypatch, "out@example.com", {mine: Role.MANAGE})
    for target in (pid, 999):
        error(client.get(url(target)), 404, "portfolio_not_found")
        error(client.patch(url(target, 1), json={"role": "view"}), 404, "portfolio_not_found")
        error(client.delete(url(target, 1)), 404, "portfolio_not_found")


def test_a_portfolio_keeps_a_manager(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    boss = as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    error(client.patch(url(pid, boss.id), json={"role": "view"}), 409, "last_manager")
    error(client.delete(url(pid, boss.id)), 409, "last_manager")
    assert members(client, pid)[0]["role"] == "manage"
    # With a second manager, you may step down; as a viewer you can't change anything.
    add(client, pid, "two@example.com", Role.MANAGE)
    assert client.patch(url(pid, boss.id), json={"role": "view"}).status_code == 204
    assert members(client, pid)[0]["role"] == "view"
    error(client.patch(url(pid, boss.id), json={"role": "manage"}), 403, "forbidden")  # a viewer


def test_removing_yourself_while_another_manager_remains(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    boss = as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    add(client, pid, "two@example.com", Role.MANAGE)
    assert client.delete(url(pid, boss.id)).status_code == 204
    error(client.get(url(pid)), 404, "portfolio_not_found")  # no longer theirs
    with database(client).sessions() as session:
        two = session.scalars(select(User).where(User.email == "two@example.com")).one()
        assert session.scalars(
            select(Membership.role).where(Membership.portfolio_id == pid)
        ).all() == [Role.MANAGE]
        assert two.id


def test_the_local_user_is_never_a_member(client: TestClient, pid: int) -> None:
    assert members(client, pid) == []
    with database(client).sessions() as session:
        local = session.scalars(select(User).where(User.is_local.is_(True))).one()
        local_id = local.id
    error(client.delete(url(pid, local_id)), 404, "member_not_found")
    error(client.patch(url(pid, local_id), json={"role": "view"}), 404, "member_not_found")


def test_an_unknown_member_or_role(client: TestClient, pid: int) -> None:
    error(client.patch(url(pid, 12345), json={"role": "view"}), 404, "member_not_found")
    error(client.delete(url(pid, 12345)), 404, "member_not_found")
    error(client.patch(url(pid, 12345), json={"role": "owner"}), 422, "invalid_request")


def test_a_caller_demoted_before_the_locked_section_is_refused(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    boss = as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    add(client, pid, "two@example.com", Role.MANAGE)
    real = access.lock_portfolio

    def demoted_first(session: object, portfolio: object) -> None:
        # Another manager's request commits the demotion after this one passed its check.
        with database(client).sessions() as other:
            row = other.scalars(select(Membership).where(Membership.user_id == boss.id)).one()
            row.role = Role.VIEW
            other.commit()
        real(session, portfolio)  # type: ignore[arg-type]

    monkeypatch.setattr(access, "lock_portfolio", demoted_first)
    invite = f"/api/portfolios/{pid}/invitations"
    error(client.post(invite, json={"email": "x@example.com", "role": "view"}), 403, "forbidden")
    error(client.delete(url(pid, boss.id)), 403, "forbidden")
    assert client.get(invite).json() == []


def test_huge_ids_are_a_422_not_a_500(client: TestClient, pid: int) -> None:
    big = 2**70
    error(client.get(url(big)), 422, "invalid_request")
    error(client.delete(url(pid, big)), 422, "invalid_request")
    error(client.patch(url(pid, big), json={"role": "view"}), 422, "invalid_request")
    error(client.get(url(0)), 422, "invalid_request")
