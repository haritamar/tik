"""Two entries of one fund bought abroad, over the API (old#495): the question on Data, its answers,
who sees it, and what Allocation shows after a yes. Rows are built straight in the database."""

# ruff: noqa: F811  (fixtures imported from test_auth)
from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.api.main import create_app
from tik.db.enums import Institution, PriceSource, PriceUnit, Role
from tik.db.models import Membership, Portfolio, Price, Security, SecurityPairAnswer, User

from ..test_same_fund import ISIN, Fund, account, build, buy
from .test_auth import EMAIL, FakeProvider, as_admin, client, db, fake, hosted, sign_in  # noqa: F401
from .test_routes import database, error

pytestmark = pytest.mark.stored_figures  # checked against fresh figures on Postgres (old#541)

URL = "/api/health/same-funds"
TODAY = date(2025, 6, 30)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tik.api.routes.datahealth.local_today", lambda: TODAY)


@pytest.fixture
def local() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def make(client: TestClient) -> Fund:
    with database(client).sessions() as session:
        fund = build(session)
        session.expunge_all()
        session.commit()
        return fund


def answer(
    client: TestClient, fund: Fund, same: bool, headers: dict[str, str] | None = None
) -> Any:
    body = {"survivor_id": fund.s.id, "duplicate_id": fund.d.id, "same": same}
    return client.post(URL, json=body, headers=headers)


@pytest.mark.postgres
def test_the_question_names_both_with_their_brokers_and_yes_joins_them(local: TestClient) -> None:
    fund = make(local)
    (q,) = local.get(URL).json()
    assert (q["survivor_id"], q["duplicate_id"], q["shared"]) == (fund.s.id, fund.d.id, False)
    assert q["note"]["code"] == "same_fund"
    assert q["note"]["params"] == {
        "security_id": fund.s.id, "security_name": "ABCD LN", "broker": "excellence",
        "other_id": fund.d.id, "other_name": "Example Index ETF", "other_broker": "ibkr",
    }  # fmt: skip
    assert answer(local, fund, True).status_code == 204
    assert local.get(URL).json() == []
    with database(local).sessions() as session:
        assert session.get(Security, fund.d.id) is None
        assert session.get_one(Security, fund.s.id).isin == ISIN
    error(answer(local, fund, True), 409, "question_closed")


def test_no_is_remembered_and_the_question_disappears(local: TestClient) -> None:
    fund = make(local)
    assert answer(local, fund, False).status_code == 204
    assert local.get(URL).json() == []
    with database(local).sessions() as session:
        assert session.get(Security, fund.d.id) is not None
        assert len(session.scalars(select(SecurityPairAnswer)).all()) == 1
    error(answer(local, fund, False), 409, "question_closed")


def test_a_pair_that_is_not_asked_is_refused(local: TestClient) -> None:
    fund = make(local)
    body = {"survivor_id": fund.d.id, "duplicate_id": fund.s.id, "same": True}  # the wrong way
    error(local.post(URL, json=body), 409, "question_closed")
    body = {"survivor_id": 99999, "duplicate_id": 99998, "same": True}
    error(local.post(URL, json=body), 409, "question_closed")
    error(local.post(URL, json={"survivor_id": 0, "duplicate_id": 1, "same": True}), 422,
          "invalid_request")  # fmt: skip


def test_allocation_shows_one_entry_after_a_yes(local: TestClient) -> None:
    """The "unclassified" card and the concentration read the holdings by security: two entries of
    one fund were two lines, and one after they are joined."""
    fund = make(local)
    with database(local).sessions() as session:
        for sec in (fund.s, fund.d):
            session.add(Price(security_id=sec.id, date=TODAY, source=PriceSource.MANUAL,
                              close=D(100), currency="USD", unit=PriceUnit.MAJOR))  # fmt: skip
        session.commit()

    def lines() -> list[dict[str, Any]]:
        resp = local.get("/api/analytics/allocation", params={"day": TODAY.isoformat(),
                                                              "currency": "USD"})  # fmt: skip
        assert resp.status_code == 200, resp.text
        found: list[dict[str, Any]] = [
            h for h in resp.json()["holdings"] if h["security_id"] is not None
        ]
        return found

    assert sorted(h["security_id"] for h in lines()) == sorted([fund.s.id, fund.d.id])
    assert answer(local, fund, True).status_code == 204
    after = lines()
    assert [h["security_id"] for h in after] == [fund.s.id, fund.s.id]  # one security, two accounts
    assert {h["account_id"] for h in after} == {fund.first.id, fund.second.id}
    assert sum(D(h["quantity"]) for h in after) == D(20)
    unclassified = {
        h["security_id"] for h in after if h["classes"][0]["asset_class"] == "unclassified"
    }
    assert len(unclassified) <= 1


# --- who is asked --------------------------------------------------------------------------------


def shared(client: TestClient) -> tuple[Fund, int]:
    """The fund in the first portfolio, and another portfolio with rows of its entry."""
    with db(client).sessions() as session:
        fund = build(session)
        other = Portfolio(name="Theirs")
        session.add(other)
        session.flush()
        buy(session, account(session, other, Institution.EXCELLENCE), fund.s)
        session.expunge_all()
        session.commit()
        return fund, other.id


def test_a_manager_is_not_asked_about_a_shared_pair_and_cannot_answer_it(
    client: TestClient, fake: FakeProvider
) -> None:
    fund, _ = shared(client)
    as_admin(client, fake, EMAIL)  # a manager of the first portfolio, not an admin
    mine = {"X-Tik-Portfolio": str(fund.portfolio.id)}
    assert client.get(URL, headers=mine).json() == []
    error(answer(client, fund, True, mine), 409, "question_closed")
    error(answer(client, fund, False, mine), 409, "question_closed")
    with db(client).sessions() as s:
        assert s.get(Security, fund.d.id) is not None
        assert s.scalars(select(SecurityPairAnswer)).all() == []


def test_an_admin_is_asked_and_yes_changes_it_for_everyone(
    client: TestClient, fake: FakeProvider
) -> None:
    fund, _ = shared(client)
    as_admin(client, fake, "boss@example.com")
    mine = {"X-Tik-Portfolio": str(fund.portfolio.id)}
    (q,) = client.get(URL, headers=mine).json()
    assert q["shared"] is True and q["survivor_id"] == fund.s.id
    assert answer(client, fund, True, mine).status_code == 204
    with db(client).sessions() as s:
        assert s.get(Security, fund.d.id) is None
        assert s.get_one(Security, fund.s.id).isin == ISIN


def test_another_portfolios_user_cannot_see_or_answer_it(
    client: TestClient, fake: FakeProvider
) -> None:
    fund, theirs = shared(client)
    fake.claims = {"sub": "sub-other", "email": EMAIL}
    sign_in(client, fake)
    with db(client).sessions() as s:
        uid = s.scalars(select(User.id).where(User.email == EMAIL)).one()
        s.add(Membership(user_id=uid, portfolio_id=theirs, role=Role.MANAGE))  # theirs only
        s.commit()
    own = {"X-Tik-Portfolio": str(theirs)}
    assert client.get(URL, headers=own).json() == []  # they hold only one entry
    error(answer(client, fund, True, own), 409, "question_closed")
    # Not their portfolio: the same answer as one that doesn't exist.
    first = {"X-Tik-Portfolio": str(fund.portfolio.id)}
    error(client.get(URL, headers=first), 404, "portfolio_not_found")
    error(answer(client, fund, True, first), 404, "portfolio_not_found")
    with db(client).sessions() as s:
        assert s.get(Security, fund.d.id) is not None


def test_a_viewer_cannot_answer(client: TestClient, fake: FakeProvider) -> None:
    with db(client).sessions() as session:
        fund = build(session)
        session.expunge_all()
        session.commit()
    fake.claims = {"sub": "sub-viewer", "email": EMAIL}
    sign_in(client, fake)
    with db(client).sessions() as s:
        uid = s.scalars(select(User.id).where(User.email == EMAIL)).one()
        s.add(Membership(user_id=uid, portfolio_id=fund.portfolio.id, role=Role.VIEW))
        s.commit()
    mine = {"X-Tik-Portfolio": str(fund.portfolio.id)}
    assert len(client.get(URL, headers=mine).json()) == 1
    error(answer(client, fund, True, mine), 403, "forbidden")


def test_an_admin_who_only_views_the_portfolio_still_answers_a_shared_pair(
    client: TestClient, fake: FakeProvider
) -> None:
    fund, _ = shared(client)
    fake.claims = {"sub": "sub-boss", "email": "boss@example.com"}
    sign_in(client, fake)
    with db(client).sessions() as s:
        uid = s.scalars(select(User.id).where(User.email == "boss@example.com")).one()
        s.add(Membership(user_id=uid, portfolio_id=fund.portfolio.id, role=Role.VIEW))
        s.commit()
    mine = {"X-Tik-Portfolio": str(fund.portfolio.id)}
    assert answer(client, fund, True, mine).status_code == 204
    with db(client).sessions() as s:
        assert s.get(Security, fund.d.id) is None


def test_an_admin_in_a_portfolio_without_the_pair_sees_no_brokers_and_no_links(
    client: TestClient, fake: FakeProvider
) -> None:
    shared(client)
    with db(client).sessions() as s:
        empty = Portfolio(name="Empty")
        s.add(empty)
        s.commit()
        empty_id = s.scalars(select(Portfolio.id).where(Portfolio.name == "Empty")).one()
    as_admin(client, fake, "boss@example.com")
    with db(client).sessions() as s:
        uid = s.scalars(select(User.id).where(User.email == "boss@example.com")).one()
        s.add(Membership(user_id=uid, portfolio_id=empty_id, role=Role.VIEW))
        s.commit()
    (q,) = client.get(URL, headers={"X-Tik-Portfolio": str(empty_id)}).json()
    assert q["shared"] is True
    assert q["note"]["params"] == {
        "security_name": "ABCD LN", "broker": "", "other_name": "Example Index ETF",
        "other_broker": "",
    }  # fmt: skip


def test_an_admin_viewing_the_portfolio_cannot_answer_its_own_unshared_pair(
    client: TestClient, fake: FakeProvider
) -> None:
    with db(client).sessions() as session:
        fund = build(session)
        session.expunge_all()
        session.commit()
    fake.claims = {"sub": "sub-boss", "email": "boss@example.com"}
    sign_in(client, fake)
    with db(client).sessions() as s:
        uid = s.scalars(select(User.id).where(User.email == "boss@example.com")).one()
        s.add(Membership(user_id=uid, portfolio_id=fund.portfolio.id, role=Role.VIEW))
        s.commit()
    error(answer(client, fund, True, {"X-Tik-Portfolio": str(fund.portfolio.id)}), 403, "forbidden")
