"""Israeli mutual fund and bond prices from Funder (funder.co.il). See docs/plan/08-market-data.md,
"Prices".

Yahoo doesn't carry Israeli mutual funds (money market funds included). Funder's fund page
embeds its data as JavaScript variables; `fundGraphData` holds about a year of prices in agorot
(not every trading day, and a few days behind; lookups take the last known price). The page is
read for that JSON only, never for its layout, and anything unexpected fails loudly. robots.txt
allows fund pages for ordinary clients; tik asks once per fund per refresh.

A TASE bond has a page too, with about five years of days in a hidden text area (`parse_bond_page`).
Both are asked for only from a person's own computer, never by a hosted job (`refresh.py`).
"""

from __future__ import annotations

import html as html_lib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

FUNDER = "FUNDER"  # the ticker that marks a security as priced from Funder
FUND_URL = "https://www.funder.co.il/fund/{number}"
BOND_URL = "https://funder.co.il/seco/{number}/s"
GRAPH_VAR = "var fundGraphData = "
HOLDINGS_VAR = "var fundHoldingItemsData = "
# The labels of the exposure lines among the holdings (as % of net assets, on the last trading
# day), all in the group "other". Funder's pages have two versions of each; matched exactly.
# Bonds: the positive exposure (the negative one is a hedge).
EQUITY_LABELS = ("שעור חשיפה למניות ביום המסחר האחרון", "חשיפה למניות ביום המסחר האחרון")
FX_LABELS = ('שעור חשיפה למט"ח ביום המסחר האחרון', 'חשיפה למט"ח ביום המסחר האחרון')
BOND_LABELS = ("חשיפה חיובית לאגח ביום מסחר אחרון", 'חשיפה חיובית לאג"ח ביום המסחר האחרון')
# Each label's figure: the field of `Exposure` it gives.
FIGURES = {
    label: figure
    for figure, labels in (
        ("equity_pct", EQUITY_LABELS),
        ("fx_pct", FX_LABELS),
        ("bond_pct", BOND_LABELS),
    )
    for label in labels
}
CURRENCY = "ILA"  # agorot, as Yahoo would say; calibration against the reports checks it


# A bond page's history: an HTML-escaped JSON list of rows, each of 8 strings: the day, its change
# in percent, the closing price, the volume, the high, the low, the opening price and the closing
# price again. The closing price is as traded (a coupon lowers it that day), in agorot per 1 shekel
# of face value, as TASE quotes a bond.
BOND_ROWS = re.compile(r'<textarea\b[^>]*\bid="tStockDataRaw"[^>]*>(.*?)</textarea>', re.DOTALL)
BOND_NUMBER = re.compile(r'<input\b[^>]*\bid="fundIDCurrent"[^>]*\bvalue="(\d+)"')
BOND_COLUMNS, BOND_CLOSE, BOND_CLOSE_AGAIN = 8, 2, 7
BOND_PRICE = re.compile(r"\d+(,\d{3})*(\.\d+)?")


class FunderError(RuntimeError):
    pass


class NotOnFunder(FunderError):
    """Funder has no page for the number (it redirects to its 404 page): not a mutual fund, or not
    a bond it knows."""


def fund_key(number: str) -> str:
    """What the fetch log calls a fund's page."""
    return f"{FUNDER}:{number}"


def bond_key(number: str) -> str:
    """What the fetch log calls a bond's page: apart from a fund's, as prices from it say nothing of
    a fund (`kinds.from_bond_page`)."""
    return f"{FUNDER}:BOND:{number}"


def _url(pattern: str, number: str) -> str:
    if not number.isdigit():
        raise FunderError(f"Funder needs a security number, not {number!r}")
    return pattern.format(number=number)


def fund_url(number: str) -> str:
    return _url(FUND_URL, number)


def bond_url(number: str) -> str:
    return _url(BOND_URL, number)


def _add(prices: dict[date, Decimal], day: date, price: Decimal) -> None:
    """Keep a day's price, once it is one that can be stored."""
    if not price.is_finite() or price <= 0:
        raise FunderError(f"unexpected Funder price on {day}")
    if price.normalize().as_tuple().exponent < -12 or price.adjusted() >= 18:  # type: ignore[operator]
        raise FunderError(f"Funder price on {day} doesn't fit a money value")
    if prices.setdefault(day, price) != price:
        raise FunderError(f"two Funder prices on {day}")


def parse_fund_page(html: str) -> dict[date, Decimal]:
    """The fund's daily prices from its page."""
    start = html.find(GRAPH_VAR)
    if start < 0:
        raise FunderError("the page has no price history: not a mutual fund, or Funder changed it")
    try:
        data, _ = json.JSONDecoder(parse_float=Decimal).raw_decode(html, start + len(GRAPH_VAR))
        prices: dict[date, Decimal] = {}
        for point in data["x"]:
            day = date.fromisoformat(str(point["c"])[:10])
            price = point["p"]
            if isinstance(price, int) and not isinstance(price, bool):
                price = Decimal(price)
            if not isinstance(price, Decimal):
                raise FunderError(f"unexpected Funder price on {day}")
            _add(prices, day, price)
    except (KeyError, TypeError, ValueError) as e:
        raise FunderError(f"unexpected Funder data: {type(e).__name__}") from e
    return prices


def parse_bond_page(html: str, number: str) -> dict[date, Decimal]:
    """The bond's daily closing prices from its page. Anything but the known layout fails, and so
    does a page of another security or a row whose two closing prices differ: which of the two is
    the price as traded wouldn't be known."""
    ids = set(BOND_NUMBER.findall(html))
    if {i.lstrip("0") for i in ids} != {number.lstrip("0")}:
        raise FunderError("the page isn't the bond's, or Funder changed it")
    found = BOND_ROWS.findall(html)
    if len(found) != 1:
        raise FunderError("the page has no price history: Funder changed it")
    text = html_lib.unescape(found[0]).strip()
    if not text:
        return {}  # how the page says that it has none
    prices: dict[date, Decimal] = {}
    try:
        rows = json.loads(text)
        if not isinstance(rows, list):
            raise FunderError("unexpected Funder data: not a list of days")
        for row in rows:
            if (
                not isinstance(row, list)
                or len(row) != BOND_COLUMNS
                or not all(isinstance(cell, str) for cell in row)
            ):
                raise FunderError(f"unexpected Funder data: not a row of {BOND_COLUMNS} texts")
            day = datetime.strptime(row[0], "%d/%m/%Y").date()
            closes = (row[BOND_CLOSE].strip(), row[BOND_CLOSE_AGAIN].strip())
            if not all(BOND_PRICE.fullmatch(c) for c in closes):
                raise FunderError(f"unexpected Funder price on {day}")
            close, again = (Decimal(c.replace(",", "")) for c in closes)
            if close != again:
                raise FunderError(f"two different Funder closing prices on {day}")
            _add(prices, day, close)
    except ValueError as e:
        raise FunderError(f"unexpected Funder data: {type(e).__name__}") from e
    return prices


@dataclass(frozen=True)
class Exposure:
    """A fund's actual exposure, percent points of its net assets (derivatives can push a
    figure above 100 or below 0; they are kept as given). None: the page doesn't give it."""

    equity_pct: Decimal | None
    fx_pct: Decimal | None
    bond_pct: Decimal | None


def _percent(raw: object) -> Decimal:
    value = Decimal(str(raw).strip())  # a string such as "12.5"; ValueError-like on junk
    if not value.is_finite():
        raise ValueError("not a number")
    exponent = value.normalize().as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -12 or value.adjusted() >= 18:
        raise ValueError("not a percent that fits a money value")
    return value


def parse_exposure(html: str) -> Exposure | None:
    """The fund's share, FX and bond exposure from the holdings JSON, or None when the page has
    no such block, it is malformed, none of the three lines is in it, or one is in it twice (under
    either of its labels)."""
    start = html.find(HOLDINGS_VAR)
    if start < 0:
        return None
    found: dict[str, Decimal] = {}
    try:
        data, _ = json.JSONDecoder().raw_decode(html, start + len(HOLDINGS_VAR))
        for group in data:
            for item in group["holdingItemsList"]:
                figure = FIGURES.get(item["aName"])
                if figure is not None:
                    if figure in found:
                        return None  # two lines for one figure: don't guess
                    found[figure] = _percent(item["perc"])
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    if not found:
        return None
    return Exposure(found.get("equity_pct"), found.get("fx_pct"), found.get("bond_pct"))
