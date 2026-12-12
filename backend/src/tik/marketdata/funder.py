"""Israeli mutual fund prices from Funder (funder.co.il). See docs/plan/08-market-data.md, "Prices".

Yahoo doesn't carry Israeli mutual funds (money market funds included). Funder's fund page
embeds its data as JavaScript variables; `fundGraphData` holds about a year of prices in agorot
(not every trading day, and a few days behind; lookups take the last known price). The page is
read for that JSON only, never for its layout, and anything unexpected fails loudly. robots.txt
allows fund pages for ordinary clients; tik asks once per fund per refresh.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

FUNDER = "FUNDER"  # the ticker that marks a security as priced from Funder
FUND_URL = "https://www.funder.co.il/fund/{number}"
GRAPH_VAR = "var fundGraphData = "
HOLDINGS_VAR = "var fundHoldingItemsData = "
# The labels of the exposure lines among the holdings (as % of net assets, on the last trading
# day), all in the group "other". Bonds: the positive exposure (the negative one is a hedge).
EQUITY_LABEL = "שעור חשיפה למניות ביום המסחר האחרון"
FX_LABEL = 'שעור חשיפה למט"ח ביום המסחר האחרון'
BOND_LABEL = "חשיפה חיובית לאגח ביום מסחר אחרון"
CURRENCY = "ILA"  # agorot, as Yahoo would say; calibration against the reports checks it


class FunderError(RuntimeError):
    pass


class NotOnFunder(FunderError):
    """Funder has no page for the number (it redirects to its 404 page): not a mutual fund."""


def fund_url(number: str) -> str:
    if not number.isdigit():
        raise FunderError(f"Funder needs a security number, not {number!r}")
    return FUND_URL.format(number=number)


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
            if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
                raise FunderError(f"unexpected Funder price on {day}")
            if price.normalize().as_tuple().exponent < -12 or price.adjusted() >= 18:  # type: ignore[operator]
                raise FunderError(f"Funder price on {day} doesn't fit a money value")
            if prices.setdefault(day, price) != price:
                raise FunderError(f"two Funder prices on {day}")
    except (KeyError, TypeError, ValueError) as e:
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
    no such block, it is malformed, or none of the three lines is in it."""
    start = html.find(HOLDINGS_VAR)
    if start < 0:
        return None
    found: dict[str, Decimal] = {}
    try:
        data, _ = json.JSONDecoder().raw_decode(html, start + len(HOLDINGS_VAR))
        for group in data:
            for item in group["holdingItemsList"]:
                name = item["aName"]
                if name in (EQUITY_LABEL, FX_LABEL, BOND_LABEL):
                    if name in found:
                        return None  # two figures for one line: don't guess
                    found[name] = _percent(item["perc"])
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    if not found:
        return None
    return Exposure(found.get(EQUITY_LABEL), found.get(FX_LABEL), found.get(BOND_LABEL))
