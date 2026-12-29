"""What a waiting file asks besides its actions' types (its account, its period, its day and its
rows' dates), answered by an assistant for a manager to approve (docs/plan/21, "Proposed answers").
Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from tik import proposals
from tik.api.previews import unchecked_preview
from tik.db.enums import Institution
from tik.db.models import Account, Import, Portfolio
from tik.importers.kraken import LOCAL_TZ
from tik.waiting import FileAsks

from ..synthetic import make_synthetic as ms
from .connector import Assistant
from .connector_portfolio import brokerage
from .test_auth import db, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_connector_reading import by_kind, result
from .test_imports import commit, recompute, staged, upload
from .test_people import MANAGER
from .test_properties import add as add_property
from .test_proposals import (  # noqa: F401 (found is a fixture)
    WHY,
    Made,
    approve,
    found,
    one_of_each,
    propose,
    shown,
    statuses,
)

pytestmark = [pytest.mark.postgres]

SPARK = "spark_transactions.xlsx"
HOLDINGS = "spark_holdings.xlsx"
YEARLY = "yearly.pdf"
GEMEL = {"new_account": {"name": "Savings", "kind": "gemel"}, "answer": "new"}
FILE = ("import_id", "file_name", "institution", "report_kind", "asks")
PERIOD = {"start": "2025-01-01", "end": "2025-06-30"}


def add(a: Assistant, name: str, data: bytes | None = None) -> dict[str, Any]:
    client = a.browser.client
    return staged((upload(client, name) if data is None else upload(client, **{name: data}))[name])


def now(a: Assistant, file: dict[str, Any]) -> dict[str, Any]:
    resp = a.browser.client.get(f"/api/imports/{file['id']}")
    assert resp.status_code == 200, resp.text
    found: dict[str, Any] = resp.json()
    return found


def patch(a: Assistant, file: dict[str, Any], **answer: Any) -> dict[str, Any]:
    resp = a.browser.client.patch(f"/api/imports/{file['id']}", json=answer)
    assert resp.status_code == 200, resp.text
    found: dict[str, Any] = resp.json()
    return found


def sends(file: dict[str, Any], asks: str, **answer: Any) -> dict[str, Any]:
    return {"question_id": f"file_{asks}:{file['id']}", **WHY, **answer}


def refusal(a: Assistant, answer: dict[str, Any]) -> str:
    [found] = propose(a, answer)
    assert found["status"] == "refused" and found["id"] is None
    says: str = found["says"]
    return says


def outcome(file: dict[str, Any]) -> dict[str, Any]:
    """What a file says it does, but for the ids, which differ between two uploads."""
    preview = {k: v for k, v in file["preview"].items() if k != "token"}
    fields = ("period_from", "period_to", "period_source", "as_of", "as_of_source")
    return {"preview": preview, **{k: file[k] for k in fields}}


@pytest.fixture
def ready(a: Assistant) -> Assistant:
    a.connect(pid(a.browser), "prepare")
    return a


# --- each kind, as the person's own answer -------------------------------------------------------


def test_the_account_and_the_period_are_approved_as_the_persons_own(ready: Assistant) -> None:
    a = ready
    own = add(a, SPARK)
    new = {"display_name": "Savings", "account_kind": "gemel"}
    theirs = outcome(patch(a, own, new_account=new, period=PERIOD))
    assert a.browser.client.delete(f"/api/imports/{own['id']}").status_code == 204

    file = add(a, SPARK)
    asked = by_kind(a)
    [account], [period] = asked["file_account"], asked["file_period"]
    assert [o["answer"] for o in account["answers"]] == ["new"] and account["accounts"] == []
    assert "which the file doesn't say" in account["answers"][0]["means"]
    assert (period["start"], period["end"]) == ("2025-01-02", "2025-04-01")
    assert "tik suggests 02/01/2025 to 01/04/2025" in period["why"]
    sent = propose(a, sends(file, "account", **GEMEL), sends(file, "period", **PERIOD))
    assert [r["status"] for r in sent] == ["waiting", "waiting"]
    assert 'A new account, "Savings", of the kind gemel' in sent[0]["says"]
    assert "It covers 01/01/2025 to 30/06/2025" in sent[1]["says"]
    assert now(a, file) == file  # nothing is settled yet
    waits = shown(a)
    assert [{k: p["file"][k] for k in FILE} for p in waits] == [
        {"import_id": file["id"], "file_name": SPARK, "institution": "spark",
         "report_kind": "transactions", "asks": asks} for asks in ("account", "period")
    ]  # fmt: skip
    answers = [p["answer"] for p in waits]
    assert (answers[0]["name"], answers[0]["account_kind"]) == ("Savings", "gemel")
    assert {k: answers[1][k] for k in PERIOD} == PERIOD
    prepared = result(a, "list_prepared")[1]
    assert 'a new account, "Savings"' in prepared and "01/01/2025 to 30/06/2025" in prepared

    # Together, though making the account changes the period tik suggests.
    assert approve(a, *reversed(waits)) == {"approved": [p["id"] for p in waits],
                                            "not_approved": []}  # fmt: skip
    done = now(a, file)
    assert outcome(done) == theirs and done["status"] == "staged"
    [account_] = a.browser.client.get("/api/accounts").json()
    assert (account_["id"], account_["display_name"]) == (done["account_id"], "Savings")
    assert shown(a) == [] and set(by_kind(a)) == {"unknown_action"}


def test_an_account_the_portfolio_has(ready: Assistant) -> None:
    a = ready
    first = patch(a, add(a, SPARK), new_account={"account_kind": "gemel"})
    file = add(a, HOLDINGS)
    [q] = by_kind(a)["file_account"]
    ref = {"id": first["account_id"], "name": "Spark Gemel"}
    assert q["accounts"] == [ref]
    assert [o["answer"] for o in q["answers"]] == [f"account:{ref['id']}", "new"]
    propose(a, sends(file, "account", answer=f"account:{ref['id']}"))
    [p] = shown(a)
    assert (p["answer"]["answer"], p["answer"]["account_id"]) == ("account", ref["id"])
    assert "Spark Gemel (account" in result(a, "list_prepared")[1]
    assert approve(a, p)["approved"] == [p["id"]]
    assert now(a, file)["account_id"] == ref["id"]


def test_the_day_of_a_holdings_report(ready: Assistant) -> None:
    a = ready
    own = add(a, HOLDINGS)
    theirs = outcome(patch(a, own, as_of="2025-06-30"))
    assert a.browser.client.delete(f"/api/imports/{own['id']}").status_code == 204
    file = add(a, HOLDINGS)
    [q] = by_kind(a)["file_date"]
    assert q["start"] == file["as_of"] and "the file's own date" in q["why"]
    tomorrow = (datetime.now(LOCAL_TZ).date() + timedelta(days=1)).isoformat()
    assert "in the future" in refusal(a, sends(file, "date", day=tomorrow))
    assert "as `day`" in refusal(a, sends(file, "date"))
    propose(a, sends(file, "date", day="2025-06-30"))
    [p] = shown(a)
    assert p["file"]["asks"] == "date" and p["answer"]["day"] == "2025-06-30"
    assert "30/06/2025" in result(a, "list_prepared")[1]
    assert approve(a, p)["approved"] == [p["id"]]
    assert outcome(now(a, file)) == theirs


def test_the_dates_of_rows(ready: Assistant) -> None:
    a = ready
    file = add(a, YEARLY, ms.phoenix_yearly_pdf())
    [q] = by_kind(a)["file_row_dates"]
    [row] = q["rows"]
    assert (row["start"], row["end"]) == ("2024-01-01", "2024-12-31")
    assert (row["estimate"], row["amount"]) == ("2024-07-01", "25000.00")
    day = {"row": row["row"], "day": "2024-05-01"}
    assert "between 01/01/2024 and 31/12/2024" in refusal(
        a, sends(file, "row_dates", row_dates=[day | {"day": "2023-12-31"}])
    )
    assert "no row 999" in refusal(a, sends(file, "row_dates", row_dates=[day | {"row": 999}]))
    assert "twice" in refusal(a, sends(file, "row_dates", row_dates=[day, day]))
    assert "Send `row_dates`" in refusal(a, sends(file, "row_dates"))
    propose(a, sends(file, "row_dates", row_dates=[day]))
    [p] = shown(a)
    [shown_row] = p["answer"]["row_days"]
    assert (shown_row["amount"], shown_row["day"]) == ("25000.00", "2024-05-01")
    assert f"row {row['row']} on 01/05/2024" in result(a, "list_prepared")[1]
    assert approve(a, p)["approved"] == [p["id"]]
    settled = outcome(now(a, file))
    assert settled["preview"]["estimated_rows"] == []
    assert a.browser.client.delete(f"/api/imports/{file['id']}").status_code == 204
    own = add(a, YEARLY, ms.phoenix_yearly_pdf())
    days = [{"file_row_index": row["row"], "date": "2024-05-01"}]
    assert outcome(patch(a, own, row_dates=days)) == settled


# --- what is refused -----------------------------------------------------------------------------


def test_a_period_the_app_refuses_or_that_leaves_rows_out(ready: Assistant) -> None:
    a = ready
    file = add(a, SPARK)
    for given, said in (
        ({"start": "2025-01-01"}, "first and the last day"),
        ({"start": "2025-07-01", "end": "2025-01-01"}, "starts after it ends"),
        ({"start": "2025-01-01", "end": "2999-12-31"}, "after today"),
        ({"start": "2025-01-03", "end": "2025-06-30"}, "rows from 02/01/2025 to 01/04/2025"),
        ({"start": "2025-01-01", "end": "2025-03-31"}, "leaves some out"),
        ({"answer": "some", **PERIOD}, "It takes: period"),
    ):
        assert said in refusal(a, sends(file, "period", **given)), given
    # One the person set too short is asked again, and answered.
    patch(a, file, new_account={"account_kind": "gemel"},
          period={"start": "2025-01-03", "end": "2025-02-28"})  # fmt: skip
    [q] = by_kind(a)["file_period"]
    assert "leaves some of its rows out" in q["why"]
    propose(a, sends(file, "period", **PERIOD))
    assert approve(a, *shown(a))["not_approved"] == []
    assert now(a, file)["preview"]["conflicts"] == []


def test_a_new_account_needs_the_kind_the_file_doesnt_say(ready: Assistant) -> None:
    a = ready
    file = add(a, SPARK)
    assert "ask the person" in refusal(a, sends(file, "account", answer="new"))
    assert "It takes: new" in refusal(a, sends(file, "account"))
    # Without a name it is called as the person's own answer without one.
    propose(a, sends(file, "account", answer="new", new_account={"kind": "hishtalmut"}))
    assert shown(a)[0]["answer"]["name"] == "Spark Hishtalmut"


def test_an_institution_with_one_kind_takes_none(ready: Assistant) -> None:
    a = ready
    with db(a.browser.client).sessions.begin() as s:  # so that tik asks whose the file is
        portfolio = s.get_one(Portfolio, pid(a.browser))
        other = brokerage(s, portfolio, "My broker", None, Institution.OTSAR).id
    file = add(a, "otsar_transactions.xls")
    [q] = by_kind(a)["file_account"]
    assert [o["answer"] for o in q["answers"]] == [f"account:{other}", "new"]
    assert "kind" not in q["answers"][1]["means"]
    kind = {"new_account": {"kind": "gemel"}, "answer": "new"}
    assert "leave `kind` out" in refusal(a, sends(file, "account", **kind))
    propose(a, sends(file, "account", answer="new"))
    [p] = shown(a)
    assert (p["answer"]["name"], p["answer"]["account_kind"]) == ("Otsar Ha-Hayal", None)
    assert approve(a, p)["approved"] == [p["id"]]
    assert now(a, file)["account_id"] not in (None, other)


def test_another_portfolios_files_and_accounts(a: Assistant) -> None:
    b = a.browser
    b.enter(MANAGER)
    mine, second = b.portfolio("Mine"), b.portfolio("Second")
    with db(b.client).sessions.begin() as s:
        theirs = brokerage(s, s.get_one(Portfolio, second), "Theirs").id
    files = [("files", (SPARK, ms.spark_transactions_xlsx(ms.SPARK_TXS)))]
    headers = {"X-Tik-Portfolio": str(mine)}
    assert b.client.post("/api/imports", files=files, headers=headers).status_code == 201
    with db(b.client).sessions() as s:
        file = {"id": s.scalars(select(Import.id)).one()}
    a.connect(mine, "prepare")
    assert "It takes: new" in refusal(a, sends(file, "account", answer=f"account:{theirs}"))
    propose(a, sends(file, "period", **PERIOD))
    [p] = shown(a, mine)
    assert shown(a, second) == []
    resp = b.client.post("/api/proposals/approve", headers={"X-Tik-Portfolio": str(second)},
                         json={"proposals": [{"id": p["id"], "seen": p["seen"]}]})  # fmt: skip
    assert resp.json()["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]
    other = Assistant(b)
    other.connect(second, "prepare")
    assert "doesn't ask this now" in refusal(other, sends(file, "period", **PERIOD))
    assert result(other, "list_open_questions")[0]["questions"] == []


# --- what the assistant may read -----------------------------------------------------------------


def test_without_details_no_file_name_or_account_number(ready: Assistant) -> None:
    a, number = ready, "77-508391"
    with db(a.browser.client).sessions.begin() as s:
        portfolio = s.get_one(Portfolio, pid(a.browser))
        brokerage(s, portfolio, f"Mine {number}", number)
        brokerage(s, portfolio, "Other", None, Institution.OTSAR)
    file = add(a, f"report {number}.xlsx", ms.spark_holdings_xlsx())
    # Its number, which the account chosen gets, is in tik's own question.
    own = add(a, "otsar_transactions.xls")["preview"]["account_question"]["number"]
    assert own is not None
    said = a.call("list_open_questions").text
    sent = [sends(file, "date", day="2025-06-30"),
            sends(file, "account", answer="new", new_account={"kind": "gemel"})]  # fmt: skip
    said += a.call("propose_answers", answers=sent).text + a.call("list_prepared").text
    assert "holdings report from Spark added to tik on" in said and "Mine •••" in said
    assert "8391" not in said and "report 77" not in said and own not in said
    assert own[-4:] not in said
    # Nor can a name be used to find one.
    guess = {"kind": "gemel", "name": f"Mine {number}"}
    assert "could be one" in refusal(a, sends(file, "account", answer="new", new_account=guess))

    [connection] = a.browser.client.get("/api/connector/connections").json()
    a.connect(pid(a.browser), "prepare", "details", renew=connection["id"])
    said = a.call("list_open_questions").text
    assert f"report {number}.xlsx" in said and f"account number {own}" in said


@pytest.mark.parametrize("sent", [False, True])
def test_a_files_own_name_for_its_account(ready: Assistant, sent: bool) -> None:
    """The report's words, so a number with letters is hidden in them, but not in a file that an
    assistant sent: that would tell it whether its guess is one."""
    a, name = ready, "Fund ab-1c 2d/3"
    file = add(a, SPARK)
    with db(a.browser.client).sessions.begin() as s:
        brokerage(s, s.get_one(Portfolio, pid(a.browser)), "Mine", "AB1C2D3")
        imp = s.get_one(Import, file["id"])
        summary = {**(imp.summary_json or {}), "account_name": name}
        imp.summary_json = {**summary, "sent": True, "assistant": "Helper"} if sent else summary
        preview = dict(imp.preview_json or {})
        question = {**preview["account_question"], "default_name": name}
        imp.preview_json = {**preview, "account_question": question}
    shown_as = name if sent else "Fund •••"
    [q] = by_kind(a)["file_account"]
    assert f'it is called "{shown_as}"' in str(q["answers"])
    [said] = propose(a, sends(file, "account", answer="new", new_account={"kind": "gemel"}))
    assert f'A new account, "{shown_as}"' in said["says"]
    assert f'a new account, "{shown_as}"' in result(a, "list_prepared")[1]
    [p] = shown(a)
    assert p["answer"]["name"] == name  # the person sees it whole


@pytest.mark.parametrize("sent", [False, True])
def test_a_rows_words_in_the_question_of_its_day(ready: Assistant, sent: bool) -> None:
    a, words = ready, "Deposit ab-1c 2d/3"
    file = add(a, YEARLY, ms.phoenix_yearly_pdf())
    with db(a.browser.client).sessions.begin() as s:
        brokerage(s, s.get_one(Portfolio, pid(a.browser)), "Mine", "AB1C2D3")
        imp = s.get_one(Import, file["id"])
        if sent:
            imp.summary_json = {**(imp.summary_json or {}), "sent": True, "assistant": "Helper"}
        preview = dict(imp.preview_json or {})
        rows = [r | {"raw_action": words} for r in preview["estimated_rows"]]
        imp.preview_json = {**preview, "estimated_rows": rows}
    [q] = by_kind(a)["file_row_dates"]
    [row] = q["rows"]
    assert row["action"] == (words if sent else "Deposit •••")
    assert f'"{row["action"]}"' in q["question"]


# --- when a proposal ends ------------------------------------------------------------------------


def test_the_persons_own_answer_ends_only_what_it_answers(ready: Assistant) -> None:
    a = ready
    file = add(a, SPARK)
    propose(a, sends(file, "account", **GEMEL), sends(file, "period", **PERIOD))
    account, period = shown(a)
    patch(a, file, new_account={"account_kind": "brokerage"})
    assert statuses(a) == ["ended", "waiting"] and shown(a) == [period]
    assert approve(a, account)["not_approved"] == [{"id": account["id"], "code": "proposal_gone"}]
    patch(a, file, period={"start": "2025-01-02", "end": "2025-04-01"})
    assert statuses(a) == ["ended", "ended"]


def test_a_file_discarded_or_saved_meanwhile(ready: Assistant) -> None:
    a = ready
    file = add(a, SPARK)
    propose(a, sends(file, "period", **PERIOD))
    [p] = shown(a)
    assert a.browser.client.delete(f"/api/imports/{file['id']}").status_code == 204
    assert shown(a) == []
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]
    assert "ended" in result(a, "list_prepared")[1]
    assert "doesn't ask this now" in refusal(a, sends(file, "period", **PERIOD))

    yearly = add(a, YEARLY, ms.phoenix_yearly_pdf())
    [row] = by_kind(a)["file_row_dates"][0]["rows"]
    propose(
        a, sends(yearly, "row_dates", row_dates=[{"row": row["row"], "day": "2024-05-01"}])
    )  # an estimate stops nothing, so the file can be saved first
    [p] = shown(a)
    assert commit(a.browser.client, yearly["id"]).json()["status"] == "committed"
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]


def test_it_waits_while_the_file_is_read_again(ready: Assistant) -> None:
    a = ready
    file = add(a, SPARK)
    propose(a, sends(file, "period", **PERIOD))
    [p] = shown(a)
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(Import, file["id"]).preview_due = datetime.now(UTC)
    assert shown(a) == []
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_changed"}]
    assert "reading that file again" in refusal(a, sends(file, "period", **PERIOD))
    recompute(a.browser.client)
    assert shown(a) == [p]


@pytest.mark.parametrize("together", [True, False])
def test_two_files_of_one_new_account_never_make_two(ready: Assistant, together: bool) -> None:
    """Each file asks whose it is, with no account to choose. Once the first makes one, the
    second's question has another answer, which the person gives."""
    a, txs = ready, ms.SPARK_TXS
    one = add(a, "a.xlsx", ms.spark_transactions_xlsx(txs[:3]))
    two = add(a, "b.xlsx", ms.spark_transactions_xlsx(txs[3:5]))
    propose(a, sends(one, "account", **GEMEL), sends(two, "account", **GEMEL))
    first, second = shown(a)
    if together:
        done = approve(a, first, second)
        assert done["approved"] == [first["id"]]
        assert done["not_approved"] == [{"id": second["id"], "code": "proposal_changed"}]
    else:
        assert approve(a, first)["approved"] == [first["id"]]
    recompute(a.browser.client)
    assert shown(a) == []
    assert approve(a, second)["not_approved"] == [{"id": second["id"], "code": "proposal_gone"}]
    with db(a.browser.client).sessions() as s:
        assert s.scalar(select(func.count()).select_from(Account)) == 1
    [q] = by_kind(a)["file_account"]
    assert q["id"] == f"file_account:{two['id']}" and len(q["answers"]) == 2


def test_an_account_whose_id_became_anothers_isnt_the_one_approved(ready: Assistant) -> None:
    """SQLite gives a removed account's id to the next one."""
    a = ready
    made = patch(a, add(a, SPARK), new_account={"account_kind": "gemel", "display_name": "One"})
    file = add(a, HOLDINGS)
    propose(a, sends(file, "account", answer=f"account:{made['account_id']}"))
    [p] = shown(a)
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(Account, made["account_id"]).display_name = "Another one"
    assert shown(a) == []
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]


def test_one_that_cant_be_recorded_changes_nothing(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.ingest.errors import ImportError_
    from tik.ingest.staging import ImportService

    a = ready
    file = add(a, SPARK)
    propose(a, sends(file, "account", **GEMEL))
    [p] = shown(a)

    def fails(*_: Any, **__: Any) -> None:
        raise ImportError_("no")

    monkeypatch.setattr(ImportService, "update", fails)
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "import_error"}]
    assert statuses(a) == ["waiting"] and now(a, file) == file
    assert a.browser.client.get("/api/accounts").json() == []


# --- which files ask -----------------------------------------------------------------------------


def test_a_file_that_asks_nothing_or_whose_preview_failed(ready: Assistant) -> None:
    a = ready
    add(a, "kraken_ledgers.zip")  # its period is suggested, and nothing else is asked
    assert set(by_kind(a)) <= {"file_period"}
    file = add(a, SPARK)
    with db(a.browser.client).sessions.begin() as s:
        imp = s.get_one(Import, file["id"])
        imp.preview_json = unchecked_preview(imp).model_dump(mode="json")
    assert "file_account" not in by_kind(a)
    with db(a.browser.client).sessions.begin() as s:  # an older release's, made again
        s.get_one(Import, file["id"]).preview_json = {"account_question": {"decision": "x"}}
    [q] = by_kind(a)["file_account"]
    assert q["answers"] == [] and "still reading" in q["why"]
    assert "Try in a minute" in refusal(a, sends(file, "account", **GEMEL))
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(Import, file["id"]).commit_run_id = 1  # being saved
    assert not any(q["id"].endswith(f":{file['id']}") for f in by_kind(a).values() for q in f)


def test_a_mortgages_file_is_of_a_property(ready: Assistant) -> None:
    a = ready
    home = add_property(a.browser.client)["account_id"]
    file = add(a, "otsar_mortgage.pdf")
    [q] = by_kind(a)["file_account"]
    assert q["question"].startswith("Which property is the mortgage file from Otsar Ha-Hayal")
    assert [o["answer"] for o in q["answers"]] == [f"account:{home}"]
    assert "It takes: account:" in refusal(a, sends(file, "account", answer="new"))
    with db(a.browser.client).sessions.begin() as s:  # as once its property is deleted
        imp = s.get_one(Import, file["id"])
        kept = imp.preview_json
        assert kept is not None
        imp.preview_json = kept | {"account_question": kept["account_question"] | {
            "candidates": [], "suggested_account_id": None}}  # fmt: skip
    [q] = by_kind(a)["file_account"]
    assert q["answers"] == [] and "propose_property" in q["why"]
    assert "It takes: none yet" in refusal(a, sends(file, "account", answer=f"account:{home}"))
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(Import, file["id"]).preview_json = kept
    propose(a, sends(file, "account", answer=f"account:{home}"))
    [p] = shown(a)
    assert p["file"]["of_property"] is True
    assert approve(a, p)["approved"] == [p["id"]]
    assert now(a, file)["account_id"] == home


def test_the_account_tik_thinks_it_is_can_be_chosen(ready: Assistant) -> None:
    """A match found only after the file was added is the one suggested, with no list to choose
    from. The number the file states goes to the account, which the person is told."""
    a = ready
    with db(a.browser.client).sessions.begin() as s:
        portfolio = s.get_one(Portfolio, pid(a.browser))
        like = brokerage(s, portfolio, "My broker", None, Institution.OTSAR).id
    file = add(a, "otsar_transactions.xls")
    number = file["preview"]["account_question"]["number"]
    with db(a.browser.client).sessions.begin() as s:
        imp = s.get_one(Import, file["id"])
        assert imp.preview_json is not None
        asked = imp.preview_json["account_question"]
        imp.preview_json = imp.preview_json | {"account_question": asked | {
            "decision": "confirm", "candidates": [], "suggested_account_id": like}}  # fmt: skip
    [q] = by_kind(a)["file_account"]
    assert [o["answer"] for o in q["answers"]] == [f"account:{like}", "new"]
    assert f"It looks like My broker (account {like})." in q["why"]
    propose(a, sends(file, "account", answer=f"account:{like}"))
    [p] = shown(a)
    assert (p["file"]["number"], p["file"]["of_property"]) == (number, False)
    assert approve(a, p)["approved"] == [p["id"]]
    with db(a.browser.client).sessions() as s:
        assert s.get_one(Account, like).external_account_no == number


def test_days_of_other_files_are_approved_with_a_new_account(ready: Assistant) -> None:
    """The new account makes every file with none ask again whose it is, and nothing else."""
    a = ready
    file, holdings = add(a, SPARK), add(a, HOLDINGS)
    propose(a, sends(file, "account", **GEMEL), sends(file, "period", **PERIOD),
            sends(holdings, "date", day="2025-06-30"))  # fmt: skip
    waits = shown(a)
    assert approve(a, *waits) == {"approved": [p["id"] for p in waits], "not_approved": []}
    done = now(a, holdings)
    assert (done["as_of"], done["as_of_source"]) == ("2025-06-30", "user")
    made = now(a, file)["account_id"]
    assert not done["preview_outdated"]
    question = done["preview"]["account_question"]
    assert [c["account_id"] for c in question["candidates"]] == [made]


def test_what_another_question_takes_isnt_dropped_silently(ready: Assistant) -> None:
    a = ready
    file = add(a, SPARK)
    said = refusal(a, sends(file, "period", **PERIOD, day="2025-06-30", **{
        "new_account": {"kind": "gemel"}}))  # fmt: skip
    assert "doesn't take `new_account`, `day`" in said
    made = patch(a, file, new_account={"account_kind": "gemel"})["account_id"]
    holdings = add(a, HOLDINGS)
    both = {"answer": f"account:{made}", "new_account": {"kind": "gemel"}}
    assert "doesn't take `new_account`" in refusal(a, sends(holdings, "account", **both))


def test_types_are_taken_by_an_unknown_action_only(ready: Assistant) -> None:
    a, types = ready, {"types": ["BUY"]}
    refused = "doesn't take `types`"
    file = add(a, SPARK)
    assert refused in refusal(a, sends(file, "period", **PERIOD, **types))
    assert refused in refusal(a, sends(file, "account", **GEMEL, **types))
    made = patch(a, file, new_account={"account_kind": "gemel"})["account_id"]
    holdings = add(a, HOLDINGS)
    own = {"answer": f"account:{made}"}
    assert refused in refusal(a, sends(holdings, "account", **own, **types))
    assert refused in refusal(a, sends(holdings, "date", day="2025-06-30", **types))
    yearly = add(a, YEARLY, ms.phoenix_yearly_pdf())
    [row] = by_kind(a)["file_row_dates"][0]["rows"]
    days = [{"row": row["row"], "day": "2024-05-01"}]
    assert refused in refusal(a, sends(yearly, "row_dates", row_dates=days, **types))
    # Without them, the same answer is taken.
    assert [r["status"] for r in propose(a, sends(yearly, "row_dates", row_dates=days))] == [
        "waiting"
    ]


def test_types_are_refused_with_questions_of_no_file(a: Assistant, found: Made) -> None:
    for answer in one_of_each(a, found):
        assert "doesn't take `types`" in refusal(a, answer | {"types": ["BUY"]})
    assert shown(a) == []


def test_the_kinds_are_the_files_questions() -> None:
    assert set(proposals.OF_A_FILE) == set(FileAsks)
