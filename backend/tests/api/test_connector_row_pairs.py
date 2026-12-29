"""Whether a manual file's row is one that a saved batch added (#476), answered by an assistant for
a manager to approve (docs/plan/21, "Proposed answers"). Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select, update

from tik.connector import prepared, questions
from tik.db.enums import Role
from tik.db.models import Import, Membership, Portfolio, User
from tik.waiting import FileAsks, file_questions

from ..test_property_rows import rows_file
from .connector import Assistant
from .connector_portfolio import brokerage
from .test_auth import db, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_connector_file_answers import now, outcome, refusal
from .test_connector_reading import by_kind, result
from .test_connector_rows import TYPED_YEAR, flat, get, home_rows, number, of_home, stage
from .test_imports import commit, recompute, staged, upload
from .test_people import MANAGER
from .test_proposals import WHY, approve, propose, shown, statuses

pytestmark = [pytest.mark.postgres]

BILL = of_home("repair", "500", "2025-03-10", through="owner")
REPAIR = "20/03/2025,repair,owner,ILS,500,,"
TAX = "21/03/2025,property_tax,owner,ILS,70,,"


@pytest.fixture
def ready(a: Assistant) -> Assistant:
    a.connect(pid(a.browser), "prepare")
    return a


def added(a: Assistant, home: int, *bills: dict[str, Any], source: str = "a bill") -> int:
    """A saved batch."""
    data, text = stage(a, home, *(bills or (BILL,)), covers=None, source=source)
    batch = number(data)
    if data["asked_about"]:  # two alike in one batch: both are kept
        for row in get(a, f"/api/imports/{batch}")["preview"]["added"]["rows"]:
            for other in row["alike"]:
                answer(a, batch, row["number"], "different", other["key"])
    assert commit(a.browser.client, batch).status_code == 200, text
    return batch


def file(a: Assistant, *rows: str, name: str = "home.csv", covers: str = TYPED_YEAR) -> int:
    data = rows_file(*(rows or (REPAIR,)), home="Flat", covers=covers)
    return int(staged(upload(a.browser.client, **{name: data})[name])["id"])


def answer(a: Assistant, imp: int, row: int, said: str, other: str | None = None) -> dict[str, Any]:
    body = {"rows": [row], "answer": said, **({} if other is None else {"other": other})}
    resp = a.browser.client.patch(f"/api/imports/{imp}/added", json={"answers": [body]})
    assert resp.status_code == 200, resp.text
    found: dict[str, Any] = resp.json()
    return found


def pairs(a: Assistant) -> list[dict[str, Any]]:
    return by_kind(a).get("file_row_same", [])


def says(question: dict[str, Any], said: str) -> dict[str, Any]:
    return {"question_id": question["id"], "answer": said, **WHY}


def amounts(a: Assistant) -> list[int]:
    return [int(amount) for item, amount in home_rows(a) if item is not None]


# --- from the tool, through Data, to the file -------------------------------------------------


@pytest.mark.parametrize(("said", "left"), [("same", [-500]), ("different", [-500, -500])])
def test_an_answer_does_what_the_persons_own_does(
    ready: Assistant, said: str, left: list[int]
) -> None:
    a, home = ready, flat(ready)
    added(a, home)
    own = file(a)
    [asked] = get(a, f"/api/imports/{own}")["preview"]["file_rows"]
    theirs = outcome(answer(a, own, asked["number"], said, asked["alike"][0]["key"]))
    assert a.browser.client.delete(f"/api/imports/{own}").status_code == 204

    imp = file(a)
    [q] = pairs(a)
    assert "home.csv" not in str(q)  # the connection has no full details
    mine, other = q["pair"]["in_file"], q["pair"]["added"]
    assert (mine["row"], mine["day"], mine["amount"]) == (asked["number"], "2025-03-20", "500")
    assert (other["row"], other["day"], other["document"]) == (1, "2025-03-10", "a bill")
    assert mine["property_item"] == other["property_item"] == "repair"
    assert '"a bill"' in q["question"] and "repair on 20/03/2025, ILS 500" in q["question"]
    assert (q["start"], q["end"]) == ("2025-03-10", "2025-03-20")
    assert [o["answer"] for o in q["answers"]] == ["same", "different"]

    before = now(a, {"id": imp})
    [sent] = propose(a, says(q, said))
    assert sent["status"] == "waiting" and "Your answer: They are" in sent["says"]
    assert now(a, {"id": imp}) == before  # nothing is settled yet
    assert before["preview"]["ready"] is False
    [p] = shown(a)
    assert (p["file"]["asks"], p["answer"]["answer"]) == ("row_same", said)
    pair = p["file"]["pair"]
    assert pair["number"] == asked["number"] and pair["other"] == asked["alike"][0]
    assert q["id"] in result(a, "list_prepared")[1]

    assert approve(a, p) == {"approved": [p["id"]], "not_approved": []}
    done = now(a, {"id": imp})
    assert outcome(done) == theirs and done["preview"]["ready"]
    assert pairs(a) == [] == shown(a)
    assert commit(a.browser.client, imp).status_code == 200
    assert amounts(a) == left


def test_several_at_once_and_two_that_one_row_looks_like(ready: Assistant) -> None:
    """Two files and three pairs. A row left out as one of two isn't asked about beside the other,
    whose suggestion ends, also when the person takes the answer back."""
    a, home = ready, flat(ready)
    second = BILL | {"date": "2025-03-12"}
    added(a, home, BILL, second, of_home("property_tax", "70", "2025-03-20", through="owner"))
    one, two = file(a), file(a, TAX, name="tax.csv")
    first, other, tax = pairs(a)
    assert len({q["id"] for q in (first, other, tax)}) == 3
    propose(a, says(first, "same"), says(other, "different"), says(tax, "same"))
    waits = shown(a)
    done = approve(a, *waits)
    assert done["approved"] == [waits[0]["id"], waits[2]["id"]]
    assert done["not_approved"] == [{"id": waits[1]["id"], "code": "proposal_gone"}]
    assert statuses(a) == ["approved", "ended", "approved"]
    for imp in (one, two):
        assert now(a, {"id": imp})["preview"]["conflicts"] == []
    row = first["pair"]["in_file"]["row"]
    answer(a, one, row, "reset")
    assert len(pairs(a)) == 2 and shown(a) == []


def test_two_equal_rows_together(ready: Assistant) -> None:
    """Leaving the first out changes the fingerprint of the second, and nothing that was shown."""
    a, home = ready, flat(ready)
    added(a, home, BILL, BILL | {"date": "2025-03-12"})
    imp = file(a, REPAIR, REPAIR)
    asked = pairs(a)
    assert [q["pair"]["added"]["row"] for q in asked] == [1, 2, 1, 2]
    propose(a, says(asked[0], "same"), says(asked[3], "same"))
    waits = shown(a)
    assert approve(a, *waits) == {"approved": [p["id"] for p in waits], "not_approved": []}
    assert commit(a.browser.client, imp).status_code == 200
    assert amounts(a) == [-500, -500]


def test_different_of_both(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    added(a, home, BILL, BILL | {"date": "2025-03-12"})
    imp = file(a)
    propose(a, *(says(q, "different") for q in pairs(a)))
    assert len(approve(a, *shown(a))["approved"]) == 2
    assert now(a, {"id": imp})["preview"]["ready"]


# --- what ends one -----------------------------------------------------------------------------


@pytest.mark.parametrize("said", ["same", "different"])
def test_the_persons_own_answer_ends_what_it_answers(ready: Assistant, said: str) -> None:
    a, home = ready, flat(ready)
    added(a, home, BILL, BILL | {"date": "2025-03-12"})
    imp = file(a)
    propose(a, *(says(q, "same") for q in pairs(a)))
    first, second = shown(a)
    of = first["file"]["pair"]
    answer(a, imp, of["number"], said, of["other"]["key"])
    # A row that is left out is answered beside everything it looks like.
    assert statuses(a) == ["ended", "ended" if said == "same" else "waiting"]
    answer(a, imp, of["number"], "reset")
    assert shown(a) == ([] if said == "same" else [second])


def test_a_file_saved_or_discarded_meanwhile(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    added(a, home)
    client, imp = a.browser.client, file(a)
    [q] = pairs(a)
    propose(a, says(q, "different"))
    [p] = shown(a)
    gone = {"approved": [], "not_approved": [{"id": p["id"], "code": "proposal_gone"}]}
    assert client.delete(f"/api/imports/{imp}").status_code == 204
    assert shown(a) == [] and approve(a, p) == gone
    assert "doesn't ask this now" in refusal(a, says(q, "different"))

    imp = file(a, name="again.csv")
    [q] = pairs(a)
    propose(a, says(q, "same"))
    p = shown(a)[0]
    of = p["file"]["pair"]
    answer(a, imp, of["number"], "different", of["other"]["key"])
    assert commit(client, imp).status_code == 200
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]
    assert amounts(a) == [-500, -500]


def test_a_pair_that_changed_meanwhile_is_asked_again(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    batch = added(a, home)
    imp = file(a)
    [q] = pairs(a)
    propose(a, says(q, "same"))
    [p] = shown(a)
    # The batch is removed and sent again with another day: another row, and another question.
    seen = get(a, f"/api/imports/{batch}/removal")["token"]
    removed = a.browser.client.post(f"/api/imports/{batch}/remove-rows", json={"seen": seen})
    assert removed.status_code == 204, removed.text
    recompute(a.browser.client)
    assert pairs(a) == [] == shown(a)
    added(a, home, BILL | {"date": "2025-03-11"})
    recompute(a.browser.client)
    [again] = pairs(a)
    assert again["id"] != q["id"] and shown(a) == []
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]
    assert now(a, {"id": imp})["preview"]["file_rows"][0]["same_as"] is None


def test_a_row_that_reads_otherwise_is_asked_again(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    added(a, home)
    imp = file(a)
    propose(a, says(pairs(a)[0], "same"))
    [p] = shown(a)

    def change(**row: Any) -> None:
        with db(a.browser.client).sessions.begin() as s:
            found = s.get_one(Import, imp)
            assert found.preview_json is not None
            [asked] = found.preview_json["file_rows"]
            found.preview_json = found.preview_json | {
                "file_rows": [asked | {"row": asked["row"] | row}]
            }

    change(security="Renamed")  # only a name: it waits, and is to be read again
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_changed"}]
    assert len(shown(a)) == 1
    change(day="2025-03-19")
    assert shown(a) == []


def test_a_manual_files_words_never_go_by_the_accounts_numbers(ready: Assistant) -> None:
    """An assistant may have written it for the person to add."""
    a, home = ready, flat(ready)
    added(a, home)
    imp, words = file(a), "Fund ab-1c 2d/3 of 7788"
    with db(a.browser.client).sessions.begin() as s:
        brokerage(s, s.get_one(Portfolio, pid(a.browser)), "Mine", "AB1C2D3")
        found = s.get_one(Import, imp)
        assert found.preview_json is not None
        [asked] = found.preview_json["file_rows"]
        rows = [asked | {"row": asked["row"] | {"security": words}}]
        found.preview_json = found.preview_json | {"file_rows": rows}
    [q] = pairs(a)
    assert q["pair"]["in_file"]["security"] == "Fund ab-1c 2d/3 of •••"


def test_it_isnt_recorded_when_the_stored_preview_is_behind(ready: Assistant) -> None:
    """The pair is looked for again when its answer is recorded, whatever the stored one says."""
    a, home = ready, flat(ready)
    added(a, home)
    imp = file(a)
    propose(a, says(pairs(a)[0], "same"))
    with db(a.browser.client).sessions.begin() as s:
        found = s.get_one(Import, imp)
        assert found.preview_json is not None
        [asked] = found.preview_json["file_rows"]
        [other] = asked["alike"]
        found.preview_json = found.preview_json | {
            "file_rows": [asked | {"alike": [other, other | {"key": "gone"}]}]
        }
    [q] = [q for q in pairs(a) if q["id"] != by_kind(a)["file_row_same"][0]["id"]]
    propose(a, says(q, "same"))
    p = shown(a)[1]
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_changed"}]
    assert statuses(a) == ["waiting", "waiting"]


def test_a_row_that_looks_like_nothing_any_more(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    batch = added(a, home)
    imp = file(a)
    propose(a, says(pairs(a)[0], "same"))
    [p] = shown(a)
    seen = get(a, f"/api/imports/{batch}/removal")["token"]
    with db(a.browser.client).sessions() as s:
        before = s.get_one(Import, imp).preview_json
    client = a.browser.client
    assert client.post(f"/api/imports/{batch}/remove-rows", json={"seen": seen}).status_code == 204
    recompute(client)
    with db(client).sessions.begin() as s:  # as if it hadn't been made again
        s.get_one(Import, imp).preview_json = before
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_changed"}]
    assert statuses(a) == ["waiting"]


def test_while_the_file_is_read_again(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    added(a, home)
    imp = file(a)
    [q] = pairs(a)
    propose(a, says(q, "same"))
    [p] = shown(a)
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(Import, imp).preview_due = datetime.now(UTC)
    assert shown(a) == []
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_changed"}]
    assert "reading that file again" in refusal(a, says(q, "different"))
    recompute(a.browser.client)
    assert shown(a) == [p]


# --- who, and what is said ---------------------------------------------------------------------


def test_what_it_doesnt_take(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    added(a, home)
    file(a)
    [q] = pairs(a)
    assert "It takes: same, different" in refusal(a, says(q, ""))
    assert "It takes: same, different" in refusal(a, says(q, "leave_out"))
    extra = says(q, "same") | {"day": "2025-03-20"}
    assert "doesn't take `day`" in refusal(a, extra)


def test_a_viewers_connection_is_refused(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    added(a, home)
    imp = file(a)
    [q] = pairs(a)
    propose(a, says(q, "same"))
    [p] = shown(a)
    portfolio, b = pid(a.browser), a.browser
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    assert shown(a) == [p | {"mine": False}]
    body = {"proposals": [{"id": p["id"], "seen": p["seen"]}]}
    assert b.client.post("/api/proposals/approve", json=body).status_code == 403
    viewer = Assistant(b)
    viewer.connect(portfolio)
    assert result(viewer, "list_open_questions")[0]["can_answer"] is False
    said = viewer.call("propose_answers", answers=[says(q, "same")]).text
    assert "can view this portfolio but not change it" in said
    # Nor may the assistant of one who managed the portfolio when they allowed it.
    b.enter(MANAGER)
    with db(b.client).sessions.begin() as s:
        manager = s.scalars(select(User).where(User.email == MANAGER)).one()
        s.execute(update(Membership).where(Membership.user_id == manager.id)
                  .values(role=Role.VIEW))  # fmt: skip
    said = a.call("propose_answers", answers=[says(q, "different")]).text
    assert "can view this portfolio but not change it" in said
    assert statuses(a) == ["waiting"]
    assert now(a, {"id": imp})["preview"]["file_rows"][0]["same_as"] is None


def test_another_portfolio_neither_sees_nor_answers_it(ready: Assistant) -> None:
    a, b = ready, ready.browser
    mine = pid(b)
    added(a, flat(a))
    imp = file(a)
    [q] = pairs(a)
    propose(a, says(q, "same"))
    second = b.portfolio("Second")
    [p] = shown(a, mine)
    assert shown(a, second) == []
    resp = b.client.post("/api/proposals/approve", headers={"X-Tik-Portfolio": str(second)},
                         json={"proposals": [{"id": p["id"], "seen": p["seen"]}]})  # fmt: skip
    assert resp.json()["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]
    other = Assistant(b)
    other.connect(second, "prepare")
    assert pairs(other) == []
    assert "doesn't ask this now" in refusal(other, says(q, "same"))
    with db(b.client).sessions() as s:
        assert file_questions(s, s.get_one(Portfolio, second).id, imp) == []


def test_numbers_are_hidden_without_details(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    added(a, home, source="statement of 77-508391, 03/05/2025")
    file(a, name="report 77-508391.csv")
    said = a.call("list_open_questions").text
    said += a.call("propose_answers", answers=[says(pairs(a)[0], "same")]).text
    said += a.call("list_prepared").text
    assert "statement of •••, 03/05/2025" in said and "8391, 03" not in said
    assert "report 77" not in said
    [connection] = a.browser.client.get("/api/connector/connections").json()
    a.connect(pid(a.browser), "prepare", "details", renew=connection["id"])
    said = a.call("list_open_questions").text
    assert "statement of 77-508391" in said and "report 77-508391.csv" in said


def test_a_long_list_says_how_many_more(ready: Assistant, monkeypatch: pytest.MonkeyPatch) -> None:
    a, home = ready, flat(ready)
    added(a, home)
    file(a, REPAIR, REPAIR, REPAIR)
    data, text = result(a, "list_open_questions")
    assert data["more_row_pairs"] == 0 and "more pairs" not in text
    monkeypatch.setattr(questions, "MAX_PAIRS", 2)
    data, text = result(a, "list_open_questions")
    assert data["more_row_pairs"] == 1 and "1 more pairs of rows" in text
    assert len([q for q in data["questions"] if q["kind"] == "file_row_same"]) == 2


def test_what_a_sent_file_asks_is_said_once(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    added(a, home)
    imp = file(a, REPAIR, REPAIR)
    assert len(pairs(a)) == 2 and set(prepared.ASKS) == set(FileAsks)
    with db(a.browser.client).sessions() as s:
        said = prepared._made_of(s, s.get_one(Import, imp), "waiting")
    assert said is not None and said.count("whether some rows were added already") == 1
