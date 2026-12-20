"""`get_returns`: returns by calendar year or by security, how bumpy the way was, and what was
gained in money. The figures are those of the returns page's and the home page's routes."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field

from tik.analytics.flows import View
from tik.api.analytics_schemas import (
    ChangeOut,
    MovesOut,
    PeriodOut,
    ReturnOut,
    RiskOut,
    SummaryOut,
)
from tik.api.routes.analytics import returns_figures, summary_figures
from tik.api.schemas import NoteOut
from tik.connector.calling import ToolAnswer, answer
from tik.connector.figures import (
    DEPOSITS,
    Currency,
    End,
    Group,
    OneAccount,
    Paged,
    PageNumber,
    Said,
    Stated,
    Viewed,
    answer_text,
    approximate_notes,
    gain_text,
    once,
    page_notes,
    page_text,
    paged,
    percent,
    plain,
    rate,
    reading,
    section,
    securities,
)
from tik.connector.names import AccountRef, Names, SecurityRef, called, day, named
from tik.connector.summary import called_line, line_notes
from tik.db.enums import PortfolioGroup

ROWS = 50


class Gain(BaseModel):
    """An account, a portfolio group or the total."""

    account: AccountRef | None = Field(description="null for a group or the total")
    group: PortfolioGroup | None = Field(
        description="the account's, or the one a total is of; null for the total of every group"
    )
    valued_to: date | None = Field(
        description="valued only up to this day. Before 1 January of the end's year: no gain"
    )
    change: ChangeOut | None = Field(
        description="null when there is none or it can't be computed." + DEPOSITS
    )


class LeftOut(BaseModel):
    account: AccountRef
    why: Said


class Risk(BaseModel):
    """How bumpy the way was, from whole months of time-weighted returns, so money put in or taken
    out doesn't count. A figure that can't be computed is null, with the reason beside it."""

    start: date | None = Field(description="the first day with money in the period")
    months: int = Field(description="how many whole months the figures are from")
    nominal: MovesOut | None = Field(
        description="volatility and the worst fall, as fractions: 0.05 is 5%"
    )
    real: MovesOut | None = Field(description="the same after Israel's inflation")
    sharpe: float | None = Field(
        description="the Sharpe ratio, a year: how much the returns were above what money earns "
        "without risk (the Bank of Israel's rate in shekels, US treasury bills in dollars), for "
        "each unit of ups and downs. A ratio, not a percentage; the same nominal and real"
    )
    why: Said | None = Field(description="why there are no figures at all")
    no_real: Said | None
    no_sharpe: Said | None
    left_out: list[LeftOut] = Field(
        description="the accounts these figures leave out, though the returns count them: how "
        "they moved from month to month isn't known. Name them with the figures"
    )


class Period(BaseModel):
    """The return of the total, an account or a security, over a calendar year or in all."""

    of: Literal["year", "whole_period"]
    account: AccountRef | None = Field(description="null for the total, or across the accounts")
    security: SecurityRef | None
    start: date
    end: date
    partial: bool = Field(description="a calendar year not covered in full")
    valued_to: date | None = Field(description="valued only up to this day, before the end")
    exact_from: date | None = Field(
        description="its data before this day is estimated from monthly statements"
    )
    held_at_end: bool | None = Field(description="by security: whether it is still held")
    mwr: ReturnOut = Field(
        description="the money-weighted return (XIRR): on the person's money, with when it was "
        "put in and taken out. Rates are fractions: 0.05 is 5%"
    )
    twr: ReturnOut = Field(
        description="the time-weighted return: of the investments, whenever money was put in"
    )
    real_mwr: ReturnOut | None = Field(description="after Israel's inflation")
    real_twr: ReturnOut | None = Field(description="after Israel's inflation")
    inflation: float | None = Field(description="over the same days, as a fraction")
    risk: Risk | None = Field(
        description="volatility, the worst fall and the Sharpe ratio of a whole period. null for "
        "a calendar year, by security when `yearly` is asked for, and when nothing they can "
        "count was held in the period"
    )


class Returns(ToolAnswer):
    stated: Stated
    by: Literal["year", "security"]
    gains: list[Gain] = Field(
        description="by year: what was gained in money from 1 January of the end's year to the "
        "end, whatever the start is. Empty by security"
    )
    returns: list[Period] = Field(
        description="each one's whole period, then its years from the latest"
    )
    page: Paged = Field(description="of `returns`")
    notes: list[Said]


def _gains(found: SummaryOut, names: Names, account_id: int | None) -> list[Gain]:
    lines = [*([found.total] if found.total else []), *found.group_totals, *found.lines]
    return [
        Gain(
            account=names.account(x.account_id) if x.account_id is not None else None,
            group=x.group, valued_to=x.valued_to, change=x.this_year,
        )
        for x in lines
        if account_id is None or x.account_id == account_id
    ]  # fmt: skip


def _ordered(whole: list[PeriodOut], years: list[PeriodOut]) -> list[tuple[bool, PeriodOut]]:
    """The total first, then each account or security as the page has them: its whole period,
    then its years from the latest."""
    scopes = dict.fromkeys((r.account_id, r.security_id) for r in [*whole, *years])
    order = {scope: i for i, scope in enumerate(scopes)}
    if (None, None) in order:
        order[None, None] = -1
    rows = [*((True, r) for r in whole), *((False, r) for r in years)]
    return sorted(
        rows, key=lambda x: (order[x[1].account_id, x[1].security_id], not x[0],
                             -x[1].start.toordinal())
    )  # fmt: skip


def _risk(r: RiskOut, names: Names) -> Risk:
    def said(note: NoteOut) -> Said:
        return Said(code=note.code, text=plain(note.text))

    return Risk(
        start=r.start, months=r.months, nominal=r.nominal, real=r.real, sharpe=r.sharpe,
        why=r.why and said(r.why), no_real=r.no_real and said(r.no_real),
        no_sharpe=r.no_sharpe and said(r.no_sharpe),
        left_out=[LeftOut(account=names.account(x.account_id), why=said(x.why))
                  for x in r.left_out],
    )  # fmt: skip


def _moves_text(m: MovesOut) -> str:
    days = f" from {day(m.peak)} to {day(m.trough)}" if m.peak and m.trough else ""
    return f"volatility {percent(m.volatility)} a year, worst fall {percent(m.fall)}{days}"


def _risk_text(r: Risk, account: AccountRef | None) -> str:
    """The figures, or why there are none. An account left out of its own has only the reason."""
    others = [x for x in r.left_out if x.account != account]
    without = ", ".join(f"{called(x.account)} ({x.why.text})" for x in others)
    if r.nominal is None:
        # With every account left out, the route's reason is the first one's.
        why = r.why if r.why and r.why not in [x.why for x in others] else None
        said = "no risk figures" + (f": {why.text}" if why else "")
        return said + (f"; they can't count {without}" if without else "")
    real = _moves_text(r.real) if r.real else "not available"
    if r.no_real is not None:
        real += f" ({r.no_real.text})"
    sharpe = f"{r.sharpe:z.2f}" if r.sharpe is not None else "not available"
    if r.no_sharpe is not None:
        sharpe += f" ({r.no_sharpe.text})"
    since = f" since {day(r.start)}" if r.start else ""
    return (
        f"risk, from {r.months} whole months{since}: nominal {_moves_text(r.nominal)}; "
        f"real {real}; Sharpe ratio {sharpe}" + (f"; without {without}" if without else "")
    )


def _period_text(p: Period) -> str:
    who = [named(p.security)] if p.security else []
    who += [called(p.account)] if p.account else ([] if p.security else ["Total"])
    years = f"{p.start.year}{' (not a whole year)' if p.partial else ''}"
    said = [f"{' in '.join(who)}, {'whole period' if p.of == 'whole_period' else years}: "
            f"{day(p.start)} to {day(p.end)}"]  # fmt: skip
    if p.valued_to is not None:
        said.append(f"valued only to {day(p.valued_to)}")
    if p.exact_from is not None:
        said.append(f"estimated before {day(p.exact_from)}")
    if p.held_at_end is not None:
        said.append("still held" if p.held_at_end else "no longer held")
    said.append(f"money-weighted: nominal {rate(p.mwr)}; real {rate(p.real_mwr)}")
    said.append(f"time-weighted: nominal {rate(p.twr)}; real {rate(p.real_twr)}")
    if p.inflation is not None:
        said.append(f"inflation {percent(p.inflation)}")
    if p.risk is not None:
        said.append(_risk_text(p.risk, p.account))
    return "; ".join(said)


def get_returns(
    by: Annotated[
        Literal["year", "security"],
        Field(description="year: the total and each account. security: each one held or traded"),
    ] = "year",
    start: Annotated[
        date | None,
        Field(description="the whole period's returns run from this day; null: the beginning"),
    ] = None,
    end: End = None,
    currency: Currency = "ILS",
    view: Viewed = View.NET,
    group: Group = None,
    account_id: OneAccount = None,
    yearly: Annotated[
        bool, Field(description="by security: each calendar year too, not only the whole period")
    ] = False,
    page: PageNumber = 1,
) -> Annotated[CallToolResult, Returns]:
    with reading() as (session, portfolio, names):
        found = returns_figures(
            session, portfolio, by, end, currency, view, group, account_id, start, yearly
        )
        whole, years = found.all_time, found.rows
        if by == "security" and not yearly:  # the route has no years then, only whole periods
            whole, years = years, []
        rows, part = paged(_ordered(whole, years), page, ROWS)
        refs = securities(session, names, (r.security_id for _, r in rows))
        left_out = (
            "the total return, as it can't be computed with the others"
            if by == "year"
            else "every return here: what it holds isn't in its securities' returns"
        )
        notes = page_notes(names, found, currency, left_out)
        gains: list[Gain] = []
        approximate = [found.approximate]
        if by == "year":
            summary = summary_figures(session, portfolio, end, currency, view, group)
            gains = _gains(summary, names, account_id)
            if account_id is None:  # one account's own notes are the route's already
                notes += page_notes(names, summary, currency, "the gains")
                approximate.append(summary.approximate_values)
            lines = [x for x in summary.lines if account_id in (None, x.account_id)]
            notes += line_notes(lines, names)
        data = Returns(
            stated=Stated(
                currency=currency, view=view, start=start, end=found.end, group=group,
                account=names.account(account_id) if account_id is not None else None,
                returns="nominal and real" if currency == "ILS" else "nominal",
            ),
            by=by, gains=gains,
            returns=[
                Period(
                    of="whole_period" if is_whole else "year",
                    account=names.account(r.account_id) if r.account_id is not None else None,
                    security=refs[r.security_id] if r.security_id is not None else None,
                    start=r.start, end=r.end, partial=r.partial,
                    valued_to=r.valued_to, exact_from=r.exact_from, held_at_end=r.held_at_end,
                    mwr=r.mwr, twr=r.twr, real_mwr=r.real_mwr, real_twr=r.real_twr,
                    inflation=r.inflation, risk=r.risk and _risk(r.risk, names),
                )
                for is_whole, r in rows
            ],
            page=part, notes=[*once(notes), *approximate_notes(*approximate)],
        )  # fmt: skip
    gained = [
        f"{called_line(g.account, g.group)}: "
        + gain_text(g.change, g.valued_to, found.end, currency, view)
        for g in data.gains
    ]
    before = " Returns by security are before the accounts' own fees." if by == "security" else ""
    if by == "security" and yearly:
        before += " For their risk figures, ask without `yearly`."
    text = answer_text(
        f"The portfolio's returns by {by}.{before}", data.stated,
        [section(f"Gained in {found.end.year}", gained) if by == "year" else "",
         section("Returns", [_period_text(p) for p in data.returns]),
         page_text(data.page, "returns")],
        data.notes,
    )  # fmt: skip
    return answer(data, text)
