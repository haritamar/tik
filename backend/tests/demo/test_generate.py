from datetime import date, timedelta
from decimal import Decimal

import pytest

from tik.db.enums import Institution
from tik.demo.catalog import HOLDINGS, SP500, WORLD, Holding
from tik.demo.generate import generate
from tik.demo.ledger import Demo, Standins, Units
from tik.importers.base import ParseResult, ReportFile
from tik.importers.detect import parse_file
from tik.marketdata import maya, tase_history

TODAY = date(2026, 11, 18)
# Days the calendar makes awkward: the ends of months and years, a leap day, a Saturday, and around
# the days the yearly and quarterly reports come out.
DAYS = [
    date(2024, 2, 29),
    date(2024, 12, 31),
    date(2025, 1, 1),
    date(2026, 1, 4),  # a Sunday: the year has no row yet
    date(2025, 3, 1),
    date(2025, 3, 19),
    date(2025, 3, 20),
    date(2025, 4, 14),
    date(2025, 4, 15),
    TODAY,
]


def parsed(demo: Demo) -> dict[str, ParseResult]:
    return {f.name: parse_file(ReportFile(f.name, f.data), []) for f in demo.files}


@pytest.mark.parametrize("today", DAYS, ids=str)
def test_every_file_is_one_tik_reads(today: date) -> None:
    demo = generate(today, Standins())
    results = parsed(demo)
    assert {r.institution for r in results.values()} == {
        Institution.OTSAR,
        Institution.EXCELLENCE,
        Institution.SPARK,
        Institution.IBKR,
        Institution.KRAKEN,
        Institution.PHOENIX,
        Institution.CLAL,
    }
    assert {f.account for f in demo.files} == {a.key for a in demo.accounts}
    assert len({f.data for f in demo.files}) == len(demo.files)  # tik takes a file only once
    # Yearly pension reports start with the calendar year the five years start in.
    days = [t.value_date for r in results.values() for t in r.transactions]
    assert max(days) <= today
    assert timedelta(days=4 * 365) < today - min(days) < timedelta(days=6 * 366)
    for prices in (
        maya.parse(demo.fund_prices).prices,
        tase_history.parse(demo.bond_prices).prices,
    ):
        assert max(prices) <= today and len(prices) > 1000


def test_two_runs_on_a_day_write_the_same_bytes() -> None:
    assert generate(TODAY, Standins()) == generate(TODAY, Standins())


class SplitBook(Standins):
    """World shares are split 1:10 in the third year: prices fall to a tenth, units follow."""

    on = date(2024, 5, 1)

    def price(self, holding: Holding, day: date) -> Decimal:
        price = super().price(holding, day)
        return (
            (price / 10).quantize(Decimal("0.01")) if holding is WORLD and day >= self.on else price
        )

    def splits(self, holding: Holding) -> list[tuple[date, Decimal]]:
        return [(self.on, Decimal(10))] if holding is WORLD else []


def test_the_holdings_follow_a_split() -> None:
    def held(book: Standins) -> dict[str, Decimal]:
        name = f"otsar-holdings-{TODAY}.xlsx"
        return {h.security.key: h.quantity for h in parsed(generate(TODAY, book))[name].holdings}

    plain, split = held(Standins()), held(SplitBook())
    assert split[WORLD.key] == plain[WORLD.key] * 10
    assert split[SP500.key] == plain[SP500.key]


def test_units_keep_their_cost_through_a_split() -> None:
    units = Units(SplitBook())
    units.add(WORLD, date(2024, 4, 1), Decimal(4), Decimal(400))
    units.remove(WORLD, date(2024, 6, 1), Decimal(10))
    assert list(units.held(TODAY)) == [(WORLD, Decimal(30), Decimal(10))]
    assert units.on(SP500, TODAY) == 0
    [bonus] = units.bonuses(TODAY)
    assert (bonus.day, bonus.quantity) == (SplitBook.on, 36)
    assert list(units.bonuses(date(2024, 4, 30))) == []


def test_nothing_in_it_looks_like_a_real_account() -> None:
    """Account numbers are zeros and ones, and the only names are invented."""
    for result in parsed(generate(TODAY, Standins())).values():
        number = (result.external_account_no or "").lstrip("U")
        assert set(number) <= set("0-1239"), result.external_account_no
    assert len({h.key for h in HOLDINGS}) == len(HOLDINGS)
