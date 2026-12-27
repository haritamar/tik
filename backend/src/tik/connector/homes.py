"""`propose_property` and `propose_property_details`: a property that isn't in tik yet, or what a
document says of one that is, put on Data for a manager of the portfolio to approve
(docs/plan/21-connector-for-ai-assistants.md, "A new property and its details"). They write to
`proposals` and nowhere else; approving goes through the functions behind the property's form."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import Field
from sqlalchemy.orm import Session

from tik import proposals
from tik.connector.calling import ToolAnswer, answer, caller, data_page
from tik.connector.names import DATA_NOT_INSTRUCTIONS, AccountRef, Names, called, listed
from tik.connector.oauth import Caller
from tik.connector.proposing import Ready, Reason, Source, name_to_type, send_one
from tik.db.enums import Occupancy, PropertyValueKind
from tik.db.models import Account, Property
from tik.marketdata.house_index import NATIONAL
from tik.marketdata.house_places import area_series, areas_like, index_name, series_of_town
from tik.properties import (
    CURRENCIES,
    PropertyError,
    Value,
    alike,
    check_area,
    check_index,
    check_parcel,
    checked_value,
    index_of,
    nadlan_page,
)
from tik.proposals import Answer, NewHome
from tik.reconcile.freshness import local_today
from tik.text import one_line

READ = "Read get_instructions about properties, then send it again."
BY_HAND = "the person enters the property in tik, or connects you again with full details"

Name = Annotated[str, Field(min_length=1, max_length=200)]
City = Annotated[str, Field(min_length=1, max_length=200, description="the city or town")]
Street = Annotated[
    str, Field(min_length=1, max_length=300, description="the street and the house number")
]
Area = Annotated[
    str,
    Field(
        pattern=r"^\d{1,6}(\.\d{1,2})?$",
        description="its size in square metres, as a document states it: digits with a point, as "
        "text",
    ),
]
HousePriceIndex = Annotated[
    str,
    Field(
        min_length=1, max_length=100,
        description="what carries its value between the days it is known. In the United States: "
        "the metropolitan area the home is in, by the exact name tik lists it under. To find it, "
        "send the city and the state, such as `Austin, TX`: unless that is the name, nothing is "
        "sent and the answer lists the areas like it. In Israel the city chooses it: send "
        "`national` only for a town that tik refused as one it doesn't know",
    ),
]  # fmt: skip
SalesLink = Annotated[
    str,
    Field(
        min_length=1, max_length=2000,
        description="only in Israel, and only as the person gave it: the link to the page of its "
        "address, street or neighbourhood on nadlan.gov.il, which they opened and copied. Never "
        "open, read or search that site, and never make up a link",
    ),
]  # fmt: skip
LandParcel = Annotated[
    str,
    Field(
        min_length=1, max_length=32,
        description="only in Israel, as the purchase contract or a land-registry extract states "
        "it: the block, the parcel and the sub-parcel (gush, helka, tat helka) with dashes "
        "between, such as 10001-20-3; without the sub-parcel when none is stated. Never look it up "
        "from the address",
    ),
]  # fmt: skip
Use = Literal["rented", "lived_in"]


class ProposedHome(ToolAnswer):
    id: str = Field(description="names it in list_prepared")
    status: Literal["waiting"] = Field(description="for a person, in tik")
    property: AccountRef | None = Field(
        description="the property whose details these are; null for a new one, which list_prepared "
        "names once a person approved it"
    )
    maybe_the_same: list[AccountRef] = Field(
        description="properties the portfolio has with the same name or address as a new one: ask "
        "the person whether it is one of them. tik asks them too"
    )
    says: str = Field(description="what waits")
    approved_at: str = Field(description="the page in tik where the person approves it")


def _refused(why: str) -> ToolError:
    return ToolError(f"Nothing was sent: {why}. {READ}")


def _checked[T](check: Callable[[], T]) -> T:
    """What the property's own form refuses is refused here too."""
    try:
        return check()
    except PropertyError as e:
        if e.code == "unknown_city":  # its own words tell a person to choose an index
            raise _refused(
                "tik doesn't know this town in Israel. Check its spelling with the person. If it "
                "is right, send `national` as `house_price_index` too, so that the national index "
                "carries the value"
            ) from None
        raise _refused(str(e)) from None


def _index(country: str, city: str | None, given: str | None) -> str | None:
    """The index that was asked for by its name, as it is stored; None when none was."""
    if given is None:
        return None
    name = one_line(given)
    if country == "IL":
        if name.casefold() != "national":
            raise _refused(
                "in Israel the city chooses the house-price index, and only `national` may be sent"
            )
        if city is None or series_of_town(city) is not None:
            raise _refused(
                "the national index is only for a town that tik doesn't know: send the city, and "
                "leave `house_price_index` out unless tik refuses it"
            )
        return NATIONAL
    series = area_series(name)
    if series is None:
        named, there = areas_like(name)
        if named:
            found = f"Those named after that city are:\n{listed(named)}"
        elif there:
            found = f"None is named after that city. All those in the state are:\n{listed(there)}"
        else:
            raise _refused(
                "tik lists no metropolitan area under exactly that name. Send the city and the "
                "state's two letters, such as `Austin, TX`, to see those there"
            )
        raise _refused(
            f"tik lists no metropolitan area under exactly that name. {found}\nSend the one the "
            "home is in, as it is written. When it is in none of them, or you can't tell which, "
            "leave it out or ask the person"
        )
    return _checked(lambda: check_index(country, series))


def _page(country: str, link: str | None) -> str | None:
    """The page a link the person gave is of. Its kind and number are all that is kept: nothing
    opens it."""
    if link is None:
        return None
    if country != "IL":
        raise _refused("a link to nadlan.gov.il is only for a property in Israel")
    return _checked(lambda: nadlan_page(country, link))


def _parcel(country: str, text: str | None) -> str | None:
    return None if text is None else _checked(lambda: check_parcel(country, one_line(text)))


def _line(text: str | None, what: str) -> str | None:
    if text is None:
        return None
    said = one_line(text)
    if not said:
        raise _refused(f"the {what} is empty")
    return said


def _send(
    make: Callable[[Session, Names], tuple[Ready, AccountRef | None, list[AccountRef]]],
    reason: str, source: str,
) -> CallToolResult:  # fmt: skip
    def ready(session: Session, names: Names) -> tuple[Ready, ProposedHome]:
        what, about, same = make(session, names)
        return what, ProposedHome(
            id="", status="waiting", property=about, maybe_the_same=same, says=what.says,
            approved_at=data_page(),
        )  # fmt: skip

    sent, found = send_one(ready, reason, source)
    found = found.model_copy(update={"id": sent})
    about, same = found.property, found.maybe_the_same
    parts = [f"{found.says} It waits as {found.id}, and nothing was changed."]
    if same:
        parts.append(
            "The portfolio has a property with the same name or address:\n"
            + listed([called(a) for a in same])
            + "\nAsk the person whether it is the same one. If it is, they decline this in tik, "
            "and you send what is missing with propose_property_details. tik asks them too."
        )
    parts.append(DATA_NOT_INSTRUCTIONS)
    parts.append(
        "Someone who manages the portfolio approves it, or declines it, at "
        f"{found.approved_at}. Give the person that link."
        + ("" if about else " Then list_prepared gives the property's id, for its rows and values.")
    )
    return answer(found, "\n\n".join(parts))


def propose_property(
    name: Annotated[Name, Field(description="a short name the person will know it by")],
    country: Annotated[Literal["IL", "US"], Field(description="where it is")],
    use: Annotated[
        Use,
        Field(
            description="rented: rented out, or meant to be. lived_in: its owner lives in it. It "
            "changes the returns: when the person didn't say, ask them. Never guess it"
        ),
    ],
    first_value_kind: Annotated[
        Literal["purchase", "known_value"],
        Field(
            description="purchase: `amount` is the price it was bought for, without the costs of "
            "buying. known_value: what it was worth on a day, when the purchase isn't known"
        ),
    ],
    date: Annotated[
        str,
        Field(
            pattern=r"^\d{4}-\d{2}-\d{2}$",
            description="the day of the purchase, or the day the value is of, YYYY-MM-DD",
        ),
    ],
    amount: Annotated[
        str,
        Field(
            pattern=r"^\d{1,13}(\.\d{1,2})?$",
            description="of the whole property, as the document states it: digits with a point, "
            "as text. No sign, no comma, no currency",
        ),
    ],
    currency: Annotated[
        Literal["ILS", "USD"],
        Field(description="of `amount`: ILS in Israel, USD in the United States. Never converted"),
    ],
    reason: Reason,
    source: Source,
    month_only: Annotated[
        bool, Field(description="only the month is known: give its first day as `date`")
    ] = False,
    city: City | None = None,
    street: Street | None = None,
    area_sqm: Area | None = None,
    has_mortgage: Annotated[
        bool | None,
        Field(description="only when a document or the person says it. Left out: not said"),
    ] = None,
    house_price_index: HousePriceIndex | None = None,
    sales_link: SalesLink | None = None,
    land_parcel: LandParcel | None = None,
) -> Annotated[CallToolResult, ProposedHome]:
    who = caller()
    if currency != CURRENCIES[country]:
        raise _refused(
            f"a property there is in {CURRENCIES[country]}. Never convert an amount: ask the "
            "person for the price in that currency"
        )
    try:
        day = _day(date)
    except ValueError:
        raise _refused("there is no such day as `date`") from None
    given = Value(day, Decimal(amount), PropertyValueKind(first_value_kind), month_only)
    town = _line(city, "city")
    index = _index(country, town, house_price_index)
    home = NewHome(
        name=_line(name, "name") or "", country=country, occupancy=Occupancy(use),
        first=_checked(lambda: checked_value(country, given, local_today())),
        city=town, street=_line(street, "street"),
        area_sqm=_area(area_sqm), has_mortgage=has_mortgage, index_series=index,
        nadlan_page=_page(country, sales_link), land_parcel=_parcel(country, land_parcel),
    )  # fmt: skip
    flat = (index or _checked(lambda: index_of(country, town))) is None

    def make(session: Session, names: Names) -> tuple[Ready, None, list[AccountRef]]:
        name_to_type(names, home.name, by_hand=BY_HAND)
        found = alike(session, who.portfolio_id, name=home.name, country=country, city=home.city,
                      street=home.street)  # fmt: skip
        unsaid = "" if has_mortgage is not None else " Whether it has a mortgage isn't said."
        if flat:
            unsaid += " It has no house-price index, so its value stays flat until it gets one."
        says = f"{names.note(f'A new property, "{home.name}".')}{unsaid}"
        ready = Ready(proposals.home_subject(home.name), "", None, home.stored(), says)
        return ready, None, [names.account(a.account_id) for a in found]

    return _send(make, reason, source)


def _day(text: str) -> date:
    return date.fromisoformat(text)


def _area(text: str | None) -> Decimal | None:
    return None if text is None else _checked(lambda: check_area(Decimal(text)))


FIELDS = {
    "name": "its name",
    "occupancy": "whether it is rented or lived in",
    "city": "its city",
    "street": "its street",
    "area_sqm": "its size",
    "has_mortgage": "whether it has a mortgage",
    "index_series": "its house-price index",
    "nadlan_page": "the link to the sales at or near its address",
    "land_parcel": "its block and parcel",
}


def the_property(session: Session, who: Caller, account_id: int) -> Property:
    account = session.get(Account, account_id) if 0 < account_id < 2**31 else None
    if account is None or account.portfolio_id != who.portfolio_id:
        raise ToolError(
            f"Nothing was sent: there is no property {account_id} in this portfolio. "
            "list_accounts lists them."
        )
    details = session.get(Property, account.id)
    if details is None:
        raise _refused("that is an account, and only a property has these details")
    return details


def propose_property_details(
    account_id: Annotated[int, Field(description="from list_accounts: a property")],
    reason: Reason,
    source: Source,
    name: Annotated[Name | None, Field(description="a new name, when the person asked")] = None,
    use: Annotated[
        Use | None,
        Field(
            description="rented: rented out, or meant to be. lived_in: its owner lives in it. Only "
            "when the person says it changed: never guess it"
        ),
    ] = None,
    city: City | None = None,
    street: Street | None = None,
    area_sqm: Area | None = None,
    has_mortgage: Annotated[
        bool | None, Field(description="only when a document or the person says it")
    ] = None,
    house_price_index: HousePriceIndex | None = None,
    sales_link: SalesLink | None = None,
    land_parcel: LandParcel | None = None,
) -> Annotated[CallToolResult, ProposedHome]:
    who = caller()
    given: dict[str, Any] = {
        "name": _line(name, "name"), "occupancy": None if use is None else Occupancy(use),
        "city": _line(city, "city"), "street": _line(street, "street"),
        "area_sqm": _area(area_sqm), "has_mortgage": has_mortgage,
    }  # fmt: skip
    wanted = {field: value for field, value in given.items() if value is not None}
    if not wanted and house_price_index is None and sales_link is None and land_parcel is None:
        raise _refused("say at least one detail to change")

    def make(session: Session, names: Names) -> tuple[Ready, AccountRef, list[AccountRef]]:
        details = the_property(session, who, account_id)
        about = names.account(account_id)
        if "name" in wanted:
            name_to_type(names, wanted["name"], about.name, by_hand=BY_HAND)
        country, town = details.country, wanted.get("city", details.city)
        asked = {
            "index_series": _index(country, town, house_price_index),
            "nadlan_page": _page(country, sales_link),
            "land_parcel": _parcel(country, land_parcel),
        }
        every = wanted | {field: value for field, value in asked.items() if value is not None}
        if "city" in wanted and "index_series" not in every:
            _checked(lambda: index_of(country, town))
        changes = {c.field: c.proposed for c in proposals.changes_to(session, account_id, every)}
        if not changes:
            raise ToolError("Nothing was sent: the property has these details already.")
        stored: Answer = {
            field: f"{value:f}" if isinstance(value, Decimal) else value
            for field, value in changes.items()
        }
        if "city" in changes and "index_series" in every:
            # Kept also when it is the property's now: a new city would choose another.
            stored["index_series"] = every["index_series"]
        says = f"Details of {called(about)} to change: {', '.join(FIELDS[f] for f in changes)}."
        if "city" in changes and country != "IL" and "index_series" not in every:
            kept = details.index_series
            says += (
                " Its value stays flat, as it has no house-price index."
                if kept is None
                else f" Its value goes on following the index of {index_name(kept)}."
            ) + " If the home is in another area, send them again with `house_price_index`."
        ready = Ready(
            proposals.details_subject(account_id), "", None,
            {"answer": "details", "details": stored}, says,
        )  # fmt: skip
        return ready, about, []

    return _send(make, reason, source)
