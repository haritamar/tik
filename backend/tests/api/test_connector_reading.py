"""The connector's basic reading tools (docs/plan/21, "Tools"): what each answers, and that without
full details no balance, return or account number is in any of them. Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

import inspect
import json
import re
from collections.abc import Iterator
from datetime import date, timedelta
from itertools import permutations
from typing import Any, get_args

import pytest
from sqlalchemy import delete, select, update

from tik import waiting
from tik.analytics.series import month_end
from tik.api.analytics_schemas import MessageOut, PriceGapOut
from tik.api.routes import datahealth
from tik.connector import accounts, missing, tools
from tik.connector.instructions import PROPERTY_ROW_ACTIONS, ROW_ACTIONS, TEXTS
from tik.connector.names import HIDDEN, hide_long_numbers, hide_parts
from tik.connector.permissions import Permission
from tik.connector.questions import TYPES
from tik.connector.rows import Action
from tik.connector.server import INSTRUCTIONS
from tik.db.base import Base
from tik.db.enums import (
    AccountKind,
    ImportStatus,
    Institution,
    KindSource,
    PropertyItem,
    Role,
    SecurityKind,
    TransactionType,
)
from tik.db.models import Account, Import, LoanNotice, LoanYear, Portfolio, Security, Transaction
from tik.importers.manual import ACTIONS, PROPERTY_ACTIONS
from tik.ingest.added_checks import ALIKE_DAYS, RARE_DAYS
from tik.reconcile import fund_questions, health
from tik.reconcile.freshness import local_today

from .. import test_mortgage_notices as mortgages
from .. import test_same_fund as funds
from .. import test_track_estimate as pensions
from ..analytics.test_known import World
from ..test_property_rows import rows_file
from .connector import Assistant
from .connector_portfolio import KINDS, Made, brokerage, questions_of_every_kind
from .test_auth import db, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_imports import commit, staged, upload
from .test_people import ADMIN, MANAGER
from .test_properties import add

# Access control; on Postgres the figures are stored, and checked against fresh ones.
pytestmark = [pytest.mark.postgres, pytest.mark.stored_figures]

NAMES = ["get_instructions", "list_accounts", "list_open_questions", "list_missing",
         "list_prepared"]  # fmt: skip
# Those that need full details: `test_connector_figures.py`.
DETAILS = ["get_summary", "get_returns", "get_costs", "get_allocation", "list_transactions"]
PREPARE = [
    "send_file",
    "fetch_report",
    "stage_rows",
    "stage_property_values",
    "stage_comparable_sales",
    "stage_mortgage",
    "propose_answers",
    "propose_property",
    "propose_property_details",
    "propose_value_correction",
    "propose_account",
    "suggest_security_facts",
    "withdraw_suggestion",
]  # `test_connector_rows.py`, `test_connector_values.py`, `test_connector_sales.py`,
# `test_connector_mortgage.py`, `test_connector_homes.py`, `test_connector_fetching.py`,
# `test_connector_value_corrections.py`, `test_connector_new_accounts.py`,
# `test_proposals.py` and `test_suggestions.py`
SETTINGS = ["update_account"]  # `test_account_changes.py`


def result(a: Assistant, tool: str, **arguments: Any) -> tuple[dict[str, Any], str]:
    """The structured data and the text of an answer."""
    resp = a.call(tool, **arguments)
    assert resp.status_code == 200, resp.text
    found = resp.json()["result"]
    assert found["isError"] is False, found
    [content] = found["content"]
    return found["structuredContent"], content["text"]


def everything(a: Assistant) -> str:
    """All that the reading tools answer, as sent."""
    said = [a.call("get_instructions", about=about).text for about in TEXTS]
    return "\n".join(said + [a.call(name).text for name in NAMES[1:]])


def made(a: Assistant, portfolio_id: int | None = None) -> Made:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        return questions_of_every_kind(s, s.get_one(Portfolio, portfolio_id or pid(b)))


def test_the_tools_are_listed_with_what_they_answer(a: Assistant) -> None:
    a.connect(pid(a.browser))
    found = {t["name"]: t for t in a.rpc("tools/list").json()["result"]["tools"]}
    assert list(found) == NAMES + DETAILS + PREPARE + SETTINGS
    for tool in found.values():
        assert tool["title"] and tool["description"]
        assert tool["annotations"]["readOnlyHint"] is (tool["name"] in NAMES + DETAILS)
        assert tool["annotations"].get("destructiveHint") is not True
        assert tool["outputSchema"]["type"] == "object" and tool["outputSchema"]["properties"]


def says_all(text: str, items: list[dict[str, Any]]) -> None:
    """Every value of each item is in the item's own part of the text."""
    parts = re.split(r"\n- ", text)[1:]
    assert len(parts) == len(items)

    def values(value: Any) -> Iterator[str]:
        if isinstance(value, dict):
            for v in value.values():
                yield from values(v)
        elif isinstance(value, list):
            for v in value:
                yield from values(v)
        elif value is not None and not isinstance(value, bool):
            yield str(value)

    for part, item in zip(parts, items, strict=True):
        for value in values(item):
            if re.fullmatch(r"\d{4}-\d\d-\d\d", value):
                value = f"{date.fromisoformat(value):%d/%m/%Y}"
            assert value in part or value.replace("_", " ") in part, (value, part)


def test_an_empty_portfolio(a: Assistant) -> None:
    a.connect(pid(a.browser))
    data, text = result(a, "list_accounts")
    assert data == {"accounts": [], "numbers_left_out": True}
    assert "no accounts yet" in text
    data, text = result(a, "list_open_questions")
    assert data["questions"] == [] and "no open questions" in text
    data, text = result(a, "list_missing")
    assert data["missing"] == [] and "nothing missing" in text
    data, text = result(a, "list_prepared")
    assert data == {"prepared": []} and "Nothing was sent" in text


# --- what may be read --------------------------------------------------------------------------


def figures(a: Assistant) -> set[str]:
    """The amounts of money on the pages of the portfolio, as the routes give them."""
    found: set[str] = set()

    def look(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                look(v, k)
        elif isinstance(value, list):
            for v in value:
                look(v, key)
        elif isinstance(value, str) and re.fullmatch(r"-?\d+(\.\d+)?", value):
            found.add(value.lstrip("-"))

    for page in ("summary", "returns", "costs", "allocation"):
        resp = a.browser.client.get(f"/api/analytics/{page}")
        assert resp.status_code == 200, resp.text
        look(resp.json())
    return found


def test_without_details_no_balance_return_or_account_number_is_in_any_answer(
    a: Assistant,
) -> None:
    found = made(a)
    with db(a.browser.client).sessions.begin() as s:  # a number, and its end, typed into a name
        named = s.get_one(Account, found.accounts["Broker"])
        named.display_name = f"Broker {named.external_account_no}"
        s.get_one(Account, found.accounts["Emptied"]).display_name = f"Old {found.numbers[0][-4:]}"
    a.connect(pid(a.browser))
    assert {q["kind"] for q in result(a, "list_open_questions")[0]["questions"]} == KINDS
    said = everything(a)
    for number in found.numbers:
        assert number not in said and number[-4:] not in said and "8391" not in said
    for name in found.file_names:
        assert name not in said
    assert "66.55" not in said  # the amount of the row whose action isn't known
    # Long enough to be no day, unit or count that happens to be the same.
    amounts = {x for x in figures(a) if len(x) >= 5}
    assert len(amounts) > 3
    # What the questions ask about is shown: the money that moved.
    assert [x for x in sorted(amounts) if re.search(rf"(?<![\d.]){re.escape(x)}(?![\d.])", said)
            and x != "4321"] == []  # fmt: skip
    assert f"Broker {HIDDEN}" in said and f"Old {HIDDEN}" in said


def test_numbers_are_listed_only_with_full_details(a: Assistant) -> None:
    b, found = a.browser, made(a)
    a.connect(pid(b))
    data, text = result(a, "list_accounts")
    assert data["numbers_left_out"] is True
    assert {x["number"] for x in data["accounts"]} == {None}
    assert "left out" in text and "connect this assistant to tik again and tick" in text
    [connection] = b.client.get("/api/connector/connections").json()
    a.connect(pid(b), "details", renew=connection["id"])
    data, text = result(a, "list_accounts")
    assert data["numbers_left_out"] is False and "left out" not in text
    assert sorted(x["number"] for x in data["accounts"]) == sorted(found.numbers)
    assert all(f"number {n}" in text for n in found.numbers)
    # Turned off in Settings, it stops at the next call.
    resp = b.client.patch(
        f"/api/connector/connections/{connection['id']}", json={"turn_off": "details"}
    )
    assert resp.status_code in (200, 204), resp.text
    assert {x["number"] for x in result(a, "list_accounts")[0]["accounts"]} == {None}


def test_the_wording_matches_the_consent_pages(a: Assistant) -> None:
    """What the assistant tells the person to tick is what the page says."""
    from tik.config import REPO_ROOT

    english = (REPO_ROOT / "frontend/src/i18n/en.json").read_text(encoding="utf-8")
    [words] = re.findall(r'tick "(.+?)"', accounts.NUMBERS_LEFT_OUT)
    assert json.dumps(words, ensure_ascii=False)[1:-2] in english


@pytest.mark.parametrize("email", [MANAGER, ADMIN])
def test_a_token_answers_only_about_its_portfolio(a: Assistant, email: str) -> None:
    """Also an admin's: what others hold, and what only an admin is asked, never shows."""
    b = a.browser
    b.enter(email)
    mine, second = b.portfolio("Mine"), b.portfolio("Second")
    theirs = made(a, second)
    with db(b.client).sessions.begin() as s:
        shared = s.get_one(Security, theirs.securities["old"])
        own = brokerage(s, s.get_one(Portfolio, mine), "My own")
        funds.buy(s, own, shared)  # now two portfolios hold it, so only an admin is asked
    a.connect(mine)
    said = everything(a)
    assert "My own" in said
    assert not any(f'"{name}"' in said or f"{name} (account" in said for name in theirs.accounts)
    assert "what_security" not in said and "Example Index ETF" not in said
    assert result(a, "list_open_questions")[0]["questions"] == []
    if email == ADMIN:  # the app does ask them
        asked = b.client.get("/api/health/kinds", headers={"X-Tik-Portfolio": str(mine)}).json()
        assert [q["shared"] for q in asked] == [True]
    other = Assistant(b)
    other.connect(second)
    kinds = {q["kind"] for q in result(other, "list_open_questions")[0]["questions"]}
    assert kinds == KINDS - {"what_security"}
    assert "My own" not in everything(other)


def test_reading_changes_nothing(a: Assistant) -> None:
    made(a)
    a.connect(pid(a.browser), "details")

    def stored() -> dict[str, list[Any]]:
        skip = {"analytics_cache", "connections", "connector_tokens", "users"}  # last used, when
        with db(a.browser.client).sessions() as s:
            return {
                t.name: sorted(map(repr, s.execute(select(t)).all()))
                for t in Base.metadata.sorted_tables
                if t.name not in skip
            }

    before = stored()
    everything(a)
    for name in DETAILS:
        result(a, name)
    assert stored() == before


# --- the questions -----------------------------------------------------------------------------


def by_kind(a: Assistant) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for q in result(a, "list_open_questions")[0]["questions"]:
        out.setdefault(q["kind"], []).append(q)
    return out


def test_the_questions_are_those_data_counts(a: Assistant) -> None:
    b = a.browser
    made(a)
    a.connect(pid(b))
    data, text = result(a, "list_open_questions")
    counts = b.client.get("/api/health/open-counts").json()
    assert len(data["questions"]) == counts["questions"] + counts["held_files"]
    ids = [q["id"] for q in data["questions"]]
    assert len(set(ids)) == len(ids)
    with db(b.client).sessions() as s:
        from tik.config import get_settings

        asked = [w.key for w in waiting.questions(s, get_settings(), pid(b))]
    assert ids[:-1] == asked and ids[-1].startswith("labels:")
    assert data["can_answer"] is True and data["answered_at"].endswith("/#/data")
    # The text says all of it.
    for q in data["questions"]:
        assert q["id"] in text and q["question"] in text and q["why"] in text
        assert len({o["answer"] for o in q["answers"]}) == len(q["answers"]) >= 1
        assert all(f"{o['answer']}: {o['means']}" in text for o in q["answers"])
        assert all(x["name"] in q["question"] for x in q["securities"])
    says_all(text, data["questions"])


def test_each_question_says_what_it_asks_and_what_the_answers_do(a: Assistant) -> None:
    found = made(a)
    a.connect(pid(a.browser))
    asked = by_kind(a)

    def answers(q: dict[str, Any]) -> list[str]:
        return [o["answer"] for o in q["answers"]]

    [quiet] = asked["quiet_days"]
    assert quiet["accounts"] == [{"id": found.accounts["Quiet"], "name": "Quiet"}]
    assert (quiet["start"], quiet["end"]) == ("2025-06-21", "2025-06-30")
    assert answers(quiet) == ["none", "some"]

    [split] = asked["split_or_trade"]
    assert "from 10 to 100" in split["question"] and answers(split) == ["split", "trade"]

    transfers = {
        q["securities"][0]["id"] if q["securities"] else None: q for q in asked["transfer"]
    }
    money = transfers.pop(None)
    assert "ILS 4321 left Sent money" in money["question"]
    assert [x.split(":")[0] for x in answers(money)] == ["pair", "not_a_transfer"]
    assert "arrived in Got money" in money["answers"][0]["means"]
    ids, taker = found.securities, found.accounts["Got units"]
    assert set(transfers) == {ids["paired"], ids["held"], ids["gone"]}
    assert "40 units of S7300010" in transfers[ids["paired"]]["question"]
    assert [x.split(":")[0] for x in answers(transfers[ids["paired"]])] == ["pair"]
    assert "Got units" in transfers[ids["paired"]]["answers"][0]["means"]
    outcomes = ["sold", "given", "elsewhere"]
    assert answers(transfers[ids["held"]]) == [f"arrival:{taker}", *outcomes]
    assert answers(transfers[ids["gone"]]) == outcomes

    [track] = asked["pension_track"]
    assert answers(track) == ["track:5001", "none_of_these"]
    assert "the closest to the report's name" in track["answers"][0]["means"]
    assert 'for 2025 names the track "A general track"' in track["why"]

    [closed] = asked["closed_account"]
    assert answers(closed) == ["closed", "kept_open"] and closed["start"] == "2025-10-31"
    [fund] = asked["same_fund"]
    assert answers(fund) == ["same", "different"] and "can't be undone" in str(fund["answers"])
    assert {s["id"] for s in fund["securities"]} == {ids["one"], ids["other"]}
    [what] = asked["what_security"]
    assert answers(what) == ["bond", "mutual_fund", "money_market", "stock", "etf"]

    [action] = asked["unknown_action"]
    assert action["actions"] == [
        {"action": "An odd action", "description": f"fee for account {HIDDEN}"}
    ]
    assert "An odd action" in action["question"] and "BUY" in answers(action)


def test_a_pension_that_names_no_track_or_another_than_before(a: Assistant) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        portfolio = s.get_one(Portfolio, pid(b))
        pensions.add_track(s, {"2026-01": "1.0"}, 5001, name="A general track")
        pensions.base(s, portfolio)
        pensions.base(s, portfolio, track_name="Ages 50-60")
        moved = pensions.base(s, portfolio, track_name="A general track")
        pensions.add_track(s, {"2026-01": "1.0"}, 5002, name="Another track")
        pensions.link(s, moved, 5002)
        moved.pension_track_asked_name = "Another track"
    a.connect(pid(b))
    assert any('"Ages 50-60"' in q["why"] for q in by_kind(a)["pension_track"])
    whys = [q["why"] for q in by_kind(a)["pension_track"]]
    assert "Its reports don't name the track." in whys[0]


def test_a_viewer_reads_the_questions_and_cant_answer(a: Assistant) -> None:
    b = a.browser
    family = pid(b)
    made(a)
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    a.connect(family)
    data, text = result(a, "list_open_questions")
    assert data["can_answer"] is False and len(data["questions"]) > 5
    assert "someone who manages it can" in text


def test_a_file_whose_preview_is_being_made_again_still_asks(a: Assistant) -> None:
    found = made(a)
    with db(a.browser.client).sessions.begin() as s:
        s.execute(update(Import).where(Import.preview_json.is_not(None)).values(preview_json={}))
    a.connect(pid(a.browser))
    [q] = by_kind(a)["unknown_action"]
    assert q["actions"] == [] and "still reading the file again" in q["question"]
    assert q["accounts"][0]["id"] == found.accounts["Quiet"]


def test_every_type_a_movement_may_be_is_offered() -> None:
    assert set(TYPES) == set(TransactionType) - {TransactionType.UNKNOWN}


# --- the accounts ------------------------------------------------------------------------------


def test_the_days_a_row_may_be_added_on(a: Assistant, monkeypatch: pytest.MonkeyPatch) -> None:
    b = a.browser
    today = date(2026, 12, 1)
    monkeypatch.setattr(accounts, "local_today", lambda: today)
    with db(b.client).sessions.begin() as s:
        portfolio = s.get_one(Portfolio, pid(b))
        w = World(s)
        s.delete(w.portfolio)
        w.portfolio = portfolio
        w.count = 2000
        broker = brokerage(s, portfolio, "Broker")
        w.file(broker, period=(date(2024, 1, 1), date(2024, 6, 30)))
        w.file(broker, period=(date(2024, 7, 1), date(2024, 12, 31)))
        w.file(broker, period=(date(2025, 3, 1), date(2025, 12, 31)))
        typed = w.file(broker, period=(date(2022, 1, 1), date(2022, 12, 31)))
        typed.parser_version = "manual-1"
        brokerage(s, portfolio, "Nothing yet")
        brokerage(s, portfolio, "Coins", institution=Institution.KRAKEN)
        pension = pensions.pension_account(s, portfolio, "Pension")
        for start, end in ((date(2023, 1, 1), date(2023, 12, 31)),
                           (date(2025, 1, 1), date(2025, 12, 31))):  # fmt: skip
            pensions.report(s, pension, start, end, "1000.00")
        still = pensions.pension_account(s, portfolio, "No movements")
        quiet = pensions.report(s, still, date(2024, 1, 1), date(2024, 12, 31), "0")
        s.execute(delete(Transaction).where(Transaction.import_id == quiet.id))
    home = b.client.post("/api/properties", json={
        "name": "Flat", "country": "IL", "occupancy": "rented", "city": "Haifa",
        "street": "5 Invented St", "area_sqm": "71.5",
        "first_value": {"date": "2023-05-01", "amount": "1234567", "kind": "purchase"},
    })  # fmt: skip
    assert home.status_code == 201, home.text
    a.connect(pid(b))
    data, text = result(a, "list_accounts")
    by_name = {x["name"]: x for x in data["accounts"]}

    def days(name: str) -> list[tuple[str | None, str, str]]:
        return [(d["start"], d["end"], d["counts_as"]) for d in by_name[name]["row_days"]]

    assert days("Broker") == [
        (None, "2023-12-31", "history"),
        ("2024-01-01", "2024-12-31", "correction"),
        ("2025-03-01", "2025-12-31", "correction"),
    ]
    assert days("Nothing yet") == [(None, "2026-12-01", "history")]
    assert days("Coins") == []
    assert days("Pension") == [
        (None, "2022-12-31", "history"),
        ("2024-01-01", "2024-12-31", "correction"),
        ("2026-01-01", "2026-12-01", "correction"),
    ]
    assert days("No movements") == [
        (None, "2023-12-31", "history"),
        ("2025-01-01", "2026-12-01", "correction"),
    ]
    assert days("Flat") == [("2023-05-01", "2026-12-01", "property")]
    assert by_name["Flat"]["property"] == {
        "country": "IL", "city": "Haifa", "street": "5 Invented St", "area_sqm": "71.5",
        "occupancy": "rented", "has_mortgage": None, "house_price_index": "district",
            "sales_link": None, "land_parcel": None,
        "values": [{"id": 1, "day": "2023-05-01", "month_only": False, "kind": "purchase",
                    "amount": None}],
    }  # fmt: skip
    assert by_name["Flat"]["covered"] == [{"start": "2023-05-01", "end": "2026-12-01"}]
    assert by_name["Broker"]["covered"][0] == {"start": "2022-01-01", "end": "2022-12-31"}
    assert by_name["Broker"]["property"] is None and by_name["Flat"]["expected_report"] is None
    assert "1234567" not in text and "5 Invented St, Haifa, IL; 71.5 m²; rented" in text
    assert text.count("a payment of the price also from before it") == 1  # the flat's only
    assert "any day up to 31/12/2023 (as history)" in text and "no row can be added" in text
    assert by_name["Pension"]["kind"] == AccountKind.PENSION


def test_an_accounts_text_says_what_its_data_says(a: Assistant) -> None:
    found = made(a)
    b = a.browser
    b.client.put(f"/api/health/closed/{found.accounts['Emptied']}",
                 json={"closed": True, "data_as_of": "2025-10-31"})  # fmt: skip
    a.connect(pid(b), "details")
    data, text = result(a, "list_accounts")
    [emptied] = [x for x in data["accounts"] if x["name"] == "Emptied"]
    assert emptied["closed"] is True and emptied["cash_in_account"] is False
    says_all(text, data["accounts"])
    assert emptied["expected_report"] is None
    assert "closed, so no report is expected" in text
    assert "takes no deposit or withdrawal rows" in text
    assert data["accounts"][0]["id"] == min(found.accounts.values())


# --- what is missing ---------------------------------------------------------------------------


def test_missing_reports_prices_and_facts(a: Assistant, monkeypatch: pytest.MonkeyPatch) -> None:
    b = a.browser
    made(a)
    today = local_today()
    with db(b.client).sessions.begin() as s:
        portfolio = s.get_one(Portfolio, pid(b))
        w = World(s)
        s.delete(w.portfolio)
        w.portfolio = portfolio
        w.count = 3000
        fund = w.security("7300050", {})
        fund.kind, fund.name = SecurityKind.MUTUAL_FUND, "A fund"
        foreign = w.security("7300051", {}, currency="USD")
        foreign.name = "A foreign fund"
        holder = brokerage(s, portfolio, "Holder")
        start = today - timedelta(days=200)
        w.file(holder, period=(start, start + timedelta(days=20)))
        w.file(holder, period=(start + timedelta(days=60), today))
        w.holdings(holder, today, {fund: "5", foreign: "6"}, cash="0")
        brokerage(s, portfolio, "Nothing yet")
        ids = {"fund": fund.id, "foreign": foreign.id}
    # (An account with a gap says nothing of what it holds.)
    monkeypatch.setattr(fund_questions, "held_security_ids", lambda *_: set(ids.values()))
    monkeypatch.setattr("tik.connector.missing.held_security_ids", lambda *_: {ids["fund"]})
    a.connect(pid(b))
    data, text = result(a, "list_missing")
    items: dict[str, list[dict[str, Any]]] = {}
    for m in data["missing"]:
        items.setdefault(m["kind"], []).append(m)
        assert m["what"] in text and m["helps"] in text

    says_all(text, data["missing"])
    overdue = {m["account"]["name"]: m for m in items["report_overdue"]}
    late = overdue["Sent units"]
    assert (late["start"], late["end"], late["due_by"]) == (
        "2026-01-01", "2026-01-31", "2026-02-10")  # fmt: skip
    assert "no report with transactions yet" in overdue["Nothing yet"]["what"]
    assert "isn't counted yet" in overdue["Quiet"]["what"]  # its file waits for an answer
    gap = next(m for m in items["days_not_covered"] if m["account"]["name"] == "Holder")
    assert gap["start"] == str(start + timedelta(days=21))
    assert gap["end"] == str(start + timedelta(days=59))
    assert "history before them isn't counted" in gap["what"]
    [quiet] = [m for m in items["days_not_covered"] if m["account"]["name"] == "Quiet"]
    assert (quiet["start"], quiet["end"]) == ("2025-06-21", "2025-06-30")
    assert len(items["days_not_covered"]) == 2
    assert ids["fund"] in {m["security"]["id"] for m in items["no_fee"]}
    assert ids["foreign"] in {m["security"]["id"] for m in items["no_ticker"]}
    assert [m["security"]["id"] for m in items["no_class"]] == [ids["fund"]]
    unpriced = {m["security"]["id"] for m in items["no_price"]}
    assert unpriced == set(ids.values())
    assert {"Broker", "Holder"} <= {m["account"]["name"] for m in items["no_exchange_rate"]}
    assert data["added_at"].endswith("/#/data") and "never retype one" in text


@pytest.mark.parametrize("held", [None, "25"])
def test_a_failed_check_and_a_missing_holdings_report(a: Assistant, held: str | None) -> None:
    """Data says the account's data is incomplete, so the tool does: without the figures."""
    b = a.browser
    today = local_today()
    with db(b.client).sessions.begin() as s:
        w = World(s)
        s.delete(w.portfolio)
        w.portfolio = s.get_one(Portfolio, pid(b))
        w.count = 4000
        start = today - timedelta(days=100)
        paper = w.security("7300070", {start: "100"})
        paper.kind, paper.kind_source = SecurityKind.STOCK, KindSource.CATALOG
        holder = brokerage(s, w.portfolio, "Holder")
        file = w.file(holder, period=(start, today))
        w.row(file, start + timedelta(days=3), TransactionType.CASH_DEPOSIT, "5432")
        w.row(file, start + timedelta(days=4), TransactionType.BUY, "-1000", paper, "10")
        if held:
            w.holdings(holder, today - timedelta(days=30), {paper: "10"}, cash="4432")
            w.holdings(holder, today - timedelta(days=1), {paper: held}, cash="4432")
    a.connect(pid(b))
    data, text = result(a, "list_missing")
    says_all(text, data["missing"])
    kinds = [m["kind"] for m in data["missing"]]
    assert ("check_failed" in kinds, kinds.count("no_holdings")) == (
        (True, 0) if held else (False, 2)
    )
    assert "nothing missing" not in text and "4432" not in text and "15" not in re.sub(
        r"\d\d/\d\d/\d{4}", "", text)  # fmt: skip
    if held:
        [m] = [m for m in data["missing"] if m["kind"] == "check_failed"]
        assert m["security"]["tase_number"] == "7300070"
        assert "other units than the movements lead to" in m["what"]


def test_any_other_failed_check_is_listed_without_its_figures(
    a: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        brokerage(s, s.get_one(Portfolio, pid(b)), "Holder")
        [found] = datahealth._accounts(s, s.get_one(Portfolio, pid(b)))
    failed = [MessageOut(level=level, text="by 98765", code=code, params=params)
              for level, code, params in (
                  ("fail", "ledger_final_mismatch", {"asset": "XYZ", "amount": "98765"}),
                  ("fail", "transactions_before_opened", {"count": 98765, "date": "2025-02-03"}),
                  ("warning", "adjustment_typed", {"amount": "98765"}))]  # fmt: skip
    changed = found.model_copy(update={"messages": failed, "stale": False})
    monkeypatch.setattr(datahealth, "accounts_check", lambda *_: [changed])
    a.connect(pid(b))
    data, text = result(a, "list_missing")
    says_all(text, data["missing"])
    assert [m["kind"] for m in data["missing"]] == ["check_failed"] * 2
    assert "XYZ" in text and "03/02/2025" in text and "98765" not in text


def test_every_check_listed_is_one_tik_makes() -> None:
    source = inspect.getsource(health)
    assert all(f'"{code}"' in source for code in (*missing.CHECKS, *missing.SAID))
    assert missing.FAILED[0] == "check_failed"


def test_files_only_the_admin_saves_say_so() -> None:
    for text in (missing.FROM_A_FILE, missing.STEPS["tracks_csv"], missing.STEPS["mix"]):
        assert "admin" in text and "added on Data" not in text


def test_an_admins_token_isnt_asked_what_only_an_admin_answers(a: Assistant) -> None:
    b = a.browser
    b.enter(ADMIN)
    mine, second = b.portfolio("Mine"), b.portfolio("Second")
    with db(b.client).sessions.begin() as s:
        one = funds.security(s, tase_number="9012345", name="ABCD LN")
        other = funds.security(s, isin=funds.ISIN, symbol="ABCD", name="Example Index ETF")
        for i in (mine, second):
            portfolio = s.get_one(Portfolio, i)
            funds.buy(s, funds.account(s, portfolio, Institution.EXCELLENCE), one)
            funds.buy(s, funds.account(s, portfolio, Institution.IBKR), other,
                      {"symbol": "ABCD", "listingExchange": "LSEETF"})  # fmt: skip
    asked = b.client.get("/api/health/same-funds", headers={"X-Tik-Portfolio": str(mine)}).json()
    assert len(asked) == 1  # in the app
    a.connect(mine)
    assert result(a, "list_open_questions")[0]["questions"] == []


def test_a_file_being_saved_asks_nothing(a: Assistant) -> None:
    made(a)
    with db(a.browser.client).sessions.begin() as s:
        s.execute(update(Import).where(Import.status == ImportStatus.STAGED)
                  .values(commit_run_id=1))  # fmt: skip
    a.connect(pid(a.browser))
    assert "unknown_action" not in by_kind(a)


def test_estimated_and_missing_prices(a: Assistant, monkeypatch: pytest.MonkeyPatch) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        w = World(s)
        s.delete(w.portfolio)
        funds_ids = [w.security(f"730006{i}", {}).id for i in range(3)]

    def gap(security_id: int, days: int, missing: int, money_market: bool) -> PriceGapOut:
        first, last = date(2025, 2, 2), date(2025, 2, 20)
        return PriceGapOut(
            security_id=security_id, name="x", tase_number="1", days=days, first=first, last=last,
            range_start=first, range_end=last, site="maya", url="https://example.com",
            missing=missing, missing_first=None, missing_last=None, cuts=[],
            money_market=money_market,
        )  # fmt: skip

    found = [gap(funds_ids[0], 9, 2, False), gap(funds_ids[1], 5, 0, True),
             gap(funds_ids[2], 4, 4, False)]  # fmt: skip
    monkeypatch.setattr(datahealth, "prices_check", lambda *_: found)
    a.connect(pid(b))
    data, text = result(a, "list_missing")
    says_all(text, data["missing"])
    assert [(m["kind"], m["security"]["id"]) for m in data["missing"]] == [
        ("price_estimated", funds_ids[0]), ("price_estimated", funds_ids[1]),
        ("no_price", funds_ids[2]),
    ]  # fmt: skip
    first, second, third = data["missing"]
    assert "estimated on 7 of the days" in first["what"] and "2 more days" in first["what"]
    assert "more days" not in second["what"] and "small" in second["helps"]
    assert "no price on 4 of the days" in third["what"] and first["end"] == "2025-02-20"


def test_a_period_tik_estimated_needs_its_report(a: Assistant) -> None:
    from tik.reconcile.unreported import derive_unreported

    b = a.browser
    with db(b.client).sessions.begin() as s:
        account = pensions.pension_account(s, s.get_one(Portfolio, pid(b)), "Pension")
        account.external_account_no = "Pension 5678"  # what a note says the name by
        account.display_name = "Pension 5678"
        pensions.report(s, account, date(2023, 1, 1), date(2023, 12, 31), "1000.00",
                        deposits=[(date(2023, 2, 1), "10.00")])  # fmt: skip
        pensions.report(s, account, date(2025, 1, 1), date(2025, 12, 31), "1300.00",
                        opening="1100.00")  # fmt: skip
        derive_unreported(s, pid(b))
    a.connect(pid(b))
    data, text = result(a, "list_missing")
    [m] = [m for m in data["missing"] if m["kind"] == "period_estimated"]
    assert (m["start"], m["end"]) == ("2024-01-01", "2024-12-31")
    says_all(text, data["missing"])
    assert "5678" not in text and "pension_track_data" in text


def test_a_mortgages_missing_notices_are_suggested_as_on_data(a: Assistant) -> None:
    client = a.browser.client
    portfolio = pid(a.browser)
    home = add(client, name="Flat", first_value=mortgages.BOUGHT)["account_id"]
    add(client, name="No mortgage", first_value=mortgages.BOUGHT)
    files = {f"n{m}": mortgages.notice(m) for m in (1, 2, 3, 4, 7, 9, 10, 11, 12)}
    mortgages.imported(client, home, s=mortgages.statement(owed="0"), **files)

    def on_data() -> list[str]:
        [flat] = [p for p in client.get("/api/properties").json() if p["account_id"] == home]
        months: list[str] = flat["mortgage"]["missing_notices"]
        return months

    assert on_data() == ["2023-05-01", "2023-06-01", "2023-08-01"]
    a.connect(portfolio)

    def suggested() -> list[dict[str, Any]]:
        data, text = result(a, "list_missing")
        if data["missing"]:
            says_all(text, data["missing"])
        return [m for m in data["missing"] if m["kind"] == "mortgage_notices"]

    found = suggested()
    assert [(m["account"], m["start"], m["end"]) for m in found] == [
        ({"id": home, "name": "Flat"}, "2023-05-01", "2023-06-30"),
        ({"id": home, "name": "Flat"}, "2023-08-01", "2023-08-31"),
    ]
    assert all("suggestion" in m["helps"] for m in found)

    assert client.post(f"/api/properties/{home}/notices/dismiss").status_code == 200
    assert on_data() == [] and suggested() == []


def test_months_without_rent(a: Assistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Of a rented property, since the first whole month it is known in, up to the last one."""
    monkeypatch.setattr(missing, "local_today", lambda: date(2023, 9, 15))
    client = a.browser.client
    known = {"date": "2023-01-10", "amount": "900000", "kind": "purchase"}
    home = add(client, name="Home", first_value=known)["account_id"]
    add(client, name="Own", first_value=known, occupancy="lived_in")
    add(client, name="New", first_value={**known, "date": "2023-08-02"})
    rent = [f"{d},rent,owner,ILS,4000,," for d in ("28/02/2023", "01/03/2023", "05/06/2023")]
    imp = staged(upload(client, **{"r.csv": rows_file(*rent)})["r.csv"])
    assert commit(client, imp["id"]).status_code == 200
    a.connect(pid(a.browser))
    data, text = result(a, "list_missing")
    found = [m for m in data["missing"] if m["kind"] == "no_rent"]
    says_all(text, found)
    assert [(m["account"]["id"], m["start"], m["end"]) for m in found] == [
        (home, "2023-04-01", "2023-05-31"),
        (home, "2023-07-01", "2023-08-31"),
    ]
    assert "4000" not in text and "suggestion" in found[0]["helps"]


def test_notices_of_a_year_with_no_statement_yet(a: Assistant) -> None:
    client = a.browser.client
    portfolio = pid(a.browser)
    home = add(client, name="Flat", first_value=mortgages.BOUGHT)["account_id"]
    mortgages.imported(client, home, n1=mortgages.notice(1), n4=mortgages.notice(4))
    [flat] = client.get("/api/properties").json()
    a.connect(portfolio)
    found = [m for m in result(a, "list_missing")[0]["missing"] if m["kind"] == "mortgage_notices"]
    assert found[-2]["start"] == "2023-02-01" and found[-2]["end"] == "2023-03-31"
    last = date.fromisoformat(flat["mortgage"]["missing_notices"][-1])
    assert found[-1]["start"] == "2023-05-01"
    assert date.fromisoformat(found[-1]["end"]) == month_end(last)  # across years
    assert all("once that is in" in m["helps"] for m in found)


def test_notices_that_differ_from_the_statement_are_said_without_the_amount(a: Assistant) -> None:
    client = a.browser.client
    portfolio = pid(a.browser)
    home = add(client, name="Flat", first_value=mortgages.BOUGHT)["account_id"]
    files = {f"n{m}": mortgages.notice(m, interest="612.34") for m in range(1, 13)}
    mortgages.imported(client, home, s=mortgages.statement(owed="0"), **files)
    [flat] = client.get("/api/properties").json()
    [year] = flat["mortgage"]["years"]
    assert year["difference"] == "1348.08"
    a.connect(portfolio)
    data, text = result(a, "list_missing")
    says_all(text, data["missing"])
    [m] = [m for m in data["missing"] if "mortgage" in m["what"]]
    assert (m["kind"], m["start"], m["end"]) == ("check_failed", "2023-01-01", "2023-12-31")
    for amount in ("1348", "612", "7348", "6000"):
        assert amount not in text


# --- names and instructions --------------------------------------------------------------------


def mortgage_numbers(a: Assistant, home: int, bank: str, loan: str | None = None) -> str:
    """Reads a mortgage of the property, paid from `bank`; the number of its loan."""
    client = a.browser.client
    mortgages.imported(client, home, s=mortgages.statement(owed="0"), n=mortgages.notice(1))
    with db(client).sessions.begin() as s:
        s.scalars(select(LoanNotice)).one().bank_account = bank
        first, *others = s.scalars(select(LoanYear).order_by(LoanYear.id)).all()
        for other in others:
            s.delete(other)
        first.number = loan or first.number
        assert set(s.scalars(select(Account.external_account_no))) == {None}
        return first.number


def rename(a: Assistant, account: int, name: str) -> None:
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(Account, account).display_name = name


def test_a_mortgages_numbers_are_hidden_in_names(a: Assistant) -> None:
    client = a.browser.client
    home = add(client, name="Flat", first_value=mortgages.BOUGHT)["account_id"]
    other = add(client, name="Other", first_value=mortgages.BOUGHT)["account_id"]
    loan, bank = mortgage_numbers(a, home, "908172"), "908172"
    digits = "".join(c for c in loan if c.isdigit())
    part = digits[2:6]
    # The two share no part, so each is hidden for its own sake.
    assert not {bank[i : i + 4] for i in range(3)} & {digits[i : i + 4] for i in range(len(digits))}
    whole = [f"Flat {loan}, {part}, since 2019", f"Paid from {bank}, {bank[1:5]}"]
    for account, name in zip((home, other), whole, strict=True):
        rename(a, account, name)

    def names() -> list[str]:
        accounts = result(a, "list_accounts")[0]["accounts"]
        return [x["name"] for x in accounts if x["id"] in (home, other)]

    a.connect(pid(a.browser))
    said = everything(a)
    assert not [x for x in (loan, part, bank, bank[1:5]) if x in said]
    assert names() == [f"Flat {HIDDEN}, {HIDDEN}, since 2019", f"Paid from {HIDDEN}, {HIDDEN}"]
    [connection] = client.get("/api/connector/connections").json()
    a.connect(pid(a.browser), "details", renew=connection["id"])
    assert names() == whole


def test_a_number_inside_another_leaves_nothing_of_it(a: Assistant) -> None:
    home = add(a.browser.client, name="Flat", first_value=mortgages.BOUGHT)["account_id"]
    loan = mortgage_numbers(a, home, "3456789", loan="12-3456789-01")
    rename(a, home, f"Flat {loan}")
    a.connect(pid(a.browser))
    [found] = result(a, "list_accounts")[0]["accounts"]
    assert found["name"] == f"Flat {HIDDEN}"


def test_another_portfolios_mortgage_hides_nothing_here(a: Assistant) -> None:
    """Or a name here would tell that the number is someone's."""
    home = add(a.browser.client, name="Flat", first_value=mortgages.BOUGHT)["account_id"]
    loan = mortgage_numbers(a, home, "908172")
    second = a.browser.portfolio("Second")
    with db(a.browser.client).sessions.begin() as s:
        brokerage(s, s.get_one(Portfolio, second), f"Mine {loan}, 908172")
    a.connect(second)
    [found] = result(a, "list_accounts")[0]["accounts"]
    assert found["name"] == f"Mine {loan}, 908172"


def test_a_name_tells_nothing_of_a_short_loan_number(a: Assistant) -> None:
    home = add(a.browser.client, name="Flat", first_value=mortgages.BOUGHT)["account_id"]
    mortgage_numbers(a, home, "908172", loan="1-2-3")
    a.connect(pid(a.browser), "settings")
    said = [
        result(a, "update_account", account_id=home, name=f"Flat {guess}")[0]["changes"][0]
        for guess in ("123", "101", "12")
    ]
    assert [c["status"] for c in said] == ["refused", "refused", "changed"]
    assert said[0]["says"] == said[1]["says"]


def test_numbers_are_hidden_in_names() -> None:
    numbers = ["12-345678/90", "U7654321"]
    for name in ("Bank 12-345678/90", "Bank 1234567890", "Bank 345678", "Bank 12 345 678",
                 "IB u7654321", "IB 4321", "Bank 345 - 678 - 90", "Bank 345_678",
                 "Bank 345  678", "Bank 345\u2013678", "Bank 345\u2011678"):  # fmt: skip
        assert hide_parts(name, numbers) == f"{name.split()[0]} {HIDDEN}", name
    for name in ("Savings 2019", "12 Invented St", "Bank 90", "U7"):
        assert hide_parts(name, numbers) == name
    assert hide_parts("Savings 12", ["12"]) == f"Savings {HIDDEN}"
    assert hide_parts("Savings 5", ["5x"]) == "Savings 5"
    assert hide_parts("Flat", ["-", ""]) == "Flat"  # nothing of a number to look for
    assert hide_long_numbers("to 12-345 on 03/05") == f"to {HIDDEN} on {HIDDEN}"
    assert hide_long_numbers("rate 4.5% of 100") == "rate 4.5% of 100"


def test_a_number_with_letters_is_hidden_however_it_is_written() -> None:
    for number in ("AB1C2D3", "AB-1C/2D3"):
        for written in ("AB1C2D3", "ab1c2d3", "AB1C-2D3", "AB 1C 2D 3", "A.B.1.C.2.D.3",
                        "AB_1C_2D3", "AB1C - 2D3", "AB\u20111C\u20132D3", "AB-1C/2D3"):  # fmt: skip
            assert hide_parts(f"Flat {written} rent", [number]) == f"Flat {HIDDEN} rent", written
        for other in ("Flat AB1C", "Flat 1C-2D", "Flat AB1C2E3", "Flat AB1C and 2D3"):
            assert hide_parts(other, [number]) == other


def test_a_run_of_digits_is_hidden_whole_around_a_number() -> None:
    for name, numbers in (
        ("Loan 456 123-456", ["123456"]),
        ("Loan 991-234-567", ["9912345678", "2345"]),
        ("Loan 123-456-789", ["123456", "456789"]),
        ("Loan AB-123456-789", ["AB123456"]),
        ("Loan 789-123456-AB", ["123456AB"]),
    ):
        assert hide_parts(name, numbers) == f"Loan {HIDDEN}", name


def test_where_numbers_overlap_their_order_changes_nothing() -> None:
    for name, numbers in (
        ("Loan AB1C2D3", ["1C2", "AB1C2D3"]),  # one inside the other
        ("Loan AB1C-2D3", ["AB1C", "1C2D3"]),  # each begins or ends in the other
        ("Loan 1A1A1", ["1A1"]),  # it begins again inside itself
        ("Loan 12AB34", ["12AB", "34"]),  # side by side
        ("Loan AB1 1234 C2D3", ["AB1C2D3", "1234"]),  # one splits the other
        ("Loan D4A 4AD8 D8D", ["D4AD8D", "4AD8"]),  # and both can be made of what is left
    ):
        for ordered in permutations(numbers):
            assert hide_parts(name, list(ordered)) == f"Loan {HIDDEN}", (name, ordered)


def test_what_stands_beside_a_number_is_hidden_only_as_a_part_of_one() -> None:
    numbers = ["12-345678", "2345", "99123"]
    for ordered in map(list, permutations(numbers)):
        assert hide_parts("Bank 12-345678 2019", ordered) == f"Bank {HIDDEN} 2019"
        assert hide_parts("Bank 12-345678, 4567", ordered) == f"Bank {HIDDEN}, {HIDDEN}"
        # 2345 stands in it, and what is left on its two sides is the rest of 12-345678.
        assert "1" not in (said := hide_parts("Bank 1 2345 678", ordered)) and "6" not in said
        assert hide_parts("Bank 2019 12AB, 2020", [*ordered, "12AB"]) == f"Bank 2019 {HIDDEN}, 2020"
        # Digits of a number on both sides of another one.
        assert hide_parts("Bank 99 2345 123", ordered) == f"Bank {HIDDEN}"


LETTERED = "AB1C2D3"
SPELLED = "ab-1c 2d/3"  # LETTERED, with no longer run of digits in it
WORDS = f"fee {SPELLED} of 7788 on day 12"


def lettered_file(a: Assistant, **fields: Any) -> None:
    """The file that waits for an action's type has WORDS in it, and an account has LETTERED."""
    found = made(a)
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(Account, found.accounts["Broker"]).external_account_no = LETTERED
        [imp] = waiting.action_files(s, pid(a.browser))
        actions = [{"raw_action": WORDS, "description": WORDS}]
        imp.preview_json = {**(imp.preview_json or {}), "unknown_actions": actions}
        imp.summary_json = {**(imp.summary_json or {}), **fields.pop("summary", {})}
        for name, value in fields.items():
            setattr(imp, name, value)


def reads(a: Assistant) -> str:
    [q] = by_kind(a)["unknown_action"]
    [action] = q["actions"]
    assert action["action"] == action["description"]
    assert f'"{action["action"]}"' in q["question"]
    return str(action["action"])


HIDES_OWN = f"fee {HIDDEN} of {HIDDEN} on day 12"
HIDES_LONG = f"fee {SPELLED} of {HIDDEN} on day 12"


@pytest.mark.parametrize(
    ("fields", "read"),
    [
        ({}, HIDES_OWN),
        # tik fetched it from the broker, as an assistant asked: its words are the broker's.
        ({"summary": {"sent": True, "assistant": "Helper", "fetched": "ibkr"}}, HIDES_OWN),
        ({"summary": {"sent": True, "assistant": "Helper"}}, HIDES_LONG),
        ({"parser_version": "manual-1"}, HIDES_LONG),
    ],
)
def test_a_reports_words_hide_a_number_with_letters(
    a: Assistant, fields: dict[str, Any], read: str
) -> None:
    lettered_file(a, **fields)
    a.connect(pid(a.browser))
    assert reads(a) == read
    [connection] = a.browser.client.get("/api/connector/connections").json()
    a.connect(pid(a.browser), "details", renew=connection["id"])
    assert reads(a) == WORDS


def test_what_an_assistant_sent_reads_the_same_whatever_the_numbers_are(a: Assistant) -> None:
    lettered_file(a, summary={"sent": True, "assistant": "Helper"})
    a.connect(pid(a.browser))
    said = set()
    for number in (LETTERED, "1C2", "7788", "12", "ZZ9Y8X7", None):
        with db(a.browser.client).sessions.begin() as s:
            for account in s.scalars(select(Account)):
                account.external_account_no = None
            s.flush()
            s.scalars(select(Account).order_by(Account.id)).first().external_account_no = number  # type: ignore[union-attr]
        said.add(reads(a))
    assert said == {HIDES_LONG}


def test_the_instructions(a: Assistant) -> None:
    a.connect(pid(a.browser))
    for about, stored in TEXTS.items():
        data, text = result(a, "get_instructions", about=about)
        assert (
            data == stored.model_dump(mode="json", exclude={"invented"}) and data["about"] == about
        )
        for line in (*stored.send, *stored.ask, *stored.checks, stored.how):
            assert line in text
    assert ROW_ACTIONS.keys() == ACTIONS.keys()
    assert PROPERTY_ROW_ACTIONS.keys() == PROPERTY_ACTIONS.keys()
    sent = set(get_args(Action))
    assert sent == ACTIONS.keys() | {str(item) for item in PROPERTY_ACTIONS}
    wrong = a.call("get_instructions", about="passwords").json()["result"]
    assert wrong["isError"] is True


def test_what_is_said_of_income_tax_and_of_duplicates() -> None:
    """Income tax on the rent is no running cost, and the days apart are those tik checks by
    (#408, #465)."""
    told = PROPERTY_ROW_ACTIONS
    assert "never tax on income" in told[PropertyItem.PROPERTY_TAX]
    assert "no running cost" in told[PropertyItem.INCOME_TAX]
    rows = TEXTS["property_rows"]
    assert any("income tax" in line and "Never split it yourself" in line for line in rows.ask)
    [alike] = [line for line in rows.checks if "looks like a movement" in line]
    assert f"at most {ALIKE_DAYS} days apart, or {RARE_DAYS} for" in alike
    rare, monthly = alike.split("The person says")
    for name in ("repair", "improvement", "property tax", "income tax or its refund",
                 "accounting", "deposit"):  # fmt: skip
        assert name in rare
    assert (
        "insurance" not in rare
        and "Rent, a manager's fee and payout, insurance and other" in monthly
    )


def test_nobody_is_told_to_collect_data_from_a_website_that_forbids_it(a: Assistant) -> None:
    """nadlan.gov.il is only ever named as a page for the person to open (#32)."""
    sales = TEXTS["comparable_sales"]
    [told] = [line for line in sales.ask if "nadlan.gov.il" in line]
    assert "for them to open and look at themselves" in told and "`sales_link`" in told
    assert "Never open, read or search that website yourself" in told
    assert "terms of use forbid automated access" in told
    assert any("any other website whose terms forbid" in line for line in sales.ask)
    everywhere = [
        line for t in TEXTS.values() for line in (*t.send, *t.ask, *t.checks, t.how)
    ] + [t.description for t in tools.TOOLS]  # fmt: skip
    named = [line for line in everywhere if "nadlan" in line]
    [link] = [line for line in TEXTS["properties"].ask if "nadlan.gov.il" in line]
    assert (
        "copy the link themselves" in link
        and "street or neighbourhood" in link
        and "never make up a link" in link
    )
    assert "Never open, read or search that website yourself" in link
    [kept] = [line for line in TEXTS["properties"].checks if "nadlan.gov.il" in line]
    assert "never opens it" in kept
    assert len(named) == 4  # those lines, and the description of the tool that takes sales
    assert all("Never" in line and "person" in line for line in named if line not in (link, kept))
    # Nor anywhere else that an assistant reads: a tool's schemas, the server's own instructions.
    a.connect(pid(a.browser))
    listed = json.dumps(a.rpc("tools/list").json())
    assert listed.count("nadlan") == 4 and "nadlan" not in INSTRUCTIONS
    given = (
        "only as the person gave it: the link to the page of its address, street or neighbourhood "
        "on nadlan.gov.il"
    )
    assert listed.count(given) == 2  # what takes a new property, and an existing one's details
    assert listed.count("Never open, read or search that site, and never make up a link") == 2
    assert "for the person to open and look at themselves: never open or read it for them" in listed


def test_the_link_to_a_homes_sales_is_for_the_person(a: Assistant) -> None:
    b = a.browser
    a.connect(pid(b))
    home = int(add(b.client, city="Jerusalem", street="Example 1")["account_id"])

    def about() -> tuple[dict[str, Any], str]:
        data, text = result(a, "list_accounts")
        return next(x for x in data["accounts"] if x["id"] == home)["property"], text

    assert about()[0]["sales_link"] is None and "nadlan" not in about()[1]
    link = "https://www.nadlan.gov.il/?view=address&id=123&page=deals"
    assert b.client.patch(f"/api/properties/{home}", json={"nadlan_link": link}).status_code == 200
    property_, text = about()
    assert property_["sales_link"] == link
    assert f"for the person to open themselves and never you: {link}" in text


def test_what_each_tool_needs() -> None:
    assert [t.name for t in tools.TOOLS if t.needs is Permission.READ] == NAMES
    assert [t.name for t in tools.TOOLS if t.needs is Permission.DETAILS] == DETAILS
    assert [t.name for t in tools.TOOLS if t.needs is Permission.PREPARE] == PREPARE
    assert [t.name for t in tools.TOOLS if t.needs is Permission.SETTINGS] == SETTINGS
    assert len(tools.TOOLS) == len(NAMES + DETAILS + PREPARE + SETTINGS)
