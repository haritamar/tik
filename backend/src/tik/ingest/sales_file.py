"""What the Tax Authority's deals export says about a property: its rows joined into sales, and the
file checked against the property (docs/plan/05-parsers/22-tax-authority-deals.md; #361).

Nothing here writes: the sales go into the comparable-sales form, whose checks and saving are
`tik.properties`'. The file lists the sales that matched a search and never says whose home it is
for, so the property comes from where the file was given, or from the person."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.comparable_sales import ROUNDING, Part, Sale
from tik.db.models import Account, Property
from tik.importers.tax_sales import Deal, SalesFile, SalesFileError, parse
from tik.land_parcel import read_parcel, same_building
from tik.marketdata.house_places import same_town
from tik.properties import EARLIEST
from tik.text import plain_name

COUNTRY = "IL"  # whose sales the Tax Authority lists
MOST_SALES = 200  # in one estimate


@dataclass(frozen=True)
class Apart:
    """Rows of one parcel and day that don't make one home, so each was kept as a sale."""

    parcel: str
    day: date


@dataclass(frozen=True)
class SalesRead:
    file: SalesFile
    sales: tuple[Sale, ...]
    joined: int  # how many of the sales were made of several rows
    left_out: int  # sales with no price or no size, or too old to compare
    apart: tuple[Apart, ...]
    cities: tuple[str, ...]
    kinds: tuple[tuple[str, int], ...]  # each kind of property with its sales, the commonest first


@dataclass(frozen=True)
class Match:
    """How the file sits with one property."""

    account_id: int
    name: str
    city: str | None
    street: str | None
    same_city: bool | None  # None: the property's isn't known
    other_street: bool  # the search was of another street, which is usual: only mentioned


def _one(values: Sequence[object]) -> bool:
    """Whether the rows that say it all say the same."""
    return len({v for v in values if v is not None}) <= 1


def _one_home(rows: Sequence[Deal]) -> bool:
    return (
        all(
            _one([getattr(r, field) for r in rows])
            for field in ("area", "rooms", "built", "kind", "city")
        )
        and sum(r.share for r in rows) <= 1 + ROUNDING
    )


def _first[T](values: Sequence[T | None]) -> T | None:
    return next((v for v in values if v is not None), None)


def _sum(amounts: Sequence[Decimal | None]) -> Decimal | None:
    """None when one of them isn't known: the rest would pass for all of it."""
    known = [a for a in amounts if a is not None]
    return sum(known, Decimal(0)) if len(known) == len(amounts) else None


def _sale(rows: Sequence[Deal]) -> Sale | None:
    """One sale of its rows. Its price is of the share sold, which `compare` brings to the whole
    home. None: there is nothing to compare by."""
    price, area = _sum([r.price for r in rows]), _first([r.area for r in rows])
    if not price or area is None or rows[0].day < EARLIEST[COUNTRY]:
        return None
    share = sum((r.share for r in rows), Decimal(0))
    built = _first([r.built for r in rows])
    told = [rows[0].kind, None if built is None else str(built), rows[0].parcel]
    return Sale(
        day=rows[0].day, area_sqm=area, price=price,
        share=Decimal(1) if share >= 1 - ROUNDING else share,
        rooms=_first([r.rooms for r in rows]),
        note=" · ".join(t for t in told if t)[:300],
        parts=tuple(Part(r.price, r.share) for r in rows if r.price is not None)
        if len(rows) > 1 else (),
        sale_value=_sum([r.value for r in rows]),
        land_parcel=read_parcel(rows[0].parcel),
    )  # fmt: skip


def read_sales(data: bytes) -> SalesRead:
    """The file's sales. Raises `SalesFileError`."""
    file = parse(data)
    homes: dict[tuple[str, date], list[Deal]] = {}
    for deal in file.deals:
        homes.setdefault((deal.parcel, deal.day), []).append(deal)
    groups: list[list[Deal]] = []
    split: set[Apart] = set()
    for (parcel, day), rows in homes.items():
        if _one_home(rows):
            groups.append(rows)
        else:
            split.add(Apart(parcel, day))
            groups += [[r] for r in rows]
    made = [(rows, sale) for rows in groups if (sale := _sale(rows)) is not None]
    if not made:
        raise SalesFileError("no sale in the file has a price and a size", "nothing_to_compare")
    if len(made) > MOST_SALES:
        raise SalesFileError(
            f"{len(made)} sales are more than the {MOST_SALES} an estimate takes: search a smaller "
            "area or fewer years", "too_many", count=len(made), most=MOST_SALES,
        )  # fmt: skip
    # Only those with a sale in the list: nothing is asked about what was left out.
    used = dict.fromkeys(Apart(rows[0].parcel, rows[0].day) for rows, _ in made)
    kinds = Counter(rows[0].kind for rows, _ in made if rows[0].kind)
    return SalesRead(
        file=file,
        sales=tuple(sale for _, sale in made),
        joined=sum(len(rows) > 1 for rows, _ in made),
        left_out=len(groups) - len(made),
        apart=tuple(a for a in used if a in split),
        cities=tuple(dict.fromkeys(rows[0].city for rows, _ in made)),
        kinds=tuple(kinds.most_common()),
    )


def nearest_first(sales: Sequence[Sale], land_parcel: str | None) -> list[Sale]:
    """Those in the property's building first, else as the file has them. The app's form orders them
    the same way (`SalesDialog.tsx`)."""
    return sorted(sales, key=lambda s: not same_building(s.land_parcel, land_parcel))


def match(session: Session, details: Property, read: SalesRead) -> Match:
    """The file checked against a property."""
    street = read.file.street
    return Match(
        account_id=details.account_id,
        name=session.get_one(Account, details.account_id).display_name,
        city=details.city,
        street=details.street,
        same_city=None if details.city is None
        else all(same_town(city, details.city) for city in read.cities),
        other_street=street is not None and details.street is not None
        and plain_name(street).casefold() not in plain_name(details.street).casefold(),
    )  # fmt: skip


def matches(session: Session, portfolio_id: int, read: SalesRead) -> tuple[list[Match], int | None]:
    """The properties the file can be for, and the one to suggest: the only one in its city. Never
    more than a suggestion."""
    found = [
        match(session, details, read)
        for details in session.scalars(
            select(Property)
            .join(Account, Account.id == Property.account_id)
            .where(Account.portfolio_id == portfolio_id, Property.country == COUNTRY)
            .order_by(Property.account_id)
        )
    ]
    near = [m.account_id for m in found if m.same_city]
    return found, near[0] if len(near) == 1 else None
