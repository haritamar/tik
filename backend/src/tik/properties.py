"""Adding a property and changing it: an account with its details and its dated values
(docs/plan/03-data-model.md, "Properties"; #27). What it is worth is worked out from them in
`tik.analytics.property_value`.

Nothing here commits: the caller does. A refusal is a `PropertyError`, whose code the UI words."""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from tik.access import lock_portfolio
from tik.analytics.comparable_sales import ROUNDING, Comparison, Sale, compare
from tik.analytics.property_value import CENT, FOR_PURCHASE, Entered, Home, first_day, load_home
from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    Occupancy,
    PropertyItem,
    PropertyValueKind,
)
from tik.db.models import (
    Account,
    Import,
    LoanNotice,
    LoanYear,
    Portfolio,
    Property,
    PropertyRow,
    PropertyValue,
    StagedTransaction,
    Transaction,
)
from tik.importers.added_values import BATCH_VERSIONS
from tik.ingest.queue import mark_previews_due, release_raw
from tik.ingest.raw_store import raw_store
from tik.land_parcel import read_parcel
from tik.marketdata.geocode import ask
from tik.marketdata.house_places import is_published, same_town, series_of_town
from tik.reconcile.typed_rows import (
    TYPED_ACTIONS,
    TYPED_PARSER,
    Cost,
    Payment,
    costs_of,
    payments_of,
    replace_costs,
    replace_payments,
    sync_property,
)
from tik.text import normalize_text

log = logging.getLogger(__name__)

CURRENCIES = {"IL": "ILS", "US": "USD"}  # by country: those with an index to carry the value
# The new shekel's first full year: an older price is in another currency, a thousand times off.
EARLIEST = {"IL": date(1986, 1, 1), "US": date(1950, 1, 1)}
MOST = Decimal(10) ** 12  # above any home; keeps every figure within a Money column


class PropertyError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Value:
    day: date
    amount: Decimal
    kind: PropertyValueKind
    month_only: bool = False
    # Of an estimate from sales: its range, and the sales it was made of.
    low: Decimal | None = None
    high: Decimal | None = None
    sales: tuple[Sale, ...] | None = None


NADLAN = "www.nadlan.gov.il"
# The kinds of page a link may be of, spelled as the site spells them.
NADLAN_VIEWS = ("address", "street", "neighborhood")


def nadlan_page(country: str, link: str) -> str:
    """The property's page on nadlan.gov.il that a pasted link is of, as stored: only its kind and
    number, so that nothing else of the link is kept or opened."""
    try:
        parts = urlsplit(link.strip())
        scheme, host, query = parts.scheme, parts.hostname, parse_qs(parts.query)
    except ValueError:
        scheme, host, query = "", None, {}
    views, ids = query.get("view", []), query.get("id", [])
    if (
        country != "IL"
        or scheme not in ("http", "https")
        or host != NADLAN
        or len(views) != 1
        or views[0] not in NADLAN_VIEWS
        or len(ids) != 1
        or not re.fullmatch(r"[0-9]{1,20}", ids[0])
        or len(f"{views[0]}:{ids[0]}") > 32  # the column's length
    ):
        raise PropertyError(
            "bad_link",
            "that isn't a link to the page of an address, a street or a neighbourhood on "
            "nadlan.gov.il",
        )
    return f"{views[0]}:{ids[0]}"


def nadlan_url(page: str | None) -> str | None:
    if page is None:
        return None
    view, _, number = page.partition(":")
    return f"https://{NADLAN}/?view={view}&id={number}&page=deals"


def check_parcel(country: str, text: str) -> str:
    """A property's block, parcel and sub-parcel, as stored."""
    found = read_parcel(text) if country == "IL" else None
    if found is None:
        raise PropertyError(
            "bad_parcel",
            "a block, a parcel and a sub-parcel are whole numbers above zero, such as 10001-20-3 "
            "(the sub-parcel may be left out), and only of a property in Israel",
        )
    return found


def index_of(country: str, city: str | None) -> str | None:
    """The index that carries the value of a property there; None without a city, or in a country
    whose areas tik can't tell from the city (the user picks one)."""
    if country != "IL" or city is None:
        return None
    series = series_of_town(city)
    if series is None:
        raise PropertyError(
            "unknown_city",
            f"tik doesn't know the town {city!r}: check its spelling, or choose the index yourself",
        )
    return series


def check_index(country: str, series: str | None) -> str | None:
    if series is not None and not is_published(series, country):
        raise PropertyError("unknown_index", f"there is no house-price index {series!r} there")
    return series


def check_area(area: Decimal) -> Decimal:
    if not 0 < area < 1_000_000 or area != round(area, 2):
        raise PropertyError("bad_area", "an area is a positive number of square metres")
    return area


MOST_COSTS = 50  # lines of the costs of buying, more than any purchase has


def check_costs(costs: Decimal) -> Decimal:
    if not 0 < costs <= MOST or costs != round(costs, 2):
        raise PropertyError("bad_costs", "the purchase costs are a positive amount, to the cent")
    return costs


def hold(session: Session, details: Property) -> None:
    """Take the portfolio's lock before the typed rows or the values change: their transactions
    are deleted and made again, which two requests at once (or an import's commit) would double."""
    account = session.get_one(Account, details.account_id)
    lock_portfolio(session, session.get_one(Portfolio, account.portfolio_id))


def set_costs(session: Session, details: Property, costs: Sequence[Cost], today: date) -> None:
    """The costs of buying it, each a payment of its own; they replace those typed before. Only a
    property with a purchase has them, and none is dated after today. One from before the purchase
    counts on the purchase day (#458), like one with no day, wherever that is moved to."""
    if len(costs) > MOST_COSTS:
        raise PropertyError("too_many_costs", f"at most {MOST_COSTS} costs of buying")
    hold(session, details)
    start = start_of(session, details)
    if costs and start.kind is not PropertyValueKind.PURCHASE:
        raise PropertyError("costs_without_purchase", "purchase costs need a purchase")
    for cost in costs:
        check_costs(cost.amount)
        if cost.day is not None and cost.day > today:
            raise PropertyError("future_date", "a cost can't be dated after today")
        if cost.day is not None:
            _not_too_early(details, cost.day)
    replace_costs(session, details.account_id, list(costs))
    sync_property(session, session.get_one(Account, details.account_id))


MOST_PAYMENTS = 100  # payments of a price, more than any purchase has


def set_payments(
    session: Session, details: Property, payments: Sequence[Payment], today: date
) -> None:
    """The price paid in several payments (#397), each with its day and who paid it; they replace
    those typed before. Only a property with a purchase has them, and none is dated after today; one
    from before the purchase counts on the purchase day (#458). Together they come to no more than
    the price: what is above it is a cost of buying (index linkage paid on top of the contract
    price, say). Less than the price leaves the rest owed to the seller, never filled in by a
    guess."""
    if len(payments) > MOST_PAYMENTS:
        raise PropertyError("too_many_payments", f"at most {MOST_PAYMENTS} payments of the price")
    hold(session, details)
    start = start_of(session, details)
    if payments and start.kind is not PropertyValueKind.PURCHASE:
        raise PropertyError("payments_without_purchase", "payments of the price need a purchase")
    for payment in payments:
        if not 0 < payment.amount <= MOST or payment.amount != round(payment.amount, 2):
            raise PropertyError("bad_payment", "a payment is a positive amount, to the cent")
        if payment.day > today:
            raise PropertyError("future_date", "a payment can't be dated after today")
        _not_too_early(details, payment.day)
    _within_price(start.amount, [p.amount for p in payments])
    replace_payments(session, details.account_id, list(payments))
    sync_property(session, session.get_one(Account, details.account_id))


def _not_too_early(details: Property, day: date) -> None:
    if day < EARLIEST[details.country]:
        raise PropertyError("too_early", f"not before {EARLIEST[details.country]}")


def _holds_payments(session: Session, account_id: int, price: Decimal) -> None:
    """A lower price must still hold its payments: a file's, and those typed, which count again
    once no file states any. The form doesn't show the typed ones while a file's count, so their
    refusal then has a code of its own, on which it does."""
    in_files = session.scalars(
        select(Transaction.amount_ccy).where(
            Transaction.account_id == account_id,
            Transaction.property_item == PropertyItem.PURCHASE_PAYMENT,
            Transaction.raw_action.not_in(TYPED_ACTIONS),
        )
    ).all()
    _within_price(price, in_files)
    typed = [p.amount for p in payments_of(session, account_id)]
    if in_files and sum(typed, Decimal(0)) > price:
        raise PropertyError(
            "typed_payments_above_price",
            f"the payments typed before a file stated them come to {sum(typed, Decimal(0)):,.2f}, "
            f"more than the price of {price:,.2f}: they count again once no file states any, so "
            "correct or remove them too",
        )
    _within_price(price, typed)


def _within_price(price: Decimal, payments: Sequence[Decimal]) -> None:
    paid = sum(payments, Decimal(0))
    if paid > price:
        raise PropertyError(
            "payments_above_price",
            f"the payments come to {paid:,.2f}, more than the price of {price:,.2f}: index linkage "
            "paid on top of the contract price is a cost of buying, not part of the price",
        )


def checked_value(country: str, value: Value, today: date) -> Value:
    """The value as it is stored: a month alone is kept as its first day. Refused when no property
    there could have it."""
    if value.month_only:
        value = Value(value.day.replace(day=1), value.amount, value.kind, True)
    if not 0 < value.amount <= MOST or value.amount != round(value.amount, 2):
        raise PropertyError("bad_amount", "a value is a positive amount, to the cent")
    if value.day > today:
        raise PropertyError("future_date", "a value can't be dated after today")
    if value.day < EARLIEST[country]:
        raise PropertyError("too_early", f"a value can't be dated before {EARLIEST[country]}")
    return value


def tried_value(
    details: Property, home: Home, end: date, day: date | None, amount: Decimal | None,
    below_market: Decimal | None,
) -> Entered:  # fmt: skip
    """The value to try (#514): an amount on a day, or the market's on the purchase day, by how far
    below it (in percent) the price was."""
    if home.start > end:
        raise PropertyError("not_started", "the property starts after today")
    if below_market is not None:
        if home.price is None:
            raise PropertyError("no_purchase", "without a price there is nothing to compare")
        if not 0 < below_market < 100 or below_market != round(below_market, 2):
            raise PropertyError(
                "bad_percentage", "a percentage above 0 and below 100, with at most two decimals"
            )
        day, amount = home.start, (home.price / (1 - below_market / 100)).quantize(CENT)
    assert day is not None and amount is not None
    if day < home.start:
        raise PropertyError(
            "before_start", "a value can't be tried before the property's first day"
        )
    value = checked_value(
        details.country, Value(day, amount, PropertyValueKind.KNOWN_VALUE), end
    )  # fmt: skip
    return Entered(value.day, value.amount, value.kind)


def add_property(
    session: Session,
    portfolio: Portfolio,
    *,
    name: str,
    country: str,
    occupancy: Occupancy,
    first: Value,
    today: date,
    index_series: str | None,
    city: str | None = None,
    street: str | None = None,
    area_sqm: Decimal | None = None,
    has_mortgage: bool | None = None,
) -> Property:
    """A new property, starting at its purchase or at a value known on a day."""
    if country not in CURRENCIES:
        raise PropertyError("unknown_country", f"tik has no properties in {country!r} yet")
    if not name.strip():
        raise PropertyError("name_required", "a name can't be empty")
    check_index(country, index_series)
    first = checked_value(country, first, today)
    account = Account(
        portfolio_id=portfolio.id, institution=Institution.MANUAL, display_name=name.strip(),
        account_kind=AccountKind.PROPERTY, cash_model=CashModel.INSIDE,
        base_currency=CURRENCIES[country],
    )  # fmt: skip
    session.add(account)
    session.flush()
    details = Property(account_id=account.id, country=country, city=city, street=street,
                       area_sqm=area_sqm, occupancy=occupancy, has_mortgage=has_mortgage,
                       index_series=index_series)  # fmt: skip
    session.add(details)
    session.flush()
    session.add(PropertyValue(account_id=account.id, date=first.day, amount=first.amount,
                              kind=first.kind, month_only=first.month_only))  # fmt: skip
    session.flush()
    return details


def after_added(session: Session, details: Property) -> None:
    """What a new property starts: the lookup of its address, and the previews of the files that
    ask which account they are of, as there is one more to choose from."""
    ask(details)
    account = session.get_one(Account, details.account_id)
    mark_previews_due(session, account.portfolio_id, accountless=True)


# What `set_details` changes, by the names the form gives them. It takes `nadlan_page` too, which
# the form gives as a link, and `land_parcel`, as `check_parcel` gives it.
DETAILS = frozenset(
    {"name", "occupancy", "city", "street", "area_sqm", "has_mortgage", "index_series"}
)


def set_details(session: Session, details: Property, changes: Mapping[str, Any]) -> None:
    """Change those of a property's `DETAILS`, its `nadlan_page` and its `land_parcel` that are
    given; None clears one that may be empty (a name of None stays as it is). A new city moves an
    Israeli property to that city's index, unless `index_series` is given too. Its address is
    looked up again when it changed."""
    account = session.get_one(Account, details.account_id)
    if "occupancy" in changes and changes["occupancy"] is None:
        raise PropertyError("occupancy_required", "say whether it is rented or lived in")
    if "index_series" in changes:
        details.index_series = check_index(details.country, changes["index_series"])
    elif "city" in changes and changes["city"] != details.city and details.country == "IL":
        details.index_series = index_of(details.country, changes["city"])
    if "area_sqm" in changes:
        area = changes["area_sqm"]
        details.area_sqm = None if area is None else check_area(area)
    # What waiting sales go by.
    if changes.keys() & {"area_sqm", "index_series", "city", "land_parcel"}:
        mark_previews_due(session, account.portfolio_id, accounts=[account.id])
    address = (details.street, details.city)
    for field in ("occupancy", "city", "street", "has_mortgage", "nadlan_page", "land_parcel"):
        if field in changes:
            setattr(details, field, changes[field])
    if (details.street, details.city) != address:
        ask(details)
    name = changes.get("name")
    if name is not None and name != account.display_name:
        account.display_name = name
        # The files that list its name, or say that a loan is on it too.
        mark_previews_due(session, account.portfolio_id, accountless=True, other_accounts=True)


@dataclass(frozen=True)
class Alike:
    """A property of the portfolio's that a new one may be."""

    account_id: int
    name: str
    same_name: bool
    same_address: bool


def _words(text: str | None) -> set[str]:
    return set(re.findall(r"\w+", normalize_text(text or "").casefold()))


def _same_address(p: Property, country: str, city: str | None, street: str | None) -> bool:
    """Whether two addresses can be one: all the words of one street and house number are in the
    other's (which may add a flat, or the word for street), and no two different cities are said."""
    mine, theirs = _words(street), _words(p.street)
    if p.country != country or not mine or not theirs or not (mine <= theirs or theirs <= mine):
        return False
    if city is None or p.city is None:
        return True
    return _words(city) == _words(p.city) or (country == "IL" and same_town(city, p.city))


def alike(
    session: Session, portfolio_id: int, *, name: str, country: str, city: str | None,
    street: str | None,
) -> list[Alike]:  # fmt: skip
    """The portfolio's properties with the same name or the same address."""
    found = []
    for p, account in session.execute(
        select(Property, Account)
        .join(Account, Account.id == Property.account_id)
        .where(Account.portfolio_id == portfolio_id)
        .order_by(Account.id)
    ):
        named = name_key(account.display_name) == name_key(name)
        there = _same_address(p, country, city, street)
        if named or there:
            found.append(Alike(account.id, account.display_name, named, there))
    return found


def name_key(name: str) -> str:
    return normalize_text(name).casefold()


def values_of(session: Session, account_id: int) -> list[PropertyValue]:
    return list(session.scalars(
        select(PropertyValue)
        .where(PropertyValue.account_id == account_id)
        .order_by(PropertyValue.date, PropertyValue.id)
    ))  # fmt: skip


def start_of(session: Session, details: Property) -> PropertyValue:
    """The value the property starts from: its purchase, or without one its first value."""
    values = values_of(session, details.account_id)
    bought = [v for v in values if v.kind is PropertyValueKind.PURCHASE]
    return (bought or values)[0]


def set_start(session: Session, details: Property, value: Value, today: date) -> PropertyValue:
    """Correct the value the property starts from. A purchase given to a property that had only
    values is one more fact about it: the values known after it stay."""
    hold(session, details)
    old = start_of(session, details)
    value = checked_value(details.country, value, today)
    adds = (
        value.kind is PropertyValueKind.PURCHASE
        and old.kind is not PropertyValueKind.PURCHASE
        and value.day < old.date
    )
    return set_value(session, details, value, today, None if adds else old)


def _after_values(session: Session, details: Property) -> None:
    """Without a purchase there are no costs of buying: kept, they would return with another. An
    undated one moves with the purchase day."""
    if start_of(session, details).kind is not PropertyValueKind.PURCHASE:
        details.purchase_costs = None
        if costs_of(session, details.account_id):
            replace_costs(session, details.account_id, [])
        if payments_of(session, details.account_id):
            replace_payments(session, details.account_id, [])
    session.flush()
    sync_property(session, session.get_one(Account, details.account_id))


def _fits(values: list[PropertyValue]) -> None:
    """What a property's values must hold together: one purchase at most, nothing before it, and
    one value of a kind a day."""
    bought = [v.date for v in values if v.kind is PropertyValueKind.PURCHASE]
    if len(bought) > 1:
        raise PropertyError("purchase_exists", "the property already has a purchase")
    if bought and any(v.date < bought[0] for v in values):
        raise PropertyError("before_purchase", "a value can't be dated before the purchase")
    if len({(v.date, v.kind) for v in values}) < len(values):
        raise PropertyError("value_exists", "there is already a value of this kind that day")


def _keeps_rows(session: Session, account_id: int, values: list[PropertyValue]) -> None:
    """The property's first day may not pass a recorded row: it would count in no figure. With a
    purchase, what was paid for it can be from before its day, and counts on it (#458)."""
    rows = select(func.min(Transaction.value_date)).where(
        Transaction.account_id == account_id,
        # A loan's payments before that day are the bank's facts: they only don't count.
        Transaction.property_item.is_distinct_from(PropertyItem.MORTGAGE_PAYMENT),
        # The typed rows are only what was paid for the purchase, and go without one.
        Transaction.raw_action.not_in(TYPED_ACTIONS),
    )
    if any(v.kind is PropertyValueKind.PURCHASE for v in values):
        rows = rows.where(
            or_(
                Transaction.property_item.is_(None),
                Transaction.property_item.not_in(FOR_PURCHASE),
            )
        )
    first = session.scalar(rows)
    if first is not None and first_day(values) > first:
        raise PropertyError(
            "rows_before", f"the property has rows from {first}: it can't start after them"
        )


def new_value(
    session: Session, details: Property, value: Value, today: date, *,
    beside: Sequence[PropertyValue],
) -> PropertyValue:  # fmt: skip
    """`value` as it would be stored beside the property's others, checked with them and with its
    recorded rows; not stored."""
    value = checked_value(details.country, value, today)
    new = PropertyValue(account_id=details.account_id, date=value.day, amount=value.amount,
                        kind=value.kind, month_only=value.month_only, low=value.low,
                        high=value.high, sales=stored_sales(value.sales))  # fmt: skip
    values = [*beside, new]
    _fits(values)
    _keeps_rows(session, details.account_id, values)
    if new.kind is PropertyValueKind.PURCHASE:
        _holds_payments(session, details.account_id, new.amount)
    return new


def set_value(
    session: Session, details: Property, value: Value, today: date, old: PropertyValue | None = None
) -> PropertyValue:
    """Add a dated value, or correct `old`."""
    hold(session, details)
    others = [v for v in values_of(session, details.account_id) if v is not old]
    new = new_value(session, details, value, today, beside=others)
    if old is None:
        session.add(new)
    else:
        old.date, old.amount, old.kind = new.date, new.amount, new.kind
        old.low, old.high, old.sales = new.low, new.high, new.sales  # none, for a typed amount
        old.month_only, new = new.month_only, old
    session.flush()
    _after_values(session, details)
    return new


def stored_sales(sales: Sequence[Sale] | None) -> list[dict[str, Any]] | None:
    """The sales as JSON, with exact decimals as text."""
    if sales is None:
        return None
    return [
        {"date": s.day.isoformat(), "area_sqm": f"{s.area_sqm:f}", "price": f"{s.price:f}",
         "share": f"{s.share:f}", "rooms": None if s.rooms is None else f"{s.rooms:f}",
         "floor": s.floor, "note": s.note,
         "parts": [{"price": f"{p.price:f}", "share": f"{p.share:f}"} for p in s.parts],
         "sale_value": None if s.sale_value is None else f"{s.sale_value:f}",
         "land_parcel": s.land_parcel}
        for s in sales
    ]  # fmt: skip


def _check_parts(sale: Sale) -> None:
    """What a sale was joined from adds up to it, or the question about its parts would be of
    another sale. Nothing keeps an amount a Money column couldn't."""
    cents = [p.price for p in sale.parts]
    if sale.sale_value is not None:
        cents.append(sale.sale_value)
    if any(not 0 <= a <= MOST or a != round(a, 2) for a in cents):
        raise PropertyError("bad_amount", "an amount isn't below zero, and is to the cent")
    if not sale.parts:
        return
    if any(not 0 < p.share <= 1 or p.share != round(p.share, 6) for p in sale.parts):
        raise PropertyError("bad_share", "the share sold is above 0 and at most 1")
    if (
        sum(p.price for p in sale.parts) != sale.price
        or abs(sum(p.share for p in sale.parts) - sale.share) > ROUNDING
    ):
        raise PropertyError("bad_parts", "the parts don't add up to the sale")


def compare_sales(
    session: Session, details: Property, sales: Sequence[Sale], day: date, today: date
) -> Comparison:
    """What sales of similar homes say the property is worth on `day`, with what to ask about
    them. Only what can't be a sale at all is refused here."""
    if details.area_sqm is None:
        raise PropertyError("no_area", "comparing needs the property's own area")
    for s in sales:
        check_area(s.area_sqm)
        if not 0 < s.price <= MOST or s.price != round(s.price, 2):
            raise PropertyError("bad_amount", "a price is a positive amount, to the cent")
        if not 0 < s.share <= 1 or s.share != round(s.share, 6):
            raise PropertyError("bad_share", "the share sold is above 0 and at most 1")
        if s.price / s.share > MOST or s.price / s.share / s.area_sqm * details.area_sqm > MOST:
            raise PropertyError("bad_amount", "no home is worth that much")
        if s.day < EARLIEST[details.country]:
            raise PropertyError("too_early", f"not before {EARLIEST[details.country]}")
        _check_parts(s)
    home = load_home(session, session.get_one(Account, details.account_id))
    assert home is not None  # a property always has a value
    return compare(home, details.area_sqm, sales, day, today, details.land_parcel)


def estimate_of(found: Comparison, sales: Sequence[Sale]) -> Value:
    """The value that a comparison gives, refused when it gives none."""
    if found.amount is None:
        raise PropertyError("too_few_sales", "an estimate needs at least three sales")
    if found.high is not None and found.high > MOST:  # an index can still bring it there
        raise PropertyError("bad_amount", "no home is worth that much")
    return Value(found.day, found.amount, PropertyValueKind.COMPARABLE_SALES, low=found.low,
                 high=found.high, sales=tuple(sales))  # fmt: skip


def save_sales(
    session: Session, details: Property, sales: Sequence[Sale], today: date, *,
    amount: Decimal, agreed: Collection[str] = (), day: date | None = None,
    old: PropertyValue | None = None,
) -> PropertyValue:  # fmt: skip
    """Store the estimate from sales as a value of `day` (today; `old`'s own day when that is
    corrected). `amount` is the estimate the user was shown and `agreed` the keys of the checks they
    answered: where either isn't what comes out now, nothing is saved."""
    if old is not None and old.kind is not PropertyValueKind.COMPARABLE_SALES:
        raise PropertyError("not_from_sales", "that value isn't an estimate from sales")
    day = old.date if old is not None else day or today
    found = compare_sales(session, details, sales, day, today)
    value = estimate_of(found, sales)
    if any(c.asks and c.key not in agreed for c in found.checks):
        raise PropertyError("sales_unanswered", "some of the sales are still asked about")
    if value.amount != amount:
        raise PropertyError("estimate_changed", "the estimate isn't the one that was shown")
    return set_value(session, details, value, today, old)


def delete_value(session: Session, details: Property, value: PropertyValue) -> None:
    hold(session, details)
    left = [v for v in values_of(session, details.account_id) if v is not value]
    if not left:
        raise PropertyError("last_value", "a property needs at least one value")
    _keeps_rows(session, details.account_id, left)
    session.delete(value)
    session.flush()
    _after_values(session, details)


def rows_of(session: Session, account_id: int) -> int:
    """How many rows of files are recorded on the property. What a mortgage's statement says
    of a loan's year counts as one beside its payments, and so does a monthly notice: a file of
    either can have no transaction. The costs and payments typed in its form are no file's: their
    transactions don't count."""
    files = session.scalar(
        select(func.count()).where(
            Transaction.account_id == account_id, Transaction.raw_action.not_in(TYPED_ACTIONS)
        )
    )
    return (files or 0) + sum(
        session.scalar(select(func.count()).where(of == account_id)) or 0
        for of in (LoanYear.account_id, LoanNotice.account_id)
    )


def _forget_refreshed(session: Session, portfolio_id: int, gone: set[int]) -> set[int]:
    """A waiting file may be a saved one read again, since tik now reads it differently. With the
    saved one gone it is a file like any other, also when the user has moved it to another account:
    the accounts of those."""
    accounts = set()
    for imp in session.scalars(
        select(Import).where(
            Import.portfolio_id == portfolio_id, Import.status == ImportStatus.STAGED
        )
    ):
        summary = imp.summary_json or {}
        if summary.get("refreshes") in gone:
            imp.summary_json = {k: v for k, v in summary.items() if k != "refreshes"}
            if imp.account_id is not None:
                accounts.add(imp.account_id)
    return accounts


def delete_property(
    session: Session, settings: Settings, details: Property, *, rows: int
) -> list[str]:
    """Delete a property with its values, its recorded rows and their files, after a backup when a
    file was saved. `rows`: how many the user agreed to lose, refused when there are others now. The
    caller holds the portfolio's lock, so no file is saved on it meanwhile. Returns the raw files to
    let go of once this is committed (`release_files`)."""
    account = session.get_one(Account, details.account_id)
    recorded = rows_of(session, account.id)
    if recorded != rows:
        raise PropertyError("has_rows", f"{recorded} recorded rows would go with the property")
    files = session.scalars(select(Import).where(Import.account_id == account.id)).all()
    # The import of the typed costs is made from the form's rows: no file was saved for it.
    if recorded or any(
        i.status is ImportStatus.COMMITTED and i.parser_version != TYPED_PARSER for i in files
    ):
        backup_database(session, settings, "delete")
    # A waiting batch of an assistant's is only of this property (its file names the account), so it
    # goes too, with its rows.
    done = [
        i
        for i in files
        if i.status in (ImportStatus.COMMITTED, ImportStatus.DISCARDED)
        or i.parser_version in BATCH_VERSIONS
    ]
    gone = {imp.id for imp in done}
    raw_files = sorted({imp.raw_path for imp in done if imp.raw_path})
    for imp in files:  # a waiting one asks again which property it is for
        if imp.id not in gone:
            imp.account_id = None
    session.execute(delete(StagedTransaction).where(StagedTransaction.import_id.in_(gone)))
    moved = _forget_refreshed(session, account.portfolio_id, gone)
    session.execute(
        update(StagedTransaction)
        .where(StagedTransaction.account_id == account.id)
        .values(account_id=None)
    )
    session.flush()
    mark_previews_due(
        session, account.portfolio_id, accounts=moved, accountless=True, other_accounts=True
    )
    session.execute(delete(Transaction).where(Transaction.account_id == account.id))
    session.execute(delete(LoanYear).where(LoanYear.account_id == account.id))  # names its import
    session.execute(delete(Import).where(Import.id.in_(gone)))
    for value in values_of(session, account.id):
        session.delete(value)
    session.execute(delete(PropertyRow).where(PropertyRow.account_id == account.id))
    session.flush()
    session.delete(details)
    session.flush()
    session.delete(account)
    session.flush()
    return raw_files


def release_files(session: Session, settings: Settings, raw_files: list[str]) -> None:
    """Delete the raw files of a deleted property that no other import needs (call after the
    deletion is committed: they are gone for good). Nothing names them any more, so one that can't
    be deleted is logged, and neither keeps the others nor fails the deletion that is done."""
    store = raw_store(settings)
    for key in raw_files:
        try:
            release_raw(session, store, Import(raw_path=key), errors_keep=not settings.raw_bucket)
        except Exception as e:
            session.rollback()
            log.error("couldn't delete a deleted property's raw file (%s)", type(e).__name__)
