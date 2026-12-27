"""Value, returns, costs and allocation for the portfolio, a portfolio group or one account. Reads
stored data only: market data comes from the refresh job, never from a request."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from sqlalchemy.orm import Session

from tik.analytics import classification as cls
from tik.analytics.allocation import (
    StockShare,
    allocation,
    classify_holdings,
    currency_exposure,
    stock_figures,
    stock_share,
)
from tik.analytics.costs import (
    Costs,
    FundFeeState,
    LeftOut,
    Window,
    YearCosts,
    a_year_earlier,
    account_costs,
    average_value,
    costs_in,
    left_out_by,
    left_out_entry,
    same_day,
    scope_years,
    unknown_after,
    windows,
)
from tik.analytics.early import with_early
from tik.analytics.flows import (
    AccountData,
    AnalyticsError,
    View,
    begins,
    cash_in_transit,
    incomplete,
    position_value,
)
from tik.analytics.fund_metadata import FundFacts
from tik.analytics.known import (
    Holding,
    Outdated,
    checked,
    fit_homes,
    has_begun,
    history_notes,
    late_history,
    outdated,
    settle,
    since,
    values_rest_on,
    without_history,
)
from tik.analytics.market import ApproximateKey, Market, MarketError
from tik.analytics.periods import (
    Change,
    PeriodReturn,
    by_tag,
    by_year,
    change,
    held_securities,
    period_return,
)
from tik.analytics.property_value import property_estimates
from tik.analytics.report import Line, portfolio_report
from tik.analytics.returns import Return
from tik.analytics.risk import Risk, period_risk
from tik.analytics.series import Freq, Point, value_series
from tik.analytics.tags import tag_groups
from tik.api.analytics_schemas import (
    AllocationOut,
    ApproximateOut,
    BucketOut,
    ChangeOut,
    ClassSliceOut,
    ConcentrationLineOut,
    ConcentrationOut,
    CostsOut,
    CostSumOut,
    CurrencyExposureSliceOut,
    DimSliceOut,
    EstimatedHistoryOut,
    EstimateOut,
    HoldingClassPartOut,
    HoldingOut,
    OutdatedOut,
    PeriodOut,
    PointOut,
    PropertyCostOut,
    PropertyEstimateOut,
    ReturnOut,
    ReturnsOut,
    RiskOut,
    SeriesOut,
    SliceOut,
    StockShareOut,
    SummaryLineOut,
    SummaryOut,
    TagReturnOut,
    YearCostsOut,
)
from tik.api.deps import PortfolioDep, SessionDep
from tik.api.errors import ApiError, not_found
from tik.api.figures_cache import cached
from tik.api.schemas import Id, ManagerOut
from tik.db.enums import PortfolioGroup, PropertyItem
from tik.db.models import Account, Portfolio, Security, portfolio_accounts
from tik.notes import Note, note_of
from tik.reconcile.track_estimate import TrackEstimate

router = APIRouter(prefix="/analytics", tags=["analytics"])

Currency = Annotated[str, Query(pattern=r"^[A-Z]{3}$", description="ISO code, e.g. ILS or USD")]
End = Annotated[date | None, Query(description="defaults to today")]
Group = Annotated[PortfolioGroup | None, Query(description="one portfolio group only")]
AccountFilter = Annotated[Id | None, Query(description="one account only")]
MAX_DAILY_DAYS = 5 * 366


def _return(r: Return | None) -> ReturnOut | None:
    return (
        None
        if r is None
        else ReturnOut(rate=r.rate, annualized=r.annualized, days=r.days, cumulative=r.cumulative)
    )


def _change(c: Change | None) -> ChangeOut | None:
    if c is None:
        return None
    return ChangeOut(start=c.start, end=c.end, opening=c.opening, deposits=c.deposits,
                     gain=c.gain, change=c.closing - c.opening, closing=c.closing,
                     exact_from=c.exact_from)  # fmt: skip


def _estimates(loaded: list[AccountData], end: date) -> list[EstimateOut]:
    """The accounts in scope that have months estimated from their track by `end`."""
    return [
        EstimateOut.of(d.account.id, d.health.estimate)
        for d in loaded
        if d.health.estimate is not None and d.health.estimate.start <= end
    ]


def _properties(loaded: list[AccountData], end: date) -> list[PropertyEstimateOut]:
    """The properties in scope, with what their values at `end` rest on."""
    return [PropertyEstimateOut.of(p) for p in property_estimates(loaded, end)]


def _early(
    loaded: list[AccountData], start: date, end: date, security_id: int | None = None
) -> list[EstimatedHistoryOut]:
    """The accounts whose figures over [start, end] include days estimated from statements."""
    return [
        EstimatedHistoryOut(account_id=d.account.id, start=max(d.start, start), exact_from=exact)
        for d in loaded
        if (exact := d.exact_from(start, end, security_id)) is not None
    ]


def _line(
    line: Line | None, total: Line | None, this_year: Change | None = None
) -> SummaryLineOut | None:
    if line is None:
        return None
    nominal = _return(line.nominal)
    assert nominal is not None
    share = float(line.value / total.value) if total is not None and total.value > 0 else None
    return SummaryLineOut(name=line.name, account_id=line.account_id, group=line.group,
                          since=line.since, value=line.value, share=share, nominal=nominal,
                          real=_return(line.real), valued_to=line.valued_to,
                          estimate=(EstimateOut.of(line.account_id, line.estimate)
                                    if line.estimate and line.account_id is not None else None),
                          exact_from=line.exact_from,
                          this_year=_change(this_year), warnings=line.warnings,
                          notes=line.notes)  # fmt: skip


def _this_year(
    loaded: list[AccountData], market: Market, end: date, currency: str, view: View
) -> Change | None:
    """The change since 1 January over the given accounts; None when it can't be computed."""
    try:
        return change(loaded, market, date(end.year, 1, 1), end, currency, view)
    except (MarketError, AnalyticsError):  # pragma: no cover - each account works alone
        return None


def _valued_on_new_year(
    d: AccountData, market: Market, end: date, currency: str, view: View
) -> AccountData:
    """The account with a history that this year's change can be computed from. The summary needs
    only its start and end, so one held through a 1 January that can't be valued starts later here,
    as on the chart, instead of taking the change of every total with it."""
    mark = market.mark()
    try:
        change([d], market, date(end.year, 1, 1), end, currency, view)
    except (MarketError, AnalyticsError):
        market.forget_since(mark)
        found = settle(market.session, d.account, market, end, currency, view, daily=True)
        assert isinstance(found, AccountData)  # its value on `end` is the same either way
        return found
    return d


def _accounts(
    session: Session, portfolio: Portfolio, group: PortfolioGroup | None, account_id: int | None
) -> list[Account]:
    """The portfolio's accounts in scope."""
    if account_id is not None:
        account = session.get(Account, account_id)
        if account is None or account.portfolio_id != portfolio.id:
            raise not_found("account", account_id)
    query = portfolio_accounts(portfolio.id)
    return [
        a
        for a in session.scalars(query)
        if (account_id is None or a.id == account_id) and (group is None or a.group is group)
    ]


def _settled(
    accounts: list[Account],
    market: Market,
    end: date,
    currency: str,
    view: View = View.NET,
    daily: bool = False,
) -> tuple[list[AccountData], list[Note], list[int]]:
    """The accounts as far as each is known by `end` (analytics/known.py), why the others (which
    never had a value) are left out, and their ids. For every figure made of whole accounts."""
    loaded: list[AccountData] = []
    problems: list[Note] = []
    dropped: list[int] = []
    for account in accounts:
        found = settle(market.session, account, market, end, currency, view, daily)
        if isinstance(found, Note):
            problems.append(found)
            dropped.append(account.id)
        else:
            loaded.append(found)
            if has_begun(found, end):
                problems += since(found, market, end, currency).unpriced
    return loaded, problems, dropped


def _checked(
    session: Session,
    accounts: list[Account],
    market: Market,
    currency: str | None,
) -> tuple[list[AccountData], list[Note], list[int]]:
    """The accounts with the latest data that passes their checks, why the others are left out,
    and their ids. For what is computed row by row: one unpriced security leaves the rest. With
    a `currency`, also with the history their statements from before it give (costs have none)."""
    loaded: list[AccountData] = []
    problems: list[Note] = []
    dropped: list[int] = []
    for account in accounts:
        found = checked(session, account, market)
        if found is None:
            problems.append(incomplete(account))
            dropped.append(account.id)
        else:
            if currency is not None:
                found = with_early(market, found, currency)
                problems += history_notes(found)
            loaded.append(found)
    return loaded, problems, dropped


def _can_be_valued(d: AccountData, market: Market, day: date, currency: str) -> bool:
    """Whether everything the account holds at the end of `day` has a price and a rate by then."""
    try:
        position_value(market, d.position(day), day, currency)
    except MarketError:
        return False
    return True


def _valued_earlier(
    loaded: list[AccountData], market: Market, end: date, currency: str, settled: bool = False
) -> tuple[list[Outdated], set[ApproximateKey]]:
    """The accounts counted at an outdated value, and what the values of all those valued before
    `end` rest on. `settled`: the accounts come from `_settled`, so one known in full isn't
    settled again. Those from `_checked` were never priced: one whose data reaches `end` is settled
    only when what it holds then can't be valued, which is when `settle` would cut it to an earlier
    day."""
    kept: list[AccountData] = []
    with market.unrecorded():
        for d in loaded:
            whole = d.reason is None and d.last_day(end) >= end
            if whole and (settled or _can_be_valued(d, market, end, currency)):
                continue
            found: AccountData | Note = d
            if d.reason is not None or not settled:
                found = settle(market.session, d.account, market, end, currency)
            if isinstance(found, AccountData):
                kept.append(found)
        stale = [o for d in kept if (o := outdated(d, market, end, currency))]
        return stale, values_rest_on(kept, market, end, currency)


def _approximate(market: Market, end: date, rests_on: set[ApproximateKey]) -> list[ApproximateOut]:
    """What the response estimated; read last, once everything in it is computed."""
    return [ApproximateOut(**asdict(v)) for v in market.approximate_values(end, rests_on)]


def _not_future(day: date | None) -> date:
    today = date.today()
    if day is not None and day > today:
        raise ApiError(422, "bad_range", "the end date is in the future")
    return day or today


def _period_start(start: date | None, end: date) -> date:
    """The chosen first day of a period (date.min: the whole history); never after `end`."""
    if start is None:
        return date.min
    if start > end:
        raise ApiError(422, "bad_range", "start is after end")
    return start


def _without_failures[T](
    loaded: list[AccountData],
    problems: list[Note],
    compute: Callable[[list[AccountData]], T],
    market: Market,
) -> tuple[T | None, list[AccountData]]:
    """`compute` over the scope; when it fails, over the accounts it doesn't fail for alone
    (one fund without a price mustn't blank every account). The failures go to `problems`, and
    what a failed attempt recorded as approximate is forgotten (an account that isn't in the
    numbers doesn't put its prices on the page)."""
    mark = market.mark()
    try:
        return compute(loaded), loaded
    except (MarketError, AnalyticsError) as e:
        market.forget_since(mark)
        if len(loaded) == 1:
            problems.append(note_of(e))
            return None, []
    kept = []
    for d in loaded:
        mark = market.mark()
        try:
            compute([d])
        except (MarketError, AnalyticsError) as e:
            market.forget_since(mark)
            problems.append(note_of(e))
            continue
        kept.append(d)
    if not kept:
        return None, []
    mark = market.mark()
    try:
        return compute(kept), kept
    except (MarketError, AnalyticsError) as e:  # pragma: no cover - each part worked alone
        market.forget_since(mark)
        problems.append(note_of(e))
        return None, []


def _period(
    r: PeriodReturn,
    name: str,
    account_id: int | None = None,
    security_id: int | None = None,
    valued_to: date | None = None,
    held_at_end: bool | None = None,
    estimate: TrackEstimate | None = None,
    risk: Risk | None = None,
) -> PeriodOut:
    mwr, twr = _return(r.mwr), _return(r.twr)
    assert mwr is not None and twr is not None
    return PeriodOut(account_id=account_id, security_id=security_id, name=name, start=r.start,
                     end=r.end, partial=r.partial, mwr=mwr, twr=twr,
                     real_mwr=_return(r.real_mwr), real_twr=_return(r.real_twr),
                     inflation=r.inflation, valued_to=valued_to,
                     estimate=(EstimateOut.of(account_id, estimate)
                               if estimate and account_id is not None and r.end > estimate.after
                               else None),
                     exact_from=r.exact_from, held_at_end=held_at_end,
                     risk=RiskOut.of(risk) if risk is not None else None)  # fmt: skip


@router.get("/summary", operation_id="getSummary")
def summary(
    session: SessionDep,
    portfolio: PortfolioDep,
    end: End = None,
    currency: Currency = "ILS",
    view: View = View.NET,
    group: Group = None,
) -> SummaryOut:
    """Value and money-weighted return (nominal and real) per account, per group and in total."""
    return summary_figures(session, portfolio, end, currency, view, group)


def summary_figures(
    session: Session,
    portfolio: Portfolio,
    end: date | None,
    currency: str,
    view: View,
    group: PortfolioGroup | None,
) -> SummaryOut:
    """Served from the stored figures while they are current (`figures_cache`); the home
    page's defaults are computed ahead of time through this same function (`warming`)."""
    params = {"end": end, "currency": currency, "view": view, "group": group}
    return cached(
        session,
        portfolio.id,
        "summary",
        params,
        SummaryOut,
        lambda: _compute_summary(session, portfolio, end, currency, view, group),
    )


def _compute_summary(
    session: Session,
    portfolio: Portfolio,
    end: date | None,
    currency: str,
    view: View,
    group: PortfolioGroup | None,
) -> SummaryOut:
    end = _not_future(end)
    market = Market(session, portfolio.id)
    report = portfolio_report(session, market, portfolio, end, currency, view, group)
    # The same accounts for every line's change this year.
    loaded = [_valued_on_new_year(d, market, end, currency, view) for d in report.settled]
    late = {d.account.id: note for d in loaded if d.history and (note := late_history(d))}
    for line in report.lines:
        if line.account_id in late and not any(getattr(n, "code", "").startswith("history_from")
                                               for n in line.notes):  # fmt: skip
            line.notes.append(late[line.account_id])

    def year(account_id: int | None = None, g: PortfolioGroup | None = None) -> Change | None:
        scope = [d for d in loaded if (account_id is None or d.account.id == account_id)
                 and (g is None or d.account.group is g)]  # fmt: skip
        return _this_year(scope, market, end, currency, view) if scope else None

    lines = [out for line in report.lines if line.account_id is not None
             if (out := _line(line, report.total, year(line.account_id)))]  # fmt: skip
    groups = [out for line in report.group_totals
              if (out := _line(line, report.total, year(g=line.group)))]  # fmt: skip
    total = _line(report.total, report.total, year() if report.total else None)
    stale = [x.outdated for x in report.lines if x.outdated]
    # market.approximate is read last: this_year's changes above add to it
    return SummaryOut(end=report.end, currency=report.currency, view=report.view, lines=lines,
                      total=total, group_totals=groups,
                      problems=[*report.problems, *report.no_real], left_out=report.left_out,
                      outdated=[OutdatedOut.of(o) for o in stale],
                      estimated_history=_early(report.settled, date.min, end),
                      properties=_properties(report.settled, end),
                      approximate=sorted(report.approximate | market.approximate),
                      approximate_values=_approximate(market, end, report.rests_on))  # fmt: skip


def _year_end_transfers(
    kept: list[AccountData], end: date, currency: str, years: set[int]
) -> list[Note]:
    """A note per confirmed cash pair between the total's accounts that is a withdrawal in one
    year and a deposit in the next, in a currency other than the report's: each year sees its
    side as a flow, so the exchange-rate change on the money in transit is in neither year."""
    names = {d.account.id: d.account.display_name for d in kept}
    found = []
    for t in cash_in_transit(kept, begins(kept, date.min), end):
        if t.sender_id is None or t.receiver_id is None:  # pragma: no cover - a pair has both
            continue
        if (
            t.out_day.year != t.in_day.year
            and t.currency != currency
            and {t.out_day.year, t.in_day.year} <= years
        ):
            sender, receiver = names[t.sender_id], names[t.receiver_id]
            found.append(Note(
                "year_end_transfer",
                f"A transfer between your accounts ({sender} to {receiver}, {t.out_day} to "
                f"{t.in_day}, in {t.currency}) crossed a year end: the exchange-rate change "
                "while it was in transit is in neither year's return.",
                from_account=sender, to_account=receiver, out_date=t.out_day,
                in_date=t.in_day, currency=t.currency,
            ))  # fmt: skip
    return found


@router.get("/returns", operation_id="getReturns")
def returns(
    session: SessionDep,
    portfolio: PortfolioDep,
    by: Literal["year", "security", "tag"] = "year",
    end: End = None,
    currency: Currency = "ILS",
    view: View = View.NET,
    group: Group = None,
    account_id: AccountFilter = None,
    start: Annotated[
        date | None,
        Query(description="the whole-period figures run from this day (default: the beginning)"),
    ] = None,
    yearly: Annotated[
        bool,
        Query(description="by security: each calendar year, with the whole history in all_time"),
    ] = False,
) -> ReturnsOut:
    """Money- and time-weighted returns per calendar year (each account, and the total), or per
    security (before account fees): across the accounts, or within one (`account_id`: the
    security's return inside that account, its transfers in and out as flows); or per portfolio
    tag (`by=tag`: each tag's value and return across the scope, per-security flows before account
    fees, then the held securities in no tag and the cash line; a security in two tags counts in
    both, `overlap` says so)."""
    return returns_figures(
        session, portfolio, by, end, currency, view, group, account_id, start, yearly
    )


def returns_figures(
    session: Session,
    portfolio: Portfolio,
    by: Literal["year", "security", "tag"],
    end: date | None,
    currency: str,
    view: View,
    group: PortfolioGroup | None,
    account_id: int | None,
    start: date | None,
    yearly: bool,
) -> ReturnsOut:
    """Served from the stored figures while they are current (`figures_cache`); the home
    page's defaults are computed ahead of time through this same function (`warming`)."""
    params = {
        "by": by,
        "end": end,
        "currency": currency,
        "view": view,
        "group": group,
        "account_id": account_id,
        "start": start,
        "yearly": yearly,
    }
    return cached(
        session,
        portfolio.id,
        "returns",
        params,
        ReturnsOut,
        lambda: _compute_returns(
            session, portfolio, by, end, currency, view, group, account_id, start, yearly
        ),
    )


def _compute_returns(
    session: Session,
    portfolio: Portfolio,
    by: Literal["year", "security", "tag"],
    end: date | None,
    currency: str,
    view: View,
    group: PortfolioGroup | None,
    account_id: int | None,
    start: date | None,
    yearly: bool,
) -> ReturnsOut:
    end = _not_future(end)
    begin = _period_start(start, end)
    accounts = _accounts(session, portfolio, group, account_id)
    market = Market(session, portfolio.id)
    loaded, problems, dropped = (
        _settled(accounts, market, end, currency, view, daily=True) if by == "year"
        else _checked(session, accounts, market, currency)
    )  # fmt: skip
    rows: list[PeriodOut] = []
    all_time: list[PeriodOut] = []
    tag_rows: list[TagReturnOut] = []
    overlap = False
    left_out: list[int] = list(dropped) if len(loaded) + len(dropped) > 1 else []
    year_end: list[Note] = []
    rough: list[Note] = []

    def risk(scope: list[AccountData], security_id: int | None = None) -> Risk | None:
        """Beside a whole-period return of the same scope; what fails is said in it."""
        return period_risk(scope, market, begin, end, currency, view, security_id)

    def shown(r: PeriodReturn, *args: Any) -> PeriodOut:
        """`_period`, with why it has no real return in `problems` (each reason once)."""
        if r.no_real is not None and r.no_real not in problems:
            problems.append(r.no_real)
        return _period(r, *args)

    if by == "year":
        expects_total = len(loaded) + len(dropped) > 1  # else no Total exists to leave it out of
        worked: list[AccountData] = []
        # Accounts valued only to a day before the chosen start: nothing of them is in the period.
        stale: set[int] = set()
        for d in loaded:
            name, scope_id = d.account.display_name, d.account.id
            if not d.history:  # it counts in the value, with no returns
                if d.reason is None:  # else it is in `outdated`, with the reason
                    problems.append(without_history(d))
                if expects_total:
                    left_out.append(scope_id)
                continue
            if not d.has_returns:
                continue  # a home its owner lives in: `properties` says so
            problems += history_notes(d)
            mark = market.mark()
            try:
                found = by_year([d], market, end, currency, view)
                whole = period_return([d], market, begin, end, currency, view)
            except (MarketError, AnalyticsError) as e:
                market.forget_since(mark)
                problems.append(note_of(e, None if isinstance(e, AnalyticsError) else name))
                if expects_total:
                    left_out.append(scope_id)
                continue
            worked.append(d)
            if d.estimated_note is not None:
                rough.append(d.estimated_note)
            # An account valued only to an earlier day (its latest report): its rows say so.
            held = d.last_day(end)
            if (
                held < begin
            ):  # never kept at a stale value: named in `problems`, out of the period's Total
                stale.add(scope_id)
                problems.append(Note(
                    "valued_before_period",
                    f"{name}: valued only to {held}, before the start of the period",
                    account=name, valued_to=held, start=begin,
                ))  # fmt: skip
            valued_to = held if held < end else None
            rows += [shown(r, f"{name} {r.start.year}", scope_id, None,
                             valued_to if r.end == valued_to else None, None,
                             d.health.estimate) for r in found]  # fmt: skip
            if whole is not None and scope_id not in stale:
                all_time.append(
                    shown(
                        whole, name, scope_id, None, valued_to, None, d.health.estimate, risk([d])
                    )
                )
        if expects_total and worked:
            # The total over the accounts that compute (together): the others are named in
            # `left_out`, never silently dropped, and one account's row never stands in for it.
            def total(ds: list[AccountData]) -> tuple[list[PeriodReturn], PeriodReturn | None]:
                return (by_year(ds, market, end, currency, view),
                        period_return([d for d in ds if d.account.id not in stale],
                                      market, begin, end, currency, view))  # fmt: skip

            found_total, kept = _without_failures(worked, problems, total, market)
            if found_total is not None:
                years, whole = found_total
                rows += [shown(r, f"Total {r.start.year}") for r in years]
                if whole is not None:
                    counted_in = [d for d in kept if d.account.id not in stale]
                    all_time.append(
                        shown(whole, "Total", None, None, None, None, None, risk(counted_in))
                    )
                kept_ids = {d.account.id for d in kept}
                left_out += [d.account.id for d in worked if d.account.id not in kept_ids]
                year_end = _year_end_transfers(kept, end, currency, {r.start.year for r in years})
            else:  # pragma: no cover - each account worked alone
                left_out += [d.account.id for d in worked]
    elif by == "tag":
        groups = tag_groups(session, portfolio)
        # A row that can't be valued goes to `problems`, and by_tag forgets what it recorded.
        found_tags = by_tag(
            session, loaded, market, begin, end, groups, currency, view,
            lambda e: problems.append(note_of(e)),
        )  # fmt: skip
        tag_rows = [
            TagReturnOut(
                kind=t.kind, tag_id=t.tag_id, name=t.name, value=t.value,
                security_ids=list(t.security_ids),
                period=shown(t.period, t.name) if t.period is not None else None,
            )
            for t in found_tags
        ]  # fmt: skip
        counted = Counter(s for t in found_tags if t.kind == "tag" for s in t.security_ids)
        overlap = any(n > 1 for n in counted.values())
    else:
        now: set[int] = set()  # held at `end` in the scope: any loaded account's non-zero units
        for d in loaded:
            now |= set(d.position(d.last_day(end)).quantities)
        for security_id in held_securities(session, loaded, begin, end):
            is_held = security_id in now
            security = session.get(Security, security_id)
            name = security.name if security else str(security_id)
            mark = market.mark()
            try:
                whole = period_return(loaded, market, begin, end, currency, view, security_id)
                years = (
                    [r for r in by_year(loaded, market, end, currency, view, security_id)
                     if r.mwr.rate is not None or r.twr.rate is not None]  # its years only
                    if yearly else []
                )  # fmt: skip
            except (MarketError, AnalyticsError) as e:  # names the security already
                market.forget_since(mark)
                problems.append(note_of(e))
                continue
            if whole is None:  # pragma: no cover - a held security's scope starts by `end`
                continue
            if yearly:  # each year in rows, the whole history in all_time (no risk: not shown)
                rows += [shown(r, f"{name} {r.start.year}", account_id, security_id,
                                None, is_held) for r in years]  # fmt: skip
                all_time.append(shown(whole, name, account_id, security_id, None, is_held))
            else:
                rows.append(shown(whole, name, account_id, security_id, None, is_held, None,
                                  risk(loaded, security_id)))  # fmt: skip
    stale_accounts, rests_on = _valued_earlier(loaded, market, end, currency, by == "year")
    return ReturnsOut(by=by, end=end, rows=rows, all_time=all_time, problems=problems,
                      year_end_transfers=year_end, left_out=sorted(left_out),
                      outdated=[OutdatedOut.of(o) for o in stale_accounts],
                      estimated_history=_early(loaded, date.min, end),
                      properties=_properties(loaded, end),
                      estimated_prices=rough,
                      approximate=_approximate(market, end, rests_on),
                      tags=tag_rows, overlap=overlap)  # fmt: skip


@router.get("/costs", operation_id="getCosts")
def costs(
    session: SessionDep,
    portfolio: PortfolioDep,
    end: End = None,
    currency: Currency = "ILS",
    group: Group = None,
    account_id: AccountFilter = None,
) -> CostsOut:
    """Costs per account and calendar year, and their share of the average value; the whole
    scope's per year, this year to date (with its annual pace and the same period last year)
    and all time."""
    return costs_figures(session, portfolio, end, currency, group, account_id)


def costs_figures(
    session: Session,
    portfolio: Portfolio,
    end: date | None,
    currency: str,
    group: PortfolioGroup | None,
    account_id: int | None,
) -> CostsOut:
    """Served from the stored figures while they are current (`figures_cache`); the home
    page's defaults are computed ahead of time through this same function (`warming`)."""
    params = {"end": end, "currency": currency, "group": group, "account_id": account_id}
    return cached(
        session,
        portfolio.id,
        "costs",
        params,
        CostsOut,
        lambda: _compute_costs(session, portfolio, end, currency, group, account_id),
    )


def _compute_costs(
    session: Session,
    portfolio: Portfolio,
    end: date | None,
    currency: str,
    group: PortfolioGroup | None,
    account_id: int | None,
) -> CostsOut:
    end = _not_future(end)
    market = Market(session, portfolio.id)
    accounts = _accounts(session, portfolio, group, account_id)
    loaded, problems, dropped = _checked(session, accounts, market, None)
    loaded, without = fit_homes(loaded, market, end, currency)
    problems += [note for _, note in without]
    dropped += [account.id for account, _ in without]
    facts = FundFacts(session, portfolio.id)
    rows: list[YearCostsOut] = []
    kept: list[AccountData] = []
    left: list[LeftOut] = []
    for i in dropped:  # incomplete data: left out wherever it may overlap
        account = session.get(Account, i)
        entry = (
            left_out_entry(session, AccountData.load(session, account), end) if account else None
        )
        if entry is not None:
            left.append(entry)
    for d in loaded:
        mark = market.mark()
        try:
            years = account_costs(d, market, end, currency, facts)
        except (MarketError, AnalyticsError) as e:
            market.forget_since(mark)
            problems.append(
                note_of(e, None if isinstance(e, AnalyticsError) else d.account.display_name)
            )
            if (entry := left_out_entry(session, d, end)) is not None:
                left.append(entry)
            continue
        kept.append(d)
        if (
            entry := unknown_after(session, d, end)
        ) is not None:  # its costs since then are missing
            left.append(entry)
        rows += [_year_costs(y, d.account.id) for y in years]

    def period(parts: list[Window], to: date, pace: bool = False) -> CostSumOut | None:
        found = costs_in(parts, market, currency, facts)
        if found is None:
            return None
        found.left_out = left_out_by(left, found.start, to)
        average = average_value(parts, market, currency)
        return _cost_sum(found, average, pace)

    this_year = windows(kept, date(end.year, 1, 1), end)
    totals = [_year_costs(y) for y in scope_years(kept, market, end, currency, facts, left)]
    kept_ids = {d.account.id for d in kept}
    missing = sorted(set(dropped) | {d.account.id for d in loaded if d.account.id not in kept_ids})
    stale, rests_on = _valued_earlier(kept, market, end, currency)
    return CostsOut(currency=currency, end=end, rows=rows, totals=totals, left_out=missing,
                    outdated=[OutdatedOut.of(o) for o in stale],
                    to_date=period(this_year, end, pace=True),
                    same_period_last_year=period(
                        a_year_earlier(this_year), same_day(end, end.year - 1)
                    ),
                    all_time=period(windows(kept, date.min, end), end),
                    estimates=_estimates(kept, end), problems=problems,
                    properties=_properties(kept, end),
                    approximate=_approximate(market, end, rests_on))  # fmt: skip


def _fund_fee_fields(c: Costs, average: Decimal | None) -> dict[str, Any]:
    """The fields every costs figure shares: the fund fees, their state, the total and what
    could not be counted. `total` is the paid kinds, the mortgages' and `fund_fees`, exactly."""
    unknown = c.fund_fees_state is FundFeeState.UNKNOWN
    return {
        "trading": c.trading, "account_fees": c.account_fees, "crypto": c.crypto,
        "property_costs": c.property_costs,
        "property_costs_by_item": [PropertyCostOut(item=item, amount=c.property_items[item])
                                   for item in PropertyItem if item in c.property_items],
        "mortgage_interest": c.mortgage_interest, "mortgage_fees": c.mortgage_fees,
        "mortgage_partial": c.mortgage_partial,
        "fund_fees": None if unknown else c.fund_fees,
        "fund_fees_state": c.fund_fees_state.value, "total": c.total,
        "fund_fees_share": None if unknown else _share(c.fund_fees, average, bool(c.left_out)),
        "total_is_minimum": c.minimum,
        "accounts_left_out": sorted(c.left_out),
        "funds_without_fee": sorted(c.fund_fees_missing),
        "funds_unvalued": sorted(c.fund_fees_unvalued),
    }  # fmt: skip


def _year_costs(y: YearCosts, account_id: int | None = None) -> YearCostsOut:
    return YearCostsOut(account_id=account_id, year=y.year, start=y.start, end=y.end,
                        average_value=y.average_value, share=y.share,
                        **_fund_fee_fields(y, y.average_value))  # fmt: skip


def _share(amount: Decimal | None, average: Decimal | None, left: bool = False) -> float | None:
    """A share of the average value; none when an account is left out (it is missing from the
    average too, so the true share could be lower)."""
    ok = amount is not None and average and average > 0 and not left
    return float(amount / average) if ok and amount is not None and average else None


def _cost_sum(c: Costs, average: Decimal | None, pace: bool) -> CostSumOut:
    def share_of(amount: Decimal | None) -> float | None:
        return _share(amount, average, bool(c.left_out))

    yearly = c.pace() if pace else None  # None under a month: too short to extrapolate
    return CostSumOut(start=c.start, end=c.end, share=share_of(c.total), pace=yearly,
                      pace_share=share_of(yearly), **_fund_fee_fields(c, average))  # fmt: skip


def _stocks_out(part: StockShare) -> StockShareOut:
    def fraction(x: Decimal | None) -> float | None:
        return None if x is None else float(x)

    return StockShareOut(share=fraction(part.share), coverage=fraction(part.coverage))


def _fraction(x: Decimal | None) -> float | None:
    return None if x is None else float(x)


def _class_fields(c: cls.HoldingClass | None) -> dict[str, object]:
    """The classification fields of a holding (a loan has none)."""
    if c is None:
        return {"classes": [], "region": None, "style": None, "manager": None,
                "class_source": None, "class_estimated": False, "class_as_of": None,
                "manual": False}  # fmt: skip
    parts = [
        HoldingClassPartOut(asset_class=k, value=v,
                            share_of_holding=_fraction(v / c.value) if c.value else None)
        for k, v in c.parts.items() if v != 0
    ]  # fmt: skip
    return {"classes": parts, "region": c.region, "style": c.style,
            "manager": ManagerOut(kind=c.manager.kind, name=c.manager.name,
                                  institution=c.manager.institution),
            "class_source": c.class_source, "class_estimated": c.estimated,
            "class_as_of": c.as_of, "manual": c.manual}  # fmt: skip


def _class_slice_out(s: cls.ClassSlice) -> ClassSliceOut:
    return ClassSliceOut(key=s.key, value=s.value, share=_fraction(s.share),
                         estimated=s.estimated, guaranteed_value=s.guaranteed_value,
                         guaranteed_share=_fraction(s.guaranteed_share))  # fmt: skip


def _dim_out(s: cls.Slice) -> DimSliceOut:
    return DimSliceOut(key=s.key, name=s.name, security_id=s.security_id, value=s.value,
                       share=_fraction(s.share))  # fmt: skip


def _concentration_out(c: cls.Concentration) -> ConcentrationOut:
    return ConcentrationOut(
        lines=[ConcentrationLineOut(key=ln.key, security_id=ln.security_id, manager=ln.manager,
                                    account_id=ln.account_id,
                                    value=ln.value, share=_fraction(ln.share))
               for ln in c.lines],
        diversified=BucketOut(value=c.diversified.value, share=_fraction(c.diversified.share)),
        cash=BucketOut(value=c.cash.value, share=_fraction(c.cash.share)),
        top5_share=_fraction(c.top5_share), top10_share=_fraction(c.top10_share), over=c.over,
    )  # fmt: skip


@router.get("/allocation", operation_id="getAllocation")
def get_allocation(
    session: SessionDep,
    portfolio: PortfolioDep,
    day: End = None,
    currency: Currency = "ILS",
    group: Group = None,
    account_id: AccountFilter = None,
) -> AllocationOut:
    """Every holding's value on a day (cash included); group it by account, currency or
    security."""
    return allocation_figures(session, portfolio, day, currency, group, account_id)


def allocation_figures(
    session: Session,
    portfolio: Portfolio,
    day: date | None,
    currency: str,
    group: PortfolioGroup | None,
    account_id: int | None,
) -> AllocationOut:
    """Served from the stored figures while they are current (`figures_cache`); the home
    page's defaults are computed ahead of time through this same function (`warming`)."""
    params = {"day": day, "currency": currency, "group": group, "account_id": account_id}
    return cached(
        session,
        portfolio.id,
        "allocation",
        params,
        AllocationOut,
        lambda: _compute_allocation(session, portfolio, day, currency, group, account_id),
    )


def _compute_allocation(
    session: Session,
    portfolio: Portfolio,
    day: date | None,
    currency: str,
    group: PortfolioGroup | None,
    account_id: int | None,
) -> AllocationOut:
    day = _not_future(day)
    market = Market(session, portfolio.id)
    loaded, problems, left_out = _settled(
        _accounts(session, portfolio, group, account_id), market, day, currency
    )
    found = allocation(loaded, market, day, currency)
    balances = cls.fund_balance_accounts(session, [d.account for d in loaded])
    institutions = {d.account.id: d.account.institution for d in loaded}
    facts = FundFacts(session, portfolio.id)
    classifier = cls.Classifier(session, facts)
    tracks = {d.account.id: d.account.pension_track_id for d in loaded}
    figures = stock_figures(found, session, balances, facts, classifier, tracks)
    classified = classify_holdings(
        found, session, balances, institutions, facts, classifier, tracks
    )
    holdings = [HoldingOut(account_id=h.account_id, security_id=h.security_id,
                           currency=h.currency, value=h.value, quantity=h.quantity,
                           price=h.price, weight=found.weight(h.value),
                           share=found.exposure_share(h),
                           stock_share=float(f.pct / 100) if f else None,
                           stock_basis=f.basis if f else None,
                           stock_estimated=bool(f and f.estimated),
                           fund_balance=bool(c and c.balance),
                           is_property=h.property_country is not None,
                           is_mortgage=h.mortgage, is_owed_to_seller=h.to_seller,
                           **_class_fields(c))
                for h, f, c in zip(found.holdings, figures, classified, strict=True)]  # fmt: skip
    exposure = found.exposure
    pairs = list(zip(found.holdings, figures, strict=True))

    def slices(key: Callable[[Holding], str], stocks: bool = False) -> list[SliceOut]:
        out: list[SliceOut] = []
        for k, v in found.exposure_by(key).items():
            part = stock_share([p for p in pairs if key(p[0]) == str(k)]) if stocks else None
            stock = _stocks_out(part) if part else None
            out.append(SliceOut(key=str(k), value=v,
                                share=float(v / exposure) if exposure > 0 else None,
                                stock_share=stock.share if stock else None,
                                stock_coverage=stock.coverage if stock else None))  # fmt: skip
        return out

    total_stocks = stock_share(pairs)
    held = [c for c in classified if c is not None]

    stale, rests_on = _valued_earlier(loaded, market, day, currency, settled=True)
    return AllocationOut(day=day, currency=currency, total=found.total, exposure=exposure,
                         margin=found.margin, mortgages=found.mortgages,
                         stocks=_stocks_out(total_stocks),
                         holdings=holdings,
                         by_currency=slices(lambda h: h.currency),
                         by_currency_exposure=[
                             CurrencyExposureSliceOut(
                                 key=c.key, value=c.value, estimated=c.estimated,
                                 share=float(c.value / exposure) if exposure > 0 else None)
                             for c in currency_exposure(found, session, balances, facts, tracks)
                         ],
                         by_account=slices(lambda h: str(h.account_id), stocks=True),
                         by_class=[_class_slice_out(c) for c in cls.by_class(held)],
                         by_region=[_dim_out(x) for x in cls.by_region(held)],
                         by_style=[_dim_out(x) for x in cls.by_style(held)],
                         by_manager=[_dim_out(x) for x in cls.by_manager(held)],
                         concentration=_concentration_out(cls.concentration(held)),
                         estimated_history=_early(loaded, day, day),
                         estimates=_estimates(loaded, day), problems=problems,
                         properties=_properties(loaded, day),
                         left_out=left_out, outdated=[OutdatedOut.of(o) for o in stale],
                         approximate=_approximate(market, day, rests_on))  # fmt: skip


@router.get("/value-series", operation_id="getValueSeries")
def series(
    session: SessionDep,
    portfolio: PortfolioDep,
    start: Annotated[date | None, Query(description="defaults to the first day")] = None,
    end: End = None,
    freq: Freq = Freq.MONTH,
    currency: Currency = "ILS",
    group: Group = None,
    account_id: AccountFilter = None,
    security_id: Id | None = None,
) -> SeriesOut:
    """Value and net contributions over time (their gap is the cumulative gain)."""
    return value_series_figures(
        session, portfolio, start, end, freq, currency, group, account_id, security_id
    )


def value_series_figures(
    session: Session,
    portfolio: Portfolio,
    start: date | None,
    end: date | None,
    freq: Freq,
    currency: str,
    group: PortfolioGroup | None,
    account_id: int | None,
    security_id: int | None,
) -> SeriesOut:
    """Served from the stored figures while they are current (`figures_cache`); the home
    page's defaults are computed ahead of time through this same function (`warming`)."""
    params = {
        "start": start,
        "end": end,
        "freq": freq,
        "currency": currency,
        "group": group,
        "account_id": account_id,
        "security_id": security_id,
    }
    return cached(
        session,
        portfolio.id,
        "value_series",
        params,
        SeriesOut,
        lambda: _compute_value_series(
            session, portfolio, start, end, freq, currency, group, account_id, security_id
        ),
    )


def _compute_value_series(
    session: Session,
    portfolio: Portfolio,
    start: date | None,
    end: date | None,
    freq: Freq,
    currency: str,
    group: PortfolioGroup | None,
    account_id: int | None,
    security_id: int | None,
) -> SeriesOut:
    end = _not_future(end)
    if freq is Freq.DAY and (start is None or (end - start).days > MAX_DAILY_DAYS):
        raise ApiError(422, "range_too_long", "daily points need a start at most 5 years back")
    start = start or date.min
    if start > end:
        raise ApiError(422, "bad_range", "start is after end")
    accounts = _accounts(session, portfolio, group, account_id)
    market = Market(session, portfolio.id)
    found: list[Point] | None
    if security_id is None:
        loaded, problems, left_out = _settled(accounts, market, end, currency, daily=True)
        problems += [n for d in loaded for n in history_notes(d)]
        found, _ = _without_failures(
            loaded, problems,
            lambda ds: value_series(ds, market, start, end, freq, currency), market,
        )  # fmt: skip
    else:
        loaded, problems, left_out = _checked(session, accounts, market, currency)
        found, kept = _without_failures(
            loaded, problems,
            lambda ds: value_series(ds, market, start, end, freq, currency, security_id),
            market,
        )  # fmt: skip
        kept_ids = {d.account.id for d in kept}
        left_out += [d.account.id for d in loaded if d.account.id not in kept_ids]
    stale, rests_on = _valued_earlier(loaded, market, end, currency, settled=security_id is None)
    if security_id is not None:
        # Its points are all valued on their own day, and what else the accounts hold isn't in them.
        rests_on = set()
    out = [PointOut(day=p.day, value=p.value, contributions=p.contributions,
                    gain=p.value - p.contributions) for p in found or []]  # fmt: skip
    begun = [d.start for d in loaded if d.history and d.start <= end]
    return SeriesOut(currency=currency, points=out, left_out=sorted(left_out),
                     since=min(begun, default=None),
                     outdated=[OutdatedOut.of(o) for o in stale],
                     estimated_history=_early(loaded, start, end, security_id),
                     estimates=_estimates(loaded, end), problems=problems,
                     properties=_properties(loaded, end),
                     approximate=_approximate(market, end, rests_on))  # fmt: skip
