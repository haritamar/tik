"""An assistant connected to the demo (docs/plan/21, "Sign-in and access"): it reads the demo and
nothing else, says that the data is invented, and stays connected when the demo is built anew."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import func, select, update

from tik.config import get_settings
from tik.connector import calling, tools
from tik.connector.instructions import TEXTS
from tik.connector.oauth import Caller
from tik.connector.permissions import Permission
from tik.db.base import Base
from tik.db.enums import Role
from tik.db.models import Account, Connection, ErrorLog, Portfolio
from tik.demo import build

from ..demo.test_build import bank_only
from .connector import Assistant, challenge, refused
from .test_auth import db, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import a, b, documents, listed, pid  # noqa: F401 (fixtures)
from .test_people import ADMIN, MANAGER, NEW, Browser
from .test_routes import error

# Access control; on Postgres the figures are stored, and checked against fresh ones.
pytestmark = [pytest.mark.postgres, pytest.mark.stored_figures]

TODAY = date(2026, 11, 18)
READING = {
    "list_accounts": {}, "list_open_questions": {}, "list_missing": {}, "list_prepared": {},
    "get_summary": {}, "get_returns": {}, "get_costs": {}, "get_allocation": {},
    "list_transactions": {},
}  # fmt: skip
WRITING: dict[str, dict[str, Any]] = {
    "propose_answers": {"answers": [{
        "question_id": "quiet:1:2026-01-01", "answer": "quiet", "reason": "r", "source": "s",
    }]},
    "propose_property": {
        "name": "Flat", "country": "IL", "use": "rented", "first_value_kind": "purchase",
        "date": "2025-03-10", "amount": "100", "currency": "ILS", "reason": "r", "source": "s",
    },
    "propose_property_details": {"account_id": 1, "area_sqm": "80", "reason": "r", "source": "s"},
    "propose_value_correction": {
        "account_id": 1, "value_id": 1, "kind": "appraisal", "reason": "r", "source": "s",
    },
    "propose_account": {"institution": "clal", "name": "Fund", "reason": "r", "source": "s"},
    "suggest_security_facts": {"facts": [{
        "security_id": 1, "fact": "fee", "value": "0.2", "reason": "r",
        "link": "https://fund.example/fees",
    }]},
    "withdraw_suggestion": {"suggestion_id": "suggestion:1"},
    "update_account": {"account_id": 1, "name": "Mine now"},
    "stage_property_values": {"account_id": 1, "source": "an appraisal", "values": [{
        "date": "2025-03-10", "kind": "appraisal", "currency": "ILS", "amount": "100",
    }]},
    "stage_comparable_sales": {"account_id": 1, "source": "a list", "currency": "ILS", "sales": [
        {"date": "2025-03-10", "area_sqm": "80", "price": "1900000"}
    ] * 3},
    "stage_mortgage": {"account_id": 1, "source": "a notice", "notice": {
        "bank_account": "123456", "month": "2025-03", "figures": [
            {"name": "interest", "amount": "500", "source_text": "interest 500"},
            {"name": "fees", "amount": "0"},
        ]}},
    "send_file": {"file_name": "r.xlsx"},
    "fetch_report": {"account_id": 1},
    "stage_rows": {"account_id": 1, "source": "a letter", "rows": [{
        "date": "2025-03-10", "action": "deposit", "currency": "ILS", "amount": "100",
    }]},
}  # fmt: skip


@pytest.fixture(autouse=True)
def small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build, "generate", bank_only)


def build_demo(b: Browser) -> int:
    """Build it anew; its id, which differs each time."""
    build.build_demo(db(b.client).sessions, get_settings(), TODAY)
    with db(b.client).sessions() as s:
        return s.scalars(select(Portfolio.id).where(Portfolio.is_demo.is_(True))).one()


def own_account(b: Browser, portfolio_id: int) -> int:
    with db(b.client).sessions.begin() as s:
        account = Account(
            portfolio_id=portfolio_id, institution="kraken", display_name="Really theirs",
            account_kind="crypto", cash_model="inside", base_currency="USD",
        )  # fmt: skip
        s.add(account)
        s.flush()
        return account.id


def said(a: Assistant, tool: str, *, is_error: bool = False, **arguments: Any) -> dict[str, Any]:
    resp = a.call(tool, **arguments)
    assert resp.status_code == 200, resp.text
    found: dict[str, Any] = resp.json()["result"]
    assert found["isError"] is is_error, found
    return found


def accounts(a: Assistant) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = said(a, "list_accounts")["structuredContent"]["accounts"]
    return found


def test_the_consent_page_offers_the_demo_apart_also_to_someone_with_no_portfolio(
    a: Assistant,
) -> None:
    b = a.browser
    asked = b.client.get(f"/api/connector/requests/{a.key()}").json()
    assert asked["demo"] is None  # there is none
    key = a.key()
    resp = b.client.post(
        f"/api/connector/requests/{key}/agree", json={"portfolio_id": None, "allow": []}
    )
    error(resp, 404, "portfolio_not_found")
    demo = build_demo(b)
    b.enter(ADMIN)
    b.invite(b.portfolio("Other"), NEW)
    b.enter(NEW)
    asked = b.client.get(f"/api/connector/requests/{a.key()}").json()
    assert asked["portfolios"] == [] and asked["demo"] == ["read", "details"]
    # Never by its id, and nothing that writes, whoever asks: an admin too.
    for email in (NEW, ADMIN):
        b.enter(email)
        url = f"/api/connector/requests/{a.key()}/agree"
        resp = b.client.post(url, json={"portfolio_id": demo, "allow": []})
        error(resp, 404, "portfolio_not_found")
        for permission in ("prepare", "settings"):
            resp = b.client.post(url, json={"portfolio_id": None, "allow": [permission]})
            error(resp, 422, "not_offered")
        # Which one is meant is always said.
        assert b.client.post(url, json={"allow": []}).status_code == 422
        a.connect(None, "details")
        assert accounts(a)


def test_a_connection_outlives_a_build(a: Assistant) -> None:
    b = a.browser
    first = build_demo(b)
    a.connect(None, "details")
    ids = {x["id"] for x in accounts(a)}
    [row] = listed(b)
    assert (row["portfolio_id"], row["portfolio_name"], row["has_other_members"]) == (
        None, None, False,
    )  # fmt: skip
    waiting = a.agree(None, renew=row["id"])  # a code that waits outlives it too
    second = build_demo(b)
    assert second != first
    after = {x["id"] for x in accounts(a)}
    assert after and after.isdisjoint(ids)
    assert said(a, "get_returns")["structuredContent"]["returns"]
    assert a.renew().status_code == 200 and {x["id"] for x in accounts(a)} == after
    assert [c["id"] for c in listed(b)] == [row["id"]]
    assert a.exchange(waiting).status_code == 200
    assert {x["id"] for x in accounts(a)} == after
    assert a.call("get_returns").status_code == 403  # the new consent was without full details
    [row] = listed(b)
    assert row["allowed"] == ["read"]
    assert b.client.delete(f"/api/connector/connections/{row['id']}").status_code == 204
    assert not a.works()


def test_while_there_is_no_demo_it_opens_nothing_and_can_be_disconnected(a: Assistant) -> None:
    b = a.browser
    build_demo(b)
    a.connect(None)
    with db(b.client).sessions.begin() as s:
        s.execute(update(Portfolio).where(Portfolio.is_demo.is_(True)).values(is_demo=False))
    assert not a.works()
    refused(a.renew(), "invalid_grant")
    [row] = listed(b)
    assert b.client.delete(f"/api/connector/connections/{row['id']}").status_code == 204
    assert listed(b) == []


@pytest.mark.parametrize("who", [MANAGER, ADMIN])
def test_every_answer_is_the_demos_and_says_so(a: Assistant, who: str) -> None:
    """Also for an admin and for the manager of a real portfolio, whose ids answer as any that
    don't exist."""
    b = a.browser
    b.enter(who)
    mine = pid(b) if who == MANAGER else b.portfolio("Boss")
    theirs = own_account(b, mine)
    demo = build_demo(b)
    a.connect(None, "details")
    with db(b.client).sessions() as s:
        of_demo = set(s.scalars(select(Account.id).where(Account.portfolio_id == demo)))
    assert {x["id"] for x in accounts(a)} == of_demo and theirs not in of_demo
    assert {t.name for t in tools.TOOLS} == {"get_instructions", *READING, *WRITING}
    answers = [said(a, name, **given) for name, given in READING.items()]
    answers += [said(a, "get_instructions", about=about) for about in TEXTS]
    for found in answers:
        assert found["structuredContent"]["invented"] == calling.INVENTED
        [content] = found["content"]
        assert content["text"].startswith(calling.INVENTED)
        assert "Really theirs" not in str(found)
    for tool in ("get_returns", "list_transactions"):
        unknown = said(a, tool, is_error=True, account_id=10**6)["content"][0]["text"]
        real = said(a, tool, is_error=True, account_id=theirs)["content"][0]["text"]
        assert real.replace(str(theirs), "") == unknown.replace(str(10**6), "")
        assert calling.INVENTED in real


def test_a_real_connection_never_reaches_the_demo(a: Assistant) -> None:
    b = a.browser
    mine = own_account(b, pid(b))
    demo = build_demo(b)
    a.connect(pid(b), "details")
    assert [x["id"] for x in accounts(a)] == [mine]
    for name, given in READING.items():
        found = said(a, name, **given)
        assert "invented" not in found["structuredContent"]
        assert calling.INVENTED not in found["content"][0]["text"]
    with db(b.client).sessions() as s:
        of_demo = s.scalars(select(Account.id).where(Account.portfolio_id == demo)).first()
    said(a, "list_transactions", is_error=True, account_id=of_demo)
    # A row that names the demo by its id opens nothing.
    with db(b.client).sessions.begin() as s:
        s.execute(update(Connection).values(portfolio_id=demo))
    assert not a.works()


def test_nothing_writes_in_the_demo(a: Assistant) -> None:
    b = a.browser
    build_demo(b)
    a.connect(None)
    with db(b.client).sessions.begin() as s:  # as if one had been granted
        s.execute(update(Connection).values(allowed="read details prepare settings"))

    def counts() -> dict[str, int]:
        with db(b.client).sessions() as s:
            return {
                t.name: s.scalar(select(func.count()).select_from(t)) or 0
                for t in Base.metadata.sorted_tables
            }

    before = counts()
    for name, given in WRITING.items():
        text = said(a, name, is_error=True, **given)["content"][0]["text"]
        assert text.endswith(f"{calling.INVENTED} {tools.NOT_IN_DEMO}")
    assert counts() == before


def test_without_full_details_it_asks_for_them(a: Assistant) -> None:
    b = a.browser
    build_demo(b)
    a.connect(None)
    resp = a.call("get_returns")
    assert resp.status_code == 403
    assert challenge(resp)["scope"] == "read details"
    assert {x["number"] for x in accounts(a)} == {None}


@pytest.mark.parametrize("how", ["answers", "fails", "refuses"])
def test_a_demo_replaced_during_a_call_answers_nothing_of_it(a: Assistant, how: str) -> None:
    b = a.browser
    old = build_demo(b)

    def run() -> Any:
        build_demo(b)
        if how == "fails":
            raise LookupError("half of it is gone")
        if how == "refuses":
            raise ToolError("no such account")
        return calling.answer(calling.ToolAnswer(), "half of it")

    tool = tools.ConnectorTool("slow", "Slow", "A test's tool.", Permission.READ, run)
    who = Caller(1, 1, old, Role.VIEW, frozenset({Permission.READ}), "x", demo=True)
    token = calling.current.set(calling.Calling(who, db(b.client), get_settings()))
    try:
        with pytest.raises(ToolError) as refusal:
            tools.checked(tool)()
    finally:
        calling.current.reset(token)
    assert str(refusal.value) == f"{calling.INVENTED} {tools.REBUILT}"
    with db(b.client).sessions() as s:
        assert s.scalar(select(func.count()).select_from(ErrorLog)) == 0


def test_an_error_in_the_demo_is_logged_also_when_the_database_fails_again(
    a: Assistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    b = a.browser
    demo = build_demo(b)

    def fail(*_: Any) -> Any:
        raise RuntimeError("the database is away")

    monkeypatch.setattr(tools, "demo_portfolio", fail)
    caplog.set_level("INFO", logger="tik.connector.tools")
    tool = tools.ConnectorTool("slow", "Slow", "A test's tool.", Permission.READ, fail)
    who = Caller(1, 1, demo, Role.VIEW, frozenset({Permission.READ}), "x", demo=True)
    token = calling.current.set(calling.Calling(who, db(b.client), get_settings()))
    try:
        with pytest.raises(ToolError) as refusal:
            tools.checked(tool)()
    finally:
        calling.current.reset(token)
    said = "Something went wrong in tik. Try again later."
    assert str(refusal.value) == f"{calling.INVENTED} {said}"
    assert caplog.messages[-1] == "connector: slow, connection 1: error"
    with db(b.client).sessions() as s:
        assert s.scalar(select(func.count()).select_from(ErrorLog)) == 1


def test_what_is_missing_in_the_demo_is_nothing_to_add(a: Assistant) -> None:
    build_demo(a.browser)
    a.connect(None)
    found = said(a, "list_missing")
    text = found["content"][0]["text"]
    assert found["structuredContent"]["missing"] and "nothing can be added to the demo" in text
    assert "The person adds files" not in text


def test_signing_out_everywhere_ends_it(a: Assistant) -> None:
    b = a.browser
    build_demo(b)
    a.connect(None)
    assert a.works()
    assert b.client.post("/api/auth/logout-all").status_code == 204
    assert not a.works()


def test_nothing_goes_to_the_error_log(a: Assistant) -> None:
    b = a.browser
    build_demo(b)
    a.connect(None, "details")
    for name, given in READING.items():
        said(a, name, **given)
    with db(b.client).sessions() as s:
        assert s.scalar(select(func.count()).select_from(ErrorLog)) == 0
