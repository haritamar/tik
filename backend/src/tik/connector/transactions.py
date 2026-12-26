"""`list_transactions`: the portfolio's transactions, a page at a time, with the totals of every one
that matches. They are those of the transactions page's route."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field

from tik.api.routes.transactions import ILS, MAX_SEARCH, transactions_page
from tik.api.schemas import (
    GroupCrossingOut,
    Id,
    Money,
    TransactionOut,
    TransactionPage,
    TransactionTotals,
)
from tik.connector.calling import ToolAnswer, answer, settings
from tik.connector.figures import (
    OneAccount,
    Paged,
    PageNumber,
    Said,
    Stated,
    answer_text,
    money,
    page_text,
    reading,
    section,
    securities,
    words,
)
from tik.connector.names import AccountRef, SecurityRef, called, day, named
from tik.db.enums import CostKind, PaidBy, PriceUnit, PropertyItem, TransactionType
from tik.text import strip_nul

ROWS = 50


class Row(BaseModel):
    id: int
    account: AccountRef
    security: SecurityRef | None
    value_date: date
    trade_date: date | None
    type: TransactionType
    property_item: PropertyItem | None = Field(description="what a property's row is")
    raw_action: str = Field(description="the action, in the report's words")
    raw_description: str | None
    quantity: Money | None
    price: Money | None
    price_unit: PriceUnit | None
    currency: str = Field(
        description="of the amount, the fees and the tax, and of the price unless it is in agorot"
    )
    amount: Money = Field(description="below zero: paid")
    amount_ils: Money | None = Field(
        description="the amount in shekels: the report's, else at the day's rate"
    )
    fx_rate: Money | None
    commission: Money
    custody_fee: Money
    tax_il: Money
    tax_foreign: Money
    external: bool = Field(description="money or units into or out of the account")
    direction: Literal["in", "out"] | None = Field(
        description="of an external row: into or out of the portfolio"
    )
    flow_ils: Money | None = Field(description="what an external row moved, in shekels")
    paired: bool = Field(
        description="one side of a transfer between the portfolio's own accounts: the two cancel "
        "out in the totals when both match"
    )
    crosses_groups: GroupCrossingOut | None
    manual: bool = Field(description="typed by hand, and in no official report")
    corrected: bool = Field(description="typed as a correction of what a report left out")
    estimate: Literal["unreported", "track"] | None = Field(
        description="a row tik estimated: for a period no report covers, or from a pension's track"
    )
    typed: bool = Field(
        False,
        description="a cost of buying or a payment of the price typed in the property's "
        "form, from no file",
    )
    cost_kind: CostKind | None = Field(None, description="of such a cost: what it was for")
    paid_by: PaidBy | None = Field(
        None, description="of a payment of a property's price: the owner, or the mortgage (then "
        "it is no money of the owner's put in)"
    )  # fmt: skip
    counts_on: date | None = Field(
        None, description="of a cost of buying or a payment of the price from before the purchase: "
        "the purchase day, on which figures count it, but for the money-weighted return since the "
        "start, which goes by the day it was paid, as this row's shekel amounts do. `date_from` "
        "and `date_to` go by `value_date`, the day it was paid"
    )  # fmt: skip
    file_name: str | None
    notes: str | None


class Transactions(ToolAnswer):
    stated: Stated
    transactions: list[Row]
    page: Paged
    totals: TransactionTotals = Field(
        description="in shekels, over every match and not only this page"
    )
    notes: list[Said]


def _notes(t: TransactionTotals) -> list[Said]:
    found = []
    if t.unvalued:
        found.append(Said(
            code="unvalued", text=f"Of the matching rows, {t.unvalued} can't be valued, as a rate "
            "or a price is missing, so the totals leave them out.",
        ))  # fmt: skip
    if t.approximate:
        found.append(Said(
            code="approximate", text=f"Of the matching rows, {t.approximate} are valued in the "
            "totals at an approximate exchange rate or price.",
        ))  # fmt: skip
    return found


def _row(t: TransactionOut, account: AccountRef, security: SecurityRef | None) -> Row:
    same = {name: getattr(t, name) for name in Row.model_fields if name in type(t).model_fields}
    return Row.model_validate(
        {**same, "account": account, "security": security, "amount": t.amount_ccy,
         "amount_ils": t.amount_in_ils}
    )  # fmt: skip


def _row_text(r: Row) -> str:
    kind = words(r.property_item or r.type).lower()
    said = [f"{day(r.value_date)}, {called(r.account)}: {kind}, {r.amount:f} {r.currency}"]
    if r.security is not None:
        said.append(named(r.security))
    if r.quantity is not None:
        unit = "agorot" if r.price_unit is PriceUnit.AGOROT else r.currency
        price = f" at {r.price:f} {unit}" if r.price is not None else ""
        said.append(f"{r.quantity:f} units{price}")
    if r.trade_date is not None and r.trade_date != r.value_date:
        said.append(f"traded on {day(r.trade_date)}")
    if r.amount_ils is not None and r.currency != ILS:
        said.append(f"{money(r.amount_ils, ILS)}")
    if r.fx_rate is not None:
        said.append(f"at a rate of {r.fx_rate:f}")
    for amount, name in ((r.commission, "commission"), (r.custody_fee, "custody fee"),
                         (r.tax_il, "tax in Israel"), (r.tax_foreign, "tax abroad")):  # fmt: skip
        if amount:
            said.append(f"{name} {amount:f} {r.currency}")
    if r.external:
        way = "out of" if r.direction == "out" else "into" if r.direction == "in" else "across"
        flow = f", {money(r.flow_ils, ILS)}" if r.flow_ils is not None else ""
        said.append(f"{way} the portfolio{flow}")
    if r.paired:
        said.append("one side of a transfer between the person's own accounts")
    if r.crosses_groups is not None:
        x = r.crosses_groups
        said.append(f"from group {words(x.from_group)} to group {words(x.to_group)}")
    said.append(f'in the report\'s words "{r.raw_action}"')
    if r.raw_description:
        said.append(f'"{r.raw_description}"')
    if r.corrected:
        said.append("a correction typed by hand")
    elif r.manual:
        said.append("typed by hand, in no official report")
    if r.estimate is not None:
        said.append("estimated by tik " + (
            "for a period no report covers" if r.estimate == "unreported"
            else "from the pension's track"))  # fmt: skip
    if r.paid_by is not None:
        said.append(f"a payment of the price paid by the {words(r.paid_by).lower()}")
        if r.typed:
            said.append("typed in the property's form")
    elif r.typed:
        kind = f" ({words(r.cost_kind).lower()})" if r.cost_kind is not None else ""
        said.append(f"a cost of buying typed in the property's form{kind}")
    if r.counts_on is not None:
        said.append(f"paid before the purchase, and counts on its day, {day(r.counts_on)}")
    if r.file_name:
        said.append(f"from the file {r.file_name}")
    if r.notes:
        said.append(f"notes: {r.notes}")
    return f"{'; '.join(said)} (transaction {r.id})"


def _totals_text(t: TransactionTotals) -> str:
    return (
        f"Totals over every match, in shekels: {money(t.into, ILS)} into the portfolio, "
        f"{money(t.out_of, ILS)} out of it, {money(t.costs, ILS)} in commissions and fees."
    )


def list_transactions(
    account_id: OneAccount = None,
    security_id: Annotated[
        Id | None, Field(description="one security only, by its id in another answer")
    ] = None,
    types: Annotated[
        list[TransactionType] | None,
        Field(description="only these types. A property's rows have kinds of their own instead"),
    ] = None,
    property_items: Annotated[
        list[PropertyItem] | None, Field(description="only a property's rows of these kinds")
    ] = None,
    date_from: Annotated[date | None, Field(description="null: from the first")] = None,
    date_to: Annotated[date | None, Field(description="null: to the latest")] = None,
    search: Annotated[
        str | None,
        Field(
            max_length=MAX_SEARCH,
            description="words in the action, the description, the notes, or a security's or an "
            "account's name",
        ),
    ] = None,
    external: Annotated[
        bool | None,
        Field(
            description="true: only money or units into or out of an account. false: only the rest"
        ),
    ] = None,
    order: Annotated[Literal["desc", "asc"], Field(description="desc: the latest first")] = "desc",
    page: PageNumber = 1,
) -> Annotated[CallToolResult, Transactions]:
    with reading() as (session, portfolio, names):
        found: TransactionPage = transactions_page(
            session, settings().db_url, portfolio, account_id, security_id, types, property_items,
            date_from, date_to, strip_nul(search) if search else None, external, order, page, ROWS,
        )  # fmt: skip
        refs = securities(session, names, (t.security_id for t in found.items))
        data = Transactions(
            stated=Stated(
                currency=ILS, view=None, start=date_from, end=date_to,
                group=None, returns=None,
                account=names.account(account_id) if account_id is not None else None,
            ),
            transactions=[
                _row(t, names.account(t.account_id),
                     refs[t.security_id] if t.security_id is not None else None)
                for t in found.items
            ],
            page=Paged(
                page=found.page, page_size=found.page_size, matching=found.total,
                more=found.page * found.page_size < found.total,
            ),
            totals=found.totals, notes=_notes(found.totals),
        )  # fmt: skip
    return answer(data, answer_text(
        "The portfolio's transactions. Each row's amounts are in its own currency.", data.stated,
        [section("Transactions", [_row_text(r) for r in data.transactions]),
         page_text(data.page, "transactions"), _totals_text(data.totals)],
        data.notes,
    ))  # fmt: skip
