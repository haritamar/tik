"""`get_costs`: what the investments cost, by year and by account. The figures are those of the
costs page's route."""

from __future__ import annotations

from typing import Annotated

from mcp_types import CallToolResult
from pydantic import BaseModel, Field

from tik.api.analytics_schemas import CostsOut, CostSumOut, YearCostsOut
from tik.api.routes.analytics import costs_figures
from tik.connector.calling import answer
from tik.connector.figures import (
    Currency,
    End,
    Group,
    OneAccount,
    Paged,
    PageNumber,
    Said,
    Stated,
    answer_text,
    approximate_notes,
    money,
    page_notes,
    page_text,
    paged,
    percent,
    reading,
    section,
    securities,
    words,
)
from tik.connector.names import AccountRef, SecurityRef, called, day, named

ROWS = 20


class AllCosts(BaseModel):
    stated: Stated
    this_year: CostSumOut | None = Field(description="from 1 January to the end")
    same_days_last_year: CostSumOut | None = Field(
        description="the accounts of `this_year`, over the same days a year earlier"
    )
    all_time: CostSumOut | None
    years: list[YearCostsOut] = Field(description="each calendar year, every account together")
    by_account: list[YearCostsOut] = Field(
        description="each account's calendar years, from the latest"
    )
    page: Paged = Field(description="of `by_account`")
    accounts: list[AccountRef] = Field(description="the accounts whose ids are above")
    securities: list[SecurityRef] = Field(description="the securities whose ids are above")
    notes: list[Said]


KINDS = (
    ("trading", "trading"),
    ("account_fees", "account fees"),
    ("crypto", "crypto trading"),
    ("property_costs", "properties' running costs"),
    ("mortgage_interest", "mortgage interest"),
    ("mortgage_fees", "mortgage fees"),
)


def _ids(securities: list[int]) -> str:
    """By id only: the same funds are in most of the rows, and are named once below them."""
    return f"securit{'y' if len(securities) == 1 else 'ies'} {', '.join(map(str, securities))}"


def _text(
    c: CostSumOut | YearCostsOut, title: str, currency: str, accounts: dict[int, AccountRef]
) -> str:
    least = "at least " if c.total_is_minimum else ""
    said = [f"{title}, {day(c.start)} to {day(c.end)}: {least}{money(c.total, currency)}"]
    if c.share is not None:
        said.append(f"{least}{percent(c.share)} of the average value, not annualized")
    else:
        said.append("its share of the average value isn't available")
    if isinstance(c, YearCostsOut) and c.average_value is not None:
        said.append(f"average value {money(c.average_value, currency)}")
    if isinstance(c, CostSumOut) and c.pace is not None:
        share = f" ({percent(c.pace_share)} of the average value)" if c.pace_share else ""
        said.append(f"at this pace {least}{money(c.pace, currency)} in a year{share}")
    for field, name in KINDS:
        if amount := getattr(c, field):
            said.append(f"{name} {money(amount, currency)}")
    if c.mortgage_partial:
        said.append(
            "some of the mortgage interest of these days isn't known, so it is at least this much"
            if c.mortgage_interest
            else "the mortgage interest of these days isn't known yet"
        )
    if c.property_costs_by_item:
        items = (f"{words(x.item)} {money(x.amount, currency)}" for x in c.property_costs_by_item)
        said.append("of a property's: " + ", ".join(items))
    if c.fund_fees is None:
        said.append("fees inside the funds' prices couldn't be counted")
    else:
        share = (
            f" ({percent(c.fund_fees_share)} of the average value)"
            if c.fund_fees_share is not None
            else ""
        )
        some = "at least " if c.fund_fees_state == "minimum" else ""
        said.append(
            f"estimated fees inside the funds' prices {some}{money(c.fund_fees, currency)}{share}"
        )
    if c.accounts_left_out:
        left = ", ".join(called(accounts[i]) for i in c.accounts_left_out)
        said.append(f"not known, or not for all of these days, for {left}")
    if c.funds_without_fee:
        said.append(f"no fee is known for {_ids(c.funds_without_fee)}")
    if c.funds_unvalued:
        said.append(f"couldn't be valued on some days: {_ids(c.funds_unvalued)}")
    return "; ".join(said)


def _periods(found: CostsOut) -> list[tuple[str, CostSumOut]]:
    named_periods = [("This year", found.to_date),
                     ("The same days last year", found.same_period_last_year),
                     ("All time", found.all_time)]  # fmt: skip
    return [(title, c) for title, c in named_periods if c is not None]


def get_costs(
    end: End = None,
    currency: Currency = "ILS",
    group: Group = None,
    account_id: OneAccount = None,
    page: PageNumber = 1,
) -> Annotated[CallToolResult, AllCosts]:
    with reading() as (session, portfolio, names):
        found = costs_figures(session, portfolio, end, currency, group, account_id)
        rows, part = paged(sorted(found.rows, key=lambda r: -r.year), page, ROWS)
        periods = _periods(found)
        shown: list[CostSumOut | YearCostsOut] = [c for _, c in periods]
        shown += [*found.totals, *rows]
        ids = {i for c in shown for i in c.accounts_left_out}
        ids |= {r.account_id for r in rows if r.account_id is not None}
        accounts = {i: names.account(i) for i in sorted(ids)}
        refs = securities(
            session, names, (i for c in shown for i in (*c.funds_without_fee, *c.funds_unvalued))
        )
        data = AllCosts(
            stated=Stated(
                currency=found.currency, view=None, start=None, end=found.end, group=group,
                account=names.account(account_id) if account_id is not None else None,
                returns=None,
            ),
            this_year=found.to_date, same_days_last_year=found.same_period_last_year,
            all_time=found.all_time, years=found.totals, by_account=rows, page=part,
            accounts=list(accounts.values()), securities=list(refs.values()),
            notes=[*page_notes(names, found, currency, "every figure here"),
                   *approximate_notes(found.approximate)],
        )  # fmt: skip
    c = data.stated.currency

    def text(x: CostSumOut | YearCostsOut, title: str) -> str:
        return _text(x, title, c, accounts)

    return answer(data, answer_text(
        "What the portfolio costs. Taxes aren't among the costs: get_returns with the view "
        "pre_tax shows returns before tax, and list_transactions the tax of each row.",
        data.stated,
        [section("In all", [text(x, title) for title, x in periods]),
         section("By year", [text(x, str(x.year)) for x in data.years]),
         section("By account and year", [
             text(x, f"{called(accounts[x.account_id])} {x.year}")
             for x in data.by_account if x.account_id is not None
         ]),
         page_text(data.page, "rows by account"),
         section("The securities named by id above", [named(s) for s in data.securities])
         if data.securities else ""],
        data.notes,
    ))  # fmt: skip
