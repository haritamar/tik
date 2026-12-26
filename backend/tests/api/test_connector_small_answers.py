"""An assistant proposes another name for a tag or for the portfolio, an answer about a property's
address, and mortgage notices to stop suggesting, and a person approves them (docs/plan/21,
"Proposed answers"). Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

from collections.abc import Callable
from threading import Thread
from typing import Any

import pytest
from sqlalchemy import select, update

from tik.access import lock_portfolio
from tik.api.routes import proposals as proposal_routes
from tik.db.enums import AddressCheck, Locale, Role
from tik.db.models import Account, Portfolio, PortfolioTag, Property, Proposal
from tik.marketdata.geocode import GeocodeError

from .. import test_mortgage_notices as mortgages
from ..marketdata.test_geocode import look, osm
from .connector import Assistant
from .connector_portfolio import brokerage
from .test_auth import db, error, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_connector_homes import change, homes_of
from .test_connector_reading import by_kind, made, result
from .test_connector_rows import prepared, ready  # noqa: F401
from .test_people import MANAGER
from .test_properties import add as add_home
from .test_proposals import approve, shown, statuses

pytestmark = pytest.mark.postgres  # access control, locks and raw SQL

WHY = {"reason": "They asked for it.", "source": "This chat"}
PLACE = "Example Street 1, Haifa"  # what `osm()` finds


def send(a: Assistant, **given: Any) -> list[dict[str, Any]]:
    data, text = result(a, "propose_answers", **given)
    assert all(r["says"] in text for r in data["results"])
    found: list[dict[str, Any]] = data["results"]
    return found


def waits(a: Assistant, **given: Any) -> dict[str, Any]:
    [sent] = send(a, **given)
    assert sent["status"] == "waiting", sent
    return sent


def refused(a: Assistant, **given: Any) -> str:
    [sent] = send(a, **given)
    assert (sent["status"], sent["id"]) == ("refused", None), sent
    return str(sent["says"])


def named(tag: str, new_name: str, **over: Any) -> dict[str, Any]:
    return {"tag_names": [{"tag": tag, "new_name": new_name, **WHY, **over}]}


def tag(a: Assistant, name: str) -> int:
    resp = a.browser.client.post("/api/tags", json={"name": name})
    assert resp.status_code == 201, resp.text
    return int(resp.json()["id"])


def tags(a: Assistant) -> list[str]:
    return [t["name"] for t in a.browser.client.get("/api/tags").json()]


def code(done: dict[str, Any]) -> str:
    assert done["approved"] == []
    [no] = done["not_approved"]
    return str(no["code"])


# --- a tag's name --------------------------------------------------------------------------------


def test_a_tag_gets_its_new_name_once_approved(ready: Assistant) -> None:
    a, of = ready, tag(ready, "Tech")
    sent = waits(a, **named(" tech ", " Big  tech "))
    assert sent["about"] == "tag tech" and '"Tech": "Big tech"' in sent["says"]
    assert tags(a) == ["Tech"]
    [p] = shown(a)
    assert p["tag_name"] == {"tag_id": of, "now": "Tech", "proposed": "Big tech"}
    assert p["answer"]["answer"] == "tag_name" and p["tags"] is None
    assert approve(a, p) == {"approved": [p["id"]], "not_approved": []}
    assert tags(a) == ["Big tech"] and shown(a) == []
    [listed] = prepared(a)
    assert listed["status"] == "accepted"
    assert listed["what"] == 'a new name for the tag "Tech": "Big tech"'
    waits(a, **named("Big tech", "BIG TECH"))  # only how it is written
    assert approve(a, *shown(a))["not_approved"] == [] and tags(a) == ["BIG TECH"]


def test_a_name_that_the_route_refuses_is_refused(ready: Assistant) -> None:
    a = ready
    tag(a, "Tech"), tag(a, "Goal")
    assert "no tag with this name" in refused(a, **named("Other", "New"))
    assert "already has a tag with this name" in refused(a, **named("Tech", "goal"))
    assert "1 to 50" in refused(a, **named("Tech", " "))
    assert "1 to 50" in refused(a, **named("Tech", "x" * 51))
    assert "has this name already" in refused(a, **named("Tech", "Tech"))
    assert "Say why" in refused(a, **named("Tech", "New", source=" "))
    assert statuses(a) == [] and tags(a) == ["Goal", "Tech"]


def test_a_tag_that_changed_meanwhile_is_asked_again(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    of = tag(a, "Tech")
    waits(a, **named("Tech", "Big tech"))
    [before] = shown(a)
    client.patch(f"/api/tags/{of}", json={"name": "Chips"})
    assert code(approve(a, before)) == "proposal_changed" and tags(a) == ["Chips"]
    [now] = shown(a)
    assert now["tag_name"]["now"] == "Chips"
    other = tag(a, "Big tech")
    assert code(approve(a, now)) == "tag_exists" and tags(a) == ["Big tech", "Chips"]
    client.delete(f"/api/tags/{other}")
    client.patch(f"/api/tags/{of}", json={"name": "Big tech"})  # the person did it themselves
    assert shown(a) == [] and prepared(a)[0]["status"] == "ended"


def test_a_name_for_a_deleted_tag_never_goes_to_another(ready: Assistant) -> None:
    a = ready
    of = tag(a, "Tech")
    waits(a, **named("Tech", "Big tech"))
    [p] = shown(a)
    a.browser.client.delete(f"/api/tags/{of}")
    again = tag(a, "Tech")
    with db(a.browser.client).sessions.begin() as s:  # a later tag can get its id
        s.execute(update(PortfolioTag).where(PortfolioTag.id == again).values(id=of))
    assert shown(a) == []
    assert code(approve(a, p)) == "proposal_gone" and tags(a) == ["Tech"]


def test_tags_are_added_before_one_is_renamed(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    security = made(a).securities["one"]
    tag(a, "Tech")
    sent = send(a, **named("Tech", "Big tech"), tags=[{
        "security_id": security, "tags": ["Tech"], **WHY}])  # fmt: skip
    assert [r["status"] for r in sent] == ["waiting", "waiting"]
    assert approve(a, *shown(a))["not_approved"] == []
    [only] = client.get("/api/tags").json()
    assert (only["name"], only["security_ids"]) == ("Big tech", [security])


def test_tags_by_the_new_name_are_added_after_the_rename(ready: Assistant) -> None:
    """Before it they would make a second tag of that name, and the rename be refused."""
    a, client = ready, ready.browser.client
    security = made(a).securities["one"]
    tag(a, "Tech")
    send(a, **named("Tech", "Big tech"), tags=[{
        "security_id": security, "tags": ["big tech"], **WHY}])  # fmt: skip
    assert approve(a, *shown(a))["not_approved"] == []
    [only] = client.get("/api/tags").json()
    assert (only["name"], only["security_ids"]) == ("Big tech", [security])


def test_tags_that_the_rename_already_gave_are_approved(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    security = made(a).securities["one"]
    of = tag(a, "Tech")
    assert client.put(f"/api/securities/{security}/tags", json={"tag_ids": [of]}).is_success
    send(a, **named("Tech", "Big tech"), tags=[{
        "security_id": security, "tags": ["Big tech"], **WHY}])  # fmt: skip
    done = approve(a, *shown(a))
    assert len(done["approved"]) == 2 and done["not_approved"] == []
    assert statuses(a) == ["approved", "approved"]
    [only] = client.get("/api/tags").json()
    assert (only["name"], only["security_ids"]) == ("Big tech", [security])


def test_tags_the_security_got_meanwhile_are_still_gone(ready: Assistant) -> None:
    """A rename beside them doesn't make them approved: they had ended before it."""
    a, client = ready, ready.browser.client
    security = made(a).securities["one"]
    tag(a, "Tech")
    send(a, **named("Tech", "Big tech"), tags=[{
        "security_id": security, "tags": ["Goal"], **WHY}])  # fmt: skip
    both = shown(a)
    ids = [tag(a, "Goal")]
    assert client.put(f"/api/securities/{security}/tags", json={"tag_ids": ids}).is_success
    done = approve(a, *both)
    assert len(done["approved"]) == 1
    assert [n["code"] for n in done["not_approved"]] == ["proposal_gone"]


@pytest.mark.parametrize("has_it", [False, True])
def test_a_tag_by_its_old_and_new_name_is_one(ready: Assistant, has_it: bool) -> None:
    a, client = ready, ready.browser.client
    security = made(a).securities["one"]
    of = tag(a, "Tech")
    if has_it:
        client.put(f"/api/securities/{security}/tags", json={"tag_ids": [of]})
    send(a, **named("Tech", "Big tech"), tags=[{
        "security_id": security, "tags": ["tech", "Big tech", "Goal"], **WHY}])  # fmt: skip
    assert approve(a, *shown(a))["not_approved"] == []
    found = {t["name"]: t["security_ids"] for t in client.get("/api/tags").json()}
    assert found == {"Big tech": [security], "Goal": [security]}


def test_a_refused_rename_leaves_the_old_name_to_its_tag(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    security = made(a).securities["one"]
    tag(a, "Tech")
    send(a, **named("Tech", "Big tech"), tags=[{
        "security_id": security, "tags": ["Tech", "Big tech"], **WHY}])  # fmt: skip
    tag(a, "Big tech")  # the person made one meanwhile
    done = approve(a, *shown(a))
    assert len(done["approved"]) == 1
    assert [n["code"] for n in done["not_approved"]] == ["tag_exists"]
    found = {t["name"]: t["security_ids"] for t in client.get("/api/tags").json()}
    assert found == {"Big tech": [security], "Tech": [security]}


def test_an_old_name_that_another_tag_takes_is_that_tags(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    security = made(a).securities["one"]
    tag(a, "Tech")
    tag(a, "Goal")
    waits(a, **named("Tech", "Chips"))
    waits(a, **named("Goal", "Later"))
    # A name that is still taken is refused when it is sent, so what waits is changed instead.
    with db(client).sessions.begin() as s:
        p = s.scalars(select(Proposal).order_by(Proposal.id.desc())).first()
        assert p is not None
        p.answer = p.answer | {"tag_name": "Tech"}
    waits(a, tags=[{"security_id": security, "tags": ["Tech"], **WHY}])
    assert approve(a, *shown(a))["not_approved"] == []
    found = {t["name"]: t["security_ids"] for t in client.get("/api/tags").json()}
    assert found == {"Chips": [], "Tech": [security]}


@pytest.mark.postgres_only
@pytest.mark.parametrize("route", ["rename", "delete", "notices"])
def test_the_persons_own_change_waits_for_an_approval_in_flight(
    ready: Assistant, route: str
) -> None:
    """These routes take the lock that an approval holds until it commits."""
    a, client = ready, ready.browser.client
    of = tag(a, "Tech")
    calls: dict[str, Callable[[], Any]] = {
        "rename": lambda: client.patch(f"/api/tags/{of}", json={"name": "Chips"}),
        "delete": lambda: client.delete(f"/api/tags/{of}"),
        "notices": lambda: client.post(f"/api/properties/{home}/notices/dismiss"),
    }
    home = mortgaged(a, 5, 8) if route == "notices" else 0
    own: list[Any] = []
    thread = Thread(target=lambda: own.append(calls[route]()))
    with db(client).sessions.begin() as s:
        lock_portfolio(s, s.scalars(select(Portfolio)).one())
        thread.start()
        thread.join(1)
        assert thread.is_alive()
    thread.join(30)
    assert own[0].status_code in (200, 204), own[0].text


# --- the portfolio -------------------------------------------------------------------------------


def the_portfolio(a: Assistant) -> tuple[str, str]:
    mine = [p for p in a.browser.client.get("/api/portfolios").json() if not p["is_demo"]]
    first = min(mine, key=lambda p: p["id"])
    return first["name"], first["locale"]


def test_the_portfolio_gets_its_new_name_and_language(ready: Assistant) -> None:
    a = ready
    name, language = the_portfolio(a)
    assert language == "he"
    sent = waits(a, portfolio={"name": " Our  savings ", "language": "en", **WHY})
    assert sent["about"] == "the portfolio" and "English" in sent["says"]
    assert the_portfolio(a) == (name, "he")
    [p] = shown(a)
    assert p["portfolio"] == {"name": name, "changes": [
        {"field": "name", "now": name, "proposed": "Our savings"},
        {"field": "language", "now": "he", "proposed": "en"},
    ]}  # fmt: skip
    assert approve(a, p)["approved"] == [p["id"]]
    assert the_portfolio(a) == ("Our savings", "en")
    [listed] = prepared(a)
    assert (listed["status"], listed["what"]) == (
        "accepted", 'for the portfolio, its name, "Our savings", and its language, English'
    )  # fmt: skip
    waits(a, portfolio={"language": "he", **WHY})
    assert approve(a, *shown(a))["not_approved"] == []
    assert the_portfolio(a) == ("Our savings", "he")
    assert prepared(a)[0]["what"] == "for the portfolio, its language, Hebrew"


def test_what_isnt_a_change_of_the_portfolio_is_refused(ready: Assistant) -> None:
    a = ready
    name, _ = the_portfolio(a)
    assert "new name, its language" in refused(a, portfolio=WHY)
    assert "name is empty" in refused(a, portfolio={"name": " \n", **WHY})
    assert "these already" in refused(a, portfolio={"name": name, "language": "he", **WHY})
    for wrong in ({"language": "fr"}, {"name": "x" * 201}):
        body = a.call("propose_answers", portfolio={**wrong, **WHY}).json()
        assert "error" in body or body["result"]["isError"] is True
    assert statuses(a) == []


def test_a_name_of_another_portfolio_is_told_only_to_the_person(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    assert client.post("/api/portfolios", json={"name": "Hidden"}).status_code == 201
    free, taken = (
        waits(a, portfolio={"name": n, **WHY})["says"].replace(n, "") for n in ("Free", "Hidden")
    )
    assert free == taken  # the connection is to one portfolio, and hears nothing of the others
    before = the_portfolio(a)
    first = min(p["id"] for p in client.get("/api/portfolios").json() if not p["is_demo"])
    client.headers["X-Tik-Portfolio"] = str(first)
    assert code(approve(a, *shown(a))) == "portfolio_exists"
    assert the_portfolio(a) == before and prepared(a)[0]["status"] == "waiting"


def test_a_portfolio_renamed_meanwhile_is_asked_again(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    waits(a, portfolio={"name": "Savings", **WHY})
    [p] = shown(a)
    url = f"/api/portfolios/{pid(a.browser)}"
    assert client.patch(url, json={"name": "Ours"}).status_code == 200
    assert code(approve(a, p)) == "proposal_changed" and the_portfolio(a)[0] == "Ours"
    assert shown(a)[0]["portfolio"]["changes"][0]["now"] == "Ours"
    client.patch(url, json={"name": "Savings"})
    assert shown(a) == []


def test_two_portfolios_dont_get_one_name_at_once(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, client = ready, ready.browser.client
    waits(a, portfolio={"name": "Savings", **WHY})
    real, own, threads = proposal_routes._record, [], []

    def in_flight(*args: Any) -> None:
        real(*args)
        thread = Thread(
            target=lambda: own.append(client.post("/api/portfolios", json={"name": "Savings"}))
        )
        thread.start()
        thread.join(1)
        threads.append(thread)
        assert thread.is_alive()  # it waits for the approval to commit

    monkeypatch.setattr(proposal_routes, "_record", in_flight)
    assert approve(a, *shown(a))["not_approved"] == []
    threads[0].join(30)
    error(own[0], 409, "portfolio_exists")


# --- a property's address ------------------------------------------------------------------------


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Addresses are looked up, each when the test takes the worker's step (`look`)."""
    monkeypatch.setenv("TIK_ADDRESS_LOOKUP", "1")
    monkeypatch.setattr("tik.api.import_queue.check_next", lambda *_: False)
    monkeypatch.setattr("tik.ingest.queue.has_waiting", lambda *_: False)


def flat(a: Assistant, found: str | Exception, street: str = "Exampel 1") -> int:
    client = a.browser.client
    home = int(add_home(client, name="Flat", city="Haifa", street=street)["account_id"])
    assert look(db(client), found)
    return home


def asked(a: Assistant) -> dict[str, Any]:
    [q] = by_kind(a)["property_address"]
    return q


def answered(a: Assistant, answer: str, **over: Any) -> dict[str, Any]:
    return {"answers": [{"question_id": asked(a)["id"], "answer": answer, **WHY, **over}]}


def where(a: Assistant) -> dict[str, Any]:
    [home] = homes_of(a)
    found: dict[str, Any] = home["location"]
    return found


@pytest.mark.parametrize(("answer", "check"), [("yes", "confirmed"), ("no", "not_found")])
def test_whether_the_address_found_is_the_propertys(
    lookups: None, ready: Assistant, answer: str, check: str
) -> None:
    a, home = ready, flat(ready, osm())
    q = asked(a)
    assert q["id"] == f"address:{home}" and q["accounts"] == [{"id": home, "name": "Flat"}]
    assert "Exampel 1, Haifa" in q["question"] and PLACE in q["question"]
    assert [o["answer"] for o in q["answers"]] == ["yes", "no"]
    # Only the property's card asks it: it isn't among what Data counts.
    counts = a.browser.client.get("/api/health/open-counts").json()
    assert counts["questions"] == counts["held_files"] == 0

    waits(a, **answered(a, answer))
    assert where(a)["check"] == "suggested"
    [p] = shown(a)
    assert p["answer"]["answer"] == answer and p["address"] == {
        "account_id": home, "name": "Flat", "address": "Exampel 1, Haifa", "matched": PLACE,
    }  # fmt: skip
    assert approve(a, p) == {"approved": [p["id"]], "not_approved": []}
    now = where(a)
    assert now["check"] == check and "property_address" not in by_kind(a)
    assert (now["matched"], now["latitude"] is not None) == (
        (PLACE, True) if answer == "yes" else (None, False))  # fmt: skip
    assert prepared(a)[0]["what"] == f"an answer to question [address:{home}]: {answer}"


def test_an_address_is_looked_up_again_after_a_failure(lookups: None, ready: Assistant) -> None:
    a, home = ready, flat(ready, GeocodeError("no answer"))
    assert where(a)["check"] == "failed"
    q = asked(a)
    assert "didn't work" in q["why"] and [o["answer"] for o in q["answers"]] == ["look_up"]
    waits(a, **answered(a, "look_up"))
    [p] = shown(a)
    assert p["address"]["matched"] is None
    assert approve(a, p)["approved"] == [p["id"]]
    assert where(a)["check"] == "waiting" and "property_address" not in by_kind(a)
    assert look(db(a.browser.client), osm()) and asked(a)["id"] == f"address:{home}"


def test_an_address_that_was_never_looked_up_can_be(lookups: None, ready: Assistant) -> None:
    a = ready
    flat(a, osm())
    with db(a.browser.client).sessions.begin() as s:
        s.execute(update(Property).values(address_check=None, matched_address=None))
    assert "hasn't been looked up" in asked(a)["why"]
    waits(a, **answered(a, "look_up"))
    assert approve(a, *shown(a))["not_approved"] == [] and where(a)["check"] == "waiting"


def test_nothing_is_asked_of_an_address_that_cant_be_looked_up(
    lookups: None, ready: Assistant
) -> None:
    """What the routes refuse: one without a street, one that waits or is settled, and any while
    lookups are off."""
    a, client = ready, ready.browser.client
    home = flat(a, GeocodeError("no answer"))
    question = answered(a, "look_up")
    assert "takes: look_up" in refused(a, **answered(a, "yes"))
    for values in (
        {"street": None}, {"city": None}, {"address_check": AddressCheck.WAITING},
        {"address_check": AddressCheck.NOT_FOUND}, {"address_check": AddressCheck.CONFIRMED},
    ):  # fmt: skip
        with db(client).sessions.begin() as s:
            kept = s.get_one(Property, home)
            was = {f: getattr(kept, f) for f in values}
            s.execute(update(Property).values(**values))
        assert "doesn't ask this now" in refused(a, **question)
        with db(client).sessions.begin() as s:
            s.execute(update(Property).values(**was))
    assert asked(a)


def test_with_lookups_off_only_what_was_found_is_asked(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    add_home(client, name="Flat", city="Haifa", street="Exampel 1")
    with db(client).sessions.begin() as s:
        s.execute(update(Property).values(address_check=AddressCheck.FAILED))
    assert "property_address" not in by_kind(a)
    with db(client).sessions.begin() as s:
        s.execute(update(Property).values(
            address_check=AddressCheck.SUGGESTED, matched_address=PLACE))  # fmt: skip
    waits(a, **answered(a, "yes"))
    assert approve(a, *shown(a))["not_approved"] == [] and where(a)["check"] == "confirmed"


def test_an_address_that_changed_meanwhile_isnt_answered(lookups: None, ready: Assistant) -> None:
    a, client, home = ready, ready.browser.client, flat(ready, osm())
    waits(a, **answered(a, "yes"))
    [p] = shown(a)
    assert client.patch(f"/api/properties/{home}", json={"street": "Other 9"}).status_code == 200
    assert code(approve(a, p)) == "proposal_gone" and where(a)["check"] == "waiting"
    assert look(db(client), osm())  # another question: the same place, for another address
    assert shown(a) == [] and "Other 9" in asked(a)["question"]


def test_an_edit_that_comes_in_while_it_is_approved_wins(
    lookups: None, ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = ready
    flat(a, osm())
    waits(a, **answered(a, "yes"))
    [p] = shown(a)
    real = proposal_routes._answer_address

    def edited(session: Any, *args: Any) -> None:
        session.execute(update(Property).values(address_check=AddressCheck.WAITING))
        real(session, *args)

    monkeypatch.setattr(proposal_routes, "_answer_address", edited)
    assert code(approve(a, p)) == "address_changed" and where(a)["check"] == "suggested"


def test_the_persons_own_answer_ends_it_for_good(lookups: None, ready: Assistant) -> None:
    a, client, home = ready, ready.browser.client, flat(ready, osm())
    url = f"/api/properties/{home}/address"
    waits(a, **answered(a, "yes"))
    client.post(url)  # nothing to look up, so nothing was answered
    assert statuses(a) == ["waiting"]
    assert client.put(url, json={"matched": PLACE, "correct": False}).status_code == 200
    assert statuses(a) == ["ended"]
    with db(client).sessions.begin() as s:
        s.execute(update(Property).values(address_check=AddressCheck.FAILED))
    waits(a, **answered(a, "look_up"))
    assert client.post(url).status_code == 202
    assert look(db(client), GeocodeError("no answer"))
    assert statuses(a) == ["ended", "ended"] and shown(a) == []


def test_an_address_is_answered_before_its_correction_is_applied(
    lookups: None, ready: Assistant
) -> None:
    a, home = ready, flat(ready, osm())
    change(a, home, street="Example Street 1")
    waits(a, **answered(a, "no"))
    assert approve(a, *shown(a))["not_approved"] == []
    [now] = homes_of(a)
    assert (now["street"], now["location"]["check"]) == ("Example Street 1", "waiting")


# --- missing mortgage notices --------------------------------------------------------------------


def mortgaged(a: Assistant, *missing: int) -> int:
    client = a.browser.client
    home = int(add_home(client, name="Flat", first_value=mortgages.BOUGHT)["account_id"])
    files = {f"n{m}": mortgages.notice(m) for m in range(1, 13) if m not in missing}
    mortgages.imported(client, home, s=mortgages.statement(owed="0"), **files)
    return home


def stop(home: int, **over: Any) -> dict[str, Any]:
    return {"stop_suggesting_notices": [{"account_id": home, **WHY, **over}]}


def missing_on_data(a: Assistant) -> list[str]:
    [home] = homes_of(a)
    found: list[str] = home["mortgage"]["missing_notices"]
    return found


def test_missing_notices_are_no_longer_suggested_once_approved(ready: Assistant) -> None:
    a = ready
    home = mortgaged(a, 5, 8)
    [first, _] = [m for m in result(a, "list_missing")[0]["missing"]
                  if m["kind"] == "mortgage_notices"]  # fmt: skip
    assert "propose_answers" in first["helps"]
    sent = waits(a, **stop(home))
    assert sent["about"] == f"property {home}" and "from 05/2023 to 08/2023" in sent["says"]
    months = ["2023-05-01", "2023-08-01"]
    assert missing_on_data(a) == months
    [p] = shown(a)
    assert p["notices"] == {"account_id": home, "name": "Flat", "months": months}
    assert approve(a, p)["approved"] == [p["id"]]
    assert missing_on_data(a) == [] and shown(a) == []
    kinds = {m["kind"] for m in result(a, "list_missing")[0]["missing"]}
    assert "mortgage_notices" not in kinds
    assert prepared(a)[0]["what"] == (
        f"to stop suggesting the missing mortgage notices of property {home}, up to 08/2023"
    )
    assert "no mortgage notice" in refused(a, **stop(home))


def test_months_that_changed_meanwhile_are_asked_again(ready: Assistant) -> None:
    a = ready
    home = mortgaged(a, 5, 6, 8)
    waits(a, **stop(home))
    [p] = shown(a)
    mortgages.imported(a.browser.client, home, late=mortgages.notice(5))
    assert code(approve(a, p)) == "proposal_changed"
    [now] = shown(a)
    assert now["notices"]["months"] == ["2023-06-01", "2023-08-01"]
    mortgages.imported(
        a.browser.client, home, last=mortgages.notice(8)
    )  # June is what the year leaves
    assert shown(a) == [] and code(approve(a, now)) == "proposal_gone"


def test_a_month_that_is_missing_since_stays_suggested(ready: Assistant) -> None:
    a = ready
    home = mortgaged(a, 5, 8)
    waits(a, **stop(home))
    with db(a.browser.client).sessions.begin() as s:  # as if it was sent before August was due
        sent = s.scalars(select(Proposal)).one()
        sent.answer = sent.answer | {"through": "2023-05-01"}
    [p] = shown(a)
    assert p["notices"]["months"] == ["2023-05-01"]
    assert approve(a, p)["not_approved"] == [] and missing_on_data(a) == ["2023-08-01"]


def test_notices_of_what_has_none_are_refused(ready: Assistant) -> None:
    a = ready
    with db(a.browser.client).sessions.begin() as s:
        broker = brokerage(s, s.scalars(select(Portfolio)).one(), "Broker").id
    home = int(add_home(a.browser.client, name="Flat")["account_id"])
    assert "no property" in refused(a, **stop(broker)) and "no property" in refused(a, **stop(999))
    assert "no mortgage notice" in refused(a, **stop(home))


def test_what_waits_for_a_deleted_property_ends(lookups: None, ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    home = mortgaged(a, 5, 8)
    where_ = {"street": "Exampel 1", "city": "Haifa"}
    assert client.patch(f"/api/properties/{home}", json=where_).status_code == 200
    assert look(db(client), osm())
    send(a, **stop(home), **answered(a, "yes"))
    assert statuses(a) == ["waiting", "waiting"]
    rows = homes_of(a)[0]["rows"]
    assert client.delete(f"/api/properties/{home}?rows={rows}").status_code == 204
    assert statuses(a) == ["ended", "ended"]


# --- who may -------------------------------------------------------------------------------------


def test_another_portfolios_tag_and_property_are_as_if_missing(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    home = mortgaged(a, 5, 8)
    of = tag(a, "Tech")
    send(a, **named("Tech", "New"), **stop(home), portfolio={"name": "New", **WHY})
    first = pid(a.browser)
    other = int(client.post("/api/portfolios", json={"name": "Other"}).json()["id"])
    second = Assistant(a.browser)
    second.connect(other, "prepare")
    assert "no tag with this name" in refused(second, **named("Tech", "New"))
    assert "no property" in refused(second, **stop(home))
    assert result(second, "list_open_questions")[0]["questions"] == []
    assert shown(second, other) == [] and len(shown(a, first)) == 3
    # Its own portfolio's name changes, and no other's.
    waits(second, portfolio={"language": "en", **WHY})
    [p] = shown(second, other)
    body = {"proposals": [{"id": p["id"], "seen": p["seen"]}]}
    assert client.post("/api/proposals/approve", json=body, headers={
        "X-Tik-Portfolio": str(first)}).json()["approved"] == []  # fmt: skip
    done = client.post("/api/proposals/approve", json=body, headers={"X-Tik-Portfolio": str(other)})
    assert done.json()["approved"] == [p["id"]]
    with db(client).sessions() as s:
        assert s.get_one(Portfolio, first).locale is Locale.HE
        assert s.get_one(Portfolio, other).locale is Locale.EN
        assert s.get_one(PortfolioTag, of).name == "Tech"
        assert s.get_one(Account, home).display_name == "Flat"


def test_a_viewers_assistant_sends_none_of_them(ready: Assistant) -> None:
    a, b = ready, ready.browser
    tag(a, "Tech")
    share(b, OTHER, Role.VIEW)
    waits(a, **named("Tech", "New"))
    [p] = shown(a)
    b.enter(OTHER)
    viewer = Assistant(b)
    viewer.connect(pid(b))
    for given in (named("Tech", "Other"), stop(1), {"portfolio": {"name": "Other", **WHY}}):
        assert "result" not in (body := viewer.call("propose_answers", **given).json()) or body[
            "result"]["isError"] is True  # fmt: skip
    sent = {"proposals": [{"id": p["id"], "seen": p["seen"]}]}
    error(b.client.post("/api/proposals/approve", json=sent), 403, "forbidden")
    b.enter(MANAGER)
    assert statuses(a) == ["waiting"] and tags(a) == ["Tech"]


def test_nothing_sent_is_refused(ready: Assistant) -> None:
    body = ready.call("propose_answers").json()["result"]
    assert body["isError"] is True and "at least one" in body["content"][0]["text"]
