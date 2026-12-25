"""`propose_property` and `propose_property_details`: a property that isn't in tik yet, or what a
document says of one that is, put on Data for a manager of the portfolio to approve
(docs/plan/21-connector-for-ai-assistants.md, "A new property and its details"). They write to
`proposals` and nowhere else; approving goes through the functions behind the property's form."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import Field
from sqlalchemy.orm import Session

from tik import proposals
from tik.access import lock_portfolio, portfolio_security_ids
from tik.connections import lock_user
from tik.connector.calling import ToolAnswer, answer, caller, data_page, sessions, settings
from tik.connector.names import DATA_NOT_INSTRUCTIONS, HIDDEN, AccountRef, Names, called, listed
from tik.connector.oauth import Caller
from tik.connector.proposing import Ready, Reason, Refused, Source, save, still_allowed
from tik.connector.proposing import still_waiting as those_waiting
from tik.db.enums import Occupancy, PropertyValueKind
from tik.db.models import Account, Portfolio, Property
from tik.properties import (
    CURRENCIES,
    PropertyError,
    Value,
    alike,
    check_area,
    checked_value,
    index_of,
)
from tik.proposals import Answer, NewHome
from tik.reconcile.freshness import local_today
from tik.text import one_line

READ = "Read get_instructions about properties, then send it again."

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
                "tik doesn't know this town in Israel. Check its spelling, or leave the city out: "
                "the person can choose a house-price index in tik"
            ) from None
        raise _refused(str(e)) from None


def _line(text: str | None, what: str) -> str | None:
    if text is None:
        return None
    said = one_line(text)
    if not said:
        raise _refused(f"the {what} is empty")
    return said


def _named(names: Names, name: str, shown: str = "") -> str:
    """The name, unless it could be an account's number: what tik answers would tell."""
    if names.details:
        return name
    if HIDDEN in name:
        raise ToolError(
            f"Nothing was sent: {HIDDEN} stands for a number that the person didn't let you see, "
            "so it can't be in a name. Ask them for the whole name."
        )
    if not names.may_type(name, shown):
        raise ToolError(
            "Nothing was sent: the person didn't let you see account numbers, so this name can't "
            "come from you: it has digits, or a word, that could be one. If a name without digits "
            "is refused too, don't try others: the person enters the property in tik, or connects "
            "you again with full details."
        )
    return name


def _send(
    make: Callable[[Session, Names], tuple[Ready, AccountRef | None, list[AccountRef]]],
    reason: str, source: str,
) -> CallToolResult:  # fmt: skip
    from tik.api.guard import rebuild_active  # the API imports the connector

    who, now = caller(), datetime.now(UTC)
    with sessions()() as session:
        if rebuild_active(session):
            raise ToolError("tik is rebuilding from the person's files. Try again later.")
        # Before the lock, as in `propose_answers`: it takes a while.
        asked = proposals.by_subject(proposals.asked_now(session, settings(), who.portfolio_id))
        held = portfolio_security_ids(session, who.portfolio_id)
        lock_portfolio(session, session.get_one(Portfolio, who.portfolio_id))
        lock_user(session, who.user_id)
        session.expire_all()
        still_allowed(session, who)
        ready, about, same = make(session, Names(session, who))
        waiting = those_waiting(session, who, asked, held, now)
        try:
            saved = save(session, who, waiting, ready, reason=reason, source=source, now=now)
        except Refused as e:
            raise ToolError(f"Nothing was sent: {e}") from None
        proposals.forget_old_ended(session, who.portfolio_id)
        session.commit()
        found = ProposedHome(
            id=f"proposal:{saved.id}", status="waiting", property=about, maybe_the_same=same,
            says=ready.says, approved_at=data_page(),
        )  # fmt: skip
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
    home = NewHome(
        name=_line(name, "name") or "", country=country, occupancy=Occupancy(use),
        first=_checked(lambda: checked_value(country, given, local_today())),
        city=_line(city, "city"), street=_line(street, "street"),
        area_sqm=_area(area_sqm), has_mortgage=has_mortgage,
    )  # fmt: skip
    _checked(lambda: index_of(country, home.city))

    def make(session: Session, names: Names) -> tuple[Ready, None, list[AccountRef]]:
        _named(names, home.name)
        found = alike(session, who.portfolio_id, name=home.name, country=country, city=home.city,
                      street=home.street)  # fmt: skip
        unsaid = "" if has_mortgage is not None else " Whether it has a mortgage isn't said."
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
}


def _home(session: Session, who: Caller, account_id: int) -> Property:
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
) -> Annotated[CallToolResult, ProposedHome]:
    who = caller()
    given: dict[str, Any] = {
        "name": _line(name, "name"), "occupancy": None if use is None else Occupancy(use),
        "city": _line(city, "city"), "street": _line(street, "street"),
        "area_sqm": _area(area_sqm), "has_mortgage": has_mortgage,
    }  # fmt: skip
    wanted = {field: value for field, value in given.items() if value is not None}
    if not wanted:
        raise _refused("say at least one detail to change")

    def make(session: Session, names: Names) -> tuple[Ready, AccountRef, list[AccountRef]]:
        details = _home(session, who, account_id)
        about = names.account(account_id)
        if "name" in wanted:
            _named(names, wanted["name"], about.name)
        if "city" in wanted:
            _checked(lambda: index_of(details.country, wanted["city"]))
        changes = {c.field: c.proposed for c in proposals.changes_to(session, account_id, wanted)}
        if not changes:
            raise ToolError("Nothing was sent: the property has these details already.")
        stored: Answer = {
            field: f"{value:f}" if isinstance(value, Decimal) else value
            for field, value in changes.items()
        }
        says = f"Details of {called(about)} to change: {', '.join(FIELDS[f] for f in changes)}."
        ready = Ready(
            proposals.details_subject(account_id), "", None,
            {"answer": "details", "details": stored}, says,
        )  # fmt: skip
        return ready, about, []

    return _send(make, reason, source)
