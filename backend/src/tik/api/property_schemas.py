"""Request and response bodies of the property routes. Money as strings."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from tik.analytics.comparable_sales import Sale
from tik.analytics.loan_interest import InterestBasis
from tik.api.analytics_schemas import PropertyEstimateOut, ReturnOut
from tik.api.schemas import Id, In, Money, MoneyText, Name, Out
from tik.db.enums import AddressCheck, CostKind, Occupancy, PaidBy, PropertyValueKind
from tik.ingest.sales_file import Match, SalesRead
from tik.land_parcel import STORED

City = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Street = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


Day = date  # where a field named `date` hides the type

# In: an amount written as a string; `tik.properties` checks it.
Amount = Annotated[MoneyText, Field(max_length=32)]

LandParcel = Annotated[
    str,
    Field(
        max_length=32,
        description="its block, parcel and sub-parcel in Israel's land registry, such as "
        "10001-20-3, to tell the sales in its building; the sub-parcel may be left out",
    ),
]


class SalePartIn(In):
    price: Amount
    share: Amount


class SaleIn(In):
    """A similar home that was sold, as a list of deals shows it."""

    date: date
    area_sqm: Amount = Field(description="the whole home's, also when only a part was sold")
    price: Amount = Field(
        description="what was paid for the share sold, in the property's currency; tik brings it "
        "to the whole home"
    )
    share: Amount = Field("1", description="of the ownership that was sold, such as 0.5")
    rooms: Annotated[Amount, Field(pattern=r"^\d{1,3}(\.\d{1,2})?$")] | None = None
    floor: int | None = Field(None, ge=-20, le=300)
    note: str | None = Field(None, max_length=300)
    parts: list[SalePartIn] = Field(
        [], max_length=200, description="of a sale read from a file: the rows it was joined from, "
        "which add up to its price and share; none when it was one row, or once it was changed"
    )  # fmt: skip
    sale_value: Amount | None = Field(
        None, description="of a sale read from a file: what the Tax Authority put the share at"
    )
    land_parcel: str | None = Field(
        None, pattern=STORED, description="of a sale read from a file: its block, parcel and "
        "sub-parcel, as the file's answer gives them"
    )  # fmt: skip


class SalesIn(In):
    sales: list[SaleIn] = Field(min_length=1, max_length=200)
    value_id: Id | None = Field(
        None, description="the earlier estimate to correct, which keeps its day; null: a new one"
    )


class SalesSaveIn(SalesIn):
    amount: Amount = Field(description="the estimate the user was shown")
    agreed: list[Annotated[str, Field(max_length=40)]] = Field(
        [], max_length=1000, description="the `key` of every check the user answered"
    )
    sent_file: Id | None = Field(
        None, description="the file these were read from, if an assistant sent it: it is done"
    )


class SalePartOut(Out):
    price: Money
    share: Money


class SaleOut(Out):
    date: date
    area_sqm: Money
    price: Money
    share: Money
    rooms: Money | None
    floor: int | None
    note: str | None
    # Not in an estimate saved before they were kept.
    parts: list[SalePartOut] = Field([])
    sale_value: Money | None = None
    land_parcel: str | None = Field(
        None, description="its block, parcel and sub-parcel (`10001-20-3`, or `10001-20` with no "
        "sub-parcel); null: not said, or not readable. The same first two numbers as the "
        "property's: the same building"
    )  # fmt: skip

    @classmethod
    def of(cls, sale: Sale) -> SaleOut:
        return cls(
            date=sale.day, area_sqm=sale.area_sqm, price=sale.price, share=sale.share,
            rooms=sale.rooms, floor=sale.floor, note=sale.note,
            parts=[SalePartOut.model_validate(p) for p in sale.parts], sale_value=sale.sale_value,
            land_parcel=sale.land_parcel,
        )  # fmt: skip


class SalesFileKindOut(Out):
    kind: str
    sales: int


class SalesFileApartOut(Out):
    parcel: str
    day: date


class SalesFilePropertyOut(Out):
    """How the file sits with a property it can be for."""

    account_id: int
    name: str
    city: str | None
    street: str | None
    same_city: bool | None = Field(
        description="false: ask before using the sales; null: the property's city isn't known"
    )
    other_street: bool = Field(description="the search was of another street: only mentioned")


class SalesFileOut(Out):
    """The Tax Authority's deals export, read into sales for the form. Nothing of it is kept."""

    sales: list[SaleOut]
    rows: int
    counted: bool = Field(description="the file says how many results it has, and has them all")
    joined: int = Field(description="how many sales were made of several rows")
    left_out: int = Field(description="sales with no price or no size, or too old to compare")
    apart: list[SalesFileApartOut] = Field(
        description="rows of one parcel and day that don't make one home, so each is a sale of its "
        "own: to be asked about"
    )
    cities: list[str]
    street: str | None = Field(description="what was searched for, where the file says it")
    property_type: str | None
    kinds: list[SalesFileKindOut] = Field(description="the commonest first")
    properties: list[SalesFilePropertyOut] = Field(
        description="those it can be for; just the one, when the file was given on a property"
    )
    suggested: int | None = Field(description="the account id of the only one in the file's city")

    @classmethod
    def of(cls, read: SalesRead, properties: list[Match], suggested: int | None) -> SalesFileOut:
        return cls(
            sales=[SaleOut.of(s) for s in read.sales], rows=len(read.file.deals),
            counted=read.file.counted, joined=read.joined, left_out=read.left_out,
            apart=[SalesFileApartOut.model_validate(a) for a in read.apart],
            cities=list(read.cities), street=read.file.street,
            property_type=read.file.property_type,
            kinds=[SalesFileKindOut(kind=kind, sales=n) for kind, n in read.kinds],
            properties=[SalesFilePropertyOut.model_validate(m) for m in properties],
            suggested=suggested,
        )  # fmt: skip


class PropertyValueIn(In):
    date: date
    month_only: bool = Field(
        False, description="only the month is known: kept as its first day, shown as the month"
    )
    amount: Amount = Field(description="in the property's currency, as a decimal string")
    kind: PropertyValueKind = Field(
        description="purchase: the price paid, without the costs of buying (at most one)"
    )


class PurchaseCostIn(In):
    amount: Amount = Field(description="in the property's currency, as a decimal string")
    date: Day | None = Field(
        None, description="when it was paid; null: on the purchase day, wherever that moves"
    )
    kind: CostKind | None = Field(None, description="what it was for: a label only")


class PurchaseCostOut(Out):
    id: int
    amount: Money
    date: Day | None = Field(description="null: counted on the purchase day")
    kind: CostKind | None


class PurchasePaymentIn(In):
    date: Day
    amount: Amount = Field(description="in the property's currency, as a decimal string")
    paid_by: PaidBy = Field(
        PaidBy.OWNER, description="the owner, or the mortgage: its loan was paid out that day"
    )


class PurchasePaymentOut(Out):
    id: int
    date: Day
    amount: Money
    paid_by: PaidBy


class PropertyValueOut(Out):
    id: int
    date: date
    month_only: bool
    amount: Money
    kind: PropertyValueKind
    low: Money | None = Field(description="its own range: only of an estimate tik made from sales")
    high: Money | None
    sales: list[SaleOut] | None = Field(
        description="the sales it was made of, as entered; null for an amount that was typed"
    )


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

    nadlan_link: str | None = Field(
        None,
        max_length=2000,
        description="a link to the page of its address, street or neighbourhood on nadlan.gov.il, "
        "of which only the kind and the number are kept; only in Israel",
    )
    land_parcel: LandParcel | None = None
    costs: list[PurchaseCostIn] = Field(
        default_factory=list,
        max_length=50,
        description="the costs of buying it (purchase tax, lawyer, agent...), each a payment: only "
        "with a purchase",
    )
    payments: list[PurchasePaymentIn] = Field(
        default_factory=list,
        max_length=100,
        description="the price paid in several payments, from the signing to the keys: only with "
        "a purchase; together no more than the price, and what is left is owed to the seller. "
        "None: all of it on the purchase day",
    )
    current_value: PropertyValueIn | None = Field(
        None, description="what it was worth on a later day, if that is known too"
    )


class PropertyPatch(In):
    name: Name | None = None
    first_value: PropertyValueIn | None = Field(
        None, description="corrects the value it starts from: the purchase, or the first one"
    )
    costs: list[PurchaseCostIn] | None = Field(
        None, max_length=50, description="replace the costs of buying with these; [] removes them"
    )
    payments: list[PurchasePaymentIn] | None = Field(
        None, max_length=100, description="replace the payments of the price with these; [] "
        "removes them, so all of it counts on the purchase day"
    )  # fmt: skip
    occupancy: Occupancy | None = None
    city: City | None = None
    street: Street | None = None
    area_sqm: Amount | None = None
    has_mortgage: bool | None = None
    index_series: str | None = Field(None, max_length=32)
    nadlan_link: str | None = Field(
        None,
        max_length=2000,
        description="a link to the page of its address, street or neighbourhood on nadlan.gov.il, "
        "of which only the kind and the number are kept; only in Israel",
    )
    land_parcel: LandParcel | None = None


class PropertyLocationOut(Out):
    check: AddressCheck | None = Field(
        description="how far the lookup of the address got; null: it wasn't looked up"
    )
    matched: str | None = Field(description="the address found; suggested: ask whether it is it")
    latitude: float | None = Field(description="only once the address is confirmed")
    longitude: float | None
    street_unlisted: bool = Field(
        description="the street isn't in the official list of its Israeli town's streets: advice, "
        "as a new one may be missing there; only while the lookup hasn't found the address"
    )
    similar_streets: list[str] = Field(
        description="with street_unlisted: what may have been meant, best first, each as the whole "
        "street to save instead"
    )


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
    prepared: bool = Field(
        False,
        description="the statement, or some of the notices, an assistant prepared: they aren't "
        "the bank's own files",
    )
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
    costs: list[PurchaseCostOut] = Field(
        description="the costs of buying as typed in the form, in the order typed; a file's rows "
        "of them count instead"
    )
    payments: list[PurchasePaymentOut] = Field(
        description="the payments of the price as typed in the form, by day; a file's rows of them "
        "count instead"
    )
    payments_in_rows: bool = Field(
        False, description="a file's rows state the payments of the price: they count instead of "
        "those typed, which `to_pay` then doesn't follow"
    )  # fmt: skip
    paid_days_in_rows: list[Day] = Field(
        description="the days on which a file's rows say that something was paid for the purchase "
        "(the price or the costs of buying), each once, the oldest first; those from before the "
        "purchase count on its day"
    )
    to_pay: Money | None = Field(
        description="what of the price the payments counted don't cover yet, owed to the seller; "
        "null when none are listed (all of it counts on the purchase day)"
    )
    nadlan_url: str | None = Field(
        description="the page of deals of its address, street or neighbourhood on nadlan.gov.il"
    )
    land_parcel: str | None = Field(
        description="its block, parcel and sub-parcel, such as 10001-20-3; null: not said"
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
    put_in: Money | None = Field(
        description="money put into it: price, purchase costs, renovations; null when a cost of "
        "its in shekels has no exchange rate, as is all that uses it"
    )
    change: Money | None = Field(
        description="the change in value, less the money put in (estimated)"
    )
    net_rent: Money | None = Field(
        description="rent less running costs, without mortgage interest; null when lived in, or "
        "when a cost in shekels has no exchange rate, as are the three returns that use it"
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
    income_tax: Money | None = Field(
        description="income tax on the rent paid in it, on the day it was paid, less what was "
        "refunded: below zero when more was refunded. Not in `net_rent` nor in the returns here; "
        "null without any, when lived in, or without the exchange rate of a payment in shekels"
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
        description="owed on its mortgage and of its price, in shekels; the mortgage's part is 0 "
        "without a statement of one; null without an exchange rate or while what it owes isn't "
        "known"
    )
    to_seller_ils: Money | None = Field(
        description="of `owed_ils`, what of the price is still to pay to the seller; null when "
        "`owed_ils` is"
    )
    equity_ils: Money | None = Field(description="value_ils - owed_ils")
    cash_on_cash: CashOnCashOut | None = Field(
        description="of the latest year with a mortgage statement and some rent recorded in it; "
        "null without one, for a home its owner lives in, or with nothing owed today"
    )
    periods: list[PropertyPeriodOut] = Field(description="by calendar year, the oldest first")
    first_value: Money | None = Field(description="what it starts from, without a purchase")
    put_in: Money | None = Field(description="all the money put into it; null as a period's is")
    change: Money | None = Field(description="in value since its start, less the money put in")
    net_rent: Money | None
    income_tax: Money | None = Field(
        description="as each period's, since its start; of the returns, only the XIRR is after it"
    )
    purchase_costs: Money | None = Field(
        description="those counted; 0 when none are known, null when one in shekels has no "
        "exchange rate"
    )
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
    missing_rate: bool = Field(
        description="some amounts above are null, as something paid in shekels has no exchange "
        "rate for its day"
    )


class PropertiesFiguresOut(Out):
    end: date
    value: Money = Field(description="all the properties, in shekels, but those in `left_out`")
    owed: Money = Field(
        description="on their mortgages and of their prices, in shekels, but those whose "
        "`owed_ils` is null"
    )
    equity: Money = Field(
        description="value less what is owed, in shekels, but those whose `equity_ils` is null"
    )
    left_out: list[int] = Field(description="account ids with no exchange rate")
    properties: list[PropertyFiguresOut]


class PropertyTrialIn(In):
    """Another value to try for a property: an amount and its day, or how far below the market it
    was bought."""

    day: date | None = Field(None, description="with `amount`; from its first day to today")
    amount: Amount | None = Field(None, description="in the property's currency")
    below_market: Amount | None = Field(
        None,
        description="instead of those: by what percentage the price was below the market on the "
        "purchase day, such as 7.5; the value that day is price / (1 - it)",
    )

    @model_validator(mode="after")
    def one_way(self) -> Self:
        given = (self.day is not None, self.amount is not None, self.below_market is not None)
        if given not in ((True, True, False), (False, False, True)):
            raise ValueError("give a day and an amount, or below_market alone")
        return self


class TrialFiguresOut(Out):
    value: Money = Field(description="estimated, today, in the property's currency")
    equity: Money | None = Field(description="less what is owed on it; null while that isn't known")
    xirr: ReturnOut | None = Field(
        description="since its start, in its currency; null for a home its owner lives in, and "
        "when it can't be worked out"
    )
    net_worth: Money | None = Field(
        description="the whole portfolio's, in shekels; null when the property isn't in it: no "
        "exchange rate, or what it owes isn't known yet"
    )


class TrialDifferenceOut(Out):
    value: Money
    equity: Money | None
    xirr: float | None = Field(description="between the two rates; null without both")
    net_worth: Money | None


class TrialPointOut(Out):
    day: date
    now: Money
    trial: Money


class PropertyTrialOut(Out):
    end: date
    day: date = Field(description="the tried value's day")
    amount: Money = Field(description="the tried value")
    gain_on_day: Money | None = Field(
        description="for a value on the purchase day: less the price paid, so a gain (or loss) of "
        "that day and not of the market since; null on another day"
    )
    now: TrialFiguresOut
    trial: TrialFiguresOut
    difference: TrialDifferenceOut = Field(description="trial - now")
    points: list[TrialPointOut] = Field(description="its value since its start, by month")
