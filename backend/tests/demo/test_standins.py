from datetime import date, timedelta
from decimal import Decimal

from tik.demo import standins
from tik.demo.catalog import FUND, HOLDINGS, INVENTED, check_digit_holds
from tik.demo.ledger import Standins
from tik.marketdata import fund_catalog
from tik.marketdata.catalog import catalog

DAY = date(2026, 3, 4)


def test_a_standin_depends_on_the_day_alone() -> None:
    for holding in HOLDINGS:
        prices = {holding.standin(DAY + timedelta(days=n)) for n in range(30)}
        assert holding.standin(DAY) in prices and all(p > 0 for p in prices)
        assert len(prices) > 1, holding.key
    assert standins.rate("USD", DAY) == standins.rate("USD", DAY)
    assert standins.rate("CHF", DAY) > 0  # one with no shape of its own


def test_a_rate_meets_the_first_stored_one() -> None:
    first = (DAY, Decimal("3.2100"))
    assert standins.rate("USD", DAY, first) == Decimal("3.2100")
    assert abs(standins.rate("USD", DAY - timedelta(days=1), first) - first[1]) < Decimal("0.05")


def test_the_index_stands_in_only_before_the_first_stored_month() -> None:
    months = ["2025-01", "2025-02", "2025-03", "2025-04"]
    assert set(standins.index_before({}, months)) == set(months)
    before = standins.index_before({"2025-03": Decimal("200.0")}, months)
    assert set(before) == {"2025-01", "2025-02"}
    assert all(abs(v - 200) < 3 for v in before.values())


def test_every_tase_number_is_real_but_the_invented_ones() -> None:
    for holding in HOLDINGS:
        if holding.tase and holding not in INVENTED:
            assert check_digit_holds(holding.key), holding.key
            assert holding.key in catalog() or fund_catalog.lookup(holding.key) is not None
    for holding in INVENTED:
        assert not check_digit_holds(holding.key)
        assert holding.key not in catalog() and fund_catalog.lookup(holding.key) is None


def test_standins_know_no_split() -> None:
    assert Standins().splits(FUND) == []


def test_a_foreign_funds_isin_is_listed_in_one_currency() -> None:
    """tik keeps an ISIN on one security, so the demo holds none that also trades in others, as
    Irish and Luxembourg funds do: it would take it from a real holding of another listing."""
    foreign = [h for h in HOLDINGS if h.symbol]
    assert foreign and all(h.key.startswith("US") for h in foreign)
