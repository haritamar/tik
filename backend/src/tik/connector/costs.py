"""`get_costs`: what the investments cost, by year and by account. The figures are those of the
costs page's route."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated, Any

from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from tik.api.analytics_schemas import (
    CostSumOut,
    SumFiguresOut,
    YearCostsOut,
    YearFiguresOut,
)
from tik.api.routes.analytics import costs_figures
from tik.connector.calling import ToolAnswer, answer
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
from tik.connector.names import AccountRef, Names, SecurityRef, called, day

ROWS = 20

_WITHOUT_FEE = Field(
    description="how many funds were held on a day of this period with no fee figure that day: "
    "`funds_not_counted` names them"
)
_UNVALUED = Field(
    description="how many funds were held on a day of this period that couldn't be valued: "
    "`funds_not_counted` names them"
)


class PeriodCosts(SumFiguresOut):
    """Costs over a period of the whole scope."""

    funds_without_fee: int = _WITHOUT_FEE
    funds_unvalued: int = _UNVALUED


class YearCosts(YearFiguresOut):
    funds_without_fee: int = _WITHOUT_FEE
    funds_unvalued: int = _UNVALUED


class FundRef(BaseModel):
    """A fund, shorter than a `SecurityRef`: there may be hundreds in one answer."""

    id: int
    name: str
    known_by: str | None = Field(
        description="what finds it elsewhere: its ISIN, else its bank number, else its ticker"
    )


class FundsNotCounted(BaseModel):
    """Funds whose fees are missing from the same years' figures. Each fund is named once in the
    answer: naming them in every period would make it too long for an assistant."""

    no_fee_in: str | None = Field(
        description="the calendar years in which no fee was known for them on some day they were "
        "held, such as 2019, 2021-2026. null: none"
    )
    unvalued_in: str | None = Field(
        description="the calendar years in which they couldn't be valued on some day they were held"
    )
    funds: list[FundRef]


class AllCosts(ToolAnswer):
    stated: Stated
    this_year: PeriodCosts | None = Field(description="from 1 January to the end")
    same_days_last_year: PeriodCosts | None = Field(
        description="the accounts of `this_year`, over the same days a year earlier. Which "
        "funds it counts as without a fee: ask with that day as `end`"
    )
    all_time: PeriodCosts | None
    years: list[YearCosts] = Field(description="each calendar year, every account together")
    by_account: list[YearCosts] = Field(
        description="each account's calendar years, from the latest"
    )
    page: Paged = Field(description="of `by_account`")
    accounts: list[AccountRef] = Field(description="the accounts whose ids are above")
    funds_not_counted: list[FundsNotCounted] = Field(
        description="every fund whose fees are missing from a figure of any year, on every page. "
        "For the funds of one account, ask with its `account_id`"
    )
    notes: list[Said]


KINDS = (
    ("trading", "trading"),
    ("account_fees", "account fees"),
    ("crypto", "crypto trading"),
    ("property_costs", "properties' running costs"),
    ("mortgage_interest", "mortgage interest"),
    ("mortgage_fees", "mortgage fees"),
)


def _counted_period(c: CostSumOut) -> PeriodCosts:
    return PeriodCosts(**_counts(c))


def _counted_year(c: YearCostsOut) -> YearCosts:
    return YearCosts(**_counts(c))


def _counts(c: CostSumOut | YearCostsOut) -> dict[str, Any]:
    return {**dict(c), "funds_without_fee": len(c.funds_without_fee),
            "funds_unvalued": len(c.funds_unvalued)}  # fmt: skip


def _years(years: Iterable[int]) -> str | None:
    """Years in a row as one range: "2019, 2021-2026"."""
    runs: list[list[int]] = []
    for year in sorted(years):
        if runs and year == runs[-1][1] + 1:
            runs[-1][1] = year
        else:
            runs.append([year, year])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs) or None


def _known_by(s: SecurityRef) -> str | None:
    """The ISIN first: the number may be a broker's own, which finds nothing elsewhere."""
    if s.isin:
        return f"ISIN {s.isin}"
    if s.tase_number:
        return f"number {s.tase_number}"
    return f"ticker {s.ticker}" if s.ticker else None


def _not_counted(
    session: Session, names: Names, totals: list[YearCostsOut]
) -> list[FundsNotCounted]:
    """From the whole scope's years: every other figure is of the same days, or of fewer."""
    ids = {i for y in totals for i in (*y.funds_without_fee, *y.funds_unvalued)}
    refs = securities(session, names, ids)
    groups: dict[tuple[str | None, str | None], list[FundRef]] = {}
    for i in sorted(ids):
        s = refs[i]
        when = (_years(y.year for y in totals if i in y.funds_without_fee),
                _years(y.year for y in totals if i in y.funds_unvalued))  # fmt: skip
        groups.setdefault(when, []).append(FundRef(id=i, name=s.name, known_by=_known_by(s)))
    return [FundsNotCounted(no_fee_in=no_fee, unvalued_in=unvalued, funds=funds)
            for (no_fee, unvalued), funds in groups.items()]  # fmt: skip


def _group_text(g: FundsNotCounted) -> str:
    said = [f"no fee known on some days of {g.no_fee_in}"] if g.no_fee_in else []
    if g.unvalued_in:
        said.append(f"not valued on some days of {g.unvalued_in}")
    funds = (
        f"{f.name} (security {f.id}{f', {f.known_by}' if f.known_by else ''})" for f in g.funds
    )
    return f"{' and '.join(said)}: {'; '.join(funds)}"


def _funds(count: int) -> str:
    return f"{count} fund{'' if count == 1 else 's'}"


def _text(
    c: PeriodCosts | YearCosts, title: str, currency: str, accounts: dict[int, AccountRef]
) -> str:
    least = "at least " if c.total_is_minimum else ""
    said = [f"{title}, {day(c.start)} to {day(c.end)}: {least}{money(c.total, currency)}"]
    if c.share is not None:
        said.append(f"{least}{percent(c.share)} of the average value, not annualized")
    else:
        said.append("its share of the average value isn't available")
    if isinstance(c, YearCosts) and c.average_value is not None:
        said.append(f"average value {money(c.average_value, currency)}")
    if isinstance(c, PeriodCosts) and c.pace is not None:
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
        said.append(f"no fee is known for {_funds(c.funds_without_fee)}")
    if c.funds_unvalued:
        said.append(f"{_funds(c.funds_unvalued)} couldn't be valued on some days")
    return "; ".join(said)


def _periods(data: AllCosts) -> list[tuple[str, PeriodCosts]]:
    named_periods = [("This year", data.this_year),
                     ("The same days last year", data.same_days_last_year),
                     ("All time", data.all_time)]  # fmt: skip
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
        periods = (found.to_date, found.same_period_last_year, found.all_time)
        ids = {i for c in (*periods, *found.totals, *rows) if c for i in c.accounts_left_out}
        ids |= {r.account_id for r in rows if r.account_id is not None}
        accounts = {i: names.account(i) for i in sorted(ids)}
        data = AllCosts(
            stated=Stated(
                currency=found.currency, view=None, start=None, end=found.end, group=group,
                account=names.account(account_id) if account_id is not None else None,
                returns=None,
            ),
            this_year=_counted_period(found.to_date) if found.to_date else None,
            same_days_last_year=_counted_period(found.same_period_last_year)
            if found.same_period_last_year else None,
            all_time=_counted_period(found.all_time) if found.all_time else None,
            years=[_counted_year(y) for y in found.totals],
            by_account=[_counted_year(r) for r in rows], page=part,
            accounts=list(accounts.values()),
            funds_not_counted=_not_counted(session, names, found.totals),
            notes=[*page_notes(names, found, currency, "every figure here"),
                   *approximate_notes(found.approximate)],
        )  # fmt: skip
    c = data.stated.currency

    def text(x: PeriodCosts | YearCosts, title: str) -> str:
        return _text(x, title, c, accounts)

    return answer(data, answer_text(
        "What the portfolio costs. Taxes aren't among the costs: get_returns with the view "
        "pre_tax shows returns before tax, and list_transactions the tax of each row.",
        data.stated,
        [section("In all", [text(x, title) for title, x in _periods(data)]),
         section("By year", [text(x, str(x.year)) for x in data.years]),
         section("By account and year", [
             text(x, f"{called(accounts[x.account_id])} {x.year}")
             for x in data.by_account if x.account_id is not None
         ]),
         page_text(data.page, "rows by account"),
         section("The funds whose fees aren't counted in full, with the years (for one account's, "
                 "ask with its account_id)", [_group_text(g) for g in data.funds_not_counted])
         if data.funds_not_counted else ""],
        data.notes,
    ))  # fmt: skip
