"""Users, memberships and roles: who may open and change which portfolio."""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError

from tik import access
from tik.api.main import create_app
from tik.config import GOOGLE_ISSUER
from tik.db.enums import Locale, Role
from tik.db.models import LOCAL_USER_EMAIL, Membership, Portfolio, User

from .test_routes import database, error

pytestmark = pytest.mark.postgres  # access control

CHANGES = {"POST", "PATCH", "PUT", "DELETE"}


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def two(client: TestClient) -> dict[str, int]:
    """Two portfolios made locally, each with an account."""
    ids = {}
    for name in ("Dana", "Noa"):
        ids[name] = client.post("/api/portfolios", json={"name": name}).json()["id"]
        client.post("/api/accounts", headers={"X-Tik-Portfolio": str(ids[name])},
                    json={"institution": "kraken", "display_name": f"{name} coins"})  # fmt: skip
    return ids


def as_user(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, email: str, roles: dict[int, Role]
) -> User:
    """Sign in (in effect) as a non-local user with these memberships."""
    with database(client).sessions() as session:
        user = User(email=email, name=email, oidc_issuer=GOOGLE_ISSUER, oidc_sub=f"sub-{email}")
        session.add(user)
        session.flush()
        for portfolio_id, role in roles.items():
            session.add(Membership(user_id=user.id, portfolio_id=portfolio_id, role=role))
        session.commit()
        user_id = user.id

    def identify(session: object, _request: object = None) -> User:
        found = session.get(User, user_id)  # type: ignore[attr-defined]
        assert isinstance(found, User)
        return found

    monkeypatch.setattr("tik.api.deps.identify", identify)
    return user


def change_routes(client: TestClient) -> list[tuple[str, str]]:
    """Every (method, path) that changes data, from the API schema, except creating a portfolio
    changing one's own name or language, and sending feedback (anyone may)."""
    paths = client.app.openapi()["paths"]  # type: ignore[attr-defined]
    found = [
        (method.upper(), path)
        for path, ops in paths.items()
        for method in ops
        if method.upper() in CHANGES
    ]
    anyone = {("POST", "/api/portfolios"), ("PATCH", "/api/me"), ("POST", "/api/auth/logout")}
    anyone |= {("POST", "/api/auth/logout-all")}  # only ever the caller's own sessions
    # A person's own AI assistants: a viewer connects one too (tests/api/test_connector.py).
    anyone |= {(m, p) for m, p in found if p.startswith("/api/connector/")}
    # Feedback is open to viewers too, and only ever about the caller's own items.
    # So is reporting a screen crash (type, path and route only).
    anyone |= {
        ("POST", "/api/feedback"),
        # Saves nothing (test_property_trial.py: a viewer may, someone else may not).
        ("POST", "/api/properties/{account_id}/trial"),
        ("DELETE", "/api/feedback/{feedback_id}"),
        ("POST", "/api/errors/client"),
        # A user's own API keys (only ever the caller's).
        ("PUT", "/api/me/keys/{kind}"),
        ("DELETE", "/api/me/keys/{kind}"),
        # Invitations addressed to the caller (test_invitations.py).
        ("POST", "/api/me/invitations/{invitation_id}/accept"),
        ("DELETE", "/api/me/invitations/{invitation_id}"),
        # The caller's own devices (test_notifications.py).
        ("POST", "/api/notifications/device"),
        ("POST", "/api/notifications/device/kind"),
        ("POST", "/api/notifications/device/status"),
        ("POST", "/api/notifications/device/remove"),
    }
    return [r for r in found if r not in anyone]


def filled(template: str, portfolio_id: int) -> str:
    """The route's path with a value for each of its parameters."""
    return template.format(
        portfolio_id=portfolio_id, account_id=1, import_id=1, security_id=1, tag_id=1, out_id=1,
        file_id=1, quiet_id=1, change_id=1, error_id=1, user_id=1, person_id=1, invitation_id=1,
        claim_id=1, source="kraken", key="k", day="2025-01-01", value_id=1, proposal_id=1,
        suggestion_id=1,
    )  # fmt: skip


def test_the_migration_adds_the_local_user(client: TestClient) -> None:
    with database(client).sessions() as session:
        user = access.local_user(session)
        assert user.id is not None and user.is_local and user.email == LOCAL_USER_EMAIL
        assert user.oidc_sub is None
        # The local user can never carry a provider's account.
        user.oidc_issuer, user.oidc_sub = GOOGLE_ISSUER, "sub-1"
        with pytest.raises(IntegrityError):
            session.commit()


def test_the_local_user_manages_every_portfolio(client: TestClient, two: dict[str, int]) -> None:
    listed = client.get("/api/portfolios").json()
    assert [(o["name"], o["role"]) for o in listed] == [("Dana", "manage"), ("Noa", "manage")]
    with database(client).sessions() as session:
        # No membership rows: its access is implicit.
        assert session.scalars(select(Membership)).all() == []


def test_a_member_sees_only_their_portfolios(
    client: TestClient, two: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "noa@example.com", {two["Noa"]: Role.VIEW})
    assert client.get("/api/portfolios").json() == [
        {"id": two["Noa"], "name": "Noa", "locale": "he", "role": "view", "is_demo": False}
    ]
    # One portfolio: no header needed.
    assert [a["display_name"] for a in client.get("/api/accounts").json()] == ["Noa coins"]
    # Someone else's portfolio answers like one that doesn't exist.
    theirs = client.get("/api/accounts", headers={"X-Tik-Portfolio": str(two["Dana"])})
    missing = client.get("/api/accounts", headers={"X-Tik-Portfolio": "999"})
    error(theirs, 404, "portfolio_not_found")
    error(missing, 404, "portfolio_not_found")
    error(client.patch(f"/api/portfolios/{two['Dana']}", json={}), 404, "portfolio_not_found")


def test_a_user_with_no_portfolio(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    client.post("/api/portfolios", json={"name": "Dana"})
    as_user(client, monkeypatch, "new@example.com", {})
    assert client.get("/api/portfolios").json() == []
    error(client.get("/api/accounts"), 409, "no_portfolio")


def test_several_portfolios_need_the_header(
    client: TestClient, two: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "x@example.com", {two["Dana"]: Role.VIEW, two["Noa"]: Role.VIEW})
    error(client.get("/api/accounts"), 400, "portfolio_required")
    dana = client.get("/api/accounts", headers={"X-Tik-Portfolio": str(two["Dana"])}).json()
    assert [a["display_name"] for a in dana] == ["Dana coins"]


def test_a_viewer_reads_but_changes_nothing(
    client: TestClient, two: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "noa@example.com", {two["Noa"]: Role.VIEW})
    noa = {"X-Tik-Portfolio": str(two["Noa"])}
    assert client.get("/api/transactions", headers=noa).status_code == 200
    error(client.patch(f"/api/portfolios/{two['Noa']}", json={"name": "Mine"}), 403, "forbidden")
    with database(client).sessions() as session:
        assert session.get(Portfolio, two["Noa"]).name == "Noa"  # type: ignore[union-attr]


@pytest.mark.parametrize("header", [True, False], ids=["with header", "only portfolio"])
def test_a_viewer_is_refused_on_every_change(
    client: TestClient, two: dict[str, int], monkeypatch: pytest.MonkeyPatch, header: bool
) -> None:
    as_user(client, monkeypatch, "noa@example.com", {two["Noa"]: Role.VIEW})
    headers = {"X-Tik-Portfolio": str(two["Noa"])} if header else {}
    routes = change_routes(client)
    assert len(routes) >= 13  # a new route that changes data is covered automatically
    for method, template in routes:
        path = filled(template, two["Noa"])
        resp = client.request(method, path, headers=headers, json={})
        assert resp.status_code == 403, f"{method} {template}: {resp.status_code}"
        admin_only = template.startswith(
            ("/api/marketdata/refresh", "/api/admin/", "/api/people")
        ) or (
            template.startswith("/api/securities/")
            and not template.endswith(  # shared data
                ("/tags", "/suggestions", "/suggestions/{suggestion_id}")
            )
        )
        assert resp.json()["code"] == ("admin_only" if admin_only else "forbidden")
        if admin_only:  # refused before any portfolio is looked at: the answer says nothing of it
            continue
        # Naming someone else's portfolio answers as if it didn't exist, never "forbidden".
        theirs = filled(template, two["Dana"])
        resp = client.request(
            method, theirs, headers={"X-Tik-Portfolio": str(two["Dana"])}, json={}
        )
        assert resp.status_code == 404, f"{method} {template}: {resp.status_code}"
        assert resp.json()["code"] == "portfolio_not_found"


def test_the_local_user_and_their_language(client: TestClient) -> None:
    me = client.get("/api/me").json()
    assert me | {"id": 0} == {"id": 0, "email": LOCAL_USER_EMAIL, "name": "local",
                              "locale": "he", "is_local": True, "is_admin": True,
                              "direct_upload_max_bytes": None,
                              "connector_address": None}  # fmt: skip
    assert client.patch("/api/me", json={"locale": "en"}).json()["locale"] == "en"
    assert client.get("/api/me").json()["locale"] == "en"
    error(client.patch("/api/me", json={"locale": "fr"}), 422, "invalid_request")
    error(client.patch("/api/me", json={"name": " "}), 422, "invalid_request")
    assert client.patch("/api/me", json={}).json() | {"id": 0} == me | {"locale": "en", "id": 0}


def test_a_viewer_changes_their_own_language(
    client: TestClient, two: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    noa = as_user(client, monkeypatch, "noa@example.com", {two["Noa"]: Role.VIEW})
    me = client.get("/api/me").json()
    assert me == {"id": noa.id, "email": "noa@example.com", "name": "noa@example.com",
                  "locale": "he", "is_local": False, "is_admin": False,
                      "direct_upload_max_bytes": None, "connector_address": None}  # fmt: skip
    changed = client.patch("/api/me", json={"locale": "en", "name": " Noa "}).json()
    assert changed | {"id": 0} == me | {"id": 0, "locale": "en", "name": "Noa"}
    with database(client).sessions() as session:
        local = access.local_user(session)
        assert local.locale is Locale.HE  # only the signed-in user changed
        stored = session.get(User, noa.id)
        assert stored is not None and stored.locale is Locale.EN


def test_a_manager_member_changes_their_portfolio(
    client: TestClient, two: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "dana@example.com", {two["Dana"]: Role.MANAGE})
    renamed = client.patch(f"/api/portfolios/{two['Dana']}", json={"name": "Dana B"}).json()
    assert renamed == {"id": two["Dana"], "name": "Dana B", "locale": "he", "role": "manage",
                       "is_demo": False}  # fmt: skip
    resp = client.post("/api/accounts", json={"institution": "kraken", "display_name": "More"})
    assert resp.status_code == 201


def test_names_are_unique_per_user(
    client: TestClient, two: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "dana@example.com", {two["Dana"]: Role.MANAGE})
    # "Noa" belongs to a portfolio this user can't open: taking it reveals nothing.
    created = client.post("/api/portfolios", json={"name": "Noa"})
    assert created.status_code == 201 and created.json()["role"] == "manage"
    error(client.post("/api/portfolios", json={"name": "Noa"}), 409, "portfolio_exists")
    error(
        client.patch(f"/api/portfolios/{two['Dana']}", json={"name": "Noa"}),
        409,
        "portfolio_exists",
    )
    names = [o["name"] for o in client.get("/api/portfolios").json()]
    assert names == ["Dana", "Noa"]
    with database(client).sessions() as session:
        mine = session.scalars(
            select(Membership).where(Membership.portfolio_id == created.json()["id"])
        ).all()
        assert [(m.role, m.user_id) for m in mine] == [(Role.MANAGE, mine[0].user_id)]
        local = access.local_user(session)
        # The local user sees both portfolios named Noa: naming one is ambiguous.
        with pytest.raises(access.AmbiguousPortfolioError):
            access.find_portfolio(session, local, "Noa")
        assert access.find_portfolio(session, local, "Dana") is not None
        assert access.find_portfolio(session, local, "Nobody") is None


def test_one_name_can_be_taken_once_at_a_time(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A double click: two creations with one name, at the same moment, give one 409."""
    slow = access.name_taken

    def name_taken(*args: object, **kwargs: object) -> bool:
        taken = slow(*args, **kwargs)  # type: ignore[arg-type]
        time.sleep(0.2)  # widen the window between the check and the write
        return taken

    monkeypatch.setattr("tik.api.routes.portfolios.name_taken", name_taken)
    client.get("/api/portfolios")  # open the database first
    barrier = threading.Barrier(2)
    codes: list[int] = []

    def create() -> None:
        barrier.wait()
        codes.append(client.post("/api/portfolios", json={"name": "Dana"}).status_code)

    threads = [threading.Thread(target=create) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(codes) == [201, 409]
    assert [o["name"] for o in client.get("/api/portfolios").json()] == ["Dana"]


@pytest.mark.postgres_only
def test_one_name_once_across_processes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hosted, two processes serve (old#558): each has its own thread lock, so on Postgres the
    database's advisory lock keeps a double click from creating two portfolios with one name."""
    monkeypatch.setattr("tik.api.routes.portfolios._names", contextlib.nullcontext())
    test_one_name_can_be_taken_once_at_a_time(client, monkeypatch)


@pytest.mark.sqlite_only
def test_a_database_too_old_to_have_users(client: TestClient) -> None:
    client.get("/api/portfolios")  # open (and migrate) the database
    with database(client).sessions() as session:
        session.execute(text("DROP TABLE memberships"))
        session.execute(text("DROP TABLE users"))
        session.commit()
    error(client.get("/api/portfolios"), 409, "not_migrated")
    error(client.get("/api/accounts"), 409, "not_migrated")


@pytest.mark.sqlite_only
def test_a_database_too_old_for_a_column_of_users(client: TestClient) -> None:
    client.get("/api/portfolios")  # open (and migrate) the database
    with database(client).sessions() as session:
        session.execute(text("ALTER TABLE users DROP COLUMN session_version"))
        session.commit()
    error(client.get("/api/portfolios"), 409, "not_migrated")


def test_a_busy_database_is_not_too_old(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another connection holding the write lock (a CLI import) is not a missing table."""

    def locked(session: object) -> User:
        raise OperationalError("SELECT", {}, Exception("database is locked"))

    client.get("/api/portfolios")
    monkeypatch.setattr("tik.api.deps.local_user", locked)
    with pytest.raises(OperationalError, match="database is locked"):
        client.get("/api/portfolios")
