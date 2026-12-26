"""Response bodies for analytics and data health. Money as strings; rates as plain numbers (a
fraction: 0.05 is 5%)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from tik.analytics.classification import Source
from tik.analytics.flows import View
from tik.analytics.known import Outdated
from tik.analytics.missing import Fix
from tik.analytics.property_value import PropertyEstimate, ValueBasis
from tik.analytics.risk import Moves, Risk
from tik.api.schemas import FundFigureOut, Id, In, ManagerOut, Money, NoteOut, Notes, note_out
from tik.db.enums import (
    AssetClass,
    PortfolioGroup,
    PropertyItem,
    PropertyValueKind,
    Region,
    ReportCadence,
    SecurityKind,
    Style,
    TransferOutcome,
)
from tik.reconcile.price_gaps import Site
from tik.reconcile.track_estimate import TrackEstimate


class EstimateOut(BaseModel):
    """The months after a pension account's latest report, estimated from its linked track's
    monthly returns (replaced by the next report). Counted in the account's value and returns."""

    account_id: int
    after: date = Field(description="the latest report's last day")
    start: date = Field(description="the first estimated day")
    to: date = Field(
        description="the last estimated month's end: the track has no return after it, so the "
        "value is held flat from there"
    )
    track_id: int
    track_name: str | None

    @classmethod
    def of(cls, account_id: int, e: TrackEstimate) -> EstimateOut:
        return cls(account_id=account_id, after=e.after, start=e.start, to=e.to,
                   track_id=e.track_id, track_name=e.track_name)  # fmt: skip


class EstimatedHistoryOut(BaseModel):
    """An account with history from before its transactions, estimated from its monthly statements:
    the values on the statements' days are theirs, the trades between them are estimated, and
    dividends and interest are missing, so the returns that include it are a little too low."""

    account_id: int
    start: date = Field(description="the first estimated day")
    exact_from: date = Field(description="the transactions' first day: exact from here on")


class OutdatedOut(BaseModel):
    """An account counted at its last known value: its data fails a check, or something it holds
    has no price. Nothing is stored: fixed data replaces it by itself."""

    account_id: int
    as_of: date = Field(description="the last day it could be valued")
    value: Money = Field(
        description="what it counts at: the value on `as_of`, plus the money known to have moved "
        "in or out since"
    )
    reason: NoteOut = Field(description="the check that fails, or what has no price or rate")
    without_report: bool = Field(
        description="counted up to the end, but without a holdings report that doesn't fit its "
        "other data"
    )

    @classmethod
    def of(cls, o: Outdated) -> OutdatedOut:
        return cls(account_id=o.account_id, as_of=o.as_of, value=o.value,
                   reason=note_out(o.reason), without_report=o.without_report)  # fmt: skip


class PropertyEstimateOut(BaseModel):
    """A property in scope. Its value is always an estimate: what it rests on, and a range. The
    amounts are in the property's own currency."""

    account_id: int
    currency: str
    value: Money = Field(description="at the response's end")
    low: Money = Field(description="the range's lower end")
    high: Money
    basis: ValueBasis = Field(
        description="how the last entered value got to this day: it is of that day (entered), an "
        "index carried it, or it is held flat"
    )
    index_day: date | None = Field(
        description="the last day of the month or quarter of the index figure used; None without "
        "an index, or for a value of the day itself"
    )
    checked_day: date = Field(description="the day of the last value the user entered")
    checked_kind: PropertyValueKind
    checked_month_only: bool = Field(
        description="only the month of that value is known: show the month"
    )
    has_purchase: bool = Field(
        description="false: it has no purchase history, so its return starts at its first value"
    )
    lived_in: bool = Field(
        description="its owner lives in it: it counts in the value, the chart and the year's "
        "change, and in no return (the rent it saves isn't recorded)"
    )
    owed: Money | None = Field(
        description="against it at the response's end, as a positive amount: on its mortgage and "
        "`owed_to_seller`. The mortgage's part is 0 without a statement of one; null before "
        "`mortgage_known_from` (not known then, so the property is in no value or return). Between "
        "two statements it falls with each payment; after the last it stays as it was"
    )
    owed_to_seller: Money = Field(
        Decimal(0),
        description="of `owed`, what of the price is still to pay, when it is paid in several "
        "payments; 0 without them",
    )
    loan_gap: Money | None = Field(
        None, description="what the mortgage's statement says it lent for the purchase less what "
        "the payments marked as paid by it come to, when the two disagree: to ask about; counted "
        "as money to the owner (or from them, below 0) on the first of those payments' days"
    )  # fmt: skip
    loan_lent: Money | None = Field(
        None, description="with `loan_gap`: what the statement says its loans for the purchase "
        "lent; the payments marked as paid by the mortgage come to `loan_lent - loan_gap`"
    )  # fmt: skip
    equity: Money | None = Field(
        description="value - owed: what it adds to net worth; null when `owed` is"
    )
    mortgage_as_of: date | None = Field(
        description="the balance day of its last mortgage statement; None without one"
    )
    mortgage_prepared: bool = Field(
        False,
        description="what is owed on its mortgage comes, at least in part, from statements an "
        "assistant prepared, not from the bank's own files",
    )
    mortgage_known_from: date | None = Field(
        description="where its value and returns start, when that is after its own first day: what "
        "it owed before isn't known. Null when it is known from the first day"
    )
    mortgage_missing_years: list[int] = Field(
        description="years without a statement between two that have one: its returns start after "
        "the last of them"
    )
    before_mortgage: bool = Field(
        description="it has a mortgage with no statement yet, so its figures are as if without one"
    )

    @classmethod
    def of(cls, p: PropertyEstimate) -> PropertyEstimateOut:
        e = p.estimate
        return cls(account_id=p.account_id, currency=p.currency, value=e.value, low=e.low,
                   high=e.high, basis=e.basis, index_day=e.index_day, checked_day=e.checked.day,
                   checked_kind=e.checked.kind, checked_month_only=e.checked.month_only,
                   has_purchase=p.has_purchase, lived_in=p.lived_in, owed=p.owed,
                   equity=None if p.owed is None else e.value - p.owed,
                   mortgage_as_of=p.mortgage.as_of if p.mortgage else None,
                   mortgage_prepared=p.mortgage is not None and p.mortgage.prepared,
                   mortgage_known_from=p.mortgage_from,
                   mortgage_missing_years=list(p.mortgage.missing) if p.mortgage else [],
                   before_mortgage=p.before_mortgage, owed_to_seller=p.to_seller,
                   loan_gap=p.loan_gap, loan_lent=p.loan_lent)  # fmt: skip


class ReturnOut(BaseModel):
    rate: float | None = Field(description="None when there's no solution (no money in, say)")
    annualized: bool = Field(description="false under a year: the cumulative rate")
    days: int
    cumulative: float | None = Field(
        default=None,
        description="The whole period's return, never annualized (equal to rate when not "
        "annualized): TWR's chained growth, XIRR's rate compounded over its days (for a "
        "property with money paid before its purchase, both from the purchase day, so not the "
        "yearly rate's). None when there is no rate",
    )


class ChangeOut(BaseModel):
    """How the value changed over a period: the net money put in, and the gain besides."""

    start: date
    end: date = Field(description="the last day valued")
    opening: Money = Field(description="the value at the start")
    deposits: Money = Field(description="net money in; an account joining later brings its value")
    gain: Money = Field(description="closing - opening - deposits")
    change: Money = Field(description="closing - opening: deposits + gain")
    closing: Money
    exact_from: date | None = Field(
        default=None,
        description="the day from which it is exact, when days before it are estimated from "
        "statements (without dividends and interest, so a return is a little too low)",
    )


class SummaryLineOut(BaseModel):
    name: str
    account_id: int | None = Field(description="None for a total")
    group: PortfolioGroup | None = Field(
        description="the account's group, or the group a total covers; None: every group"
    )
    since: date
    value: Money
    share: float | None = Field(description="of the total's value; None without a total")
    nominal: ReturnOut
    real: ReturnOut | None = Field(description="in today's shekels; None outside shekels")
    valued_to: date | None = Field(
        description="valued only to this day, before `end` (its latest report or held file, or "
        "the last day an outdated account could be valued)"
    )
    estimate: EstimateOut | None = Field(
        description="a pension account with months estimated from its track after its latest "
        "report (counted in `value`); None for a total or another account"
    )
    exact_from: date | None = Field(
        default=None,
        description="the day from which it is exact, when days before it are estimated from "
        "statements (without dividends and interest, so a return is a little too low)",
    )
    this_year: ChangeOut | None = Field(
        description="the change since 1 January of the end's year (deposits and gain)"
    )
    warnings: list[str] = Field(description="health warnings: values were assumed")
    notes: Notes


class ApproximateOut(BaseModel):
    what: Literal["price", "rate"]
    name: str = Field(description="the security (with its number) or the currency")
    kind: Literal[
        "estimated",
        "trade",
        "fx_fallback",
        "last_price",
        "last_rate",
        "currency_checked",
        "cost",
        "first_price",
    ] = Field(
        description="`currency_checked`: a report says another currency than the one tik uses, "
        "and an admin is asked; `cost`: nothing priced the day before, so what was paid per unit "
        "on `as_of` stands in; `first_price`: nothing priced it before, so its first price, of "
        "`as_of`, is held back"
    )
    days: int = Field(description="how many days used an approximate value")
    first: date
    last: date
    security_id: int | None = Field(
        description="for a last known price, a `cost` or `first_price`, or a currency that is "
        "checked: the security (to link to its details)"
    )
    as_of: date | None = Field(
        description="for a last known price or rate, a `cost` or a `first_price`: the day it is "
        "from (never stored: a newer one replaces it by itself)"
    )
    in_value: bool = Field(
        description="whether the value at the response's end rests on it: used that day, or by the "
        "value of an account valued only to an earlier day (in `outdated`, or a pension at its "
        "latest report)"
    )


class SummaryOut(BaseModel):
    end: date
    currency: str
    view: View
    lines: list[SummaryLineOut]
    total: SummaryLineOut | None
    group_totals: list[SummaryLineOut] = Field(description="when the accounts span both groups")
    properties: list[PropertyEstimateOut] = Field(
        description="the properties in scope, with what their estimated values rest on"
    )
    problems: Notes = Field(
        description="what isn't in the figures, and why: accounts left out (`left_out`), accounts "
        "that only start after `end`, and moves of a counted account that can't be valued; and why "
        "there is no real return where the consumer price index doesn't cover the period (codes "
        "`no_cpi`, `cpi_starts_later`, `cpi_ends_earlier`: nothing is left out of the values)"
    )
    left_out: list[int] = Field(
        description="the accounts that can't be counted in the total (an account that only "
        "starts after `end` isn't one): they never had a value"
    )
    outdated: list[OutdatedOut] = Field(
        description="accounts counted at a value that isn't today's, with why"
    )
    estimated_history: list[EstimatedHistoryOut] = Field(
        description="accounts whose figures here include days estimated from statements "
        "dated before their transactions"
    )
    approximate: list[str] = Field(description="values that were estimated, one per day")
    approximate_values: list[ApproximateOut] = Field(
        description="the same, grouped by security or currency"
    )


class MovesOut(BaseModel):
    """How much the time-weighted value moved, from its month ends."""

    volatility: float = Field(
        description="the standard deviation of the monthly returns, a year (times the root of 12)"
    )
    fall: float = Field(description="the largest fall from a high to a later low, 0 or below")
    peak: date | None = Field(
        description="the day of that high (a month's end, or the period's first); None: no fall"
    )
    trough: date | None = Field(description="the day of that low")

    @classmethod
    def of(cls, m: Moves) -> MovesOut:
        return cls(volatility=m.volatility, fall=m.fall.rate, peak=m.fall.peak,
                   trough=m.fall.trough)  # fmt: skip


class RiskLeftOutOut(BaseModel):
    account_id: int
    why: NoteOut


class RiskOut(BaseModel):
    """How bumpy the way was, from whole months of time-weighted returns. A figure that can't be
    computed is None, with the reason beside it."""

    start: date | None = Field(description="the first day with money in the period")
    months: int = Field(description="whole months with something held throughout")
    nominal: MovesOut | None
    real: MovesOut | None = Field(description="None outside shekels, or with `no_real`")
    sharpe: float | None = Field(
        description="the monthly returns less the risk-free rate of the currency they are in, over "
        "how much they vary, a year; the same nominal and real"
    )
    why: NoteOut | None = Field(description="why there are no figures at all")
    no_real: NoteOut | None
    no_sharpe: NoteOut | None
    left_out: list[RiskLeftOutOut] = Field(
        description="the accounts in scope these figures leave out: no monthly return of them is "
        "known (a property, a pension whose reports give a whole period's gain in one sum)"
    )

    @classmethod
    def of(cls, r: Risk) -> RiskOut:
        def note(n: str | None) -> NoteOut | None:
            return None if n is None else note_out(n)

        return cls(start=r.start, months=r.months,
                   nominal=r.nominal and MovesOut.of(r.nominal),
                   real=r.real and MovesOut.of(r.real), sharpe=r.sharpe, why=note(r.why),
                   no_real=note(r.no_real), no_sharpe=note(r.no_sharpe),
                   left_out=[RiskLeftOutOut(account_id=i, why=note_out(w))
                             for i, w in r.left_out])  # fmt: skip


class PeriodOut(BaseModel):
    account_id: int | None = Field(
        description="the account (by security: when asked within one); None for the total or "
        "across accounts"
    )
    security_id: int | None = Field(description="by security: which one")
    name: str
    start: date
    end: date
    partial: bool = Field(description="a calendar year not covered in full")
    mwr: ReturnOut
    twr: ReturnOut
    real_mwr: ReturnOut | None
    real_twr: ReturnOut | None
    inflation: float | None
    valued_to: date | None = Field(
        description="an account valued only to this day (its latest report), before `end`"
    )
    estimate: EstimateOut | None = Field(
        description="an account row that reaches into the months estimated from its track after "
        "its latest report"
    )
    exact_from: date | None = Field(
        default=None,
        description="the day from which it is exact, when days before it are estimated from "
        "statements (without dividends and interest, so a return is a little too low)",
    )
    held_at_end: bool | None = Field(
        default=None,
        description="by security: whether it has units at `end` in the scope (inside the account "
        "when asked within one); None for year, total and account rows",
    )
    risk: RiskOut | None = Field(
        default=None,
        description="on whole-period rows of an account, the total and a security; None on "
        "calendar years and tags",
    )


class TagReturnOut(BaseModel):
    kind: Literal["tag", "untagged", "property", "cash"] = Field(
        description='a tag; "untagged": held securities in no tag; "property": the properties '
        "(their returns are their accounts'); \"cash\": the scope's cash and "
        "fees (what the securities leave of its value, not split among tags)"
    )
    tag_id: int | None
    name: str = Field(description="the tag's name; empty for the other rows")
    value: Money = Field(description="at the end of the period")
    security_ids: list[int] = Field(description="the held or traded securities it covers")
    period: PeriodOut | None = Field(description="None for the property and cash rows")


class ReturnsOut(BaseModel):
    by: Literal["year", "security", "tag"]
    end: date
    rows: list[PeriodOut]
    all_time: list[PeriodOut] = Field(
        description="by year: each scope's whole history (each account, and the total)"
    )
    tags: list[TagReturnOut] = Field(
        default_factory=list,
        description="by tag: each tag with a security in the scope, then untagged, "
        "property and cash",
    )
    overlap: bool = Field(
        default=False,
        description="by tag: a security is in more than one tag, so the rows can count it twice",
    )
    properties: list[PropertyEstimateOut] = Field(
        description="the properties in scope, with what their estimated values rest on"
    )
    problems: Notes
    year_end_transfers: Notes = Field(
        default_factory=list,
        description="by year: confirmed cash transfers between the total's accounts in a foreign "
        "currency (not the report's) that crossed a year end: the exchange-rate change while "
        "the money was in transit is in neither year's return (not problems)",
    )
    left_out: list[int] = Field(
        description="by year: accounts the total leaves out because they can't be computed "
        "with the others (empty when the total is complete)"
    )
    outdated: list[OutdatedOut] = Field(
        description="accounts computed only up to an earlier day, or without a report, with why"
    )
    estimated_history: list[EstimatedHistoryOut] = Field(
        description="accounts whose figures here include days estimated from statements "
        "dated before their transactions"
    )
    estimated_prices: Notes = Field(
        description="by year: a warning per account with days on which roughly estimated prices "
        "make up more than a fifth of its value, from the first to the last (its figures are "
        "computed, so it isn't in `problems`)"
    )
    approximate: list[ApproximateOut] = Field(
        description="prices and rates that were estimated, grouped by security or currency"
    )


FundFeeStateOut = Literal["none", "full", "minimum", "unknown"]

_FUND_FEES = (
    "estimated fund fees inside the prices over the same days (daily value x yearly fee % / 365), "
    "part of `total`; None when `fund_fees_state` is `unknown` (funds held, none of it could be "
    "counted: `total` is then the paid costs alone)"
)
_FUND_FEES_STATE = (
    "`none`: no fund held (0); `full`; `minimum`: days left out for a holding that has no fee "
    "figure or can't be valued, so `total` is at least this; `unknown`: funds held but nothing "
    "counted, `total` is the paid costs and at least that"
)


class PropertyCostOut(BaseModel):
    """What a property's running costs of one kind came to."""

    item: PropertyItem
    amount: Money


_PROPERTY_COSTS = (
    "the running costs of the properties: management, repairs, insurance, property tax, "
    "accounting and others; never money put into a property"
)


_MORTGAGE_INTEREST = (
    "interest paid on mortgages, with its indexation: each month's where the bank's notice gives "
    "it, and the rest of a statement's year at its end"
)
_MORTGAGE_PARTIAL = (
    "some of what the mortgages cost isn't known for these days: a month with no notice and no "
    "statement yet, or a year's amount that only counts at its end; `total` is then a minimum"
)
_MORTGAGE_FEES = "the other payments, early repayment fees and late interest on those statements"


class YearFiguresOut(BaseModel):
    account_id: int | None = Field(description="None in `totals`: the whole scope")
    year: int
    start: date
    end: date
    trading: Money
    account_fees: Money
    crypto: Money
    property_costs: Money = Field(description=_PROPERTY_COSTS)
    property_costs_by_item: list[PropertyCostOut] = Field(
        description="`property_costs` by kind, those there are"
    )
    mortgage_interest: Money = Field(description=_MORTGAGE_INTEREST)
    mortgage_fees: Money = Field(description=_MORTGAGE_FEES)
    mortgage_partial: bool = Field(description=_MORTGAGE_PARTIAL)
    fund_fees: Money | None = Field(description=_FUND_FEES)
    fund_fees_state: FundFeeStateOut = Field(description=_FUND_FEES_STATE)
    fund_fees_share: float | None = Field(
        description="`fund_fees` of the average value (as `share`); None when unknown, without "
        "an average value or with an account left out"
    )
    total: Money = Field(
        description="trading + account fees + crypto + property costs + mortgage interest and "
        "fees + fund fees, exactly"
    )
    total_is_minimum: bool = Field(
        description="`total` (and `pace`) is at least this, from one of two causes: the fund fees "
        "are `minimum` or `unknown` (the share then stays a minimum too), or an account is left "
        "out (`accounts_left_out`: its costs are missing, and so are its assets, so there is no "
        "share)"
    )
    average_value: Money | None
    share: float | None = Field(
        description="`total` of the average value; not annualized; a minimum when only the fund "
        "fees are; None when a month can't be valued or an account is left out (its assets are "
        "missing from the average too: never a share of a smaller base)"
    )
    accounts_left_out: list[int] = Field(
        description="accounts in scope whose costs in this period aren't known, or not for all "
        "of it: they couldn't be computed and may have been open during it, or their data is "
        "known only to an earlier day. So `total` is at least this. Empty in `rows`"
    )


class YearCostsOut(YearFiguresOut):
    funds_without_fee: list[int] = Field(
        description="securities held on a day of this period with no fee figure that day"
    )
    funds_unvalued: list[int] = Field(
        description="securities held on a day of this period that couldn't be valued"
    )


class SumFiguresOut(BaseModel):
    """Costs over a period of the whole scope."""

    start: date
    end: date
    trading: Money
    account_fees: Money
    crypto: Money
    property_costs: Money = Field(description=_PROPERTY_COSTS)
    property_costs_by_item: list[PropertyCostOut] = Field(
        description="`property_costs` by kind, those there are"
    )
    mortgage_interest: Money = Field(description=_MORTGAGE_INTEREST)
    mortgage_fees: Money = Field(description=_MORTGAGE_FEES)
    mortgage_partial: bool = Field(description=_MORTGAGE_PARTIAL)
    fund_fees: Money | None = Field(description=_FUND_FEES)
    fund_fees_state: FundFeeStateOut = Field(description=_FUND_FEES_STATE)
    fund_fees_share: float | None = Field(
        description="`fund_fees` of the average value (as `share`); None when unknown, without "
        "an average value or with an account left out"
    )
    total: Money = Field(
        description="trading + account fees + crypto + property costs + mortgage interest and "
        "fees + fund fees, exactly"
    )
    total_is_minimum: bool = Field(
        description="`total` (and `pace`) is at least this, from one of two causes: the fund fees "
        "are `minimum` or `unknown` (the share then stays a minimum too), or an account is left "
        "out (`accounts_left_out`: its costs are missing, and so are its assets, so there is no "
        "share)"
    )
    share: float | None = Field(
        description="`total` of the period's average value; not annualized; a minimum when only "
        "the fund fees are; None when a month can't be valued or an account is left out"
    )
    pace: Money | None = Field(
        description="this year to date: `total` at this rate for a year (none under 30 days); "
        "a minimum when `total` is"
    )
    pace_share: float | None = Field(description="the pace as a share of the average value")
    accounts_left_out: list[int] = Field(
        description="accounts in scope whose costs in this period aren't known, or not for all "
        "of it: they couldn't be computed and may have been open during it, or their data is "
        "known only to an earlier day. So `total` is at least this. Empty in `rows`"
    )


class CostSumOut(SumFiguresOut):
    """Costs over a period of the whole scope."""

    funds_without_fee: list[int] = Field(
        description="securities held on a day of this period with no fee figure that day"
    )
    funds_unvalued: list[int] = Field(
        description="securities held on a day of this period that couldn't be valued"
    )


class CostsOut(BaseModel):
    currency: str
    end: date
    left_out: list[int] = Field(description="accounts in no figure here")
    outdated: list[OutdatedOut] = Field(
        description="accounts counted only up to an earlier day, or without a report, with why"
    )
    rows: list[YearCostsOut] = Field(description="each account, each calendar year")
    totals: list[YearCostsOut] = Field(description="the whole scope, each calendar year")
    to_date: CostSumOut | None = Field(description="this year, from 1 January to the end")
    same_period_last_year: CostSumOut | None = Field(
        description="the accounts in `to_date` over the same days a year earlier"
    )
    all_time: CostSumOut | None
    estimates: list[EstimateOut] = Field(
        description="accounts in scope with months estimated from their track (counted here)"
    )
    properties: list[PropertyEstimateOut] = Field(
        description="the properties in scope, with what their estimated values rest on"
    )
    problems: Notes
    approximate: list[ApproximateOut] = Field(
        description="prices and rates that were estimated, grouped by security or currency"
    )


class HoldingClassPartOut(BaseModel):
    """A part of a holding's value in a class; the parts add up to the holding's value."""

    asset_class: AssetClass | Literal["leverage"] = Field(
        description="`leverage` is the negative part of a fund whose parts pass 100%"
    )
    value: Money
    share_of_holding: float | None = Field(description="a fraction of the holding's value")


class HoldingOut(BaseModel):
    account_id: int
    security_id: int | None = Field(description="None for cash")
    currency: str = Field(description="what it's quoted in")
    value: Money
    quantity: Money | None = Field(
        description="units held, exact (up to 8 decimals for crypto); None for cash"
    )
    price: Money | None = Field(
        description="per unit, in `currency`, as the value used it; None for cash"
    )
    weight: float | None = Field(description="of the net total")
    share: float | None = Field(description="of the exposure; None for a loan (negative cash)")
    stock_share: float | None = Field(
        description="its share in stocks, a fraction (above 1 for a leveraged fund); None is "
        "unknown, never 0 (a fund with no figure, a pension or gemel balance, a loan)"
    )
    stock_basis: str | None = Field(
        description="where `stock_share` came from: manual, funder, classification, band, "
        "kind_default, track_mix (a linked pension track's stock exposure, else its stocks line), "
        "or kind (settled by its kind: cash, crypto, a stock)"
    )
    stock_estimated: bool = Field(description="`stock_share` is an estimate (not a reported one)")
    fund_balance: bool = Field(
        description="cash that is a managed fund's balance, not cash: a pension, gemel or "
        "hishtalmut account that has never held a security"
    )
    is_property: bool = Field(description="a property, not cash: named by its account")
    is_mortgage: bool = Field(description="what is owed on a property: a loan, not a margin loan")
    is_owed_to_seller: bool = Field(
        False, description="of what is owed on a property, the part of its price still to pay to "
        "the seller, not its mortgage"
    )  # fmt: skip
    classes: list[HoldingClassPartOut] = Field(
        description="its value by asset class (empty for a loan, which is not exposure)"
    )
    region: Region | None = Field(description="None for a loan")
    style: Style | None = Field(description="None for a loan")
    manager: ManagerOut | None = Field(description="None for a loan")
    class_source: Source | None = Field(description="where the class came from; None for a loan")
    class_estimated: bool = Field(description="the class parts rest on an estimated figure")
    class_as_of: date | None = Field(description="the date of the figures the class parts use")
    manual: bool = Field(description="a dimension comes from the user's own tag")


class SliceOut(BaseModel):
    """Exposure in one currency or one account (loans left out)."""

    key: str = Field(description="the currency, or the account's id")
    value: Money
    share: float | None = Field(description="of the exposure")
    stock_share: float | None = Field(
        description="account slices: the account's weighted share in stocks (None: no figure)"
    )
    stock_coverage: float | None = Field(
        description="account slices: the part of its exposure that has a stock figure"
    )


class ClassSliceOut(BaseModel):
    """Exposure in one asset class. `leverage` is the negative line that makes the classes add up
    to the exposure where funds hold more than 100% in their classes."""

    key: str = Field(description="an AssetClass value, or leverage")
    value: Money
    share: float | None = Field(description="of the exposure (negative for leverage)")
    estimated: bool = Field(description="some of it rests on an estimated figure")
    guaranteed_value: Money = Field(description="bonds only: of which designated (guaranteed)")
    guaranteed_share: float | None = Field(
        description="`guaranteed_value` as a fraction of the exposure; None without one"
    )


class DimSliceOut(BaseModel):
    """Exposure in one region, style or manager, largest first."""

    key: str
    name: str | None = Field(description="a manager's name as first seen")
    security_id: int | None = Field(
        description="a share or bond held directly (its own slice): the security, to name it as "
        "the UI does"
    )
    value: Money
    share: float | None = Field(description="of the exposure")


class ConcentrationLineOut(BaseModel):
    key: str = Field(description="security:<id> or manager:<name>")
    security_id: int | None
    account_id: int | None = Field(description="a property: the account it is")
    manager: str | None
    value: Money
    share: float | None = Field(description="of the exposure")


class BucketOut(BaseModel):
    value: Money
    share: float | None = Field(description="of the exposure")


class ConcentrationOut(BaseModel):
    """What the exposure leans on: the top lines (a direct share or bond, a coin, a non-broad
    fund's manager), the diversified part (broad, bond and money market funds, pension and gemel
    balances) and cash, which is never flagged."""

    lines: list[ConcentrationLineOut] = Field(description="the top 10, largest first")
    diversified: BucketOut
    cash: BucketOut
    top5_share: float | None
    top10_share: float | None
    over: list[str] = Field(description="the keys of the lines above 25% of the exposure")


class StockShareOut(BaseModel):
    """Σ(value x stock %) / Σ(value) over the holdings that have a figure (loans left out)."""

    share: float | None = Field(description="a fraction (above 1 with leveraged funds)")
    coverage: float | None = Field(
        description="the value of the holdings with a figure over the exposure"
    )


class CurrencyExposureSliceOut(BaseModel):
    key: str = Field(
        description="a currency code, `foreign` (every currency but the shekel, not told apart), "
        "`unknown` or `leverage` (the excess of an FX figure above 100: negative, or positive "
        "for a fund held short)"
    )
    value: Money
    share: float | None = Field(description="of the exposure")
    estimated: bool = Field(description="rests on an exposure band or a pension track's mix")


class AllocationOut(BaseModel):
    day: date
    currency: str
    total: Money = Field(description="net worth: exposure plus loans")
    exposure: Money = Field(description="what is held in the market, loans left out")
    margin: Money = Field(
        description="the loans: negative cash balances and mortgages, zero or negative"
    )
    mortgages: Money = Field(description="the part of `margin` owed on properties")
    stocks: StockShareOut = Field(description="the whole scope's weighted share in stocks")
    holdings: list[HoldingOut]
    by_currency: list[SliceOut] = Field(
        description="exposure per currency the holding is quoted in (cash: its own), largest first"
    )
    by_currency_exposure: list[CurrencyExposureSliceOut] = Field(
        description="exposure per currency it really leans on: funds by their FX figure, "
        "largest first, `unknown` and `leverage` last"
    )
    by_account: list[SliceOut] = Field(description="exposure per account, largest first")
    by_class: list[ClassSliceOut] = Field(
        description="exposure per asset class in a fixed order, non-zero only"
    )
    by_region: list[DimSliceOut]
    by_style: list[DimSliceOut]
    by_manager: list[DimSliceOut]
    concentration: ConcentrationOut
    estimates: list[EstimateOut] = Field(
        description="accounts in scope with months estimated from their track (counted here)"
    )
    properties: list[PropertyEstimateOut] = Field(
        description="the properties in scope, with what their estimated values rest on"
    )
    problems: Notes
    left_out: list[int] = Field(
        description="ids of the accounts in scope left out of every figure here (they never had "
        "a value), in account order; the reasons are in `problems`"
    )
    outdated: list[OutdatedOut] = Field(
        description="accounts counted at a value that isn't today's, with why"
    )
    estimated_history: list[EstimatedHistoryOut] = Field(
        description="accounts whose figures here include days estimated from statements "
        "dated before their transactions"
    )
    approximate: list[ApproximateOut] = Field(
        description="prices and rates that were estimated, grouped by security or currency"
    )


class PointOut(BaseModel):
    day: date
    value: Money
    contributions: Money = Field(description="the opening value plus net money in, to this day")
    gain: Money = Field(description="value - contributions")


class SeriesOut(BaseModel):
    currency: str
    points: list[PointOut]
    since: date | None = Field(
        description="the first day any account in scope can be valued on every day from, whatever "
        "`start` is: later than the summary's `since` when its return reaches further back"
    )
    left_out: list[int] = Field(description="accounts in no point; the reasons are in `problems`")
    outdated: list[OutdatedOut] = Field(
        description="accounts counted at a value that isn't today's, with why"
    )
    estimates: list[EstimateOut] = Field(
        description="accounts in scope with months estimated from their track (counted here)"
    )
    properties: list[PropertyEstimateOut] = Field(
        description="the properties in scope, with what their estimated values rest on"
    )
    problems: Notes
    estimated_history: list[EstimatedHistoryOut] = Field(
        description="accounts whose figures here include days estimated from statements "
        "dated before their transactions"
    )
    approximate: list[ApproximateOut] = Field(
        description="prices and rates that were estimated, grouped by security or currency"
    )


class WindowOut(BaseModel):
    start: date
    end: date


class MessageOut(BaseModel):
    level: Literal["warning", "fail"]
    text: str = Field(description="English wording, for a code the UI doesn't know")
    code: str
    params: dict[str, str | int]


class RebuildNoteOut(BaseModel):
    """Something to know before a rebuild: a file it needs is missing (a warning: it can't run),
    or securities it would merge (info). `code` and `params` as for any note."""

    level: Literal["warning", "info"]
    code: str
    params: dict[str, str | int]
    text: str = Field(description="English wording, for a code the UI doesn't know")


class AccountHealthOut(BaseModel):
    account_id: int
    label: str
    status: Literal["ok", "warning", "fail"]
    segments: list[WindowOut] = Field(description="the periods the transactions cover")
    start: date | None = Field(description="T: the first day the positions are known")
    anchor: date | None = Field(description="the holdings report the history is checked against")
    missing: list[WindowOut] = Field(description="gaps that break the chain from the anchor")
    notes: list[str]
    messages: list[MessageOut]
    data_as_of: date | None = Field(description="the last day its transactions cover")
    cadence: ReportCadence = Field(
        description="the report expected: monthly, quarterly, yearly, on fetch"
    )
    cadence_is_default: bool = Field(description="detected from the source, not set")
    due_through: date | None = Field(
        description="the last day of the first period its data doesn't reach"
    )
    due_by: date | None = Field(
        description="when that period's data is due (or was, when stale); None with no data"
    )
    stale: bool = Field(description="its data is behind what was due by today")
    closed: bool = Field(
        description="it ended empty and the user said it is closed: nothing is due (`stale` is "
        "false, `due_through` and `due_by` are null); its history counts as before"
    )
    held_imports: int = Field(description="files waiting for an answer (unknown actions)")
    estimate: EstimateOut | None = Field(
        description="months after its latest report estimated from its linked track (counted "
        "in its value); never a covered period: `data_as_of` and `stale` don't change"
    )


class ClosedOut(BaseModel):
    """An account whose data ends with nothing in it, that is asked about or answered."""

    account_id: int
    data_as_of: date = Field(
        description="the day its data ends (capped at today): an answer is for this data only"
    )
    answer: Literal["closed", "kept_open"] | None = Field(
        description="what the user said for this data: closed, or keep expecting reports"
    )
    open: bool = Field(description="a question to ask: overdue, empty and not answered")


class ClosedIn(BaseModel):
    closed: bool = Field(description="yes (closed) or no (keeps expecting reports)")
    data_as_of: date = Field(description="the day the question was shown for (ClosedOut)")


class QuietOut(BaseModel):
    account_id: int
    start: date
    end: date
    last_trade: date | None
    question: str


class FundFeeQuestionOut(BaseModel):
    """A held fund with no fee figure from any source: the answer is a manual entry in the
    security's drawer. The links are for the user to open (tik never fetches them)."""

    security_id: int
    name: str
    tase_number: str | None
    note: NoteOut
    ask_ticker: bool = Field(
        description="true when the question is the security's ticker (a foreign fund with none), "
        "answered in the drawer too"
    )
    tase_url: str | None = Field(
        description="the security's page on the TASE site (only a number TASE lists: a foreign "
        "security's number is the bank's own)"
    )
    maya_url: str | None = Field(description="the fund's page on Maya (mutual funds)")
    yahoo_ticker: str | None = Field(
        description="a foreign security's Yahoo ticker, when it has one (old#547)"
    )
    yahoo_url: str | None = Field(description="its page on Yahoo Finance")


class SameFundIn(In):
    """The answer, with the pair it is about (as `SameFundOut` showed it)."""

    survivor_id: Id
    duplicate_id: Id
    same: bool = Field(description="yes: they are one fund, joined for good; no: never ask again")


class SameFundOut(BaseModel):
    """Two entries that look like one fund bought abroad: the question "are they the same fund?".
    The survivor is the entry with no ISIN, which takes the duplicate's ISIN on yes. `shared`:
    other portfolios hold one of them too, so only an admin is asked and yes changes it for
    everyone."""

    survivor_id: int
    duplicate_id: int
    shared: bool
    note: NoteOut


type KindAnswer = Literal["bond", "mutual_fund", "money_market", "stock", "etf"]


class KindIn(In):
    """What a security that `listKindQuestions` asks about is."""

    security_id: Id
    kind: KindAnswer
    replaces: KindAnswer | None = Field(
        default=None, description="the answer shown, when this changes it; null for the first one"
    )


class FundHoldingsOut(BaseModel):
    """What tik knows a fund holds today (#280): the user's own asset class, and the stock and bond
    figures with their basis, as the drawer's fund details read them. All null: nothing is known,
    so the fund counts as unclassified."""

    asset_class: AssetClass | None = Field(description="the class the user set, if any")
    stocks: FundFigureOut | None
    bonds: FundFigureOut | None


class KindQuestionOut(BaseModel):
    """A TASE security that no list has and no source prices: the question "what is it?", or the
    answer given (`answer`), which can be changed. `shared`: several portfolios hold it, so only
    an admin is asked, in any portfolio, and the answer changes it for everyone; the note has no
    `security_id` where this portfolio doesn't hold it. `holdings`: for one this portfolio holds
    that was answered "mutual fund", what tik knows it holds (not a question: nothing waits on
    it); else null. `found`: `answer` is nobody's, the refresh found that a foreign security is a
    bond; listed for an admin only, who can correct it whatever their role."""

    security_id: int
    shared: bool
    answer: SecurityKind | None
    note: NoteOut
    holdings: FundHoldingsOut | None = None
    found: bool = False


class TrackFileSuggestionOut(BaseModel):
    """A pension account with no track data to look its balance through by: what it misses and the
    steps left for it. The links are for the user to open (tik never fetches them)."""

    account_id: int
    note: NoteOut = Field(description="what the account misses")
    steps: list[Literal["tracks_csv", "answer", "answer_again", "mix"]] = Field(
        description="what is left to do, in order: add the list of tracks (CSV), answer which "
        "track the account is in (again, after none of these), add the asset mix (XML)"
    )
    track_id: int | None = Field(description="the track the account is linked to")
    track_name: str | None
    report_track: str | None = Field(
        description="not linked: the track the latest yearly report names"
    )
    tracks_url: str = Field(description="where the list of tracks (CSV) is downloaded by hand")
    pensia_url: str = Field(description="where the asset-mix XML is downloaded by hand")


class HistoryCutOut(BaseModel):
    """An account whose history a security with no price cuts short."""

    account_id: int
    account: str
    history_from: date = Field(description="the day its history counts from without the prices")
    restores_from: date | None = Field(
        description="the day it can count from with them; null when something else is missing too, "
        "or when the day depends on what the prices are"
    )


class MissingOut(BaseModel):
    """Something the figures can't count an account's days without, and what would bring it."""

    account_id: int
    note: NoteOut
    fix: Fix | None = Field(
        description="price: its ticker, or a price entered by hand; price_file: its price history "
        "from Maya or TASE's site (a suggestion in `/health/prices`); rate: refresh the market "
        "data; statement: a monthly statement that shows it; null when tik can't tell"
    )
    restores_from: date | None = Field(
        description="the day the account's history would start from with a price for the security, "
        "when that alone cuts it and the day doesn't depend on what the price is"
    )


class PriceGapOut(BaseModel):
    """A fund or a bond held on days whose price is estimated between two known prices, or missing:
    its price history from Maya or TASE's site would give exact values."""

    security_id: int
    name: str
    tase_number: str
    days: int
    first: date
    last: date
    range_start: date  # the dates to choose on the page: a week either side, not past today
    range_end: date
    site: Site = Field(description="where its price file is: Maya (a fund) or TASE's site (a bond)")
    url: str = Field(description="its page there, with the dates filled in")
    missing: int = Field(description="of `days`, those with no price at all")
    missing_first: date | None
    missing_last: date | None
    cuts: list[HistoryCutOut] = Field(
        description="the accounts whose history it cuts, which the file would bring back"
    )
    money_market: bool = Field(
        description="a money-market fund: the effect of its estimates is small, so the file "
        "is worth adding but not urgent"
    )


class QuietIn(In):
    account_id: Id
    start: date
    end: date


class SplitQuestionOut(BaseModel):
    """A security whose units changed a lot between two statements from before the transactions
    while its price moved the other way: a split or bonus, or a trade?"""

    account_id: int
    security_id: int
    security_name: str
    start: date = Field(description="the statement before the change")
    end: date = Field(
        description="the statement after it, or the day before the transactions begin"
    )
    units_before: str
    units_after: str


class SplitAnswerOut(BaseModel):
    """An answer given (to change it). `split`: a split or bonus; else a trade."""

    id: int
    account_id: int
    security_id: int
    security_name: str
    start: date
    end: date
    split: bool


class SplitsOut(BaseModel):
    questions: list[SplitQuestionOut]
    answered: list[SplitAnswerOut]


class SplitAnswerIn(In):
    account_id: Id
    security_id: Id
    start: date
    end: date
    split: bool


class PairOut(BaseModel):
    out_id: int
    in_id: int
    security_id: int
    quantity: str
    business_days: int


class CashPairOut(BaseModel):
    """Money out of one account and into another of the portfolio's, a few days apart: one move?"""

    out_id: int
    in_id: int
    sender_id: int
    account_id: int
    currency: str
    out_amount: str
    in_amount: str
    out_date: date
    in_date: date
    business_days: int


class PairIn(In):
    out_id: Id
    in_id: Id


class QuietPeriodOut(BaseModel):
    """A confirmed quiet period (to change the answer)."""

    id: int
    account_id: int
    start: date
    end: date
    confirmed_at: datetime


class ArrivalOut(BaseModel):
    out_id: int
    sender_id: int
    account_id: int = Field(description="an account that fits: confirming names it")
    accounts: list[int] = Field(
        description="every account that fits this transfer (one row each): with several, ask "
        "which one received them"
    )
    security_id: int
    quantity: str
    value_date: date
    question: str


class UnmatchedOut(BaseModel):
    """A transfer out no account fits: ask what happened to the units."""

    out_id: int
    sender_id: int
    security_id: int
    quantity: str
    value_date: date
    question: str


class OutcomeIn(In):
    out_id: Id
    outcome: TransferOutcome = Field(
        description="units: sold (the money left), given (to someone else) or elsewhere (an "
        "account not in tik); a cash withdrawal: not_a_transfer. The row stays money out"
    )
    in_id: Id | None = Field(
        default=None,
        description="not_a_transfer: the deposit the answer is given for, so it covers that pair "
        "only and a later deposit that fits is suggested again; left out, it covers every deposit",
    )


class AnswerOut(BaseModel):
    """An answer the user gave about a transfer out; undoing it returns the question."""

    out_id: int
    kind: Literal["pair", "arrival", "outcome"]
    in_id: int | None = Field(description="the other side (a pair or an arrival)")
    account_id: int | None = Field(description="the receiving account (a pair or an arrival)")
    outcome: TransferOutcome | None
    security_id: int | None
    quantity: str | None
    value_date: date
    amount: str | None = Field(default=None, description="cash: what left the account")
    currency: str | None = Field(default=None, description="cash: its currency")
    deposit_account_id: int | None = Field(
        default=None, description="not_a_transfer given for one deposit: the account it is in"
    )
    deposit_date: date | None = None
    deposit_amount: str | None = Field(default=None, description="that deposit's amount")


class ArrivalIn(In):
    out_id: Id
    account_id: Id


class TransfersOut(BaseModel):
    pairs: list[PairOut] = Field(description="both sides reported: link them")
    cash_pairs: list[CashPairOut] = Field(
        description="money out of one account and into another: link them"
    )
    arrivals: list[ArrivalOut] = Field(description="only the sender reported: add the arrival")
    unmatched: list[UnmatchedOut] = Field(
        description="only the sender reported and no account fits: what happened to them?"
    )
    answered: list[AnswerOut] = Field(description="the portfolio's answers, to change one")


class OpenCountsOut(BaseModel):
    """What Data's badge counts (old#557), from the same checks the Data page lists."""

    questions: int = Field(
        description="open questions: quiet periods, transfers out, splits, tracks, closed "
        "accounts, same-fund pairs and securities of unknown kind (the currency and security "
        "questions are an admin's own)"
    )
    held_files: int = Field(
        description="files assigned to an account and held for an answer about unknown actions"
    )
    stale: int = Field(description="accounts whose expected report is overdue and hold no file")


class TrackCandidateOut(BaseModel):
    track_id: int
    name: str | None
    last_month: date | None = Field(description="the first day of the last month with a return")


class TrackLinkOut(BaseModel):
    """A pension account's investment track: the question (is it this one?) and the answer."""

    account_id: int
    fund_type: Literal["comprehensive", "supplementary"]
    report_name: str | None = Field(description="the track the latest yearly report names")
    report_year: int | None = Field(description="the year of that report")
    suggested_id: int | None = Field(description="the track whose name best matches the report's")
    linked_id: int | None = Field(description="the track the account is linked to")
    answered: bool = Field(description="answered once; with no `linked_id`: none of these")
    open: bool = Field(
        description="to ask: never answered, or a newer yearly report names another track"
    )
    candidates: list[TrackCandidateOut] = Field(
        description="the company's tracks of this fund type: the suggested one first, then by name"
    )
    estimate: EstimateOut | None


class TrackLinkIn(In):
    track_id: Id | None = Field(description="None: none of these")
