"""Fund metadata by TASE security number, from TASE's public downloads.

See docs/plan/09-fund-metadata.md, "Fund metadata".

Three downloads, each told apart by its exact header (a changed header fails loudly):
- Mutual funds: maya.tase.co.il/en/funds/mutual-funds, "Download" (one header row; no "As of" line,
  so the file's date is its latest "Rates As Of").
- ETFs & Hi-Tech Funds: market.tase.co.il, CSV (a title, an "As of" line, the header).
- Foreign ETFs: market.tase.co.il, CSV (same layout; no fees and no exposure profile).

The catalog keeps, per security number (no leading zeros): kind, classification, TASE's exposure
bands (the raw characters; what they mean is for the consumer, and a "Reverse exposure fund" or
"Leveraged" feature changes it), features, underlying asset, fees (percent points, exact
decimals), distribution commission, manager and ISIN. Not names, prices, yields or trading data.
A blank fee is unknown (absent), never 0. Only `kinds.py` uses it so far.

Rebuild after downloading fresh files (the same day):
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

# The labels of the three downloads, for masking an excerpt of one.
VOCABULARY = vocabulary(["As of", "exempt", *MUTUAL_HEADER, *ETF_HEADER, *FOREIGN_ETF_HEADER])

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
    )


def lookup(number: str) -> FundEntry | None:
    """The fund's entry by security number (leading zeros ignored), or None."""
    key = number.strip().lstrip("0")
    raw = _body()["funds"].get(key)
    return _entry(key, raw) if raw is not None else None


@cache
def _foreign_by_isin() -> dict[str, str | None]:
    """ISIN -> the number of the one Foreign ETFs entry with it (None: more than one has it)."""
    out: dict[str, str | None] = {}
    for number, raw in _body()["funds"].items():
        isin = (raw.get("isin") or "").strip().upper()
        if raw["kind"] == FOREIGN_ETF and isin:
            out[isin] = None if isin in out else number
    return out


def foreign_etf_by_isin(isin: str | None) -> FundEntry | None:
    """The Foreign ETFs entry with this ISIN when exactly one has it, else None. For a fund
    bought abroad, which no list has by number: only its classification facts may be borrowed (the
    caller never treats the security as a TASE one). ISIN only, never a name."""
    number = _foreign_by_isin().get((isin or "").strip().upper())
    return lookup(number) if number else None


def as_of() -> dict[str, date]:
    """Each source's date, by kind."""
    return {k: date.fromisoformat(v) for k, v in _body()["as_of"].items()}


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


def _date(path: Path, line: int, cell: str) -> date:
    try:
        return datetime.strptime(cell.strip(), "%d/%m/%Y").date()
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


def _read_listing(
    path: Path, rows: list[list[str]], header: list[str], kind: str
) -> tuple[date, dict[str, Entry]]:
    first = rows[1][0] if len(rows) > 1 and rows[1] else ""
    match = re.fullmatch(r"As of (\d{2}/\d{2}/\d{4})(?: \d{2}:\d{2})?", first.strip())
    with located(GridLocation(1) if len(rows) > 1 else None):  # no second row: no location
        if match is None:
            raise FundCatalogError(f"{path.name}: line 2 is not an 'As of' date")
        day = _date(path, 2, match.group(1))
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


def build(paths: list[Path]) -> dict[str, Any]:
    dates: dict[str, str] = {}
    funds: dict[str, Entry] = {}
    for path in paths:
        kind, day, entries = read_file(path)
        if kind in dates:
            raise FundCatalogError(f"{path.name}: a second {kind} file")
        dates[kind] = day.isoformat()
        for number, entry in entries.items():
            if number in funds and funds[number] != entry:
                raise FundCatalogError(
                    f"security {number} appears in two files with different data"
                )
            funds[number] = entry
    return {"as_of": dates, "funds": funds}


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
    body = build([Path(a) for a in argv])
    out = Path(str(resources.files("tik.marketdata").joinpath(CATALOG_FILE)))
    write(body, out)
    kinds: dict[str, int] = {}
    for entry in body["funds"].values():
        kinds[entry["kind"]] = kinds.get(entry["kind"], 0) + 1
    print(f"{len(body['funds'])} funds {kinds} -> {out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
