"""An estimate from sales of similar homes, worked out by hand. Invented figures."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from tik.analytics.comparable_sales import Comparison, Part, Sale, SaleCheck, compare, percentile
from tik.analytics.property_value import Entered, Figure, Home, ValueBasis
from tik.db.enums import PropertyValueKind as Kind

TODAY = date(2022, 12, 1)
BOUGHT = Entered(date(2020, 1, 15), D(1000000), Kind.PURCHASE)
INDEX = (
    Figure(date(2021, 12, 31), D(200), ValueBasis.DISTRICT_INDEX),
    Figure(date(2022, 6, 30), D(210), ValueBasis.DISTRICT_INDEX),
)
NOW = date(2022, 11, 1)  # after the newest figure: nothing to bring
THREE = [
    Sale(NOW, D(100), D(2_000_000)),  # 20,000 per m2
    Sale(NOW, D(50), D(1_100_000)),  # 22,000
    Sale(NOW, D(80), D(1_920_000)),  # 24,000
]


def home(figures: tuple[Figure, ...] = INDEX, currency: str = "ILS") -> Home:
    return Home(currency, "IL", False, (BOUGHT,), figures, has_series=True)


def found(*sales: Sale, of: Home | None = None) -> Comparison:
    return compare(of or home(), D(70), sales, TODAY, TODAY)


def asked(c: Comparison) -> list[tuple[SaleCheck, int, int | None]]:
    return [(x.code, x.sale, x.other) for x in c.checks]


def test_the_median_price_per_sqm_times_the_homes_own_area() -> None:
    c = found(*THREE)
    assert c.amount == D(22_000 * 70)
    assert (c.low, c.high) == (D(1_463_000), D(1_617_000))  # halfway is 4.5%: 5% at least
    assert (c.basis, c.index_day) == (ValueBasis.DISTRICT_INDEX, date(2022, 6, 30))
    assert c.checks == ()


def test_a_sale_of_the_same_home_is_asked_about_and_changes_no_figure() -> None:
    near = [replace(s, land_parcel=p) for s, p in zip(
        THREE, ("10001-20-3", "10001-20-4", "10001-20"), strict=True)]  # fmt: skip
    plain = found(*near)
    assert plain.checks == ()
    c = compare(home(), D(70), near, TODAY, TODAY, "10001-20-3")
    assert asked(c) == [(SaleCheck.OWN_HOME, 0, None)] and c.checks[0].asks
    assert replace(c, checks=()) == plain
    # A property with no sub-parcel: any home on the parcel, so nothing is asked.
    assert compare(home(), D(70), near, TODAY, TODAY, "10001-20").checks == ()


def test_four_sales_have_their_median_between_the_middle_two() -> None:
    c = found(*THREE, Sale(NOW, D(100), D(2_600_000)))  # 26,000
    assert (c.low, c.amount, c.high) == (D(21_500 * 70), D(23_000 * 70), D(24_500 * 70))


def test_the_index_brings_each_price_to_the_day() -> None:
    early = [replace(s, day=date(2022, 1, 10)) for s in THREE]
    c = found(*early)
    assert c.amount == D(22_000 * 70) * D(210) / D(200)
    assert [b.price for b in c.sales] == [D(2_100_000), D(1_155_000), D(2_016_000)]
    assert c.sales[0].whole == D(2_000_000)
    # An estimate corrected for an earlier day is brought back to it.
    back = compare(home(), D(70), THREE, date(2022, 1, 10), TODAY)
    assert back.amount == (D(22_000 * 70) * D(200) / D(210)).quantize(D("0.01"))


@pytest.mark.parametrize(("chosen", "basis"), [
    (True, ValueBasis.AWAITING_INDEX), (False, ValueBasis.FLAT)])  # fmt: skip
def test_without_an_index_prices_stay_as_they_were(chosen: bool, basis: ValueBasis) -> None:
    c = found(*THREE, of=replace(home(()), has_series=chosen))
    assert (c.amount, c.basis, c.index_day) == (D(22_000 * 70), basis, None)


def test_fewer_than_three_sales_make_no_estimate() -> None:
    c = found(*THREE[:2])
    assert (c.amount, c.low, c.high) == (None, None, None)
    assert len(c.sales) == 2 and c.checks == ()


def test_a_part_is_brought_to_the_whole_home_and_not_asked_about() -> None:
    half = Sale(NOW, D(100), D(1_100_000), share=D("0.5"))
    c = found(*THREE, half)
    assert (c.sales[3].whole, c.sales[3].per_sqm) == (D(2_200_000), D(22_000))
    assert c.amount == D(22_000 * 70)
    assert asked(c) == [(SaleCheck.PART, 3, None)]
    assert not c.checks[0].asks and c.checks[0].key == "part:3"


def test_a_part_entered_as_a_whole_is_far_below_the_others() -> None:
    c = found(*THREE, Sale(NOW, D(100), D(1_100_000)))
    assert asked(c) == [(SaleCheck.FAR_BELOW, 3, None)] and c.checks[0].asks
    assert len(c.sales) == 4  # asked about, and still counted
    assert c.amount == D(21_000 * 70)


def test_a_price_far_above_the_others() -> None:
    dear = Sale(NOW, D(100), D(4_000_000))
    assert asked(found(*THREE, dear)) == [(SaleCheck.FAR_ABOVE, 3, None)]
    at_most = Sale(NOW, D(100), D(3_300_000))  # 33,000: one and a half times 22,000
    same = [Sale(NOW, D(a), D(22_000 * a)) for a in (60, 70, 80)]
    assert asked(found(*same, at_most)) == []


def test_the_same_sale_twice() -> None:
    again = replace(THREE[0])
    assert asked(found(*THREE, again)) == [(SaleCheck.SAME_SALE, 3, 0)]
    fifth, sixth = replace(THREE[0], floor=5), replace(THREE[0], floor=6)
    assert asked(found(*THREE[1:], fifth, sixth)) == []  # two homes of one building
    assert asked(found(*THREE[1:], fifth, again)) == [(SaleCheck.SAME_SALE, 3, 2)]


def test_a_date_in_the_future() -> None:
    later = replace(THREE[0], day=date(2022, 12, 2), area_sqm=D(90))
    assert asked(found(*THREE, later)) == [(SaleCheck.FUTURE, 3, None)]
    assert asked(found(*THREE, replace(later, day=TODAY))) == []


def test_a_price_that_looks_like_a_price_per_sqm() -> None:
    per_sqm = Sale(NOW, D(100), D(21_000))
    # It isn't asked about twice, and doesn't make the others look far.
    assert asked(found(*THREE, per_sqm)) == [(SaleCheck.PER_SQM, 3, None)]
    assert [x[0] for x in asked(found(*[per_sqm] * 3))].count(SaleCheck.PER_SQM) == 3
    # A small part of a home is cheap, and the whole isn't.
    tenth = Sale(NOW, D(100), D(190_000), share=D("0.1"))
    assert asked(found(*THREE, tenth)) == [(SaleCheck.PART, 3, None)]
    cheap = Sale(NOW, D(100), D(150_000))
    abroad = found(
        *[replace(cheap, area_sqm=D(a)) for a in (90, 100, 105)], of=home(currency="USD")
    )
    assert asked(abroad) == []


def test_sales_that_agree_are_no_surer_than_an_appraisal() -> None:
    c = found(*[Sale(NOW, D(a), D(20_000 * a)) for a in (60, 70, 80)])
    assert (c.low, c.amount, c.high) == (D(1_330_000), D(1_400_000), D(1_470_000))


def test_two_parts_of_one_home_are_asked_about() -> None:
    half = Sale(NOW, D(100), D(1_100_000), share=D("0.5"))
    part = (SaleCheck.PART, 3, None), (SaleCheck.SAME_HOME, 4, 3), (SaleCheck.PART, 4, None)
    assert asked(found(*THREE, half, replace(half, price=D(1_000_000)))) == [*part]
    assert asked(found(*THREE, half, half)) == [*part]  # not "the same sale twice"
    rest = replace(half, share=D("0.6"), price=D(1_300_000))  # more than one home together
    assert SaleCheck.SAME_HOME not in [x[0] for x in asked(found(*THREE, half, rest))]
    above = replace(half, floor=2)
    assert SaleCheck.SAME_HOME not in [
        x[0] for x in asked(found(*THREE, replace(half, floor=1), above))
    ]


def test_percentiles() -> None:
    assert percentile([D(5)], D("0.75")) == D(5)
    assert percentile([D(4), D(1), D(3), D(2)], D("0.25")) == D("1.75")


def test_parts_sold_at_very_different_prices() -> None:
    def joined(*prices: int) -> Sale:
        parts = tuple(Part(D(p), D("0.5")) for p in prices)
        return Sale(NOW, D(80), D(sum(prices)), parts=parts)

    [uneven] = found(*THREE, joined(1_100_000, 600_000)).checks
    assert (uneven.code, uneven.sale, uneven.asks) == (SaleCheck.UNEVEN, 3, True)
    assert (uneven.low, uneven.high) == (D(1_200_000), D(2_200_000))  # the whole home by each
    assert asked(found(*THREE, joined(1_020_000, 680_000))) == []  # one and a half times at most
    assert asked(found(*THREE, joined(1_700_000, 0))) == [(SaleCheck.UNEVEN, 3, None)]


def test_a_home_far_larger_or_smaller_than_the_propertys() -> None:
    for area, far in ((105, False), (106, True), (47, False), (46, True)):
        said = asked(found(*THREE, Sale(NOW, D(area), D(22_000 * area))))
        assert said == ([(SaleCheck.AREA, 3, None)] if far else []), area


def test_a_sale_the_tax_authority_valued_otherwise() -> None:
    c = found(*THREE[:2], replace(THREE[2], sale_value=D(2_000_000)))
    assert asked(c) == [(SaleCheck.VALUE, 2, None)] and not c.checks[0].asks
    assert c.amount == D(22_000 * 70)  # the declared price counts
    assert asked(found(*THREE[:2], replace(THREE[2], sale_value=THREE[2].price))) == []
