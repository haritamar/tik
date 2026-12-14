"""Yahoo tickers for Tel Aviv securities, by security number. See docs/plan/08-market-data.md,
"Prices".

Yahoo has Tel Aviv securities by symbol, not by number. TASE's market-data downloads
(market.tase.co.il, English, "Download" as CSV) list the number with the TASE symbol for Israeli
ETFs and shares (`KSM.F247` -> `KSM-F247.TA`); the foreign funds (iShares, Invesco) have no
symbol, so they are matched to a ticker in the issuer's Yahoo family (`IS-FF201.TA`) by price.
Every entry is checked against Yahoo: its last close on or before the file's date equals the
file's last price to the agora. A price match must be the only ticker in the family at that price,
and the only fund matched to it. A ticker that an earlier build checked is kept when this one can't
check it (Yahoo lacks the day, or the security has left the lists: its history still needs prices),
unless another security has it now. The catalog keeps the number and the ticker, and which TASE list
the number came from (`share`, `etf` or `foreign_etf`, told by each file's header), which the
security kinds use: a TASE share is a stock. The file's `lists` is `{list: [numbers]}`, sorted
numerically, for the numbers that have a ticker. The shares list is also read from the Hebrew page,
for the names tik shows (`names.py`): `share_names` has the Hebrew name of every share in it, with a
ticker or not (funds' names are in `fund_catalog.json`).

Rebuild after downloading fresh files (the same day, or Yahoo's closes may differ): the shares in
both languages, the ETFs and the foreign ETFs in English:
    uv run python -m tik.marketdata.catalog FILE.csv [FILE.csv ...]
"""

from __future__ import annotations

import csv
import json
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import cache
from importlib import resources
from pathlib import Path

from tik.diagnostics import GridLocation, vocabulary
from tik.importers.base import LocatedError, located
from tik.text import hebrew_list_name

CATALOG_FILE = "tickers.json"

SHARE, ETF, FOREIGN_ETF = "share", "etf", "foreign_etf"
LISTS = (SHARE, ETF, FOREIGN_ETF)

# Foreign funds' Yahoo families, by the file's "Fund Mng." column: iShares IS-FF<plc><nn>.TA,
# Invesco IN-FF<n>.TA.
FAMILIES: dict[str, tuple[str, ...]] = {
    "BLACKROCK": tuple(f"IS-FF{plc}{n:02d}.TA" for plc in range(1, 10) for n in range(1, 21)),
    "INVESCO": tuple(f"IN-FF{n}.TA" for n in range(1, 41)),
}

# A ticker's closes, oldest first, on or before the file's date (in agorot, as Yahoo gives them).
Closes = dict[str, list[tuple[date, Decimal]]]
FetchCloses = Callable[[list[str], date, date], Closes]


# The labels of a TASE market-data download, for masking its excerpt.
VOCABULARY = vocabulary(
    [
        "As of",
        "Security No",
        "Security ID",
        "Issuer No.",
        "Last Price (0.01 ILS)",
        "Symbol",
        "Fund Mng.",
        "נכון ל-",
        "שם",
        "סימול",
        "מס' ני''ע",
        "סוג ני''ע",
        "מספר מנפיק",
    ]
)


class CatalogError(LocatedError, RuntimeError):
    pass


@dataclass(frozen=True)
class Listing:
    number: str
    name: str
    last: Decimal  # agorot
    symbol: str | None = None  # TASE symbol, when the file has one
    issuer: str | None = None  # foreign funds' manager
    list_name: str | None = None  # share | etf | foreign_etf, from the file's header


@cache
def catalog() -> dict[str, str]:
    """Security number (no leading zeros) -> Yahoo ticker."""
    text = resources.files("tik.marketdata").joinpath(CATALOG_FILE).read_text("utf-8")
    tickers: dict[str, str] = json.loads(text)["tickers"]
    return tickers


@cache
def _lists() -> dict[str, str]:
    text = resources.files("tik.marketdata").joinpath(CATALOG_FILE).read_text("utf-8")
    lists: dict[str, list[str]] = json.loads(text).get("lists", {})
    return {number: name for name, numbers in lists.items() for number in numbers}


def listing_kind(number: str | None) -> str | None:
    """The TASE list (`share`, `etf`, `foreign_etf`) a security number was downloaded from, or
    None when the catalog doesn't have it."""
    return _lists().get(number) if number else None


@cache
def _share_names() -> dict[str, str]:
    text = resources.files("tik.marketdata").joinpath(CATALOG_FILE).read_text("utf-8")
    names: dict[str, str] = json.loads(text)["share_names"]
    return names


def share_name(number: str) -> str | None:
    """A share's Hebrew name in TASE's shares list, by security number (leading zeros ignored)."""
    return _share_names().get(number.strip().lstrip("0"))


def yahoo_symbol(tase_symbol: str) -> str:
    return tase_symbol.strip().upper().replace(".", "-") + ".TA"


def _decimal(cell: str) -> Decimal | None:
    cell = cell.strip().replace(",", "")
    if not cell:
        return None
    try:
        value = Decimal(cell)
    except InvalidOperation:
        return None
    return value if value > 0 else None


def _layout(path: Path, header_row: list[str]) -> tuple[str, int, int, int | None, int | None]:
    """(list name, number column, last price column, symbol column, fund manager column) of a
    download's header row."""
    header = {name.strip(): i for i, name in enumerate(header_row) if name.strip()}
    number_col = header.get("Security No", header.get("Security ID"))
    last_col = header.get("Last Price (0.01 ILS)")
    if number_col is None or last_col is None:
        raise CatalogError(f"{path.name}: no security number or last price column")
    symbol_col, issuer_col = header.get("Symbol"), header.get("Fund Mng.")
    if symbol_col is None and issuer_col is None:
        raise CatalogError(f"{path.name}: neither a symbol nor a fund manager column")
    if issuer_col is not None:
        list_name = FOREIGN_ETF
    elif "Security ID" in header and "Issuer No." in header:
        list_name = SHARE
    elif "Security No" in header:
        list_name = ETF
    else:
        raise CatalogError(f"{path.name}: unknown layout (not shares, ETFs or foreign ETFs)")
    return list_name, number_col, last_col, symbol_col, issuer_col


def read_listings(path: Path) -> tuple[date, list[Listing]]:
    """A TASE market-data CSV: a title line, "As of DD/MM/YYYY", the header, then one row each."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    if len(rows) < 3 or not rows[1] or not rows[1][0].startswith("As of "):
        raise CatalogError(f"{path.name}: not a TASE market-data download")
    with located(GridLocation(1)):
        try:
            as_of = datetime.strptime(rows[1][0].removeprefix("As of ").strip(), "%d/%m/%Y").date()
        except ValueError as e:
            raise CatalogError(f"{path.name}: unexpected date line {rows[1][0]!r}") from e
    with located(GridLocation(2)):
        list_name, number_col, last_col, symbol_col, issuer_col = _layout(path, rows[2])
    listings = []
    for row in rows[3:]:
        if len(row) <= max(number_col, last_col):
            continue
        number = row[number_col].strip().lstrip("0")
        last = _decimal(row[last_col])
        if not number.isdigit() or last is None:
            continue
        symbol = row[symbol_col].strip() if symbol_col is not None else ""
        issuer = row[issuer_col].strip() if issuer_col is not None else ""
        listings.append(
            Listing(
                number=number,
                name=row[0].strip(),
                last=last,
                symbol=symbol or None,
                issuer=issuer or None,
                list_name=list_name,
            )
        )
    return as_of, listings


# The Hebrew shares list: its title, and the columns that tell it from the Hebrew fund lists.
SHARES_TITLE_HE = "נתוני מסחר - מניות"
SHARES_COLUMNS_HE = ("שם", "סימול", "מס' ני''ע", "סוג ני''ע", "מספר מנפיק")


def read_share_names(path: Path) -> tuple[date, dict[str, str]] | None:
    """(the file's date, Hebrew names by number) of TASE's Hebrew shares list; None for another
    file. A Hebrew shares list with a changed header fails."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    if not rows or not rows[0] or rows[0][0].strip() != SHARES_TITLE_HE:
        return None
    header = [c.strip() for c in rows[2]] if len(rows) > 2 else []
    if any(c not in header for c in SHARES_COLUMNS_HE):
        raise CatalogError(f"{path.name}: unknown layout of the Hebrew shares list")
    with located(GridLocation(1)):
        try:
            line = rows[1][0].strip() if rows[1] else ""
            as_of = datetime.strptime(line, "נכון ל- %d/%m/%Y").date()
        except ValueError as e:
            raise CatalogError(f"{path.name}: unexpected date line {line!r}") from e
    name_col, number_col = header.index("שם"), header.index("מס' ני''ע")
    names: dict[str, str] = {}
    for row in rows[3:]:
        if len(row) <= max(name_col, number_col):
            continue
        number, name = row[number_col].strip().lstrip("0"), hebrew_list_name(row[name_col])
        if number.isdigit() and name:
            names[number] = name
    return as_of, names


def _family(issuer: str | None) -> tuple[str, ...]:
    for prefix, tickers in FAMILIES.items():
        if issuer and issuer.upper().startswith(prefix):
            return tickers
    return ()


def _cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"))


def _last(closes: Closes, ticker: str, as_of: date) -> Decimal | None:
    on_or_before = [c for d, c in closes.get(ticker, []) if d <= as_of]
    return _cents(on_or_before[-1]) if on_or_before else None


@dataclass(frozen=True)
class Built:
    tickers: dict[str, str]
    skipped: list[tuple[Listing, str]]
    lists: dict[str, str] = field(default_factory=dict)  # matched number -> its TASE list
    share_names: dict[str, str] = field(default_factory=dict)  # every share's Hebrew name


def match(listings: Iterable[Listing], as_of: date, closes: Closes) -> Built:
    """Each listing's verified ticker; the rest with the reason they were left out."""
    tickers: dict[str, str] = {}
    skipped: list[tuple[Listing, str]] = []
    listings = list(listings)
    by_price: dict[str, list[Listing]] = {}
    seen: set[str] = set()
    for listing in listings:
        if listing.number in seen:
            continue
        seen.add(listing.number)
        if listing.symbol:
            ticker = yahoo_symbol(listing.symbol)
            last = _last(closes, ticker, as_of)
            if last is None:
                skipped.append((listing, f"{ticker} not on Yahoo"))
            elif last != _cents(listing.last):
                skipped.append((listing, f"{ticker} closed at {last}, not {listing.last}"))
            else:
                tickers[listing.number] = ticker
            continue
        family = _family(listing.issuer)
        if not family:
            skipped.append((listing, f"no Yahoo family for {listing.issuer or 'this issuer'}"))
            continue
        hits = [t for t in family if _last(closes, t, as_of) == _cents(listing.last)]
        if len(hits) != 1:
            skipped.append((listing, f"{len(hits)} tickers close at {listing.last}"))
            continue
        by_price.setdefault(hits[0], []).append(listing)
    for ticker, matched in by_price.items():
        if len(matched) > 1:
            skipped.extend((m, f"{len(matched)} funds match {ticker}") for m in matched)
        elif ticker in tickers.values():
            skipped.append((matched[0], f"{ticker} is another security's symbol"))
        else:
            tickers[matched[0].number] = ticker
    lists: dict[str, str] = {}
    for listing in listings:  # the first listing of a number, as for its ticker
        if listing.number in tickers and listing.list_name:
            lists.setdefault(listing.number, listing.list_name)
    return Built(tickers, skipped, lists)


def candidates(listings: Iterable[Listing]) -> list[str]:
    out: set[str] = set()
    for listing in listings:
        out.update([yahoo_symbol(listing.symbol)] if listing.symbol else _family(listing.issuer))
    return sorted(out)


def yahoo_closes(tickers: list[str], start: date, end: date) -> Closes:  # pragma: no cover
    import logging
    import warnings

    import yfinance

    logging.getLogger("yfinance").setLevel(logging.CRITICAL)  # each missing candidate is logged
    out: Closes = {}
    for i in range(0, len(tickers), 200):
        batch = tickers[i : i + 200]
        with warnings.catch_warnings():  # yfinance's own pandas deprecations
            warnings.simplefilter("ignore")
            frame = yfinance.download(
                batch, start=start, end=end + timedelta(days=1), auto_adjust=False,
                progress=False, threads=True,
            )["Close"]  # fmt: skip
        for ticker in batch:
            if ticker in frame:
                series = frame[ticker].dropna()
                out[ticker] = [(d.date(), Decimal(str(v))) for d, v in series.items()]
    return out


def keep_earlier(built: Built, tickers: dict[str, str], lists: dict[str, str]) -> Built:
    """`built` with the earlier catalog's tickers (and their lists) it couldn't check."""
    taken = set(built.tickers.values())
    kept = {n: t for n, t in tickers.items() if n not in built.tickers and t not in taken}
    return replace(
        built,
        tickers=built.tickers | kept,
        lists=built.lists | {n: lists[n] for n in kept if n in lists},
    )


def build(paths: list[Path], fetch: FetchCloses = yahoo_closes) -> tuple[date, Built]:
    hebrew = [found for p in paths if (found := read_share_names(p)) is not None]
    dated = [read_listings(p) for p in paths if read_share_names(p) is None]
    days = {as_of for as_of, _ in dated} | {as_of for as_of, _ in hebrew}
    if len(days) != 1:
        raise CatalogError("the files are from different days; download them together")
    as_of = days.pop()
    if not hebrew:  # else the rebuild would drop every share's name
        raise CatalogError("the Hebrew shares list is missing: it gives the names tik shows")
    listings = [listing for _, ls in dated for listing in ls]
    share_names = {number: name for _, names in hebrew for number, name in names.items()}
    unnamed = [x.number for x in listings if x.list_name == SHARE and x.number not in share_names]
    if unnamed:
        raise CatalogError(
            f"{len(unnamed)} shares have no Hebrew name, such as {unnamed[0]}: the shares list is "
            "needed in both languages, from the same day"
        )
    closes = fetch(candidates(listings), as_of - timedelta(days=10), as_of)
    return as_of, replace(match(listings, as_of, closes), share_names=share_names)


def write(as_of: date, built: Built, out: Path) -> None:
    body = {
        "as_of": as_of.isoformat(),
        "tickers": dict(sorted(built.tickers.items(), key=lambda kv: int(kv[0]))),
        "lists": {
            name: sorted((n for n, li in built.lists.items() if li == name), key=int)
            for name in LISTS
        },
        "share_names": dict(sorted(built.share_names.items(), key=lambda kv: int(kv[0]))),
    }
    out.write_text(json.dumps(body, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:  # pragma: no cover - maintainer tool
    if not argv:
        print(__doc__)
        return 2
    as_of, built = build([Path(a) for a in argv])
    checked = built.tickers
    built = keep_earlier(built, catalog(), _lists())
    for listing, reason in built.skipped:
        kept = " (the earlier ticker is kept)" if listing.number in built.tickers else ""
        print(f"skipped {listing.number} {listing.name}: {reason}{kept}")
    out = Path(str(resources.files("tik.marketdata").joinpath(CATALOG_FILE)))
    write(as_of, built, out)
    print(
        f"{len(built.tickers)} tickers and {len(built.share_names)} share names "
        f"as of {as_of:%d/%m/%Y}, {len(built.skipped)} skipped, "
        f"{len(built.tickers) - len(checked)} kept -> {out}"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
