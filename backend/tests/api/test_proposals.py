"""Proposed answers (docs/plan/21, "Proposed answers"): an assistant sends them, a manager approves
each in the app, and nothing counts before that. Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from io import BytesIO
from threading import Thread
from typing import Any

import pytest
from openpyxl import load_workbook
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik import proposals
from tik.api.errors import ApiError
from tik.api.routes import datahealth
from tik.api.routes import proposals as proposal_routes
from tik.connector import proposing
from tik.db.base import Base
from tik.db.enums import (
    CashModel,
    Institution,
    ProposalStatus,
    Role,
    SecurityKind,
    TransactionType,
    TransferOutcome,
)
from tik.db.models import (
    Account,
    ActionMapping,
    Connection,
    Import,
    Portfolio,
    PortfolioTag,
    Proposal,
    QuietPeriod,
    Security,
    SecurityTag,
    StatementChange,
    Transaction,
    User,
)
from tik.ingest.errors import ImportError_
from tik.ingest.merge_securities import MergeConflictError
from tik.reconcile import transfers
from tik.reconcile.closed import ClosedError
from tik.reconcile.health import AccountHealth
from tik.reconcile.kind_questions import KindClosedError

from ..analytics.test_known import World
from .connector import Assistant
from .connector_portfolio import Made
from .test_auth import db, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, rows, share  # noqa: F401 (fixtures)
from .test_connector_reading import by_kind, made, result
from .test_imports import SYNTHETIC, upload
from .test_imports import staged as staged_file
from .test_people import ADMIN, MANAGER
from .test_routes import error

pytestmark = [pytest.mark.postgres, pytest.mark.stored_figures]

OUT = TransactionType.SECURITY_TRANSFER_OUT
WHY = {"reason": "The bank's letter says so.", "source": "Email from the bank, 03/05/2025"}


def ask(a: Assistant, kind: str, security: int | None = None) -> dict[str, Any]:
    return pick(by_kind(a), kind, security)


def pick(
    asked: dict[str, list[dict[str, Any]]], kind: str, security: int | None = None
) -> dict[str, Any]:
    found = asked[kind]
    if kind == "transfer":
        found = [q for q in found if [s["id"] for s in q["securities"]] == (
            [] if security is None else [security])]  # fmt: skip
    [q] = found
    return q


def one(question: dict[str, Any], answer: str, **more: Any) -> dict[str, Any]:
    """The answer as sent; its start is enough (`pair:` and the like)."""
    full = next(o["answer"] for o in question["answers"] if o["answer"].startswith(answer))
    return {"question_id": question["id"], "answer": full, **WHY, **more}


def propose(a: Assistant, *answers: dict[str, Any], tags: Any = ()) -> list[dict[str, Any]]:
    data, text = result(a, "propose_answers", answers=list(answers), tags=list(tags))
    assert data["approved_at"].endswith("/#/data") and data["approved_at"] in (
        text if any(r["status"] == "waiting" for r in data["results"]) else data["approved_at"]
    )
    assert all(r["says"] in text for r in data["results"])
    found: list[dict[str, Any]] = data["results"]
    return found


def shown(a: Assistant, portfolio: int | None = None) -> list[dict[str, Any]]:
    headers = {} if portfolio is None else {"X-Tik-Portfolio": str(portfolio)}
    resp = a.browser.client.get("/api/proposals", headers=headers)
    assert resp.status_code == 200, resp.text
    found: list[dict[str, Any]] = resp.json()
    return found


def approve(a: Assistant, *chosen: dict[str, Any]) -> dict[str, Any]:
    resp = a.browser.client.post("/api/proposals/approve", json={
        "proposals": [{"id": p["id"], "seen": p["seen"]} for p in chosen]})  # fmt: skip
    assert resp.status_code == 200, resp.text
    found: dict[str, Any] = resp.json()
    return found


def statuses(a: Assistant) -> list[str]:
    with db(a.browser.client).sessions() as s:
        return [p.status.value for p in s.scalars(select(Proposal).order_by(Proposal.id))]


@pytest.fixture
def found(a: Assistant) -> Made:
    """Every question, and an assistant allowed to prepare."""
    found = made(a)
    a.connect(pid(a.browser), "prepare")
    return found


def one_of_each(a: Assistant, found: Made) -> list[dict[str, Any]]:
    ids, asked = found.securities, by_kind(a)
    return [
        one(pick(asked, "quiet_days"), "none"),
        one(pick(asked, "split_or_trade"), "split"),
        one(pick(asked, "transfer"), "pair:"),
        one(pick(asked, "transfer", ids["paired"]), "pair:"),
        one(pick(asked, "transfer", ids["held"]), "arrival:"),
        one(pick(asked, "transfer", ids["gone"]), "given"),
        one(pick(asked, "pension_track"), "track:"),
        one(pick(asked, "closed_account"), "closed"),
        one(pick(asked, "same_fund"), "same"),
        one(pick(asked, "what_security"), "bond"),
    ]


# --- proposing ---------------------------------------------------------------------------------


def test_every_kind_is_proposed_shown_with_its_question_and_approved(
    a: Assistant, found: Made
) -> None:
    ids, accounts = found.securities, found.accounts
    sent = propose(
        a, *one_of_each(a, found),
        {"question_id": ask(a, "unknown_action")["id"], "types": ["FEE_OTHER"], **WHY},
        tags=[{"security_id": ids["split"], "tags": [" Long  term ", "Goal"], **WHY}],
    )  # fmt: skip
    assert [r["status"] for r in sent] == ["waiting"] * 12
    waits = shown(a)
    assert [p["answer"]["answer"] for p in waits] == [
        "none", "split", "pair", "pair", "arrival", "given", "track", "closed", "same", "bond",
        "types", "tags",
    ]  # fmt: skip
    assert all(p["mine"] and p["reason"] == WHY["reason"] for p in waits)
    # Each carries its question as Data's own route gives it.
    get = a.browser.client.get
    transfers = get("/api/health/transfers").json()
    for field, theirs in {
        "quiet": get("/api/health/quiet").json(),
        "split": get("/api/health/splits").json()["questions"],
        "pair": transfers["pairs"], "cash_pair": transfers["cash_pairs"],
        "unmatched": transfers["unmatched"], "track": get("/api/health/tracks").json(),
        "closed": get("/api/health/closed").json(),
        "same_fund": get("/api/health/same-funds").json(),
        "security_kind": get("/api/health/kinds").json(),
    }.items():  # fmt: skip
        mine = [p[field] for p in waits if p[field] is not None]
        assert mine and all(q in theirs for q in mine), field
    assert [p["arrivals"] for p in waits if p["arrivals"]] == [transfers["arrivals"]]
    assert waits[-1]["tags"] == {"security_id": ids["split"], "security_name": "S7300001"}
    assert waits[-1]["answer"]["tags"] == ["Long term", "Goal"]
    assert waits[4]["answer"]["account_id"] == accounts["Got units"]

    done = approve(a, *waits[:10], waits[-1])
    order = [*waits[:8], waits[9], waits[-1], waits[8]]  # joining two entries last
    assert done == {"approved": [p["id"] for p in order], "not_approved": []}
    with db(a.browser.client).sessions() as s:
        assert rows(a.browser, QuietPeriod) == 1
        assert [c.split for c in s.scalars(select(StatementChange))] == [True]
        paired = s.scalars(select(Transaction).where(Transaction.transfer_ref.is_not(None))).all()
        moved = ("Sent money", "Got money", "Sent units", "Got units")
        assert {t.account_id for t in paired} == {accounts[n] for n in moved}
        gone = s.scalars(select(Transaction).where(
            Transaction.security_id == ids["gone"], Transaction.transfer_outcome.is_not(None)
        )).one()  # fmt: skip
        assert gone.transfer_outcome is TransferOutcome.GIVEN
        assert s.get_one(Account, accounts["Pension"]).pension_track_id is not None
        assert s.get_one(Account, accounts["Emptied"]).closed_through is not None
        assert s.get_one(Security, ids["old"]).kind is SecurityKind.BOND
        tags = s.scalars(select(PortfolioTag.name).join(SecurityTag).where(
            SecurityTag.security_id == ids["split"])).all()  # fmt: skip
        assert sorted(tags) == ["Goal", "Long term"]
        me = s.scalars(select(User.id).where(User.email == MANAGER)).one()
        decided = s.scalars(select(Proposal).where(Proposal.status == ProposalStatus.APPROVED))
        assert {p.decided_by for p in decided} == {me}
    assert [p["id"] for p in shown(a)] == [waits[10]["id"]]
    prepared = result(a, "list_prepared")[0]["prepared"]
    assert sorted(p["status"] for p in prepared) == ["accepted"] * 11 + ["waiting"]
    # A question that was approved can be opened again, as after the person's own answer.
    undo = a.browser.client.delete(f"/api/health/closed/{accounts['Emptied']}")
    assert undo.status_code == 204
    assert len(by_kind(a)["closed_account"]) == 1
    assert [p["id"] for p in shown(a)] == [waits[10]["id"]]


def test_proposing_changes_only_the_proposals(a: Assistant, found: Made) -> None:
    def stored() -> dict[str, list[Any]]:
        skip = {"proposals", "analytics_cache", "connections", "connector_tokens", "users"}
        with db(a.browser.client).sessions() as s:
            return {t.name: sorted(map(repr, s.execute(select(t)).all()))
                    for t in Base.metadata.sorted_tables if t.name not in skip}  # fmt: skip

    counts = a.browser.client.get("/api/health/open-counts").json()
    before, answers = stored(), one_of_each(a, found)
    propose(a, *answers, tags=[{"security_id": found.securities["one"], "tags": ["New"], **WHY}])
    assert len(shown(a)) == 11 and stored() == before
    # A question with a proposal counts once, and a suggested tag isn't a question.
    assert a.browser.client.get("/api/health/open-counts").json() == counts


def test_what_is_sent_back_holds_no_number_or_name_of_a_holding(a: Assistant, found: Made) -> None:
    action = {"question_id": ask(a, "unknown_action")["id"], "types": ["FEE_OTHER"], **WHY}
    answers = [*one_of_each(a, found), action]
    tags = [{"security_id": found.securities["split"], "tags": ["New"], **WHY}]
    said = a.call("propose_answers", answers=answers, tags=tags).text
    said += a.call("list_prepared").text
    assert "8391" not in said
    assert not any(name in said for name in found.file_names)


def test_what_is_refused_and_the_rest_is_sent(a: Assistant, found: Made) -> None:
    quiet, gone = ask(a, "quiet_days"), ask(a, "transfer", found.securities["gone"])
    action, held = ask(a, "unknown_action"), found.securities["one"]
    sent = propose(
        a,
        {"question_id": "quiet:999:2025-01-01", "answer": "none", **WHY},
        {"question_id": quiet["id"], "answer": "maybe", **WHY},
        one(quiet, "some"),
        {"question_id": action["id"], "answer": "FEE_OTHER", **WHY},
        {"question_id": action["id"], "types": ["UNKNOWN"], **WHY},
        one(gone, "sold", reason="  "),
        one(gone, "sold"),
        one(gone, "given"),
        tags=[
            {"security_id": 99999, "tags": ["Goal"], **WHY},
            {"security_id": held, "tags": [" "], **WHY},
        ],
    )  # fmt: skip
    assert [r["status"] for r in sent] == ["refused"] * 6 + ["waiting"] + ["refused"] * 3
    assert "doesn't ask this now" in sent[0]["says"] and "none, some" in sent[1]["says"]
    assert "nothing to approve" in sent[2]["says"] and "has 1 unknown" in sent[3]["says"]
    assert "Not an answer: UNKNOWN" in sent[4]["says"] and "in this call" in sent[7]["says"]
    assert "doesn't hold" in sent[8]["says"]
    with db(a.browser.client).sessions.begin() as s:
        s.execute(update(Import).where(Import.preview_json.is_not(None)).values(preview_json={}))
    [again] = propose(a, {"question_id": action["id"], "types": ["FEE_OTHER"], **WHY})
    assert "reading that file again" in again["says"]
    for wrong in ({}, {"answers": [one(gone, "sold", reason="x" * 501)]},
                  {"answers": [one(gone, "sold", source="")]}):  # fmt: skip
        assert a.call("propose_answers", **wrong).json()["result"]["isError"] is True


def test_a_tag_the_security_has_is_refused_and_others_are_kept(a: Assistant, found: Made) -> None:
    held, client = found.securities["one"], a.browser.client
    tag = client.post("/api/tags", json={"name": "Goal"}).json()["id"]
    client.put(f"/api/securities/{held}/tags", json={"tag_ids": [tag]})
    [no] = propose(a, tags=[{"security_id": held, "tags": ["goal"], **WHY}])
    assert no["status"] == "refused" and "already" in no["says"]
    propose(a, tags=[{"security_id": held, "tags": ["GOAL", "Home"], **WHY}])
    assert approve(a, *shown(a))["not_approved"] == []
    assert [t["name"] for t in client.get("/api/tags").json()] == ["Goal", "Home"]
    with db(client).sessions() as s:
        assert s.scalar(select(func.count()).select_from(SecurityTag)) == 2


def test_a_second_one_replaces_the_first_and_the_same_one_is_kept(
    a: Assistant, found: Made
) -> None:
    gone = ask(a, "transfer", found.securities["gone"])
    [first] = propose(a, one(gone, "sold"))
    assert propose(a, one(gone, "sold")) == [first]
    [second] = propose(a, one(gone, "given"))
    assert second["id"] != first["id"] and statuses(a) == ["ended", "waiting"]
    assert [p["answer"]["answer"] for p in shown(a)] == ["given"]
    prepared = result(a, "list_prepared")[0]["prepared"]
    assert [(p["id"], p["status"]) for p in prepared] == [
        (second["id"], "waiting"), (first["id"], "ended")]  # fmt: skip


def test_another_members_is_refused_while_one_waits(a: Assistant, found: Made) -> None:
    b = a.browser
    gone = ask(a, "transfer", found.securities["gone"])
    propose(a, one(gone, "sold"))
    share(b, OTHER, Role.MANAGE)
    b.enter(OTHER)
    other = Assistant(b)
    other.connect(pid(b), "prepare")
    [no] = propose(other, one(gone, "given"))
    assert no["status"] == "refused" and "another member" in no["says"]
    assert result(other, "list_prepared")[0]["prepared"] == []  # only the person's own
    [waits] = shown(other)
    assert waits["mine"] is False and waits["sender"] == MANAGER[:3]
    url = f"/api/proposals/{waits['id']}/decline"
    assert b.client.post(url).status_code == 204
    error(b.client.post(url), 409, "proposal_gone")
    assert result(a, "list_prepared")[0]["prepared"][0]["status"] == "declined"
    assert ask(a, "transfer", found.securities["gone"])["id"] == gone["id"]  # still open
    assert propose(other, one(gone, "given"))[0]["status"] == "waiting"


def test_at_most_fifty_wait(a: Assistant, found: Made, monkeypatch: pytest.MonkeyPatch) -> None:
    assert proposals.MOST_WAITING == 50
    monkeypatch.setattr(proposing, "MOST_WAITING", 2)
    sent = propose(a, *one_of_each(a, found)[:3])
    assert [r["status"] for r in sent] == ["waiting", "waiting", "refused"]
    assert propose(a, one(ask(a, "quiet_days"), "none", source="Other"))[0]["status"] == "waiting"


def test_only_the_newest_that_ended_are_kept(
    a: Assistant, found: Made, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(proposals, "KEPT_ENDED", 2)
    gone = ask(a, "transfer", found.securities["gone"])
    for i in range(5):
        propose(a, one(gone, "sold", source=f"Email {i}"))
    assert statuses(a) == ["ended", "ended", "waiting"]


def test_it_ends_after_thirty_days(a: Assistant, found: Made) -> None:
    propose(a, *one_of_each(a, found)[:2])
    waits = shown(a)
    with db(a.browser.client).sessions.begin() as s:
        for p in s.scalars(select(Proposal)):
            p.created_at = datetime.now(UTC) - timedelta(days=30 if p.id == waits[0]["id"] else 29)
    assert [p["id"] for p in shown(a)] == [waits[1]["id"]]
    assert approve(a, waits[0])["not_approved"] == [{"id": waits[0]["id"], "code": "proposal_gone"}]
    by_id = {p["id"]: p["status"] for p in result(a, "list_prepared")[0]["prepared"]}
    assert by_id[f"proposal:{waits[0]['id']}"] == "ended"
    propose(a, one(ask(a, "transfer"), "pair:"))  # a write settles those that ended
    assert statuses(a) == ["ended", "waiting", "waiting"]


# --- who may -----------------------------------------------------------------------------------


def test_it_needs_the_permission_and_a_manager(a: Assistant) -> None:
    b, found = a.browser, made(a)
    a.connect(pid(b), "details")
    sent = one(ask(a, "transfer", found.securities["gone"]), "sold")
    assert a.call("propose_answers", answers=[sent]).status_code == 403
    a.connect(pid(b), "prepare")
    with db(b.client).sessions.begin() as s:  # since the consent, only views it
        share_row = s.execute(select(User.id).where(User.email == MANAGER)).scalar_one()
        from tik.db.models import Membership

        s.execute(update(Membership).where(Membership.user_id == share_row).values(role=Role.VIEW))
    assert a.call("propose_answers", answers=[sent]).json()["result"]["isError"] is True
    assert rows(b, Proposal) == 0


def test_a_permission_turned_off_meanwhile_stops_it(
    a: Assistant, found: Made, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = one(ask(a, "transfer", found.securities["gone"]), "sold")
    real = proposing.lock_portfolio

    def meanwhile(session: Any, portfolio: Any) -> None:
        real(session, portfolio)
        session.execute(update(Connection).values(allowed="read"))

    monkeypatch.setattr(proposing, "lock_portfolio", meanwhile)
    assert a.call("propose_answers", answers=[sent]).json()["result"]["isError"] is True
    assert rows(a.browser, Proposal) == 0


def test_a_viewer_sees_them_and_decides_nothing(a: Assistant, found: Made) -> None:
    b = a.browser
    propose(a, one(ask(a, "transfer", found.securities["gone"]), "sold"))
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    [p] = shown(a)
    body = {"proposals": [{"id": p["id"], "seen": p["seen"]}]}
    error(b.client.post("/api/proposals/approve", json=body), 403, "forbidden")
    error(b.client.post(f"/api/proposals/{p['id']}/decline"), 403, "forbidden")
    assert statuses(a) == ["waiting"]


def test_a_token_approves_nothing(a: Assistant, found: Made) -> None:
    propose(a, one(ask(a, "transfer", found.securities["gone"]), "sold"))
    [p] = shown(a)
    body = {"proposals": [{"id": p["id"], "seen": p["seen"]}]}
    headers = {"Authorization": f"Bearer {a.access}", "X-Tik-Csrf": "1"}
    with a._alone() as client:
        for resp in (
            client.get("/api/proposals", headers=headers),
            client.post("/api/proposals/approve", json=body, headers=headers),
            client.post(f"/api/proposals/{p['id']}/decline", headers=headers),
        ):
            error(resp, 401, "signed_out")
    assert statuses(a) == ["waiting"]


def test_another_portfolios_are_neither_shown_nor_decided(a: Assistant, found: Made) -> None:
    b = a.browser
    first = pid(b)
    propose(a, one(ask(a, "transfer", found.securities["gone"]), "sold"))
    [p] = shown(a, first)
    second = b.portfolio("Second")
    headers = {"X-Tik-Portfolio": str(second)}
    assert shown(a, second) == []
    body = {"proposals": [{"id": p["id"], "seen": p["seen"]}]}
    resp = b.client.post("/api/proposals/approve", json=body, headers=headers)
    assert resp.json()["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]
    error(b.client.post(f"/api/proposals/{p['id']}/decline", headers=headers), 404,
          "proposal_not_found")  # fmt: skip
    assert statuses(a) == ["waiting"]


def test_a_question_only_an_admin_answers_is_never_proposed(a: Assistant) -> None:
    """Nor approved, once another portfolio holds the security since."""
    b = a.browser
    b.enter(ADMIN)
    mine, second = b.portfolio("Mine"), b.portfolio("Second")
    theirs = made(a, mine)
    a.connect(mine, "prepare")
    propose(a, one(ask(a, "what_security"), "bond"))
    [p] = shown(a, mine)
    from .. import test_same_fund as funds
    from .connector_portfolio import brokerage

    with db(b.client).sessions.begin() as s:
        own = brokerage(s, s.get_one(Portfolio, second), "Other")
        funds.buy(s, own, s.get_one(Security, theirs.securities["old"]))
    assert shown(a, mine) == []
    resp = b.client.post("/api/proposals/approve", headers={"X-Tik-Portfolio": str(mine)},
                         json={"proposals": [{"id": p["id"], "seen": p["seen"]}]})  # fmt: skip
    assert resp.json()["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]


def test_a_files_actions_are_approved_as_the_persons_own_answer(a: Assistant) -> None:
    client = a.browser.client
    spark = staged_file(upload(client, "spark_transactions.xlsx")["spark_transactions.xlsx"])
    url = f"/api/imports/{spark['id']}"
    assert spark["preview"]["unknown_actions"] != []
    a.connect(pid(a.browser), "prepare")
    asked = ask(a, "unknown_action")
    types = ["FEE_OTHER"] * len(asked["actions"])
    propose(a, {"question_id": asked["id"], "types": types, **WHY})
    assert client.get(url).json()["preview"]["unknown_actions"] != []  # nothing is settled yet
    [p] = shown(a)
    assert p["actions"]["actions"] == spark["preview"]["unknown_actions"]
    assert [t["type"] for t in p["answer"]["types"]] == types
    assert approve(a, p) == {"approved": [p["id"]], "not_approved": []}
    assert client.get(url).json()["preview"]["unknown_actions"] == []
    assert client.get(url).json()["status"] == "staged"  # saving it is another answer


# --- approving ---------------------------------------------------------------------------------


def test_one_that_changed_since_it_was_shown_is_left_and_the_others_recorded(
    a: Assistant, found: Made
) -> None:
    ids = found.securities
    quiet, gone = ask(a, "quiet_days"), ask(a, "transfer", ids["gone"])
    propose(a, one(quiet, "none"), one(gone, "sold"), one(ask(a, "what_security"), "bond"))
    before = shown(a)
    propose(a, one(gone, "given"))  # another answer than the person saw
    with db(a.browser.client).sessions.begin() as s:  # the security's question: new wording
        s.get_one(Security, ids["old"]).name = "Renamed"
    done = approve(a, *before)
    assert done["approved"] == [before[0]["id"]]
    assert done["not_approved"] == [
        {"id": before[1]["id"], "code": "proposal_gone"},
        {"id": before[2]["id"], "code": "proposal_changed"},
    ]
    assert statuses(a) == ["approved", "ended", "waiting", "waiting"]
    with db(a.browser.client).sessions() as s:
        assert s.get_one(Security, ids["old"]).kind is not SecurityKind.BOND
        assert s.scalars(select(Transaction.transfer_outcome).where(
            Transaction.transfer_outcome.is_not(None))).all() == []  # fmt: skip
    # Read again as it is now, it is approved.
    assert approve(a, *shown(a))["not_approved"] == []


def test_a_question_whose_numbers_changed_ends_its_proposal(a: Assistant, found: Made) -> None:
    ids = found.securities
    propose(a, one(ask(a, "transfer", ids["gone"]), "sold"), one(ask(a, "split_or_trade"), "split"))
    before = shown(a)
    with db(a.browser.client).sessions.begin() as s:
        s.execute(update(Transaction).where(
            Transaction.security_id == ids["gone"], Transaction.type == OUT
        ).values(quantity=D("-39")))  # fmt: skip
    assert [p["id"] for p in shown(a)] == [before[1]["id"]]
    assert approve(a, before[0])["not_approved"][0]["code"] == "proposal_gone"


@pytest.mark.parametrize(
    ("error_", "code"),
    [
        (ClosedError("not_asked", "no"), "not_asked"),
        (ApiError(409, "import_in_run", "no"), "import_in_run"),
        (KindClosedError("no"), "question_closed"),
        (MergeConflictError("no"), "question_closed"),
        (ImportError_("no"), "import_error"),
        (IntegrityError("no", None, ValueError()), "proposal_changed"),
        (ValueError("no"), "not_suggested"),
    ],
)
def test_an_answer_that_cant_be_recorded_leaves_the_others(
    a: Assistant, found: Made, monkeypatch: pytest.MonkeyPatch, error_: Exception, code: str
) -> None:
    from tik.api.routes import proposals as routes

    def refuses(session: Any, account: Account, *_: Any) -> None:
        account.display_name = "Half done"
        session.flush()
        raise error_

    monkeypatch.setattr(routes, "answer_closed", refuses)
    propose(a, one(ask(a, "closed_account"), "closed"), one(ask(a, "quiet_days"), "none"))
    closed, quiet = shown(a)
    done = approve(a, closed, quiet)
    assert done["approved"] == [quiet["id"]]
    assert done["not_approved"] == [{"id": closed["id"], "code": code}]
    assert statuses(a) == ["waiting", "approved"]
    with db(a.browser.client).sessions() as s:  # nothing of it is kept
        assert s.get_one(Account, found.accounts["Emptied"]).display_name == "Emptied"


def test_the_persons_own_answer_ends_what_was_proposed(a: Assistant, found: Made) -> None:
    client, accounts = a.browser.client, found.accounts
    ids = found.securities
    propose(a, *one_of_each(a, found))
    shown_ = {p["answer"]["answer"]: p for p in shown(a)}
    quiet, split = shown_["none"]["quiet"], shown_["split"]["split"]
    track, closed = shown_["track"]["track"], shown_["closed"]["closed"]
    transfers = client.get("/api/health/transfers").json()
    out = next(u["out_id"] for u in transfers["unmatched"] if u["security_id"] == ids["gone"])
    [pair], [arrival] = transfers["pairs"], transfers["arrivals"]
    fund = shown_["same"]["same_fund"]
    key = ("account_id", "start", "end")
    for method, url, body in (
        ("POST", "quiet", {k: quiet[k] for k in key}),
        ("POST", "splits", {k: split[k] for k in (*key, "security_id")} | {"split": True}),
        ("POST", "transfers/pairs", {"out_id": pair["out_id"], "in_id": pair["in_id"]}),
        ("POST", "transfers/arrivals",
         {"out_id": arrival["out_id"], "account_id": accounts["Got units"]}),
        ("POST", "transfers/outcomes", {"out_id": out, "outcome": "sold"}),
        ("PUT", f"tracks/{accounts['Pension']}", {"track_id": track["candidates"][0]["track_id"]}),
        ("PUT", f"closed/{accounts['Emptied']}",
         {"closed": True, "data_as_of": closed["data_as_of"]}),
        ("POST", "kinds", {"security_id": ids["old"], "kind": "bond"}),
        ("POST", "same-funds", {"survivor_id": fund["survivor_id"],
                                "duplicate_id": fund["duplicate_id"], "same": False}),
    ):  # fmt: skip
        resp = client.request(method, f"/api/health/{url}", json=body)
        assert resp.status_code in (200, 204), (url, resp.text)
    assert statuses(a).count("ended") == 9
    # Taken back, the question is asked again and the old suggestion doesn't return.
    assert client.delete(f"/api/health/transfers/answers/{out}").status_code == 204
    assert [p["cash_pair"] is not None for p in shown(a)] == [True]


def test_a_files_actions_wait_while_it_is_read_again(a: Assistant, found: Made) -> None:
    propose(a, {"question_id": ask(a, "unknown_action")["id"], "types": ["FEE_OTHER"], **WHY})
    [p] = shown(a)
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(Import, p["actions"]["import_id"]).preview_due = datetime.now(UTC)
    assert shown(a) == []
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_changed"}]
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(Import, p["actions"]["import_id"]).preview_due = None
    assert shown(a) == [p]


@pytest.mark.parametrize("second", ["FEE_OTHER", "DIVIDEND"])
def test_two_files_with_the_same_action_get_one_type(a: Assistant, second: str) -> None:
    """The type is for every file of the institution: the second can't undo the first."""
    client = a.browser.client
    book = load_workbook(SYNTHETIC / "spark_transactions.xlsx")
    book.properties.title = "Another file"
    copy = BytesIO()
    book.save(copy)
    upload(client, "spark_transactions.xlsx", **{"second.xlsx": copy.getvalue()})
    a.connect(pid(a.browser), "prepare")
    files = by_kind(a)["unknown_action"]
    assert len(files) == 2
    for q, type_ in zip(files, ("FEE_OTHER", second), strict=True):
        propose(a, {"question_id": q["id"], "types": [type_] * len(q["actions"]), **WHY})
    one_, other = shown(a)
    done = approve(a, one_, other)
    if second == "FEE_OTHER":
        assert done == {"approved": [one_["id"], other["id"]], "not_approved": []}
    else:
        assert done["approved"] == [one_["id"]]
        assert done["not_approved"] == [{"id": other["id"], "code": "proposal_changed"}]
    with db(client).sessions() as s:
        own = ActionMapping.portfolio_id.is_not(None)
        kept = set(s.scalars(select(ActionMapping.normalized_type).where(own)))
    assert kept == {TransactionType.FEE_OTHER}


@pytest.mark.postgres_only
@pytest.mark.parametrize("answer", ["arrival:", "sold"])
def test_the_persons_own_answer_waits_for_an_approval_in_flight(
    a: Assistant, found: Made, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """The question's own route takes the same lock: an arrival isn't added twice, and what happened
    to the units, which a person may always say again, is what the person said last."""
    from tik.api.routes import proposals as routes

    client, security = (
        a.browser.client,
        found.securities["held" if answer == "arrival:" else "gone"],
    )
    propose(a, one(ask(a, "transfer", security), answer))
    [p] = shown(a)
    if answer == "arrival:":
        url, out = "arrivals", p["arrivals"][0]["out_id"]
        body = {"out_id": out, "account_id": p["answer"]["account_id"]}
    else:
        url, out = "outcomes", p["unmatched"]["out_id"]
        body = {"out_id": out, "outcome": "given"}
    record, own, waited = routes._record, [], []

    def in_flight(*args: Any) -> None:
        record(*args)
        thread = Thread(
            target=lambda: own.append(client.post(f"/api/health/transfers/{url}", json=body))
        )
        thread.start()
        thread.join(1)
        waited.append(thread)
        assert thread.is_alive()  # it waits for the approval to commit

    monkeypatch.setattr(routes, "_record", in_flight)
    assert approve(a, p)["approved"] == [p["id"]]
    waited[0].join(30)
    assert own[0].status_code == (409 if answer == "arrival:" else 204), own[0].text
    assert statuses(a) == ["approved"]
    with db(client).sessions() as s:
        row = s.get_one(Transaction, out)
        arrived = s.scalars(
            select(Transaction).where(
                Transaction.security_id == security,
                Transaction.type == TransactionType.SECURITY_TRANSFER_IN,
            )
        ).all()
        if answer == "arrival:":
            assert len(arrived) == 1
        else:
            assert row.transfer_outcome is TransferOutcome.GIVEN


@pytest.mark.postgres_only
def test_an_approval_waits_for_the_persons_own_answer_in_flight(
    a: Assistant, found: Made, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.api.routes import datahealth

    propose(a, one(ask(a, "transfer", found.securities["gone"]), "sold"))
    [p] = shown(a)
    out = p["unmatched"]["out_id"]
    answered, done, threads = datahealth.set_outcome, [], []

    def in_flight(*args: Any) -> None:
        answered(*args)
        thread = Thread(target=lambda: done.append(approve(a, p)))
        thread.start()
        thread.join(1)
        threads.append(thread)
        assert thread.is_alive()

    monkeypatch.setattr(datahealth, "set_outcome", in_flight)
    body = {"out_id": out, "outcome": "given"}
    assert a.browser.client.post("/api/health/transfers/outcomes", json=body).status_code == 204
    threads[0].join(30)
    assert done == [{"approved": [], "not_approved": [{"id": p["id"], "code": "proposal_gone"}]}]
    with db(a.browser.client).sessions() as s:
        assert s.get_one(Transaction, out).transfer_outcome is TransferOutcome.GIVEN


def test_nothing_is_sent_or_decided_during_a_rebuild(
    a: Assistant, found: Made, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = one(ask(a, "transfer", found.securities["gone"]), "sold")
    propose(a, sent)
    [p] = shown(a)
    monkeypatch.setattr("tik.api.guard.rebuild_active", lambda _: True)
    said = a.call("propose_answers", answers=[sent | {"answer": "given"}]).json()["result"]
    assert said["isError"] is True and "rebuilding" in said["content"][0]["text"]
    client = a.browser.client
    body = {"proposals": [{"id": p["id"], "seen": p["seen"]}]}
    error(client.post("/api/proposals/approve", json=body), 409, "rebuild_running")
    error(client.post(f"/api/proposals/{p['id']}/decline"), 409, "rebuild_running")
    assert statuses(a) == ["waiting"]


def test_a_person_who_left_leaves_their_proposals(a: Assistant, found: Made) -> None:
    propose(a, one(ask(a, "transfer", found.securities["gone"]), "sold"))
    [connection] = a.browser.client.get("/api/connector/connections").json()
    a.browser.client.delete(f"/api/connector/connections/{connection['id']}")
    with db(a.browser.client).sessions.begin() as s:
        s.execute(update(Proposal).values(user_id=None))
    [p] = shown(a)
    assert p["sender"] is None and p["mine"] is False
    assert approve(a, p)["not_approved"] == []


def sent_units(a: Assistant, security: int, day: date) -> None:
    """Another forty units of the security left the same account."""
    with db(a.browser.client).sessions.begin() as s:
        out = s.scalars(
            select(Transaction).where(Transaction.security_id == security, Transaction.type == OUT)
        ).first()
        assert out is not None
        fields = {
            c.key: getattr(out, c.key) for c in Transaction.__table__.columns if c.key != "id"
        }
        at: dict[str, Any] = {"fingerprint": f"out {security} {day}", "value_date": day}
        s.add(Transaction(**fields | at))


def about(a: Assistant, security: int) -> list[dict[str, Any]]:
    return [q for q in by_kind(a)["transfer"] if [x["id"] for x in q["securities"]] == [security]]


def test_an_arrival_uses_the_units_up_for_the_next_transfer(a: Assistant, found: Made) -> None:
    """The account holds the units of one of the two: once their arrival is recorded, the other
    transfer is still asked about as it was shown."""
    held = found.securities["held"]
    sent_units(a, held, date(2025, 4, 20))
    first, second = about(a, held)
    propose(a, one(first, "arrival:"), one(second, "sold"))
    assert approve(a, *shown(a))["not_approved"] == []
    assert statuses(a) == ["approved", "approved"]


def two_to_one(a: Assistant, found: Made) -> tuple[list[dict[str, Any]], int]:
    """Two accounts each hold the units of one transfer, and both transfers are said to have
    arrived in the same one; the other account."""
    held = found.securities["held"]
    sent_units(a, held, date(2025, 4, 20))
    with db(a.browser.client).sessions.begin() as s:
        w = World(s)
        s.delete(w.portfolio)
        w.portfolio, w.count = s.get_one(Portfolio, pid(a.browser)), 5000
        other = w.account("Another taker", Institution.OTSAR, CashModel.OUTSIDE)
        w.file(other, period=(date(2025, 1, 1), date(2025, 12, 31)))
        w.holdings(other, date(2025, 12, 31), {s.get_one(Security, held): "40"})
        other_id = other.id
    to = f"arrival:{found.accounts['Got units']}"
    propose(a, *(one(q, to) for q in about(a, held)))
    return shown(a), other_id


def test_a_second_arrival_where_the_first_took_the_units_is_left(a: Assistant, found: Made) -> None:
    """The first takes the account's units, so the second is asked about again."""
    (first, second), other_id = two_to_one(a, found)
    got = approve(a, first, second)
    assert got["approved"] == [first["id"]]
    assert got["not_approved"] == [{"id": second["id"], "code": "proposal_gone"}]
    asked = a.browser.client.get("/api/health/transfers").json()["arrivals"]
    assert [(x["out_id"], x["account_id"]) for x in asked] == [
        (second["arrivals"][0]["out_id"], other_id)
    ]


def test_an_arrival_that_failed_takes_no_units(
    a: Assistant, found: Made, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that fails after its rows were written leaves nothing: the next has the units."""
    (first, second), _ = two_to_one(a, found)
    out_id = first["arrivals"][0]["out_id"]

    def fails(session: Session, portfolio: int, out: int, *more: Any) -> str:
        ref = transfers.confirm_arrival(session, portfolio, out, *more)
        if out == out_id:
            raise ValueError
        return ref

    monkeypatch.setattr(datahealth, "confirm_arrival", fails)
    got = approve(a, first, second)
    assert got["approved"] == [second["id"]]
    assert got["not_approved"] == [{"id": first["id"], "code": "not_suggested"}]


def test_many_transfers_read_the_accounts_once(
    a: Assistant, found: Made, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Approving more of them doesn't read every account's health again for each (#382)."""
    read: list[int] = []
    real = transfers.healths_of

    def counted(session: Session, portfolio_id: int) -> dict[int, AccountHealth]:
        if session.info.get("uncached"):  # the approval's own, not the stored figures made after it
            read.append(portfolio_id)
        return real(session, portfolio_id)

    for module in (transfers, proposal_routes):
        monkeypatch.setattr(module, "healths_of", counted)
    gone = found.securities["gone"]
    days = [date(2025, 4, n) for n in (16, 17, 20)]
    for day in days:
        sent_units(a, gone, day)
    propose(a, *(one(q, "sold") for q in about(a, gone)))
    waits = shown(a)
    assert len(waits) == 4
    read.clear()
    assert len(approve(a, *waits)["approved"]) == 4
    assert len(read) == 2  # for what is asked at first, and for the transfers


def test_two_movements_just_alike_cant_be_told_apart(a: Assistant, found: Made) -> None:
    """Nothing that survives a rebuild names one of them, so only the person answers."""
    with db(a.browser.client).sessions.begin() as s:
        gone = Transaction.security_id == found.securities["gone"]
        row = s.scalars(select(Transaction).where(gone, Transaction.type == OUT)).one()
        fields = {
            c.key: getattr(row, c.key) for c in Transaction.__table__.columns if c.key != "id"
        }
        s.add(Transaction(**fields | {"file_row_index": 9999}))
    twins = [q for q in by_kind(a)["transfer"]
             if [x["id"] for x in q["securities"]] == [found.securities["gone"]]]  # fmt: skip
    assert len(twins) == 2
    sent = propose(a, *(one(q, "sold") for q in twins))
    assert all(r["status"] == "refused" and "just like it" in r["says"] for r in sent)
