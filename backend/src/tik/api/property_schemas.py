"""Request and response bodies of the property routes. Money as strings."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from tik.api.analytics_schemas import PropertyEstimateOut
from tik.api.schemas import In, Money, MoneyText, Name, Out
from tik.db.enums import Occupancy, PropertyValueKind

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


class PropertyPatch(In):
    occupancy: Occupancy | None = None
    city: City | None = None
    street: Street | None = None
    area_sqm: Amount | None = None
    has_mortgage: bool | None = None
    index_series: str | None = Field(None, max_length=32)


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
    values: list[PropertyValueOut] = Field(description="the entered ones, the oldest first")
    estimate: PropertyEstimateOut | None = Field(description="what it is worth today")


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
