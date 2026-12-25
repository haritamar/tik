"""A property's dated values prepared through the connector (#305): an appraisal, a tax assessment,
kept as a file that tik writes itself (`write`) while it waits for a person.

A UTF-8 JSON object, for one property. Figures are strings, dates are ISO, and a field not named
here is refused, so that no part of a batch is ever left out silently:

    {"format": "tik added values", "version": 1,
     "account": 12,                                    the property's account
     "source": "appraisal, email of 03/05",            what the document is
     "values": [{"date": "2024-05-03", "month_only": true, "kind": "appraisal",
                 "currency": "ILS", "amount": "1500000", "source_text": "...", "unclear": []}]}

`unclear` names the fields that the assistant couldn't read with confidence: a value with any is
only shown. Values are numbered from 1. It is no report, so no parser of `importers/detect.py`
reads it: an upload can't be one, and a rebuild leaves it out, since the saved values are kept like
those typed in the app (`ingest/added_values.py`)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from tik.db.enums import PropertyValueKind
from tik.importers.added import VERSION as ADDED_VERSION
from tik.importers.added import _day, _is_count, _known, _text
from tik.importers.added_sales import VERSION as SALES_VERSION
from tik.importers.base import PREPARED_MORTGAGE, ParseError, number
from tik.importers.manual import CURRENCIES, MANUAL_PREFIX

FORMAT = "tik added values"
FORMAT_VERSION = 1
VERSION = f"{MANUAL_PREFIX}values-1"
SUFFIX = ".json"
KEYS = ("format", "version", "account", "source", "values")
FIELDS = ("date", "kind", "currency", "amount")  # what a value needs, and what can be unclear
VALUE_KEYS = ("date", "month_only", "kind", "currency", "amount", "source_text", "unclear")
# An estimate from similar sales is made by tik from the sales themselves (`added_sales.py`).
KINDS = tuple(k for k in PropertyValueKind if k is not PropertyValueKind.COMPARABLE_SALES)

# What a property's own form writes once a person saved it, with no rows: values, or the sales that
# an estimate is made of. And all that an assistant sends to wait for a person: rows too, and a
# mortgage's document.
PROPERTY_VERSIONS = (VERSION, SALES_VERSION)
BATCH_VERSIONS = (ADDED_VERSION, *PROPERTY_VERSIONS, PREPARED_MORTGAGE)


@dataclass(frozen=True)
class SentValue:
    """A value as the document states it. A field in `unclear` may be None."""

    number: int
    day: date | None
    month_only: bool
    kind: PropertyValueKind | None
    currency: str | None
    amount: Decimal | None
    source_text: str | None
    unclear: tuple[str, ...]


@dataclass(frozen=True)
class ValueBatch:
    account_id: int
    source: str
    values: tuple[SentValue, ...]


def write(*, account: int, source: str, values: Sequence[Mapping[str, object]]) -> bytes:
    """The file of a batch. The same batch always gives the same bytes, so that one sent twice is
    recognised by its hash: fields in one order, and none that is empty."""
    data = {
        "format": FORMAT,
        "version": FORMAT_VERSION,
        "account": account,
        "source": source,
        "values": [{key: v[key] for key in VALUE_KEYS if v.get(key)} for v in values],
    }
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def read(content: bytes) -> ValueBatch:
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ParseError(f"not a file of added values (its format must be {FORMAT!r})")
    _known(data, KEYS, "the file")
    if data.get("version") != FORMAT_VERSION:
        raise ParseError("a version of the added values format that tik doesn't know")
    account, source = data.get("account"), _text(data, "source", "the file")
    if not _is_count(account):
        raise ParseError("'account' must be a whole number")
    if not source:
        raise ParseError("the batch must name its source")
    values = data.get("values")
    if not isinstance(values, list) or not values:
        raise ParseError("no values")
    assert isinstance(account, int)
    return ValueBatch(account, source, tuple(_value(n, v) for n, v in enumerate(values, start=1)))


def _value(index: int, value: Any) -> SentValue:
    where = f"value {index}"
    if not isinstance(value, dict):
        raise ParseError(f"{where}: not an object")
    _known(value, VALUE_KEYS, where)
    unclear, month_only = value.get("unclear") or [], value.get("month_only") or False
    if not isinstance(unclear, list) or any(u not in FIELDS for u in unclear):
        raise ParseError(f"{where}: 'unclear' must list fields of the value")
    if not isinstance(month_only, bool):
        raise ParseError(f"{where}: 'month_only' must be true or false")
    said = {key: _text(value, key, where) for key in FIELDS}
    for key, text in said.items():
        if not text and key not in unclear:
            raise ParseError(f"{where}: {key!r} is missing")
    if said["kind"] and said["kind"] not in KINDS:
        raise ParseError(f"{where}: unknown kind {said['kind']!r}")
    if said["currency"] and said["currency"] not in CURRENCIES:
        raise ParseError(f"{where}: unknown currency {said['currency']!r}")
    return SentValue(
        number=index,
        day=_day(said["date"], where) if said["date"] else None,
        month_only=month_only,
        kind=PropertyValueKind(said["kind"]) if said["kind"] else None,
        currency=said["currency"] or None,
        amount=number(said["amount"]) if said["amount"] else None,
        source_text=_text(value, "source_text", where) or None,
        unclear=tuple(unclear),
    )
