"""An assistant sends similar homes' sales and a person approves tik's estimate from them
(docs/plan/21, "Comparable sales"): the tool, the answers on Data, saving, a rebuild. Invented."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from tik.config import get_settings
from tik.connector.sales import ESTIMATE_IN_TIK
from tik.db.base import Base
from tik.db.enums import ImportStatus, PropertyValueKind, Role
from tik.db.models import HouseIndexPoint, Import, PropertyValue
from tik.importers.added_sales import VERSION
from tik.ingest import added_sales
from tik.ingest.rebuild import rebuild
from tik.properties import PropertyError, Value
from tik.reconcile.freshness import local_today

from .connector import Assistant
from .test_auth import db, error, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_connector_rows import account, get, imports, prepared, ready  # noqa: F401
from .test_connector_values import answer as answer_values
from .test_connector_values import codes
from .test_connector_values import stage as stage_values
from .test_properties import NATIONAL
from .test_properties import add as add_home
from .uploads import previews_made

pytestmark = pytest.mark.postgres  # access control, locks and the queue


def flat(a: Assistant, area: str | None = "70", **more: Any) -> int:
    bought = {"date": "2023-01-05", "amount": "900000", "kind": "purchase"}
    more |= {} if area is None else {"area_sqm": area}
    return int(add_home(a.browser.client, name="Flat", first_value=bought, **more)["account_id"])


def sale(price: str, area: str = "70", day: str = "2025-06-01", **over: Any) -> dict[str, Any]:
    return {"date": day, "area_sqm": area, "price": price, **over}


# 20,000, 22,000 and 24,000 per m2 (docs/plan/10-analytics.md): 1,540,000 for 70 m2.
THREE = (sale("1400000"), sale("1540000", day="2025-07-01"), sale("1920000", "80"))


def sent(home: int, *sales: dict[str, Any], **over: Any) -> dict[str, Any]:
    return {"account_id": home, "source": "a list", "currency": "ILS",
            "sales": list(sales or THREE), **over}  # fmt: skip


def stage(
    a: Assistant, home: int, *sales: dict[str, Any], **over: Any
) -> tuple[dict[str, Any], str]:
    resp = a.call("stage_comparable_sales", **sent(home, *sales, **over))
    assert resp.status_code == 200, resp.text
    found = resp.json()["result"]
    assert found["isError"] is False, found
    return found["structuredContent"], found["content"][0]["text"]


def refusal(a: Assistant, home: int, *sales: dict[str, Any], **over: Any) -> str:
    body = a.call("stage_comparable_sales", **sent(home, *sales, **over)).json()
    if "error" in body:
        return json.dumps(body["error"])
    assert body["result"]["isError"] is True, body
    return str(body["result"]["content"][0]["text"])


def number(data: dict[str, Any]) -> int:
    return int(data["id"].removeprefix("sales-"))


def shown(a: Assistant, data: dict[str, Any]) -> dict[str, Any]:
    previews_made()
    found: dict[str, Any] = get(a, f"/api/imports/{number(data)}")["preview"]
    return found


def patch(a: Assistant, data: dict[str, Any], body: dict[str, Any]) -> Any:
    return a.browser.client.patch(f"/api/imports/{number(data)}/added", json=body)


def leave_out(a: Assistant, data: dict[str, Any], *sales: int, said: str = "leave_out") -> Any:
    resp = patch(a, data, {"answers": [{"rows": sales, "answer": said}]})
    assert resp.status_code == 200, resp.text
    return resp.json()["preview"]


def agree(a: Assistant, data: dict[str, Any], *keys: str) -> dict[str, Any]:
    of = shown(a, data)["sales"]["asked_of"]
    resp = patch(a, data, {"agree": {"of": of, "keys": keys}})
    assert resp.status_code == 200, resp.text
    found: dict[str, Any] = resp.json()["preview"]
    return found


def save(a: Assistant, data: dict[str, Any], seen: str | None = None) -> Any:
    seen = seen or shown(a, data)["token"]
    return a.browser.client.post(f"/api/imports/{number(data)}/commit", json={"seen": seen})


def estimates(a: Assistant) -> list[PropertyValue]:
    with db(a.browser.client).sessions() as s:
        kind = PropertyValueKind.COMPARABLE_SALES
        return list(s.scalars(select(PropertyValue).where(PropertyValue.kind == kind)))


def asked(preview: dict[str, Any]) -> list[str]:
    return [c["key"] for c in preview["sales"]["comparison"]["checks"] if c["asks"]]


def test_sales_wait_for_a_person_who_saves_the_estimate(a: Assistant) -> None:
    a.connect(pid(a.browser), "prepare", "details")
    home = flat(a)
    first = THREE[0] | {
        "rooms": "3.5", "floor": 0, "building_year": 1995, "type": "apartment",
        "source_text": "line 1",
    }  # fmt: skip
    data, text = stage(a, home, first, *THREE[1:])
    today = local_today().isoformat()
    assert (data["status"], data["sales"], data["to_ask"], data["to_settle"]) == (
        "waiting", 3, [], [])  # fmt: skip
    assert data["estimate"] == {
        "day": today, "amount": "1540000.00", "low": "1463000.00", "high": "1617000.00",
        "index_day": None,
    }  # fmt: skip
    assert "ILS 1540000.00" in text and "Nothing was saved" in text and data["id"] in text
    assert "No house-price index" in text and data["approve_at"] in text
    assert estimates(a) == []
    [imp] = imports(a)
    assert imp.status is ImportStatus.STAGED and imp.parser_version == VERSION
    whole = shown(a, data)
    assert whole["ready"] is True and whole["values"] is None and whole["added"] is None
    sales = whole["sales"]
    assert (sales["assistant"], sales["source"], sales["area_sqm"]) == ("Helper", "a list", "70")
    assert sales["sales"][0] == {
        "number": 1, "day": "2025-06-01", "area_sqm": "70", "price": "1400000", "share": None,
        "rooms": "3.5", "floor": 0, "built": 1995, "kind": "apartment",
        "land_parcel": None, "source_text": "line 1", "unclear": [], "left_out": False,
    }  # fmt: skip
    assert sales["counted"] == [1, 2, 3] and sales["comparison"]["amount"] == "1540000.00"
    [listed] = prepared(a)
    assert (listed["id"], listed["status"], listed["can_replace"]) == (data["id"], "waiting", True)
    assert listed["what"].startswith("sales of similar homes from")
    assert save(a, data).status_code == 200
    [value] = estimates(a)
    assert (value.date.isoformat(), f"{value.amount:f}", f"{value.low:f}") == (
        today, "1540000", "1463000")  # fmt: skip
    assert value.sales is not None and [s["price"] for s in value.sales] == [
        "1400000", "1540000", "1920000"]  # fmt: skip
    assert value.sales[0]["note"] == "apartment · 1995"
    assert prepared(a)[0]["status"] == "saved"
    assert get(a, "/api/imports/pending")["imports"] == get(a, "/api/imports/added") == []
    assert save(a, data, "x").status_code == 409
    # The property's own form can correct it.
    [mine] = get(a, "/api/properties")
    assert mine["values"][-1]["sales"][0]["rooms"] == "3.5"


def test_without_details_the_estimate_is_only_in_tik(ready: Assistant) -> None:
    data, text = stage(ready, flat(ready))
    assert data["estimate"] is None and ESTIMATE_IN_TIK in text
    assert "1540000" not in text


def test_what_tik_asks_is_answered_before_saving(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    data, text = stage(a, home, *THREE, THREE[0], sale("9000000", "300"))
    assert data["to_settle"] == [] and len(data["to_ask"]) == 2
    assert data["to_ask"][0] == "sale 4 has the same day, size and price as sale 1"
    assert "sale 5 is of a home much larger or smaller" in data["to_ask"][1]
    assert data["to_ask"][1] in text
    whole = shown(a, data)
    assert codes(whole) == ["sales_unanswered"] and whole["conflicts"][0]["params"] == {
        "rows": "4, 5"}  # fmt: skip
    assert asked(whole) == ["same_sale:3", "area:4"]
    assert save(a, data).status_code == 409
    whole = agree(a, data, "area:4")
    assert whole["conflicts"][0]["params"] == {"rows": "4"}
    assert whole["sales"]["agreed"] == ["area:4"]
    whole = agree(a, data, *asked(whole))
    # Saved by itself, never with others at once.
    assert whole["conflicts"] == [] and whole["blockers"] == [] and whole["ready"] is False
    files = [{"id": number(data), "seen": whole["token"]}]
    a.browser.client.post("/api/imports/approve", json={"files": files})
    assert estimates(a) == []
    assert save(a, data).status_code == 200
    [value] = estimates(a)
    assert value.sales is not None and len(value.sales) == 5


def test_a_sale_of_the_home_itself_is_asked_about(ready: Assistant) -> None:
    a, home = ready, flat(ready, land_parcel="10001-20-3")
    own, near, far = (
        THREE[0] | {"land_parcel": "10001/0020/003"},
        THREE[1] | {"land_parcel": "10001-20-000"},
        THREE[2] | {"land_parcel": "10001-21-3"},
    )
    data, text = stage(a, home, sale("", unclear=["price"]), own, near, far, sale("1500000"))
    assert len(data["to_ask"]) == 1 and data["to_ask"][0] in text
    assert data["to_ask"][0].startswith("sale 2 has the property's own block, parcel and sub-")
    whole = leave_out(a, data, 1)
    assert whole["sales"]["land_parcel"] == "10001-20-3"
    assert [s["land_parcel"] for s in whole["sales"]["sales"]] == [
        None, "10001-20-3", "10001-20", "10001-21-3", None]  # fmt: skip
    assert asked(whole) == ["own_home:0"] and codes(whole) == ["sales_unanswered"]
    assert save(a, data).status_code == 409
    agree(a, data, "own_home:0")
    assert save(a, data).status_code == 200
    [value] = estimates(a)
    assert value.sales is not None and [s["land_parcel"] for s in value.sales] == [
        "10001-20-3", "10001-20", "10001-21-3", None]  # fmt: skip


def test_a_changed_parcel_of_the_property_asks_anew(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    data, _ = stage(a, home, THREE[0] | {"land_parcel": "10001-20-3"}, *THREE[1:])
    before = shown(a, data)
    assert data["to_ask"] == asked(before) == [] and before["ready"] is True
    url = f"/api/properties/{home}"
    assert a.browser.client.patch(url, json={"land_parcel": "10001-20-3"}).status_code == 200
    previews_made()
    with db(a.browser.client).sessions() as s:  # as Data lists it, not only once it is opened
        [stored] = s.scalars(select(Import.preview_json)).all()
    assert stored is not None and [n["code"] for n in stored["conflicts"]] == ["sales_unanswered"]
    error(save(a, data, before["token"]), 409, "import_blocked")
    whole = shown(a, data)
    assert asked(whole) == ["own_home:0"] and codes(whole) == ["sales_unanswered"]
    assert a.browser.client.patch(url, json={"land_parcel": None}).status_code == 200
    assert asked(shown(a, data)) == []


def test_a_tick_whose_question_went_doesnt_hold_up_the_next(ready: Assistant) -> None:
    a, home = ready, flat(ready, land_parcel="10001-20-3")
    data, _ = stage(
        a, home, THREE[0] | {"land_parcel": "10001-20-3"},
        THREE[1] | {"land_parcel": "10001-20-4"}, THREE[2],
    )  # fmt: skip
    assert agree(a, data, "own_home:0")["sales"]["agreed"] == ["own_home:0"]
    url = f"/api/properties/{home}"
    assert a.browser.client.patch(url, json={"land_parcel": "10001-20-4"}).status_code == 200
    whole = shown(a, data)
    assert asked(whole) == ["own_home:1"] and whole["sales"]["agreed"] == []
    # The same question again has its answer again.
    assert a.browser.client.patch(url, json={"land_parcel": "10001-20-3"}).status_code == 200
    assert shown(a, data)["sales"]["agreed"] == ["own_home:0"]
    assert a.browser.client.patch(url, json={"land_parcel": "10001-20-4"}).status_code == 200
    # As the card sends it: what is agreed, and the new one.
    agreed = shown(a, data)["sales"]["agreed"]
    assert agree(a, data, *agreed, "own_home:1")["conflicts"] == []
    assert save(a, data).status_code == 200


def test_an_answer_holds_only_for_the_sales_it_was_given_about(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    big, bigger = sale("9000000", "300"), sale("9600000", "320")
    data, _ = stage(a, home, *THREE, big, bigger)
    before = shown(a, data)
    agree(a, data, "area:3")
    # Without the first one, the checks' places are of other sales.
    whole = leave_out(a, data, 1)
    assert whole["sales"]["counted"] == [2, 3, 4, 5] and whole["sales"]["agreed"] == []
    assert asked(whole) == ["area:2", "area:3"]
    old = {"agree": {"of": before["sales"]["asked_of"], "keys": ["area:3"]}}
    error(patch(a, data, old), 409, "preview_changed")
    now = {"agree": {"of": whole["sales"]["asked_of"], "keys": ["area:0"]}}
    error(patch(a, data, now), 409, "preview_changed")
    # Back as they were, so is the answer.
    assert leave_out(a, data, 1, said="reset")["sales"]["agreed"] == ["area:3"]
    # Another size of the property's own asks anew.
    url = f"/api/properties/{home}"
    assert a.browser.client.patch(url, json={"area_sqm": "75"}).status_code == 200
    assert shown(a, data)["sales"]["agreed"] == []
    # Nothing of it is for values.
    values, _ = stage_values(a, home)
    path = f"/api/imports/{values['id'].removeprefix('values-')}/added"
    assert a.browser.client.patch(path, json=old).status_code == 422
    answer_values(a, values, "leave_out", 1)


def test_sales_that_dont_make_an_estimate_are_to_settle(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    data, _ = stage(a, home, *THREE[:2], sale("", unclear=["price"]))
    assert codes(shown(a, data)) == ["sales_unclear", "sales_too_few"]
    assert "sale(s) 3 have a detail" in data["to_settle"][0]
    assert codes(leave_out(a, data, 3)) == ["sales_too_few"]
    assert codes(leave_out(a, data, 1, 2)) == ["sales_too_few"]
    assert save(a, data).status_code == 409
    # The size goes while they wait, and comes back.
    data, _ = stage(a, home)
    url = f"/api/properties/{home}"
    assert a.browser.client.patch(url, json={"area_sqm": None}).status_code == 200
    whole = shown(a, data)
    assert codes(whole) == ["sales_no_area"] and whole["sales"]["comparison"] is None
    assert a.browser.client.patch(url, json={"area_sqm": "70"}).status_code == 200
    assert save(a, data).status_code == 200
    # One estimate a day.
    again, _ = stage(a, home, *THREE, sale("1500000"))
    assert codes(shown(a, again)) == ["sales_estimated_today"]
    assert "already has an estimate" in again["to_settle"][0]
    assert save(a, again).status_code == 409
    assert len(estimates(a)) == 1


def test_with_details_and_too_few_sales_no_estimate_is_said(a: Assistant) -> None:
    a.connect(pid(a.browser), "prepare", "details")
    data, text = stage(a, flat(a), *THREE[:2], sale("", unclear=["price"]))
    assert data["estimate"] is None and "tik's estimate" not in text
    assert ESTIMATE_IN_TIK not in text


def test_a_tick_taken_back_leaves_the_batch_to_be_replaced(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    data, _ = stage(a, home, *THREE, THREE[0])
    agree(a, data, "same_sale:3")
    assert "begun to check" in refusal(a, home, replaces=data["id"])
    assert agree(a, data)["sales"]["agreed"] == []
    assert stage(a, home, replaces=data["id"])[0]["status"] == "waiting"


def test_one_that_couldnt_be_read_can_be_sent_again(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    batch = (*THREE, sale("", unclear=["price"]))
    first, _ = stage(a, home, *batch)
    leave_out(a, first, 4)
    assert save(a, first).status_code == 200
    assert stage(a, home, *batch)[0]["status"] == "waiting"


def test_an_estimate_no_home_can_have_is_to_settle(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuses(*_: Any) -> Value:
        raise PropertyError("bad_amount", "no home is worth that much")

    monkeypatch.setattr(added_sales, "estimate_of", refuses)
    data, _ = stage(ready, flat(ready))
    assert codes(shown(ready, data)) == ["sales_dont_fit"]


def test_the_index_moves_the_prices_and_is_named(a: Assistant) -> None:
    a.connect(pid(a.browser), "prepare", "details")
    home = flat(a, index_series=NATIONAL)
    with db(a.browser.client).sessions.begin() as s:
        for day, figure in ((date(2025, 5, 31), 100), (date(2025, 12, 31), 105)):
            s.add(HouseIndexPoint(series=NATIONAL, date=day, value=Decimal(figure)))
    data, text = stage(a, home, *(x | {"date": "2025-06-01"} for x in THREE))
    assert data["estimate"]["amount"] == "1617000.00"
    assert data["estimate"]["index_day"] == "2025-12-31" and "31/12/2025" in text


def test_what_the_form_refuses_is_refused(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    assert "at least 3" in refusal(a, home, *THREE[:2])
    assert "currency (ILS)" in refusal(a, home, currency="USD")
    soon = (datetime.now(UTC) + timedelta(days=3)).date().isoformat()
    assert "sale 4 is on a day" in refusal(a, home, *THREE, sale("1", day=soon))
    assert "sale 4" in refusal(a, home, *THREE, sale("0"))
    assert "sale 1" in refusal(a, home, sale("1500000", "0"), *THREE)
    assert "sale 4" in refusal(a, home, *THREE, sale("1500000", day="1970-01-01"))
    assert "'price' is missing" in refusal(a, home, *THREE, sale(""))
    assert "'area_sqm' is missing" in refusal(a, home, *THREE, sale("1500000", ""))
    assert "share" in refusal(a, home, *THREE, sale("1500000", share="2"))
    assert "above 0" in refusal(a, home, *THREE, sale("1500000", share="0.0"))
    bad = refusal(a, home, *THREE, sale("1500000", land_parcel="10001"))
    assert "sale 4: a block, a parcel" in bad
    abroad = flat(a, country="US", currency="USD")
    given = [x | {"land_parcel": "10001-20-3"} for x in THREE]
    assert "only of a property in Israel" in refusal(a, abroad, *given, currency="USD")
    assert "address" in refusal(a, home, *THREE, sale("1500000", address="x"))
    assert "`source`" in refusal(a, home, source=" ")
    assert "only a property" in refusal(a, account(a))
    assert "no account 987654" in refusal(a, 987654)
    assert "own size" in refusal(a, flat(a, None))
    assert imports(a) == []


def test_only_a_manager_with_the_permission_sends_and_answers(a: Assistant) -> None:
    b, home = a.browser, flat(a)
    a.connect(pid(b), "details")
    assert a.call("stage_comparable_sales", **sent(home)).status_code == 403
    a.connect(pid(b), "prepare")
    data, _ = stage(a, home)
    of = shown(a, data)["sales"]["asked_of"]
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    assert shown(a, data)["sales"]["sales"]
    assert patch(a, data, {"agree": {"of": of, "keys": []}}).status_code == 403
    assert save(a, data).status_code == 403
    assert estimates(a) == []


def test_staging_changes_only_what_is_prepared(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    used = {"imports", "connections", "connector_tokens", "users", "analytics_cache",
            "data_version"}  # fmt: skip

    def others() -> dict[str, list[str]]:
        with db(a.browser.client).sessions() as s:
            return {
                t.name: sorted(map(repr, s.execute(select(t)).all()))
                for t in Base.metadata.sorted_tables
                if t.name not in used
            }

    before = others()
    first, _ = stage(a, home, *THREE, sale("", unclear=["price"]))
    stage(a, home, replaces=first["id"])
    stage(a, home)
    assert others() == before


def test_sent_again_they_are_one_batch_while_their_estimate_is_there(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    first, _ = stage(a, home)
    again, text = stage(a, home)
    assert (again["status"], again["id"]) == ("already_waiting", first["id"])
    assert "Nothing new" in text
    assert save(a, first).status_code == 200
    assert stage(a, home)[0]["status"] == "already_saved"
    [value] = estimates(a)
    url = f"/api/properties/{home}/values/{value.id}"
    assert a.browser.client.delete(url).status_code in (200, 204)
    # With one left out, the estimate isn't of these sales.
    four = (*THREE, sale("1500000", day="2025-08-01"))
    part, _ = stage(a, home, *four)
    leave_out(a, part, 4)
    assert save(a, part).status_code == 200
    assert stage(a, home, *four)[0]["status"] == "waiting"


def test_they_are_replaced_until_the_person_answers(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    first, _ = stage(a, home)
    more = (*THREE, sale("1500000", day="2025-08-01"))
    second, _ = stage(a, home, *more, replaces=first["id"])
    assert [(p["id"], p["status"]) for p in prepared(a)] == [
        (second["id"], "waiting"), (first["id"], "replaced"),
    ]  # fmt: skip
    values, _ = stage_values(a, home)
    refusal(a, home, replaces=values["id"])
    leave_out(a, second, 4)
    assert "begun to check" in refusal(a, home, replaces=second["id"])


def test_an_estimate_that_moved_is_seen_again_before_saving(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, home = ready, flat(ready)
    data, _ = stage(a, home)
    seen = shown(a, data)["token"]
    url = f"/api/properties/{home}"
    assert a.browser.client.patch(url, json={"area_sqm": "71"}).status_code == 200
    error(save(a, data, seen), 409, "preview_changed")
    assert estimates(a) == []
    # Opened on a later day, it is that day's estimate.
    later: date = local_today() + timedelta(days=3)
    monkeypatch.setattr("tik.ingest.staging.local_today", lambda: later)
    whole = shown(a, data)
    assert whole["sales"]["comparison"]["day"] == later.isoformat()
    assert save(a, data).status_code == 200
    assert [v.date for v in estimates(a)] == [later]


def test_a_waiting_batch_goes_with_its_property(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    stage(a, home)
    assert a.browser.client.delete(f"/api/properties/{home}?rows=0").status_code == 204
    assert prepared(a) == [] and imports(a) == []


def test_a_rebuild_leaves_batches_out_and_keeps_the_estimate(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    saved, _ = stage(a, home)
    assert save(a, saved).status_code == 200
    waiting, _ = stage(a, home, *THREE, sale("1500000", day="2025-08-01"))
    leave_out(a, waiting, 4)
    with db(a.browser.client).sessions() as s:
        rebuild(s, get_settings())
        s.commit()
    assert [v.amount for v in estimates(a)] == [1540000]
    assert [p["status"] for p in prepared(a)] == ["waiting", "saved"]
    assert [s["left_out"] for s in shown(a, waiting)["sales"]["sales"]] == [False] * 3 + [True]
