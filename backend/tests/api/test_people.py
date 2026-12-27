"""Who may sign in, kept by admins in the app (old#356): an admin's invitation lets the person in, a
manager's waits for approval, removing works at once, and nobody else reads or changes the list.
A hosted app with a stand-in for Google (see test_auth); invented addresses."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik import people
from tik.api.main import create_app
from tik.config import GOOGLE_ISSUER, get_settings
from tik.db.enums import Role
from tik.db.models import LOCAL_USER_EMAIL, AllowedPerson, Invitation, Membership, User

from .test_auth import (  # noqa: F401 (fixtures)
    EMAIL,
    FakeProvider,
    client,
    db,
    failed_with,
    fake,
    hosted,
    put_cookie,
    sign_in,
    users,
)
from .test_routes import error

pytestmark = pytest.mark.postgres  # access control

ADMIN, MANAGER, NEW = "boss@example.com", EMAIL, "new@example.com"
PEOPLE = "/api/people"
APPROVE, REFUSE = f"{PEOPLE}/requests/approve", f"{PEOPLE}/requests/refuse"


class Browser:
    """One browser in which people sign in after one another."""

    def __init__(self, client: TestClient, fake: FakeProvider) -> None:  # noqa: F811
        self.client, self.fake = client, fake

    def sign_in(self, email: str, **claims: Any) -> Any:
        self.client.cookies.clear()
        self.fake.claims = {"sub": f"sub-{email}", "email": email, "name": email[:3], **claims}
        return sign_in(self.client, self.fake)

    def enter(self, email: str) -> None:
        assert self.sign_in(email).headers["location"] == "/"
        assert self.client.get("/api/me").json()["email"] == email

    def portfolio(self, name: str = "Family") -> int:
        return int(self.client.post("/api/portfolios", json={"name": name}).json()["id"])

    def invite(self, pid: int, email: str, role: str = "manage") -> None:
        url = f"/api/portfolios/{pid}/invitations"
        assert self.client.post(url, json={"email": email, "role": role}).status_code == 204

    def people(self) -> dict[str, dict[str, Any]]:
        return {p["email"]: p for p in self.client.get(PEOPLE).json()["people"]}

    def requests(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self.client.get(PEOPLE).json()["requests"]
        return found


@pytest.fixture
def b(client: TestClient, fake: FakeProvider) -> Browser:  # noqa: F811
    return Browser(client, fake)


def allowed_rows(b: Browser) -> list[str]:
    with db(b.client).sessions() as s:
        return sorted(s.scalars(select(AllowedPerson.email)))


def invited(b: Browser) -> list[str]:
    with db(b.client).sessions() as s:
        return sorted(s.scalars(select(Invitation.email)))


def test_an_admins_invitation_lets_a_new_person_in(b: Browser) -> None:
    failed_with(b.sign_in(NEW), "not_invited")
    b.enter(ADMIN)
    pid = b.portfolio()
    b.invite(pid, "  New@Example.com ")
    assert b.requests() == [] and allowed_rows(b) == [NEW]
    b.enter(NEW)
    assert b.client.get("/api/portfolios").json() == []  # allowed, but nothing is theirs yet
    [mine] = b.client.get("/api/me/invitations").json()
    joined = b.client.post(f"/api/me/invitations/{mine['id']}/accept").json()
    assert joined["id"] == pid and joined["role"] == "manage"
    assert b.client.patch(f"/api/portfolios/{pid}", json={"name": "Ours"}).status_code == 200


def test_a_managers_invitation_waits_for_an_admin(b: Browser) -> None:
    b.enter(MANAGER)
    b.invite(b.portfolio(), NEW)
    before = len(users(b.client))
    failed_with(b.sign_in(NEW), "waiting_approval")
    # No session and no user row from it.
    error(b.client.get("/api/me"), 401, "signed_out")
    assert len(users(b.client)) == before and allowed_rows(b) == []

    b.enter(ADMIN)
    assert b.requests() == [{"email": NEW, "asked_by": [{"name": "noa", "email": MANAGER}]}]
    assert NEW not in b.people()
    assert b.client.post(APPROVE, json={"email": NEW}).status_code == 204
    assert b.requests() == [] and b.people()[NEW]["allowed_by"] == "app"
    error(b.client.post(APPROVE, json={"email": NEW}), 404, "request_not_found")
    # Allowed meanwhile: refusing a stale request doesn't take the invitation away.
    error(b.client.post(REFUSE, json={"email": NEW}), 404, "request_not_found")

    b.enter(NEW)
    [mine] = b.client.get("/api/me/invitations").json()
    assert mine["portfolio_name"] == "Family"


def test_a_refused_request_leaves_nothing(b: Browser) -> None:
    b.enter(MANAGER)
    one, two = b.portfolio("One"), b.portfolio("Two")
    b.invite(one, NEW)
    b.invite(two, NEW, "view")
    b.invite(one, "dan@example.com")  # allowed already: never a request
    b.enter(ADMIN)
    three = b.portfolio("Three")
    [request] = b.requests()  # one per person, however many portfolios; who asked, once
    assert request["email"] == NEW and len(request["asked_by"]) == 1
    assert b.client.post(REFUSE, json={"email": NEW}).status_code == 204
    assert b.requests() == [] and invited(b) == ["dan@example.com"]
    error(b.client.post(REFUSE, json={"email": NEW}), 404, "request_not_found")
    failed_with(b.sign_in(NEW), "not_invited")
    # Asked again later, an admin's own invitation settles it.
    b.enter(MANAGER)
    b.invite(one, NEW)
    b.enter(ADMIN)
    assert len(b.requests()) == 1
    b.invite(three, NEW)
    assert b.requests() == []
    b.enter(NEW)
    assert len(b.client.get("/api/me/invitations").json()) == 2


def test_a_cancelled_invitation_is_no_request(b: Browser) -> None:
    b.enter(MANAGER)
    pid = b.portfolio()
    b.invite(pid, NEW)
    [pending] = b.client.get(f"/api/portfolios/{pid}/invitations").json()
    b.client.delete(f"/api/portfolios/{pid}/invitations/{pending['id']}")
    failed_with(b.sign_in(NEW), "not_invited")
    b.enter(ADMIN)
    assert b.requests() == []
    error(b.client.post(APPROVE, json={"email": NEW}), 404, "request_not_found")
    assert allowed_rows(b) == []


@pytest.mark.parametrize("change", ["cancelled", "approved"])
def test_a_change_just_before_answering_a_request_counts(
    b: Browser, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    b.enter(MANAGER)
    b.invite(b.portfolio(), NEW)
    b.enter(ADMIN)
    real = people.lock_portfolio

    def changed_first(session: Any, portfolio: Any) -> None:
        # Someone else's request commits after this one first read the invitation.
        with db(b.client).sessions() as other:
            if change == "cancelled":
                other.delete(other.scalars(select(Invitation)).one())
            else:
                assert people.allow(other, get_settings().auth, NEW)
            other.commit()
        real(session, portfolio)

    monkeypatch.setattr(people, "lock_portfolio", changed_first)
    url = APPROVE if change == "cancelled" else REFUSE
    error(b.client.post(url, json={"email": NEW}), 404, "request_not_found")
    # Nobody is let in by a cancelled invitation; an approved one is not taken away.
    assert (allowed_rows(b), invited(b)) == (
        ([], []) if change == "cancelled" else ([NEW], [NEW])
    )  # fmt: skip


def test_removing_holds_the_portfolios_they_are_invited_to(
    b: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    b.enter(ADMIN)
    pids = [b.portfolio("One"), b.portfolio("Two")]
    b.portfolio("Not invited")
    for pid in reversed(pids):
        b.invite(pid, NEW)
    held: list[int] = []
    real = people.lock_portfolio

    def lock(session: Any, portfolio: Any) -> None:
        assert invited(b) == [NEW, NEW]  # held before anything is deleted
        held.append(portfolio.id)
        real(session, portfolio)

    monkeypatch.setattr(people, "lock_portfolio", lock)
    assert b.client.delete(f"{PEOPLE}/{b.people()[NEW]['id']}").status_code == 204
    assert held == pids and invited(b) == []


def test_waiting_is_said_only_for_a_verified_email(b: Browser) -> None:
    b.enter(MANAGER)
    b.invite(b.portfolio(), NEW)
    failed_with(b.sign_in(NEW, email_verified=False), "email_not_verified")
    failed_with(b.sign_in("other@example.com"), "not_invited")


def test_the_manager_cant_tell_a_known_email_from_a_new_one(b: Browser) -> None:
    b.enter("dan@example.com")  # known to tik
    b.enter(ADMIN)
    b.client.post(PEOPLE, json={"email": "added@example.com"})
    b.enter(MANAGER)
    pid = b.portfolio()
    url = f"/api/portfolios/{pid}/invitations"
    for email in ("dan@example.com", "added@example.com", NEW):
        for _ in range(2):  # inviting again answers the same too
            resp = b.client.post(url, json={"email": email, "role": "view"})
            assert (resp.status_code, resp.content) == (204, b"")
    listed = b.client.get(url).json()
    assert len(listed) == 3
    assert all(set(i) == {"id", "email", "role"} and i["role"] == "view" for i in listed)


def test_add_and_remove_a_person(b: Browser) -> None:
    b.enter(ADMIN)
    pid = b.portfolio()
    assert b.client.post(PEOPLE, json={"email": " New@Example.com"}).status_code == 204
    error(b.client.post(PEOPLE, json={"email": NEW}), 409, "already_allowed")
    person = b.people()[NEW]
    assert person == {
        "id": person["id"], "email": NEW, "name": None, "allowed_by": "app", "signed_in": False,
    }  # fmt: skip
    b.enter(NEW)
    assert b.client.get("/api/portfolios").json() == []  # being allowed gives no portfolio
    theirs = dict(b.client.cookies)
    own = b.portfolio("Own")

    b.enter(ADMIN)
    assert b.people()[NEW]["signed_in"] is True and b.people()[NEW]["name"] == "new"
    b.invite(pid, NEW)
    admins = dict(b.client.cookies)
    b.client.cookies.clear()
    b.client.cookies.update(theirs)
    assert b.client.get("/api/me").status_code == 200
    b.client.cookies.clear()
    b.client.cookies.update(admins)
    assert b.client.delete(f"{PEOPLE}/{person['id']}").status_code == 204
    error(b.client.delete(f"{PEOPLE}/{person['id']}"), 404, "person_not_found")
    assert invited(b) == [] and NEW not in b.people() and b.requests() == []
    b.client.cookies.clear()
    b.client.cookies.update(theirs)  # the session they still hold ends on its next request
    error(b.client.get("/api/me"), 401, "signed_out")
    failed_with(b.sign_in(NEW), "not_invited")

    # Their memberships stayed, and work again once they are allowed again.
    with db(b.client).sessions() as s:
        assert s.scalars(
            select(Membership.role).join(User).where(User.email == NEW)
        ).all() == [Role.MANAGE]  # fmt: skip
    b.enter(ADMIN)
    b.client.post(PEOPLE, json={"email": NEW})
    b.enter(NEW)
    assert [p["id"] for p in b.client.get("/api/portfolios").json()] == [own]


def test_the_operators_emails_are_shown_but_not_the_apps_to_change(
    b: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    b.enter(ADMIN)
    assert [(p["email"], p["allowed_by"], p["id"]) for p in b.people().values()] == [
        (ADMIN, "admin", None), ("dan@example.com", "settings", None), (MANAGER, "settings", None),
    ]  # fmt: skip
    for email in (ADMIN, MANAGER):
        error(b.client.post(PEOPLE, json={"email": email}), 409, "already_allowed")
        b.invite(b.portfolio(f"For {email}"), "dan@example.com")
    assert allowed_rows(b) == []  # nothing is kept for an email the settings allow
    for email in (LOCAL_USER_EMAIL, "not an email"):
        assert b.client.post(PEOPLE, json={"email": email}).status_code == 422

    # An email added in the app that the operator then makes an admin: the app can't remove it.
    b.client.post(PEOPLE, json={"email": NEW})
    row = b.people()[NEW]["id"]
    monkeypatch.setenv("TIK_ADMIN_EMAILS", f"{ADMIN},{NEW}")
    assert b.people()[NEW]["allowed_by"] == "admin" and b.people()[NEW]["id"] is None
    error(b.client.delete(f"{PEOPLE}/{row}"), 409, "set_by_operator")
    assert allowed_rows(b) == [NEW]


def test_a_person_added_in_the_app_is_no_admin(b: Browser) -> None:
    b.enter(ADMIN)
    b.client.post(PEOPLE, json={"email": NEW})
    b.enter(NEW)
    assert b.client.get("/api/me").json()["is_admin"] is False
    error(b.client.post("/api/admin/rebuild"), 403, "admin_only")


def test_a_changed_google_address_sees_the_invitation_to_the_new_one(b: Browser) -> None:
    old = "old@example.com"
    b.enter(ADMIN)
    pid = b.portfolio()
    b.client.post(PEOPLE, json={"email": old})
    b.enter(old)
    own = b.portfolio("Own")
    b.enter(ADMIN)
    b.invite(pid, NEW, "view")

    # The old address is still allowed; the account is the same one.
    assert b.sign_in("New@Example.com", sub=f"sub-{old}").headers["location"] == "/"
    assert b.client.get("/api/me").json()["email"] == NEW
    assert [p["id"] for p in b.client.get("/api/portfolios").json()] == [own]
    [mine] = b.client.get("/api/me/invitations").json()
    assert b.client.post(f"/api/me/invitations/{mine['id']}/accept").json()["id"] == pid
    theirs = b.client.cookies.get("__session")
    assert theirs is not None

    b.enter(ADMIN)
    listed = b.people()
    assert listed[NEW]["signed_in"] is True and listed[old]["signed_in"] is False
    assert b.client.delete(f"{PEOPLE}/{listed[NEW]['id']}").status_code == 204
    put_cookie(b.client, theirs)
    error(b.client.get("/api/me"), 401, "signed_out")
    failed_with(b.sign_in(NEW, sub=f"sub-{old}"), "not_invited")


def test_an_admins_changed_address_keeps_the_role(
    b: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    b.enter(ADMIN)
    b.client.post(PEOPLE, json={"email": NEW})
    for admins, email in ((ADMIN, ADMIN), (f"{ADMIN},{NEW}", NEW)):
        monkeypatch.setenv("TIK_ADMIN_EMAILS", admins)
        assert b.sign_in(NEW, sub=f"sub-{ADMIN}").headers["location"] == "/"
        me = b.client.get("/api/me").json()
        assert me["email"] == email and me["is_admin"] is True


def test_a_change_to_an_address_the_operator_lists_makes_an_admin(
    b: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    b.enter(MANAGER)
    assert b.client.get("/api/me").json()["is_admin"] is False
    monkeypatch.setenv("TIK_ADMIN_EMAILS", f"{ADMIN},{NEW}")
    assert b.sign_in(NEW, sub=f"sub-{MANAGER}").headers["location"] == "/"
    me = b.client.get("/api/me").json()
    assert me["email"] == NEW and me["is_admin"] is True


@pytest.mark.parametrize("sub", [None, "sub-other"])
def test_a_changed_address_never_takes_over_another_users(b: Browser, sub: str | None) -> None:
    b.enter(ADMIN)
    pid = b.portfolio()
    b.client.post(PEOPLE, json={"email": NEW})
    b.invite(pid, NEW)
    with db(b.client).sessions() as s:
        issuer = GOOGLE_ISSUER if sub else None
        s.add(User(email=NEW, name="other", oidc_issuer=issuer, oidc_sub=sub))
        s.commit()
    b.enter(MANAGER)
    assert b.sign_in(NEW, sub=f"sub-{MANAGER}").headers["location"] == "/"
    assert b.client.get("/api/me").json()["email"] == MANAGER
    assert b.client.get("/api/me/invitations").json() == []
    with db(b.client).sessions() as s:
        assert s.scalars(select(User.oidc_sub).where(User.email == NEW)).one() == sub


def test_only_an_admin_reads_or_changes_people(b: Browser) -> None:
    b.enter(ADMIN)
    b.client.post(PEOPLE, json={"email": NEW})
    row = b.people()[NEW]["id"]
    b.enter(MANAGER)
    b.invite(b.portfolio(), "waits@example.com")
    body = {"email": "waits@example.com"}
    for method, url in (
        ("GET", PEOPLE), ("POST", PEOPLE), ("DELETE", f"{PEOPLE}/{row}"), ("POST", APPROVE),
        ("POST", REFUSE),
    ):  # fmt: skip
        error(b.client.request(method, url, json=body), 403, "admin_only")
    assert allowed_rows(b) == [NEW] and invited(b) == ["waits@example.com"]


def test_an_unknown_sender_is_left_out(b: Browser) -> None:
    b.enter(MANAGER)
    b.invite(b.portfolio(), NEW)
    with db(b.client).sessions() as s:
        s.scalars(select(Invitation)).one().invited_by = None
        s.commit()
        assert people.is_waiting(s, get_settings().auth, " New@Example.com ")
    b.enter(ADMIN)
    assert b.requests() == [{"email": NEW, "asked_by": []}]


def test_locally_there_is_no_people_list() -> None:
    with TestClient(create_app()) as local:
        error(local.get(PEOPLE), 404, "not_found")
        error(local.post(PEOPLE, json={"email": NEW}), 404, "not_found")
        pid = local.post("/api/portfolios", json={"name": "Family"}).json()["id"]
        body = {"email": NEW, "role": "view"}
        assert local.post(f"/api/portfolios/{pid}/invitations", json=body).status_code == 204
        with db(local).sessions() as s:  # the local user is an admin, but lets nobody sign in
            assert s.scalars(select(AllowedPerson)).all() == []
