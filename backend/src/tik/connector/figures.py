"""What the tools that read full details share: the functions behind the pages' routes compute every
figure, and here is how an answer states what it is of (the currency, the view, the days, nominal or
real) and says the notes the page shows beside it
(docs/plan/21-connector-for-ai-assistants.md, "Tools")."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.flows import View
from tik.analytics.property_value import ValueBasis
from tik.api.analytics_schemas import (
    ApproximateOut,
    ChangeOut,
    EstimatedHistoryOut,
    EstimateOut,
    OutdatedOut,
    PropertyEstimateOut,
    ReturnOut,
)
from tik.api.errors import ApiError
from tik.api.schemas import Id, NoteOut
from tik.connector.calling import caller, sessions
from tik.connector.names import (
    DATA_NOT_INSTRUCTIONS,
    AccountRef,
    Names,
    SecurityRef,
    called,
    day,
    listed,
)
from tik.db.enums import PortfolioGroup, PropertyValueKind
from tik.db.models import Portfolio, Security

HOW_TO_ALLOW = (
    "Needs full details, which the person allows on tik's page when they connect this assistant: "
    'the choice "See this portfolio\'s balances, returns and transactions". Without it the call is '
    "refused: never guess a figure."
)
REPEAT = (
    "tik computed these figures. Repeat the notes with them, and say the currency, the view and "
    "the days. Never compute a total or a return yourself: ask tik for it."
)

# The routes' own choices, with the routes' defaults.
Currency = Annotated[
    str, Field(pattern=r"^[A-Z]{3}$", description="the currency to show in: ILS or USD")
]
Viewed = Annotated[
    View,
    Field(
        description="net: after costs and tax. pre_tax: the tax paid or withheld is added back. "
        "gross_of_fees: commissions and account fees are added back. It changes returns and gains, "
        "never a value. For how much money was put in or taken out, use net: in the others the tax "
        "or the fees added back are taken off it"
    ),
]
Group = Annotated[
    PortfolioGroup | None,
    Field(
        description="one group of accounts only. investments: money that can be withdrawn before "
        "retirement. retirement: pensions and pension-type funds. real_estate: properties"
    ),
]
End = Annotated[date | None, Field(description="the last day; null: today. Never a future day")]
OneAccount = Annotated[
    Id | None, Field(description="one account only, by its id from list_accounts")
]
PageNumber = Annotated[int, Field(ge=1, le=1_000_000)]


class Stated(BaseModel):
    """What the figures are of. Say it with them."""

    currency: str = Field(description="of every amount that doesn't name its own")
    view: View | None = Field(description="null: the figures don't depend on one")
    start: date | None = Field(
        description="null: from the beginning of the data. The same as `end`: that day alone"
    )
    end: date | None = Field(description="null: to the latest of the data")
    group: PortfolioGroup | None = Field(description="null: every group")
    account: AccountRef | None = Field(description="null: every account")
    amounts: Literal["nominal"] = Field(
        default="nominal", description="amounts of money are never adjusted for inflation"
    )
    returns: Literal["nominal and real", "nominal"] | None = Field(
        description="real: after Israel's inflation, in shekels only. null: no return is given"
    )


class Said(BaseModel):
    """A note tik shows beside the figures: repeat those that concern what you tell."""

    code: str
    text: str


class Paged(BaseModel):
    """Which part of a long list this is."""

    page: int
    page_size: int
    matching: int = Field(description="how many there are in all")
    more: bool = Field(description="whether a later page has more: ask for it with `page`")


def paged[T](items: list[T], page: int, size: int) -> tuple[list[T], Paged]:
    return items[(page - 1) * size : page * size], Paged(
        page=page, page_size=size, matching=len(items), more=page * size < len(items)
    )


def page_text(p: Paged, of: str) -> str:
    more = f" There are more: ask for page {p.page + 1}." if p.more else ""
    return f"Page {p.page}, {p.page_size} {of} a page; {p.matching} in all.{more}"


@contextmanager
def reading() -> Iterator[tuple[Session, Portfolio, Names]]:
    """The caller's portfolio. What its routes refuse is said to the assistant."""
    who = caller()
    with sessions()() as session:
        try:
            yield session, session.get_one(Portfolio, who.portfolio_id), Names(session, who)
        except ApiError as e:
            raise ToolError(f"{e.message[0].upper()}{e.message[1:]}.") from None


def securities(session: Session, names: Names, ids: Iterable[int | None]) -> dict[int, SecurityRef]:
    wanted = {i for i in ids if i is not None}
    stored = session.scalars(select(Security).where(Security.id.in_(wanted))).all()
    return {s.id: names.security(s.id) for s in stored}


# --- words ---------------------------------------------------------------------------------------


def money(amount: Decimal, currency: str) -> str:
    """To the cent; the structured data has it exactly."""
    cents = amount.quantize(Decimal("0.01"), ROUND_HALF_UP)
    return f"{cents if cents else abs(cents):,f} {currency}"


def percent(fraction: float) -> str:
    said = f"{fraction * 100:.2f}"
    return f"{'0.00' if said == '-0.00' else said}%"


def words(value: str) -> str:
    return value.replace("_", " ")


def rate(r: ReturnOut | None, why_none: str = "not available") -> str:
    if r is None or r.rate is None:
        return why_none
    if not r.annualized:
        return f"{percent(r.rate)} over {r.days} days, not annualized"
    whole = f", {percent(r.cumulative)} in all" if r.cumulative is not None else ""
    return f"{percent(r.rate)} a year{whole} over {r.days} days"


# What `ChangeOut.deposits` is in each view.
PUT_IN = {
    View.NET: "net money put in",
    View.PRE_TAX: "net money put in, less the tax added back",
    View.GROSS_OF_FEES: "net money put in, less the fees added back",
}
DEPOSITS = (
    " `deposits` is the net money put in only in the view net: in the others, the tax or the fees "
    "added back are taken off it"
)


def gain_text(
    c: ChangeOut | None, valued_to: date | None, end: date, currency: str, view: View
) -> str:
    """The gain of the end's year. An account known only to a day before that year has none."""
    if c is not None:
        return change_text(c, currency, view)
    if valued_to is not None and valued_to < date(end.year, 1, 1):
        return f"no gain or loss in {end.year}, as it is valued only to {day(valued_to)}"
    return f"its gain in {end.year} can't be computed"


def change_text(c: ChangeOut, currency: str, view: View) -> str:
    exact = f", estimated before {day(c.exact_from)}" if c.exact_from else ""
    return (
        f"from {day(c.start)} to {day(c.end)} it gained {money(c.gain, currency)}: from "
        f"{money(c.opening, currency)} to {money(c.closing, currency)}, a change of "
        f"{money(c.change, currency)}, of which {money(c.deposits, currency)} is "
        f"{PUT_IN[view]}{exact}"
    )


VIEWS = {
    View.NET: "net (after costs and tax)",
    View.PRE_TAX: "before tax",
    View.GROSS_OF_FEES: "before fees",
}


def stated_text(s: Stated) -> str:
    until = day(s.end) if s.end else "the latest"
    days = f"{day(s.start)} to {until}" if s.start else f"from the first to {until}"
    if s.start is not None and s.start == s.end:
        days = day(s.start)
    said = [f"Amounts in {s.currency}, nominal (not adjusted for inflation)", f"days: {days}"]
    said.append(f"view: {VIEWS[s.view]}" if s.view else "view: none, as these don't depend on one")
    if s.returns == "nominal":
        said.append("returns: nominal only, as real returns are in shekels only")
    elif s.returns:
        said.append("returns: nominal, and real (after Israel's inflation)")
    said.append(f"group: {words(s.group)}" if s.group else "group: all")
    said.append(f"account: {called(s.account)}" if s.account else "account: all")
    return "; ".join(said) + "."


def answer_text(title: str, stated: Stated, parts: Iterable[str], notes: list[Said]) -> str:
    said = listed([n.text for n in notes]) if notes else "none."
    return "\n\n".join(
        [title, stated_text(stated), *(p for p in parts if p), f"Notes:\n{said}", REPEAT,
         DATA_NOT_INSTRUCTIONS]
    )  # fmt: skip


def section(title: str, lines: list[str], none: str = "none") -> str:
    return f"{title}:\n{listed(lines)}" if lines else f"{title}: {none}."


# --- the page's notes ----------------------------------------------------------------------------

BASIS = {
    ValueBasis.ENTERED: "It was entered for this day.",
    ValueBasis.DISTRICT_INDEX: "It is carried by the district's house-price index",
    ValueBasis.NATIONAL_INDEX: "It is carried by the national house-price index",
    ValueBasis.AREA_INDEX: "It is carried by the area's house-price index",
    ValueBasis.FLAT: "It is kept at the last value entered, as no house-price index carries it.",
    ValueBasis.AWAITING_INDEX: "It is kept at the last value entered until its house-price index "
    "arrives.",
}
CHECKED = {
    PropertyValueKind.PURCHASE: "the purchase price",
    PropertyValueKind.KNOWN_VALUE: "a known value",
    PropertyValueKind.APPRAISAL: "an appraisal",
    PropertyValueKind.COMPARABLE_SALES: "comparable sales",
    PropertyValueKind.TAX_ASSESSMENT: "a tax assessment",
}
APPROXIMATE = {
    "estimated": "estimated between known prices",
    "trade": "taken from a nearby trade",
    "fx_fallback": "an exchange rate from a market source",
    "last_price": "the last known price",
    "last_rate": "the last known exchange rate",
    "currency_checked": "uncertain, as its currency is being checked",
    "cost": "what was paid for it, as it has no earlier price",
    "first_price": "its first known price, as it has no earlier one",
}


NO_REAL_RETURN = frozenset({"no_cpi", "cpi_starts_later", "cpi_ends_earlier"})


def _property(p: PropertyEstimateOut, name: str) -> str:
    def own(amount: Decimal) -> str:
        return money(amount, p.currency)

    basis = BASIS[p.basis]
    if not basis.endswith("."):
        basis += f" up to {day(p.index_day)}." if p.index_day else "."
    checked = f"{p.checked_day:%m/%Y}" if p.checked_month_only else day(p.checked_day)
    said = [
        f"{name}: its value is an estimate, {own(p.value)}, likely between {own(p.low)} and "
        f"{own(p.high)}. {basis} Last checked against {CHECKED[p.checked_kind]}, {checked}."
    ]
    if p.owed_to_seller:
        said.append(f"Of its price, {own(p.owed_to_seller)} is still to pay the seller.")
    if p.lived_in:
        said.append("Its owner lives in it, so it counts in the value and in no return.")
    elif not p.has_purchase:
        said.append("It has no purchase history, so its return starts at its first value.")
    if p.before_mortgage:
        said.append("It has a mortgage with no statement yet, so the figures are as if without it.")
    elif p.owed is None:
        said.append("What is owed on its mortgage isn't known on this day.")
    elif p.mortgage_as_of is not None and p.equity is not None:
        said.append(
            f"Owed on its mortgage: {own(p.owed - p.owed_to_seller)}, by the statement of "
            f"{day(p.mortgage_as_of)}, which leaves {own(p.equity)}."
        )
        if p.equity <= 0 and not p.lived_in:
            said.append(
                "It has no rate of return, as it is worth less than its mortgage, so there is no "
                "money of its owner's own in it."
                if p.equity < 0
                else "It has no rate of return, as it is fully financed by its mortgage, so none "
                "of its owner's own money is in it."
            )
    if p.mortgage_prepared:
        said.append(
            "What is owed comes from statements an assistant prepared, not from the bank's own "
            "files."
        )
    if p.mortgage_known_from is not None:
        said.append(
            f"Its figures start on {day(p.mortgage_known_from)}, as what was owed "
            "before isn't known."
        )
    if p.mortgage_missing_years:
        years = ", ".join(str(y) for y in p.mortgage_missing_years)
        said.append(
            f"The mortgage's statements of {years} are missing, so what it owed "
            "before then doesn't count."
        )
    return " ".join(said)


def approximate_notes(*lists: Iterable[ApproximateOut]) -> list[Said]:
    """The prices and rates the figures of one answer took as approximate: a note for each way one
    was found, naming each security or currency once (and again for another day its price is
    from), whatever number of figures used it."""
    merged: dict[tuple[str, str, str, date | None], ApproximateOut] = {}
    for a in (a for found in lists for a in found):
        before = merged.get((a.what, a.kind, a.name, a.as_of))
        if before is not None:
            latest = max(before, a, key=lambda x: x.last)
            a = latest.model_copy(update={"first": min(before.first, a.first),
                                          "in_value": before.in_value or a.in_value})  # fmt: skip
        merged[a.what, a.kind, a.name, a.as_of] = a
    grouped: dict[tuple[bool, str, str], list[ApproximateOut]] = {}
    for a in merged.values():
        grouped.setdefault((not a.in_value, a.what, a.kind), []).append(a)
    notes = []
    for (only_before, what, kind), some in sorted(grouped.items()):
        first, last = min(a.first for a in some), max(a.last for a in some)
        days = f"on {day(first)}" if first == last else f"on days from {day(first)} to {day(last)}"
        rests = "" if only_before else ", and the value at the end rests on it"
        of = "; ".join(f"{a.name}{f', of {day(a.as_of)}' if a.as_of else ''}" for a in some)
        notes.append(Said(
            code="approximate",
            text=f"Approximate {'prices' if what == 'price' else 'exchange rates'} ({days}"
            f"{rests}): {APPROXIMATE[kind]}. For: {of}.",
        ))  # fmt: skip
    return notes


def plain(text: str) -> str:
    """A note's English without the command line's commands, which the person has no use for."""
    text = text.replace("(see `tik health`)", "(tik's Data page says what is missing)")
    text = re.sub(
        r"record it with `tik split [^`]*`",
        "tik's admin can record it in the security's details in tik",
        text,
    )
    return re.sub(r"`tik [^`]*`", "tik's Data page", text)


def _outdated(o: OutdatedOut, name: str, currency: str) -> str:
    if o.without_report:
        return (
            f"{name}: counted at {money(o.value, currency)}, without a holdings report that "
            f"doesn't match its other data. {plain(o.reason.text)}"
        )
    return (
        f"{name}: outdated. It could last be valued on {day(o.as_of)} and counts at "
        f"{money(o.value, currency)}. {plain(o.reason.text)}"
    )


def page_notes(
    names: Names,
    figures: Any,
    currency: str,
    left_out: str,
    *,
    values_only: bool = False,
) -> list[Said]:
    """Every note a route's answer carries beside its figures, in words. `left_out`: what the
    accounts in its `left_out` are missing from. `values_only`: the answer takes only values at the
    end from it, so why it has no real return is left out. Approximate prices and rates have notes
    of their own (`approximate_notes`)."""

    def part(name: str) -> list[Any]:
        return getattr(figures, name, None) or []

    def account(i: int) -> str:
        return called(names.account(i))

    found: list[Said] = []
    problems: list[NoteOut] = [
        *part("problems"), *part("year_end_transfers"), *part("estimated_prices")
    ]  # fmt: skip
    found += [
        Said(code=n.code, text=plain(n.text))
        for n in problems
        if not (values_only and n.code in NO_REAL_RETURN)
    ]
    found += [
        Said(code="left_out", text=f"{account(i)} is left out of {left_out}.")
        for i in part("left_out")
    ]
    outdated: list[OutdatedOut] = part("outdated")
    found += [
        Said(code="outdated", text=_outdated(o, account(o.account_id), currency)) for o in outdated
    ]
    histories: list[EstimatedHistoryOut] = part("estimated_history")
    found += [
        Said(
            code="estimated_history",
            text=f"{account(h.account_id)}: estimated from {day(h.start)} to {day(h.exact_from)}, "
            "from monthly statements. Dividends and interest of that time are missing, so every "
            "return that includes it is a little too low.",
        )
        for h in histories
    ]
    # One list of them, or one on each line it concerns.
    estimates: list[EstimateOut] = [
        *part("estimates"),
        *(e for row in (*part("lines"), *part("all_time"), *part("rows"))
          if (e := getattr(row, "estimate", None)) is not None),
    ]  # fmt: skip
    found += [
        Said(
            code="estimated_months",
            text=f"{account(e.account_id)}: after its latest report, of {day(e.after)}, it is "
            f"estimated from {day(e.start)} to {day(e.to)} by the monthly returns of the track "
            f"{e.track_name or e.track_id}, until the next report arrives.",
        )
        for e in estimates
    ]
    properties: list[PropertyEstimateOut] = part("properties")
    found += [
        Said(code="estimated_property", text=_property(p, account(p.account_id)))
        for p in properties
    ]
    return once(found)


def once(notes: Iterable[Said]) -> list[Said]:
    return list({(n.code, n.text): n for n in notes}.values())
