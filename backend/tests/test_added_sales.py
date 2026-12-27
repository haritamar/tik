"""The file a batch of similar homes' sales waits in (`tik.importers.added_sales`). Invented."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest

from tik.importers.added_sales import SentSale, read, write
from tik.importers.base import ParseError, ReportFile
from tik.importers.detect import UnrecognizedFormatError, parse_file

SALE = {"date": "2024-05-03", "area_sqm": "80", "price": "950000"}


def data(*sales: dict[str, Any], **over: Any) -> bytes:
    whole = {"format": "tik added sales", "version": 1, "account": 3, "source": "a list",
             "currency": "ILS", "sales": list(sales) or [SALE]}  # fmt: skip
    return json.dumps(whole | over).encode()


def test_what_is_written_is_read() -> None:
    full = SALE | {"share": "0.5", "rooms": "3.5", "floor": 0, "built": 1995, "type": "דירה",
                   "land_parcel": "10001-20-3", "source_text": "line 4", "unclear": []}  # fmt: skip
    unclear = {"date": "", "area_sqm": "70", "unclear": ["date", "price"], "floor": None}
    content = write(account=3, source="רשימה", currency="ILS", sales=[full, unclear])
    found = read(content)
    assert (found.account_id, found.source, found.currency) == (3, "רשימה", "ILS")
    assert found.sales == (
        SentSale(1, date(2024, 5, 3), D(80), D(950000), D("0.5"), D("3.5"), 0, 1995, "דירה",
                 "10001-20-3", "line 4", ()),
        SentSale(2, None, D(70), None, None, None, None, None, None, None, None, ("date", "price")),
    )  # fmt: skip
    turned = dict(reversed(full.items()))
    assert content == write(account=3, source="רשימה", currency="ILS", sales=[turned, unclear])


@pytest.mark.parametrize(
    ("content", "why"),
    [
        (b"[", "not a file of added sales"),
        (data(format="tik added values"), "not a file of added sales"),
        (data(version=2), "version"),
        (data(more=1), "more"),
        (data(account="3"), "'account'"),
        (data(source=""), "source"),
        (data(currency="XXX"), "unknown currency"),
        (data(sales=[]), "no sales"),
        (data(sales=["x"]), "not an object"),
        (data(SALE | {"street": "x"}), "street"),
        (data(SALE | {"price": ""}), "'price' is missing"),
        (data(SALE | {"unclear": ["rooms"]}), "'unclear'"),
        (data(SALE | {"floor": "2"}), "'floor' must be a whole number"),
        (data(SALE | {"built": True}), "'built' must be a whole number"),
        (data(SALE | {"date": "2024-02-31"}), "sale 1"),
        (data(SALE | {"land_parcel": "10001"}), "'land_parcel'"),
        (data(SALE | {"land_parcel": "10001-020"}), "'land_parcel'"),  # not as stored
    ],
)
def test_what_isnt_such_a_file_is_refused(content: bytes, why: str) -> None:
    with pytest.raises(ParseError, match=why):
        read(content)


def test_an_upload_is_never_one() -> None:
    with pytest.raises(UnrecognizedFormatError):
        parse_file(ReportFile("sales.json", data()), [])
