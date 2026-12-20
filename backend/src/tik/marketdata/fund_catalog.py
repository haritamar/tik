"""Fund metadata by TASE security number, from TASE's public downloads.

See docs/plan/09-fund-metadata.md, "Fund metadata".

Three downloads, each from the English pages and from the Hebrew ones (six files), told apart by
their exact headers (a changed header fails loudly):
- Mutual funds: maya.tase.co.il/en/funds/mutual-funds, "Download" (one header row; no "As of" line,
  so the file's date is its latest "Rates As Of").
- ETFs & Hi-Tech Funds: market.tase.co.il, CSV (a title, an "As of" line, the header).
- Foreign ETFs: market.tase.co.il, CSV (same layout; no fees and no exposure profile).

The catalog keeps, per security number (no leading zeros): kind, classification, TASE's exposure
bands (the raw characters; what they mean is for the consumer, and a "Reverse exposure fund" or
"Leveraged" feature changes it), features, underlying asset, fees (percent points, exact
decimals), distribution commission, manager, ISIN and the names tik shows (`names.py`): the Hebrew
one from the Hebrew list, and an ETF's English `Full Name` (the other English lists have only short
Latin abbreviations). Not prices, yields or trading data. A blank fee is unknown (absent), never 0.
The Hebrew lists give the names only; each must be of the same day and the same securities as its
English one, so a rebuild can't drop the names.

A fund that no list has any more (merged, closed) keeps its earlier entry, since a portfolio may
hold it or have held it, with `last_listed`: the date of the last list that had it. One that comes
back takes its new entry.

Rebuild after downloading fresh files (the same day, all six):
    uv run python -m tik.marketdata.fund_catalog FILE.csv [FILE.csv ...]
"""

from __future__ import annotations

import csv
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from tik.diagnostics import GridLocation, vocabulary
from tik.importers.base import LocatedError, located
from tik.marketdata.fee_cells import FEE_NUMBER, is_unknown
from tik.text import hebrew_list_name, plain_name

CATALOG_FILE = "fund_catalog.json"

MUTUAL_FUND, ETF, FOREIGN_ETF = "mutual_fund", "etf", "foreign_etf"

# Exact, as TASE writes them (including its typo, and trailing spaces).
MUTUAL_HEADER = [
    "Fund Name", "Fund Number", "Exposure Profile Share", "Exposure Profile FX",
    "Classification Major", "Classification Main", "Classification Secondary", "Features",
    "Manager Name", "Trustee Name", "Tax Status", "Management Fee", "Trustee Fee", "Asset Value",
    "Rates As Of", "Purchase Price", "Redemption Price", "Day Yield %", "Month Yield",
    "Yaer Yield", "12 Month Yield", "Standard Deviation", "Underlying Assets",
    "Distribution Commission",
]  # fmt: skip
ETF_HEADER = [
    "Full Name", "Security No", "Underlying Asset", "Exposure profile", "Classification",
    "Last Price (0.01 ILS)", "Change (%)", "Turnover (K ILS)", "Last Trade", "Unit Price",
    "Purchase Price", "Redemption Price", "Last update of fund's prices and yields",
    "Fund Features", "Tax Status", "Code", "Change (ILS)", "Block transactions Turnover",
    "Time of Last Block Transaction", "Payment Policy", "Sales Load", "Distribution Commission",
    "Transactions", "Volume", "Market Cap (K ILS)", "Minimum amount for continuous trading phase",
    "Minimum amount for Block Orders", "Ex Type", "Capital Listed for Trading", "ISIN ", "Symbol ",
    "Management Fee (%)", "Fund Trustee",
]  # fmt: skip
FOREIGN_ETF_HEADER = [
    "Name", "Security Status", "Security No", "Last Price (0.01 ILS)", "Change (%)",
    "Turnover (K ILS)", "Last Trade", "Classification", "Underlying Asset", "Base Price",
    "Opening Price", "High", "Low", "Change (ILS)", "Block transactions Turnover",
    "Time of Last Block Transaction", "Transactions", "Volume",
    "TASECH holdings value on Euroclear bank account (K ILS)",
    "Minimum amount for continuous trading phase", "Minimum amount for Block Orders", "Ex Type",
    "TASECH balance on Euroclear bank account", "Fund Mng.", "ISIN ", " Market Sector",
    "Corporate No.",
]  # fmt: skip

# The same lists from the Hebrew pages, read for the names only.
MUTUAL_HEADER_HE = [
    "שם הקרן", "מס' קרן", "פרופיל חשיפה מניות", 'פרופיל חשיפה מט"ח', "סיווג הקרן כותרת על",
    "סיווג הקרן כותרת ראשית", "סיווג הקרן כותרת משנית", "מאפייני הקרן", "מנהל קרן", "נאמן",
    "מעמד מס", "דמי ניהול", "דמי נאמנות", "שווי נכסי הקרן", "תאריך נכונות", "מחיר קניה",
    "מחיר פדיון", "שינוי יומי %", "תשואות מתחילת החודש", "תשואות מתחילת השנה",
    "תשואות 12 חודשים", "סטיית תקן", "נכס ייחוס", "סיווג עמלת הפצה",
]  # fmt: skip
ETF_HEADER_HE = [
    "שם מלא", "מס' ני''ע", "נכס ייחוס", "פרופיל חשיפה", "סיווג הקרן", "שער אחרון (באגורות)",
    "שינוי (%)", "מחזור (באלפי ש''ח) ", "זמן עסקה אחרונה", "שווי יחידה", "מחיר קניה",
    "מחיר פדיון", "תאריך עדכון אחרון של שערי קרן", "מאפייני קרן", "מסלול מס",
    "קוד הגבלת פעילות", "שינוי באגורות", "מחזור עסקאות בלוק", "זמן עסקת בלוק אחרונה",
    "מדיניות תשלומים", "שיעור הוספה (%)", "סיווג עמלת הפצה", "מספר עסקאות", "מחזור ביחידות ",
    " שווי שוק (אלפי ש''ח)", "כמות מזערית לשלב הרציף", "כמות מזערית עבור פקודות בלוק",
    "סוג האקס", "הון רשום למסחר", "ISIN", "סימול ", "דמי ניהול (%)", "נאמן קרן",
]  # fmt: skip
FOREIGN_ETF_HEADER_HE = [
    "שם", "סטטוס מצב ני''ע ליום מסחר", "מס' ני''ע", "שער אחרון (באגורות)", "שינוי (%)",
    "מחזור (באלפי ש''ח) ", "זמן עסקה אחרונה", "סיווג הקרן", "נכס ייחוס", "שער בסיס",
    "שער פתיחה", "גבוה", "נמוך", "שינוי באגורות", "מחזור עסקאות בלוק", "זמן עסקת בלוק אחרונה",
    "מספר עסקאות", "מחזור ביחידות ",
    'שווי החזקות בחשבון מסלקת הבורסה ביורוקליר (אלפי ש"ח) ', "כמות מזערית לשלב הרציף",
    "כמות מזערית עבור פקודות בלוק", "סוג האקס", "יתרה בחשבון המסלקה ביורוקליר", "מנהל קרן",
    "ISIN", " ענף", "מספר תאגיד",
]  # fmt: skip

# The labels of the downloads, for masking an excerpt of one.
VOCABULARY = vocabulary([
    "As of", "exempt", *MUTUAL_HEADER, *ETF_HEADER, *FOREIGN_ETF_HEADER,
    "נכון ל-", *MUTUAL_HEADER_HE, *ETF_HEADER_HE, *FOREIGN_ETF_HEADER_HE,
])  # fmt: skip

SHARE_BANDS = frozenset("0123456")
FX_BANDS = frozenset("0ABCDEF")
EXEMPT = "exempt"

Entry = dict[str, Any]


class FundCatalogError(LocatedError, RuntimeError):
    pass


@dataclass(frozen=True)
class FundEntry:
    number: str
    kind: str  # mutual_fund | etf | foreign_etf
    class_major: str | None = None  # mutual funds
    class_main: str | None = None
    class_secondary: str | None = None
    classification: str | None = None  # ETFs: TASE's one string, not split (names contain " - ")
    share_band: str | None = None  # "0".."6", TASE's character
    fx_band: str | None = None  # "0", "A".."F", TASE's character
    features: tuple[str, ...] = ()
    underlying_asset: str | None = None
    management_fee: Decimal | None = None  # percent points
    trustee_fee: Decimal | None = None
    distribution_commission: Decimal | None = None
    distribution_exempt: bool = False  # TASE says "Exempt"; distinct from 0 and from unknown
    sales_load: Decimal | None = None
    manager: str | None = None
    isin: str | None = None
    rates_as_of: date | None = None  # mutual funds: the date of the fund's own rates
    name_he: str | None = None  # full for an ETF; cut at 25 characters for the other two kinds
    name_en: str | None = None  # ETFs only
    last_listed: date | None = None  # set when no list has it any more: the last one's date


def _load() -> dict[str, Any]:
    text = resources.files("tik.marketdata").joinpath(CATALOG_FILE).read_text("utf-8")
    body: dict[str, Any] = json.loads(text)
    return body


@cache
def _body() -> dict[str, Any]:
    return _load()


def _dec(entry: Entry, key: str) -> Decimal | None:
    value = entry.get(key)
    return Decimal(value) if value is not None else None


def _entry(number: str, raw: Entry) -> FundEntry:
    commission = raw.get("distribution_commission")
    rates = raw.get("rates_as_of")
    last_listed = raw.get("last_listed")
    return FundEntry(
        number=number,
        kind=raw["kind"],
        class_major=raw.get("class_major"),
        class_main=raw.get("class_main"),
        class_secondary=raw.get("class_secondary"),
        classification=raw.get("classification"),
        share_band=raw.get("share_band"),
        fx_band=raw.get("fx_band"),
        features=tuple(raw.get("features", ())),
        underlying_asset=raw.get("underlying_asset"),
        management_fee=_dec(raw, "management_fee"),
        trustee_fee=_dec(raw, "trustee_fee"),
        distribution_commission=(None if commission in (None, EXEMPT) else Decimal(commission)),
        distribution_exempt=commission == EXEMPT,
        sales_load=_dec(raw, "sales_load"),
        manager=raw.get("manager"),
        isin=raw.get("isin"),
        rates_as_of=date.fromisoformat(rates) if rates else None,
        name_he=raw.get("name_he"),
        name_en=raw.get("name_en"),
        last_listed=date.fromisoformat(last_listed) if last_listed else None,
    )


def lookup(number: str) -> FundEntry | None:
    """The fund's entry by security number (leading zeros ignored), or None."""
    key = number.strip().lstrip("0")
    raw = _body()["funds"].get(key)
    return _entry(key, raw) if raw is not None else None


@cache
def managers() -> tuple[str, ...]:
    """The fund managers the lists name, each once whatever its case or spacing, by name."""
    found: dict[str, str] = {}
    for raw in _body()["funds"].values():
        name = " ".join((raw.get("manager") or "").split())
        if name:
            found.setdefault(name.casefold(), name)
    return tuple(sorted(found.values(), key=str.casefold))


@cache
def _foreign_by_isin() -> dict[str, str | None]:
    """ISIN -> the number of the one Foreign ETFs entry with it (None: more than one has it).
    An entry that left the list counts only for an ISIN the list no longer has."""
    listed: dict[str, str | None] = {}
    left: dict[str, str | None] = {}
    for number, raw in _body()["funds"].items():
        isin = (raw.get("isin") or "").strip().upper()
        if raw["kind"] == FOREIGN_ETF and isin:
            out = left if raw.get("last_listed") else listed
            out[isin] = None if isin in out else number
    return left | listed


def foreign_etf_by_isin(isin: str | None) -> FundEntry | None:
    """The Foreign ETFs entry with this ISIN when exactly one has it, else None. For a fund
    bought abroad, which no list has by number: only its classification facts may be borrowed (the
    caller never treats the security as a TASE one). ISIN only, never a name."""
    number = _foreign_by_isin().get((isin or "").strip().upper())
    return lookup(number) if number else None


def as_of() -> dict[str, date]:
    """Each source's date, by kind."""
    return {k: date.fromisoformat(v) for k, v in _body()["as_of"].items()}


def entry_date(entry: FundEntry) -> date | None:
    """The date of the list the entry's facts come from: its kind's, or the last that had it."""
    return entry.last_listed or as_of().get(entry.kind)


# --- reading the downloads ---


def _fail(path: Path, line: int, message: str) -> FundCatalogError:
    return FundCatalogError(f"{path.name}, line {line}: {message}")


def _fee(path: Path, line: int, column: str, cell: str) -> Decimal | None:
    cell = cell.strip()
    if is_unknown(cell):
        return None
    if not FEE_NUMBER.fullmatch(cell):
        raise _fail(path, line, f"{column!r} is not a number")
    return Decimal(cell)


def _commission(path: Path, line: int, cell: str) -> str | None:
    cell = cell.strip()
    if is_unknown(cell):
        return None
    if cell.lower() == EXEMPT:
        return EXEMPT
    value = _fee(path, line, "Distribution Commission", cell.removesuffix("%"))
    return None if value is None else _text(value)


def _text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _number(path: Path, line: int, cell: str) -> str:
    cell = cell.strip()
    if not cell.isascii() or not cell.isdigit() or not cell.lstrip("0"):
        raise _fail(path, line, "bad security number")
    return cell.lstrip("0")


def _bands(path: Path, line: int, share: str, fx: str) -> tuple[str, str]:
    share, fx = share.strip(), fx.strip()
    if share not in SHARE_BANDS or fx not in FX_BANDS:
        raise _fail(path, line, "bad exposure band")
    return share, fx


def _date(path: Path, line: int, cell: str, form: str = "%d/%m/%Y") -> date:
    try:
        return datetime.strptime(cell.strip(), form).date()
    except ValueError:
        raise _fail(path, line, f"bad date {cell!r}") from None


def _features(cell: str) -> list[str]:
    """TASE separates features by "," and names contain ", " themselves; repeats are dropped."""
    out: list[str] = []
    for part in re.split(r",(?! )", cell):
        part = part.strip()
        if part and part not in out:
            out.append(part)
    return out


def _clean(entry: Entry) -> Entry:
    return {k: v for k, v in entry.items() if v is not None and v != [] and v != ""}


def _rows(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


def _read_mutual(path: Path, rows: list[list[str]]) -> tuple[date, dict[str, Entry]]:
    out: dict[str, Entry] = {}
    latest: date | None = None
    for i, row in enumerate(rows[1:], start=2):
        if not any(c.strip() for c in row):
            continue
        with located(GridLocation(i - 1)):
            if len(row) != len(MUTUAL_HEADER):
                raise _fail(path, i, f"{len(row)} columns, expected {len(MUTUAL_HEADER)}")
            c = dict(zip(MUTUAL_HEADER, row, strict=True))
            number = _number(path, i, c["Fund Number"])
            share, fx = _bands(path, i, c["Exposure Profile Share"], c["Exposure Profile FX"])
            rates: date | None = None
            if c["Rates As Of"].strip():
                rates = _date(path, i, c["Rates As Of"])
                latest = rates if latest is None or rates > latest else latest
            entry = _clean({
                "kind": MUTUAL_FUND,
                "class_major": c["Classification Major"].strip(),
                "class_main": c["Classification Main"].strip(),
                "class_secondary": c["Classification Secondary"].strip(),
                "share_band": share,
                "fx_band": fx,
                "features": _features(c["Features"]),
                "underlying_asset": c["Underlying Assets"].strip(),
                "management_fee": _text(_fee(path, i, "Management Fee", c["Management Fee"])),
                "trustee_fee": _text(_fee(path, i, "Trustee Fee", c["Trustee Fee"])),
                "distribution_commission": _commission(path, i, c["Distribution Commission"]),
                "manager": c["Manager Name"].strip(),
                "rates_as_of": rates.isoformat() if rates else None,
            })  # fmt: skip
            _add(out, path, i, number, entry)
    if latest is None:
        raise FundCatalogError(f"{path.name}: no fund has a rates date")
    return latest, out


def _english(cell: str) -> str:
    """An ETF's English name; "" for one with Hebrew in it, garbled in the list itself."""
    name = plain_name(cell)
    return "" if re.search("[\u0590-\u05ff]", name) else name


def _listing_day(path: Path, rows: list[list[str]], label: str) -> date:
    first = rows[1][0] if len(rows) > 1 and rows[1] else ""
    match = re.fullmatch(label + r" (\d{2}/\d{2}/\d{4})(?: \d{2}:\d{2})?", first.strip())
    with located(GridLocation(1) if len(rows) > 1 else None):  # no second row: no location
        if match is None:
            raise FundCatalogError(f"{path.name}: line 2 is not an {label!r} date")
        return _date(path, 2, match.group(1))


def _read_listing(
    path: Path, rows: list[list[str]], header: list[str], kind: str
) -> tuple[date, dict[str, Entry]]:
    day = _listing_day(path, rows, "As of")
    out: dict[str, Entry] = {}
    for i, row in enumerate(rows[3:], start=4):
        if not any(c.strip() for c in row):
            continue
        with located(GridLocation(i - 1)):
            if len(row) != len(header):
                raise _fail(path, i, f"{len(row)} columns, expected {len(header)}")
            c = dict(zip(header, row, strict=True))
            number = _number(path, i, c["Security No"])
            if kind == ETF:
                profile = c["Exposure profile"].strip()
                share, fx = _bands(path, i, profile[:1], profile[1:])
                entry = _clean({
                    "kind": ETF,
                    "name_en": _english(c["Full Name"]),
                    "classification": c["Classification"].strip(),
                    "share_band": share,
                    "fx_band": fx,
                    "features": _features(c["Fund Features"]),
                    "underlying_asset": c["Underlying Asset"].strip(),
                    "management_fee": _text(
                        _fee(path, i, "Management Fee (%)", c["Management Fee (%)"])
                    ),
                    "distribution_commission": _commission(path, i, c["Distribution Commission"]),
                    "sales_load": _text(_fee(path, i, "Sales Load", c["Sales Load"])),
                    "isin": c["ISIN "].strip(),
                })  # fmt: skip
            else:
                entry = _clean({
                    "kind": FOREIGN_ETF,
                    "classification": c["Classification"].strip(),
                    "underlying_asset": c["Underlying Asset"].strip(),
                    "manager": c["Fund Mng."].strip(),
                    "isin": c["ISIN "].strip(),
                })  # fmt: skip
            _add(out, path, i, number, entry)
    return day, out


def _add(out: dict[str, Entry], path: Path, line: int, number: str, entry: Entry) -> None:
    if number in out and out[number] != entry:
        raise _fail(path, line, f"security {number} appears twice with different data")
    out[number] = entry


def read_file(path: Path) -> tuple[str, date, dict[str, Entry]]:
    """(kind, the file's date, entries by number) of one download, told apart by its header."""
    rows = _rows(path)
    if rows and rows[0] == MUTUAL_HEADER:
        return (MUTUAL_FUND, *_read_mutual(path, rows))
    for header, kind in ((ETF_HEADER, ETF), (FOREIGN_ETF_HEADER, FOREIGN_ETF)):
        if len(rows) > 2 and rows[2] == header:
            return (kind, *_read_listing(path, rows, header, kind))
    raise FundCatalogError(f"{path.name}: not a known TASE fund download (unknown header)")


# Each Hebrew list: its header, the header's row, and its name and number columns.
_HEBREW = {
    MUTUAL_FUND: (MUTUAL_HEADER_HE, 0, "שם הקרן", "מס' קרן"),
    ETF: (ETF_HEADER_HE, 2, "שם מלא", "מס' ני''ע"),
    FOREIGN_ETF: (FOREIGN_ETF_HEADER_HE, 2, "שם", "מס' ני''ע"),
}


def read_hebrew_names(path: Path) -> tuple[str, date, dict[str, str]] | None:
    """(kind, the file's date, Hebrew names by number) of a Hebrew download; None for any other
    file. A blank name stays here as "" (the catalog leaves it out)."""
    rows = _rows(path)
    known = (k for k, (header, at, *_) in _HEBREW.items() if len(rows) > at and rows[at] == header)
    if (kind := next(known, None)) is None:
        return None
    header, at, name_col, number_col = _HEBREW[kind]
    day = None if kind == MUTUAL_FUND else _listing_day(path, rows, "נכון ל-")
    names: dict[str, str] = {}
    for i, row in enumerate(rows[at + 1 :], start=at + 2):
        if not any(c.strip() for c in row):
            continue
        with located(GridLocation(i - 1)):
            if len(row) != len(header):
                raise _fail(path, i, f"{len(row)} columns, expected {len(header)}")
            c = dict(zip(header, row, strict=True))
            number, name = _number(path, i, c[number_col]), hebrew_list_name(c[name_col])
            if names.setdefault(number, name) != name:
                raise _fail(path, i, f"security {number} appears twice with different names")
            if kind == MUTUAL_FUND and c["תאריך נכונות"].strip():
                rates = _date(path, i, c["תאריך נכונות"], "%d.%m.%Y")
                day = rates if day is None or rates > day else day
    if day is None:
        raise FundCatalogError(f"{path.name}: no fund has a rates date")
    return kind, day, names


def _add_names(entries: dict[str, Entry], names: dict[str, str], kind: str) -> None:
    if entries.keys() != names.keys():
        only = sorted(entries.keys() ^ names.keys(), key=int)
        raise FundCatalogError(
            f"the English and Hebrew {kind} files list different securities "
            f"({len(only)} in one only, such as {only[0]}): download both again, the same day"
        )
    for number, entry in entries.items():
        if names[number]:
            entry["name_he"] = names[number]


def build(paths: list[Path]) -> dict[str, Any]:
    dates: dict[str, str] = {}
    funds: dict[str, Entry] = {}
    hebrew: dict[str, tuple[date, dict[str, str]]] = {}
    english: dict[str, dict[str, Entry]] = {}
    for path in paths:
        if (found := read_hebrew_names(path)) is not None:
            kind, day, names = found
            if kind in hebrew:
                raise FundCatalogError(f"{path.name}: a second Hebrew {kind} file")
            hebrew[kind] = day, names
            continue
        kind, day, entries = read_file(path)
        if kind in dates:
            raise FundCatalogError(f"{path.name}: a second {kind} file")
        dates[kind] = day.isoformat()
        english[kind] = entries
        for number, entry in entries.items():
            if number in funds and funds[number] != entry:
                raise FundCatalogError(
                    f"security {number} appears in two files with different data"
                )
            funds[number] = entry
    for kind in english.keys() | hebrew.keys():
        if kind not in english or kind not in hebrew:
            missing = "English" if kind not in english else "Hebrew"
            raise FundCatalogError(f"the {missing} {kind} file is missing: both are needed")
        day, names = hebrew[kind]
        if day.isoformat() != dates[kind]:
            raise FundCatalogError(f"the English and Hebrew {kind} files are from different days")
        _add_names(english[kind], names, kind)
    return {"as_of": dates, "funds": funds}


def keep_earlier(body: dict[str, Any], earlier: dict[str, Any]) -> dict[str, Any]:
    """`body` with the earlier catalog's entries that no list has any more, each with the date of
    the last list that had it (`last_listed`)."""
    for kind, day in earlier["as_of"].items():
        # Else every fund of that list, or each new one since, would look like it left.
        if kind not in body["as_of"]:
            raise FundCatalogError(f"the {kind} files are missing: a rebuild needs all the lists")
        if body["as_of"][kind] < day:
            raise FundCatalogError(f"the {kind} files are older than the catalog ({day})")
    left = {
        number: {"last_listed": earlier["as_of"][entry["kind"]], **entry}
        for number, entry in earlier["funds"].items()
        if number not in body["funds"]
    }
    return {**body, "funds": body["funds"] | left}


def render(body: dict[str, Any]) -> str:
    """Deterministic text: numbers in numeric order, keys sorted."""
    funds = {
        n: dict(sorted(e.items()))
        for n, e in sorted(body["funds"].items(), key=lambda kv: int(kv[0]))
    }
    ordered = {"as_of": dict(sorted(body["as_of"].items())), "funds": funds}
    return json.dumps(ordered, indent=1, ensure_ascii=False) + "\n"


def write(body: dict[str, Any], out: Path) -> None:
    """All or nothing: the file is replaced only once it is fully written."""
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(render(body), encoding="utf-8")
    os.replace(tmp, out)


def main(argv: list[str]) -> int:  # pragma: no cover - maintainer tool
    if not argv:
        print(__doc__)
        return 2
    body = keep_earlier(build([Path(a) for a in argv]), _body())
    out = Path(str(resources.files("tik.marketdata").joinpath(CATALOG_FILE)))
    write(body, out)
    kinds: dict[str, int] = {}
    for entry in body["funds"].values():
        kinds[entry["kind"]] = kinds.get(entry["kind"], 0) + 1
    left = sum("last_listed" in entry for entry in body["funds"].values())
    print(f"{len(body['funds'])} funds {kinds}, {left} of them no longer listed -> {out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
