"""A pension track's asset mix, looked through into asset classes. See
docs/plan/18-pension-and-gemel-tracks.md.

Pensia-net's mix has ten main classes (group 2) that add up to 100%. Each maps to one of tik's
asset classes by its code (the Hebrew label is documentation); the mapping is explicit, so a code
tik doesn't know counts as unclassified and a test fails until it is added.

Group 1000 holds the regulator's exposures as a share of the track's assets; they are not part of
the 100% and may exceed it. The stock exposure (4751) replaces the stocks line when it is larger:
an index track gets its stocks through derivatives and holds cash and short bonds as collateral, so
the holdings understate its stocks (old#418).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import AssetClass
from tik.db.models import PensionTrackMix
from tik.marketdata.pension_tracks import EXPOSURE_GROUP, MAIN_GROUP, MIX_TOLERANCE

ZERO = Decimal(0)
HUNDRED = Decimal(100)
STOCKS_CODE = 4705
DESIGNATED_CODE = 4712
STOCK_EXPOSURE_CODE = 4751  # group 1000: stock exposure, % of the track's assets
# Where the extra exposure comes from, in order: mutual funds (a stock fund's units are the more
# direct source), cash, deposits, tradable government bonds, other assets. Never designated bonds,
# corporate bonds or loans.
EXPOSURE_SOURCES = (4709, 4708, 4706, 4701, 4710)

# code: (the class it counts as, label as the file words it)
MAIN_CLASSES: dict[int, tuple[AssetClass, str]] = {
    4701: (AssetClass.BONDS, 'אג"ח ממשלתי סחיר'),
    4703: (AssetClass.BONDS, 'אג"ח קונצרני סחיר'),
    4704: (AssetClass.BONDS, 'אג"ח קונצרני לא סחיר'),
    4712: (AssetClass.BONDS, 'אג"ח מיועדות'),  # guaranteed: counted apart too
    4705: (AssetClass.STOCKS, "מניות"),
    4708: (AssetClass.CASH, "מזומן"),
    4706: (AssetClass.CASH, "פיקדונות"),
    4707: (AssetClass.BONDS, "הלוואות"),
    4709: (AssetClass.UNCLASSIFIED, "קרנות נאמנות"),  # a mutual fund's own mix isn't known
    4710: (AssetClass.UNCLASSIFIED, "נכסים אחרים"),
}


@dataclass(frozen=True)
class TrackMix:
    """A track's mix for one month as percent points of its value, adding up to 100 (a shortfall
    inside the file's tolerance is unclassified; an excess, or stock exposure no source covers, is
    a negative `leverage`)."""

    month: date
    classes: dict[AssetClass, Decimal]
    leverage: Decimal  # zero or negative
    stocks: Decimal  # the stock share: the stock exposure when larger, else the stocks line
    designated: Decimal  # designated (guaranteed) bonds, part of the bonds


# Main class code -> percent points; the stock exposure (4751) may ride along, `build` sets it apart
Lines = dict[int, Decimal | None]


def load_mixes(session: Session, track_id: int) -> dict[date, Lines]:
    """The track's main-class lines by month (the first of it), with the stock exposure line
    (group 1000, code 4751) when the month has one."""
    out: dict[date, Lines] = {}
    exposure = (PensionTrackMix.group_code == EXPOSURE_GROUP) & (
        PensionTrackMix.code == STOCK_EXPOSURE_CODE
    )
    for row in session.scalars(
        select(PensionTrackMix).where(
            PensionTrackMix.track_id == track_id,
            (PensionTrackMix.group_code == MAIN_GROUP) | exposure,
        )
    ):
        out.setdefault(row.month, {})[row.code] = row.pct
    return out


def pick_month(months: list[date] | set[date], day: date) -> date | None:
    """The latest month on or before `day`, else the earliest after it."""
    before = [m for m in months if m <= day]
    if before:
        return max(before)
    return min(months, default=None)


def _class_of(code: int) -> AssetClass:
    return MAIN_CLASSES[code][0] if code in MAIN_CLASSES else AssetClass.UNCLASSIFIED


def build(month: date, lines: Lines) -> TrackMix | None:
    """The mix, or None when a main class has no share or they don't add up to 100% within the
    file's tolerance (then the balance stays unclassified)."""
    exposure = lines.get(STOCK_EXPOSURE_CODE)
    main = {c: p for c, p in lines.items() if c != STOCK_EXPOSURE_CODE}
    if not main or any(p is None for p in main.values()):
        return None
    pcts = {code: p for code, p in main.items() if p is not None}
    total = sum(pcts.values(), ZERO)
    if abs(total - HUNDRED) > MIX_TOLERANCE:
        return None
    # The stock exposure replaces the stocks line when it is at least as large (a smaller one is a
    # hedge: nowhere to say where it went). The extra moves from the sources in order, each down
    # to zero only and never past its class's total (a negative deposits line beside cash), so no
    # class turns negative; what no source covers is leverage.
    stocks = pcts.get(STOCKS_CODE, ZERO)
    shown = dict(pcts)
    if exposure is not None and exposure > 0 and exposure > stocks:
        left = exposure - stocks
        for code in EXPOSURE_SOURCES:
            in_class = sum((p for c, p in shown.items() if _class_of(c) is _class_of(code)), ZERO)
            take = max(ZERO, min(left, shown.get(code, ZERO), in_class))
            if take:
                shown[code] -= take
                left -= take
        shown[STOCKS_CODE] = stocks = exposure
        total += left
    classes: dict[AssetClass, Decimal] = {}
    for code, pct in shown.items():
        cls = _class_of(code)
        classes[cls] = classes.get(cls, ZERO) + pct
    rest = HUNDRED - total
    if rest > 0:
        classes[AssetClass.UNCLASSIFIED] = classes.get(AssetClass.UNCLASSIFIED, ZERO) + rest
    return TrackMix(
        month=month,
        classes={c: p for c, p in classes.items() if p != 0},
        leverage=min(rest, ZERO),
        stocks=stocks,
        designated=pcts.get(DESIGNATED_CODE, ZERO),
    )


def usable_on(mixes: dict[date, Lines], day: date) -> TrackMix | None:
    """The usable mix for `day`: the latest usable month on or before it, else the earliest
    usable one after (a month whose lines don't add up is skipped, not chosen)."""
    built = {m: mix for m, lines in mixes.items() if (mix := build(m, lines)) is not None}
    month = pick_month(set(built), day)
    return built[month] if month else None


def mix_on(session: Session, track_id: int, day: date) -> TrackMix | None:
    """The track's usable mix for `day` (see `usable_on`); None without one."""
    return usable_on(load_mixes(session, track_id), day)
