"""Where a property is: one lookup of its address after it is saved (docs/plan/08-market-data.md,
"Looking an address up"; #34). Israel: OpenStreetMap's Nominatim. The United States: the Census
Bureau's geocoder.

Only the import queue's worker asks (`tik.api.import_queue`), and only one runs at a time, so the
wait after each request keeps all of tik under Nominatim's limit of one a second
(https://operations.osmfoundation.org/policies/nominatim/). An answer is stored on the property and
the same address isn't asked for again. What is sent is the street and city: never whose property
it is, its name or its value.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlencode

from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from tik.config import Settings
from tik.db.enums import AddressCheck
from tik.db.models import Property
from tik.db.session import Database
from tik.text import normalize_text

log = logging.getLogger(__name__)

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
CENSUS_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
WAIT_SECONDS = 1.1  # after every request, while the worker's job still keeps others from starting
TIMEOUT_SECONDS = 10  # the worker also reads files: a slow answer must not hold them up long
MAX_ADDRESS = 600  # the column's length
TOWN_FIELDS = ("city", "town", "village", "hamlet", "municipality")
ROAD_FIELDS = ("road", "pedestrian", "footway", "residential")


class GeocodeError(ValueError):
    """An answer that isn't what tik reads. Never quotes the answer: it holds an address."""


@dataclass(frozen=True)
class Place:
    address: str
    latitude: float
    longitude: float


def url_of(country: str, street: str, city: str) -> str:
    if country == "US":
        asked = {"address": f"{street}, {city}", "benchmark": "Public_AR_Current", "format": "json"}
        return f"{CENSUS_URL}?{urlencode(asked)}"
    hebrew = re.search(r"[\u05d0-\u05ea]", street + city) is not None
    asked = {
        "street": street, "city": city, "countrycodes": "il", "format": "jsonv2",
        "addressdetails": "1", "limit": "1", "layer": "address",
        "accept-language": "he" if hebrew else "en",
    }  # fmt: skip
    return f"{NOMINATIM_URL}?{urlencode(asked)}"


def _place(address: str, latitude: object, longitude: object) -> Place:
    lat, lon = float(str(latitude)), float(str(longitude))
    if not (math.isfinite(lat) and math.isfinite(lon) and abs(lat) <= 90 and abs(lon) <= 180):
        raise GeocodeError("coordinates out of range")
    if not 0 < len(address) <= MAX_ADDRESS:
        raise GeocodeError("an address of an unexpected length")
    return Place(address, lat, lon)


def parse(country: str, text: str) -> Place | None:
    """The best match in an answer; None when there is none. A match with no street (the town
    alone) is none: it would put the pin on the town's middle."""
    try:
        data = json.loads(text)
        if country == "US":
            matches = data["result"]["addressMatches"]
            if not matches:
                return None
            at = matches[0]["coordinates"]
            return _place(str(matches[0]["matchedAddress"]), at["y"], at["x"])
        if not isinstance(data, list):
            raise GeocodeError("unexpected answer")
        if not data:
            return None
        parts = data[0]["address"]
        road = next((parts[f] for f in ROAD_FIELDS if parts.get(f)), None)
        town = next((parts[f] for f in TOWN_FIELDS if parts.get(f)), None)
        if road is None or town is None:
            return None
        street = " ".join(str(p) for p in (road, parts.get("house_number")) if p)
        return _place(f"{street}, {town}", data[0]["lat"], data[0]["lon"])
    except GeocodeError:
        raise
    except (KeyError, IndexError, TypeError, AttributeError, ValueError) as e:
        raise GeocodeError(f"unexpected answer: {type(e).__name__}") from None


def _same(a: str, b: str) -> bool:
    return normalize_text(a).casefold() == normalize_text(b).casefold()


def ask(details: Property) -> bool:
    """Forget what was known of where the property is, and have its address looked up if it has a
    street and a city. Whether it will be. All four columns are written even where they look
    unchanged: the worker may have stored its answer for the old address since they were read."""
    details.matched_address = details.latitude = details.longitude = None
    details.address_check = AddressCheck.WAITING if details.street and details.city else None
    for column in ("address_check", "matched_address", "latitude", "longitude"):
        flag_modified(details, column)
    return details.address_check is not None


def has_waiting(session: Session) -> bool:
    waiting = select(Property.account_id).where(Property.address_check == AddressCheck.WAITING)
    return session.scalar(waiting.limit(1)) is not None


def _fetch(url: str) -> str:
    from tik.marketdata.refresh import http_get

    return http_get(url, TIMEOUT_SECONDS)


def check_next(
    db: Database,
    settings: Settings,
    get: Callable[[str], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Look up one waiting address. Whether there was one. A failure leaves the address as typed,
    and nothing tries it again until the user asks. No transaction is open during the request, and
    an answer for an address that changed meanwhile is dropped. With lookups turned off nothing is
    asked, and the address ends as not looked up."""
    with db.sessions() as session:
        found = session.execute(
            select(Property.account_id, Property.country, Property.street, Property.city)
            .where(Property.address_check == AddressCheck.WAITING)
            .order_by(Property.account_id)
            .limit(1)
        ).first()
    if found is None:
        return False
    account_id, country, street, city = found
    values: dict[str, object] = {"address_check": None}
    if settings.address_lookup and street and city:
        values = {"address_check": AddressCheck.FAILED}
        try:
            place = parse(country, (get or _fetch)(url_of(country, street, city)))
        except Exception as e:  # type only: a message or an address could say where it is
            log.warning("an address couldn't be looked up (%s)", type(e).__name__)
        else:
            values = {"address_check": AddressCheck.NOT_FOUND}
            if place is not None:
                same = _same(place.address, f"{street}, {city}")
                values = {
                    "address_check": AddressCheck.CONFIRMED if same else AddressCheck.SUGGESTED,
                    "matched_address": place.address,
                    "latitude": place.latitude,
                    "longitude": place.longitude,
                }
        sleep(WAIT_SECONDS)
    with db.sessions() as session:
        session.execute(
            update(Property)
            .where(
                Property.account_id == account_id,
                Property.address_check == AddressCheck.WAITING,
                Property.street.is_not_distinct_from(street),
                Property.city.is_not_distinct_from(city),
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        session.commit()
    return True
