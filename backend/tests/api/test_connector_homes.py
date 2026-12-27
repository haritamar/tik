"""An assistant proposes a property, or details of one, and a person approves it (docs/plan/21, "A
new property and its details"). Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select, update

from tik import proposals
from tik.api.guard import rebuild_active
from tik.api.routes import properties as property_routes
from tik.api.routes import proposals as proposal_routes
from tik.connector import proposing
from tik.db.base import Base
from tik.db.enums import AccountKind, AddressCheck, CashModel, Institution, ProposalStatus, Role
from tik.db.models import Account, Connection, Portfolio, Property, Proposal
from tik.marketdata.house_index import DISTRICTS, NATIONAL
from tik.properties import alike

from .connector import Assistant
from .test_auth import db, error, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_connector_rows import get, of_home, prepared, ready  # noqa: F401
from .test_connector_rows import stage as stage_rows
from .test_connector_values import stage as stage_values
from .test_connector_values import value
from .test_properties import add as add_home
from .test_properties import index as index_points
from .test_proposals import approve, shown, statuses

pytestmark = pytest.mark.postgres  # access control, locks and raw SQL

WHY = {"reason": "The contract says so.", "source": "The purchase contract"}
FLAT = {
    "name": "Flat", "country": "IL", "use": "rented", "first_value_kind": "purchase",
    "date": "2025-01-05", "amount": "900000", "currency": "ILS", **WHY,
}  # fmt: skip
WHERE = {"city": "Haifa", "street": "Example 12", "area_sqm": "82.5", "has_mortgage": True}


def said(a: Assistant, tool: str, **arguments: Any) -> tuple[dict[str, Any], str]:
    resp = a.call(tool, **arguments)
    assert resp.status_code == 200, resp.text
    found = resp.json()["result"]
    assert found["isError"] is False, found
    return found["structuredContent"], found["content"][0]["text"]


def propose(a: Assistant, **over: Any) -> tuple[dict[str, Any], str]:
    return said(a, "propose_property", **FLAT | over)


def change(a: Assistant, home: int, **details: Any) -> tuple[dict[str, Any], str]:
    return said(a, "propose_property_details", account_id=home, **WHY | details)


def refusal(a: Assistant, tool: str = "propose_property", **arguments: Any) -> str:
    given = (FLAT if tool == "propose_property" else WHY) | arguments
    body = a.call(tool, **given).json()
    if "error" in body:
        return json.dumps(body["error"])
    assert body["result"]["isError"] is True, body
    return str(body["result"]["content"][0]["text"])


@pytest.fixture
def looked_up(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str | None, str | None]]:
    """The addresses sent to be looked up: the worker clears them at once, as lookups are off."""
    found: list[tuple[str | None, str | None]] = []

    def ask(details: Property) -> bool:
        found.append((details.street, details.city))
        return True

    monkeypatch.setattr("tik.properties.ask", ask)
    return found


def homes_of(a: Assistant) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = get(a, "/api/properties")
    return found


def send(a: Assistant, p: dict[str, Any], **over: Any) -> dict[str, Any]:
    body = {"proposals": [{"id": p["id"], "seen": p["seen"], **over}]}
    resp = a.browser.client.post("/api/proposals/approve", json=body)
    assert resp.status_code == 200, resp.text
    found: dict[str, Any] = resp.json()
    return found


# --- a new property ------------------------------------------------------------------------------


def test_from_an_empty_portfolio_to_the_property_with_its_rows_and_values(
    ready: Assistant, looked_up: list[Any]
) -> None:
    a = ready
    data, text = propose(a, **WHERE)
    assert (data["status"], data["property"], data["maybe_the_same"]) == ("waiting", None, [])
    assert "nothing was changed" in text and data["approved_at"] in text and data["id"] in text
    assert homes_of(a) == []
    [waits] = prepared(a)
    assert (waits["id"], waits["status"], waits["account"]) == (data["id"], "waiting", None)

    [p] = shown(a)
    assert p["mine"] is True and p["source"] == WHY["source"]
    assert p["answer"]["answer"] == "new_property"
    assert p["new_property"] == {
        "name": "Flat", "country": "IL", "currency": "ILS", "occupancy": "rented",
        "city": "Haifa", "street": "Example 12", "area_sqm": "82.5", "has_mortgage": True,
        "house_price_index": None, "nadlan_url": None, "land_parcel": None, "alike": [],
        "first_value": {
            "date": "2025-01-05", "month_only": False, "amount": "900000", "kind": "purchase",
        },
    }  # fmt: skip
    assert approve(a, p) == {"approved": [p["id"]], "not_approved": []}
    [home] = homes_of(a)
    typed = add_home(a.browser.client, name="Typed", city="Haifa", first_value={
        "date": "2025-01-05", "amount": "900000", "kind": "purchase"})  # fmt: skip
    assert home["index_series"] == typed["index_series"] is not None
    assert (home["name"], home["street"], home["area_sqm"], home["has_mortgage"]) == (
        "Flat", "Example 12", "82.5", True)  # fmt: skip
    assert [(v["kind"], v["amount"]) for v in home["values"]] == [("purchase", "900000")]
    assert looked_up[0] == ("Example 12", "Haifa")

    [made] = prepared(a)
    assert made["status"] == "accepted"
    assert made["account"] == {"id": home["account_id"], "name": "Flat"}
    to = made["account"]["id"]
    assert (
        stage_rows(a, to, of_home("purchase_costs", "5000", "2025-01-05"), covers=None)[0][
            "account"
        ]
        == (made["account"])
    )
    assert stage_values(a, to, value())[0]["status"] == "waiting"


def test_proposing_changes_only_the_proposals(ready: Assistant) -> None:
    a = ready
    home = add_home(a.browser.client, name="Home")["account_id"]

    def stored() -> dict[str, list[str]]:
        skip = {
            "proposals",
            "analytics_cache",
            "connections",
            "connector_tokens",
            "users",
            "properties",
        }  # fmt: skip  (the worker settles an address whenever it gets to it)
        with db(a.browser.client).sessions() as s:
            return {t.name: sorted(map(repr, s.execute(select(t)).all()))
                    for t in Base.metadata.sorted_tables if t.name not in skip}  # fmt: skip

    before = stored()
    propose(a)
    change(a, home, area_sqm="70", name="Renamed")
    assert stored() == before and len(shown(a)) == 2
    [listed] = homes_of(a)
    assert (listed["area_sqm"], listed["name"]) == (None, "Home")


def test_in_the_united_states_with_a_month_and_nothing_else_known(ready: Assistant) -> None:
    a = ready
    _, text = propose(
        a, country="US", currency="USD", use="lived_in", month_only=True,
        first_value_kind="known_value", date="2025-03-20", city="Springfield",
    )  # fmt: skip
    assert "mortgage isn't said" in text and "stays flat" in text
    [p] = shown(a)
    assert p["new_property"]["has_mortgage"] is None
    assert approve(a, p)["not_approved"] == []
    [home] = homes_of(a)
    assert (home["currency"], home["index_series"], home["occupancy"]) == ("USD", None, "lived_in")
    [first] = home["values"]
    assert (first["date"], first["month_only"], first["kind"]) == (
        "2025-03-01", True, "known_value")  # fmt: skip


def test_the_same_twice_waits_once_and_a_corrected_one_replaces_it(ready: Assistant) -> None:
    a = ready
    first = propose(a)[0]
    assert propose(a)[0] == first and statuses(a) == ["waiting"]
    second = propose(a, name=" FLAT ", amount="950000")[0]
    assert second["id"] != first["id"] and statuses(a) == ["ended", "waiting"]
    [p] = shown(a)
    assert p["new_property"]["first_value"]["amount"] == "950000"
    propose(a, name="Another")
    assert len(shown(a)) == 2


def test_sent_again_after_it_was_approved_it_is_asked_about(ready: Assistant) -> None:
    a = ready
    propose(a)
    approve(a, *shown(a))
    data, text = propose(a)
    [home] = homes_of(a)
    assert data["maybe_the_same"] == [{"id": home["account_id"], "name": "Flat"}]
    assert "Ask the person whether it is the same one" in text
    [p] = shown(a)
    assert p["new_property"]["alike"] == [{
        "account_id": home["account_id"], "name": "Flat", "same_name": True, "same_address": False,
    }]  # fmt: skip
    assert send(a, p)["not_approved"] == [{"id": p["id"], "code": "same_property"}]
    assert len(homes_of(a)) == 1 and statuses(a) == ["approved", "waiting"]
    assert send(a, p, another=True)["approved"] == [p["id"]]
    assert len(homes_of(a)) == 2


def test_two_of_one_address_approved_together_add_one_and_ask_about_the_other(
    ready: Assistant,
) -> None:
    a = ready
    propose(a, **WHERE)
    propose(a, **WHERE | {"name": "Haifa flat", "street": "12 example"})
    first, second = shown(a)
    done = approve(a, first, second)
    assert done["approved"] == [first["id"]]
    assert done["not_approved"] == [{"id": second["id"], "code": "proposal_changed"}]
    [p] = shown(a)
    [same] = p["new_property"]["alike"]
    assert (same["same_name"], same["same_address"]) == (False, True)


@pytest.mark.parametrize(
    ("country", "city", "street", "same"),
    [
        ("IL", "Tel Aviv", "Example 12", True),  # another spelling of the town
        ("IL", None, "example  12", True),  # its city isn't said
        ("IL", "Tel Aviv-Yafo", "Example St. 12, flat 3", True),
        ("IL", "Tel Aviv-Yafo", "Example 14", False),
        ("IL", "Haifa", "Example 12", False),
        ("IL", "Tel Aviv-Yafo", None, False),
        ("US", "Tel Aviv-Yafo", "Example 12", False),
    ],
)
def test_which_addresses_are_alike(
    a: Assistant, country: str, city: str | None, street: str | None, same: bool
) -> None:
    add_home(a.browser.client, name="Home", city="Tel Aviv-Yafo", street="Example 12")
    with db(a.browser.client).sessions() as s:
        found = alike(s, pid(a.browser), name="Flat", country=country, city=city, street=street)
        assert [x.same_address for x in found] == ([True] if same else [])
        assert alike(s, 999, name="Home", country="IL", city=city, street="Example 12") == []


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"currency": "USD"}, "Never convert"),
        ({"date": "2025-02-30"}, "no such day"),
        ({"date": "2999-01-01"}, "after today"),
        ({"date": "1980-01-01"}, "before 1986"),
        ({"amount": "0"}, "positive amount"),
        ({"amount": "-5"}, "amount"),
        ({"area_sqm": "0"}, "square metres"),
        ({"city": "Nowhere"}, "doesn't know this town"),
        ({"name": "   "}, "name is empty"),
        ({"street": " "}, "street is empty"),
        ({"reason": " "}, "Say why"),
        ({"use": "holiday"}, "use"),
        ({"country": "FR"}, "country"),
    ],
)
def test_what_the_form_refuses_is_refused(ready: Assistant, over: dict[str, Any], why: str) -> None:
    assert why in refusal(ready, **over)
    assert statuses(ready) == []


@pytest.mark.parametrize("left_out", ["use", "amount", "date", "first_value_kind", "source"])
def test_what_is_needed_is_asked_for(ready: Assistant, left_out: str) -> None:
    body = ready.call("propose_property", **{k: v for k, v in FLAT.items() if k != left_out}).json()
    assert left_out in json.dumps(body) and statuses(ready) == []


def test_one_that_cant_be_added_any_more_stays_and_says_why(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = ready
    propose(a, city="Haifa")
    [p] = shown(a)
    monkeypatch.setattr("tik.properties.series_of_town", lambda _: None)
    assert send(a, p)["not_approved"] == [{"id": p["id"], "code": "unknown_city"}]
    assert homes_of(a) == [] and statuses(a) == ["waiting"]


# --- details ---------------------------------------------------------------------------------


def test_details_are_shown_beside_those_now_and_changed_as_in_the_form(
    ready: Assistant, looked_up: list[Any]
) -> None:
    a = ready
    home = add_home(a.browser.client, name="Home", city="Haifa", area_sqm="80")
    to = home["account_id"]
    data, text = change(a, to, name="Our flat", city="Jerusalem", street="Example 1",
                        area_sqm="80.00", use="lived_in", has_mortgage=False)  # fmt: skip
    assert data["property"] == {"id": to, "name": "Home"} and "its city" in text
    assert "its size" not in text  # it is that already
    [p] = shown(a)
    assert p["answer"]["answer"] == "details"
    assert p["details"] == {"account_id": to, "name": "Home", "country": "IL", "changes": [
        {"field": "name", "now": "Home", "proposed": "Our flat"},
        {"field": "occupancy", "now": "rented", "proposed": "lived_in"},
        {"field": "city", "now": "Haifa", "proposed": "Jerusalem"},
        {"field": "street", "now": None, "proposed": "Example 1"},
        {"field": "has_mortgage", "now": None, "proposed": "false"},
    ], "house_price_index": None}  # fmt: skip
    assert approve(a, p)["not_approved"] == []
    [now] = homes_of(a)
    assert (now["name"], now["occupancy"], now["city"], now["street"], now["has_mortgage"]) == (
        "Our flat", "lived_in", "Jerusalem", "Example 1", False)  # fmt: skip
    assert now["index_series"] not in (None, home["index_series"])  # the new city's
    assert looked_up[-1] == ("Example 1", "Jerusalem")
    assert now["area_sqm"] == "80" and now["values"] == home["values"]
    [listed] = said(a, "list_accounts")[0]["accounts"]
    assert listed["property"]["has_mortgage"] is False
    assert [x["what"] for x in prepared(a)] == [
        f"details of property {to}: its name, whether it is rented or lived in, its city, its "
        "street, whether it has a mortgage"]  # fmt: skip


def test_a_detail_changed_meanwhile_is_asked_again(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    to = add_home(client, name="Home", area_sqm="80")["account_id"]
    change(a, to, area_sqm="82.5")
    [before] = shown(a)
    client.patch(f"/api/properties/{to}", json={"area_sqm": "81"})
    assert send(a, before)["not_approved"] == [{"id": before["id"], "code": "proposal_changed"}]
    [again] = shown(a)
    assert again["details"]["changes"] == [
        {"field": "area_sqm", "now": "81", "proposed": "82.5"}]  # fmt: skip
    client.patch(f"/api/properties/{to}", json={"area_sqm": "82.5"})
    assert shown(a) == [] and prepared(a)[0]["status"] == "ended"  # nothing is left to change
    assert send(a, again)["not_approved"] == [{"id": again["id"], "code": "proposal_gone"}]


def test_later_details_replace_those_that_wait(ready: Assistant) -> None:
    a = ready
    to = add_home(a.browser.client, name="Home")["account_id"]
    first = change(a, to, area_sqm="70")[0]
    assert change(a, to, area_sqm="70")[0] == first
    change(a, to, has_mortgage=True)
    assert statuses(a) == ["ended", "waiting"]
    assert [c["field"] for c in shown(a)[0]["details"]["changes"]] == ["has_mortgage"]


def test_details_that_are_refused(ready: Assistant) -> None:
    a = ready
    home = add_home(a.browser.client, name="Home", area_sqm="80")["account_id"]
    with db(a.browser.client).sessions.begin() as s:
        bank = Account(portfolio_id=pid(a.browser), institution=Institution.MANUAL,
                       account_kind=AccountKind.BROKERAGE, cash_model=CashModel.INSIDE,
                       display_name="Bank", base_currency="ILS")  # fmt: skip
        s.add(bank)
        s.flush()
        account = bank.id

    def no(to: int, **details: Any) -> str:
        return refusal(a, "propose_property_details", account_id=to, **details)

    assert "at least one detail" in no(home)
    assert "already" in no(home, area_sqm="80")
    assert "doesn't know this town" in no(home, city="Nowhere")
    assert "square metres" in no(home, area_sqm="0")
    assert "only a property" in no(account, area_sqm="80")
    assert no(999, area_sqm="80") == no(2**40, area_sqm="80").replace(str(2**40), "999")
    assert statuses(a) == []


def test_a_deleted_property_ends_its_details_and_its_id_isnt_given_any_more(
    ready: Assistant,
) -> None:
    a, client = ready, ready.browser.client
    propose(a)
    approve(a, *shown(a))
    to = homes_of(a)[0]["account_id"]
    change(a, to, area_sqm="70")
    [p] = shown(a)
    assert client.delete(f"/api/properties/{to}").status_code == 204
    assert shown(a) == []
    assert send(a, p)["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]
    # On SQLite the next account can get the same id.
    add_home(client, name="Another")
    assert shown(a) == []
    assert [(x["status"], x["account"]) for x in prepared(a)] == [
        ("ended", None),
        ("removed", None),
    ]
    assert "no property" in refusal(a, "propose_property_details", account_id=9999, area_sqm="7")


def test_details_whose_property_is_gone_have_ended(ready: Assistant) -> None:
    a = ready
    to = add_home(a.browser.client, name="Home")["account_id"]
    change(a, to, area_sqm="70")
    with db(a.browser.client).sessions() as s:
        [p] = s.scalars(select(Proposal))
        s.delete(s.get_one(Property, to))
        s.flush()
        assert proposals.changes_now(s, p) == []
        p.subject = proposals.details_subject(999)
        assert proposals.changes_now(s, p) == []


# --- its house-price index, and the link to its sales ---------------------------------------------

AUSTIN, AUSTIN_SERIES = "Austin-Round Rock-San Marcos, TX", "fhfa:12420"
ABROAD = {"country": "US", "currency": "USD", "city": "Austin, TX", "first_value_kind": "purchase"}
PAGE = "https://www.nadlan.gov.il/?view=address&id=123&page=deals"


def about(a: Assistant) -> dict[str, Any]:
    [listed] = said(a, "list_accounts")[0]["accounts"]
    found: dict[str, Any] = listed["property"]
    return found


def test_a_home_abroad_follows_its_areas_index_once_approved(ready: Assistant) -> None:
    a = ready
    index_points(a.browser.client, AUSTIN_SERIES, _2024_12_31="100", _2025_12_31="110")
    why = refusal(a, **ABROAD, house_price_index="Austin, TX")
    assert f"- {AUSTIN}" in why and "Dallas" not in why and statuses(a) == []
    _, text = propose(a, **ABROAD, house_price_index=f" {AUSTIN.lower()} ")
    assert "stays flat" not in text
    [p] = shown(a)
    assert p["new_property"]["house_price_index"] == AUSTIN
    assert approve(a, p)["not_approved"] == []
    [home] = homes_of(a)
    assert home["index_series"] == AUSTIN_SERIES
    assert home["estimate"]["basis"] == "area_index"
    assert D(home["estimate"]["value"]) > D("900000")
    assert about(a)["house_price_index"] == AUSTIN
    assert f"house-price index: {AUSTIN}" in said(a, "list_accounts")[1]


def test_an_existing_home_gets_its_areas_index(ready: Assistant) -> None:
    a = ready
    home = add_home(a.browser.client, name="Home", country="US", city="Austin, TX")
    assert about(a)["house_price_index"] is None
    assert "no house-price index, so its value stays flat" in said(a, "list_accounts")[1]
    text = change(a, home["account_id"], house_price_index=AUSTIN)[1]
    assert "its house-price index" in text
    [p] = shown(a)
    assert p["details"]["changes"] == [
        {"field": "index_series", "now": None, "proposed": AUSTIN}]  # fmt: skip
    assert p["details"]["house_price_index"] == AUSTIN
    assert approve(a, p)["not_approved"] == []
    assert homes_of(a)[0]["index_series"] == AUSTIN_SERIES
    again = {"account_id": home["account_id"], "house_price_index": AUSTIN}
    assert "already" in refusal(a, "propose_property_details", **again)
    assert prepared(a)[0]["what"].endswith("its house-price index")


def test_a_new_city_abroad_says_which_index_stays(ready: Assistant) -> None:
    a = ready
    home = add_home(a.browser.client, name="Home", country="US", city="Austin, TX")["account_id"]
    assert "stays flat, as it has no" in change(a, home, city="Dallas, TX")[1]
    a.browser.client.patch(f"/api/properties/{home}", json={"index_series": AUSTIN_SERIES})
    text = change(a, home, city="Plano, TX")[1]
    assert f"goes on following the index of {AUSTIN}. If the home is in another area" in text
    dallas = "Dallas-Plano-Irving, TX (MSAD)"
    assert "goes on" not in change(a, home, city="Dallas, TX", house_price_index=dallas)[1]


def test_an_area_that_isnt_listed_any_more_isnt_approved(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = ready
    propose(a, **ABROAD, house_price_index=AUSTIN)
    [p] = shown(a)
    monkeypatch.setattr("tik.properties.is_published", lambda *_: False)
    assert send(a, p)["not_approved"] == [{"id": p["id"], "code": "unknown_index"}]
    assert homes_of(a) == [] and statuses(a) == ["waiting"]


@pytest.mark.parametrize(
    ("over", "why"),
    [
        (ABROAD | {"house_price_index": "Nowhere"}, "the state's two letters"),
        (ABROAD | {"house_price_index": "Nowhere, TX"}, "All those in the state are:"),
        (ABROAD | {"house_price_index": "national"}, "no metropolitan area"),
        (ABROAD | {"house_price_index": AUSTIN_SERIES}, "no metropolitan area"),
        ({"city": "Haifa", "house_price_index": AUSTIN}, "the city chooses"),
        ({"city": "Haifa", "house_price_index": "national"}, "only for a town that tik doesn't"),
        ({"house_price_index": "national"}, "send the city"),
        ({"city": "Nowhere"}, "send `national`"),
        (ABROAD | {"sales_link": PAGE}, "only for a property in Israel"),
        (
            {"sales_link": "https://www.nadlan.gov.il/?view=city&id=1"},
            "a street or a neighbourhood",
        ),
        (
            {"sales_link": "https://nadlan.gov.il.example.com/?view=address&id=1"},
            "page of an address",
        ),
        ({"sales_link": "Example 12, Haifa"}, "page of an address"),
    ],
)
def test_an_index_or_a_link_that_is_refused(
    ready: Assistant, over: dict[str, Any], why: str
) -> None:
    a = ready
    assert why in refusal(a, **over)
    country = over.get("country", "IL")
    city = {"city": "Austin, TX"} if country == "US" else {}
    home = add_home(a.browser.client, name="Home", country=country, **city)["account_id"]
    fields = {k: v for k, v in over.items() if k in ("city", "house_price_index", "sales_link")}
    assert why in refusal(a, "propose_property_details", account_id=home, **fields)
    assert statuses(a) == []


def test_the_national_index_for_a_town_tik_doesnt_know(ready: Assistant) -> None:
    a = ready
    propose(a, city="Nowhere", house_price_index="National")
    [p] = shown(a)
    assert p["new_property"]["house_price_index"] == "national"
    assert approve(a, p)["not_approved"] == []
    [home] = homes_of(a)
    assert (home["index_series"], home["city"]) == (NATIONAL, "Nowhere")
    to = home["account_id"]
    assert "already" in refusal(
        a, "propose_property_details", account_id=to, house_price_index="national"
    )
    # Another such town: it keeps the index, which isn't listed as a change.
    change(a, to, city="Elsewhere", house_price_index="national")
    [p] = shown(a)
    assert [c["field"] for c in p["details"]["changes"]] == ["city"]
    assert p["details"]["house_price_index"] == "national"
    assert approve(a, p)["not_approved"] == []
    [home] = homes_of(a)
    assert (home["index_series"], home["city"]) == (NATIONAL, "Elsewhere")


def test_from_a_districts_index_to_the_national_one(ready: Assistant) -> None:
    a = ready
    home = add_home(a.browser.client, name="Home", city="Haifa")
    assert home["index_series"] == DISTRICTS[3] and about(a)["house_price_index"] == "district"
    change(a, home["account_id"], city="Nowhere", house_price_index="national")
    [p] = shown(a)
    assert p["details"]["changes"][-1] == {
        "field": "index_series", "now": "district", "proposed": "national"}  # fmt: skip
    assert approve(a, p)["not_approved"] == []
    assert homes_of(a)[0]["index_series"] == NATIONAL


def test_the_link_the_person_gave_is_kept_by_its_kind_and_number(ready: Assistant) -> None:
    a = ready
    propose(a, sales_link="https://www.nadlan.gov.il/?view=address&id=123&page=rent&x=secret")
    [p] = shown(a)
    assert p["new_property"]["nadlan_url"] == PAGE
    with db(a.browser.client).sessions() as s:
        [sent] = s.scalars(select(Proposal))
        assert "secret" not in str(sent.answer)
    approve(a, p)
    [home] = homes_of(a)
    assert home["nadlan_url"] == PAGE and about(a)["sales_link"] == PAGE
    street = "https://www.nadlan.gov.il/?view=street&id=456&page=deals"
    text = change(a, home["account_id"], sales_link=street)[1]
    assert "the link to the sales at or near its address" in text
    [p] = shown(a)
    assert p["details"]["changes"] == [
        {"field": "nadlan_page", "now": PAGE, "proposed": street}]  # fmt: skip
    assert p["details"]["house_price_index"] is None
    assert approve(a, p)["not_approved"] == []
    assert homes_of(a)[0]["nadlan_url"] == street


def test_the_block_and_parcel_a_document_states(ready: Assistant) -> None:
    a = ready
    propose(a, land_parcel="10001-0020-003")
    [p] = shown(a)
    assert p["new_property"]["land_parcel"] == "10001-20-3"
    approve(a, p)
    [home] = homes_of(a)
    assert home["land_parcel"] == about(a)["land_parcel"] == "10001-20-3"
    assert "its block and parcel" in change(a, home["account_id"], land_parcel="10001/20/4")[1]
    [p] = shown(a)
    assert p["details"]["changes"] == [
        {"field": "land_parcel", "now": "10001-20-3", "proposed": "10001-20-4"}]  # fmt: skip
    assert approve(a, p)["not_approved"] == []
    assert homes_of(a)[0]["land_parcel"] == "10001-20-4"
    for tool in ({"account_id": home["account_id"]}, None):
        name = "propose_property" if tool is None else "propose_property_details"
        given = FLAT if tool is None else tool | WHY
        assert "whole numbers" in refusal(a, name, **given, land_parcel="20")


def test_a_property_proposed_before_tik_took_an_index_is_still_added(ready: Assistant) -> None:
    a = ready
    propose(a, city="Haifa")
    with db(a.browser.client).sessions.begin() as s:
        [sent] = s.scalars(select(Proposal))
        old = {k: v for k, v in sent.answer["property"].items()
               if k not in ("index_series", "nadlan_page", "land_parcel")}  # fmt: skip
        sent.answer = sent.answer | {"property": old}
    approve(a, *shown(a))
    assert homes_of(a)[0]["index_series"] == DISTRICTS[3]


# --- who may -----------------------------------------------------------------------------------


def test_it_needs_the_permission_and_a_manager(a: Assistant) -> None:
    b = a.browser
    home = add_home(b.client, name="Home")["account_id"]
    a.connect(pid(b), "details")
    calls = {"propose_property": FLAT,
             "propose_property_details": {"account_id": home, "area_sqm": "70", **WHY}}  # fmt: skip
    for tool, arguments in calls.items():
        assert a.call(tool, **arguments).status_code == 403
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    viewer = Assistant(b)
    viewer.connect(pid(b))
    for tool, arguments in calls.items():
        resp = viewer.call(tool, **arguments)
        assert resp.status_code == 403 or resp.json()["result"]["isError"] is True
    assert statuses(a) == []


@pytest.mark.parametrize("ends", ["permission", "rebuild"])
def test_what_ends_meanwhile_stops_it(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    a, real = ready, proposing.lock_portfolio

    def meanwhile(session: Any, portfolio: Any) -> None:
        real(session, portfolio)
        session.execute(update(Connection).values(allowed="read"))

    if ends == "permission":
        monkeypatch.setattr(proposing, "lock_portfolio", meanwhile)
        assert "hasn't allowed" in refusal(a)
    else:
        assert rebuild_active is not None
        monkeypatch.setattr("tik.api.guard.rebuild_active", lambda _: True)
        assert "rebuilding" in refusal(a)
    assert statuses(a) == []


def test_another_portfolios_property_is_as_one_that_isnt_there(ready: Assistant) -> None:
    a, b = ready, ready.browser
    first, second = pid(b), b.portfolio("Second")
    there = {"X-Tik-Portfolio": str(second)}
    body = {"name": "Flat", "country": "IL", "occupancy": "rented", "city": "Haifa",
            "street": "Example 12",
            "first_value": {"date": "2025-01-05", "amount": "1", "kind": "purchase"}}  # fmt: skip
    theirs = b.client.post("/api/properties", json=body, headers=there).json()["account_id"]
    assert "no property" in refusal(a, "propose_property_details", account_id=theirs, area_sqm="70")
    assert propose(a, **WHERE)[0]["maybe_the_same"] == []  # nor is one like it told
    [p] = shown(a, first)
    assert p["new_property"]["alike"] == [] and shown(a, second) == []
    chosen = {"proposals": [{"id": p["id"], "seen": p["seen"]}]}
    done = b.client.post("/api/proposals/approve", json=chosen, headers=there).json()
    assert done["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]


def test_another_members_waits_for_a_manager(ready: Assistant) -> None:
    a, b = ready, ready.browser
    propose(a)
    share(b, OTHER, Role.MANAGE)
    b.enter(OTHER)
    other = Assistant(b)
    other.connect(pid(b), "prepare")
    assert "another member" in refusal(other, amount="5")
    assert prepared(other) == []


def test_a_name_that_could_be_a_number_is_refused_without_full_details(a: Assistant) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        s.add(Account(
            portfolio_id=pid(b), institution=Institution.MANUAL, display_name="Bank",
            account_kind=AccountKind.BROKERAGE, cash_model=CashModel.INSIDE,
            base_currency="ILS", external_account_no="55-123456",
        ))  # fmt: skip
    home = add_home(b.client, name="Home")["account_id"]
    a.connect(pid(b), "prepare")
    assert "account numbers" in refusal(a, name="Flat 123456")
    assert "account numbers" in refusal(
        a, "propose_property_details", account_id=home, name="Flat 123456"
    )
    assert "whole name" in refusal(
        a, "propose_property_details", account_id=home, name="Flat ••• Haifa"
    )
    assert "whole name" in refusal(a, name="Flat •••")
    _, text = propose(a, street="Example 123456")
    text += str(prepared(a))
    assert "123456" not in text
    a.connect(pid(b), "prepare", "details")
    propose(a, name="Flat 123456")


def test_with_an_account_number_of_letters_the_person_adds_the_property(a: Assistant) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        s.add(Account(
            portfolio_id=pid(b), institution=Institution.MANUAL, display_name="Bank",
            account_kind=AccountKind.BROKERAGE, cash_model=CashModel.INSIDE,
            base_currency="ILS", external_account_no="savings",
        ))  # fmt: skip
    a.connect(pid(b), "prepare")
    assert "don't try others" in refusal(a)


def test_one_approved_while_the_list_is_read_is_listed(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, real = ready, proposals.asked_now
    propose(a)
    [p] = shown(a)

    def meanwhile(*args: Any) -> Any:
        found = real(*args)
        monkeypatch.setattr(proposals, "asked_now", real)
        with db(a.browser.client).sessions.begin() as s:  # as approving it does
            sent = s.get_one(Proposal, p["id"])
            proposal_routes._add_home(s, s.get_one(Portfolio, sent.portfolio_id), sent)
            proposals.decide(sent, ProposalStatus.APPROVED, None, datetime.now(UTC))
        return found

    monkeypatch.setattr(proposals, "asked_now", meanwhile)
    assert {x["id"] for x in prepared(a)} == {f"proposal:{p['id']}"}
    assert [x["status"] for x in prepared(a)] == ["accepted"]


def test_the_form_reads_the_property_again_once_it_has_the_lock(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approval that came first isn't taken for what the form saw before it."""
    client, real = ready.browser.client, property_routes.hold
    home = add_home(client, name="Home", city="Haifa")["account_id"]

    held: list[int] = []

    def after_an_approval(session: Any, details: Property) -> None:
        real(session, details)
        held.append(details.account_id)
        session.execute(
            update(Property).values(city="Jerusalem").execution_options(synchronize_session=False)
        )

    monkeypatch.setattr(property_routes, "hold", after_an_approval)
    now = client.patch(f"/api/properties/{home}", json={"city": "Haifa"}).json()
    assert held == [home] and now["city"] == "Haifa"


def test_the_form_still_changes_details_as_before(a: Assistant) -> None:
    client = a.browser.client
    home = add_home(client, name="Home", city="Haifa", street="Example 1", area_sqm="80")
    url = f"/api/properties/{home['account_id']}"
    with db(client).sessions.begin() as s:
        details = s.get_one(Property, home["account_id"])
        details.address_check, details.matched_address = AddressCheck.CONFIRMED, "Example 1"
        details.latitude = details.longitude = 1.0
    same = client.patch(url, json={"city": "Haifa", "name": None, "occupancy": "lived_in"}).json()
    assert same["location"]["check"] == "confirmed" and same["name"] == "Home"
    cleared = client.patch(url, json={"city": None, "area_sqm": None}).json()
    assert cleared["index_series"] is None and cleared["area_sqm"] is None
    assert cleared["location"]["check"] is None
    with db(client).sessions() as s:
        assert s.get_one(Property, home["account_id"]).area_sqm != D("80")
