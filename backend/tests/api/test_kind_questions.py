"""What a security is, over the API (#36): the question on Data, its answers, who sees it."""

# ruff: noqa: F811  (fixtures imported from test_auth)
from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from tik import waiting
from tik.db.enums import Institution, KindSource, PriceUnit, Role, SecurityKind
from tik.db.models import Membership, Portfolio, Security, User

from ..test_same_fund import account, buy
from .test_auth import EMAIL, FakeProvider, client, db, fake, hosted  # noqa: F401
from .test_demo_access import BOSS, add_portfolio, enter, head, local  # noqa: F401
from .test_routes import error

pytestmark = pytest.mark.stored_figures

URL = "/api/health/kinds"


def hold(client: TestClient, portfolio_id: int, number: str = "1111111") -> int:
    with db(client).sessions() as s:
        found = s.query(Security).filter_by(tase_number=number).one_or_none()
        if found is None:
            found = Security(tase_number=number, name="Old paper", currency="ILS",
                             price_unit=PriceUnit.AGOROT, kind=SecurityKind.ETF)  # fmt: skip
            s.add(found)
            s.flush()
        buy(s, account(s, s.get_one(Portfolio, portfolio_id), Institution.OTSAR), found)
        s.commit()
        return found.id


def stored(client: TestClient, security_id: int) -> tuple[SecurityKind, KindSource | None]:
    with db(client).sessions() as s:
        security = s.get_one(Security, security_id)
        return security.kind, security.kind_source


def answer(client: TestClient, pid: int, security_id: int, kind: str = "bond") -> Any:
    return client.post(URL, headers=head(pid), json={"security_id": security_id, "kind": kind})


def undo(client: TestClient, pid: int, security_id: int) -> Any:
    return client.delete(f"{URL}/{security_id}", headers=head(pid))


def questions(client: TestClient, pid: int) -> int:
    counted = client.get("/api/health/open-counts", headers=head(pid)).json()["questions"]
    assert isinstance(counted, int)
    return counted


@pytest.mark.postgres  # locks the security
def test_it_is_asked_answered_and_taken_back(local: TestClient) -> None:
    pid = add_portfolio(local, "Mine")
    sid = hold(local, pid)
    (q,) = local.get(URL, headers=head(pid)).json()
    assert (q["security_id"], q["shared"], q["answer"]) == (sid, False, None)
    assert q["note"]["code"] == "what_kind"
    before = questions(local, pid)
    assert answer(local, pid, sid).status_code == 204
    assert stored(local, sid) == (SecurityKind.BOND, KindSource.MANUAL)
    (q,) = local.get(URL, headers=head(pid)).json()
    assert q["answer"] == "bond" and questions(local, pid) == before - 1
    error(answer(local, pid, sid, "stock"), 409, "question_closed")
    assert undo(local, pid, sid).status_code == 204
    assert stored(local, sid) == (SecurityKind.ETF, None)
    error(undo(local, pid, sid), 409, "question_closed")
    for body in ({"security_id": sid, "kind": "cash"}, {"security_id": 0, "kind": "bond"}):
        error(local.post(URL, headers=head(pid), json=body), 422, "invalid_request")


def test_another_portfolios_security_is_neither_shown_nor_answered(
    client: TestClient, fake: FakeProvider
) -> None:
    enter(client, fake, EMAIL)
    mine, theirs = add_portfolio(client, "Mine", EMAIL), add_portfolio(client, "Theirs")
    sid = hold(client, theirs)
    assert client.get(URL, headers=head(mine)).json() == []
    error(answer(client, mine, sid), 409, "question_closed")
    error(undo(client, mine, sid), 409, "question_closed")
    # As for a security that doesn't exist: nothing says that another portfolio has it.
    assert answer(client, mine, sid).json() == answer(client, mine, 99999).json()
    error(client.get(URL, headers=head(theirs)), 404, "portfolio_not_found")
    error(answer(client, theirs, sid), 404, "portfolio_not_found")
    error(undo(client, theirs, sid), 404, "portfolio_not_found")
    assert stored(client, sid) == (SecurityKind.ETF, None)


def test_one_others_hold_is_asked_of_an_admin_who_has_it(
    client: TestClient, fake: FakeProvider
) -> None:
    enter(client, fake, EMAIL)
    mine, theirs = add_portfolio(client, "Mine", EMAIL), add_portfolio(client, "Theirs")
    sid = hold(client, mine)
    hold(client, theirs)
    assert client.get(URL, headers=head(mine)).json() == []
    error(answer(client, mine, sid), 409, "question_closed")
    enter(client, fake, BOSS)
    other = add_portfolio(client, "Boss's", BOSS)
    # The admin's portfolio doesn't hold it, so it isn't asked there, nor told of.
    assert client.get(URL, headers=head(other)).json() == []
    error(answer(client, other, sid), 409, "question_closed")
    with db(client).sessions() as s:
        assert waiting.admin_kinds(s, [other]) == []
        uid = s.query(User.id).filter_by(email=BOSS).scalar()
        s.add(Membership(user_id=uid, portfolio_id=mine, role=Role.VIEW))
        s.commit()
        assert [w.key for w in waiting.admin_kinds(s, [other, mine])] == [f"kind:{sid}"]
    (q,) = client.get(URL, headers=head(mine)).json()
    assert q["shared"] is True
    assert answer(client, mine, sid, "mutual_fund").status_code == 204  # a viewer, but an admin
    assert stored(client, sid) == (SecurityKind.MUTUAL_FUND, KindSource.MANUAL)
    assert undo(client, mine, sid).status_code == 204


def test_a_viewer_sees_it_and_cannot_answer(client: TestClient, fake: FakeProvider) -> None:
    enter(client, fake, EMAIL)
    pid = add_portfolio(client, "Mine", EMAIL)
    sid = hold(client, pid)
    with db(client).sessions() as s:
        s.query(Membership).one().role = Role.VIEW
        s.commit()
    assert len(client.get(URL, headers=head(pid)).json()) == 1
    error(answer(client, pid, sid), 403, "forbidden")
    error(undo(client, pid, sid), 403, "forbidden")
