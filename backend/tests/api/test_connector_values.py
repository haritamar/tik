"""An assistant sends a property's values and a person approves them (docs/plan/21, "A property's
values"): the tool, the answers on Data, saving, and a rebuild. Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from tik.api.guard import rebuild_active
from tik.config import get_settings
from tik.connector import values as connector_values
from tik.db.base import Base
from tik.db.enums import ImportStatus, Role
from tik.db.models import Import, PropertyValue
from tik.importers.added_values import VERSION
from tik.ingest.rebuild import rebuild

from ..test_property_rows import rows_file
from .connector import Assistant
from .test_auth import db, error, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_connector_rows import account, get, imports, of_home, paid, prepared, ready  # noqa: F401
from .test_connector_rows import stage as stage_rows
from .test_imports import commit, staged, upload
from .test_properties import add as add_home
from .uploads import previews_made

pytestmark = pytest.mark.postgres  # access control, locks and the queue

BOUGHT = {"date": "2025-01-05", "amount": "900000", "kind": "purchase"}
KNOWN = BOUGHT | {"kind": "known_value"}


def flat(a: Assistant, first: dict[str, str] = BOUGHT) -> int:
    return int(add_home(a.browser.client, name="Flat", first_value=first)["account_id"])


def value(amount: str = "950000", day: str = "2025-06-01", **over: Any) -> dict[str, Any]:
    return {"date": day, "kind": "appraisal", "currency": "ILS", "amount": amount, **over}


def sent(home: int, *values: dict[str, Any], **over: Any) -> dict[str, Any]:
    return {"account_id": home, "source": "a letter", "values": list(values) or [value()], **over}


def stage(
    a: Assistant, home: int, *values: dict[str, Any], **over: Any
) -> tuple[dict[str, Any], str]:
    resp = a.call("stage_property_values", **sent(home, *values, **over))
    assert resp.status_code == 200, resp.text
    found = resp.json()["result"]
    assert found["isError"] is False, found
    return found["structuredContent"], found["content"][0]["text"]


def refusal(a: Assistant, home: int, *values: dict[str, Any], **over: Any) -> str:
    body = a.call("stage_property_values", **sent(home, *values, **over)).json()
    if "error" in body:
        return json.dumps(body["error"])
    assert body["result"]["isError"] is True, body
    return str(body["result"]["content"][0]["text"])


def number(data: dict[str, Any]) -> int:
    return int(data["id"].removeprefix("values-"))


def stored(a: Assistant) -> list[tuple[str, str, str]]:
    with db(a.browser.client).sessions() as s:
        found = s.scalars(select(PropertyValue).order_by(PropertyValue.date, PropertyValue.kind))
        return [(v.date.isoformat(), v.kind.value, f"{v.amount:f}") for v in found]


def shown(a: Assistant, data: dict[str, Any]) -> dict[str, Any]:
    previews_made()
    found: dict[str, Any] = get(a, f"/api/imports/{number(data)}")["preview"]
    return found


def codes(preview: dict[str, Any]) -> list[str]:
    return [n["code"] for n in preview["conflicts"]]


def answer(a: Assistant, data: dict[str, Any], said: str, *values: int) -> dict[str, Any]:
    resp = a.browser.client.patch(
        f"/api/imports/{number(data)}/added", json={"answers": [{"rows": values, "answer": said}]}
    )
    assert resp.status_code == 200, resp.text
    found: dict[str, Any] = resp.json()["preview"]
    return found


def save(a: Assistant, data: dict[str, Any], seen: str | None = None) -> Any:
    seen = seen or shown(a, data)["token"]
    return a.browser.client.post(f"/api/imports/{number(data)}/commit", json={"seen": seen})


FIRST = ("2025-01-05", "purchase", "900000")


def test_values_wait_for_a_person_who_saves_them(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    data, text = stage(
        a, home, value(source_text="page 2"),
        value("960000", "2025-09-01", kind="tax_assessment", month_only=True),
    )  # fmt: skip
    assert (data["status"], data["values"]) == ("waiting", 2)
    assert data["asked_about"] == data["to_settle"] == data["notes"] == []
    assert data["approve_at"] in text and "Nothing was saved" in text and data["id"] in text
    assert stored(a) == [FIRST]
    [imp] = imports(a)
    assert imp.status is ImportStatus.STAGED and imp.parser_version == VERSION
    assert imp.connection_id is not None and imp.uploaded_by is not None
    [card] = get(a, "/api/imports/pending")["imports"]
    assert card["id"] == imp.id and card["preview"]["values"]["source"] == "a letter"
    whole = shown(a, data)
    assert whole["ready"] is True and whole["added"] is None
    assert whole["values"]["assistant"] == "Helper"
    assert [v["source_text"] for v in whole["values"]["values"]] == ["page 2", None]
    assert whole["values"]["values"][1] == {
        "number": 2, "day": "2025-09-01", "month_only": True, "kind": "tax_assessment",
        "currency": "ILS", "amount": "960000", "source_text": None, "unclear": [],
        "left_out": False, "there": None,
    }  # fmt: skip
    [listed] = prepared(a)
    assert (listed["id"], listed["status"], listed["can_replace"]) == (data["id"], "waiting", True)
    assert listed["what"].startswith("values from")
    assert save(a, data).status_code == 200
    assert stored(a) == [
        FIRST, ("2025-06-01", "appraisal", "950000"), ("2025-09-01", "tax_assessment", "960000"),
    ]  # fmt: skip
    assert prepared(a)[0]["status"] == "saved"
    # They are the property's own now: nothing of the batch is left to save or to remove.
    assert get(a, "/api/imports/pending")["imports"] == get(a, "/api/imports/added") == []
    assert save(a, data, "x").status_code == 409
    [mine] = get(a, "/api/properties")
    assert len(mine["values"]) == 3


def test_a_value_of_the_same_kind_and_day_is_asked_about_and_stays(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    assert save(a, stage(a, home)[0]).status_code == 200
    before = stored(a)
    data, text = stage(a, home, value("999000"), value("970000", "2025-08-01"))
    assert data["asked_about"] == [
        {"value": 1, "where": "saved", "kind": "appraisal", "day": "2025-06-01", "amount": None}
    ]
    assert "stays as it is" in text and "950000" not in text  # without full details
    whole = shown(a, data)
    assert codes(whole) == ["values_already_there"] and whole["ready"] is False
    assert whole["values"]["values"][0]["there"] == {
        "amount": "950000", "month_only": False, "number": None,
    }  # fmt: skip
    assert save(a, data).status_code == 409
    assert stored(a) == before
    whole = answer(a, data, "leave_out", 1)
    assert whole["ready"] is True and whole["values"]["values"][0]["left_out"] is True
    assert codes(answer(a, data, "reset", 1)) == ["values_already_there"]
    answer(a, data, "leave_out", 1)
    assert save(a, data).status_code == 200
    assert stored(a) == [*before, ("2025-08-01", "appraisal", "970000")]


def test_a_month_is_the_same_day_as_its_first_and_a_batch_can_repeat_itself(a: Assistant) -> None:
    a.connect(pid(a.browser), "prepare", "details")
    home = flat(a)
    data, text = stage(a, home, value(), value("940000", "2025-06-17", month_only=True))
    assert data["asked_about"] == [
        {"value": 2, "where": "same_batch", "kind": "appraisal", "day": "2025-06-17",
         "amount": "950000"}
    ]  # fmt: skip
    assert "an earlier one of these, ILS 950000" in text
    # With the first one left out the second is no repeat.
    assert answer(a, data, "leave_out", 1)["ready"] is True
    assert codes(answer(a, data, "leave_out", 2)) == ["values_nothing_left"]
    assert save(a, data).status_code == 409


def test_a_second_purchase_is_refused(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    second = value("910000", "2025-02-01", kind="purchase")
    assert "one purchase" in refusal(a, home, value(), second)
    assert "one purchase" in refusal(a, home, value("900000", "2025-01-05", kind="purchase"))
    assert imports(a) == []
    # Also one that was sent before the person entered the purchase.
    home = flat(a, KNOWN)
    assert "more than one" in refusal(a, home, second, second | {"date": "2025-01-02"})
    bought = value("880000", "2025-01-02", kind="purchase")
    data, _ = stage(a, home, bought)
    assert shown(a, data)["ready"] is True
    typed = {"date": "2025-01-01", "amount": "870000", "kind": "purchase"}
    resp = a.browser.client.post(f"/api/properties/{home}/values", json=typed)
    assert resp.status_code in (200, 201), resp.text
    assert codes(shown(a, data)) == ["values_second_purchase"]
    before = stored(a)
    assert save(a, data).status_code == 409
    assert stored(a) == before


def test_what_the_form_refuses_is_refused(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    assert "USD" not in refusal(a, home, value(currency="USD"))
    assert "currency (ILS)" in refusal(a, home, value(currency="USD"))
    tomorrow = (datetime.now(UTC) + timedelta(days=3)).date().isoformat()
    assert "value 1" in refusal(a, home, value(day=tomorrow))
    assert "value 2" in refusal(a, home, value(), value("0", "2025-07-01"))
    assert "value 1" in refusal(a, home, value(day="1900-01-01"))
    assert "'amount' is missing" in refusal(a, home, value(""))
    assert "literal_error" in refusal(a, home, value(kind="comparable_sales"))
    assert "low" in refusal(a, home, value(low="1"))
    assert "`source`" in refusal(a, home, source=" ")
    assert "only a property" in refusal(a, account(a))
    assert "no account 987654" in refusal(a, 987654)
    assert imports(a) == []


def test_values_that_dont_fit_are_to_settle(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    data, _ = stage(a, home, value(day="2024-12-01"), value(amount="", unclear=["amount"]),
                    value(currency="USD", unclear=["currency"], day="2025-07-01"))  # fmt: skip
    assert codes(shown(a, data)) == ["values_unclear", "values_before_purchase"]
    assert "value(s) 2, 3" in data["to_settle"][0]
    assert "value(s) 1 " in data["to_settle"][1]
    # A purchase that comes after what the property has.
    home = flat(a, KNOWN)
    late = value("880000", "2025-02-01", kind="purchase")
    data, _ = stage(a, home, late, source="a deed")
    assert codes(shown(a, data)) == ["values_purchase_after_others"]


def test_an_earlier_value_says_that_the_history_starts_earlier(ready: Assistant) -> None:
    a, home = ready, flat(ready, KNOWN)
    data, _ = stage(a, home, value(day="2024-03-01"))
    [note] = shown(a, data)["warnings"]
    assert note["code"] == "values_start_earlier" and shown(a, data)["ready"] is True
    assert "01/03/2024 instead of 05/01/2025" in data["notes"][0]
    assert save(a, data).status_code == 200
    assert stored(a)[0] == ("2024-03-01", "appraisal", "950000")


def test_without_details_what_was_paid_cant_be_guessed(a: Assistant) -> None:
    """A price below the payments of it, and one that isn't, get the same answer."""
    home, b = flat(a), a.browser
    known = {"date": "2025-01-05", "amount": "900000", "kind": "known_value"}
    made = b.client.post(f"/api/properties/{home}/values", json=known)
    assert made.status_code in (200, 201), made.text
    paid_so_far = rows_file("01/02/2025,purchase_payment,owner,ILS,500000,,", home="Flat",
                            covers="01/01/2025,31/12/2025")  # fmt: skip
    imp = staged(upload(b.client, **{"paid.csv": paid_so_far})["paid.csv"])
    resp = commit(b.client, imp["id"])
    assert resp.status_code == 200, resp.text
    # Its payments stay when the person removes the purchase.
    [mine] = get(a, "/api/properties")
    [bought_id] = [v["id"] for v in mine["values"] if v["kind"] == "purchase"]
    resp = b.client.delete(f"/api/properties/{home}/values/{bought_id}")
    assert resp.status_code in (200, 204), resp.text

    def said(amount: str) -> tuple[list[str], list[str], list[str]]:
        bought = value(amount, "2025-01-02", kind="purchase")
        data, _ = stage(a, home, bought, value(day="2025-01-01"), source=f"at {amount}")
        return data["to_settle"], data["notes"], codes(shown(a, data))

    a.connect(pid(b), "prepare")
    fits, below = said("500000"), said("499999")
    assert fits[:2] == below[:2] and connector_values.SEEN_IN_TIK in fits[1]
    assert len(fits[1]) == 2  # with what an earlier first day does
    assert fits[2] == ["values_before_purchase"]
    assert set(below[2]) == {"values_before_purchase", "values_below_payments"}
    a.connect(pid(b), "prepare", "details")
    settle, notes, _ = said("499998")
    assert any("less than the payments" in s for s in settle)
    assert connector_values.SEEN_IN_TIK not in notes


def test_only_a_manager_with_the_permission_sends_and_answers(a: Assistant) -> None:
    b, home = a.browser, flat(a)
    family = pid(b)
    a.connect(family, "details")
    assert a.call("stage_property_values", **sent(home)).status_code == 403
    a.connect(family, "prepare")
    data, _ = stage(a, home)
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    assert shown(a, data)["values"]["values"]
    body = {"answers": [{"rows": [1], "answer": "leave_out"}]}
    path = f"/api/imports/{number(data)}"
    assert b.client.patch(f"{path}/added", json=body).status_code == 403
    assert b.client.post(f"{path}/commit", json={}).status_code == 403
    assert stored(a) == [FIRST]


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
    first, _ = stage(
        a, home, value(), value(day="2024-01-01"), value(amount="", unclear=["amount"])
    )
    stage(a, home, value("951000"), replaces=first["id"])
    stage(a, home, value("951000"))
    assert others() == before


def test_sent_again_they_are_one_batch_while_their_values_are_there(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    first, _ = stage(a, home)
    again, text = stage(a, home)
    assert (again["status"], again["id"]) == ("already_waiting", first["id"])
    assert "Nothing new" in text
    assert save(a, first).status_code == 200
    assert stage(a, home)[0]["status"] == "already_saved"
    [mine] = get(a, "/api/properties")
    [added] = [v["id"] for v in mine["values"] if v["kind"] == "appraisal"]
    resp = a.browser.client.delete(f"/api/properties/{home}/values/{added}")
    assert resp.status_code in (200, 204), resp.text
    assert stage(a, home)[0]["status"] == "waiting"


def test_one_left_out_can_be_sent_again(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    both = value(), value("970000", "2025-08-01")
    first, _ = stage(a, home, *both)
    answer(a, first, "leave_out", 2)
    assert save(a, first).status_code == 200
    again, _ = stage(a, home, *both)
    assert again["status"] == "waiting" and [x["value"] for x in again["asked_about"]] == [1]
    answer(a, again, "leave_out", 1)
    assert save(a, again).status_code == 200
    assert stage(a, home, *both)[0]["status"] == "already_saved"


def test_sent_again_after_one_of_two_alike_was_left_out(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    alike = value(), value("940000")
    first, _ = stage(a, home, *alike)
    answer(a, first, "leave_out", 2)
    assert save(a, first).status_code == 200
    again, text = stage(a, home, *alike)
    assert (again["status"], again["id"]) == ("already_saved", first["id"])
    assert "has a value of each one's kind and day" in text and "were saved" not in text
    assert "left some of these out" in text and "Nothing new was sent" in text


def test_sent_again_with_a_saved_purchase_the_others_can_go_without_it(ready: Assistant) -> None:
    a, home = ready, flat(ready, KNOWN)
    bought = value("880000", "2025-01-02", kind="purchase")
    first, _ = stage(a, home, bought, value())
    answer(a, first, "leave_out", 2)
    assert save(a, first).status_code == 200
    said = refusal(a, home, bought, value())
    assert (
        "one purchase" in said
        and "correction. The other values can be sent without it. Read" in said
    )
    assert stage(a, home, value())[0]["status"] == "waiting"
    # With nothing else in the batch, no others are mentioned.
    alone = refusal(a, home, bought | {"amount": "890000", "date": "2025-01-03"})
    assert "propose_value_correction. Read" in alone and "other values" not in alone


def test_the_later_of_two_alike_is_asked_about(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    data, _ = stage(a, home, value(day="2025-06-17", month_only=True), value("940000"))
    assert [(x["value"], x["where"]) for x in data["asked_about"]] == [(2, "same_batch")]


def test_they_are_replaced_until_the_person_answers(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    first, _ = stage(a, home)
    second, _ = stage(a, home, value("951000"), replaces=first["id"])
    assert [(p["id"], p["status"]) for p in prepared(a)] == [
        (second["id"], "waiting"), (first["id"], "replaced"),
    ]  # fmt: skip
    # A batch of rows isn't one of values, nor the other way round.
    rows, _ = stage_rows(a, home, of_home("repair", "500", "2025-03-10", through="owner"),
                         covers=None)  # fmt: skip
    refusal(a, home, value("952000"), replaces=rows["id"])
    refusal(a, home, value("952000"), replaces=f"values-{rows['id'].removeprefix('rows-')}")
    answer(a, second, "leave_out", 1)
    refusal(a, home, value("952000"), replaces=second["id"])
    resp = a.browser.client.delete(f"/api/imports/{number(second)}")
    assert resp.status_code == 204
    assert {p["id"]: p["status"] for p in prepared(a)}[second["id"]] == "declined"


def test_they_count_among_the_batches_that_may_wait(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, home = ready, flat(ready)
    monkeypatch.setattr("tik.connector.rows.MAX_WAITING", 2)
    stage(a, home)
    stage_rows(a, account(a), paid())
    refusal(a, home, value("951000"))
    assert len(imports(a)) == 2


def test_those_nobody_answered_end_after_a_month(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    stage(a, home)
    with db(a.browser.client).sessions.begin() as s:
        old = datetime.now(UTC) - timedelta(days=29)
        s.execute(update(Import).values(imported_at=old, ready_at=old))
    stage(a, home, value("951000"))
    assert [p["status"] for p in prepared(a)] == ["waiting", "waiting"]
    with db(a.browser.client).sessions.begin() as s:
        old = datetime.now(UTC) - timedelta(days=31)
        s.execute(update(Import).values(imported_at=old, ready_at=old))
    stage(a, home, value("952000"))
    assert sorted(p["status"] for p in prepared(a)) == ["ended", "ended", "waiting"]


def test_a_value_entered_meanwhile_is_seen_before_saving(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    data, _ = stage(a, home, value(), value("970000", "2025-08-01"))
    token = shown(a, data)["token"]
    answer(a, data, "leave_out", 2)
    error(save(a, data, token), 409, "preview_changed")
    typed = {"date": "2025-06-01", "amount": "1", "kind": "appraisal"}
    a.browser.client.post(f"/api/properties/{home}/values", json=typed)
    error(save(a, data), 409, "import_blocked")
    assert stored(a) == [FIRST, ("2025-06-01", "appraisal", "1")]


def test_they_are_saved_with_others_at_once_and_name_their_own_property(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    data, _ = stage(a, home)
    other = flat(a)
    path = f"/api/imports/{number(data)}"
    assert a.browser.client.patch(path, json={"account_id": other}).status_code == 422
    files = [{"id": number(data), "seen": shown(a, data)["token"]}]
    resp = a.browser.client.post("/api/imports/approve", json={"files": files})
    assert resp.status_code == 201, resp.text
    assert prepared(a)[0]["status"] == "saved"
    assert ("2025-06-01", "appraisal", "950000") in stored(a)


def test_a_waiting_batch_goes_with_its_property(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    stage(a, home)
    saved, _ = stage(a, home, value("951000", "2025-07-01"))
    assert save(a, saved).status_code == 200
    assert a.browser.client.delete(f"/api/properties/{home}?rows=0").status_code == 204
    assert prepared(a) == [] and imports(a) == [] and stored(a) == []


def test_a_rebuild_leaves_batches_out_and_keeps_the_values(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    saved, _ = stage(a, home)
    assert save(a, saved).status_code == 200
    waiting, _ = stage(a, home, value("970000", "2025-08-01"), value("1", "2025-08-02"))
    answer(a, waiting, "leave_out", 2)
    before = stored(a)
    with db(a.browser.client).sessions() as s:
        assert not rebuild_active(s)
        rebuild(s, get_settings())
        s.commit()
    assert stored(a) == before
    assert [p["status"] for p in prepared(a)] == ["waiting", "saved"]
    whole = shown(a, waiting)
    assert [v["left_out"] for v in whole["values"]["values"]] == [False, True]
    assert save(a, waiting).status_code == 200
    assert stored(a) == [*before, ("2025-08-01", "appraisal", "970000")]
