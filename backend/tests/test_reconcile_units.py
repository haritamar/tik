"""Coverage, roll back / forward and running-balance chains: pure units."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

from tik.reconcile.chains import Step, check_chain
from tik.reconcile.coverage import Window, coverage, segments
from tik.reconcile.rollback import Movement, quantity_gaps, roll_back, roll_forward


def d(day: int, month: int = 1) -> date:
    return date(2025, month, day)


def test_segments_merge_overlapping_and_touching_windows() -> None:
    windows = [Window(d(1), d(10)), Window(d(11), d(20)), Window(d(5), d(8)), Window(d(25), d(31))]
    assert segments(windows) == [Window(d(1), d(20)), Window(d(25), d(31))]
    assert segments([]) == []


def test_coverage_picks_the_segment_closest_to_the_anchor() -> None:
    windows = [Window(d(1), d(10)), Window(d(1, 3), d(31, 3))]
    cov = coverage(windows, anchor=d(31, 3))
    assert (cov.segment, cov.start, cov.missing) == (Window(d(1, 3), d(31, 3)), d(1, 3), [])


def test_coverage_reports_the_gap_before_the_anchor() -> None:
    cov = coverage([Window(d(1), d(29))], anchor=d(31))
    assert cov.missing == [Window(d(30), d(31))]


def test_coverage_without_anchor_or_windows() -> None:
    assert coverage([Window(d(1), d(5)), Window(d(10), d(12))], anchor=None).start == d(10)
    empty = coverage([], anchor=d(1))
    assert empty.start is None and empty.notes == ["no transactions imported"]


def test_coverage_starts_on_the_opening_day_inside_its_segment() -> None:
    windows = [Window(d(1), d(31))]
    assert coverage(windows, d(31), opened=d(10)).start == d(10)
    assert coverage(windows, d(31), opened=date(2024, 12, 1)).start == d(1)  # before: ignored
    assert coverage(windows, d(31), opened=d(1, 2)).start == d(1)  # after its end: ignored
    assert coverage(windows, d(31), manual_start=d(20), opened=d(10)).start == d(20)
    out_of_range = coverage(windows, d(31), manual_start=d(1, 3), opened=d(10))
    assert out_of_range.start == d(10) and out_of_range.notes  # falls back to the opening day


def test_coverage_manual_start_and_old_anchor() -> None:
    windows = [Window(d(1), d(31))]
    assert coverage(windows, d(31), manual_start=d(10)).start == d(10)
    before = coverage(windows, d(31), manual_start=date(2024, 12, 1))
    after = coverage(windows, d(31), manual_start=d(1, 2))
    assert before.start == after.start == d(1)
    assert "before the covered period" in before.notes[0]
    assert "after the covered period" in after.notes[0]
    # A holdings report older than the transactions: the days in between are missing.
    assert coverage([Window(d(5), d(31))], d(1)).missing == [Window(d(2), d(4))]


def test_coverage_reports_gaps_in_later_segments() -> None:
    cov = coverage([Window(d(1), d(31)), Window(d(1, 3), d(31, 3))], anchor=d(31))
    assert cov.segment == Window(d(1), d(31))
    assert cov.missing == [Window(d(1, 2), d(28, 2))]  # February breaks the chain onward


def m(day: int, security: int | None, qty: str | None, amount: str, ccy: str = "ILS") -> Movement:
    return Movement(d(day), security, None if qty is None else D(qty), ccy, D(amount))


MOVES = [
    m(2, 1, "10", "-100"),
    m(5, None, None, "500"),
    m(9, 1, "-4", "44", "USD"),
    m(20, 2, "3", "-30"),  # after the anchor: ignored by the roll back
]


def test_roll_back_quantities_and_cash() -> None:
    opening = roll_back(d(1), d(10), {1: D(16)}, MOVES, {"ILS": D(1000), "USD": D(44)})
    assert opening.quantities == {1: D(10)}
    assert opening.cash == {"ILS": D(600), "USD": D(0)}
    assert opening.problems == []


def test_roll_back_without_cash_and_negative_opening() -> None:
    opening = roll_back(d(1), d(10), {1: D(2)}, MOVES, None)
    assert opening.cash == {}
    assert opening.quantities == {1: D(-4)}
    assert "negative opening quantity" in opening.problems[0]


def test_roll_forward_and_gaps() -> None:
    opening = roll_back(d(1), d(10), {1: D(16)}, MOVES, None)
    assert roll_forward(opening, MOVES, d(31)) == {1: D(16), 2: D(3)}
    assert quantity_gaps({1: D(16), 2: D(2)}, {1: D(16), 2: D(3)}) == {2: D(-1)}
    assert quantity_gaps({1: D(1)}, {1: D(1)}) == {}


def s(day: int, delta: str, balance: str) -> Step:
    return Step(d(day), D(delta), D(balance))


def test_chain_holds_and_yields_opening_and_closing() -> None:
    result = check_chain([s(1, "10", "110"), s(2, "-5", "105")])
    assert (result.ok, result.opening, result.closing) == (True, D(100), D(105))
    assert check_chain([]).ok


def test_chain_finds_a_same_day_order() -> None:
    # From 100 the real order is +10 (110) then -5 (105); the file lists the -5 row first.
    steps = [s(1, "-5", "105"), s(1, "10", "110"), s(2, "1", "106")]
    result = check_chain(steps)
    assert (result.ok, result.opening, result.closing) == (True, D(100), D(106))


def test_chain_break_is_reported_with_its_day() -> None:
    result = check_chain([s(1, "10", "110"), s(3, "-5", "100")])
    assert not result.ok and result.broken_on == d(3)


def test_chain_with_many_rows_in_a_day_keeps_the_listed_order() -> None:
    ok = [s(1, "1", str(101 + i)) for i in range(10)]
    assert check_chain(ok).closing == D(110)
    broken = [*ok[:5], s(1, "1", "999"), *ok[6:]]
    assert not check_chain(broken).ok


def test_roll_forward_to_a_later_start() -> None:
    """A snapshot before T: the opening is the snapshot plus movements strictly between."""
    opening = roll_back(d(10), d(1), {1: D(5)}, [m(1, 1, "99", "0"), *MOVES], {"ILS": D(0)})
    # Day-1 movement is already in the snapshot; days 2..9 add +10 and -4; day 10 is T's own.
    assert opening.quantities == {1: D(11)}
    assert opening.cash == {"ILS": D(400), "USD": D(44)}


def test_holdings_the_day_before_coverage_is_contiguous() -> None:
    assert coverage([Window(d(1), d(31))], anchor=date(2024, 12, 31)).missing == []
