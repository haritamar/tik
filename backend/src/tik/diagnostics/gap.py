"""The size of a failed balance check as a band, never the amount."""

from __future__ import annotations

import re
from decimal import Decimal

_CODE = re.compile(r"[A-Z]{3}")


def gap_band(gap: Decimal, currency: str) -> dict[str, str]:
    """`{"band": "under_1" | "up_to_100" | "over_100", "currency": code}` from the gap's absolute
    value (under 1, from 1 up to and including 100, above 100). Decimal only."""
    if not isinstance(gap, Decimal):
        raise TypeError("a gap is a Decimal, never a float")
    if not gap.is_finite():
        return {"band": "unknown", "currency": currency if _CODE.fullmatch(currency) else "unknown"}
    size = abs(gap)
    band = "under_1" if size < 1 else "up_to_100" if size <= 100 else "over_100"
    return {"band": band, "currency": currency if _CODE.fullmatch(currency) else "unknown"}
