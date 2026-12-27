"""Sales of similar homes prepared through the connector (#306), kept as a file that tik writes
itself (`write`) while they wait for a person.

A UTF-8 JSON object, for one property. Figures are strings, dates are ISO, and a field not named
here is refused, so that no part of a batch is ever left out silently:

    {"format": "tik added sales", "version": 1,
     "account": 12,                                    the property's account
     "source": "list of sales, read on 03/05",         what the document is
     "currency": "ILS",                                of every price
     "sales": [{"date": "2024-05-03", "area_sqm": "80", "price": "950000", "share": "0.5",
                "rooms": "3.5", "floor": 2, "built": 1995, "type": "apartment",
                "land_parcel": "10001-20-3", "source_text": "...", "unclear": []}]}

`price` is of the share sold, and no `share` is the whole home. `unclear` names the fields that the
assistant couldn't read with confidence: a sale with any is only shown. `land_parcel` is as
`tik.land_parcel` stores it. Sales are numbered from 1.
Like a property's values (`added_values.py`) it is no report, so no parser of
`importers/detect.py` reads it: an upload can't be one, and a rebuild leaves it out."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from tik.importers.added import _day, _is_count, _known, _text
from tik.importers.base import ParseError, number
from tik.importers.manual import CURRENCIES, MANUAL_PREFIX
from tik.land_parcel import read_parcel

FORMAT = "tik added sales"
FORMAT_VERSION = 1
VERSION = f"{MANUAL_PREFIX}sales-1"
KEYS = ("format", "version", "account", "source", "currency", "sales")
NEEDED = ("date", "area_sqm", "price")
UNCLEAR = (*NEEDED, "share")  # what the estimate is made of
SALE_KEYS = (
    "date", "area_sqm", "price", "share", "rooms", "floor", "built", "type", "land_parcel",
    "source_text", "unclear",
)  # fmt: skip


@dataclass(frozen=True)
class SentSale:
    """A sale as its source states it. A field in `unclear` may be None."""

    number: int
    day: date | None
    area_sqm: Decimal | None
    price: Decimal | None  # of the share sold
    share: Decimal | None  # None: nothing was said of it
    rooms: Decimal | None
    floor: int | None
    built: int | None
    kind: str | None
    land_parcel: str | None  # its block, parcel and sub-parcel (`tik.land_parcel`)
    source_text: str | None
    unclear: tuple[str, ...]


@dataclass(frozen=True)
class SalesBatch:
    account_id: int
    source: str
    currency: str
    sales: tuple[SentSale, ...]


def write(
    *, account: int, source: str, currency: str, sales: Sequence[Mapping[str, object]]
) -> bytes:
    """The file of a batch. The same batch always gives the same bytes, so that one sent twice is
    recognised by its hash: fields in one order, and none that is empty (a ground floor is 0)."""
    data = {
        "format": FORMAT,
        "version": FORMAT_VERSION,
        "account": account,
        "source": source,
        "currency": currency,
        "sales": [
            {key: s[key] for key in SALE_KEYS if s.get(key) not in (None, "", [])} for s in sales
        ],
    }
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def read(content: bytes) -> SalesBatch:
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ParseError(f"not a file of added sales (its format must be {FORMAT!r})")
    _known(data, KEYS, "the file")
    if data.get("version") != FORMAT_VERSION:
        raise ParseError("a version of the added sales format that tik doesn't know")
    account = data.get("account")
    source, currency = _text(data, "source", "the file"), _text(data, "currency", "the file")
    if not _is_count(account):
        raise ParseError("'account' must be a whole number")
    if not source:
        raise ParseError("the batch must name its source")
    if currency not in CURRENCIES:
        raise ParseError(f"unknown currency {currency!r}")
    sales = data.get("sales")
    if not isinstance(sales, list) or not sales:
        raise ParseError("no sales")
    assert isinstance(account, int)
    return SalesBatch(
        account, source, currency, tuple(_sale(n, s) for n, s in enumerate(sales, start=1))
    )


def _whole(sale: Mapping[str, Any], key: str, where: str) -> int | None:
    value = sale.get(key)
    if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
        raise ParseError(f"{where}: {key!r} must be a whole number")
    return value


def _sale(index: int, sale: Any) -> SentSale:
    where = f"sale {index}"
    if not isinstance(sale, dict):
        raise ParseError(f"{where}: not an object")
    _known(sale, SALE_KEYS, where)
    unclear = sale.get("unclear") or []
    if not isinstance(unclear, list) or any(u not in UNCLEAR for u in unclear):
        raise ParseError(f"{where}: 'unclear' must list fields of the sale")
    for key in NEEDED:
        if not _text(sale, key, where) and key not in unclear:
            raise ParseError(f"{where}: {key!r} is missing")

    def figure(key: str) -> Decimal | None:
        text = _text(sale, key, where)
        return number(text) if text else None

    parcel = _text(sale, "land_parcel", where) or None
    if parcel is not None and read_parcel(parcel) != parcel:
        raise ParseError(f"{where}: 'land_parcel' must be a block, a parcel and a sub-parcel")
    said = _text(sale, "date", where)
    return SentSale(
        number=index,
        day=_day(said, where) if said else None,
        area_sqm=figure("area_sqm"),
        price=figure("price"),
        share=figure("share"),
        rooms=figure("rooms"),
        floor=_whole(sale, "floor", where),
        built=_whole(sale, "built", where),
        kind=_text(sale, "type", where) or None,
        land_parcel=parcel,
        source_text=_text(sale, "source_text", where) or None,
        unclear=tuple(unclear),
    )
