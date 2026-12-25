"""A mortgage's document that an assistant read (#419), of any bank: a yearly statement or a monthly
notice, kept as a file that tik writes itself (`write_statement`, `write_notice`).

A UTF-8 JSON object, for one property and one document. Figures are strings, dates are ISO, and a
field not named here is refused, so that no part of it is ever left out silently:

    {"format": "tik added mortgage", "version": 1,
     "account": 12,                                    the property's account
     "source": "mortgage statement of 2023",           what the document is
     "currency": "ILS",
     "statement": {"year": 2023, "balance_date": "2023-12-31",
                   "loans": [{"number": "12-345-6", "figures": [
                       {"name": "month_1", "amount": "1000", "source_text": "..."}]}]}}

or, in place of `statement`:

     "notice": {"bank_account": "123456", "month": "2024-03", "figures": [
                   {"name": "interest", "amount": "500", "source_text": "..."}]}

Every figure tik needs must be there, by its name (`LOAN_FIGURES`, `NOTICE_FIGURES`): one that the
document leaves blank is "0", and one that the assistant couldn't read has `unclear: true`. The
checks are those of the bank's PDF (`otsar_mortgage.py`, `otsar_mortgage_notice.py`), and what
comes out is the same, with the payments labelled as manual. A document with an unclear figure gives
no loan and no notice: it is only shown (`ParseResult.prepared`). See
docs/plan/21-connector-for-ai-assistants.md, "A property's mortgage".
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, ClassVar

from tik.db.enums import Institution, PropertyItem, ReportKind
from tik.diagnostics import vocabulary
from tik.importers.added import SUFFIX, _day, _is_count, _known, _text
from tik.importers.base import (
    PREPARED_MORTGAGE,
    LoanNotice,
    ParseError,
    ParseResult,
    PreparedMortgage,
    ReportFile,
    StatedFigure,
    number,
)
from tik.importers.manual import HISTORY_ACTION
from tik.importers.otsar_mortgage import OWED_PARTS, PARTS, add_loan, check_loan, number_rows
from tik.importers.otsar_mortgage_notice import add_notice, month_of

FORMAT = "tik added mortgage"
FORMAT_VERSION = 1
VERSION = PREPARED_MORTGAGE
CURRENCY = "ILS"
MOST = Decimal(10) ** 13
PAYMENT_ACTION = f"{HISTORY_ACTION}{PropertyItem.MORTGAGE_PAYMENT.value}"
MONTHS = tuple(f"month_{n}" for n in range(1, 13))
LOAN_FIGURES = (*MONTHS, "paid", *PARTS, "parts", *OWED_PARTS, "owed")
NOTICE_FIGURES = ("interest", "fees")
INTEREST_TOTAL = "interest_total"  # of the notice's own table by kind of interest, when it has one

KEYS = ("format", "version", "account", "source", "currency", "statement", "notice")
STATEMENT_KEYS = ("year", "balance_date", "loans")
LOAN_KEYS = ("number", "figures")
NOTICE_KEYS = ("bank_account", "month", "figures")
FIGURE_KEYS = ("name", "amount", "source_text", "unclear")

# As printed, by any bank: a hidden one ("****1234") isn't whole.
_LOAN = re.compile(r"(?=(?:.*\d){3})[0-9A-Za-z][0-9A-Za-z./ -]{2,39}")
_BANK_ACCOUNT = re.compile(r"\d{4,12}")
_MONTH = re.compile(r"\d{4}-\d{2}")

Figures = Sequence[Mapping[str, object]]


def write_statement(
    *,
    account: int,
    source: str,
    year: int,
    balance_date: str,
    loans: Sequence[tuple[str, Figures]],
) -> bytes:
    """The file of a yearly statement: each loan's number, and its figures. The same document read
    the same way always gives the same bytes, so that one sent twice is recognised by its hash."""
    listed = [{"number": n, "figures": _figures(of, LOAN_FIGURES)} for n, of in loans]
    said = {"year": year, "balance_date": balance_date, "loans": listed}
    return _write(account, source, "statement", said)


def write_notice(
    *, account: int, source: str, bank_account: str, month: str, figures: Figures
) -> bytes:
    """The file of a monthly notice."""
    listed = _figures(figures, (*NOTICE_FIGURES, INTEREST_TOTAL))
    said = {"bank_account": bank_account, "month": month, "figures": listed}
    return _write(account, source, "notice", said)


def _figures(figures: Figures, order: tuple[str, ...]) -> list[dict[str, object]]:
    """In one order, with no empty field."""

    def place(figure: Mapping[str, object]) -> int:
        name = figure.get("name")
        return order.index(name) if name in order else len(order)

    return [{k: f[k] for k in FIGURE_KEYS if f.get(k)} for f in sorted(figures, key=place)]


def _write(account: int, source: str, kind: str, said: Mapping[str, object]) -> bytes:
    data = {
        "format": FORMAT, "version": FORMAT_VERSION, "account": account, "source": source,
        "currency": CURRENCY, kind: said,
    }  # fmt: skip
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def _read(file: ReportFile) -> dict[str, Any] | None:
    """The file's object, when it is one of this format."""
    if file.suffix != SUFFIX:
        return None
    try:
        data = json.loads(file.data)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) and data.get("format") == FORMAT else None


def is_added_mortgage(file: ReportFile) -> bool:
    return _read(file) is not None


class AddedMortgage:
    institution: ClassVar[Institution] = Institution.MANUAL
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    version: ClassVar[str] = VERSION

    def detect(self, file: ReportFile) -> float:
        return 1.0 if is_added_mortgage(file) else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        data = _read(file)
        if data is None:
            raise ParseError(f"not a file of an added mortgage (its format must be {FORMAT!r})")
        _known(data, KEYS, "the file")
        if data.get("version") != FORMAT_VERSION:
            raise ParseError("a version of the added mortgage format that tik doesn't know")
        account, source = data.get("account"), _text(data, "source", "the file")
        if not _is_count(account):
            raise ParseError("'account' must be a whole number")
        assert isinstance(account, int)
        if not source:
            raise ParseError("the document must be named")
        if _text(data, "currency", "the file") != CURRENCY:
            raise ParseError("the mortgage must be in shekels")
        statement, notice = data.get("statement"), data.get("notice")
        if (statement is None) is (notice is None):
            raise ParseError("needs either a statement or a notice")
        result = ParseResult(self.institution, self.report_kind, VERSION)
        result.preclassified = True
        if statement is not None:
            _statement(result, account, source, statement)
        else:
            _notice(result, account, source, notice)
        return result

    def finalize(self, result: ParseResult) -> None:
        return None


def _object(value: object, keys: tuple[str, ...], where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ParseError(f"{where}: not an object")
    _known(value, keys, where)
    return value


def _statement(result: ParseResult, account: int, source: str, value: object) -> None:
    said = _object(value, STATEMENT_KEYS, "the statement")
    year = said.get("year")
    if not _is_count(year) or not 1900 <= year <= 9999:  # type: ignore[operator]
        raise ParseError("the statement's year isn't there")
    assert isinstance(year, int)
    if _day(said.get("balance_date"), "the balance's date") != date(year, 12, 31):
        raise ParseError("the balance isn't of the end of the payments' year")
    listed = said.get("loans")
    if not isinstance(listed, list) or not listed:
        raise ParseError("no loans")
    loans: list[tuple[str, tuple[StatedFigure, ...]]] = []
    for n, value_ in enumerate(listed, start=1):
        where = f"loan {n}"
        one = _object(value_, LOAN_KEYS, where)
        loan = " ".join(_text(one, "number", where).split())
        if not _LOAN.fullmatch(loan):
            raise ParseError(f"{where}: its number isn't whole")
        figures = _stated(one.get("figures"), LOAN_FIGURES, (), where)
        try:
            check_loan(_cells(figures), {f.name for f in figures if f.unclear})
        except ParseError as e:
            raise ParseError(f"{where}: {e}", gap=e.gap) from None
        loans.append((loan, figures))
    if len({loan_key(loan) for loan, _ in loans}) < len(loans):
        raise ParseError("a loan is listed twice")
    result.period_from, result.period_to = date(year, 1, 1), date(year, 12, 31)
    result.prepared = PreparedMortgage(account, source, year=year, loans=tuple(loans))
    if result.prepared.unclear:
        return
    for loan, figures in loans:
        add_loan(result, loan, year, _cells(figures), PAYMENT_ACTION, {"source": source})
    number_rows(result)


def _notice(result: ParseResult, account: int, source: str, value: object) -> None:
    said = _object(value, NOTICE_KEYS, "the notice")
    bank_account = _text(said, "bank_account", "the notice")
    if not _BANK_ACCOUNT.fullmatch(bank_account):
        raise ParseError(
            "the bank account's number must be 4 to 12 digits, without the bank's and the branch's"
        )
    month = _text(said, "month", "the notice")
    if not _MONTH.fullmatch(month):
        raise ParseError("the notice's month must be written YYYY-MM")
    first = _day(f"{month}-01", "the notice's month")
    figures = _stated(said.get("figures"), NOTICE_FIGURES, (INTEREST_TOTAL,), "the notice")
    cells = _cells(figures)
    if any(amount < 0 for amount in cells.values()):
        raise ParseError("a negative amount, which tik doesn't read yet")
    clear = _cells([f for f in figures if not f.unclear])
    interest, total = clear.get("interest"), clear.get(INTEREST_TOTAL)
    if interest is not None and total is not None and interest != total:
        raise ParseError("the housing loans' interest differs from its own table's total")
    result.prepared = PreparedMortgage(
        account, source, month=first, bank_account=bank_account, figures=figures
    )
    if result.prepared.unclear:
        result.period_from, result.period_to = month_of(first)
    else:
        add_notice(result, LoanNotice(first, bank_account, cells["interest"], cells["fees"]))


def _stated(
    value: object, needed: tuple[str, ...], also: tuple[str, ...], where: str
) -> tuple[StatedFigure, ...]:
    """The figures of a loan or a notice: each once, and every one that tik needs."""
    if not isinstance(value, list):
        raise ParseError(f"{where}: no figures")
    found: dict[str, StatedFigure] = {}
    for one in value:
        figure = _object(one, FIGURE_KEYS, f"{where}: a figure")
        name = _text(figure, "name", where)
        if name not in needed and name not in also:
            raise ParseError(f"{where}: unknown figure {name!r}")
        if name in found:
            raise ParseError(f"{where}: {name!r} is there twice")
        unclear = figure.get("unclear") or False
        if not isinstance(unclear, bool):
            raise ParseError(f"{where}: 'unclear' must be true or false")
        amount = number(_text(figure, "amount", where) or None)
        if amount is not None and (amount >= MOST or -int(amount.as_tuple().exponent) > 2):
            raise ParseError(f"{where}: {name!r} isn't an amount in shekels and agorot")
        if amount is None and not unclear:
            raise ParseError(f"{where}: {name!r} has no amount")
        words = _text(figure, "source_text", where) or None
        if amount and words is None:
            raise ParseError(f"{where}: {name!r} needs the words it was read from")
        found[name] = StatedFigure(name, amount, words, unclear)
    if missing := [name for name in needed if name not in found]:
        raise ParseError(f"{where}: the document must state {', '.join(missing)}")
    return tuple(found[name] for name in (*needed, *also) if name in found)


def _cells(figures: Sequence[StatedFigure]) -> dict[str, Decimal]:
    return {f.name: f.amount for f in figures if f.amount is not None}


def loan_key(loan: str) -> str:
    """A loan's number without how it is written: an assistant may read its dashes otherwise than
    the bank's own file prints them."""
    return re.sub(r"[^0-9A-Z]", "", loan.upper())


VOCABULARY: frozenset[str] = vocabulary(
    [FORMAT, *KEYS, *STATEMENT_KEYS, *LOAN_KEYS, *NOTICE_KEYS, *FIGURE_KEYS, *LOAN_FIGURES,
     *NOTICE_FIGURES, INTEREST_TOTAL, CURRENCY]
)  # fmt: skip
