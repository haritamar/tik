"""Prices from before a TASE listing's Yahoo history, from the same fund listed abroad.

Yahoo's history for some dual-listed foreign funds starts years after they were listed in Tel
Aviv, so an account may hold them on days it lacks.
The same fund's listing abroad (JPEA.L for IS-FF201.TA) has the history: its close times that
day's rate to shekels times a factor (100: agorot) gives the Tel Aviv price. It is used only for
days before the Tel Aviv listing's first stored close, only after checking that the two track
each other where both have prices, and it is stored as its own source
(`PriceSource.OTHER_LISTING`). A verified source, not a guess: it raises no "approximate"
caveat, and the security's details say where it was used.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import cache
from importlib import resources

MIN_OVERLAP_DAYS = 20  # days with both prices before the other listing is trusted
TOLERANCE = Decimal("0.02")  # the median ratio must be within 2% of the factor
PLACES = Decimal("0.0001")


@dataclass(frozen=True)
class OtherListing:
    ticker: str
    factor: Decimal
    currency: str  # its quote currency, whose rates to shekels the conversion needs
    place: str  # where it is listed, as a code the UI names (london)


@cache
def other_listings() -> dict[str, OtherListing]:
    data = json.loads(resources.files("tik.marketdata").joinpath("other_listings.json").read_text())
    return {
        main: OtherListing(
            entry["ticker"], Decimal(entry["factor"]), entry["currency"], entry["place"]
        )
        for main, entry in data.items()
        if not main.startswith("_")
    }


def tracks(main: dict[date, Decimal], converted: dict[date, Decimal]) -> bool:
    """Whether the converted other listing tracks the main one where both have a close: at least
    MIN_OVERLAP_DAYS shared days, and a median ratio within TOLERANCE of 1."""
    shared = [main[d] / converted[d] for d in main.keys() & converted.keys() if converted[d]]
    if len(shared) < MIN_OVERLAP_DAYS:
        return False
    return abs(statistics.median(shared) - 1) <= TOLERANCE
