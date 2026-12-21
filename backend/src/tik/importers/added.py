"""Rows added through the connector (#45): a batch an assistant prepared, kept as a file that tik
writes itself (`write`), so that a rebuild reads it again like any report.

A UTF-8 JSON object, for one account. Figures are strings, dates are ISO, and a field not named
here is refused, so that no part of a batch is ever left out silently:

    {"format": "tik added rows", "version": 1,
     "account": 12, "institution": "otsar",            the account's id and institution
     "source": "insurance bill, email of 03/05",       what the document is
     "covers": ["2021-12-01", "2021-12-31"],           optional: the days it is the whole record of
     "period": ["2021-12-01", "2021-12-31"],           optional: what a statement is about
     "rows_seen": 4,                                   optional: the rows the assistant saw
     "totals": [{"what": "money_in", "currency": "ILS", "amount": "4000"}],            optional
     "rows": [{"date": "2021-12-15", "action": "buy", ..., "source_text": "...", "unclear": []}]}

A row has the fields and rules of a manual history file's (`importers/manual.py`; a property's when
the institution is `manual`), plus `source_text` and `unclear`, the fields that the assistant
couldn't read with confidence. A row with any of those is never a transaction: it is kept aside to
be shown (`AddedBatch.unclear`). Rows are numbered from 1, and a row's `external_id` is
`added:<the file's hash, 40 characters>:<row>`.

Whether a row is history or a correction depends on the account's reports, so this reads every row
as history, and staging decides (`ingest/added_rows.py`). See
docs/plan/21-connector-for-ai-assistants.md, "Staging rows".
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, ClassVar

from tik.db.enums import NOT_OFFERED, Institution, ReportKind, TransactionType
from tik.diagnostics import vocabulary
from tik.importers.base import (
    AddedBatch,
    ParsedTransaction,
    ParseError,
    ParseResult,
    ReportFile,
    SentRow,
    StatedTotal,
    UnclearRow,
    number,
)
from tik.importers.manual import (
    ACTIONS,
    COLUMNS,
    CURRENCIES,
    HISTORY_ACTION,
    MANUAL_PREFIX,
    PROPERTY_ACTIONS,
    PROPERTY_COLUMNS,
    property_row,
    transaction_row,
)

FORMAT = "tik added rows"
FORMAT_VERSION = 1
VERSION = f"{MANUAL_PREFIX}added-1"
ID_PREFIX = "added:"  # every added row's `external_id` starts with it
SUFFIX = ".json"
KEYS = (
    "format", "version", "account", "institution", "source", "covers", "period", "rows_seen",
    "totals", "rows",
)  # fmt: skip
ROW_KEYS = ("source_text", "unclear")
TOTAL_KEYS = ("what", "currency", "amount")
# Beside the total of each action.
TOTALS = ("money_in", "money_out", "payout", "cash_start", "cash_end")

VOCABULARY: frozenset[str] = vocabulary(
    [FORMAT, *KEYS, *ROW_KEYS, *TOTAL_KEYS, *TOTALS, *COLUMNS, *PROPERTY_COLUMNS, *ACTIONS,
     *PROPERTY_ACTIONS, *CURRENCIES, *(i.value for i in Institution)]
)  # fmt: skip


def write(
    *,
    account: int,
    institution: Institution,
    source: str,
    rows: Sequence[Mapping[str, object]],
    covers: tuple[date, date] | None = None,
    period: tuple[date, date] | None = None,
    rows_seen: int | None = None,
    totals: Sequence[Mapping[str, str]] = (),
) -> bytes:
    """The file of a batch. The same batch always gives the same bytes, so that one sent twice is
    recognised by its hash: fields in one order, and none that is empty."""

    def days(of: tuple[date, date] | None) -> list[str] | None:
        return None if of is None else [day.isoformat() for day in of]

    keys = (*dict.fromkeys((*COLUMNS, *PROPERTY_COLUMNS)), *ROW_KEYS)
    data = {
        "format": FORMAT,
        "version": FORMAT_VERSION,
        "account": account,
        "institution": institution.value,
        "source": source,
        "covers": days(covers),
        "period": days(period),
        "rows_seen": rows_seen,
        "totals": [{key: total[key] for key in TOTAL_KEYS} for total in totals] or None,
        "rows": [{key: row[key] for key in keys if row.get(key)} for row in rows],
    }
    kept = {key: value for key, value in data.items() if value is not None}
    return json.dumps(kept, ensure_ascii=False, separators=(",", ":")).encode()


def _read(file: ReportFile) -> dict[str, Any] | None:
    """The file's object, when it is one of this format."""
    if file.suffix != SUFFIX:
        return None
    try:
        data = json.loads(file.data)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) and data.get("format") == FORMAT else None


def is_added(file: ReportFile) -> bool:
    return _read(file) is not None


class AddedRows:
    institution: ClassVar[Institution] = Institution.OTSAR  # per file, from its header
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    version: ClassVar[str] = VERSION

    def detect(self, file: ReportFile) -> float:
        return 1.0 if is_added(file) else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        data = _read(file)
        if data is None:
            raise ParseError(f"not a file of added rows (its format must be {FORMAT!r})")
        _known(data, KEYS, "the file")
        if data.get("version") != FORMAT_VERSION:
            raise ParseError("a version of the added rows format that tik doesn't know")
        account, seen = data.get("account"), data.get("rows_seen")
        if not _is_count(account) or not (seen is None or _is_count(seen)):
            raise ParseError("'account' and 'rows_seen' must be whole numbers")
        assert isinstance(account, int)
        institution = _institution(_text(data, "institution", "the file"))
        source = _text(data, "source", "the file")
        if not source:
            raise ParseError("the batch must name its source")
        is_property = institution is Institution.MANUAL
        result = ParseResult(institution, ReportKind.TRANSACTIONS, VERSION)
        result.preclassified = True
        batch = AddedBatch(
            account_id=account,
            source=source,
            period=_days(data, "period"),
            rows_seen=seen,
            totals=_totals(data.get("totals"), is_property),
        )
        result.added = batch
        rows = data.get("rows")
        if not isinstance(rows, list) or not rows:
            raise ParseError("no movements")
        digest = hashlib.sha256(file.data).hexdigest()[:40]
        for index, row in enumerate(rows, start=1):
            read = _row(index, row, source, is_property)
            batch.sent.append(_sent(index, row))
            if isinstance(read, UnclearRow):
                batch.unclear.append(read)
            else:
                read.external_id = f"{ID_PREFIX}{digest}:{index}"
                result.transactions.append(read)
        if covers := _days(data, "covers"):
            # With no `covers` the batch has no period at all: it says nothing about its days.
            result.period_from, result.period_to = covers
            if any(not covers[0] <= t.value_date <= covers[1] for t in result.transactions):
                raise ParseError("a movement falls outside the 'covers' dates")
        return result

    def finalize(self, result: ParseResult) -> None:
        return None


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _known(found: Mapping[str, object], keys: tuple[str, ...], where: str) -> None:
    if unknown := sorted(set(found) - set(keys)):
        raise ParseError(f"{where}: unknown field {unknown[0]!r}")


def _text(found: Mapping[str, object], key: str, where: str) -> str:
    value = found.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ParseError(f"{where}: {key!r} must be text")
    if "\0" in value:  # Postgres can't keep it
        raise ParseError(f"{where}: {key!r} has a character that can't be kept")
    return value.strip()


def _institution(value: str) -> Institution:
    """Those a manual history file takes (Kraken's history comes from its API), and a property's."""
    try:
        found = Institution(value)
    except ValueError:
        raise ParseError("unknown institution") from None
    if found is Institution.KRAKEN or (found in NOT_OFFERED and found is not Institution.MANUAL):
        raise ParseError("rows can't be added to this institution's accounts")
    return found


def _day(text: object, where: str) -> date:
    try:
        day = date.fromisoformat(text if isinstance(text, str) else "")
    except ValueError:
        day = None
    if day is None or day.isoformat() != text:  # Python also reads 20241210 and 2024-W50-2
        raise ParseError(f"{where}: a date must be written YYYY-MM-DD")
    return day


def _days(data: Mapping[str, object], key: str) -> tuple[date, date] | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 2:
        raise ParseError(f"{key!r} needs a first and a last day")
    first, last = _day(value[0], key), _day(value[1], key)
    if first > last:
        raise ParseError(f"{key!r} starts after it ends")
    return first, last


def _totals(value: object, is_property: bool) -> list[StatedTotal]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ParseError("'totals' must be a list")
    names = {*TOTALS, *(PROPERTY_ACTIONS if is_property else ACTIONS)}
    out = []
    for n, total in enumerate(value, start=1):
        where = f"total {n}"
        if not isinstance(total, dict):
            raise ParseError(f"{where}: not an object")
        _known(total, TOTAL_KEYS, where)
        what, currency = _text(total, "what", where), _text(total, "currency", where)
        amount: Decimal | None = number(_text(total, "amount", where) or None)
        if what not in names or currency not in CURRENCIES or amount is None:
            raise ParseError(f"{where}: needs a known total, a currency and an amount")
        out.append(StatedTotal(what, currency, amount))
    return out


def _sent(index: int, row: Mapping[str, Any]) -> SentRow:
    """The row's own words (`_row` has checked them)."""
    cells = {c: row[c].strip() for c in (*COLUMNS, *PROPERTY_COLUMNS) if row.get(c)}
    source_text = (row.get("source_text") or "").strip() or None
    return SentRow(index, cells, tuple(row.get("unclear") or ()), source_text)


def _row(index: int, row: object, source: str, is_property: bool) -> ParsedTransaction | UnclearRow:
    where = f"row {index}"
    if not isinstance(row, dict):
        raise ParseError(f"{where}: not an object")
    columns = tuple(PROPERTY_COLUMNS if is_property else COLUMNS)
    _known(row, (*columns, *ROW_KEYS), where)
    cells = {c: text for c in columns if (text := _text(row, c, where))}
    source_text = _text(row, "source_text", where)
    unclear = row.get("unclear") or []
    if not isinstance(unclear, list) or any(u not in columns for u in unclear):
        raise ParseError(f"{where}: 'unclear' must list fields of the row")
    if unclear:
        return UnclearRow(index, cells, tuple(unclear), source_text or None)
    # The manual file's own reading of a row, which takes its dates as they are typed there.
    day = _day(cells.get("date"), where)
    cells["date"] = f"{day:%d/%m/%Y}"
    if is_property:
        read = property_row(index, {"source": source, **cells})
    else:
        read = transaction_row(index, cells, HISTORY_ACTION)
        if read.type is TransactionType.FX_CONVERSION and read.security is not None:
            raise ParseError(f"{where}: a conversion has no security")
        read.raw_description = " · ".join(t for t in (cells.get("note"), source) if t)
        read.raw["source"] = source
    if source_text:
        read.raw["source_text"] = source_text
    return read
