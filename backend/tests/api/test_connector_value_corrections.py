"""An assistant proposes a correction to a property's saved value, and a person approves it
(docs/plan/21, "A correction to a saved value"). Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select, update

from tik import proposals
from tik.api.routes import properties as property_routes
from tik.api.routes import proposals as proposal_routes
from tik.db.enums import AccountKind, CashModel, Institution, PropertyValueKind, Role
from tik.db.models import Account, Import, Property, PropertyValue, Proposal

from ..test_property_rows import rows_file
from .connector import Assistant
from .test_auth import db, error, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_connector_homes import change, homes_of, said, send
from .test_connector_rows import get, prepared, ready  # noqa: F401
from .test_connector_values import BOUGHT, FIRST, KNOWN, flat, stage, stored, value
from .test_connector_values import refusal as stage_refusal
from .test_imports import commit, staged, upload
from .test_properties import add as add_home
from .test_proposals import approve, shown, statuses

pytestmark = pytest.mark.postgres  # access control, locks and raw SQL

TOOL = "propose_value_correction"
WHY = {"reason": "The appraisal says so.", "source": "The bank's appraisal"}
SECRET = "900000"  # the saved amount of `flat`


def values_of(a: Assistant, home: int) -> list[dict[str, Any]]:
    [found] = [h for h in homes_of(a) if h["account_id"] == home]
    values: list[dict[str, Any]] = found["values"]
    return values


def valued(a: Assistant, home: int, **body: Any) -> int:
    """A value typed in the form: its id."""
    given = {"date": "2025-06-01", "amount": "950000", "kind": "appraisal"} | body
    resp = a.browser.client.post(f"/api/properties/{home}/values", json=given)
    assert resp.status_code == 201, resp.text
    [new] = [v for v in resp.json()["values"] if (v["date"], v["kind"]) == (
        given["date"], given["kind"])]  # fmt: skip
    return int(new["id"])


def first_of(a: Assistant, home: int) -> int:
    return int(values_of(a, home)[0]["id"])


def correct(a: Assistant, home: int, of: int, **over: Any) -> tuple[dict[str, Any], str]:
    if "amount" in over:
        over = {"currency": "ILS"} | over
    return said(a, TOOL, account_id=home, value_id=of, **WHY | over)


def refusal(a: Assistant, home: int, of: int, **over: Any) -> str:
    if "amount" in over:
        over = {"currency": "ILS"} | over
    body = a.call(TOOL, account_id=home, value_id=of, **WHY | over).json()
    if "error" in body:
        return json.dumps(body["error"])
    assert body["result"]["isError"] is True, body
    return str(body["result"]["content"][0]["text"])


@pytest.fixture
def detailed(a: Assistant) -> Assistant:
    a.connect(pid(a.browser), "prepare", "details")
    return a


def test_both_values_are_shown_and_the_figures_are_those_of_the_form(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    home, twin = flat(a), add_home(client, name="Twin", first_value=BOUGHT)["account_id"]
    of, same = valued(a, home), valued(a, twin)
    data, text = correct(a, home, of, date="2025-05-20", amount="980000.00", kind="tax_assessment")
    assert data["status"] == "waiting" and data["property"] == {"id": home, "name": "Flat"}
    assert data["value"] == {
        "id": of, "day": "2025-06-01", "month_only": False, "kind": "appraisal", "amount": None,
    }  # fmt: skip
    assert "its day, its kind, its amount" in text and "nothing was changed" in text
    assert data["approved_at"] in text and data["id"] in text
    assert ("2025-06-01", "appraisal", "950000") in stored(a)

    [p] = shown(a)
    assert p["answer"]["answer"] == "correct_value" and p["source"] == WHY["source"]
    assert p["value_correction"] == {
        "account_id": home, "name": "Flat", "currency": "ILS",
        "now": {"date": "2025-06-01", "month_only": False, "amount": "950000",
                "kind": "appraisal"},
        "proposed": {"date": "2025-05-20", "month_only": False, "amount": "980000",
                     "kind": "tax_assessment"},
    }  # fmt: skip
    assert approve(a, p) == {"approved": [p["id"]], "not_approved": []}

    typed = {"date": "2025-05-20", "amount": "980000", "kind": "tax_assessment"}
    assert client.put(f"/api/properties/{twin}/values/{same}", json=typed).status_code == 200
    mine, theirs = homes_of(a)
    skip = {"account_id", "name", "values"}
    assert {k: v for k, v in mine["estimate"].items() if k not in skip} == {
        k: v for k, v in theirs["estimate"].items() if k not in skip}  # fmt: skip
    assert [{**v, "id": 0} for v in mine["values"]] == [{**v, "id": 0} for v in theirs["values"]]
    one, other = get(a, "/api/analytics/properties")["properties"]
    assert {**one, "account_id": 0} == {**other, "account_id": 0}
    [listed] = prepared(a)
    assert listed["status"] == "accepted" and listed["account"] is None
    assert listed["what"] == (
        f"a correction to value {of} of property {home}: its day, its kind, its amount"
    )


def test_list_accounts_names_the_values_and_their_amounts_only_with_full_details(
    ready: Assistant,
) -> None:
    a, home = ready, flat(ready)
    of = valued(a, home, month_only=True)
    data, text = said(a, "list_accounts")
    [about] = data["accounts"]
    assert about["property"]["values"][1] == {
        "id": of, "day": "2025-06-01", "month_only": True, "kind": "appraisal", "amount": None,
    }  # fmt: skip
    assert f"appraisal in 06/2025 (value {of})" in text and "purchase on 05/01/2025" in text
    assert "950000" not in text + str(data) and SECRET not in text + str(data)
    a.connect(pid(a.browser), "prepare", "details")
    data, text = said(a, "list_accounts")
    assert data["accounts"][0]["property"]["values"][1]["amount"] == "950000"
    assert f"ILS 950000, appraisal in 06/2025 (value {of})" in text


def test_only_what_is_wrong_changes(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    of = valued(a, home, month_only=True)
    correct(a, home, of, amount="960000")
    correct(a, home, of, amount="970000")  # a later one replaces it
    assert correct(a, home, of, amount="970000")[0]["id"] == f"proposal:{shown(a)[0]['id']}"
    assert statuses(a) == ["ended", "waiting"]
    assert approve(a, *shown(a))["not_approved"] == []
    [_, now] = values_of(a, home)
    assert (now["date"], now["month_only"], now["kind"], now["amount"]) == (
        "2025-06-01", True, "appraisal", "970000")  # fmt: skip
    correct(a, home, of, date="2025-06-01")  # the day itself is known
    assert approve(a, *shown(a))["not_approved"] == []
    assert values_of(a, home)[1]["month_only"] is False
    correct(a, home, of, date="2025-07-19", month_only=True)
    assert approve(a, *shown(a))["not_approved"] == []
    [_, now] = values_of(a, home)
    assert (now["date"], now["month_only"], now["amount"]) == ("2025-07-01", True, "970000")


# --- what the form refuses -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"amount": "0"}, "positive amount"),
        ({"amount": "-5"}, "amount"),
        ({"amount": "950000", "currency": "USD"}, "Never convert"),
        ({"amount": "950000", "currency": None}, "`currency`"),
        ({"date": "2999-01-01"}, "after today"),
        ({"date": "1980-01-01"}, "before 1986"),
        ({"date": "2025-02-30"}, "no such day"),
        ({"date": "2025-01-04"}, "before the purchase"),
        ({"kind": "purchase"}, "already has a purchase"),
        ({"date": "2025-09-01"}, "already a value of this kind"),
        ({"kind": "comparable_sales"}, "kind"),
        ({"month_only": True}, "goes with `date`"),
        ({}, "say what is wrong"),
        ({"kind": "appraisal", "date": "2025-06-01"}, "has this already"),
        ({"kind": "tax_assessment", "reason": " "}, "Say why"),
    ],
)
def test_what_the_form_refuses_is_refused(ready: Assistant, over: dict[str, Any], why: str) -> None:
    a, home = ready, flat(ready)
    of = valued(a, home)
    valued(a, home, date="2025-09-01")
    assert why in refusal(a, home, of, **over)
    assert statuses(a) == []


def rent_from(a: Assistant, home: int) -> None:
    file = rows_file(
        "01/02/2025,rent,owner,ILS,4000,,", home="Flat", covers="01/02/2025,28/02/2025"
    )
    imp = staged(upload(a.browser.client, **{"rows.csv": file})["rows.csv"])
    assert commit(a.browser.client, imp["id"]).status_code == 200


def test_a_start_after_a_recorded_row_is_told_only_with_full_details(a: Assistant) -> None:
    home = flat(a)
    rent_from(a, home)
    a.connect(pid(a.browser), "prepare")
    of = first_of(a, home)
    fits, after = correct(a, home, of, date="2025-02-01"), correct(a, home, of, date="2025-02-02")
    assert fits[0]["notes"] == after[0]["notes"] and len(after[0]["notes"]) == 2
    assert fits[0]["says"] == after[0]["says"] and "2025-02-01" not in str(after)
    [p] = shown(a)
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "rows_before"}]
    a.connect(pid(a.browser), "prepare", "details")
    assert "2025-02-01" in refusal(a, home, of, date="2025-02-02")


def paid(a: Assistant, home: int, amount: str) -> None:
    resp = a.browser.client.patch(f"/api/properties/{home}", json={
        "payments": [{"date": "2025-01-10", "amount": amount, "paid_by": "owner"}]})  # fmt: skip
    assert resp.status_code == 200, resp.text


def test_a_price_below_its_payments_is_told_only_with_full_details(a: Assistant) -> None:
    home = flat(a)
    paid(a, home, "800000")
    a.connect(pid(a.browser), "prepare")
    of = first_of(a, home)
    below, above = correct(a, home, of, amount="700000"), correct(a, home, of, amount="850000")
    assert below[0]["notes"] == above[0]["notes"] and len(below[0]["notes"]) == 2
    assert "800000" not in below[1] and "800,000" not in below[1]
    correct(a, home, of, amount="700000")
    [p] = shown(a)
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "payments_above_price"}]
    assert stored(a) == [FIRST] and shown(a) == [p]
    a.connect(pid(a.browser), "prepare", "details")
    assert "more than the price" in refusal(a, home, of, amount="700000")


@pytest.mark.parametrize(
    ("over", "typed", "code"),
    [
        ({"date": "2025-07-01"}, {"date": "2025-07-01"}, "value_exists"),
        ({"date": "2025-03-01"}, None, "before_purchase"),
        ({"date": "2025-05-01"}, {"date": "2025-01-01", "kind": "tax_assessment"}, None),
    ],
)
def test_one_that_no_longer_fits_stays_and_says_why(
    ready: Assistant, over: dict[str, Any], typed: dict[str, Any] | None, code: str | None
) -> None:
    """Checked again as it is approved: the property's other values may have changed."""
    a = ready
    home = flat(a, KNOWN | {"date": "2025-02-01"})
    of = valued(a, home)
    correct(a, home, of, **over)
    if typed is None:  # the first value becomes a purchase on a later day than the correction's
        body = BOUGHT | {"date": "2025-04-01"}
        url = f"/api/properties/{home}/values/{first_of(a, home)}"
        assert a.browser.client.put(url, json=body).status_code == 200
    else:
        valued(a, home, **typed)
    [p] = shown(a)
    done = approve(a, p)
    assert done["not_approved"] == ([] if code is None else [{"id": p["id"], "code": code}])
    assert statuses(a) == ["approved" if code is None else "waiting"]


def test_a_second_purchase_entered_since_is_refused(ready: Assistant) -> None:
    a, home = ready, flat(ready, KNOWN)
    of = valued(a, home, date=KNOWN["date"])
    correct(a, home, of, kind="purchase")
    [first] = [v for v in values_of(a, home) if v["id"] != of]
    url = f"/api/properties/{home}/values/{first['id']}"
    assert a.browser.client.put(url, json=BOUGHT).status_code == 200
    [p] = shown(a)
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "purchase_exists"}]


def test_a_start_moved_after_a_row_added_since_stays(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    correct(a, home, first_of(a, home), date="2025-03-01")
    rent_from(a, home)
    [p] = shown(a)
    assert approve(a, p)["not_approved"] == [{"id": p["id"], "code": "rows_before"}]


def test_a_purchase_that_becomes_a_known_value_drops_what_was_typed_of_it(
    ready: Assistant,
) -> None:
    a, home = ready, flat(ready)
    paid(a, home, "800000")
    correct(a, home, first_of(a, home), kind="known_value")
    assert approve(a, *shown(a))["not_approved"] == []
    [now] = homes_of(a)
    assert now["payments"] == [] and now["values"][0]["kind"] == "known_value"


# --- which value ---------------------------------------------------------------------------------


def test_a_value_of_another_property_or_portfolio_is_as_one_that_isnt_there(
    ready: Assistant,
) -> None:
    a, b = ready, ready.browser
    home, second = flat(a), add_home(b.client, name="Second")["account_id"]
    of, mine, first = first_of(a, second), first_of(a, home), pid(b)
    there = {"X-Tik-Portfolio": str(b.portfolio("Other"))}
    body = {"name": "Flat", "country": "IL", "occupancy": "rented", "first_value": BOUGHT}
    theirs = b.client.post("/api/properties", json=body, headers=there).json()
    their_value = theirs["values"][0]["id"]

    def none(value_id: int) -> str:
        return refusal(a, home, value_id, amount="5").replace(f"value {value_id}.", "value N.")

    assert none(of) == none(their_value) == none(9999) == none(2**40) == none(0)
    assert "no value N" in none(of)
    gone = refusal(a, 9999, their_value, amount="5").replace("9999", "N")
    assert refusal(a, theirs["account_id"], their_value, amount="5") == gone.replace(
        "N ", f"{theirs['account_id']} ")  # fmt: skip
    assert "no property" in gone and statuses(a) == []

    correct(a, home, mine, amount="5")
    [p] = shown(a, first)
    chosen = {"proposals": [{"id": p["id"], "seen": p["seen"]}]}
    done = b.client.post("/api/proposals/approve", json=chosen, headers=there).json()
    assert done["not_approved"] == [{"id": p["id"], "code": "proposal_gone"}]


def test_an_estimate_from_sales_and_an_account_are_refused(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    of = valued(a, home)
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(PropertyValue, of).kind = PropertyValueKind.COMPARABLE_SALES
        bank = Account(portfolio_id=pid(a.browser), institution=Institution.MANUAL,
                       account_kind=AccountKind.BROKERAGE, cash_model=CashModel.INSIDE,
                       display_name="Bank", base_currency="ILS")  # fmt: skip
        s.add(bank)
        s.flush()
        account = bank.id
    assert "sales of similar homes" in refusal(a, home, of, amount="5")
    assert "only a property" in refusal(a, account, of, amount="5")


@pytest.mark.parametrize("how", ["amount", "day", "deleted"])
def test_a_value_changed_or_deleted_meanwhile_ends_it_and_says_why(
    ready: Assistant, how: str
) -> None:
    a, client, home = ready, ready.browser.client, flat(ready)
    of = valued(a, home)
    correct(a, home, of, kind="tax_assessment")
    [p] = shown(a)
    url = f"/api/properties/{home}/values/{of}"
    body = {"date": "2025-06-01", "amount": "950000", "kind": "appraisal"}
    if how == "deleted":
        assert client.delete(url).status_code == 200
    else:
        over = {"amount": "951000"} if how == "amount" else {"date": "2025-06-02"}
        assert client.put(url, json=body | over).status_code == 200
    before = stored(a)
    assert send(a, p) == {
        "approved": [], "not_approved": [{"id": p["id"], "code": "value_changed"}]}  # fmt: skip
    assert stored(a) == before and shown(a) == []
    assert prepared(a)[0]["status"] == "ended"
    if how == "deleted":  # on SQLite the next one can get its id
        valued(a, home, amount="1")
        assert shown(a) == []


@pytest.mark.parametrize("form", ["value", "details"])
def test_one_whose_value_was_changed_and_changed_back_stays_ended(
    ready: Assistant, form: str
) -> None:
    a, client, home = ready, ready.browser.client, flat(ready)
    of = first_of(a, home)
    correct(a, home, of, date="2025-01-02")
    [p] = shown(a)
    url = f"/api/properties/{home}"

    def typed(amount: str) -> None:
        body = BOUGHT | {"amount": amount}
        if form == "value":
            resp = client.put(f"{url}/values/{of}", json=body)
        else:
            resp = client.patch(url, json={"first_value": body})
        assert resp.status_code == 200, resp.text

    typed(SECRET)  # saved as it was: nothing changed
    assert shown(a) == [p]
    typed("5")
    assert statuses(a) == ["ended"]
    assert send(a, p)["not_approved"] == [{"id": p["id"], "code": "value_changed"}]
    typed(SECRET)
    assert shown(a) == [] and send(a, p)["not_approved"][0]["code"] == "proposal_gone"


def test_a_deleted_property_ends_its_corrections(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    keeps, home = add_home(client, name="Keeps")["account_id"], flat(ready)
    correct(a, keeps, first_of(a, keeps), amount="5")
    correct(a, home, first_of(a, home), amount="5")
    change(a, home, area_sqm="70")
    assert client.delete(f"/api/properties/{home}").status_code == 204
    assert statuses(a) == ["waiting", "ended", "ended"]
    flat(a)  # the same value, and on SQLite the same ids
    assert [p["value_correction"]["account_id"] for p in shown(a)] == [keeps]


def test_one_of_a_property_or_portfolio_that_isnt_its_own_has_ended(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    correct(a, home, first_of(a, home), amount="5")
    with db(a.browser.client).sessions() as s:
        [p] = s.scalars(select(Proposal))
        assert proposals.correction_now(s, p) is not None
        subject = p.subject
        p.subject = proposals.value_subject(999, first_of(a, home))
        assert proposals.correction_now(s, p) is None
        p.subject, p.created_at = subject, datetime.now(UTC) - timedelta(days=31)
        s.commit()
    assert shown(a) == [] and prepared(a)[0]["status"] == "ended"


def test_several_approved_together(ready: Assistant) -> None:
    """A new name of the property doesn't change what was shown of its values."""
    a, home = ready, flat(ready)
    one, two = valued(a, home), valued(a, home, date="2025-09-01")
    change(a, home, name="Our flat")
    correct(a, home, one, date="2025-08-01")
    correct(a, home, two, date="2025-08-01")
    waits = shown(a)
    done = approve(a, *waits)
    assert done["approved"] == [waits[1]["id"], waits[0]["id"]]
    assert done["not_approved"] == [{"id": waits[2]["id"], "code": "value_exists"}]
    assert homes_of(a)[0]["name"] == "Our flat"


def test_its_waiting_files_are_read_again(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    stage(a, home, value("960000", "2025-07-01"))
    correct(a, home, first_of(a, home), date="2025-01-01")
    [p] = shown(a)
    with db(a.browser.client).sessions.begin() as s:
        s.execute(update(Import).values(preview_due=None))
        proposal_routes._correct_value(s, s.get_one(Proposal, p["id"]))
        s.flush()
        assert s.scalars(select(Import.preview_due)).one() is not None


# --- the saved amount ----------------------------------------------------------------------------


def test_the_saved_amount_and_whether_it_is_the_same_are_never_told(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    of = first_of(a, home)

    def told(amount: str) -> str:
        data, text = correct(a, home, of, amount=amount)
        [listed] = [x for x in prepared(a) if x["id"] == data["id"]]
        everything = f"{data}{text}{listed['what']}{listed['status']}{said(a, 'list_accounts')}"
        return everything.replace(data["id"], "proposal:N")

    wrong, right = told("123456"), told(SECRET)
    assert [x["status"] for x in prepared(a)] == ["waiting", "ended"]
    assert SECRET not in right and "900,000" not in right and "full details" in right
    assert wrong == right

    [p] = shown(a)  # the person does see that nothing would change
    assert p["value_correction"]["now"] == p["value_correction"]["proposed"]
    assert approve(a, p)["not_approved"] == [] and stored(a) == [FIRST]
    assert prepared(a)[0]["status"] == "accepted"
    # Nor beside a day that is refused, or a day that changes too.
    assert SECRET not in refusal(a, home, of, amount=SECRET, date="2999-01-01")
    assert "its day, its amount" in correct(a, home, of, amount=SECRET, date="2025-01-04")[1]


def test_with_full_details_the_saved_amount_is_told_and_the_same_one_refused(
    detailed: Assistant,
) -> None:
    a, home = detailed, flat(detailed)
    of = first_of(a, home)
    assert "has this already" in refusal(a, home, of, amount="900000.00")
    data, text = correct(a, home, of, amount="910000")
    assert data["value"]["amount"] == SECRET and "ILS 900000" in text and data["notes"] == []
    correct(a, home, of, amount=SECRET, date="2025-01-04")
    assert "its day." in prepared(a)[0]["what"] + "."


def test_the_other_tools_point_to_it(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    assert TOOL in stage_refusal(a, home, value(kind="purchase"))
    valued(a, home)
    assert TOOL in stage(a, home, value("951000"))[1]


# --- who may, and the form -----------------------------------------------------------------------


def test_it_needs_the_permission_and_a_manager(a: Assistant) -> None:
    b, home = a.browser, flat(a)
    call = {"account_id": home, "value_id": first_of(a, home), "kind": "known_value", **WHY}
    a.connect(pid(b), "details")
    assert a.call(TOOL, **call).status_code == 403
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    viewer = Assistant(b)
    viewer.connect(pid(b))
    resp = viewer.call(TOOL, **call)
    assert resp.status_code == 403 or resp.json()["result"]["isError"] is True
    assert statuses(a) == []


def test_the_form_reads_the_value_again_once_it_has_the_lock(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approval that came first isn't mixed with what the form saves."""
    client, real, home = ready.browser.client, property_routes.hold, flat(ready)

    def after_an_approval(session: Any, details: Property) -> None:
        real(session, details)
        session.execute(
            update(PropertyValue).values(amount=D("5")).execution_options(synchronize_session=False)
        )

    monkeypatch.setattr(property_routes, "hold", after_an_approval)
    url = f"/api/properties/{home}/values/{first_of(ready, home)}"
    now = client.put(url, json=BOUGHT | {"date": "2025-01-04"}).json()
    assert [(v["date"], v["amount"]) for v in now["values"]] == [("2025-01-04", SECRET)]
