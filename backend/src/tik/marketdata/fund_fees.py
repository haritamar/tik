"""A fund's fee history from Maya's price files (`fund_fees`), run-length with the covered range.
Nothing reads it yet. Percent points as Decimal; an empty cell is unknown (None), never 0, and
never overwrites a stored figure."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.db.enums import FeeSource
from tik.db.models import FundFee, Security
from tik.marketdata.maya import FeeTriple, MayaError


@dataclass(frozen=True)
class FeeRun:
    date_from: date
    date_to: date  # the last day a file covered: never read past it
    fees: FeeTriple


def runs_of(fees: dict[date, FeeTriple]) -> list[FeeRun]:
    """One run per stretch of the file's days (in date order) with the same fee triple."""
    out: list[FeeRun] = []
    for day in sorted(fees):
        if out and out[-1].fees == fees[day]:
            out[-1] = FeeRun(out[-1].date_from, day, fees[day])
        else:
            out.append(FeeRun(day, day, fees[day]))
    return out


def _stored(session: Session, security_id: int, source: FeeSource) -> list[FeeRun]:
    rows = session.scalars(
        select(FundFee).where(FundFee.security_id == security_id, FundFee.source == source)
    )
    runs = [
        FeeRun(r.date_from, r.date_to, (r.mgmt_fee_pct, r.trustee_fee_pct, r.load_pct))
        for r in rows
    ]
    return sorted(runs, key=lambda r: r.date_from)


ONE_DAY = timedelta(days=1)


def _covering(runs: list[FeeRun], day: date) -> FeeRun | None:
    return next((r for r in runs if r.date_from <= day <= r.date_to), None)


def _cell(old: Decimal | None, new: Decimal | None) -> tuple[Decimal | None, bool]:
    """One fee cell of a day both the stored history and the file cover: the figure either has
    (the stored one wins a blank), and whether the two figures disagree. A blank is not a
    disagreement: only cells both have filled are compared."""
    if old is None:
        return new, False
    return old, new is not None and new != old


def _combine(old: FeeRun | None, new: FeeRun | None) -> tuple[FeeTriple, bool]:
    if old is None or new is None:
        return (old or new).fees, False  # type: ignore[union-attr]
    cells = [_cell(o, n) for o, n in zip(old.fees, new.fees, strict=True)]
    triple: FeeTriple = (cells[0][0], cells[1][0], cells[2][0])
    return triple, any(differ for _, differ in cells)


def _combined(old: list[FeeRun], new: list[FeeRun]) -> tuple[list[FeeRun], date | None]:
    """The stored runs and the file's runs as one history, cell by cell (a blank never replaces a
    stored figure and is never filled from a neighbour), and the first day where both have a
    figure and the figures differ. Cut at every run boundary; neighbouring pieces with the same
    fees join when one input run covers both (a touching pair stays two: the days between them
    weren't seen)."""
    every = [*old, *new]
    points = sorted({r.date_from for r in every} | {r.date_to + ONE_DAY for r in every})
    pieces: list[FeeRun] = []
    first: date | None = None
    for start, after in pairwise(points):
        o, n = _covering(old, start), _covering(new, start)
        if o is None and n is None:
            continue
        fees, differ = _combine(o, n)
        if differ and first is None:
            first = start
        piece = FeeRun(start, after - ONE_DAY, fees)
        last = pieces[-1] if pieces else None
        if (
            last is not None
            and last.fees == fees
            and any(r.date_from <= last.date_to and r.date_to >= start for r in every)
        ):
            pieces[-1] = FeeRun(last.date_from, piece.date_to, fees)
        else:
            pieces.append(piece)
    return pieces, first


def _mismatch(security: Security, day: date) -> MayaError:
    return MayaError(
        f"the fees of {security.name} in this file differ from the fees already stored for "
        f"{day:%d/%m/%Y}",
        "fee_mismatch",
        security_id=security.id,
        name=security.name,
        day=day.isoformat(),
    )


def check_fee_history(session: Session, security: Security, fees: dict[date, FeeTriple]) -> None:
    """Raises MayaError when the file's fees differ from the stored history where they overlap
    (a blank cell is no disagreement)."""
    _, day = _combined(_stored(session, security.id, FeeSource.MAYA_FILE), runs_of(fees))
    if day is not None:
        raise _mismatch(security, day)


def store_fee_history(session: Session, security: Security, fees: dict[date, FeeTriple]) -> int:
    """Merge the file's fee runs into the stored history (a newer file extends it, an older one
    fills earlier days). Raises MayaError on a disagreement; stores nothing then. Returns the
    number of stored rows that changed (0 when the file adds nothing)."""
    old = _stored(session, security.id, FeeSource.MAYA_FILE)
    merged, day = _combined(old, runs_of(fees))
    if day is not None:
        raise _mismatch(security, day)
    if merged == old:
        return 0
    session.execute(
        delete(FundFee).where(
            FundFee.security_id == security.id, FundFee.source == FeeSource.MAYA_FILE
        )
    )
    session.flush()
    for run in merged:
        session.add(
            FundFee(
                security_id=security.id,
                source=FeeSource.MAYA_FILE,
                date_from=run.date_from,
                date_to=run.date_to,
                mgmt_fee_pct=run.fees[0],
                trustee_fee_pct=run.fees[1],
                load_pct=run.fees[2],
            )
        )
    session.flush()
    return len(set(merged) ^ set(old))
