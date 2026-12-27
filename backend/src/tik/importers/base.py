"""Parser interface and the shapes parsers return. See docs/plan/05-parsers/00-overview.md,
"Parsers".

Every parser implements `detect(file) -> score` and `parse(file) -> ParseResult`. Parsers read
files only: they never touch the DB. Action types are resolved afterwards by `mapping.classify`,
then `finalize` lets a parser apply type-dependent rules (e.g. Excellence signs amounts by type).

Sign convention for transactions: `quantity` is signed (+ in, - out). `amount_ccy` is the signed
effect on cash from the account's point of view: the account's own cash for cash_model=inside, the
linked checking account for cash_model=outside (Otsar's `תמורה`). Cost components (commission,
custody_fee, tax_il, tax_foreign) are positive costs; a refund is negative.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import Decimal, InvalidOperation
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, Protocol

from tik.db.enums import (
    Institution,
    PriceUnit,
    PropertyItem,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.file_codes import FileCode
from tik.importers.safezip import SafeZip, UnsafeZipError
from tik.importers.workbook import (
    MAX_EXPONENT,
    Cell,
    Row,
    Sheet,
    WorkbookError,
    WorkbookTooLargeError,
    read_xls,
    read_xlsx,
)
from tik.notes import Note
from tik.text import decode_entities, normalize_text

if TYPE_CHECKING:  # tik.diagnostics imports this module: only its types are needed here
    import pypdf

    from tik.diagnostics.location import Location, PdfLocation

ZERO = Decimal(0)
JSONValue = str | None
EXCEL_EPOCH = date(1899, 12, 30)


@dataclass(frozen=True)
class Gap:
    """What a failed balance check missed by: the computed total less the reported one, in the
    currency's ISO code. Decimal only."""

    amount: Decimal
    currency: str


class LocatedError(Exception):
    """An error a reader of a file can say where it happened and by how much a check missed
    (`location`, `gap`): the base of `ParseError` and of the errors of the readers outside
    `importers/` (track files, Maya price files, the TASE catalogs), which `located` marks and
    `tik.errorlog` reads. Subclasses keep their own bases (`ParseError` is a `ValueError`)."""

    location: Location | None = None
    gap: Gap | None = None


class ParseError(LocatedError, ValueError):
    """The file looks like a known report but breaks an assumption. Never guess: fail loudly.

    `str(e)` is the message, as ever. `location` says where in the file the parser was (set by
    `located` around its row and line loops, never at the raise site) and `gap`, for a failed
    balance check, by how much it missed: both are for tik.diagnostics, never shown to users.
    """

    def __init__(self, message: str, *, gap: Gap | None = None) -> None:
        super().__init__(message)
        self.location = None
        self.gap = gap


class UnreadReportError(ParseError):
    """A report tik recognises but doesn't read yet, by design (not a failure to log): `code`
    is the answer's code, which the UI words."""

    def __init__(self, code: FileCode, message: str) -> None:
        super().__init__(message)
        self.code = code


@contextmanager
def located(where: Location | Callable[[], Location | None] | None) -> Iterator[None]:
    """Mark a `ParseError` (or other `LocatedError`) raised inside the block with where it
    happened. The innermost block wins (an outer one only fills a location left empty); other
    exceptions pass untouched.
    `where` may be a function, called only when an error escapes, so a costly location (an XML
    element's path) is worked out only when it is needed."""
    try:
        yield
    except LocatedError as e:
        if e.location is None:
            try:
                e.location = where() if callable(where) else where
            except Exception:  # a location is a diagnostic aid: never hide the parse error
                e.location = None
        raise


@dataclass(frozen=True)
class SecurityRef:
    key: str  # TASE security number, or a symbol for crypto
    currency: str | None  # None when the report doesn't say (flagged for review)
    price_unit: PriceUnit
    name: str | None = None
    symbol: str | None = None
    isin: str | None = None
    kind: SecurityKind | None = None
    # True only when `currency` is the security's own quote currency, as the report states it
    # (not the currency a trade was paid in, or one assumed for a kind of asset): only a stated
    # currency may set, replace or conflict with the one stored.
    currency_stated: bool = False

    def __post_init__(self) -> None:
        # Here, so that every importer's names are stored and shown without HTML entities.
        if self.name is not None:
            object.__setattr__(self, "name", decode_entities(self.name))


@dataclass
class ParsedTransaction:
    file_row_index: int
    value_date: date
    raw_action: str  # normalized
    currency: str
    amount_ccy: Decimal
    raw: dict[str, JSONValue]
    raw_description: str | None = None
    trade_date: date | None = None
    settle_date: date | None = None
    ts_utc: datetime | None = None
    security: SecurityRef | None = None
    quantity: Decimal | None = None
    price: Decimal | None = None
    price_unit: PriceUnit | None = None
    amount_ils: Decimal | None = None
    fx_rate: Decimal | None = None
    commission: Decimal = ZERO
    custody_fee: Decimal = ZERO
    tax_il: Decimal = ZERO
    tax_foreign: Decimal = ZERO
    external_id: str | None = None
    group_ref: str | None = None
    type: TransactionType = TransactionType.UNKNOWN
    property_item: PropertyItem | None = None  # a property's row (see `db.models`)
    outside_cash: bool = False
    # The report gives only a period for this row (a pension's yearly transfer total), not its
    # day: value_date is a placeholder, and the portfolio is asked for the date before committing.
    date_range: tuple[date, date] | None = None


@dataclass
class ParsedHolding:
    file_row_index: int
    security: SecurityRef
    quantity: Decimal
    raw: dict[str, JSONValue]
    price: Decimal | None = None
    value_ils: Decimal | None = None
    value_ccy: Decimal | None = None
    cost_basis_ils: Decimal | None = None


@dataclass(frozen=True)
class ParsedCash:
    currency: str
    amount: Decimal
    display_only: bool = False  # e.g. Otsar's checking balance: outside the portfolio


@dataclass(frozen=True)
class Statement:
    """Balances a report states for its period (a pension fund's report): the account's cash
    before the period and at its end. `rounded`: the report rounds its figures (to the shekel).
    `printed_opening`: in a year that restates the previous closing, the opening before the
    report's own adjustment (`opening` has it added); None in any other report."""

    opening: Decimal
    closing: Decimal
    rounded: bool = False
    printed_opening: Decimal | None = None


@dataclass(frozen=True)
class ParsedLoan:
    """A loan on a year's mortgage statement: what its payments of the year were made of, and what
    is owed at the year's end. The payments themselves are transactions."""

    number: str
    year: int
    principal: Decimal
    principal_indexation: Decimal
    interest: Decimal
    interest_indexation: Decimal
    other_payments: Decimal
    early_repayment_fees: Decimal
    late_interest: Decimal
    owed_principal: Decimal
    owed_indexation: Decimal
    owed_arrears: Decimal
    owed_late_interest: Decimal


@dataclass(frozen=True)
class StatedTotal:
    """A total that the document of a batch states: of an action, or one of `added.TOTALS`."""

    what: str
    currency: str
    amount: Decimal


@dataclass(frozen=True)
class UnclearRow:
    """A row of a batch that the assistant couldn't read with confidence: shown, never saved."""

    file_row_index: int
    cells: dict[str, str]
    fields: tuple[str, ...]  # the unclear ones
    source_text: str | None = None


@dataclass(frozen=True)
class SentRow:
    """A row of a batch as the assistant sent it, to show beside what tik reads from it."""

    number: int  # from 1, the `file_row_index` of its transaction
    cells: dict[str, str]
    unclear: tuple[str, ...] = ()
    source_text: str | None = None


@dataclass
class AddedBatch:
    """What a batch prepared by an assistant says beside its rows (importers/added.py)."""

    account_id: int
    source: str
    period: tuple[date, date] | None = None  # what the statement is about
    rows_seen: int | None = None
    totals: list[StatedTotal] = field(default_factory=list)
    unclear: list[UnclearRow] = field(default_factory=list)
    sent: list[SentRow] = field(default_factory=list)  # every row, in order
    # The rows an answer left out (`ingest/staging.py` takes them out of the transactions).
    left_out: list[ParsedTransaction] = field(default_factory=list)


@dataclass(frozen=True)
class PdfPiece:
    """A piece of a PDF page's text and where it begins, in points from the bottom left."""

    x: float
    y: float
    text: str


@dataclass(frozen=True)
class LoanNotice:
    """A month's notice of what a bank account's housing loans cost, for all of them together."""

    month: date  # its first day
    bank_account: str
    interest: Decimal  # without its indexation
    fees: Decimal


@dataclass(frozen=True)
class StatedFigure:
    """A figure of a mortgage's document as an assistant read it."""

    name: str
    amount: Decimal | None  # None only when unclear
    source_text: str | None
    unclear: bool


@dataclass(frozen=True)
class PreparedMortgage:
    """What an assistant read from one mortgage document (importers/added_mortgage.py): a yearly
    statement (`year`, and each loan's figures by its number) or a monthly notice (`month`, its
    bank account and figures)."""

    account_id: int
    source: str
    year: int | None = None
    loans: tuple[tuple[str, tuple[StatedFigure, ...]], ...] = ()
    month: date | None = None
    bank_account: str | None = None
    figures: tuple[StatedFigure, ...] = ()

    @property
    def unclear(self) -> bool:
        return any(f.unclear for of in (self.figures, *(x for _, x in self.loans)) for f in of)


# A mortgage's files are a property's: the bank's own (`importers/otsar_mortgage*.py`), and those
# an assistant prepared (`importers/added_mortgage.py`), which count until the bank's own come.
MORTGAGE_PREFIX = "otsar-mortgage-"
PREPARED_MORTGAGE = "manual-mortgage-1"


def is_mortgage(parser_version: str | None) -> bool:
    return parser_version == PREPARED_MORTGAGE or (parser_version or "").startswith(MORTGAGE_PREFIX)


def bank_account_key(number: str) -> str:
    """A bank account's number as it is compared: one document prints its leading zeros and another
    leaves them out."""
    return number.lstrip("0")


@dataclass
class ParseResult:
    institution: Institution
    report_kind: ReportKind
    parser_version: str
    external_account_no: str | None = None
    period_from: date | None = None
    period_to: date | None = None
    as_of: date | None = None
    transactions: list[ParsedTransaction] = field(default_factory=list)
    holdings: list[ParsedHolding] = field(default_factory=list)
    cash: list[ParsedCash] = field(default_factory=list)
    warnings: list[Note] = field(default_factory=list)
    # True while amounts are still unsigned (Excellence before finalize): amount conditions in
    # action mappings can't be evaluated then, so such rules don't match.
    amounts_unsigned: bool = False
    # True when the parser types its rows itself (manual history): action mappings don't apply.
    preclassified: bool = False
    statement: Statement | None = None
    loans: list[ParsedLoan] = field(default_factory=list)  # a mortgage statement's
    notice: LoanNotice | None = None  # a mortgage notice's
    account_name: str | None = None  # a default name for a new account (e.g. the fund's name)
    opened: date | None = None  # the account's opening day, when the report states it (IBKR)
    # A pension yearly report's investment track, as the report words it (None when not found):
    # the link to the regulator's tracks is made from it (reconcile/track_link.py).
    track_name: str | None = None
    added: AddedBatch | None = None  # a batch prepared by an assistant (importers/added.py)
    # The rows of a manual file that an answer left out, as `AddedBatch.left_out` of a batch.
    left_out: list[ParsedTransaction] = field(default_factory=list)
    prepared: PreparedMortgage | None = None  # a mortgage's document an assistant read


ROW_HEIGHT = 2.0  # points between the heights of one row's pieces


def pdf_rows(page: Sequence[PdfPiece]) -> list[list[tuple[int, PdfPiece]]]:
    """A page's pieces by row, top down, each with its index on the page: the pieces of one row
    can sit a little above or below each other."""
    rows: list[list[tuple[int, PdfPiece]]] = []
    for item in sorted(enumerate(page), key=lambda p: -p[1].y):
        if rows and rows[-1][0][1].y - item[1].y <= ROW_HEIGHT:
            rows[-1].append(item)
        else:
            rows.append([item])
    return [sorted(row) for row in rows]


def clear_income_quantities(result: ParseResult) -> None:
    """Dividends and interest name a security but don't change its quantity."""
    for t in result.transactions:
        if t.type in (TransactionType.DIVIDEND, TransactionType.INTEREST):
            t.quantity = None


class ReportFile:
    """An uploaded file, read lazily as a workbook or as CSV (also a CSV inside a zip)."""

    def __init__(self, name: str, data: bytes, modified: datetime | None = None) -> None:
        self.name = name
        self.data = data
        self.suffix = Path(name).suffix.lower()
        self.modified = modified  # the file's own time on disk, when read from a path
        self.pdf_problem: str | None = None  # why a PDF's text couldn't be read
        self.sheet_problem: str | None = None  # why a workbook was refused (too big)

    @classmethod
    def from_path(cls, path: Path) -> ReportFile:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
        return cls(path.name, path.read_bytes(), mtime)

    def own_date(self, tz: tzinfo) -> date | None:
        """When the file was made, in `tz`: the workbook's own creation time if it records one
        (Excellence's do), else its time on disk (when it was downloaded)."""
        try:
            with zipfile.ZipFile(io.BytesIO(self.data)) as z:
                core = SafeZip(z).read("docProps/core.xml").decode("utf-8")
            stamp = re.search(r"<dcterms:created[^>]*>([^<]+)<", core)
            if stamp:
                return datetime.fromisoformat(stamp.group(1)).astimezone(tz).date()
        except (KeyError, ValueError, zipfile.BadZipFile):  # UnsafeZipError is a ValueError
            pass
        return self.modified.astimezone(tz).date() if self.modified else None

    @cached_property
    def sheets(self) -> list[Sheet]:
        """Workbook sheets, or [] when the file isn't a readable workbook."""
        try:
            if self.suffix == ".xls":
                return read_xls(self.data)
            if self.suffix in (".xlsx", ".xlsm"):
                return read_xlsx(io.BytesIO(self.data))
        except WorkbookTooLargeError as e:
            self.sheet_problem = str(e)
            return []
        except WorkbookError:
            return []
        return []

    @cached_property
    def _pdf_pages(self) -> list[tuple[str, list[list[str]], list[PdfPiece]]]:
        """Each page's text, its pieces of text grouped by line (see `pdf_cells`) and the pieces
        with their places, or [] when the file isn't a readable PDF."""
        if self.suffix != ".pdf":
            return []
        import pypdf  # heavy: only a PDF report needs it, not the API's start

        try:
            reader = pypdf.PdfReader(io.BytesIO(self.data))
            # A PDF that only restricts permissions opens with an empty password.
            if reader.is_encrypted and not reader.decrypt(""):
                self.pdf_problem = "the PDF is password-protected: save a copy without the password"
                return []
            pages = []
            for page in reader.pages:
                places: list[tuple[float, float, str]] = []
                text, rows = page_text(page, places)
                pages.append((text, rows, [PdfPiece(*place) for place in places]))
        except Exception:  # any failure inside pypdf means an unreadable file
            self.pdf_problem = "the PDF can't be read (damaged or incomplete?)"
            return []
        return pages

    @cached_property
    def _pdf_counts(self) -> dict[str, list[int]]:
        """Per page, how many entries `pdf_cells` and `pdf_lines` take from it."""
        return {
            "cells": [len(rows) for _, rows, _ in self._pdf_pages],
            "lines": [
                sum(1 for line in text.splitlines() if pdf_text(line))
                for text, _, _ in self._pdf_pages
            ],
        }

    def pdf_page_counts(self, basis: Literal["cells", "lines"]) -> list[int]:
        """How many entries of `pdf_cells` ("cells") or `pdf_lines` ("lines") each page holds,
        in page order: what `PdfLocation.from_global` needs to place a global index."""
        return self._pdf_counts[basis]

    def pdf_location(self, basis: Literal["cells", "lines"], index: int) -> PdfLocation | None:
        """The page and line of an index into `pdf_cells` or `pdf_lines`."""
        from tik.diagnostics.location import PdfLocation

        return PdfLocation.from_global(basis, index, self._pdf_counts[basis])

    @cached_property
    def pdf_lines(self) -> list[str]:
        """A PDF's text lines in reading order, normalized, or [] when the file isn't a readable
        PDF. pypdf keeps Hebrew in logical order but runs a table row's numbers together
        ("1,234.565.00"), so parsers split them by their fixed decimals."""
        return [
            t
            for text, _, _ in self._pdf_pages
            for line in text.splitlines()
            if (t := pdf_text(line))
        ]

    @cached_property
    def pdf_cells(self) -> list[list[str]]:
        """A PDF's lines as the pieces of text it stores them in (in the order it stores them,
        pages in order), normalized: a table's cells stay apart where `pdf_lines` runs them
        together, for numbers without a fixed shape (whole shekels)."""
        return [cells for _, rows, _ in self._pdf_pages for cells in rows]

    @cached_property
    def pdf_pieces(self) -> list[list[PdfPiece]]:
        """Each page's pieces of text with their places on it, in the order the PDF stores them:
        for a table whose columns can't be told from that order."""
        return [pieces for _, _, pieces in self._pdf_pages]

    def pdf_piece_location(self, page: int, index: int) -> PdfLocation | None:
        """The place of an index into `pdf_pieces[page]`, as the line of `pdf_cells` it is on."""
        heights = list(dict.fromkeys(p.y for p in self.pdf_pieces[page]))
        at = heights.index(self.pdf_pieces[page][index].y)
        return self.pdf_location("cells", sum(self.pdf_page_counts("cells")[:page]) + at)

    @cached_property
    def csv_members(self) -> list[tuple[str, str]]:
        """(name, text) of CSV content: the file itself, or each CSV inside a zip."""
        if self.suffix == ".csv":
            return [(self.name, _decode(self.data))]
        if self.suffix == ".zip":
            try:
                with zipfile.ZipFile(io.BytesIO(self.data)) as raw:
                    zf = SafeZip(raw)
                    return [
                        (n, _decode(zf.read(n)))
                        for n in zf.names()
                        if n.lower().endswith(".csv") and not n.startswith("__MACOSX/")
                    ]
            except (zipfile.BadZipFile, UnsafeZipError):  # refused as unreadable
                return []
        return []


_BIDI_MARKS = re.compile("[\u200e\u200f\u202a-\u202e]")


def page_text(
    page: pypdf.PageObject, positions: list[tuple[float, float, str]] | None = None
) -> tuple[str, list[list[str]]]:
    """A PDF page's text, and its pieces of text grouped by the line (height) they sit on.
    When `positions` is given, each kept piece is also appended to it as (x, line height, text),
    for tik.diagnostics, which excerpts the pieces around a failing line by the same grouping."""
    rows: dict[float, list[str]] = {}

    def piece(text: str, cm: list[float], tm: list[float], *_: object) -> None:
        if cell := pdf_text(text):
            # The piece's height on the page: its text matrix's origin through the CTM.
            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            rows.setdefault(round(y, 1), []).append(cell)
            if positions is not None:
                positions.append((tm[4] * cm[0] + tm[5] * cm[2] + cm[4], round(y, 1), cell))

    return page.extract_text(visitor_text=piece) or "", list(rows.values())


def pdf_text(line: str) -> str:
    return normalize_text(_BIDI_MARKS.sub("", line))


def _decode(data: bytes) -> str:
    return data.decode("utf-8-sig")


class Parser(Protocol):
    institution: ClassVar[Institution]
    report_kind: ClassVar[ReportKind]
    version: ClassVar[str]

    def detect(self, file: ReportFile) -> float: ...

    def parse(self, file: ReportFile) -> ParseResult: ...

    def finalize(self, result: ParseResult) -> None: ...


# --- cell helpers ------------------------------------------------------------------------------

_NUMBER_JUNK = re.compile(r"[,\s\u200e\u200f\u202a-\u202e₪$€£%]")
# Commas are only ever thousands separators: "1,234.5" yes; "0,25" or "1.234,50" never.
_THOUSANDS = re.compile(r"^[-(]?\d{1,3}(,\d{3})+(\.\d+)?[-)]?$")
_NUMERIC_CHARS = re.compile(r"[^\d,.\-()]")


def text(cell: Cell) -> str | None:
    if cell is None:
        return None
    value = normalize_text(cell if isinstance(cell, str) else format(cell, "f"))
    return value or None


def check_exponent(value: Decimal, shown: object = None) -> None:
    """A number whose exponent is beyond Excel's range (`1E+10000000`) is a crafted file: int()
    or a plain format of it would run for minutes and fill the memory."""
    if value.is_finite() and value and not -MAX_EXPONENT <= value.adjusted() <= MAX_EXPONENT:
        raise ParseError(f"a number beyond Excel's range: {str(shown if shown else value)[:20]!r}")


def number(cell: Cell) -> Decimal | None:
    """A Decimal from a numeric cell or a numeric-looking string.

    Accepts "1,234.50", "-1.2%", "₪ 5", "(1,234.50)" and "1,234.50-" (both negative) and the
    Unicode minus. Blank and "-" are None. Anything else raises: a cost column that can't be read
    must not silently become zero.
    """
    if cell is None or isinstance(cell, Decimal):
        return cell
    raw = cell.strip().replace("\u2212", "-")
    digits = _NUMERIC_CHARS.sub("", raw)
    if "," in digits and not _THOUSANDS.match(digits):
        raise ParseError(f"ambiguous number format {cell!r} (decimal comma?)")
    cleaned = _NUMBER_JUNK.sub("", raw)
    if cleaned in ("", "-"):
        return None
    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned, negative = cleaned[1:-1], True
    elif cleaned.endswith("-"):
        cleaned, negative = cleaned[:-1], True
    try:
        value = Decimal(cleaned)
    except InvalidOperation as e:
        raise ParseError(f"not a number: {cell!r}") from e
    if not value.is_finite():
        raise ParseError(f"not a finite number: {cell!r}")
    check_exponent(value, cell)
    return -value if negative else value


def roughly_equal(
    a: Decimal, b: Decimal, rel: Decimal = Decimal("0.005"), floor: Decimal = Decimal(1)
) -> bool:
    """True when a and b differ by at most 0.5% (or `floor` units for small values). Used to
    check displayed, rounded report values, and in some parsers to decide which form a value
    takes (e.g. agorot vs major units); it never changes a value."""
    return abs(a - b) <= max(abs(b) * rel, floor)


def require_number(cell: Cell, what: str) -> Decimal:
    value = number(cell)
    if value is None:
        raise ParseError(f"expected a number for {what}, got {cell!r}")
    return value


def excel_date(cell: Cell) -> date | None:
    """An Excel serial date (epoch 1899-12-30), e.g. 45658 -> 2025-01-01."""
    serial = number(cell)
    if serial is None:
        return None
    if serial != serial.to_integral_value() or not 1 <= serial < 2958466:
        raise ParseError(f"not an Excel serial date: {cell!r}")
    return EXCEL_EPOCH + timedelta(days=int(serial))


_DMY = re.compile(r"(\d{1,2})[/.](\d{1,2})[/.](\d{4})")


def dmy_date(cell: Cell) -> date | None:
    """A DD/MM/YYYY (or DD.MM.YYYY) date anywhere in a cell."""
    value = text(cell)
    if value is None:
        return None
    match = _DMY.search(value)
    if match is None:
        raise ParseError(f"no DD/MM/YYYY date in {cell!r}")
    day, month, year = (int(g) for g in match.groups())
    try:
        return date(year, month, day)
    except ValueError as e:
        raise ParseError(f"invalid date {value!r}: {e}") from e


def security_number(cell: Cell) -> str | None:
    """A TASE security number as a digit string; None for blanks and placeholders like '-'."""
    if isinstance(cell, Decimal):
        if cell != cell.to_integral_value():
            raise ParseError(f"security number is not an integer: {cell}")
        return str(int(cell))
    value = text(cell)
    if value is None or value == "-":
        return None
    if not value.isdigit():
        raise ParseError(f"unexpected security number {value!r}")
    return value.lstrip("0") or "0"


def raw_row(header: dict[int, str], row: Row) -> dict[str, JSONValue]:
    """The original row keyed by header, JSON-safe (numbers as exact strings)."""
    out: dict[str, JSONValue] = {}
    for index, name in header.items():
        cell = row[index] if index < len(row) else None
        out[name] = None if cell is None else (cell if isinstance(cell, str) else format(cell, "f"))
    return out


@dataclass(frozen=True)
class Table:
    header: dict[int, str]  # column index -> normalized header name
    header_row: int
    rows: list[tuple[int, Row]]  # (index in sheet, row) for non-blank rows after the header

    def column(self, name: str) -> int:
        for index, header in self.header.items():
            if header == name:
                return index
        raise ParseError(f"missing column {name!r}")

    def get(self, row: Row, name: str) -> Cell:
        index = self.column(name)
        return row[index] if index < len(row) else None


def find_table(sheet: Sheet, required: list[str]) -> Table:
    """Locate the header row by its column names (never by position)."""
    wanted = {normalize_text(r) for r in required}
    for i, row in enumerate(sheet.rows):
        names = {j: n for j, c in enumerate(row) if isinstance(c, str) and (n := normalize_text(c))}
        if wanted <= set(names.values()):
            body = [(k, r) for k, r in enumerate(sheet.rows[i + 1 :], start=i + 1) if any(r)]
            return Table(header=names, header_row=i, rows=body)
    raise ParseError(f"header row with {sorted(wanted)} not found in sheet {sheet.name!r}")


def all_text(sheet: Sheet, limit: int | None = None) -> list[str]:
    """Normalized text of every string cell (optionally only the first `limit` rows)."""
    rows = sheet.rows if limit is None else sheet.rows[:limit]
    return [t for row in rows for c in row if isinstance(c, str) and (t := normalize_text(c))]


def find_value(sheet: Sheet, pattern: re.Pattern[str], limit: int = 15) -> re.Match[str] | None:
    for value in all_text(sheet, limit):
        if match := pattern.search(value):
            return match
    return None
