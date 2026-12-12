"""Transaction coverage per account: continuous segments, gaps, and the start date T.

See docs/plan/07-anchoring-and-start-date.md, "Anchoring and start date". Two import windows are
continuous when the next starts at most one day after the previous ends. The relevant segment is the
one ending closest to the anchor snapshot's date; T is its start (or a later date the user picked).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta

ONE_DAY = timedelta(days=1)


@dataclass(frozen=True, order=True)
class Window:
    start: date
    end: date


def segments(windows: Iterable[Window]) -> list[Window]:
    """Merge windows that overlap or touch (the next starts at most a day after the previous)."""
    merged: list[Window] = []
    for w in sorted(windows):
        if merged and w.start <= merged[-1].end + ONE_DAY:
            merged[-1] = Window(merged[-1].start, max(merged[-1].end, w.end))
        else:
            merged.append(w)
    return merged


@dataclass(frozen=True)
class Coverage:
    segments: list[Window]
    segment: Window | None  # the relevant one
    start: date | None  # T
    missing: list[Window] = field(default_factory=list)  # transactions missing before the anchor
    notes: list[str] = field(default_factory=list)


def coverage(
    windows: Iterable[Window],
    anchor: date | None,
    manual_start: date | None = None,
    opened: date | None = None,
) -> Coverage:
    """The segment to use, T, and every gap that breaks the chain from the anchor onward.

    Missing transactions are reported (and fail the account) when the anchor falls after the
    segment's end or before its start, and between any later segments: those hold newer
    transactions the account's value depends on.
    """
    segs = segments(windows)
    if not segs:
        return Coverage(segs, None, None, notes=["no transactions imported"])
    if anchor is None:
        segment = segs[-1]
    else:
        # Closest end to the anchor; on a tie, the later segment.
        segment = min(segs, key=lambda s: (abs((s.end - anchor).days), -s.end.toordinal()))
    notes: list[str] = []
    missing: list[Window] = []
    if anchor is not None and anchor > segment.end:
        missing.append(Window(segment.end + ONE_DAY, anchor))
    if anchor is not None and anchor + ONE_DAY < segment.start:  # the day before is contiguous
        missing.append(Window(anchor + ONE_DAY, segment.start - ONE_DAY))
    later = [s for s in segs if s.start > segment.end]
    previous = segment
    for s in later:
        missing.append(Window(previous.end + ONE_DAY, s.start - ONE_DAY))
        previous = s
    start = segment.start
    if opened is not None and segment.start < opened <= segment.end:
        # The account opened inside its first report's period (IBKR's 365 days): its history
        # starts on its opening day, not the period's (health fails a row dated before it).
        start = opened
    if manual_start is not None:
        if manual_start < segment.start:
            notes.append("the chosen start date is before the covered period; using its start")
        elif manual_start > segment.end:
            notes.append("the chosen start date is after the covered period; using its start")
        else:
            start = manual_start
    return Coverage(segs, segment, start, missing, notes)
