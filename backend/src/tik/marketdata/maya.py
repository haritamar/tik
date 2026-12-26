"""A mutual fund's price history, downloaded by hand from Maya (TASE's disclosure site).

Funder serves about a year of a fund's prices; Maya has about five years, in a CSV the portfolio
downloads in their browser. tik never fetches from Maya (its robots.txt forbids it and its bot
protection blocks plain clients), so this is a file import: parsed here, checked against the
prices already stored, kept in the raw store (the prices can't be fetched again) and stored as
`PriceSource.MAYA_FILE`, ranked right after Funder. See docs/plan/08-market-data.md, "Prices".

The file: one fund, UTF-8 with a BOM, one header row, newest day first. The fund number is
8 digits (zero-padded; `securities.tase_number` has no leading zeros), the date `DD.MM.YYYY`, and
the buy and redemption prices decimals in agorot. The redemption price (`מחיר פדיון`) is used;
the other columns (fees, assets under management) are tolerated and ignored.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.access import portfolio_security_ids
from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import PriceSource, PriceUnit
from tik.db.models import Account, HoldingsSnapshot, Price, PriceFile, Security
from tik.diagnostics import GridLocation, vocabulary
from tik.importers.base import LocatedError, located
from tik.ingest.raw_store import raw_store, sha256_hex
from tik.marketdata.fee_cells import FEE_NUMBER, is_unknown
from tik.marketdata.kinds import reclassify
from tik.marketdata.prices import MAX_STALE_DAYS, in_major
from tik.marketdata.refresh import first_needed_day
from tik.marketdata.tase import tase_number
from tik.notes import Note
from tik.reconcile.early_reports import early_cuts, not_early
from tik.text import normalize_text

CURRENCY = "ILS"  # the file's prices are agorot
TOLERANCE = Decimal("0.001")  # 0.1% against prices already stored
MAYA_URL = "https://maya.tase.co.il/he/funds/mutual-funds/{number}"
RAW_SUFFIX = ".csv"
ISRAEL = ZoneInfo("Asia/Jerusalem")

HEADER = (
    "מס' קרן",
    "תאריך",
    "מחיר קניה",
    "מחיר פדיון",
    "דמי ניהול (%)",
    "שווי נכסים במיל' ₪",
    "דמי נאמנות (%)",
    "שיעור הוספה (%)",
)
_HEADER = tuple(normalize_text(h) for h in HEADER)
VOCABULARY = vocabulary(HEADER)  # what the reader knows of a price file, for masking its excerpt
_NUMBER = re.compile(r"\d{1,8}")
_DATE = re.compile(r"\d{2}\.\d{2}\.\d{4}")
_PRICE = re.compile(r"\d+(\.\d+)?|\d{1,3}(,\d{3})+(\.\d+)?")


class RefusedFile(LocatedError, ValueError):
    """A price file downloaded by hand (from Maya, or TASE's site) that can't be used, or that
    disagrees with what tik has. `reason` and `params` say why in a form the UI translates (the
    text is English, for the CLI)."""

    def __init__(self, text: str, reason: str = "other", **params: int | str) -> None:
        super().__init__(text)
        self.reason = reason
        self.params = params


class MayaError(RefusedFile):
    """The file isn't a usable Maya price file, or it disagrees with what tik has."""


class UnknownFund(MayaError):
    """No security has the file's fund number as its TASE number."""


class AssumedCurrency(MayaError):
    """A security the portfolio holds has the file's fund number, but in a foreign currency that tik
    only assumed (`assumed_foreign`): it may be the fund, once its currency is corrected."""


def maya_url(number: str) -> str:
    return MAYA_URL.format(number=number)


HISTORY_MARGIN = timedelta(days=7)


def history_range(first: date, last: date, today: date) -> tuple[date, date]:
    """The dates to choose in Maya for a gap: a week either side, the end not past today."""
    return first - HISTORY_MARGIN, min(last + HISTORY_MARGIN, today)


def _maya_instant(day: date) -> str:
    """Local midnight in Israel, as Maya's date picker writes it (UTC, milliseconds, Z)."""
    local = datetime(day.year, day.month, day.day, tzinfo=ISRAEL)
    return local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def maya_history_url(number: str, start: date, end: date) -> str:
    """The fund's historical-data page with the custom range (`period=4`) preselected."""
    return (f"{maya_url(number)}/historical-data?period=4"
            f"&fromDate={_maya_instant(start)}&toDate={_maya_instant(end)}")  # fmt: skip


# (management, trustee, load) in percent points; None where the cell is empty (unknown, not 0)
FeeTriple = tuple[Decimal | None, Decimal | None, Decimal | None]


@dataclass(frozen=True)
class MayaFile:
    fund_number: str  # without leading zeros, as `securities.tase_number`
    prices: dict[date, Decimal]  # redemption price, in agorot
    fees: dict[date, FeeTriple] = field(default_factory=dict)  # per day, as in the file
    # The first line with a fee that isn't a number: the file's fees are then not read at all
    # (`fees` is empty), its prices still are.
    fee_error_line: int | None = None


def _text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise MayaError("not a Maya price file: it isn't UTF-8 text", "encoding") from None


def _fee(raw: str, line: int) -> Decimal | None:
    """A fee cell in percent points; empty or a placeholder ("-", "n/a") is unknown (None),
    anything else must be a number."""
    raw = raw.strip()
    if is_unknown(raw):
        return None
    if not FEE_NUMBER.fullmatch(raw):
        raise MayaError(f"line {line}: bad fee", "fee", line=line)
    return Decimal(raw)


def looks_like_maya(data: bytes) -> bool:
    """Whether the file starts with Maya's header (a cheap check: `parse` is the real one)."""
    lines = data[:2000].decode("utf-8-sig", errors="ignore").splitlines()[:1]
    try:
        head = next(csv.reader(lines), [])
    except csv.Error:
        return False
    return tuple(normalize_text(h) for h in head) == _HEADER


def parse(data: bytes) -> MayaFile:
    """Read and validate the file; anything unexpected raises MayaError."""
    try:
        rows = list(csv.reader(io.StringIO(_text(data), newline="")))
    except csv.Error as e:  # a field too large, a NUL byte
        raise MayaError(f"not a Maya price file: {e}", "unreadable") from None
    if not rows or tuple(normalize_text(h) for h in rows[0]) != _HEADER:
        raise MayaError("not a Maya price file: unknown header", "header")
    column = {name: i for i, name in enumerate(_HEADER)}
    number_at, date_at, price_at = column["מס' קרן"], column["תאריך"], column["מחיר פדיון"]
    numbers: set[str] = set()
    prices: dict[date, Decimal] = {}
    fees: dict[date, FeeTriple] = {}
    fee_error_line: int | None = None
    today = datetime.now(ISRAEL).date()
    for line, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue  # a blank line (the file's last)
        with located(GridLocation(line - 1)):  # the header is row 0
            if len(row) != len(_HEADER):
                raise MayaError(
                    f"line {line}: {len(row)} columns, expected {len(_HEADER)}",
                    "columns",
                    line=line,
                    count=len(row),
                    expected=len(_HEADER),
                )
            raw_number = row[number_at].strip()
            if not _NUMBER.fullmatch(raw_number) or not raw_number.strip("0"):
                raise MayaError(f"line {line}: bad fund number", "fund_number", line=line)
            numbers.add(raw_number.lstrip("0"))
            raw_date = row[date_at].strip()
            try:
                day = (
                    datetime.strptime(raw_date, "%d.%m.%Y").date()
                    if _DATE.fullmatch(raw_date)
                    else None
                )
            except ValueError:
                day = None
            if day is None:
                raise MayaError(f"line {line}: bad date", "date", line=line)
            if day > today:
                raise MayaError(
                    f"line {line}: {day:%d/%m/%Y} is in the future",
                    "future",
                    line=line,
                    day=day.isoformat(),
                )
            raw_price = row[price_at].strip()
            if not _PRICE.fullmatch(raw_price):
                raise MayaError(f"line {line}: bad price", "price", line=line)
            try:
                price = Decimal(raw_price.replace(",", ""))
            except InvalidOperation:  # pragma: no cover - the pattern only lets numbers through
                raise MayaError(f"line {line}: bad price", "price", line=line) from None
            if price <= 0:
                raise MayaError(f"line {line}: the price isn't positive", "not_positive", line=line)
            if price.normalize().as_tuple().exponent < -12 or price.adjusted() >= 18:  # type: ignore[operator]
                raise MayaError(
                    f"line {line}: the price doesn't fit a money value", "too_large", line=line
                )
            if day in prices:
                raise MayaError(
                    f"line {line}: a second price for {day:%d/%m/%Y}",
                    "duplicate",
                    line=line,
                    day=day.isoformat(),
                )
            prices[day] = price
            if fee_error_line is None:
                try:
                    fees[day] = (
                        _fee(row[column[normalize_text("דמי ניהול (%)")]], line),
                        _fee(row[column[normalize_text("דמי נאמנות (%)")]], line),
                        _fee(row[column[normalize_text("שיעור הוספה (%)")]], line),
                    )
                except MayaError:  # only the fees are unusable: the prices are still good
                    fee_error_line = line
    if not prices:
        raise MayaError("the file has no prices", "no_prices")
    if len(numbers) != 1:
        raise MayaError("the file has more than one fund number", "several_funds")
    return MayaFile(numbers.pop(), prices, {} if fee_error_line else fees, fee_error_line)


@dataclass(frozen=True)
class Mismatch:
    day: date
    file_price: Decimal  # agorot
    stored_price: Decimal  # in the stored unit
    stored_unit: PriceUnit
    source: str  # a PriceSource value, or "holdings_report"


@dataclass
class PricePreview:
    """What a file would do. `rows`, `first` and `last` describe the file; the other counts and
    the mismatches cover only the days the portfolio needs (`needed_from`)."""

    security_id: int
    name: str
    tase_number: str
    first: date
    last: date
    rows: int
    new_days: int  # not stored from a Maya file yet
    already_stored: int  # stored from a Maya file already, the same
    agreeing_days: int  # new days that also have a stored price from another source, agreeing
    mismatches: list[Mismatch]
    sha256: str
    warnings: list[Note] = field(default_factory=list)
    source: PriceSource = PriceSource.MAYA_FILE  # what its days are stored as
    title: str | None = None  # what the file calls the security, when it doesn't say its number

    @property
    def errors(self) -> list[str]:
        return [disagreement(self.mismatches)] if self.mismatches else []


def disagreement(mismatches: list[Mismatch]) -> str:
    m = mismatches[0]
    return (
        f"{len(mismatches)} day(s) disagree with prices already stored; the first is "
        f"{m.day:%d/%m/%Y}: the file has {m.file_price} agorot, {m.source} has "
        f"{m.stored_price} ({m.stored_unit.value})"
    )


def refused[E: RefusedFile](kind: type[E], mismatches: list[Mismatch]) -> E:
    """The error for a file that disagrees with stored prices: how many days, and the first."""
    m = mismatches[0]
    return kind(
        disagreement(mismatches),
        "mismatch",
        count=len(mismatches),
        day=m.day.isoformat(),
        file=str(m.file_price),
        stored=str(m.stored_price),
        source=m.source,
    )


def is_fund(security: Security, number: str) -> bool:
    """Whether the security is the fund of a file's number (no leading zeros): its own number is
    that one and TASE's. A foreign security's is its broker's, and may equal another fund's."""
    return (tase_number(security) or "").lstrip("0") == number


def assumed_foreign(security: Security, number: str) -> bool:
    """Whether the security has the number of a file's fund and isn't taken for the fund only
    because of a foreign currency that neither a report stated nor a person picked: tik assumed it
    (from a dividend paid in dollars, say), so it may be wrong."""
    return (
        security.currency_source is None
        and tase_number(security) is None
        and (security.tase_number or "").lstrip("0") == number
    )


def find_security(session: Session, number: str, portfolio_id: int) -> Security:
    """The one security with the file's fund number (`is_fund`) that the portfolio holds or has
    held. Securities are shared between portfolios and each sees only their own: a fund nobody of
    theirs holds is answered as unknown, whether it exists or not. One of theirs whose foreign
    currency tik only assumed is named instead (`AssumedCurrency`): its currency is what to
    correct."""
    mine = portfolio_security_ids(session, portfolio_id)
    numbered = [
        s
        for s in session.scalars(
            select(Security).where(Security.tase_number.is_not(None)).order_by(Security.id)
        )
        if s.id in mine
    ]
    found = [s for s in numbered if is_fund(s, number)]
    if not found:
        for s in numbered:
            if assumed_foreign(s, number):
                raise AssumedCurrency(
                    f"{s.name} has number {number}, but tik assumed it is traded in {s.currency}: "
                    "if it is this fund, change its currency to ILS in its details in the app, "
                    "then import the file again",
                    "assumed_currency",
                    security_id=s.id,
                    name=s.name,
                    currency=s.currency or "",
                )
        raise UnknownFund(
            f"no security with number {number}: import a report that holds it first",
            "unknown_fund",
        )
    if len(found) > 1:  # pragma: no cover - tase_number is unique
        raise MayaError(f"more than one security has number {number}")
    return found[0]


def stored_prices(
    session: Session, security: Security, portfolio_id: int
) -> dict[date, list[tuple[str, Decimal, PriceUnit]]]:
    """Prices already stored, per day, that a file's price must agree with: fetched closes, those
    of earlier files and the portfolio's own holdings-report prices (another portfolio's report is
    never shown or compared). Trades and manual prices aren't compared."""
    out: dict[date, list[tuple[str, Decimal, PriceUnit]]] = {}
    compared = (PriceSource.YFINANCE, PriceSource.FUNDER, PriceSource.GSHEET,
                PriceSource.MAYA_FILE, PriceSource.TASE_FILE)  # fmt: skip
    for p in session.scalars(
        select(Price).where(Price.security_id == security.id, Price.source.in_(compared))
    ):
        if p.currency == CURRENCY:
            out.setdefault(p.date, []).append((p.source.value, p.close, p.unit))
    for h in session.scalars(
        select(HoldingsSnapshot).where(
            HoldingsSnapshot.security_id == security.id,
            HoldingsSnapshot.price.is_not(None),
            HoldingsSnapshot.account_id.in_(
                select(Account.id).where(Account.portfolio_id == portfolio_id)
            ),
            not_early(early_cuts(session, portfolio_id)),
        )
    ):
        assert h.price is not None
        unit = h.price_unit or security.price_unit
        out.setdefault(h.as_of, []).append((PriceSource.HOLDINGS_REPORT.value, h.price, unit))
    return out


def needed_from(session: Session, security: Security, portfolio_id: int) -> date:
    """The first day whose price the portfolio's own values can use: its first needed day, less
    the days a close may stand in for a later one (a weekend, a holiday). Stored prices are shared
    and reach back as far as the earliest holder's, so a preview never looks before this day: it
    would show how far back another portfolio's holdings go."""
    first = first_needed_day(session, security, portfolio_id)
    if first is None:  # held only before the transactions: no value is worked out from its prices
        return date.max
    return first - timedelta(days=MAX_STALE_DAYS)


@dataclass
class Comparison:
    new: int = 0
    already: int = 0
    agreeing: int = 0
    mismatches: list[Mismatch] = field(default_factory=list)


STALE_REPORT_DAYS = 7  # a bank statement may print a fund's price from up to a week earlier


def _maya_prices(session: Session, security: Security) -> dict[date, Decimal]:
    """The Maya prices already stored for the fund, in agorot."""
    return {
        p.date: in_major(p.close, p.unit) * 100
        for p in session.scalars(
            select(Price).where(
                Price.security_id == security.id, Price.source == PriceSource.MAYA_FILE
            )
        )
        if p.currency == CURRENCY
    }


def _close(price: Decimal, other: Decimal) -> bool:
    """A price in agorot against one in shekels, within TOLERANCE."""
    return abs(price / 100 - other) <= TOLERANCE * other


def _compare(
    session: Session, security: Security, portfolio_id: int, prices: dict[date, Decimal]
) -> Comparison:
    """The file's prices against the stored ones, day by day. A fetched close must agree on its
    own day. A holdings report's price is only a sanity check (the wrong fund's file, the wrong
    unit): the bank prints the last price it had, sometimes a few days old, so it agrees with
    Maya's price on its own day or on any of the `STALE_REPORT_DAYS` days before it (decided with
    the maintainer, 11/12/2026; docs/plan/08-market-data.md, "Maya price files")."""
    stored = stored_prices(session, security, portfolio_id)
    maya = {**_maya_prices(session, security), **prices}  # the file's and those stored before
    out = Comparison()
    for day, price in sorted(prices.items()):
        known = stored.get(day, [])
        has_maya = any(src == PriceSource.MAYA_FILE.value for src, _, _ in known)
        agrees_elsewhere = False
        for source, close, unit in known:
            if source == PriceSource.MAYA_FILE.value:
                ok = close == price  # a Maya day never changes
            elif source == PriceSource.HOLDINGS_REPORT.value:
                other = in_major(close, unit)
                window = (day - timedelta(days=n) for n in range(STALE_REPORT_DAYS + 1))
                ok = any(d in maya and _close(maya[d], other) for d in window)
                agrees_elsewhere = agrees_elsewhere or ok
            else:
                ok = _close(price, in_major(close, unit))
                agrees_elsewhere = agrees_elsewhere or ok
            if not ok:
                out.mismatches.append(Mismatch(day, price, close, unit, source))
                break
        else:
            if has_maya:
                out.already += 1
            else:
                out.new += 1
                out.agreeing += agrees_elsewhere
    return out


def preview(session: Session, data: bytes, portfolio_id: int) -> PricePreview:
    """Parse the file and check it against the stored prices, on the days the portfolio needs
    (`needed_from`; `commit` checks the rest). Writes nothing. Raises MayaError for a file that
    can't be used at all (the mismatches are in the preview's `errors`)."""
    maya = parse(data)
    security = find_security(session, maya.fund_number, portfolio_id)
    from tik.marketdata.fund_fees import check_fee_history  # (it imports this module)

    start = needed_from(session, security, portfolio_id)
    check_fee_history(session, security, {d: f for d, f in maya.fees.items() if d >= start})
    needed = {d: p for d, p in maya.prices.items() if d >= start}
    compared = _compare(session, security, portfolio_id, needed)
    days = sorted(maya.prices)
    warnings = []
    if maya.fee_error_line is not None:
        warnings.append(
            Note(
                "price_file_fees_skipped",
                f"{security.name}: line {maya.fee_error_line} has a fee that isn't a number, so "
                "the file's fees are skipped; its prices are still used",
                security_id=security.id,
                security_name=security.name,
                line=maya.fee_error_line,
            )
        )
    return PricePreview(
        security_id=security.id,
        name=security.name,
        tase_number=maya.fund_number,
        first=days[0],
        last=days[-1],
        rows=len(days),
        new_days=compared.new,
        already_stored=compared.already,
        agreeing_days=compared.agreeing,
        mismatches=compared.mismatches,
        sha256=sha256_hex(data),
        warnings=warnings,
    )


def record_price_file(
    session: Session, sha256: str, portfolio_id: int | None, security_id: int
) -> bool:
    """Add the row unless it exists (NULL portfolios included: they don't collide in UNIQUE)."""
    portfolio_match = (
        PriceFile.portfolio_id.is_(None)
        if portfolio_id is None
        else PriceFile.portfolio_id == portfolio_id
    )
    if session.scalar(select(PriceFile.id).where(PriceFile.sha256 == sha256, portfolio_match)):
        return False
    session.add(
        PriceFile(
            sha256=sha256,
            portfolio_id=portfolio_id,
            security_id=security_id,
            committed_at=datetime.now(UTC),
        )
    )
    session.flush()
    return True


def commit(
    session: Session, settings: Settings, data: bytes, portfolio_id: int, *, backup: bool = True
) -> PricePreview:
    """Keep the file in the raw store and store its new days, all of them: prices are shared, and
    an older report may need the earlier ones later. Re-checks the whole file first, the days before
    the ones the preview covers too (hosted, only an admin commits); raises MayaError if it can't
    be used or disagrees with what's stored. Doesn't commit the session. `backup=False`: only the
    demo's invented file, whose prices replace nothing of anyone's."""
    from tik.marketdata.fund_fees import check_fee_history, store_fee_history  # (it imports this)

    found = preview(session, data, portfolio_id)
    maya = parse(data)
    security = session.get_one(Security, found.security_id)
    mismatches = _compare(session, security, portfolio_id, maya.prices).mismatches
    if mismatches:
        raise refused(MayaError, mismatches)
    check_fee_history(session, security, maya.fees)
    if backup:
        backup_database(session, settings, "maya")  # before any write, like an import's commit
    raw_store(settings).put(data, RAW_SUFFIX)
    have = set(
        session.scalars(
            select(Price.date).where(
                Price.security_id == found.security_id, Price.source == PriceSource.MAYA_FILE
            )
        )
    )
    for day, price in maya.prices.items():
        if day not in have:
            session.add(
                Price(
                    security_id=found.security_id,
                    date=day,
                    source=PriceSource.MAYA_FILE,
                    close=price,
                    currency=CURRENCY,
                    unit=PriceUnit.AGOROT,
                )
            )
    store_fee_history(session, security, maya.fees)
    record_price_file(session, found.sha256, portfolio_id, found.security_id)
    session.flush()
    reclassify(session, security)  # these prices may have made it a mutual fund
    return found
