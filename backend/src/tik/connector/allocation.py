"""`get_allocation`: what the value is made of, by class, currency, region, style, manager, account
and the portfolio's own tags. The figures are those of the allocation page's route; the tags' values
are those of the returns page's."""

from __future__ import annotations

from typing import Annotated, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy import select

from tik.analytics.flows import View
from tik.api.analytics_schemas import (
    AllocationOut,
    ClassSliceOut,
    ConcentrationOut,
    CurrencyExposureSliceOut,
    DimSliceOut,
    SliceOut,
    StockShareOut,
    TagReturnOut,
)
from tik.api.routes.analytics import allocation_figures, returns_figures
from tik.api.schemas import Money
from tik.connector.calling import ToolAnswer, answer
from tik.connector.figures import (
    Currency,
    End,
    Group,
    OneAccount,
    Said,
    Stated,
    answer_text,
    approximate_notes,
    money,
    once,
    page_notes,
    percent,
    reading,
    section,
    securities,
    words,
)
from tik.connector.names import AccountRef, SecurityRef, called, named
from tik.db.models import PortfolioTag


class TagValue(BaseModel):
    kind: Literal["tag", "untagged", "property", "cash"] = Field(
        description="tag: one of the portfolio's own. untagged: securities in no tag. property: "
        "the properties. cash: what the securities leave of the value: cash, managed funds' "
        "balances and fees"
    )
    name: str = Field(description="the tag's; empty for the other rows")
    value: Money
    security_ids: list[int] = Field(description="a tag's securities, held or once traded")


class Allocation(ToolAnswer):
    stated: Stated
    total: Money = Field(description="net worth: exposure plus loans")
    exposure: Money = Field(
        description="what is held, without loans. Every share below is a fraction of it"
    )
    margin: Money = Field(
        description="the loans: cash below zero and mortgages, zero or below zero"
    )
    mortgages: Money = Field(description="the part of `margin` owed on properties")
    stocks: StockShareOut
    by_class: list[ClassSliceOut]
    by_currency: list[SliceOut] = Field(description="the currency each holding is quoted in")
    by_currency_exposure: list[CurrencyExposureSliceOut] = Field(
        description="the currency the money is really exposed to, looking through funds"
    )
    by_region: list[DimSliceOut]
    by_style: list[DimSliceOut]
    by_manager: list[DimSliceOut]
    by_account: list[SliceOut]
    by_tag: list[TagValue] = Field(description="empty when the portfolio has no tags")
    tags_overlap: bool = Field(
        description="a security has more than one tag, so `by_tag` counts it more than once"
    )
    concentration: ConcentrationOut
    accounts: list[AccountRef] = Field(description="the accounts whose ids are above")
    securities: list[SecurityRef] = Field(description="the securities whose ids are above")
    notes: list[Said]


def _of(share: float | None) -> str:
    return f", {percent(share)}" if share is not None else ""


def _tag(t: TagReturnOut) -> TagValue:
    ids = t.security_ids if t.kind == "tag" else []
    return TagValue(kind=t.kind, name=t.name, value=t.value, security_ids=ids)


OTHER_TAGS = {"untagged": "Securities in no tag", "property": "Properties",
              "cash": "What the securities leave: cash, managed funds' balances, fees"}  # fmt: skip


def _guaranteed(s: ClassSliceOut, currency: str) -> str:
    if not s.guaranteed_value:
        return ""
    return (
        f", of which designated (guaranteed) bonds {money(s.guaranteed_value, currency)}"
        f"{_of(s.guaranteed_share)}"
    )


def _parts(
    found: AllocationOut, tags: list[TagValue], overlap: bool, accounts: dict[int, AccountRef],
    refs: dict[int, SecurityRef],
) -> list[str]:  # fmt: skip
    c = found.currency
    stocks = found.stocks

    def name(s: DimSliceOut) -> str:
        if s.security_id is not None:
            return named(refs[s.security_id])
        return s.name or words(s.key.removeprefix("institution:"))

    def dims(rows: list[DimSliceOut]) -> list[str]:
        return [f"{name(s)}: {money(s.value, c)}{_of(s.share)}" for s in rows]

    def estimated(yes: bool) -> str:
        return ", estimated" if yes else ""

    def account(s: SliceOut) -> str:
        part = f", {percent(s.stock_share)} in stocks" if s.stock_share is not None else ""
        known = (
            f" ({percent(s.stock_coverage)} of it has a figure)"
            if s.stock_coverage is not None
            else ""
        )
        of = called(accounts[int(s.key)])
        return f"{of}: {money(s.value, c)}{_of(s.share)}{part}{known}"

    def tag(t: TagValue) -> str:
        held = ", ".join(named(refs[i]) for i in t.security_ids)
        title = f'Tag "{t.name}"' if t.kind == "tag" else OTHER_TAGS[t.kind]
        return f"{title}: {money(t.value, c)}" + (f"; {held}" if held else "")

    top = found.concentration
    lines = []
    for x in top.lines:
        if x.security_id is not None:
            of = named(refs[x.security_id])
        elif x.account_id is not None:
            of = called(accounts[x.account_id])
        else:
            of = f"funds of {x.manager or x.key}"
        over = ", above a quarter of what is held" if x.key in top.over else ""
        lines.append(f"{of}: {money(x.value, c)}{_of(x.share)}{over}")
    lines.append(
        f"Diversified funds: {money(top.diversified.value, c)}{_of(top.diversified.share)}"
    )
    lines.append(f"Cash: {money(top.cash.value, c)}{_of(top.cash.share)}")
    for share, count in ((top.top5_share, 5), (top.top10_share, 10)):
        if share is not None:
            lines.append(f"The {count} largest together: {percent(share)}")
    held = [f"Net worth: {money(found.total, c)}",
            f"Held, without loans: {money(found.exposure, c)}",
            f"Loans: {money(found.margin, c)}, of which mortgages "
            f"{money(found.mortgages, c)}"]  # fmt: skip
    if stocks.share is None:
        held.append("In stocks: no figure")
    else:
        known = f" ({percent(stocks.coverage)} of it has a figure)" if stocks.coverage else ""
        held.append(f"In stocks: {percent(stocks.share)}{known}")
    title = "By the portfolio's own tags"
    if overlap:
        title += " (a security with more than one tag counts in each, so they don't add up)"
    return [
        section("In all", held),
        section("By class", [
            f"{words(s.key)}: {money(s.value, c)}{_of(s.share)}{estimated(s.estimated)}"
            f"{_guaranteed(s, c)}" for s in found.by_class
        ]),
        section("By the currency it is quoted in",
                [f"{s.key}: {money(s.value, c)}{_of(s.share)}" for s in found.by_currency]),
        section("By the currency it is exposed to", [
            f"{s.key}: {money(s.value, c)}{_of(s.share)}{estimated(s.estimated)}"
            for s in found.by_currency_exposure
        ]),
        section("By region", dims(found.by_region)),
        section("By style", dims(found.by_style)),
        section("By manager", dims(found.by_manager)),
        section("By account", [account(s) for s in found.by_account]),
        section(title, [tag(t) for t in tags], "the portfolio has no tags"),
        section("The largest", lines),
    ]  # fmt: skip


def get_allocation(
    day: End = None, currency: Currency = "ILS", group: Group = None, account_id: OneAccount = None
) -> Annotated[CallToolResult, Allocation]:
    with reading() as (session, portfolio, names):
        found = allocation_figures(session, portfolio, day, currency, group, account_id)
        notes = page_notes(names, found, currency, "every figure here")
        tags, overlap = [], False
        approximate = [found.approximate]
        tagged = select(PortfolioTag.id).where(PortfolioTag.portfolio_id == portfolio.id).limit(1)
        if session.scalar(tagged) is not None:
            of_tags = returns_figures(
                session, portfolio, "tag", found.day, currency, View.NET, group, account_id, None,
                False,
            )  # fmt: skip
            tags, overlap = [_tag(t) for t in of_tags.tags], of_tags.overlap
            notes += page_notes(names, of_tags, currency, "the tags", values_only=True)
            approximate.append([a for a in of_tags.approximate if a.in_value])
        slices = [*found.by_region, *found.by_style, *found.by_manager]
        refs = securities(session, names, [
            *(s.security_id for s in slices),
            *(x.security_id for x in found.concentration.lines),
            *(i for t in tags for i in t.security_ids),
        ])  # fmt: skip
        ids = {int(s.key) for s in found.by_account}
        ids |= {x.account_id for x in found.concentration.lines if x.account_id is not None}
        accounts = {i: names.account(i) for i in sorted(ids)}
        data = Allocation(
            stated=Stated(
                currency=found.currency, view=None, start=found.day, end=found.day, group=group,
                account=names.account(account_id) if account_id is not None else None,
                returns=None,
            ),
            total=found.total, exposure=found.exposure, margin=found.margin,
            mortgages=found.mortgages, stocks=found.stocks, by_class=found.by_class,
            by_currency=found.by_currency, by_currency_exposure=found.by_currency_exposure,
            by_region=found.by_region, by_style=found.by_style, by_manager=found.by_manager,
            by_account=found.by_account, by_tag=tags, tags_overlap=overlap,
            concentration=found.concentration, accounts=list(accounts.values()),
            securities=list(refs.values()), notes=[*once(notes), *approximate_notes(*approximate)],
        )  # fmt: skip
    parts = _parts(found, tags, overlap, accounts, refs)
    title = "What the portfolio's value is made of on a day."
    return answer(data, answer_text(title, data.stated, parts, data.notes))
