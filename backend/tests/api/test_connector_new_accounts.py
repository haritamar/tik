"""An assistant proposes an account that no file makes, and a person approves it (docs/plan/21, "A
new account"). Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

from threading import Thread
from typing import Any, get_args

import pytest
from sqlalchemy import select

from tik.accounts import alike
from tik.connector.new_accounts import INSTITUTIONS, At
from tik.db.base import Base
from tik.db.enums import Institution, Role
from tik.db.models import Account, Import, StagedTransaction
from tik.ingest.account_match import may_take_number
from tik.ingest.staging import ACCOUNT_DEFAULTS

from ..synthetic.make_synthetic import EXC_ACCOUNT
from .connector import Assistant
from .test_auth import db, error, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_connector_homes import refusal as refused
from .test_connector_homes import said, send
from .test_connector_rows import NUMBER, account, get, paid, prepared, ready  # noqa: F401
from .test_connector_rows import stage as stage_rows
from .test_imports import commit, staged, upload
from .test_proposals import approve, shown, statuses

pytestmark = pytest.mark.postgres  # access control and locks

FUND = {
    "institution": "spark", "name": "Study fund", "kind": "hishtalmut",
    "reason": "The letter is about it.", "source": "A letter from the fund",
}  # fmt: skip
# As `account` makes one: at Excellence, with NUMBER.
BROKER = {k: v for k, v in FUND.items() if k != "kind"} | {"institution": "excellence"}


def propose(a: Assistant, given: dict[str, Any] = FUND, **over: Any) -> tuple[dict[str, Any], str]:
    return said(a, "propose_account", **given | over)


def refusal(a: Assistant, given: dict[str, Any] = FUND, **over: Any) -> str:
    return refused(a, "propose_account", **given | over)


def accounts(a: Assistant) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = get(a, "/api/accounts")
    return found


def test_from_an_empty_portfolio_to_the_accounts_rows(ready: Assistant) -> None:
    a = ready
    assert "propose_account" in said(a, "list_accounts")[1]
    data, text = propose(a, number=" 77-20 ")
    assert (data["status"], data["maybe_the_same"]) == ("waiting", [])
    assert "nothing was changed" in text and data["approved_at"] in text and data["id"] in text
    assert "hishtalmut at Spark" in text and "No number" not in text
    assert accounts(a) == []
    [waits] = prepared(a)
    assert (waits["id"], waits["status"], waits["account"]) == (data["id"], "waiting", None)
    assert waits["what"] == 'a new account at Spark, "Study fund"'

    [p] = shown(a)
    assert p["mine"] is True and p["answer"]["answer"] == "new_account"
    assert p["new_account"] == {
        "institution": "spark", "name": "Study fund", "kind": "hishtalmut", "number": "77-20",
        "alike": [],
    }  # fmt: skip
    assert approve(a, p) == {"approved": [p["id"]], "not_approved": []}
    [made] = accounts(a)
    typed = a.browser.client.post("/api/accounts", json={
        "institution": "spark", "display_name": "Typed", "account_kind": "hishtalmut",
        "external_account_no": "5"}).json()  # fmt: skip
    own = {"id", "display_name", "external_account_no"}
    assert {k: v for k, v in made.items() if k not in own} == {
        k: v for k, v in typed.items() if k not in own
    }
    assert (made["display_name"], made["external_account_no"]) == ("Study fund", "77-20")

    [listed] = prepared(a)
    assert listed["status"] == "accepted"
    assert listed["account"] == {"id": made["id"], "name": "Study fund"}
    batch = stage_rows(a, made["id"], paid())[0]
    assert batch["account"] == listed["account"]


def test_proposing_changes_only_the_proposals(ready: Assistant) -> None:
    a = ready
    account(a)

    def stored() -> dict[str, list[str]]:
        skip = {"proposals", "analytics_cache", "connections", "connector_tokens", "users"}
        with db(a.browser.client).sessions() as s:
            return {t.name: sorted(map(repr, s.execute(select(t)).all()))
                    for t in Base.metadata.sorted_tables if t.name not in skip}  # fmt: skip

    before = stored()
    propose(a)
    assert stored() == before and len(shown(a)) == 1


def test_the_same_twice_waits_once_and_a_corrected_one_replaces_it(ready: Assistant) -> None:
    a = ready
    first = propose(a)[0]
    assert "No number was given" in first["says"]
    assert propose(a)[0] == first and statuses(a) == ["waiting"]
    second = propose(a, name=" STUDY  fund ", kind="gemel")[0]
    assert second["id"] != first["id"] and statuses(a) == ["ended", "waiting"]
    assert shown(a)[0]["new_account"]["kind"] == "gemel"
    propose(a, BROKER)  # the same name elsewhere is another account
    assert len(shown(a)) == 2


def test_one_of_the_same_name_is_asked_about(ready: Assistant) -> None:
    a = ready
    propose(a)
    approve(a, *shown(a))
    [made] = accounts(a)
    data, text = propose(a, name="study fund")
    assert data["maybe_the_same"] == [{"id": made["id"], "name": "Study fund"}]
    assert "Ask the person whether it is the same one" in text
    [p] = shown(a)
    assert p["new_account"]["alike"] == [{
        "account_id": made["id"], "name": "Study fund", "number": None, "same_name": True,
        "like_number": False, "taken": False,
    }]  # fmt: skip
    assert send(a, p)["not_approved"] == [{"id": p["id"], "code": "same_account"}]
    assert len(accounts(a)) == 1 and statuses(a) == ["approved", "waiting"]
    assert send(a, p, another=True)["approved"] == [p["id"]]
    assert len(accounts(a)) == 2


def test_two_of_one_number_approved_together_add_one(ready: Assistant) -> None:
    a = ready
    propose(a, number="77")
    propose(a, name="Another", number="77")
    first, second = shown(a)
    done = approve(a, first, second)
    assert done["approved"] == [first["id"]]
    assert done["not_approved"] == [{"id": second["id"], "code": "proposal_changed"}]
    [p] = shown(a)
    assert p["new_account"]["alike"][0]["taken"] is True
    assert send(a, p, another=True)["not_approved"] == [
        {"id": p["id"], "code": "account_number_taken"}
    ]
    assert len(accounts(a)) == 1 and statuses(a) == ["approved", "waiting"]


@pytest.mark.parametrize("sent", [NUMBER, NUMBER.replace("-", ""), NUMBER.partition("-")[2]])
def test_without_full_details_nothing_says_that_a_number_is_there(a: Assistant, sent: str) -> None:
    to = account(a)
    a.connect(pid(a.browser), "prepare")
    answers = []
    for number in (sent, "31-5550000"):
        data, text = propose(a, BROKER, number=number)
        [now] = [p for p in prepared(a) if p["status"] == "waiting"]
        text += now["what"]
        assert number not in text and "isn't said here" in text
        answers.append(
            (text.replace(data["id"], "ID"), data | {"id": "ID"}, now | {"id": "", "sent_at": ""})
        )
        if number == sent:  # the person is told
            [p] = shown(a)
            [like] = p["new_account"]["alike"]
            assert (like["account_id"], like["number"]) == (to, NUMBER)
            assert (like["like_number"], like["taken"]) == (True, sent == NUMBER)
            code = "account_number_taken" if sent == NUMBER else "same_account"
            assert send(a, p)["not_approved"] == [{"id": p["id"], "code": code}]
            assert [x["status"] for x in prepared(a)] == ["waiting"]
    assert answers[0] == answers[1]


def test_the_same_name_is_said_without_a_word_of_the_number(a: Assistant) -> None:
    account(a, name="Study fund")
    a.connect(pid(a.browser), "prepare")
    taken, free = (propose(a, BROKER, number=n) for n in (NUMBER, "31-5550000"))
    assert taken[0]["maybe_the_same"] == free[0]["maybe_the_same"] != []
    assert taken[1].replace(taken[0]["id"], "") == free[1].replace(free[0]["id"], "")


def test_with_full_details_a_taken_number_is_refused(a: Assistant) -> None:
    to = account(a)
    a.connect(pid(a.browser), "prepare", "details")
    assert f"Broker (account {to}) has this number already" in refusal(a, BROKER, number=NUMBER)
    assert statuses(a) == []
    data, text = propose(a, BROKER, number=NUMBER.replace("-", " "))
    assert data["maybe_the_same"] == [{"id": to, "name": "Broker"}]
    assert "a number like it" in text and "isn't said here" not in text
    assert propose(a, number=NUMBER)[0]["maybe_the_same"] == []  # at another institution


@pytest.mark.parametrize(
    ("one", "other", "like"),
    [
        ("12-345678", "12 345678", True),
        ("345678", "12-345678", True),  # without the branch
        ("12-345678", "345678", True),
        ("u123", "U123", True),
        ("678", "12-345678", False),  # too short to say
        ("12-345678", "12-345679", False),
        (None, "12-345678", False),
        ("12-345678", None, False),
        ("--", "-", False),
    ],
)
def test_which_numbers_are_alike(
    a: Assistant, one: str | None, other: str | None, like: bool
) -> None:
    account(a, external_account_no=other)
    with db(a.browser.client).sessions() as s:
        found = alike(
            s, pid(a.browser), institution=Institution.EXCELLENCE, name="Fund", number=one
        )
        assert [x.like_number for x in found] == ([True] if like else [])


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"kind": None}, "several kinds of account"),
        ({"institution": "otsar"}, "doesn't have that kind"),
        ({"institution": "manual"}, "institution"),
        ({"kind": "property"}, "kind"),
        ({"name": "  "}, "name is empty"),
        ({"number": "\u0000 "}, "isn't an account number"),
        ({"number": "12-•••"}, "isn't an account number"),
        ({"number": "1" * 65}, "number"),
        ({"reason": " "}, "Say why"),
    ],
)
def test_what_is_refused(ready: Assistant, over: dict[str, Any], why: str) -> None:
    assert why in refusal(ready, **over)
    assert statuses(ready) == []


def test_a_name_that_could_be_a_number_is_refused_without_full_details(a: Assistant) -> None:
    account(a)
    a.connect(pid(a.browser), "prepare")
    assert "account numbers" in refusal(a, name="Fund 1083912")
    assert "whole name" in refusal(a, name="Fund •••")
    a.connect(pid(a.browser), "prepare", "details")
    propose(a, name="Fund 1083912")


def test_it_needs_the_permission_and_a_manager(a: Assistant) -> None:
    b = a.browser
    a.connect(pid(b), "details")
    assert a.call("propose_account", **FUND).status_code == 403
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    viewer = Assistant(b)
    viewer.connect(pid(b))
    resp = viewer.call("propose_account", **FUND)
    assert resp.status_code == 403 or resp.json()["result"]["isError"] is True
    assert statuses(a) == []


def test_another_portfolios_account_is_as_one_that_isnt_there(a: Assistant) -> None:
    b = a.browser
    first, second = pid(b), b.portfolio("Second")
    there = {"X-Tik-Portfolio": str(second)}
    body = {"institution": "excellence", "display_name": "Study fund", "external_account_no": "77"}
    assert b.client.post("/api/accounts", json=body, headers=there).status_code == 201
    a.connect(first, "prepare", "details")
    assert propose(a, BROKER, number="77")[0]["maybe_the_same"] == []
    [p] = shown(a, first)
    assert p["new_account"]["alike"] == [] and shown(a, second) == []
    chosen = {"proposals": [{"id": p["id"], "seen": p["seen"]}]}
    done = b.client.post("/api/proposals/approve", json=chosen, headers=there).json()
    assert done["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]
    here = {"X-Tik-Portfolio": str(first)}  # a number that only another portfolio has is free
    done = b.client.post("/api/proposals/approve", json=chosen, headers=here).json()
    assert done["approved"] == [p["id"]]


def test_the_files_that_ask_which_account_they_are_of_list_it(ready: Assistant) -> None:
    a = ready
    propose(a)
    marked: list[Any] = []
    with pytest.MonkeyPatch.context() as m:
        m.setattr("tik.accounts.mark_previews_due", lambda *_, **how: marked.append(how))
        approve(a, *shown(a))
    assert marked == [{"accountless": True}]


REPORTS = ("excellence_transactions.xlsx", "excellence_holdings.xlsx")


def spelled(number: str | None, how: str) -> str | None:
    assert number is not None
    return {"none": None, "exact": number, "spaced": f"{number[:3]} {number[3:]}",
            "marked": f"{number[:3]}\u200f{number[3:]}", "longer": f"12-{number}"}[how]  # fmt: skip


@pytest.mark.parametrize("how", ["none", "exact", "spaced", "marked", "longer"])
def test_a_report_added_later_is_of_the_proposed_account(ready: Assistant, how: str) -> None:
    a, client = ready, ready.browser.client
    number = spelled(EXC_ACCOUNT, how)
    propose(a, BROKER, **({} if number is None else {"number": number}))
    approve(a, *shown(a))
    [made] = accounts(a)
    assert stage_rows(a, made["id"], paid())[0]["account"]["id"] == made["id"]
    files = [staged(f) for f in upload(client, *REPORTS).values()]
    if how in ("exact", "marked"):
        assert [f["account_id"] for f in files] == [made["id"]] * 2
    else:
        for f in files:  # asked, and no second account was made
            q = f["preview"]["account_question"]
            assert f["account_id"] is None and q["decision"] == "choose" and q["may_create"]
            assert [c["account_id"] for c in q["candidates"]] == [made["id"]]
        url = f"/api/imports/{files[0]['id']}"
        assert client.patch(url, json={"account_id": made["id"]}).status_code == 200
        # The other one's number is the account's now.
        q = client.get(f"/api/imports/{files[1]['id']}").json()["preview"]["account_question"]
        assert (q["decision"], q["suggested_account_id"]) == ("confirm", made["id"])
    [now] = accounts(a)
    assert (now["id"], now["external_account_no"]) == (made["id"], EXC_ACCOUNT)


@pytest.mark.parametrize("number", [None, f"12-{EXC_ACCOUNT}"])
@pytest.mark.parametrize("undo", ["discard", "new_account", "another"])
def test_a_wrong_answer_is_taken_back(ready: Assistant, number: str | None, undo: str) -> None:
    a, client = ready, ready.browser.client
    wrong = account(a, external_account_no=number)
    other = account(a, "Other", external_account_no=None)

    def numbers() -> dict[int, str | None]:
        return {x["id"]: x["external_account_no"] for x in accounts(a)}

    first, second = (staged(f)["id"] for f in upload(client, *REPORTS).values())
    assert client.patch(f"/api/imports/{first}", json={"account_id": wrong}).status_code == 200
    assert numbers()[wrong] == EXC_ACCOUNT
    if undo == "another":
        assert client.patch(f"/api/imports/{first}", json={"account_id": other}).status_code == 200
        assert numbers() == {wrong: number, other: EXC_ACCOUNT}
        return
    assert client.patch(f"/api/imports/{second}", json={"account_id": wrong}).status_code == 200
    assert client.delete(f"/api/imports/{first}").status_code == 204
    assert numbers()[wrong] == EXC_ACCOUNT  # the other file still states it
    assert client.delete(f"/api/imports/{second}").status_code == 204
    assert numbers() == {wrong: number, other: None}
    again = staged(upload(client, REPORTS[0])[REPORTS[0]])
    q = again["preview"]["account_question"]
    assert again["account_id"] is None and q["decision"] == "choose"
    assert q["number"] == EXC_ACCOUNT and len(q["candidates"]) == 2
    if undo == "new_account":
        body = {"new_account": {"display_name": "New"}}
        assert client.patch(f"/api/imports/{again['id']}", json=body).status_code == 200
        assert sorted(filter(None, numbers().values())) == sorted(
            filter(None, [number, EXC_ACCOUNT])
        )


def numbers(a: Assistant) -> dict[int, str | None]:
    return {x["id"]: x["external_account_no"] for x in accounts(a)}


def two_on_one(a: Assistant, number: str | None) -> tuple[int, int, list[int]]:
    """Two waiting reports of one number, put on an account that had another; and an account
    with none."""
    wrong, other = (
        account(a, external_account_no=number),
        account(a, "Other", external_account_no=None),
    )
    client = a.browser.client
    files = [staged(f)["id"] for f in upload(client, *REPORTS).values()]
    for f in files:
        assert client.patch(f"/api/imports/{f}", json={"account_id": wrong}).status_code == 200
    assert numbers(a) == {wrong: EXC_ACCOUNT, other: None}
    return wrong, other, files


@pytest.mark.parametrize("number", [None, f"12-{EXC_ACCOUNT}"])
def test_a_replaced_copys_account_keeps_the_number(ready: Assistant, number: str | None) -> None:
    """The period shortened by hand, then the same file again."""
    a, client = ready, ready.browser.client
    wrong = account(a, external_account_no=number)
    old = staged(upload(client, REPORTS[0])[REPORTS[0]])["id"]
    short = {"account_id": wrong, "period": {"start": "2025-04-01", "end": "2025-05-31"}}
    assert client.patch(f"/api/imports/{old}", json=short).status_code == 200
    new = staged(upload(client, REPORTS[0])[REPORTS[0]])
    assert new["id"] != old and new["account_id"] == wrong
    assert client.get(f"/api/imports/{old}").json()["status"] == "discarded"
    assert numbers(a) == {wrong: EXC_ACCOUNT}
    # The next report with the number doesn't ask, and discarding both puts the old one back.
    second = staged(upload(client, REPORTS[1])[REPORTS[1]])
    assert second["account_id"] == wrong
    for f in (new, second):
        assert client.delete(f"/api/imports/{f['id']}").status_code == 204
    assert numbers(a) == {wrong: number}


def test_a_replaced_copys_new_account_goes_when_the_new_copy_is_discarded(
    ready: Assistant,
) -> None:
    a, client = ready, ready.browser.client
    old = staged(upload(client, REPORTS[0])[REPORTS[0]])
    short = {"period": {"start": "2025-04-01", "end": "2025-05-31"}}
    assert client.patch(f"/api/imports/{old['id']}", json=short).status_code == 200
    new = staged(upload(client, REPORTS[0])[REPORTS[0]])
    assert new["id"] != old["id"] and new["account_id"] == old["account_id"]
    assert client.delete(f"/api/imports/{new['id']}").status_code == 204
    assert accounts(a) == []


@pytest.mark.parametrize("number", [None, f"12-{EXC_ACCOUNT}"])
@pytest.mark.parametrize("moved", [0, 1])
def test_waiting_files_of_one_number_move_together(
    ready: Assistant, number: str | None, moved: int
) -> None:
    a, client = ready, ready.browser.client
    wrong, other, files = two_on_one(a, number)
    url = f"/api/imports/{files[moved]}"
    assert client.patch(url, json={"account_id": other}).status_code == 200
    assert numbers(a) == {wrong: number, other: EXC_ACCOUNT}
    for f in files:
        out = client.get(f"/api/imports/{f}").json()
        assert out["account_id"] == other and out["preview"]["account_question"] is None
    with db(client).sessions() as s:
        rows = s.scalars(
            select(StagedTransaction.account_id).where(StagedTransaction.import_id.in_(files))
        )
        assert set(rows) == {other}
    for f in files:
        assert client.delete(f"/api/imports/{f}").status_code == 204
    assert numbers(a) == {wrong: number, other: None}


def test_files_of_one_number_stay_when_one_of_them_cant_be_read(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    wrong, other, files = two_on_one(a, None)
    with db(client).sessions() as s:
        s.get_one(Import, files[1]).raw_path = "gone.xlsx"
        s.commit()
    refused = client.patch(f"/api/imports/{files[0]}", json={"account_id": other})
    assert refused.status_code == 422 and REPORTS[1] in refused.text
    assert numbers(a) == {wrong: EXC_ACCOUNT, other: None}


def test_the_number_stays_once_a_file_that_states_it_is_saved(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    wrong, other, (first, second) = two_on_one(a, None)
    done = commit(client, second)
    assert done.status_code == 200, done.text
    # Neither moving the other file nor discarding it takes the saved one's number.
    moved = client.patch(f"/api/imports/{first}", json={"account_id": other})
    assert moved.status_code == 422
    assert client.delete(f"/api/imports/{first}").status_code == 204
    assert numbers(a) == {wrong: EXC_ACCOUNT, other: None}


def test_the_number_stays_while_a_file_that_states_it_is_being_saved(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    wrong, other, (first, second) = two_on_one(a, None)
    with db(client).sessions() as s:
        s.get_one(Import, second).commit_run_id = 1
        s.commit()
    moved = client.patch(f"/api/imports/{first}", json={"account_id": other})
    assert moved.status_code == 422
    assert numbers(a) == {wrong: EXC_ACCOUNT, other: None}
    with db(client).sessions() as s:
        assert [s.get_one(Import, f).account_id for f in (first, second)] == [wrong, wrong]


def test_an_accounts_own_number_moves_with_no_file(ready: Assistant) -> None:
    """The account was made from the first report, with its number: no answer gave it."""
    a, client = ready, ready.browser.client
    files = [staged(f) for f in upload(client, *REPORTS).values()]
    [own] = {f["account_id"] for f in files}
    other = account(a, "Other", external_account_no=None)
    for f in files:
        moved = client.patch(f"/api/imports/{f['id']}", json={"account_id": other})
        assert moved.status_code == 422
    assert numbers(a) == {own: EXC_ACCOUNT, other: None}


def test_a_number_that_a_report_states_is_never_replaced(ready: Assistant) -> None:
    """Two accounts whose numbers look alike, each from its own report, stay two."""
    client = ready.browser.client
    out = staged(upload(client, REPORTS[0])[REPORTS[0]])
    with db(client).sessions() as s:
        own = s.get_one(Account, out["account_id"])
        assert not may_take_number(s, own, f"12-{EXC_ACCOUNT}")
        own.external_account_no = f"9-{EXC_ACCOUNT}"  # typed, as no report states it
        assert may_take_number(s, own, EXC_ACCOUNT) and not may_take_number(s, own, "5")


@pytest.mark.postgres_only
def test_the_apps_own_route_waits_for_an_approval_in_flight(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.api.routes import proposals as routes

    a = ready
    propose(a, number="77")
    record, own, waited = routes._record, [], []
    body = {"institution": "spark", "display_name": "Typed", "account_kind": "gemel",
            "external_account_no": "77"}  # fmt: skip

    def in_flight(*args: Any) -> None:
        record(*args)
        thread = Thread(
            target=lambda: own.append(a.browser.client.post("/api/accounts", json=body))
        )
        thread.start()
        thread.join(1)
        waited.append(thread)
        assert thread.is_alive()

    monkeypatch.setattr(routes, "_record", in_flight)
    assert len(approve(a, *shown(a))["approved"]) == 1
    waited[0].join(30)
    error(own[0], 409, "account_number_taken")


def test_a_kraken_account_is_said_to_take_no_rows(ready: Assistant) -> None:
    text = propose(ready, BROKER | {"institution": "kraken"})[1]
    assert "takes no rows" in text and "for its rows" not in text


def test_it_knows_every_institution_an_account_can_be_at() -> None:
    assert INSTITUTIONS.keys() == ACCOUNT_DEFAULTS.keys()
    assert set(get_args(At)) == {i.value for i in INSTITUTIONS}
