"""The file a batch of a property's values waits in (`tik.importers.added_values`). Invented."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest

from tik.db.enums import PropertyValueKind
from tik.importers.added_values import read, write
from tik.importers.base import ParseError, ReportFile
from tik.importers.detect import UnrecognizedFormatError, parse_file

VALUE = {"date": "2024-05-03", "kind": "appraisal", "currency": "ILS", "amount": "1500000"}


def data(*values: dict[str, Any], **over: Any) -> bytes:
    whole = {"format": "tik added values", "version": 1, "account": 3, "source": "a letter",
             "values": list(values) or [VALUE]}  # fmt: skip
    return json.dumps(whole | over).encode()


def test_what_is_written_is_read() -> None:
    unclear = {"date": "", "kind": "purchase", "unclear": ["date", "amount", "currency"]}
    content = write(account=3, source="מכתב", values=[
        VALUE | {"month_only": True, "source_text": "line 4", "unclear": []}, unclear,
    ])  # fmt: skip
    found = read(content)
    assert (found.account_id, found.source) == (3, "מכתב")
    first, second = found.values
    assert (first.number, first.day, first.month_only) == (1, date(2024, 5, 3), True)
    assert (first.kind, first.amount) == (PropertyValueKind.APPRAISAL, D(1500000))
    assert (first.currency, first.source_text, first.unclear) == ("ILS", "line 4", ())
    assert (second.number, second.day, second.amount, second.currency) == (2, None, None, None)
    assert second.unclear == ("date", "amount", "currency")
    assert content == write(account=3, source="מכתב", values=[
        {"unclear": [], "source_text": "line 4", "month_only": True, **VALUE}, unclear,
    ])  # fmt: skip


@pytest.mark.parametrize(
    ("content", "why"),
    [
        (b"[", "not a file of added values"),
        (data(format="tik added rows"), "not a file of added values"),
        (data(version=2), "version"),
        (data(more=1), "more"),
        (data(account="3"), "'account'"),
        (data(source=""), "source"),
        (data(values=[]), "no values"),
        (data(values=["x"]), "not an object"),
        (data(VALUE | {"low": "1"}), "low"),
        (data(VALUE | {"amount": ""}), "'amount' is missing"),
        (data(VALUE | {"kind": "comparable_sales"}), "unknown kind"),
        (data(VALUE | {"currency": "XXX"}), "unknown currency"),
        (data(VALUE | {"unclear": ["note"]}), "'unclear'"),
        (data(VALUE | {"month_only": "yes"}), "'month_only'"),
        (data(VALUE | {"date": "2024-02-31"}), "value 1"),
    ],
)
def test_what_isnt_such_a_file_is_refused(content: bytes, why: str) -> None:
    with pytest.raises(ParseError, match=why):
        read(content)


def test_an_upload_is_never_one() -> None:
    with pytest.raises(UnrecognizedFormatError):
        parse_file(ReportFile("values.json", data()), [])
