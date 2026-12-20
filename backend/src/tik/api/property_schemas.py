"""Request and response bodies of the property routes. Money as strings."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from tik.analytics.loan_interest import InterestBasis
from tik.api.analytics_schemas import PropertyEstimateOut, ReturnOut
from tik.api.schemas import In, Money, MoneyText, Name, Out
from tik.db.enums import AddressCheck, Occupancy, PropertyValueKind

City = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Street = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


# In: an amount written as a string; `tik.properties` checks it.
Amount = Annotated[MoneyText, Field(max_length=32)]


class PropertyValueIn(In):
    date: date
    month_only: bool = Field(
        False, description="only the month is known: kept as its first day, shown as the month"
    )
    amount: Amount = Field(description="in the property's currency, as a decimal string")
    kind: PropertyValueKind = Field(
        description="purchase: the price paid, without the costs of buying (at most one)"
    )


class PropertyValueOut(Out):
    id: int
    date: date
    month_only: bool
    amount: Money
    kind: PropertyValueKind


class PropertyIn(In):
    name: Name
    country: Literal["IL", "US"] = Field(description="sets the currency: ILS or USD")
    occupancy: Occupancy = Field(
        description="rented or lived in; a home its owner lives in counts in the value and in no "
        "return"
    )
    first_value: PropertyValueIn = Field(
        description="the purchase, or the value known on a day: its returns start there"
    )
    city: City | None = Field(
        None, description="in Israel it chooses the index; without one the value stays flat"
    )
    street: Street | None = None
    area_sqm: Amount | None = None
    has_mortgage: bool | None = Field(None, description="null: not said")
    index_series: str | None = Field(
        None,
        max_length=32,
        description="the house-price index that carries the value (`/properties/places`); left "
        "out: the city's; null: none, so the value stays flat",
    )

    purchase_costs: Amount | None = Field(
        None, description="purchase tax, lawyer, broker: only with a purchase"
    )
    current_value: PropertyValueIn | None = Field(
        None, description="what it was worth on a later day, if that is known too"
    )


class PropertyPatch(In):
    name: Name | None = None
    first_value: PropertyValueIn | None = Field(
        None, description="corrects the value it starts from: the purchase, or the first one"
    )
    purchase_costs: Amount | None = None
    occupancy: Occupancy | None = None
    city: City | None = None
    street: Street | None = None
    area_sqm: Amount | None = None
    has_mortgage: bool | None = None
    index_series: str | None = Field(None, max_length=32)


class PropertyLocationOut(Out):
    check: AddressCheck | None = Field(
        description="how far the lookup of the address got; null: it wasn't looked up"
    )
    matched: str | None = Field(description="the address found; suggested: ask whether it is it")
    latitude: float | None = Field(description="only once the address is confirmed")
    longitude: float | None


class AddressAnswerIn(In):
    matched: str = Field(max_length=600, description="the suggested address the user was asked of")
    correct: bool


class MortgageMonthOut(Out):
    month: date = Field(description="its first day")
    paid: Money | None = Field(description="all its loans' payments; None without a statement")
    interest: Money | None = Field(
        description="without indexation; None when not known. With the basis unknown it is at "
        "least this: another bank account's notice of the month is missing"
    )
    basis: InterestBasis = Field(
        description="notice (the bank's), worked_out (the year's statement less the other months') "
        "or unknown"
    )


class MortgageYearOut(Out):
    """A year of a property's mortgage, all its loans together."""

    year: int
    statement: bool = Field(description="whether the year's statement is in")
    months: list[MortgageMonthOut] = Field(description="those with a payment or a notice")
    paid: Money | None = Field(description="None without a statement, like the next two")
    principal: Money | None = Field(description="repaid, with its indexation")
    indexation: Money | None = Field(description="of the interest")
    interest: Money = Field(
        description="the statement's, else what the notices add up to; without indexation"
    )
    fees: Money
    rest: Money = Field(description="the part of `interest` that no month has")
    rest_months: int = Field(description="how many months `rest` is of")
    difference: Money = Field(
        description="the year's notices less the statement's interest, when that is more than "
        "rounding; the statement counts"
    )


class MortgageOut(Out):
    years: list[MortgageYearOut] = Field(description="the newest first")
    missing_notices: list[date] = Field(
        description="the months (first days) whose notice would show their interest: out by now, "
        "and not dismissed"
    )


class PropertyOut(Out):
    account_id: int = Field(description="the property is this account; its id names it here")
    name: str
    country: str
    currency: str
    city: str | None
    street: str | None
    area_sqm: Money | None
    occupancy: Occupancy
    has_mortgage: bool | None
    index_series: str | None
    purchase_costs: Money | None = Field(
        description="as typed with the purchase; a file's rows of them count instead"
    )
    location: PropertyLocationOut
    values: list[PropertyValueOut] = Field(description="the entered ones, the oldest first")
    estimate: PropertyEstimateOut | None = Field(description="what it is worth today")
    mortgage: MortgageOut | None = Field(
        description="what its mortgage cost; None with no statement or notice of it"
    )
    rows: int = Field(
        description="how many rows of files are recorded on it, a mortgage's monthly notice "
        "and a loan's yearly figures counting as one each: deleting it deletes them"
    )


class TownOut(Out):
    he: str
    en: str
    series: str


class IndexAreaOut(Out):
    series: str
    name: str


class PlacesOut(Out):
    towns: list[TownOut]
    areas: list[IndexAreaOut]
    national: str
    israeli: list[str] = Field(description="every Israeli series, the national one among them")


class PropertyPeriodOut(Out):
    """A property's own return over a calendar year, or the part of it it was held, as if bought
    without a loan. Money in its own currency."""

    start: date
    end: date
    partial: bool
    put_in: Money = Field(description="money put into it: price, purchase costs, renovations")
    change: Money = Field(description="the change in value, less the money put in (estimated)")
    net_rent: Money | None = Field(
        description="rent less running costs, without mortgage interest; null when lived in, as "
        "are the three returns that use it"
    )
    income: float | None
    capital: float | None = Field(description="estimated; null when no money was in it")
    total: float | None = Field(description="income + capital")
    yield_on_cost: float | None = Field(
        description="net rent over the money put in by the period's end; null without a purchase"
    )
    total_ils: float | None = Field(
        description="the total in shekels, for a property in another currency; null without rates"
    )


class CashOnCashOut(Out):
    """A year's cash after the mortgage, out of the owner's own money in the property. In the
    property's currency."""

    start: date
    end: date
    net_rent: Money = Field(description="rent less running costs, without mortgage interest")
    paid: Money = Field(description="the mortgage's payments in it, principal and interest")
    left: Money = Field(description="net_rent - paid")
    own_money: Money | None = Field(
        description="the money put in by its end, less what was borrowed at the purchase; null "
        "when either isn't known"
    )
    rate: float | None = Field(
        description="left / own_money, not annualized; null without `own_money`, or when none of "
        "the money was the owner's"
    )


class PropertyFiguresOut(Out):
    account_id: int
    value_ils: Money | None = Field(description="null without an exchange rate")
    owed_ils: Money | None = Field(
        description="owed on its mortgage, in shekels; 0 without a statement of one, null without "
        "an exchange rate or while what it owes isn't known"
    )
    equity_ils: Money | None = Field(description="value_ils - owed_ils")
    cash_on_cash: CashOnCashOut | None = Field(
        description="of the latest year with a mortgage statement and some rent recorded in it; "
        "null without one, for a home its owner lives in, or with nothing owed today"
    )
    periods: list[PropertyPeriodOut] = Field(description="by calendar year, the oldest first")
    first_value: Money | None = Field(description="what it starts from, without a purchase")
    put_in: Money = Field(description="all the money put into it")
    change: Money = Field(description="in value since its start, less the money put in")
    net_rent: Money | None
    purchase_costs: Money = Field(description="those counted; 0 when none are known")
    costs_in_rows: bool = Field(description="they come from a file's rows")
    last_rent: date | None
    held: Money = Field(
        description="cash a manager holds for the owner: in the account's value, not in this one"
    )
    xirr: ReturnOut | None = Field(
        description="since its start, as on Returns; null for a home its owner lives in"
    )
    xirr_ils: ReturnOut | None = Field(
        description="in shekels, for a property in another currency; null without the rates"
    )


class PropertiesFiguresOut(Out):
    end: date
    value: Money = Field(description="all the properties, in shekels, but those in `left_out`")
    owed: Money = Field(
        description="on their mortgages, in shekels, but those whose `owed_ils` is null"
    )
    equity: Money = Field(
        description="value less what is owed, in shekels, but those whose `equity_ils` is null"
    )
    left_out: list[int] = Field(description="account ids with no exchange rate")
    properties: list[PropertyFiguresOut]
