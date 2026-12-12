"""Where a foreign ETF listed in Tel Aviv gets its yearly fee: the same fund's listing abroad.

TASE's file for these funds (iShares, Invesco) has no fee column, and Yahoo has no expense ratio
for their `.TA` listings. Yahoo does have one for a listing abroad of the same ISIN. A fee belongs
to a share class (accumulating or distributing, hedged or not), so the mapping is by ISIN only,
never by name: `fee_listings.json` maps a TASE security number to a Yahoo ticker whose ISIN is the
Tel Aviv security's (found by Yahoo's ISIN search, recorded per entry, checked against
`fund_catalog.json` by a test and again when read). Prices, currency and ticker of the security stay
the Tel Aviv listing's; only the fee comes through here.

An entry may carry the issuer's own figure (`issuer`: percent points, source, date), which wins over
Yahoo's and is labelled as the issuer's. An entry with no ticker has no usable listing: no fee
from here, and the question on Data stays. `withheld` marks one kept out on doubt (its `note` says
why). Rebuild after a new catalog (network, one request
at a time with pauses; keeps, for an entry whose ISIN is unchanged, its issuer figure and its
withheld mark and note; looks again at entries that had no Yahoo fee):

    uv run python -m tik.marketdata.fee_listings
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from tik.marketdata import fund_catalog

LISTINGS_FILE = "fee_listings.json"
PAUSE_SECONDS = 2.5


@dataclass(frozen=True)
class IssuerFee:
    pct: Decimal  # percent points a year
    source: str  # the issuer's page or factsheet
    date: date


@dataclass(frozen=True)
class FeeListing:
    number: str  # the Tel Aviv security number
    isin: str
    ticker: str | None  # None: no listing to use (see `note`)
    found: str  # how the ticker was found
    issuer: IssuerFee | None = None
    note: str | None = None
    withheld: bool = False  # kept out on doubt: the rebuild never gives it a ticker back


def _load() -> dict[str, Any]:
    data = json.loads(resources.files("tik.marketdata").joinpath(LISTINGS_FILE).read_text())
    assert isinstance(data, dict)
    return data


@cache
def listings() -> dict[str, FeeListing]:
    out: dict[str, FeeListing] = {}
    for number, e in _load()["funds"].items():
        issuer = e.get("issuer")
        out[number] = FeeListing(
            number,
            e["isin"],
            e.get("ticker"),
            e["found"],
            IssuerFee(Decimal(issuer["pct"]), issuer["source"], date.fromisoformat(issuer["date"]))
            if issuer
            else None,
            e.get("note"),
            bool(e.get("withheld")),
        )
    return out


def listing_for(tase_number: str | None) -> FeeListing | None:
    """The entry for a Tel Aviv foreign ETF, only while its ISIN is still the catalog's."""
    if not tase_number:
        return None
    entry = fund_catalog.lookup(tase_number)
    found = listings().get(tase_number.lstrip("0"))
    if entry is None or found is None or entry.kind != fund_catalog.FOREIGN_ETF:
        return None
    return found if entry.isin == found.isin else None


NO_FEE = "Yahoo has no expense ratio for a listing of this ISIN. Not checked against the issuer."
DOUBT = "Yahoo's figure is doubtful and could not be checked against the issuer: kept out."
# A symbol's (expense ratio, long name) from Yahoo, None when it has no expense ratio.
Ratio = Callable[[str], tuple[object, str | None] | None]


def plan_entry(old: dict[str, Any] | None, isin: str, symbols: list[str], ratio: Ratio,
               today: date) -> dict[str, Any]:  # fmt: skip
    """One file entry from Yahoo's ISIN search result (`symbols`, as returned) and the old entry.
    The old issuer figure, withheld mark and note stay only for an unchanged ISIN; a withheld entry
    is not asked about again. Listings on .TA and .SG are not used (no data)."""
    old = old if old is not None and old.get("isin") == isin else {}
    if old.get("withheld"):
        return dict(old)
    keep = {k: old[k] for k in ("issuer",) if old.get(k)}
    usable = [s for s in symbols if not s.endswith((".TA", ".SG"))]
    found = f"Yahoo ISIN search {today.isoformat()}: {', '.join(symbols) or 'no listing'}"
    for symbol in usable:
        got = ratio(symbol)
        if got is not None and got[0] is not None:
            return {"isin": isin, "ticker": symbol, "name": got[1], "found": found, **keep}
    return {"isin": isin, "ticker": None, "found": f"{found}; none with an expense ratio",
            "note": NO_FEE, **keep}  # fmt: skip


def render(funds: dict[str, Any], comment: str) -> str:
    return json.dumps({"_comment": comment, "funds": funds}, indent=1, ensure_ascii=False) + "\n"


def build(out: Path, today: date | None = None) -> int:  # pragma: no cover - network
    import time

    import yfinance

    today = today or date.today()
    old = _load()
    asked = 0

    def ratio(symbol: str) -> tuple[object, str | None] | None:
        nonlocal asked
        info = yfinance.Ticker(symbol).info
        time.sleep(PAUSE_SECONDS)
        asked += 1
        return info.get("netExpenseRatio"), info.get("longName")

    funds: dict[str, Any] = {}
    for number in sorted(fund_catalog._body()["funds"]):
        entry = fund_catalog.lookup(number)
        if entry is None or entry.kind != fund_catalog.FOREIGN_ETF or not entry.isin:
            continue
        before = old["funds"].get(number)
        if before is not None and before.get("isin") == entry.isin and before.get("withheld"):
            funds[number] = dict(before)
            continue
        quotes = yfinance.Search(entry.isin, max_results=15).quotes
        time.sleep(PAUSE_SECONDS)
        asked += 1
        funds[number] = plan_entry(before, entry.isin, [q["symbol"] for q in quotes], ratio, today)
    out.write_text(render(funds, old["_comment"]))
    return asked


if __name__ == "__main__":  # pragma: no cover
    target = Path(str(resources.files("tik.marketdata").joinpath(LISTINGS_FILE)))
    print(f"{build(target)} requests", file=sys.stderr)
