"""Opening position at T, rolled back from an anchor snapshot at S, and rolled forward to check.

qty_open(sec) = qty_snapshot(sec) - Σ quantity(sec) over transactions in [T, S]
cash_open(ccy) = cash_S(ccy) - Σ amount_ccy(ccy) over [T, S]          (cash_model=inside only)

See docs/plan/07-anchoring-and-start-date.md, "Anchoring and start date". Pure functions over plain
rows.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

ZERO = Decimal(0)


@dataclass(frozen=True)
class Movement:
    """What a stored transaction does to positions and cash."""

    value_date: date
    security: int | None  # security id
    quantity: Decimal | None
    currency: str
    amount: Decimal


@dataclass
class Opening:
    start: date
    quantities: dict[int, Decimal]
    cash: dict[str, Decimal]
    problems: list[str] = field(default_factory=list)


def _in(m: Movement, start: date, end: date) -> bool:
    return start <= m.value_date <= end


def net_quantities(moves: Iterable[Movement]) -> dict[int, Decimal]:
    out: dict[int, Decimal] = defaultdict(Decimal)
    for m in moves:
        if m.security is not None and m.quantity:
            out[m.security] += m.quantity
    return dict(out)


def net_cash(moves: Iterable[Movement]) -> dict[str, Decimal]:
    out: dict[str, Decimal] = defaultdict(Decimal)
    for m in moves:
        out[m.currency] += m.amount
    return dict(out)


def roll_back(
    start: date,
    anchor: date,
    snapshot: Mapping[int, Decimal],
    moves: Iterable[Movement],
    cash_at_anchor: Mapping[str, Decimal] | None,
) -> Opening:
    """The position at the start of `start` (before that day's movements), from a snapshot taken
    at the end of `anchor`. Rolls back over [start, anchor] when the anchor is on or after the
    start, and forward over (anchor, start) when it is before."""
    moves = list(moves)
    if anchor >= start:
        window, sign = [m for m in moves if _in(m, start, anchor)], -1
    else:
        window, sign = [m for m in moves if anchor < m.value_date < start], 1
    moved = net_quantities(window)
    quantities = {
        sec: snapshot.get(sec, ZERO) + sign * moved.get(sec, ZERO) for sec in {*snapshot, *moved}
    }
    problems = [
        f"security {sec}: negative opening quantity (missing transactions or a parser bug)"
        for sec, q in sorted(quantities.items())
        if q < 0
    ]
    cash: dict[str, Decimal] = {}
    if cash_at_anchor is not None:
        flows = net_cash(window)
        cash = {
            ccy: cash_at_anchor.get(ccy, ZERO) + sign * flows.get(ccy, ZERO)
            for ccy in {*cash_at_anchor, *flows}
        }
    return Opening(start, {s: q for s, q in quantities.items() if q != 0}, cash, problems)


def roll_forward(opening: Opening, moves: Iterable[Movement], until: date) -> dict[int, Decimal]:
    """Positions at `until`: the opening plus every movement in [T, until]."""
    moved = net_quantities(m for m in moves if _in(m, opening.start, until))
    out = {
        s: opening.quantities.get(s, ZERO) + moved.get(s, ZERO)
        for s in {*opening.quantities, *moved}
    }
    return {s: q for s, q in out.items() if q != 0}


def quantity_gaps(
    expected: Mapping[int, Decimal], actual: Mapping[int, Decimal]
) -> dict[int, Decimal]:
    """Securities whose rolled quantity differs from a snapshot's: snapshot - rolled."""
    gaps = {s: expected.get(s, ZERO) - actual.get(s, ZERO) for s in {*expected, *actual}}
    return {s: g for s, g in gaps.items() if g != 0}
