"""An assistant sends a mortgage's document and a person approves it (docs/plan/21, "A property's
mortgage"): the tool, Data, and what the property then shows. The format, the bank's own files and
rebuilds are in `tests/test_added_mortgage.py`. Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

import json
from decimal import Decimal as D
from typing import Any, get_args

import pytest
from sqlalchemy import select

from tik.connector import mortgage as connector_mortgage
from tik.db.base import Base
from tik.db.enums import ImportStatus, Role
from tik.db.models import LoanNotice, LoanYear
from tik.demo.writers.mortgages import mortgage_notice_pdf, mortgage_yearly_pdf
from tik.importers.added_mortgage import INTEREST_TOTAL, LOAN_FIGURES, NOTICE_FIGURES, VERSION
from tik.reconcile.freshness import local_today

from ..test_added_mortgage import Figure, figure, figures, figures_now, from_bank, loan
from .connector import Assistant
from .test_auth import db, error, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_connector_rows import account, get, imports, of_home, paid, prepared, ready  # noqa: F401
from .test_imports import commit
from .test_properties import add as add_home
from .uploads import previews_made

pytestmark = pytest.mark.postgres  # access control, locks and the queue

BOUGHT = {"date": "2022-01-01", "amount": "1000000", "kind": "purchase"}
NUMBER = "12-3456789-01"


def flat(a: Assistant, **over: Any) -> int:
    said = {"name": "Flat", "first_value": BOUGHT, **over}
    return int(add_home(a.browser.client, **said)["account_id"])


def yearly(*loans: Any, year: int = 2023, **changed: Figure | None) -> dict[str, Any]:
    listed = [{"number": x.number, "figures": figures(x, **changed)} for x in loans or [loan()]]
    return {"statement": {"year": year, "balance_date": f"{year}-12-31", "loans": listed}}


def monthly(interest: str = "500", month: str = "2023-01", account: str = "123456") -> Any:
    return {"notice": {"bank_account": account, "month": month,
                       "figures": [figure("interest", interest), figure("fees", "4")]}}  # fmt: skip


def stage(a: Assistant, home: int, said: dict[str, Any], **over: Any) -> tuple[Any, str]:
    resp = a.call("stage_mortgage", **{"account_id": home, "source": "the bank's", **said, **over})
    assert resp.status_code == 200, resp.text
    found = resp.json()["result"]
    assert found["isError"] is False, found
    return found["structuredContent"], found["content"][0]["text"]


def refusal(a: Assistant, home: int, said: dict[str, Any], **over: Any) -> str:
    sent = {"account_id": home, "source": "the bank's", **said, **over}
    body = a.call("stage_mortgage", **sent).json()
    if "error" in body:
        return json.dumps(body["error"])
    assert body["result"]["isError"] is True, body
    return str(body["result"]["content"][0]["text"])


def number(data: dict[str, Any]) -> int:
    return int(data["id"].removeprefix("mortgage-"))


def shown(a: Assistant, data: dict[str, Any]) -> dict[str, Any]:
    previews_made()
    found: dict[str, Any] = get(a, f"/api/imports/{number(data)}")["preview"]
    return found


def codes(preview: dict[str, Any]) -> list[str]:
    return [n["code"] for n in preview["conflicts"]]


def save(a: Assistant, data: dict[str, Any]) -> None:
    done = commit(a.browser.client, number(data), seen=shown(a, data)["token"],
                  confirm_removals=True)  # fmt: skip
    assert done.status_code == 200, done.text


def bank(a: Assistant, home: int, data: bytes) -> None:
    imp = from_bank(a.browser.client, home, data)
    done = commit(a.browser.client, imp["id"], seen=imp["preview"]["token"], confirm_removals=True)
    assert done.status_code == 200, done.text


def test_a_statement_and_a_notice_give_what_the_banks_files_give(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    before = get(a, "/api/properties")
    data, text = stage(a, home, yearly())
    assert (data["status"], data["kind"], data["loans"]) == ("waiting", "statement", 1)
    assert (data["start"], data["end"]) == ("2023-01-01", "2023-12-31")
    assert data["to_settle"] == [] and "Nothing was saved" in text and data["approve_at"] in text
    assert data["notes"] == [connector_mortgage.SEEN_IN_TIK]
    [imp] = imports(a)
    assert imp.status is ImportStatus.STAGED and imp.parser_version == VERSION
    assert imp.connection_id is not None and imp.uploaded_by is not None
    [card] = get(a, "/api/imports/pending")["imports"]
    assert card["preview"]["ready"] and card["preview"]["mortgage"]["assistant"] == "Helper"
    [listed] = prepared(a)
    assert (listed["id"], listed["status"], listed["can_replace"]) == (data["id"], "waiting", True)
    assert listed["what"].startswith("a mortgage document from")
    assert get(a, "/api/properties") == before
    save(a, data)
    month, text = stage(a, home, monthly())
    assert (month["kind"], month["loans"], month["end"]) == ("notice", 0, "2023-01-31")
    assert "123456" not in text
    save(a, month)
    assert [p["status"] for p in prepared(a)] == ["saved", "saved"]
    mine = figures_now(a.browser.client)
    assert D(mine["owed"]) == -588000 and D(mine["estimate"]["owed"]) == 588000

    gone = a.browser.client.delete(f"/api/properties/{home}?rows=14")
    assert gone.status_code == 204, gone.text
    home = flat(a)
    bank(a, home, mortgage_yearly_pdf([loan()], 2023))
    bank(a, home, mortgage_notice_pdf(1, 2023, D(500), D(4), account="123456"))
    assert figures_now(a.browser.client) == mine


def test_what_isnt_whole_or_doesnt_add_up_is_refused(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    said = refusal(a, home, yearly(month_1=figure("month_1", "1501")))
    assert "loan 1" in said and "months don't add up" in said and "about mortgage" in said
    assert "must state owed_arrears" in refusal(a, home, yearly(owed_arrears=None))
    assert "'owed' has no amount" in refusal(a, home, yearly(owed={"name": "owed"}))
    unsaid = figure("owed", "588000", source_text="")
    assert "needs the words" in refusal(a, home, yearly(owed=unsaid))
    assert "literal_error" in refusal(a, home, yearly(owed=figure("grants", "1")))
    assert "pattern" in refusal(a, home, yearly(owed=figure("owed", "588000") | {"amount": "1,0"}))
    assert "isn't whole" in refusal(a, home, yearly(loan(number="****1234")))
    assert "listed twice" in refusal(a, home, yearly(loan(), loan()))
    wrong = yearly()
    wrong["statement"]["balance_date"] = "2023-11-30"
    assert "end of the payments' year" in refusal(a, home, wrong)
    notice = monthly()
    notice["notice"]["figures"].append(figure(INTEREST_TOTAL, "501"))
    assert "its own table" in refusal(a, home, notice)
    assert "either `statement` or `notice`" in refusal(a, home, {})
    assert "either `statement` or `notice`" in refusal(a, home, yearly() | monthly())
    assert "`source`" in refusal(a, home, yearly(), source=" ")
    assert "hasn't ended" in refusal(a, home, yearly(year=local_today().year))
    assert "hasn't ended" in refusal(a, home, monthly(month=f"{local_today():%Y-%m}"))
    assert "only a property" in refusal(a, account(a), yearly())
    assert "no account 987654" in refusal(a, 987654, yearly())
    dollars = flat(a, name="Abroad", country="US")
    assert "shekels only" in refusal(a, dollars, yearly())
    assert imports(a) == []


def test_an_unclear_figure_waits_and_is_sent_again(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    unclear = {"name": "month_2", "unclear": True, "source_text": "smudged"}
    first, text = stage(a, home, yearly(month_2=unclear))
    assert len(first["to_settle"]) == 1 and "`replaces`" in text
    assert codes(shown(a, first)) == ["prepared_mortgage_unclear"]
    second, _ = stage(a, home, yearly(), replaces=first["id"])
    assert second["to_settle"] == [] and shown(a, second)["ready"]
    assert {p["id"]: p["status"] for p in prepared(a)} == {
        first["id"]: "replaced", second["id"]: "waiting",
    }  # fmt: skip
    assert "doesn't wait any more" in refusal(a, home, monthly(), replaces=first["id"])
    assert "sent no batch" in refusal(a, home, monthly(), replaces="mortgage-999")


def test_the_same_document_twice_is_one(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    first, _ = stage(a, home, yearly())
    again, text = stage(a, home, yearly())
    assert (again["status"], again["id"]) == ("already_waiting", first["id"])
    assert "Nothing new" in text
    save(a, first)
    again, text = stage(a, home, yearly())
    assert (again["status"], again["id"]) == ("already_saved", first["id"]) and "was saved" in text
    assert len(imports(a)) == 1
    # Removed on Data, it can be sent again.
    path = f"/api/imports/{number(first)}"
    seen = {"seen": get(a, f"{path}/removal")["token"]}
    assert a.browser.client.post(f"{path}/remove-rows", json=seen).status_code == 204
    assert prepared(a)[0]["status"] == "removed"
    second, _ = stage(a, home, yearly())
    assert second["status"] == "waiting"


@pytest.mark.parametrize("theirs", [NUMBER, "98-7654321-09"])
def test_sent_again_it_does_not_say_whether_the_bank_has_the_number(
    ready: Assistant, theirs: str
) -> None:
    a, home = ready, flat(ready)
    account = {NUMBER: "123456"}.get(theirs, "987654")
    for sent, own in (
        (yearly(), mortgage_yearly_pdf([loan(number=theirs)], 2023)),
        (monthly(), mortgage_notice_pdf(1, 2023, D(500), D(4), account=account)),
    ):
        first, _ = stage(a, home, sent)
        save(a, first)
        bank(a, home, own)
        again, text = stage(a, home, sent)
        assert (again["status"], again["id"], again["notes"]) == ("already_saved", first["id"], [])
        assert "another `source`" in text
        assert stage(a, home, sent, source="read again")[0]["status"] == "waiting"


def test_documents_sent_one_after_another_all_get_their_preview(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    for year in (2022, 2023, 2024):
        stage(a, home, yearly(year=year))
    stage(a, home, monthly())
    stage(a, home, monthly("501"))
    previews_made()
    waiting = get(a, "/api/imports/pending")
    assert len(waiting["imports"]) == 5
    assert [i["preview_outdated"] for i in waiting["imports"]] == [False] * 5


def test_the_banks_own_file_stays(a: Assistant) -> None:
    b, home = a.browser, flat(a)
    a.connect(pid(b), "prepare", "details")
    bank(a, home, mortgage_yearly_pdf([loan()], 2023))
    bank(a, home, mortgage_notice_pdf(1, 2023, D(500), D(0), account="123456"))
    kept = len(imports(a))
    # Also when the assistant wrote the loan's number otherwise.
    for number_ in (NUMBER, "12 3456789 01"):
        said = refusal(a, home, yearly(loan(number=number_), loan(number="12-3456789-02")))
        assert "better source" in said and NUMBER in said and "2023" in said
    assert "01/2023" in refusal(a, home, monthly())
    assert len(imports(a)) == kept
    assert stage(a, home, yearly(loan(number="12-3456789-02")))[0]["to_settle"] == []


def test_without_details_nothing_tells_a_number_or_a_saved_figure(a: Assistant) -> None:
    """A loan's or a bank account's number that tik has, and one it doesn't, get the same answer."""
    b, home = a.browser, flat(a)
    second = flat(a, name="Other")
    a.connect(pid(b), "prepare")
    bank(a, home, mortgage_yearly_pdf([loan()], 2023))
    bank(a, home, mortgage_notice_pdf(1, 2023, D("777.77"), D(0), account="123456"))

    def said(home: int, sent: dict[str, Any]) -> tuple[Any, Any, list[str]]:
        data, _ = stage(a, home, sent)
        return data["to_settle"], data["notes"], codes(shown(a, data))

    for home_, sent, known, code in (
        (home, yearly(), yearly(loan(number="98-7654321-09")), "prepared_loan_in_bank_file"),
        (home, monthly(), monthly(account="987654"), "prepared_notice_in_bank_file"),
        (second, yearly(), yearly(loan(number="98-7654321-09")), None),
    ):
        there, not_there = said(home_, sent), said(home_, known)
        assert there[:2] == not_there[:2]
        assert there[2] == ([code] if code else []) and not_there[2] == []
        assert "777" not in json.dumps(there)
    a.connect(pid(b), "prepare", "details")
    data, _ = stage(a, second, yearly(loan("1")))
    assert "1.00 ILS owed on 31/12/2023" in data["notes"][0]
    assert any("Flat" in n for n in data["notes"])  # the loan is on another property too


def test_only_a_manager_with_the_permission_sends(a: Assistant) -> None:
    b, home = a.browser, flat(a)
    family = pid(b)
    a.connect(family, "details")
    sent = {"account_id": home, "source": "s", **yearly()}
    assert a.call("stage_mortgage", **sent).status_code == 403
    a.connect(family, "prepare")
    data, _ = stage(a, home, yearly())
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    assert b.client.post(f"/api/imports/{number(data)}/commit", json={}).status_code == 403


def test_staging_changes_only_what_is_prepared(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    used = {"imports", "connections", "connector_tokens", "users", "analytics_cache",
            "data_version", "staged_transactions"}  # fmt: skip

    def others() -> dict[str, list[str]]:
        with db(a.browser.client).sessions() as s:
            return {
                t.name: sorted(map(repr, s.execute(select(t)).all()))
                for t in Base.metadata.sorted_tables
                if t.name not in used
            }

    before = others()
    first, _ = stage(a, home, yearly())
    stage(a, home, yearly(loan("1")), replaces=first["id"])
    stage(a, home, monthly())
    assert others() == before
    with db(a.browser.client).sessions() as s:
        assert s.scalars(select(LoanYear)).all() == s.scalars(select(LoanNotice)).all() == []


def test_the_schema_names_every_figure_that_is_read() -> None:
    assert get_args(connector_mortgage.LoanFigure) == LOAN_FIGURES
    assert get_args(connector_mortgage.NoticeFigure) == (*NOTICE_FIGURES, INTEREST_TOTAL)
    assert len(LOAN_FIGURES) == 26


def test_missing_statements_are_said_with_the_tool(a: Assistant) -> None:
    home = flat(a)
    waits = flat(a, name="No statement", has_mortgage=True)
    paid_off = flat(a, name="Paid off")
    bank(a, home, mortgage_yearly_pdf([loan()], 2022))
    bank(a, home, mortgage_yearly_pdf([loan("576000")], 2024))
    bank(a, paid_off, mortgage_yearly_pdf([loan("0", "98-7654321-09")], 2023))
    a.connect(pid(a.browser))
    found = a.call("list_missing").json()["result"]
    said = [m for m in found["structuredContent"]["missing"] if m["kind"] == "mortgage_statement"]
    assert all("stage_mortgage" in m["helps"] for m in said)
    last = local_today().year - 1
    assert [(m["account"]["id"], m["start"], m["end"]) for m in said] == [
        *((home, f"{y}-01-01", f"{y}-12-31") for y in (2023, *range(2025, last + 1))),
        (waits, None, None),
    ]
    assert "576" not in found["content"][0]["text"]
