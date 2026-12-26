"""What a security is, over the API (#36): the question on Data, its answers, who sees it."""

# ruff: noqa: F811  (fixtures imported from test_auth)
from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from tik import waiting
from tik.db.enums import Institution, KindSource, PriceUnit, Role, SecurityKind
from tik.db.models import Account, Import, ImportSecurity, Membership, Portfolio, Security, User
from tik.marketdata import fund_catalog
from tik.marketdata.fund_catalog import FundEntry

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


def answer(
    client: TestClient, pid: int, security_id: int, kind: str = "bond", replaces: str | None = None
) -> Any:
    body = {"security_id": security_id, "kind": kind, "replaces": replaces}
    return client.post(URL, headers=head(pid), json=body)


def questions(client: TestClient, pid: int) -> int:
    counted = client.get("/api/health/open-counts", headers=head(pid)).json()["questions"]
    assert isinstance(counted, int)
    return counted


@pytest.mark.postgres  # locks the security
def test_it_is_asked_answered_and_changed(local: TestClient) -> None:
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
    assert answer(local, pid, sid, "stock", "bond").status_code == 204
    assert stored(local, sid) == (SecurityKind.STOCK, KindSource.MANUAL)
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
    # As for a security that doesn't exist: nothing says that another portfolio has it.
    assert answer(client, mine, sid).json() == answer(client, mine, 99999).json()
    error(client.get(URL, headers=head(theirs)), 404, "portfolio_not_found")
    error(answer(client, theirs, sid), 404, "portfolio_not_found")
    assert stored(client, sid) == (SecurityKind.ETF, None)


def test_one_others_hold_is_asked_of_an_admin_in_any_portfolio(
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
    alone = hold(client, theirs, "2222222")  # one other portfolio's own: not the admin's
    # The admin's portfolio doesn't hold it: its name and number, and nothing else.
    (q,) = client.get(URL, headers=head(other)).json()
    assert q == {
        "security_id": sid, "shared": True, "answer": None, "holdings": None,
        "found": False,
        "note": {"code": "what_kind", "text": "What is Old paper (security number 1111111)?",
                 "params": {"security_name": "Old paper", "number": "1111111"}},
    }  # fmt: skip
    assert questions(client, other) == 1
    error(answer(client, other, alone), 409, "question_closed")
    with db(client).sessions() as s:
        assert [w.key for w in waiting.admin_questions(s)] == [f"kind:{sid}"]
        uid = s.query(User.id).filter_by(email=BOSS).scalar()
        s.add(Membership(user_id=uid, portfolio_id=mine, role=Role.VIEW))
        s.commit()
    assert answer(client, other, sid, "mutual_fund").status_code == 204
    assert stored(client, sid) == (SecurityKind.MUTUAL_FUND, KindSource.MANUAL)
    (q,) = client.get(URL, headers=head(other)).json()
    assert (q["answer"], q["holdings"]) == ("mutual_fund", None)  # its details are the holders'
    (q,) = client.get(URL, headers=head(mine)).json()
    assert q["shared"] is True and q["note"]["params"]["security_id"] == sid
    assert q["holdings"] is not None
    # A viewer, but an admin.
    assert answer(client, mine, sid, "bond", "mutual_fund").status_code == 204


def test_a_viewer_sees_it_and_cannot_answer(client: TestClient, fake: FakeProvider) -> None:
    enter(client, fake, EMAIL)
    pid = add_portfolio(client, "Mine", EMAIL)
    sid = hold(client, pid)
    with db(client).sessions() as s:
        s.query(Membership).one().role = Role.VIEW
        s.commit()
    assert len(client.get(URL, headers=head(pid)).json()) == 1
    error(answer(client, pid, sid), 403, "forbidden")


def test_an_answered_mutual_fund_says_what_it_holds(local: TestClient) -> None:
    """#280: under a "mutual fund" answer, what tik knows the fund holds, derived from what is
    stored (so also for an answer given before): nothing, then the figures typed in its fund
    details with their basis, and the user's own class. Never a question: the count stays."""
    pid = add_portfolio(local, "Mine")
    sid = hold(local, pid)
    (q,) = local.get(URL, headers=head(pid)).json()
    assert q["holdings"] is None  # open: nothing to say yet
    assert answer(local, pid, sid, "mutual_fund").status_code == 204
    before = questions(local, pid)
    (q,) = local.get(URL, headers=head(pid)).json()
    assert q["holdings"] == {"asset_class": None, "stocks": None, "bonds": None}
    fund = f"/api/securities/{sid}/fund"
    body = {"equity_exposure_pct": "30", "bond_exposure_pct": "70"}
    assert local.put(fund, headers=head(pid), json=body).status_code == 200
    (q,) = local.get(URL, headers=head(pid)).json()
    manual = {"basis": "manual", "estimated": False, "as_of": None, "detail": None}
    assert q["holdings"] == {"asset_class": None, "stocks": {"pct": "30", **manual},
                             "bonds": {"pct": "70", **manual}}  # fmt: skip
    tag = {"asset_class": "bonds"}
    put = local.put(f"/api/securities/{sid}/classification", headers=head(pid), json=tag)
    assert put.status_code == 200, put.text
    (q,) = local.get(URL, headers=head(pid)).json()
    assert q["holdings"]["asset_class"] == "bonds"
    assert questions(local, pid) == before
    assert answer(local, pid, sid, "money_market", "mutual_fund").status_code == 204
    assert stored(local, sid) == (SecurityKind.MONEY_MARKET, KindSource.MANUAL)
    (q,) = local.get(URL, headers=head(pid)).json()
    assert (q["answer"], q["holdings"]) == ("money_market", None)


def test_a_mutual_funds_card_reads_the_isin_its_own_portfolio_states(
    local: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#341: a fund without its own ISIN is looked up by the one the portfolio's reports state
    (#244), so its card shows its drawer's figure. Another portfolio that holds it and whose
    reports state none learns nothing, on either."""
    isin = "IE00AAAAAAA1"
    entry = FundEntry(number="7001", kind="foreign_etf", isin=isin,
                      classification="Foreign Shares-FX Geographical Stocks-Global")  # fmt: skip
    monkeypatch.setattr(
        fund_catalog, "foreign_etf_by_isin", lambda asked: entry if asked == isin else None
    )
    mine, theirs = add_portfolio(local, "Mine"), add_portfolio(local, "Theirs")
    sid = hold(local, mine)
    assert hold(local, theirs) == sid
    with db(local).sessions() as s:
        report = s.query(Import).join(Account).filter(Account.portfolio_id == mine).one()
        s.add(ImportSecurity(import_id=report.id, security_id=sid, key=isin, isin=isin,
                             price_unit=PriceUnit.AGOROT))  # fmt: skip
        s.commit()
        assert s.get_one(Security, sid).isin is None
    assert answer(local, mine, sid, "mutual_fund").status_code == 204

    def stocks(pid: int) -> Any:
        (q,) = local.get(URL, headers=head(pid)).json()
        drawer = local.get(f"/api/securities/{sid}/fund", headers=head(pid)).json()
        assert q["holdings"]["stocks"] == drawer["equity"]
        return q["holdings"]["stocks"]

    assert stocks(mine)["basis"] == "classification"
    assert stocks(theirs) is None


def test_a_bond_the_refresh_found_is_an_admins_only(client: TestClient, fake: FakeProvider) -> None:
    """#494: a manager doesn't see it and can't change it."""
    enter(client, fake, EMAIL)
    mine = add_portfolio(client, "Mine", EMAIL)
    sid = hold(client, mine)
    with db(client).sessions() as s:
        security = s.get_one(Security, sid)
        security.currency, security.found_bond = "USD", True
        security.kind, security.kind_source = SecurityKind.BOND, KindSource.CATALOG
        s.commit()
    assert client.get(URL, headers=head(mine)).json() == []
    error(answer(client, mine, sid, "stock", "bond"), 409, "question_closed")
    assert stored(client, sid) == (SecurityKind.BOND, KindSource.CATALOG)
