"""Looking a property's address up (#34): invented addresses and answers, no network."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from tik.api.deps import settings
from tik.api.main import create_app
from tik.config import Settings, get_settings
from tik.db.enums import AddressCheck
from tik.db.models import Property
from tik.db.session import Database
from tik.ingest.queue import has_work
from tik.marketdata.geocode import WAIT_SECONDS, GeocodeError, ask, check_next, parse, url_of

from ..api.test_properties import add
from ..api.test_routes import database, error


def osm(road: str | None = "Example Street", town: str = "Haifa", **more: str) -> str:
    address = {"city": town, "house_number": "1"} | more | ({"road": road} if road else {})
    return json.dumps([{"lat": "32.5", "lon": "35.25", "address": address}])


def census(*matched: str) -> str:
    found = [{"matchedAddress": m, "coordinates": {"x": -76.5, "y": 38.75}} for m in matched]
    return json.dumps({"result": {"addressMatches": found}})


def test_what_is_asked() -> None:
    found = urlsplit(url_of("IL", "הדוגמה 1", "חיפה"))
    asked = parse_qs(found.query)
    assert found.netloc == "nominatim.openstreetmap.org"
    assert (asked["street"], asked["city"]) == (["הדוגמה 1"], ["חיפה"])
    assert asked["countrycodes"] == ["il"] and asked["accept-language"] == ["he"]
    assert "accept-language=en" in url_of("IL", "Example 1", "Haifa")
    found = urlsplit(url_of("US", "1 Example St", "Abilene, TX"))
    assert found.netloc == "geocoding.geo.census.gov"
    assert parse_qs(found.query)["address"] == ["1 Example St, Abilene, TX"]


def test_what_an_answer_says() -> None:
    place = parse("IL", osm())
    assert place is not None
    assert (place.address, place.latitude, place.longitude) == (
        "Example Street 1, Haifa", 32.5, 35.25)  # fmt: skip
    place = parse("US", census("1 EXAMPLE ST, ABILENE, TX, 79601", "another"))
    assert place is not None
    assert (place.address, place.latitude, place.longitude) == (
        "1 EXAMPLE ST, ABILENE, TX, 79601", 38.75, -76.5)  # fmt: skip
    assert parse("IL", "[]") is None and parse("US", census()) is None
    assert parse("IL", osm(road=None)) is None  # the town alone


@pytest.mark.parametrize(
    "country, text",
    [
        ("IL", "<html>"), ("IL", '{"error": "Example Street"}'), ("IL", "[{}]"), ("US", "[]"),
        ("IL", osm().replace("32.5", "132.5")), ("IL", osm().replace("32.5", "nan")),
        ("IL", osm(road="x" * 700)),
    ],
)  # fmt: skip
def test_an_unexpected_answer_is_refused_without_quoting_it(country: str, text: str) -> None:
    with pytest.raises(GeocodeError) as e:
        parse(country, text)
    assert "Example" not in str(e.value)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """No worker runs by itself: each test takes the worker's step."""
    app = create_app()
    app.dependency_overrides[settings] = on
    monkeypatch.setattr("tik.api.routes.properties.kick_if_work", lambda *_: None)
    with TestClient(app) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def on() -> Settings:
    return dataclasses.replace(get_settings(), address_lookup=True)


def look(db: Database, answer: str | Exception, waited: list[float] | None = None) -> bool:
    def get(_url: str) -> str:
        if isinstance(answer, Exception):
            raise answer
        return answer

    return check_next(db, on(), get, (waited if waited is not None else []).append)


def home(client: TestClient) -> Any:
    return client.get("/api/properties").json()[0]


@pytest.mark.postgres
def test_a_suggested_address_is_confirmed(client: TestClient) -> None:
    db = database(client)
    made = add(client, street="Exampel 1", city="Haifa")
    assert made["location"] == {
        "check": "waiting", "matched": None, "latitude": None, "longitude": None,
        "street_unlisted": False, "similar_streets": []}  # fmt: skip
    with db.sessions() as session:
        assert has_work(session)
    waited: list[float] = []
    assert look(db, osm(), waited) and waited == [WAIT_SECONDS]
    with db.sessions() as session:
        assert not has_work(session)
    assert not look(db, osm())

    found = home(client)["location"]
    assert (found["check"], found["matched"]) == ("suggested", "Example Street 1, Haifa")
    assert found["latitude"] is None  # no point before the user says that it is the one
    url = f"/api/properties/{made['account_id']}/address"
    other = {"matched": "Elsewhere 1, Haifa", "correct": True}
    error(client.put(url, json=other), 409, "address_changed")
    yes = {"matched": found["matched"], "correct": True}
    done = client.put(url, json=yes).json()
    assert (done["location"]["latitude"], done["location"]["longitude"]) == (32.5, 35.25)
    assert (done["street"], done["city"]) == ("Exampel 1", "Haifa")  # as typed
    error(client.put(url, json=yes), 409, "address_changed")
    # What was found isn't asked for again, until the address changes.
    assert client.post(url).json()["location"]["check"] == "confirmed"
    patched = client.patch(url.removesuffix("/address"), json={"street": "Exampel 1"}).json()
    assert patched["location"]["check"] == "confirmed"
    moved = client.patch(url.removesuffix("/address"), json={"street": "Example 2"}).json()
    assert moved["location"] == made["location"]
    gone = client.patch(url.removesuffix("/address"), json={"street": None}).json()
    assert gone["location"]["check"] is None
    error(client.post(url), 422, "address_incomplete")


def test_the_same_address_needs_no_question(client: TestClient) -> None:
    add(client, street="example street 1", city="Haifa")
    look(database(client), osm())
    assert home(client)["location"]["check"] == "confirmed"


def test_another_place_is_not_the_property(client: TestClient) -> None:
    made = add(client, street="Example 1", city="Haifa")
    look(database(client), osm(town="Acre"))
    said = {"matched": "Example Street 1, Acre", "correct": False}
    url = f"/api/properties/{made['account_id']}/address"
    assert client.put(url, json=said).json()["location"] == {
        "check": "not_found", "matched": None, "latitude": None, "longitude": None,
        "street_unlisted": False, "similar_streets": []}  # fmt: skip
    assert client.post(url).json()["location"]["check"] == "not_found"  # not asked for again


def test_an_unlisted_street_is_said_until_the_address_is_found(client: TestClient) -> None:
    def said() -> tuple[bool, list[str]]:
        at = home(client)["location"]
        return at["street_unlisted"], at["similar_streets"]

    made = add(client, street="דיזנגוב 1", city="Tel Aviv")  # a public name, misspelled
    url = f"/api/properties/{made['account_id']}"
    assert said() == (False, [])  # the lookup is on its way
    look(database(client), osm("דיזנגוף", "תל אביב"))
    assert said() == (False, [])  # it asks about its own match
    no = {"matched": home(client)["location"]["matched"], "correct": False}
    assert client.put(f"{url}/address", json=no).status_code == 200
    unlisted, similar = said()
    assert unlisted and similar[0] == "דיזנגוף 1"
    # The one chosen is saved and looked up like any other change.
    assert client.patch(url, json={"street": similar[0]}).json()["location"]["check"] == "waiting"
    look(database(client), "[]")
    assert home(client)["location"]["check"] == "not_found" and said() == (False, [])


def test_an_american_street_is_not_checked_against_the_list(client: TestClient) -> None:
    made = add(client, country="US", street="דיזנגוב 1", city="תל אביב")
    look(database(client), census())
    assert made["country"] == "US" and not home(client)["location"]["street_unlisted"]


def test_a_failure_leaves_the_address_as_typed(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    db = database(client)
    made = add(client, street="Example 1", city="Haifa")
    look(db, OSError("Example 1"))
    found = home(client)
    assert (found["street"], found["location"]["check"]) == ("Example 1", "failed")
    assert "Example 1" not in caplog.text
    with db.sessions() as session:
        assert not has_work(session)  # nothing tries it again by itself
    url = f"/api/properties/{made['account_id']}/address"
    assert client.post(url).json()["location"]["check"] == "waiting"
    look(db, "[]")
    assert home(client)["location"]["check"] == "not_found"


def test_an_answer_for_an_address_that_changed_is_dropped(client: TestClient) -> None:
    db = database(client)
    url = f"/api/properties/{add(client, street='Example 1', city='Haifa')['account_id']}"

    def get(_url: str) -> str:
        client.patch(url, json={"street": "Example 2"})
        return osm()

    assert check_next(db, on(), get, lambda _: None)
    assert home(client)["location"]["check"] == "waiting"


def test_an_edit_that_read_the_address_before_its_answer_came(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker stores its answer between the edit's read and its save: it isn't kept."""
    db = database(client)
    url = f"/api/properties/{add(client, street='Example Street 1', city='Haifa')['account_id']}"

    def late(details: Property) -> bool:
        with db.sessions() as session:  # what the worker's step writes
            session.execute(
                update(Property).values(
                    address_check=AddressCheck.CONFIRMED, latitude=32.5, longitude=35.25,
                    matched_address="Example Street 1, Haifa",
                )
            )  # fmt: skip
            session.commit()
        return ask(details)

    monkeypatch.setattr("tik.api.routes.properties.ask", late)
    assert client.patch(url, json={"street": "Other Road 99"}).status_code == 200
    with db.sessions() as session:
        found = session.scalars(select(Property)).one()
        assert (found.street, found.address_check) == ("Other Road 99", AddressCheck.WAITING)
        assert found.matched_address is found.latitude is found.longitude is None


def test_an_answer_about_an_address_edited_since_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edit comes in after the answer's request read the property."""
    from tik.api.routes import properties as routes

    db = database(client)
    made = add(client, street="Exampel 1", city="Haifa")
    look(db, osm())
    read = routes._details

    def then_edited(session: Session, portfolio_id: int, account_id: int) -> Property:
        details = read(session, portfolio_id, account_id)
        assert details.street == "Exampel 1"
        session.commit()
        with db.sessions() as other:
            edited = other.scalars(select(Property)).one()
            edited.street = "Other Road 99"
            ask(edited)
            other.commit()
        return details

    monkeypatch.setattr(routes, "_details", then_edited)
    yes = {"matched": "Example Street 1, Haifa", "correct": True}
    error(client.put(f"/api/properties/{made['account_id']}/address", json=yes), 409,
          "address_changed")  # fmt: skip
    found = home(client)
    assert (found["street"], found["location"]["check"]) == ("Other Road 99", "waiting")


def test_turned_off_nothing_is_sent(client: TestClient) -> None:
    client.app.dependency_overrides.clear()  # type: ignore[attr-defined]
    db = database(client)
    add(client, street="Example 1", city="Haifa")

    def get(_url: str) -> str:
        raise AssertionError("asked")

    assert check_next(db, get_settings(), get, lambda _: None)
    assert home(client)["location"]["check"] is None
    url = f"/api/properties/{home(client)['account_id']}/address"
    error(client.post(url), 409, "address_lookup_off")


def test_a_property_without_a_street_is_not_looked_up(client: TestClient) -> None:
    assert add(client, city="Haifa")["location"]["check"] is None
    assert not look(database(client), osm())


def test_the_queue_worker_looks_it_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tik.marketdata.geocode._fetch", lambda _url: osm())
    monkeypatch.setattr("tik.marketdata.geocode.WAIT_SECONDS", 0)
    monkeypatch.setenv("TIK_ADDRESS_LOOKUP", "1")
    from tik.api.import_queue import running_threads

    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        made = add(c, street="Example 1", city="Haifa")
        for thread in running_threads():
            thread.join(20)
        with database(c).sessions() as session:
            found = session.get_one(Property, made["account_id"])
            assert found.address_check is AddressCheck.SUGGESTED
