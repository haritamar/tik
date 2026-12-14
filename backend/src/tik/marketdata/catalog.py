"""Yahoo tickers for Tel Aviv securities, by security number. See docs/plan/08-market-data.md,
"Prices".

Yahoo has Tel Aviv securities by symbol, not by number. TASE's market-data downloads
(market.tase.co.il, English, "Download" as CSV) list the number with the TASE symbol for Israeli
ETFs and shares (`KSM.F247` -> `KSM-F247.TA`); the foreign funds (iShares, Invesco) have no
symbol, so they are matched to a ticker in the issuer's Yahoo family (`IS-FF201.TA`) by price.
Every share and fund is checked against Yahoo: its last close on or before the file's date equals
the file's last price to the agora. A price match must be the only ticker in the family at that
price, and the only fund matched to it. A bond's close can't be the check: Yahoo's is the day's last
trade, TASE's last price is its own closing price, and for about half of the bonds the two differ. A
bond that traded on the file's date is told by its day instead: Yahoo's bar of that date must have
the file's high, low and volume, exactly. One that didn't trade has only its close.

A ticker that an earlier build checked is kept when this one can't check it (Yahoo lacks the day, or
the security has left the lists: its history still needs prices), unless another security has it
now. The catalog keeps the number and the ticker, and which TASE list the number came from (`share`,
`bond`, `etf` or `foreign_etf`, told by each file's title), which the security kinds use: a TASE
share is a stock. The file's `lists` is `{list: [numbers]}`, sorted numerically, for every number in
the lists, with a ticker or not; one that has left them since an earlier build (a bond that matured)
stays. The shares list is also read from the Hebrew page, for the names tik shows (`names.py`):
`share_names` has the Hebrew name of every share in it, with a ticker or not (funds' names are in
`fund_catalog.json`).

Rebuild after downloading fresh files (the same day, before the next day's trading: Yahoo keeps only
a bond's latest day): the shares in both languages, the ETFs, the foreign ETFs and the three bond
lists (government, corporate, T-bills) in English:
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
from typing import NamedTuple

from tik.diagnostics import GridLocation, vocabulary
from tik.importers.base import LocatedError, located
from tik.text import hebrew_list_name

CATALOG_FILE = "tickers.json"

SHARE, BOND, ETF, FOREIGN_ETF = "share", "bond", "etf", "foreign_etf"
LISTS = (SHARE, BOND, ETF, FOREIGN_ETF)

# The list each download is, by its title line. The bond files have exactly the shares file's
# header, so nothing else tells them apart.
TITLES = {
    "Market Data - Shares": SHARE,
    "Market Data - Government Bonds": BOND,
    "Market Data - Corporate Bonds": BOND,
    "Market Data - T-Bills": BOND,
    "ETFs & Hi-Tech Funds": ETF,
    "Foreign ETFs - Market Data": FOREIGN_ETF,
}
# What the "Security Type" column of a title may say: a check on the title.
SECURITY_TYPES = {
    "Market Data - Shares": ("Shares", "Participation Unit"),
    "Market Data - Government Bonds": ("Government Bonds",),
    "Market Data - Corporate Bonds": ("Bonds",),
    "Market Data - T-Bills": ("Makam",),
}

# Foreign funds' Yahoo families, by the file's "Fund Mng." column: iShares IS-FF<plc><nn>.TA,
# Invesco IN-FF<n>.TA.
FAMILIES: dict[str, tuple[str, ...]] = {
    "BLACKROCK": tuple(f"IS-FF{plc}{n:02d}.TA" for plc in range(1, 10) for n in range(1, 21)),
    "INVESCO": tuple(f"IN-FF{n}.TA" for n in range(1, 41)),
}


class Bar(NamedTuple):
    """One day of a ticker on Yahoo, in agorot."""

    day: date
    close: Decimal
    high: Decimal | None = None
    low: Decimal | None = None
    volume: Decimal | None = None


# A ticker's days, oldest first.
Bars = dict[str, list[Bar]]
FetchBars = Callable[[list[str], date, date], Bars]


# The labels of a TASE market-data download, for masking its excerpt.
VOCABULARY = vocabulary(
    [
        "As of",
        "Security No",
        "Security ID",
        "Issuer No.",
        "Security Type",
        *TITLES,
        *(t for types in SECURITY_TYPES.values() for t in types),
        "Last Price (0.01 ILS)",
        "High",
        "Low",
        "Volume",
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
    last: Decimal | None  # agorot; None when the file has no price
    symbol: str | None = None  # TASE symbol, when the file has one
    issuer: str | None = None  # foreign funds' manager
    list_name: str | None = None  # one of LISTS, from the file's title
    # A bond's trading on the file's date: None when it didn't trade.
    high: Decimal | None = None
    low: Decimal | None = None
    volume: Decimal | None = None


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
    """The TASE list (`share`, `bond`, `etf`, `foreign_etf`) a security number was downloaded from
    (leading zeros ignored), or None when the catalog doesn't have it."""
    return _lists().get(number.strip().lstrip("0")) if number else None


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


@dataclass(frozen=True)
class _Layout:
    """Which list a download is, and its columns."""

    list_name: str
    number: int
    last: int
    symbol: int | None
    issuer: int | None
    type: int | None
    types: tuple[str, ...]  # what the type column may say
    day: tuple[int, int, int] | None = None  # a bond list's high, low and volume


def _layout(path: Path, title: str, header_row: list[str]) -> _Layout:
    header = {name.strip(): i for i, name in enumerate(header_row) if name.strip()}
    number_col = header.get("Security No", header.get("Security ID"))
    last_col = header.get("Last Price (0.01 ILS)")
    if number_col is None or last_col is None:
        raise CatalogError(f"{path.name}: no security number or last price column")
    list_name = TITLES.get(title)
    if list_name is None:
        raise CatalogError(f"{path.name}: not a list tik knows, by its title {title!r}")
    symbol_col, issuer_col = header.get("Symbol"), header.get("Fund Mng.")
    type_col = header.get("Security Type")
    if list_name == FOREIGN_ETF:
        fits = issuer_col is not None
    elif list_name == ETF:
        fits = symbol_col is not None and "Security No" in header
    else:
        fits = (
            symbol_col is not None
            and type_col is not None
            and "Security ID" in header
            and "Issuer No." in header
        )
    day = None
    if list_name == BOND:
        high, low, volume = header.get("High"), header.get("Low"), header.get("Volume")
        if high is None or low is None or volume is None:
            fits = False
        else:
            day = (high, low, volume)
    if not fits:
        raise CatalogError(f"{path.name}: unknown layout for {title!r}")
    return _Layout(
        list_name, number_col, last_col, symbol_col, issuer_col, type_col,
        SECURITY_TYPES.get(title, ()), day,
    )  # fmt: skip


def read_listings(path: Path) -> tuple[date, list[Listing]]:
    """A TASE market-data CSV: a title line, "As of DD/MM/YYYY", the header, then one row each."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    if len(rows) < 3 or not rows[0] or not rows[1] or not rows[1][0].startswith("As of "):
        raise CatalogError(f"{path.name}: not a TASE market-data download")
    with located(GridLocation(1)):
        try:
            as_of = datetime.strptime(rows[1][0].removeprefix("As of ").strip(), "%d/%m/%Y").date()
        except ValueError as e:
            raise CatalogError(f"{path.name}: unexpected date line {rows[1][0]!r}") from e
    with located(GridLocation(2)):
        layout = _layout(path, rows[0][0].strip(), rows[2])
    listings = []
    for index, row in enumerate(rows[3:], start=3):
        if len(row) <= max(layout.number, layout.last, *(layout.day or ())):
            continue
        # Never from the ISIN: some government bonds have a foreign one, without the number.
        number = row[layout.number].strip().lstrip("0")
        if not number.isdigit():
            continue
        if layout.types and layout.type is not None:
            kind = row[layout.type].strip()
            if kind not in layout.types:
                with located(GridLocation(index)):
                    raise CatalogError(
                        f"{path.name}: {number} has the security type {kind!r}, which a list "
                        f"titled {rows[0][0].strip()!r} doesn't have"
                    )
        symbol = row[layout.symbol].strip() if layout.symbol is not None else ""
        issuer = row[layout.issuer].strip() if layout.issuer is not None else ""
        high, low, volume = (_decimal(row[i]) for i in layout.day) if layout.day else (None,) * 3
        listings.append(
            Listing(
                number=number,
                name=row[0].strip(),
                last=_decimal(row[layout.last]),
                symbol=symbol or None,
                issuer=issuer or None,
                list_name=layout.list_name,
                high=high,
                low=low,
                volume=volume,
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


def _last_bar(bars: Bars, ticker: str, as_of: date) -> Bar | None:
    on_or_before = [bar for bar in bars.get(ticker, []) if bar.day <= as_of]
    return on_or_before[-1] if on_or_before else None


def _last(bars: Bars, ticker: str, as_of: date) -> Decimal | None:
    bar = _last_bar(bars, ticker, as_of)
    return _cents(bar.close) if bar else None


def _refusal(listing: Listing, ticker: str, bars: Bars, as_of: date) -> str | None:
    """Why `ticker`, the listing's own symbol, isn't its ticker; None when it is."""
    assert listing.last is not None
    bar = _last_bar(bars, ticker, as_of)
    if bar is None:
        return f"{ticker} not on Yahoo"
    traded = bar.day == as_of and bar.volume != 0
    if listing.list_name == BOND and (listing.volume is not None or traded):
        if listing.volume is None:
            return f"{ticker} traded on Yahoo that day, not on TASE"
        if not traded:
            return f"{ticker} has no trades on Yahoo that day"
        ours = (listing.high, listing.low, listing.volume)
        theirs = (bar.high, bar.low, bar.volume)
        if any(
            a is None or b is None or _cents(a) != _cents(b)
            for a, b in zip(ours, theirs, strict=True)
        ):
            return f"{ticker} had another high, low or volume that day"
        return None
    if (close := _cents(bar.close)) != _cents(listing.last):
        return f"{ticker} closed at {close}, not {listing.last}"
    return None


@dataclass(frozen=True)
class Built:
    tickers: dict[str, str]
    skipped: list[tuple[Listing, str]]
    lists: dict[str, str] = field(default_factory=dict)  # every number -> its TASE list
    share_names: dict[str, str] = field(default_factory=dict)  # every share's Hebrew name


def match(listings: Iterable[Listing], as_of: date, bars: Bars) -> Built:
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
        if listing.last is None:
            skipped.append((listing, "no last price to check a ticker with"))
            continue
        if listing.symbol:
            ticker = yahoo_symbol(listing.symbol)
            if refusal := _refusal(listing, ticker, bars, as_of):
                skipped.append((listing, refusal))
            else:
                tickers[listing.number] = ticker
            continue
        family = _family(listing.issuer)
        if not family:
            skipped.append((listing, f"no Yahoo family for {listing.issuer or 'this issuer'}"))
            continue
        hits = [t for t in family if _last(bars, t, as_of) == _cents(listing.last)]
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
        if listing.list_name:
            lists.setdefault(listing.number, listing.list_name)
    return Built(tickers, skipped, lists)


def candidates(listings: Iterable[Listing]) -> list[str]:
    out: set[str] = set()
    for listing in listings:
        out.update([yahoo_symbol(listing.symbol)] if listing.symbol else _family(listing.issuer))
    return sorted(out)


def _number(value: float) -> Decimal | None:  # pragma: no cover - only yahoo_bars reads it
    return Decimal(str(value)) if value == value else None  # NaN is no figure


def yahoo_bars(tickers: list[str], start: date, end: date) -> Bars:  # pragma: no cover
    import logging
    import warnings

    import yfinance

    logging.getLogger("yfinance").setLevel(logging.CRITICAL)  # each missing candidate is logged
    out: Bars = {}
    for i in range(0, len(tickers), 200):
        batch = tickers[i : i + 200]
        with warnings.catch_warnings():  # yfinance's own pandas deprecations
            warnings.simplefilter("ignore")
            frame = yfinance.download(
                batch, start=start, end=end + timedelta(days=1), auto_adjust=False,
                progress=False, threads=True, group_by="ticker",
            )  # fmt: skip
        for ticker in batch:
            if ticker in frame:
                days = frame[ticker].dropna(subset=["Close"])
                out[ticker] = [
                    Bar(stamp.date(), Decimal(str(row["Close"])), _number(row["High"]),
                        _number(row["Low"]), _number(row["Volume"]))
                    for stamp, row in days.iterrows()
                ]  # fmt: skip
    return out


def keep_earlier(built: Built, tickers: dict[str, str], lists: dict[str, str]) -> Built:
    """`built` with the earlier catalog's tickers it couldn't check, and the list of each number
    that has left TASE's (a bond that matured is still a bond)."""
    taken = set(built.tickers.values())
    kept = {n: t for n, t in tickers.items() if n not in built.tickers and t not in taken}
    return replace(
        built,
        tickers=built.tickers | kept,
        lists=lists | built.lists,
    )


def build(paths: list[Path], fetch: FetchBars = yahoo_bars) -> tuple[date, Built]:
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
    missing = [name for name in LISTS if name not in {x.list_name for x in listings}]
    if missing:  # else what is new in that list would be of no known kind
        raise CatalogError(f"these lists are missing: {', '.join(missing)}")
    unnamed = [x.number for x in listings if x.list_name == SHARE and x.number not in share_names]
    if unnamed:
        raise CatalogError(
            f"{len(unnamed)} shares have no Hebrew name, such as {unnamed[0]}: the shares list is "
            "needed in both languages, from the same day"
        )
    bars = fetch(candidates(listings), as_of - timedelta(days=10), as_of)
    return as_of, replace(match(listings, as_of, bars), share_names=share_names)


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
        f"{len(built.tickers)} tickers, {len(built.lists)} listed securities and "
        f"{len(built.share_names)} share names "
        f"as of {as_of:%d/%m/%Y}, {len(built.skipped)} skipped, "
        f"{len(built.tickers) - len(checked)} kept -> {out}"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
