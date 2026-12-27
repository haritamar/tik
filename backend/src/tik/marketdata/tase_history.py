"""A bond's price history, downloaded by hand from its page on TASE's market site.

Between two holdings reports a bond's price is estimated where Funder's page of it doesn't reach (or
isn't read: on a server): Yahoo has only its latest day, and Maya has fund pages only.
market.tase.co.il has every day's closing price ("end of day" history), in a CSV the person
downloads in their browser. tik never fetches it, so this is a file import like a fund's from Maya
(`tik.marketdata.maya`): parsed here, checked against the prices already stored, kept in the raw
store and stored as `PriceSource.TASE_FILE`. See docs/plan/08-market-data.md, "Prices".

The file: UTF-8 with a BOM; a title with the security's name, a line with the range of dates, one
header row, then a row a day, newest first. A row can stop after `מספר עסקאות`, without the last
five columns (`SHORT_ROW`). Dates are `DD/MM/YYYY`. Two closes: the adjusted one
(`שער נעילה מתואם`) is lowered for every coupon and partial redemption paid since, which tik's
transactions already record, so using it would count them twice. Only the raw close
(`שער נעילה (באגורות)`, agorot per 1 shekel of face value) is read.

**The file doesn't say the security's number**, only a name of TASE's, which reports write in their
own way. So the bond is told by the name when it is the same, else by the prices the portfolio's own
holdings reports state on those days, else the person says which one it is (`WhichBond`).
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.access import portfolio_security_ids
from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import PriceSource, PriceUnit, SecurityKind
from tik.db.models import Price, PriceFile, Security
from tik.diagnostics import GridLocation, vocabulary
from tik.importers.base import located
from tik.ingest.raw_store import raw_store, sha256_hex
from tik.marketdata.maya import (
    CURRENCY,
    ISRAEL,
    RAW_SUFFIX,
    TOLERANCE,
    Comparison,
    Mismatch,
    PricePreview,
    RefusedFile,
    needed_from,
    record_price_file,
    refused,
    stored_prices,
)
from tik.marketdata.names import display_names
from tik.marketdata.prices import BOND_TOLERANCE, STALE_REPORT_DAYS, in_major
from tik.marketdata.tase import tase_number
from tik.notes import Note
from tik.text import normalize_text, plain_name

PAGE = "https://market.tase.co.il/he/market_data/security/{number}/historical_data/eod"

TITLE = "נתונים היסטוריים - סוף יום"
DATE, ADJUSTED_TYPE, CLOSE = "תאריך", "סוג שער מתואם", "שער נעילה (באגורות)"
CLOSING = "שער נעילה"  # the only value of ADJUSTED_TYPE: the prices are closing prices
HEADER = (
    DATE,
    "שער נעילה מתואם",
    ADJUSTED_TYPE,
    CLOSE,
    "שינוי (%)",
    "שער פתיחה",
    "שער בסיס",
    "שער גבוה",
    "שער נמוך",
    "הון רשום למסחר",
    'שווי שוק (אלפי ש"ח)',
    "מחזור המסחר (₪)",
    "מחזור ביחידות",
    "מספר עסקאות",
    "סוג האקס",
    "מקדם אקס",
    'ממ"מ',
    "אחוז החזקות הציבור למדד",
    "מועד עדכון ממ''מ אחרון",
)

# A row can leave the columns from this one on out, rather than empty; tik reads none of them.
SHORT_ROW = HEADER.index("סוג האקס")


def _label(cell: str) -> str:
    """A header cell for comparing: gershayim are a double quote or two single ones."""
    return normalize_text(cell).replace("''", '"')


_HEADER = tuple(_label(h) for h in HEADER)
VOCABULARY = vocabulary((*HEADER, TITLE, CLOSING, "מתאריך", "עד תאריך"))
_TITLE = re.compile(rf"{re.escape(TITLE)}(?: (?P<name>.+))?")
_RANGE = re.compile(r"מתאריך (\d{2}/\d{2}/\d{4}) עד תאריך (\d{2}/\d{2}/\d{4})")
_DATE = re.compile(r"\d{2}/\d{2}/\d{4}")
_PRICE = re.compile(r"\d+(\.\d+)?|\d{1,3}(,\d{3})+(\.\d+)?")


EXACT = Decimal("0.0001")  # shekels: a report may round the file's four decimals of an agora to two


class TaseFileError(RefusedFile):
    """The file isn't a usable price history from TASE's site, or it disagrees with what tik has."""


class NoBond(TaseFileError):
    """The portfolio holds no bond the file could be for."""


class UnknownChoice(TaseFileError):
    """The security named for the file isn't a bond the portfolio holds."""


@dataclass(frozen=True)
class TaseFile:
    name: str  # as the title writes it; may be empty
    prices: dict[date, Decimal]  # raw closing price, in agorot


@dataclass(frozen=True)
class Candidate:
    security_id: int
    name: str
    tase_number: str


class WhichBond(TaseFileError):
    """Neither the file's name nor its prices say which of the portfolio's bonds it is for: the
    person has to. `candidates` are the ones its prices don't rule out."""

    def __init__(self, file: TaseFile, candidates: list[Candidate]) -> None:
        names = ", ".join(f"{c.name} ({c.tase_number})" for c in candidates)
        super().__init__(
            f"the file is titled {file.name!r} and doesn't say its security's number: which of "
            f"these is it? {names}",
            "which_security",
        )
        self.file = file
        self.candidates = candidates


def history_url(number: str, start: date, end: date) -> str:
    """The security's end-of-day history page, with the range of dates filled in."""
    return (
        f"{PAGE.format(number=number)}?pType=8&oId={number.zfill(8)}"
        f"&dFrom={start.isoformat()}&dTo={end.isoformat()}"
    )


def takes_file(security: Security) -> bool:
    """Whether TASE's site has a price history tik reads for it: a shekel bond with a TASE
    number. One whose currency isn't known may be a foreign one, with a number of its broker's."""
    return (
        security.kind is SecurityKind.BOND
        and security.currency == CURRENCY
        and tase_number(security) is not None
    )


def looks_like_tase_history(data: bytes) -> bool:
    """Whether the file starts with the title of a price history from TASE's site (a cheap check:
    `parse` is the real one)."""
    first = data[:2000].decode("utf-8-sig", errors="ignore").split("\n", 1)[0]
    return normalize_text(first.lstrip('"')).startswith(TITLE)


def _day(raw: str) -> date | None:
    raw = raw.strip()
    try:
        return datetime.strptime(raw, "%d/%m/%Y").date() if _DATE.fullmatch(raw) else None
    except ValueError:
        return None


def _line(cells: list[str]) -> str:
    """A title line as one text: a comma in it (a name can have one) split it into cells."""
    return normalize_text(",".join(cells).rstrip(","))


def parse(data: bytes) -> TaseFile:
    """Read and validate the file; anything unexpected raises TaseFileError."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise TaseFileError("not a TASE price file: it isn't UTF-8 text", "encoding") from None
    try:
        rows = list(csv.reader(io.StringIO(text, newline="")))
    except csv.Error as e:  # a field too large, a NUL byte
        raise TaseFileError(f"not a TASE price file: {e}", "unreadable") from None
    title = _TITLE.fullmatch(_line(rows[0])) if rows else None
    if title is None:
        raise TaseFileError("not a TASE price file: unknown title", "title")
    dates = _RANGE.fullmatch(_line(rows[1])) if len(rows) > 1 else None
    first, last = (_day(dates[1]), _day(dates[2])) if dates else (None, None)
    if first is None or last is None:
        raise TaseFileError("not a TASE price file: unknown line of dates", "range")
    if len(rows) < 3 or tuple(_label(h) for h in rows[2]) != _HEADER:
        raise TaseFileError("not a TASE price file: unknown header", "tase_header")
    date_at, type_at, close_at = (_HEADER.index(_label(h)) for h in (DATE, ADJUSTED_TYPE, CLOSE))
    prices: dict[date, Decimal] = {}
    today = datetime.now(ISRAEL).date()
    for line, row in enumerate(rows[3:], start=4):
        if not any(cell.strip() for cell in row):
            continue  # a blank line (the file's last)
        with located(GridLocation(line - 1)):
            if len(row) not in (len(_HEADER), SHORT_ROW):
                raise TaseFileError(
                    f"line {line}: {len(row)} columns, expected {len(_HEADER)}",
                    "columns",
                    line=line,
                    count=len(row),
                    expected=len(_HEADER),
                )
            day = _day(row[date_at])
            if day is None:
                raise TaseFileError(f"line {line}: bad date", "date", line=line)
            if day > today:
                raise TaseFileError(
                    f"line {line}: {day:%d/%m/%Y} is in the future",
                    "future",
                    line=line,
                    day=day.isoformat(),
                )
            if not first <= day <= last:
                raise TaseFileError(
                    f"line {line}: {day:%d/%m/%Y} is outside the file's own dates",
                    "outside_range",
                    line=line,
                )
            if normalize_text(row[type_at]) != CLOSING:
                raise TaseFileError(
                    f"line {line}: the price isn't a closing price", "price_type", line=line
                )
            raw = row[close_at].strip()
            if not _PRICE.fullmatch(raw):
                raise TaseFileError(f"line {line}: bad price", "price", line=line)
            price = Decimal(raw.replace(",", ""))
            if price <= 0:
                raise TaseFileError(
                    f"line {line}: the price isn't positive", "not_positive", line=line
                )
            if price.normalize().as_tuple().exponent < -12 or price.adjusted() >= 18:  # type: ignore[operator]
                raise TaseFileError(
                    f"line {line}: the price doesn't fit a money value", "too_large", line=line
                )
            if day in prices:
                raise TaseFileError(
                    f"line {line}: a second price for {day:%d/%m/%Y}",
                    "duplicate",
                    line=line,
                    day=day.isoformat(),
                )
            prices[day] = price
    if not prices:
        raise TaseFileError("the file has no prices", "no_prices")
    return TaseFile(title["name"] or "", prices)


@dataclass
class _Check:
    """A file against one security. `by_reports`: the holdings reports whose price agrees with one
    of the file's own days. `stated`: those that state it to the digit (`EXACT`), which is what
    tells one bond from another: many trade within `TOLERANCE` of each other."""

    compared: Comparison
    by_reports: int = 0
    stated: int = 0


def _within(price: Decimal, other: Decimal, tolerance: Decimal) -> bool:
    """A price in agorot against one in shekels."""
    return abs(price / 100 - other) <= tolerance * other


def _check(
    session: Session, security: Security, portfolio_id: int, prices: dict[date, Decimal]
) -> _Check:
    """The file's prices against the stored ones.

    - A day already stored from such a file never changes.
    - A holdings report's price is TASE's closing price, of its own day or of up to
      `STALE_REPORT_DAYS` before it (the last one the bank had): it must equal one of those days'.
      One dated on a day without trading counts for the last trading day before it. One that has
      the price of a day stored from an earlier file is no disagreement, but it says nothing for
      this file: only its own days do.
    - Yahoo's close is a bond's last trade, not TASE's closing price, and for one that hardly
      trades they can be several percent apart: only a price further off than the refresh itself
      accepts (`BOND_TOLERANCE`) disagrees."""
    if not prices:
        return _Check(Comparison())
    stored = stored_prices(session, security, portfolio_id)
    ours = {
        day: in_major(close, unit) * 100
        for day, known in stored.items()
        for source, close, unit in known
        if source == PriceSource.TASE_FILE.value
    }
    days = sorted(prices)
    wrong: dict[date, Mismatch] = {}
    agreeing: set[date] = set()
    by_reports = stated = 0
    for day, known in sorted(stored.items()):
        for source, close, unit in known:
            if source == PriceSource.HOLDINGS_REPORT.value:
                window = [day - timedelta(days=n) for n in range(STALE_REPORT_DAYS + 1)]
                at = next((d for d in window if d in prices), None)
                if at is None or day > days[-1]:
                    continue  # the file has no day it could be the price of
                other = in_major(close, unit)
                own = [prices[d] for d in window if d in prices]
                if any(_within(price, other, TOLERANCE) for price in own):
                    by_reports += 1
                    stated += any(abs(price / 100 - other) <= EXACT for price in own)
                    agreeing.add(at)
                    continue
                ok = any(d in ours and _within(ours[d], other, TOLERANCE) for d in window)
            elif day not in prices:
                continue
            elif source == PriceSource.TASE_FILE.value:
                at, ok = day, in_major(close, unit) * 100 == prices[day]
            else:
                at, ok = day, _within(prices[day], in_major(close, unit), BOND_TOLERANCE)
            if not ok:
                wrong.setdefault(at, Mismatch(at, prices[at], close, unit, source))
            elif source not in (
                PriceSource.TASE_FILE.value,
                PriceSource.HOLDINGS_REPORT.value,
            ) and _within(prices[at], in_major(close, unit), TOLERANCE):
                agreeing.add(at)
    new = {d for d in days if d not in ours and d not in wrong}
    already = sum(d in ours and d not in wrong for d in days)
    compared = Comparison(len(new), already, len(new & agreeing), [wrong[d] for d in sorted(wrong)])
    return _Check(compared, by_reports, stated)


def _candidates(session: Session, portfolio_id: int) -> list[Security]:
    """The bonds the portfolio holds or has held. Securities are shared between portfolios and
    each sees only their own."""
    mine = portfolio_security_ids(session, portfolio_id)
    bonds = select(Security).where(Security.kind == SecurityKind.BOND).order_by(Security.id)
    return [s for s in session.scalars(bonds) if s.id in mine and takes_file(s)]


def _named(security: Security, name: str) -> bool:
    """Whether the file's title names the security as its reports or TASE's lists do."""
    shown = display_names(security)
    return bool(name) and plain_name(name) in {
        plain_name(n) for n in (security.name, shown.he, shown.en)
    }


def _recorded(session: Session, sha256: str, portfolio_id: int) -> int | None:
    """The security this portfolio saved the same file for."""
    return session.scalar(
        select(PriceFile.security_id).where(
            PriceFile.sha256 == sha256, PriceFile.portfolio_id == portfolio_id
        )
    )


def _saved_for_another(session: Session, security_id: int) -> TaseFileError:
    name = session.get_one(Security, security_id).name
    return TaseFileError(
        f"this file was already saved as the prices of {name}",
        "other_security",
        security_id=security_id,
        name=name,
    )


def find_security(
    session: Session, file: TaseFile, sha256: str, portfolio_id: int, chosen: int | None = None
) -> Security:
    """The bond the file is for: `chosen` (the person's answer), else the one the same file was
    saved for before, else the only one the title names, else (when it names none) the only one
    whose holdings reports state its prices. Never a guess: raises `WhichBond` when none of these
    settles it."""
    bonds = _candidates(session, portfolio_id)
    if not bonds:
        raise NoBond(
            "the portfolio holds no bond with a TASE number: import a report that holds it first",
            "no_bond",
        )
    recorded = _recorded(session, sha256, portfolio_id)
    if chosen is not None and chosen not in {s.id for s in bonds}:
        raise UnknownChoice(f"security {chosen} isn't a bond this portfolio holds", "no_bond")
    if recorded is not None:
        # Also one that is no candidate any more (its report was undone, say): it has the prices.
        if recorded not in {s.id for s in bonds} or chosen not in (None, recorded):
            raise _saved_for_another(session, recorded)
        chosen = recorded
    if chosen is not None:
        return next(s for s in bonds if s.id == chosen)
    checks = {
        s.id: _check(session, s, portfolio_id, _shown(session, s, portfolio_id, file))
        for s in bonds
    }
    possible = [s for s in bonds if not checks[s.id].compared.mismatches]
    stated = [s for s in possible if checks[s.id].stated]
    named = [s for s in bonds if _named(s, file.name)]
    # A name TASE or a bank cut short may be another bond's too, so prices that another one's
    # reports state leave it open.
    if len(named) == 1 and (not stated or named[0] in stated):
        return named[0]
    if len(stated) == 1 and not named:
        return stated[0]
    if not possible:
        if len(bonds) == 1:
            return bonds[0]  # its preview says which day disagrees
        raise TaseFileError(
            "the file's prices agree with none of the bonds this portfolio holds", "no_match"
        )
    raise WhichBond(file, [Candidate(s.id, s.name, s.tase_number or "") for s in possible])


def possible_securities(
    session: Session, data: bytes, portfolio_id: int, found: PricePreview
) -> list[Candidate]:
    """The bonds a preview's file could be for, as `WhichBond` lists them: the portfolio's own that
    its prices don't rule out. For the person who says that it isn't the one tik found. Empty when
    there is no other, and for a file this portfolio saved: it is that bond's until it is taken
    back (`price_files.take_back`)."""
    if _recorded(session, found.sha256, portfolio_id) is not None:
        return []
    file = parse(data)
    possible = [
        s
        for s in _candidates(session, portfolio_id)
        if not _check(
            session, s, portfolio_id, _shown(session, s, portfolio_id, file)
        ).compared.mismatches
    ]
    if all(s.id == found.security_id for s in possible):
        return []
    return [Candidate(s.id, s.name, s.tase_number or "") for s in possible]


def _shown(
    session: Session, security: Security, portfolio_id: int, file: TaseFile
) -> dict[date, Decimal]:
    """The file's days that the portfolio needs: a preview compares no others, or it would show how
    far back another portfolio's holdings of the bond go (`maya.needed_from`)."""
    start = needed_from(session, security, portfolio_id)
    return {d: p for d, p in file.prices.items() if d >= start}


def preview(
    session: Session, data: bytes, portfolio_id: int, chosen: int | None = None
) -> PricePreview:
    """Parse the file, find its bond and check it against the stored prices, on the days the
    portfolio needs (`commit` checks the rest). Writes nothing."""
    file, sha256 = parse(data), sha256_hex(data)
    security = find_security(session, file, sha256, portfolio_id, chosen)
    check = _check(session, security, portfolio_id, _shown(session, security, portfolio_id, file))
    warnings = []
    if not check.by_reports and not check.compared.already and not check.compared.mismatches:
        warnings.append(
            Note(
                "price_file_unchecked",
                f"{security.name}: tik has no price from a holdings report to check the file "
                f"against, so it may be another security's; its title says {file.name!r}",
                security_id=security.id,
                security_name=security.name,
                title=file.name,
            )
        )
    days = sorted(file.prices)
    return PricePreview(
        security_id=security.id,
        name=security.name,
        tase_number=security.tase_number or "",
        first=days[0],
        last=days[-1],
        rows=len(days),
        new_days=check.compared.new,
        already_stored=check.compared.already,
        agreeing_days=check.compared.agreeing,
        mismatches=check.compared.mismatches,
        sha256=sha256,
        warnings=warnings,
        source=PriceSource.TASE_FILE,
        title=file.name,
    )


def commit(
    session: Session,
    settings: Settings,
    data: bytes,
    portfolio_id: int,
    chosen: int | None = None,
    *,
    backup: bool = True,
) -> PricePreview:
    """Keep the file in the raw store and store its new days, all of them, after checking the whole
    file again (as `maya.commit` does). Doesn't commit the session; after an error, roll it back."""
    found = preview(session, data, portfolio_id, chosen)
    file = parse(data)
    security = session.get_one(Security, found.security_id)
    mismatches = _check(session, security, portfolio_id, file.prices).compared.mismatches
    if mismatches:
        raise refused(TaseFileError, mismatches)
    from tik.ingest.claims import lock_securities  # (it imports this package)

    if backup:
        backup_database(session, settings, "maya")
    raw_store(settings).put(data, RAW_SUFFIX)
    # One at a time per bond: a file taken back meanwhile (`price_files.take_back`) doesn't see this
    # one's record, and would delete days that this one takes for stored.
    lock_securities(session, security.id)
    session.expire_all()
    if session.get(Security, found.security_id) is None:  # merged into another bond just now
        raise UnknownChoice(f"security {found.security_id} is gone", "no_bond")
    # And so the prices are checked again: another file of the bond may have been saved while this
    # one waited, and the days they share would be skipped, not compared.
    mismatches = _check(session, security, portfolio_id, file.prices).compared.mismatches
    if mismatches:
        raise refused(TaseFileError, mismatches)
    # The record comes first, then a look at what else is recorded for the file: another request may
    # have saved it since the checks above, and a day that no record reproduces stops a rebuild.
    # (Two requests that record at the same moment: the second fails on the unique row.)
    record_price_file(session, found.sha256, portfolio_id, security.id)
    recorded = _recorded(session, found.sha256, portfolio_id)
    if recorded is not None and recorded != security.id:
        raise _saved_for_another(session, recorded)
    # One file is one bond's, so another portfolio's different answer means that one of the two is
    # wrong. Whose, and which bond, stays private.
    if session.scalar(
        select(PriceFile.id).where(
            PriceFile.sha256 == found.sha256, PriceFile.security_id != security.id
        )
    ):
        raise TaseFileError(
            "this file was already saved as the prices of another security", "saved_elsewhere"
        )
    store_days(session, security, file)
    session.flush()
    return found


def store_days(session: Session, security: Security, file: TaseFile) -> None:
    """Add the file's days that aren't stored from such a file yet. Doesn't flush."""
    have = set(
        session.scalars(
            select(Price.date).where(
                Price.security_id == security.id, Price.source == PriceSource.TASE_FILE
            )
        )
    )
    for day, close in file.prices.items():
        if day not in have:
            session.add(
                Price(
                    security_id=security.id,
                    date=day,
                    source=PriceSource.TASE_FILE,
                    close=close,
                    currency=CURRENCY,
                    unit=PriceUnit.AGOROT,
                )
            )
