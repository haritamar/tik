"""Inviting someone to a portfolio (old#336): no access before they accept, only the invited account
answers, the answers never say whether an email is known to tik, and the roles."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik import access
from tik.api.main import create_app
from tik.config import GOOGLE_ISSUER
from tik.db.enums import Role
from tik.db.models import LOCAL_USER_EMAIL, Invitation, Membership, Portfolio, User

from .test_access import as_user
from .test_routes import database, error

pytestmark = pytest.mark.postgres  # access control

MINE = "/api/me/invitations"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def pid(client: TestClient) -> int:
    return int(client.post("/api/portfolios", json={"name": "Dana"}).json()["id"])


def url(pid: int, invitation_id: int | None = None) -> str:
    end = f"/{invitation_id}" if invitation_id is not None else ""
    return f"/api/portfolios/{pid}/invitations{end}"


def invite(client: TestClient, pid: int, email: str, role: str = "view") -> int:
    assert client.post(url(pid), json={"email": email, "role": role}).status_code == 204
    [found] = [i for i in client.get(url(pid)).json() if i["email"] == email.strip().lower()]
    return int(found["id"])


def memberships(client: TestClient, pid: int) -> dict[str, Role]:
    with database(client).sessions() as session:
        return {u.email: r for u, r in access.members(session, session.get_one(Portfolio, pid))}


def test_invite_then_accept(client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch) -> None:
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    resp = client.post(url(pid), json={"email": "  Noa@Example.COM ", "role": "view"})
    assert resp.status_code == 204 and resp.content == b""
    [pending] = client.get(url(pid)).json()
    assert pending == {"id": pending["id"], "email": "noa@example.com", "role": "view"}
    with database(client).sessions() as session:  # inviting makes no user
        assert session.scalar(select(User).where(User.email == "noa@example.com")) is None
    assert memberships(client, pid) == {"boss@example.com": Role.MANAGE}

    as_user(client, monkeypatch, "noa@example.com", {})
    assert client.get(MINE).json() == [
        {
            "id": pending["id"],
            "portfolio_name": "Dana",
            "role": "view",
            "invited_by_name": "boss@example.com",
            "invited_by_email": "boss@example.com",
        }
    ]
    joined = client.post(f"{MINE}/{pending['id']}/accept")
    assert joined.status_code == 200
    assert joined.json() == {"id": pid, "name": "Dana", "locale": "he", "role": "view",
                             "is_demo": False}  # fmt: skip
    assert client.get("/api/portfolios").json() == [joined.json()]
    assert client.get(MINE).json() == [] and client.get(url(pid)).json() == []
    # A viewer: reads, changes nothing. And the invitation is used up.
    error(client.post(url(pid), json={"email": "x@example.com", "role": "view"}), 403, "forbidden")
    error(client.post(f"{MINE}/{pending['id']}/accept"), 404, "invitation_not_found")


def test_accepting_as_a_manager_lets_the_first_one_leave(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    boss = as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    invitation = invite(client, pid, "two@example.com", "manage")
    me = f"/api/portfolios/{pid}/members/{boss.id}"
    # A pending manager doesn't count: the portfolio would be left with none.
    error(client.delete(me), 409, "last_manager")
    error(client.patch(me, json={"role": "view"}), 409, "last_manager")
    as_user(client, monkeypatch, "two@example.com", {})
    assert client.post(f"{MINE}/{invitation}/accept").json()["role"] == "manage"
    assert client.delete(me).status_code == 204
    assert memberships(client, pid) == {"two@example.com": Role.MANAGE}


def test_a_pending_invitation_gives_no_access_on_any_route(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    invite(client, pid, "noa@example.com", "manage")
    as_user(client, monkeypatch, "noa@example.com", {})
    assert client.get("/api/portfolios").json() == []
    error(client.get("/api/accounts"), 409, "no_portfolio")
    ids = {"source": "kraken", "kind": "kraken", "key": "k", "day": "2025-01-01"}
    paths = client.app.openapi()["paths"]  # type: ignore[attr-defined]
    checked = 0
    for template, operations in paths.items():
        for method, operation in operations.items():
            names = {p["name"].lower() for p in operation.get("parameters", [])}
            if not names & {"x-tik-portfolio", "portfolio_id"}:
                continue
            if template == "/api/errors/client":  # a crash report: opens no portfolio
                continue
            answers = []
            for target in (pid, 999):  # theirs to be, and one that doesn't exist
                values = {n: ids.get(n, 1) for n in names} | {"portfolio_id": target}
                resp = client.request(
                    method,
                    template.format(**values),
                    headers={"X-Tik-Portfolio": str(target)},
                    json=None if method == "get" else {},
                )
                body = resp.json()
                answers.append((resp.status_code, body["code"]))
            assert answers[0] == answers[1], f"{method} {template}"
            assert answers[0] in {(404, "portfolio_not_found"), (403, "admin_only")}, (
                f"{method} {template}: {answers[0]}"
            )
            checked += 1
    assert checked > 40


def test_the_same_answers_for_a_known_and_an_unknown_email(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = client.post("/api/portfolios", json={"name": "Elsewhere"}).json()["id"]
    as_user(client, monkeypatch, "known@example.com", {other: Role.MANAGE})
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    answers = [
        client.post(url(pid), json={"email": email, "role": "view"})
        for email in ("known@example.com", "new@example.com", "known@example.com")
    ]
    assert {(r.status_code, r.content) for r in answers} == {(204, b"")}
    listed = client.get(url(pid)).json()
    assert [{k: v for k, v in i.items() if k != "id"} for i in listed] == [
        {"email": "known@example.com", "role": "view"},
        {"email": "new@example.com", "role": "view"},
    ]
    members = client.get(f"/api/portfolios/{pid}/members").json()
    assert [m["email"] for m in members] == ["boss@example.com"]


def test_inviting_again_changes_the_role(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    first = invite(client, pid, "noa@example.com", "manage")
    assert invite(client, pid, "noa@example.com", "view") == first
    as_user(client, monkeypatch, "noa@example.com", {})
    assert client.post(f"{MINE}/{first}/accept").json()["role"] == "view"


def test_inviting_again_names_the_new_sender(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "first@example.com", {pid: Role.MANAGE})
    invite(client, pid, "noa@example.com")
    as_user(client, monkeypatch, "second@example.com", {pid: Role.MANAGE})
    invite(client, pid, "noa@example.com")
    as_user(client, monkeypatch, "noa@example.com", {})
    [mine] = client.get(MINE).json()
    assert mine["invited_by_email"] == "second@example.com"


def test_a_removed_member_cannot_return_through_a_leftover_invitation(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = int(client.post("/api/portfolios", json={"name": "Other"}).json()["id"])
    noa = as_user(client, monkeypatch, "noa@example.com", {pid: Role.VIEW})
    with database(client).sessions() as session:
        # As after a rollback: a member whose invitation was never settled.
        for portfolio_id in (pid, other):
            session.add(
                Invitation(
                    portfolio_id=portfolio_id,
                    email=noa.email,
                    role=Role.MANAGE,
                    created_at=datetime.now(UTC),
                )
            )
        session.commit()
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    assert client.delete(f"/api/portfolios/{pid}/members/{noa.id}").status_code == 204
    assert client.get(url(pid)).json() == []
    with database(client).sessions() as session:  # another portfolio's stays
        assert session.scalars(select(Invitation.portfolio_id)).all() == [other]


def test_inviting_a_member_is_refused_and_changes_nothing(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    body = {"email": "Boss@example.com", "role": "view"}
    error(client.post(url(pid), json=body), 409, "already_member")
    assert memberships(client, pid) == {"boss@example.com": Role.MANAGE}
    assert client.get(url(pid)).json() == []


def test_only_the_invited_account_answers(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    invitation = invite(client, pid, "noa@example.com")
    # Neither who sent it nor a stranger can answer it: as for one that doesn't exist.
    for email in (None, "stranger@example.com"):
        if email is not None:
            as_user(client, monkeypatch, email, {})
        assert client.get(MINE).json() == []
        for target in (invitation, 999):
            error(client.post(f"{MINE}/{target}/accept"), 404, "invitation_not_found")
            error(client.delete(f"{MINE}/{target}"), 404, "invitation_not_found")
    assert memberships(client, pid) == {"boss@example.com": Role.MANAGE}


def test_declined_and_cancelled_look_like_never_invited(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    cancelled = invite(client, pid, "dan@example.com")
    assert client.delete(url(pid, cancelled)).status_code == 204
    assert client.get(url(pid)).json() == []
    error(client.delete(url(pid, cancelled)), 404, "invitation_not_found")
    declined = invite(client, pid, "noa@example.com")
    as_user(client, monkeypatch, "noa@example.com", {})
    assert client.delete(f"{MINE}/{declined}").status_code == 204
    assert client.get(MINE).json() == []
    with database(client).sessions() as session:
        assert session.scalars(select(Invitation)).all() == []
    assert memberships(client, pid) == {"boss@example.com": Role.MANAGE}


def test_a_manager_cancels_only_their_portfolios_invitations(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    invitation = invite(client, pid, "noa@example.com")
    as_user(client, monkeypatch, "view@example.com", {pid: Role.VIEW})
    assert [i["email"] for i in client.get(url(pid)).json()] == ["noa@example.com"]
    error(client.delete(url(pid, invitation)), 403, "forbidden")
    other = client.post("/api/portfolios", json={"name": "Other"}).json()["id"]
    error(client.delete(url(other, invitation)), 404, "invitation_not_found")
    assert [i["id"] for i in client.get(url(pid)).json()] == [invitation]


@pytest.mark.parametrize("change", ["cancelled", "made a viewer"])
def test_a_change_just_before_accepting_counts(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    invitation = invite(client, pid, "noa@example.com", "manage")
    as_user(client, monkeypatch, "noa@example.com", {})
    real = access.lock_portfolio

    def changed_first(session: object, portfolio: object) -> None:
        # The manager's request commits after this one first read the invitation.
        with database(client).sessions() as other:
            row = other.get_one(Invitation, invitation)
            if change == "cancelled":
                other.delete(row)
            else:
                row.role = Role.VIEW
            other.commit()
        real(session, portfolio)  # type: ignore[arg-type]

    monkeypatch.setattr(access, "lock_portfolio", changed_first)
    resp = client.post(f"{MINE}/{invitation}/accept")
    if change == "cancelled":
        error(resp, 404, "invitation_not_found")
        assert memberships(client, pid) == {"boss@example.com": Role.MANAGE}
    else:
        assert resp.json()["role"] == "view"
        assert memberships(client, pid)["noa@example.com"] is Role.VIEW


def test_added_by_the_operator_meanwhile(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "boss@example.com", {pid: Role.MANAGE})
    invite(client, pid, "noa@example.com", "manage")
    with database(client).sessions() as session:
        portfolio = session.get_one(Portfolio, pid)
        access.add_member(session, email="noa@example.com", portfolio=portfolio, role=Role.VIEW)
        session.commit()
    assert client.get(url(pid)).json() == []  # `tik members add` settles the invitation
    assert memberships(client, pid)["noa@example.com"] is Role.VIEW


def test_accepting_as_a_member_keeps_the_role_they_have(
    client: TestClient, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Possible after a rollback: the previous release adds a member without settling.
    noa = as_user(client, monkeypatch, "noa@example.com", {pid: Role.MANAGE})
    with database(client).sessions() as session:
        boss = User(email="boss@example.com", name="b", oidc_issuer=GOOGLE_ISSUER, oidc_sub="s")
        session.add(boss)
        row = access.invite(
            session,
            email="new@example.com",
            portfolio=session.get_one(Portfolio, pid),
            role=Role.VIEW,
            by=access.local_user(session),
        )
        row.email = noa.email
        session.commit()
        invitation = row.id
    [mine] = client.get(MINE).json()
    assert mine["invited_by_name"] is None and mine["invited_by_email"] is None
    assert client.post(f"{MINE}/{invitation}/accept").json()["role"] == "manage"
    with database(client).sessions() as session:
        roles = session.scalars(select(Membership.role).where(Membership.user_id == noa.id)).all()
        assert roles == [Role.MANAGE]


def test_the_local_user_is_never_invited(client: TestClient, pid: int) -> None:
    body = {"email": LOCAL_USER_EMAIL, "role": "view"}
    error(client.post(url(pid), json=body), 422, "invalid_email")
    with database(client).sessions() as session:
        portfolio = session.get_one(Portfolio, pid)
        local = access.local_user(session)
        with pytest.raises(access.LocalUserError):
            access.invite(
                session, email=LOCAL_USER_EMAIL, portfolio=portfolio, role=Role.VIEW, by=local
            )
    invitation = invite(client, pid, "noa@example.com")
    assert client.get(MINE).json() == []
    error(client.post(f"{MINE}/{invitation}/accept"), 404, "invitation_not_found")


@pytest.mark.parametrize("email", ["", "no-at", "a@b", "a b@c.de", "@c.de", "a@@c.de"])
def test_an_invalid_email_is_refused(client: TestClient, pid: int, email: str) -> None:
    error(client.post(url(pid), json={"email": email, "role": "view"}), 422, "invalid_request")


def test_an_unknown_role_and_huge_ids(client: TestClient, pid: int) -> None:
    error(client.post(url(pid), json={"email": "a@b.co", "role": "owner"}), 422, "invalid_request")
    error(client.delete(url(pid, 2**70)), 422, "invalid_request")
    error(client.post(f"{MINE}/{2**70}/accept"), 422, "invalid_request")
    error(client.delete(f"{MINE}/{2**70}"), 422, "invalid_request")
