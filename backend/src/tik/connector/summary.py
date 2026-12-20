"""`get_summary`: value, cash and holdings per account, portfolio group and in total, on a day. The
figures are those of the home page's routes."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field

from tik.analytics.flows import View
from tik.api.analytics_schemas import ChangeOut, HoldingOut, ReturnOut, SummaryLineOut
from tik.api.routes.analytics import allocation_figures, summary_figures
from tik.api.schemas import Money
from tik.connector.calling import answer
from tik.connector.figures import (
    Currency,
    End,
    Group,
    Said,
    Stated,
    Viewed,
    answer_text,
    change_text,
    money,
    once,
    page_notes,
    percent,
    rate,
    reading,
    section,
    securities,
    words,
)
from tik.connector.names import AccountRef, Names, SecurityRef, called, day, named
from tik.db.enums import PortfolioGroup

What = Literal["security", "cash", "fund_balance", "property", "mortgage"]


class Line(BaseModel):
    """An account, a portfolio group or the total."""

    account: AccountRef | None = Field(description="null for a group or the total")
    group: PortfolioGroup | None = Field(
        description="the account's, or the one a total is of; null for the total of every group"
    )
    value: Money
    share: float | None = Field(description="of the total's value, as a fraction")
    cash: Money = Field(
        description="part of `value`: its cash in every currency, below zero for a margin loan. A "
        "managed fund's balance isn't cash"
    )
    since: date = Field(description="the first day its returns count from")
    valued_to: date | None = Field(description="valued only up to this day, before the end")
    exact_from: date | None = Field(
        description="its data before this day is estimated from monthly statements"
    )
    nominal: ReturnOut = Field(
        description="the money-weighted return (XIRR) since `since`; rates are fractions: 0.05 "
        "is 5%"
    )
    real: ReturnOut | None = Field(description="the same after Israel's inflation")
    this_year: ChangeOut | None = Field(
        description="what it gained from 1 January of the end's year; null when it can't be "
        "computed"
    )


class Held(BaseModel):
    account_id: int
    what: What = Field(
        description="cash: below zero for a margin loan. fund_balance: a managed fund's balance, "
        "such as a pension's. mortgage: what is owed on a property, below zero"
    )
    security: SecurityRef | None
    quantity: Money | None = Field(description="units; null unless a security")
    price: Money | None = Field(description="of one unit, in `currency`")
    currency: str = Field(description="what it is quoted in")
    value: Money
    weight: float | None = Field(description="of the total value, as a fraction")


class Summary(BaseModel):
    stated: Stated
    total: Line | None
    groups: list[Line] = Field(description="empty when every account is in one group")
    accounts: list[Line]
    holdings: list[Held]
    notes: list[Said]


def _what(h: HoldingOut) -> What:
    if h.security_id is not None:
        return "security"
    if h.is_property:
        return "property"
    if h.is_mortgage:
        return "mortgage"
    return "fund_balance" if h.fund_balance else "cash"


def _line(line: SummaryLineOut, names: Names, cash: Decimal) -> Line:
    return Line(
        account=names.account(line.account_id) if line.account_id is not None else None,
        group=line.group, value=line.value, share=line.share, cash=cash, since=line.since,
        valued_to=line.valued_to, exact_from=line.exact_from, nominal=line.nominal,
        real=line.real, this_year=line.this_year,
    )  # fmt: skip


def called_line(account: AccountRef | None, group: PortfolioGroup | None) -> str:
    if account is not None:
        return called(account)
    return f"Group {words(group)}" if group else "Total"


def _line_text(line: Line, currency: str) -> str:
    said = [f"{called_line(line.account, line.group)}: {money(line.value, currency)}"]
    if line.account is not None and line.group is not None:
        said.append(f"group {words(line.group)}")
    if line.share is not None:
        said.append(f"{percent(line.share)} of the total")
    said.append(f"cash {money(line.cash, currency)}")
    if line.valued_to is not None:
        said.append(f"valued only to {day(line.valued_to)}")
    if line.exact_from is not None:
        said.append(f"estimated before {day(line.exact_from)}")
    said.append(f"money-weighted return since {day(line.since)}: nominal {rate(line.nominal)}; "
                f"real {rate(line.real)}")  # fmt: skip
    said.append(
        change_text(line.this_year, currency)
        if line.this_year
        else "its gain this year can't be computed"
    )
    return "; ".join(said)


def _held_text(h: Held, accounts: dict[int, AccountRef], currency: str) -> str:
    what = named(h.security) if h.security is not None else words(h.what).capitalize()
    said = [f"{what} in {called(accounts[h.account_id])}: {money(h.value, currency)}"]
    if h.quantity is not None:
        price = f" at {h.price:f} {h.currency}" if h.price is not None else ""
        said.append(f"{h.quantity:f} units{price}")
    else:
        said.append(f"in {h.currency}")
    if h.weight is not None:
        said.append(f"{percent(h.weight)} of the total")
    return "; ".join(said)


def line_notes(lines: list[SummaryLineOut], names: Names) -> list[Said]:
    """What the page says of each account's line, and the checks its values were assumed by."""
    return [
        Said(code=code, text=f"{called_line(account, line.group)}: {text}")
        for line in lines
        for account in [names.account(line.account_id) if line.account_id is not None else None]
        for code, text in [
            *((n.code, n.text) for n in line.notes),
            *(("warning", w) for w in line.warnings),
        ]
    ]


def get_summary(
    end: End = None, currency: Currency = "ILS", view: Viewed = View.NET, group: Group = None
) -> Annotated[CallToolResult, Summary]:
    with reading() as (session, portfolio, names):
        found = summary_figures(session, portfolio, end, currency, view, group)
        held = allocation_figures(session, portfolio, found.end, currency, group, None)
        refs = securities(session, names, (h.security_id for h in held.holdings))
        cash: dict[int, Decimal] = defaultdict(Decimal)
        for h in held.holdings:
            if _what(h) == "cash":
                cash[h.account_id] += h.value

        def cash_of(line: SummaryLineOut) -> Decimal:
            return sum(
                (cash[x.account_id] for x in found.lines
                 if x.account_id is not None and line.account_id in (None, x.account_id)
                 and (line.group is None or x.group is line.group)),
                Decimal(),
            )  # fmt: skip

        def line(x: SummaryLineOut) -> Line:
            return _line(x, names, cash_of(x))

        every = [*([found.total] if found.total else []), *found.group_totals, *found.lines]
        data = Summary(
            stated=Stated(
                currency=found.currency, view=found.view, start=None, end=found.end, group=group,
                account=None, returns="nominal and real" if currency == "ILS" else "nominal",
            ),
            total=line(found.total) if found.total else None,
            groups=[line(x) for x in found.group_totals],
            accounts=[line(x) for x in found.lines],
            holdings=[
                Held(account_id=h.account_id, what=_what(h),
                     security=refs[h.security_id] if h.security_id is not None else None,
                     quantity=h.quantity, price=h.price, currency=h.currency, value=h.value,
                     weight=h.weight)
                for h in held.holdings
            ],
            notes=once([
                *page_notes(names, found, currency, "the total"),
                *line_notes(every, names),
                *page_notes(names, held, currency, "the holdings"),
            ]),
        )  # fmt: skip
        accounts = {h.account_id: names.account(h.account_id) for h in held.holdings}
    c = data.stated.currency
    totals = [x for x in (data.total, *data.groups) if x is not None]
    text = answer_text(
        "The portfolio's value, cash and holdings.", data.stated,
        [section("In total", [_line_text(x, c) for x in totals], "no account has a value yet"),
         section("Accounts", [_line_text(x, c) for x in data.accounts]),
         section("Holdings", [_held_text(h, accounts, c) for h in data.holdings])],
        data.notes,
    )  # fmt: skip
    return answer(data, text)
