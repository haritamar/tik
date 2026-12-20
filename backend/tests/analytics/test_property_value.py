"""What a property is worth on a day, worked out by hand. Invented values and index figures."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

from tik.analytics.property_value import (
    Entered,
    Figure,
    Home,
    ValueBasis,
    index_figures,
)
from tik.db.enums import PropertyValueKind as Kind
from tik.marketdata.house_index import NATIONAL

BOUGHT = Entered(date(2020, 1, 15), D(1000000), Kind.PURCHASE)
INDEX = tuple(
    Figure(day, D(value), ValueBasis.DISTRICT_INDEX)
    for day, value in [
        (date(2019, 12, 31), "200"),
        (date(2020, 6, 30), "210"),
        (date(2021, 6, 30), "230"),
        (date(2022, 6, 30), "250"),
    ]
)


def home(*entered: Entered, figures: tuple[Figure, ...] = INDEX, **renovations: int) -> Home:
    added = {date.fromisoformat(day[1:].replace("_", "-")): D(v) for day, v in renovations.items()}
    return Home("ILS", "IL", False, entered or (BOUGHT,), figures, added)


def test_the_index_carries_the_price_in_steps() -> None:
    h = home()
    assert h.start == date(2020, 1, 15) and h.has_purchase
    assert h.value(date(2020, 1, 14)) == 0 and h.estimate(date(2020, 1, 14)) is None
    assert h.value(date(2020, 1, 15)) == D(1000000)
    assert h.value(date(2020, 6, 29)) == D(1000000)  # the latest figure, never between two
    assert h.value(date(2020, 6, 30)) == D(1050000)  # x 210 / 200
    assert h.value(date(2021, 12, 1)) == D(1150000)  # x 230 / 200
    assert h.value(date(2030, 1, 1)) == D(1250000)  # the last figure holds until a newer one
    found = h.estimate(date(2021, 12, 1))
    assert found is not None
    assert found.basis is ValueBasis.DISTRICT_INDEX and found.index_day == date(2021, 6, 30)
    assert found.checked == BOUGHT


def test_without_an_index_the_value_stays_flat() -> None:
    h = home(figures=())
    assert h.value(date(2020, 1, 15)) == h.value(date(2035, 1, 1)) == D(1000000)
    found = h.estimate(date(2022, 1, 15))
    assert found is not None
    assert (found.basis, found.index_day) == (ValueBasis.FLAT, None)
    # 5%, and 3% more for each of the two years since.
    assert (found.low, found.high) == (D(890000), D(1110000))


def test_an_entered_value_wins_on_its_date_and_is_carried_from_there() -> None:
    appraised = Entered(date(2021, 1, 1), D(1200000), Kind.APPRAISAL)
    h = home(BOUGHT, appraised)
    assert h.value(date(2020, 12, 31)) == D(1050000)
    assert h.value(date(2021, 1, 1)) == D(1200000)
    # 1,200,000 x 230 / 210, to the cent.
    assert h.value(date(2021, 6, 30)) == D("1314285.71")
    on_it, later = h.estimate(date(2021, 1, 1)), h.estimate(date(2022, 7, 1))
    assert on_it is not None and later is not None
    assert (on_it.basis, on_it.index_day) == (ValueBasis.ENTERED, None)
    assert later.checked == appraised


def test_two_values_of_one_day() -> None:
    day = BOUGHT.day
    tax = Entered(day, D(800000), Kind.TAX_ASSESSMENT)
    seen = Entered(day, D(1100000), Kind.APPRAISAL)
    assert home(tax, seen, BOUGHT).value(day) == D(1000000)  # the price paid
    assert home(tax, seen).value(day) == D(1100000)


def test_a_renovation_adds_its_cost_that_day_and_grows_with_the_index_after() -> None:
    h = home(_2020_08_01=100000)
    assert h.value(date(2020, 7, 31)) == D(1050000)
    assert h.value(date(2020, 8, 1)) == D(1150000)
    assert h.value(date(2021, 6, 30)) == D("1259523.81")  # 1,150,000 x 230 / 210


def test_a_renovation_on_the_day_of_an_entered_value() -> None:
    day = date(2020, 8, 1)
    seen = Entered(day, D(1300000), Kind.APPRAISAL)
    assert home(BOUGHT, seen, _2020_08_01=100000).value(day) == D(1300000)  # it holds it already
    assert home(_2020_01_15=100000).value(BOUGHT.day) == D(1100000)  # a price never does


def test_a_value_before_the_first_figure_is_flat_up_to_it() -> None:
    early = Entered(date(2010, 1, 1), D(500000), Kind.KNOWN_VALUE)
    h = home(early)
    assert not h.has_purchase
    found = h.estimate(date(2015, 1, 1))
    assert found is not None and (found.value, found.basis) == (D(500000), ValueBasis.FLAT)
    assert h.value(date(2019, 12, 31)) == D(500000)
    assert h.value(date(2020, 6, 30)) == D(525000)


def test_the_range_widens_by_the_year_up_to_a_quarter() -> None:
    h = home()

    def band(day: date) -> D:
        found = h.estimate(day)
        assert found is not None
        assert found.high - found.value == found.value - found.low
        return (found.high - found.value) / found.value

    assert band(date(2020, 1, 15)) == D("0.05")
    assert band(date(2021, 1, 14)) == D("0.05")
    assert band(date(2021, 1, 15)) == D("0.06")
    assert band(date(2039, 1, 15)) == D("0.24")
    assert band(date(2060, 1, 15)) == D("0.25")


def test_the_national_index_comes_before_a_districts_first_figure() -> None:
    national = {date(2017, 8, 31): D(90), date(2017, 10, 31): D(100), date(2018, 1, 31): D(104)}
    district = {date(2017, 10, 31): D(100), date(2018, 1, 31): D(110)}
    figures = index_figures("cbs:60400", {NATIONAL: national, "cbs:60400": district})
    assert [(f.day, f.value, f.basis) for f in figures] == [
        (date(2017, 8, 31), D(90), ValueBasis.NATIONAL_INDEX),
        (date(2017, 10, 31), D(100), ValueBasis.DISTRICT_INDEX),
        (date(2018, 1, 31), D(110), ValueBasis.DISTRICT_INDEX),
    ]
    old = Entered(date(2017, 9, 1), D(900000), Kind.PURCHASE)
    h = home(old, figures=tuple(figures))
    assert h.value(date(2018, 1, 31)) == D(1100000)  # 90 -> 100 -> 110
    before, after = h.estimate(date(2017, 9, 5)), h.estimate(date(2018, 2, 5))
    assert before is not None and before.basis is ValueBasis.NATIONAL_INDEX
    assert after is not None and after.basis is ValueBasis.DISTRICT_INDEX


def test_two_bases_are_joined_by_their_ratio() -> None:
    national = {date(2017, 8, 31): D(450), date(2017, 10, 31): D(500)}
    district = {date(2017, 10, 31): D(100)}
    figures = index_figures("cbs:60400", {NATIONAL: national, "cbs:60400": district})
    assert [f.value for f in figures] == [D(90), D(100)]


def test_which_series_is_used() -> None:
    day = date(2020, 1, 31)
    stored = {NATIONAL: {day: D(100)}, "fhfa:19100": {day: D(7)}}
    assert index_figures(None, stored) == []
    # Nothing of the district is stored yet: the national one carries it.
    for series in (NATIONAL, "cbs:60400"):
        assert index_figures(series, stored) == [Figure(day, D(100), ValueBasis.NATIONAL_INDEX)]
    assert index_figures("fhfa:19100", stored) == [Figure(day, D(7), ValueBasis.AREA_INDEX)]
    # A district alone starts at its own first figure.
    alone = index_figures("cbs:60400", {"cbs:60400": {day: D(3)}})
    assert alone == [Figure(day, D(3), ValueBasis.DISTRICT_INDEX)]


def test_an_estimate_from_sales_has_its_own_range() -> None:
    day = date(2022, 6, 30)
    sold = Entered(day, D(1000000), Kind.COMPARABLE_SALES, low=D(900000), high=D(1200000))
    h = home(BOUGHT, sold)

    def found(day: date) -> tuple[D, D]:
        e = h.estimate(day)
        assert e is not None
        return e.low, e.high

    assert found(day) == (D(900000), D(1200000))
    assert found(date(2024, 6, 30)) == (D(880000), D(1220000))  # a point more for each year
    assert found(date(2032, 6, 30)) == (D(800000), D(1250000))  # a quarter at most
    wide = home(
        BOUGHT, Entered(day, D(1000000), Kind.COMPARABLE_SALES, False, D(600000), D(1010000))
    )
    later = wide.estimate(date(2024, 6, 30))
    assert later is not None and (later.low, later.high) == (D(600000), D(1030000))
    # An amount changed by a release that doesn't know the range.
    stale = home(
        BOUGHT, Entered(day, D(1000000), Kind.COMPARABLE_SALES, False, D(600000), D(900000))
    )
    usual = stale.estimate(day)
    assert usual is not None and (usual.low, usual.high) == (D(950000), D(1050000))
