"""The demo portfolio (#47): every signed-in user may open it and nobody may change it, whoever they
are; it stands in for nobody's own portfolio and opens no other."""

# ruff: noqa: F811  (fixtures imported from test_auth)
from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from tik import access
from tik.api.main import create_app
from tik.cli import main
from tik.db.base import Base
from tik.db.enums import Role, TransactionType
from tik.db.models import ErrorLog, Feedback, Membership, Portfolio, Security, User

from ..analytics.helpers import Book
from ..test_same_fund import build
from .test_access import change_routes, filled
from .test_auth import EMAIL, FakeProvider, client, db, fake, hosted, sign_in  # noqa: F401
from .test_routes import error
from .test_same_fund import answer
from .test_same_fund import shared as shared_fund

pytestmark = pytest.mark.postgres  # access control

BOSS = "boss@example.com"


def add_demo(client: TestClient) -> int:
    """A demo holding one security nobody else does, of unknown currency."""
    with db(client).sessions() as session:
        b = Book(session)
        b.portfolio.name, b.portfolio.is_demo = "Demo", True
        sec = b.security("5555555", {})
        b.add(b.account, sec, date(2025, 1, 10), TransactionType.BUY, "10", "-1000")
        sec.currency = sec.currency_source = None
        session.commit()
        return b.portfolio.id


def add_portfolio(client: TestClient, name: str, email: str | None = None) -> int:
    with db(client).sessions() as session:
        portfolio = Portfolio(name=name)
        session.add(portfolio)
        session.flush()
        if email is not None:
            uid = session.scalars(select(User.id).where(User.email == email)).one()
            session.add(Membership(user_id=uid, portfolio_id=portfolio.id, role=Role.MANAGE))
        session.commit()
        return portfolio.id


def enter(client: TestClient, fake: FakeProvider, email: str) -> None:
    fake.claims = {"sub": f"sub-{email}", "email": email}
    sign_in(client, fake)


def head(portfolio_id: int) -> dict[str, str]:
    return {"X-Tik-Portfolio": str(portfolio_id)}


@pytest.fixture
def local() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def test_everyone_who_is_signed_in_sees_the_demo_last(
    client: TestClient, fake: FakeProvider
) -> None:
    demo = add_demo(client)
    error(client.get("/api/accounts", headers=head(demo)), 401, "signed_out")
    for email in (EMAIL, BOSS):
        enter(client, fake, email)
        own = add_portfolio(client, "Mine", email)
        found = client.get("/api/portfolios").json()
        assert [(p["id"], p["role"], p["is_demo"]) for p in found] == [
            (own, "manage", False),
            (demo, "view", True),
        ]
        assert len(client.get("/api/accounts", headers=head(demo)).json()) == 1
        assert client.get(f"/api/portfolios/{demo}/members").json() == []


def test_the_demo_is_nobodys_own_portfolio(client: TestClient, fake: FakeProvider) -> None:
    demo = add_demo(client)
    enter(client, fake, EMAIL)
    assert [p["id"] for p in client.get("/api/portfolios").json()] == [demo]
    error(client.get("/api/accounts"), 409, "no_portfolio")
    add_portfolio(client, "Mine", EMAIL)
    assert client.get("/api/accounts").json() == []  # one of their own: no header, and not the demo
    # Its name is free.
    assert client.post("/api/portfolios", json={"name": "Demo"}).status_code == 201


def test_the_demo_opens_no_other_portfolio(client: TestClient, fake: FakeProvider) -> None:
    demo, theirs = add_demo(client), add_portfolio(client, "Theirs")
    enter(client, fake, EMAIL)
    with db(client).sessions() as session:
        hidden = Portfolio(name="Demo", hidden_since=datetime.now(UTC))
        session.add(hidden)
        session.commit()
        hidden_id = hidden.id
    for closed in (theirs, hidden_id):
        error(client.get("/api/accounts", headers=head(closed)), 404, "portfolio_not_found")
        both = client.get(f"/api/portfolios/{closed}/members", headers=head(demo))
        error(both, 404, "portfolio_not_found")
    assert [p["id"] for p in client.get("/api/portfolios").json()] == [demo]
    with db(client).sessions() as session:
        session.get_one(Portfolio, demo).is_demo = False
        session.commit()
    error(client.get("/api/accounts", headers=head(demo)), 404, "portfolio_not_found")


def counts(client: TestClient) -> dict[str, int | None]:
    with db(client).sessions() as session:
        return {
            t.name: session.scalar(select(func.count()).select_from(t))
            for t in Base.metadata.sorted_tables
        }


def refused_everywhere(client: TestClient, demo: int) -> None:
    before = counts(client)
    routes = change_routes(client)
    assert len(routes) >= 40
    for method, template in routes:
        if template.startswith("/api/people"):  # who may sign in: about no portfolio at all
            continue
        resp = client.request(method, filled(template, demo), headers=head(demo), json={})
        assert resp.status_code == 403, f"{method} {template}: {resp.status_code}"
        assert resp.json()["code"] in ("forbidden", "admin_only")
    assert counts(client) == before


def test_the_local_user_changes_nothing_in_the_demo(local: TestClient) -> None:
    demo = add_demo(local)
    assert [(p["id"], p["role"]) for p in local.get("/api/portfolios").json()] == [(demo, "view")]
    refused_everywhere(local, demo)


@pytest.mark.parametrize("email", [EMAIL, BOSS])
def test_nobody_signed_in_changes_anything_in_the_demo(
    client: TestClient, fake: FakeProvider, email: str
) -> None:
    demo = add_demo(client)
    enter(client, fake, email)
    refused_everywhere(client, demo)
    # Not even with a manager's row, which nothing in tik makes.
    with db(client).sessions() as session:
        uid = session.scalars(select(User.id).where(User.email == email)).one()
        session.add(Membership(user_id=uid, portfolio_id=demo, role=Role.MANAGE))
        session.commit()
    refused_everywhere(client, demo)
    assert [p["id"] for p in client.get("/api/portfolios").json()] == [demo]


def test_an_admin_is_asked_about_no_shared_fund_in_the_demo(
    client: TestClient, fake: FakeProvider
) -> None:
    """The pair is other portfolios': asked in the admin's own, never in the demo."""
    fund, _ = shared_fund(client)
    demo = add_demo(client)
    enter(client, fake, BOSS)
    own = add_portfolio(client, "Mine", BOSS)
    url = "/api/health/same-funds"
    assert len(client.get(url, headers=head(own)).json()) == 1
    assert client.get(url, headers=head(demo)).json() == []
    counted = client.get("/api/health/open-counts", headers=head(demo)).json()
    assert counted["questions"] == 0
    error(answer(client, fund, True, head(demo)), 403, "forbidden")
    with db(client).sessions() as session:
        assert session.get(Security, fund.d.id) is not None


def test_a_fund_pair_only_the_demo_holds_is_asked_of_nobody(local: TestClient) -> None:
    with db(local).sessions() as session:
        fund = build(session)
        fund.portfolio.is_demo = True
        demo = fund.portfolio.id
        session.commit()
    own = add_portfolio(local, "Mine")
    for portfolio_id in (demo, own):
        assert local.get("/api/health/same-funds", headers=head(portfolio_id)).json() == []


def test_the_admins_lists_leave_out_what_only_the_demo_holds(local: TestClient) -> None:
    demo = add_demo(local)
    own = add_portfolio(local, "Mine")
    assert local.get("/api/admin/currency-questions").json() == []
    assert local.get("/api/admin/security-questions").json() == []
    with db(local).sessions() as session:
        (sid,) = session.scalars(select(Security.id)).all()
    url = f"/api/admin/currency-questions/{sid}"
    error(local.post(url, headers=head(demo), json={"currency": "USD"}), 403, "forbidden")
    with db(local).sessions() as session:  # replaced while the admin's tab still shows it
        replaced = session.get_one(Portfolio, demo)
        replaced.is_demo, replaced.hidden_since = False, datetime.now(UTC)
        session.commit()
    error(local.post(url, headers=head(demo), json={"currency": "USD"}), 403, "forbidden")
    assert local.post(url, headers=head(own), json={"currency": "USD"}).status_code == 204


def test_feedback_and_errors_from_the_demo_say_so(
    local: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    demo, own = add_demo(local), add_portfolio(local, "Mine")

    def send(portfolio_id: int | None, **params: str) -> None:
        body: dict[str, Any] = {"note": "a note", "params": params}
        if portfolio_id is not None:
            body["portfolio_id"] = portfolio_id
        assert local.post("/api/feedback", json=body).status_code == 201

    send(demo)
    send(own, demo="1")  # the sender can't say it
    send(None)
    crash = {"type": "TypeError", "path": "page", "route": "/"}
    for portfolio_id in (demo, own):
        sent = local.post("/api/errors/client", json=crash, headers=head(portfolio_id))
        assert sent.status_code == 204
    with db(local).sessions() as session:
        params = session.scalars(select(Feedback.params).order_by(Feedback.id)).all()
        assert params == [{"demo": 1}, {}, {}]
        rows = session.scalars(select(ErrorLog).order_by(ErrorLog.id)).all()
        assert [(r.context or {}).get("demo") for r in rows] == [True, None]
        assert all((r.context or {})["path"] == "page" for r in rows)
    capsys.readouterr()
    assert main(["feedback", "list"]) == 0
    marked = [" demo" in line for line in capsys.readouterr().out.splitlines()]
    assert marked == [True, False, False, True, False]


def test_the_module_finds_the_demo(client: TestClient) -> None:
    demo = add_demo(client)
    with db(client).sessions() as session:
        user = access.local_user(session)
        assert access.role_in(session, user, demo) is Role.VIEW
        assert access.portfolios(session, user) == []
        assert not access.still_manages(session, user, session.get_one(Portfolio, demo))
        session.get_one(Portfolio, demo).hidden_since = datetime.now(UTC)
        session.flush()
        assert (
            access.demo_portfolio(session) is None and access.role_in(session, user, demo) is None
        )
