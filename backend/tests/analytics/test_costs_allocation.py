"""Costs per account and year, and allocation, against hand-computed values. Invented values."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics.allocation import Allocation, Holding, allocation
from tik.analytics.costs import (
    Costs,
    a_year_earlier,
    account_costs,
    average_value,
    costs_in,
    same_day,
    scope_costs,
    windows,
)
from tik.analytics.flows import AccountData
from tik.analytics.market import Market
from tik.api.routes import analytics
from tik.db.enums import AccountKind, FxSource, Institution, TransactionType
from tik.db.models import Account, FxRate, Security
from tik.ingest.staging import ImportService

from ..synthetic import make_synthetic as ms
from .helpers import END, JUNE_30, PRICES, REMAP, YEAR, Book, load


def test_otsar_costs(session: Session, otsar: Account) -> None:
    (year,) = account_costs(
        AccountData.load(session, otsar), Market(session, otsar.portfolio_id), JUNE_30
    )
    assert (year.year, year.start, year.end) == (2025, date(2025, 1, 1), JUNE_30)
    # Commissions: the 05/01 buy's 5 and the 15/04 transfer's 25. Fee rows: 7.50 (not its
    # 1.28 tax), 10 and 7.50.
    assert (year.trading, year.account_fees, year.crypto) == (D(30), D(25), D(0))
    # Month-end prices are estimated between the trades and the report.
    assert year.average_value is not None and year.share is not None


def test_costs_share_of_average_value(session: Session) -> None:
    b = Book(session)
    x = b.security("1100001", PRICES)
    b.add(b.account, x, date(2024, 6, 10), TransactionType.BUY, "10", "-1006", "6")
    b.add(b.account, x, date(2025, 3, 1), TransactionType.BUY, "10", "-1300")
    b.add(b.account, None, date(2025, 3, 31), TransactionType.FEE_MGMT, None, "-12")
    b.add(b.account, None, date(2025, 4, 30), TransactionType.FEE_OTHER, None, "2")  # a refund
    first, second = account_costs(b.loaded()[0], Market(session, b.portfolio.id), END)
    assert (first.trading, first.account_fees, first.total) == (D(6), D(0), D(6))
    # Month ends of 2024: January-May 0, June-November 1,000, December 1,200.
    assert first.average_value == D(7200) / 12
    assert first.share == pytest.approx(6 / 600)
    assert (second.trading, second.account_fees) == (D(0), D(10))
    # 31/01 and 28/02: 1,200; 31/03-31/05: 2,600; 30/06: 2,340.
    assert second.average_value == D(12540) / 6
    assert second.end == END
    assert account_costs(b.loaded()[0], Market(session, b.portfolio.id), date(2023, 12, 31)) == []


def costs_book(session: Session) -> Book:
    b = Book(session)
    x = b.security("1100001", PRICES)
    b.add(b.account, x, date(2024, 6, 10), TransactionType.BUY, "10", "-1006", "6")
    b.add(b.account, x, date(2025, 3, 1), TransactionType.BUY, "10", "-1300")
    b.add(b.account, None, date(2025, 3, 31), TransactionType.FEE_MGMT, None, "-12")
    b.add(b.account, None, date(2025, 4, 30), TransactionType.FEE_OTHER, None, "2")  # a refund
    return b


def test_scope_costs_and_their_pace(session: Session) -> None:
    b = costs_book(session)
    market, loaded = Market(session, b.portfolio.id), b.loaded()
    found = scope_costs(loaded, market, date(2025, 1, 1), END)
    assert found == Costs(date(2025, 1, 1), END, D(0), D(10), D(0))
    # 10 over the 181 days to 30/06, at that rate for 365 days.
    assert found.days == 181 and found.pace() == D(10) * 365 / 181
    assert Costs(date(2024, 1, 1), date(2024, 1, 31), D(31)).pace() == 366  # a leap year
    # Only the days the account is known: from its T, 01/01/2024.
    early = scope_costs(loaded, market, date(2023, 6, 1), date(2024, 6, 30))
    assert early is not None and (early.start, early.total) == (date(2024, 1, 1), D(6))
    assert scope_costs(loaded, market, date(2023, 1, 1), date(2023, 12, 31)) is None
    assert average_value(windows(loaded, date(2025, 1, 1), END), market) == D(12540) / 6
    assert average_value(windows(loaded, date(2023, 1, 1), date(2023, 12, 31)), market) is None


def test_the_costs_route_by_hand(session: Session) -> None:
    b = costs_book(session)
    out = analytics.costs(session, b.portfolio, end=END)
    assert [(r.account_id, r.year, r.total) for r in out.rows] == [
        (b.account.id, 2024, D(6)), (b.account.id, 2025, D(10))]  # fmt: skip
    assert [(r.account_id, r.year, r.total, r.average_value) for r in out.totals] == [
        (None, 2024, D(6), D(600)), (None, 2025, D(10), D(12540) / 6)]  # fmt: skip
    to_date = out.to_date
    assert to_date is not None and (to_date.start, to_date.end) == (date(2025, 1, 1), END)
    assert to_date.pace == D(10) * 365 / 181
    assert to_date.share == pytest.approx(10 / 2090)
    assert to_date.pace_share == pytest.approx(10 * 365 / 181 / 2090)
    # 01/01-30/06/2024: the 6 commission; month ends January-May 0, June 1,000.
    last = out.same_period_last_year
    assert last is not None and (last.end, last.total, last.pace) == (date(2024, 6, 30), D(6), None)
    assert last.share == pytest.approx(6 / (1000 / 6))
    every = out.all_time
    assert every is not None and (every.start, every.total) == (date(2024, 1, 1), D(16))
    assert every.share == pytest.approx(16 / ((7200 + 12540) / 18))
    leap = analytics.costs(session, b.portfolio, end=date(2024, 2, 29))
    assert leap.same_period_last_year is None  # 2023: before the account's T
    assert same_day(date(2024, 2, 29), 2023) == date(2023, 2, 28)
    # Under 30 days there is no pace: too short to extrapolate.
    assert Costs(date(2025, 1, 1), date(2025, 1, 29), D(5)).pace() is None


def test_the_same_period_last_year_counts_what_this_year_counts(session: Session) -> None:
    b = costs_book(session)
    pension = b.add_account("Pension")
    for day, amount in ((date(2024, 3, 15), "-50"), (date(2024, 5, 1), "-9"),
                        (date(2025, 2, 1), "-7")):  # fmt: skip
        b.add(pension, None, day, TransactionType.FEE_MGMT, None, amount)
    x = session.query(Security).filter_by(tase_number="1100001").one()
    b.add(pension, x, date(2024, 6, 10), TransactionType.BUY, "5", "-500")  # 500 at 100
    market, loaded = Market(session, b.portfolio.id), b.loaded()
    stale = next(d for d in loaded if d.account.id == pension.id)

    # Valued only to 31/03/2025: this year counts its January-March, and so does last year.
    stale.health.valued_to = date(2025, 3, 31)
    this_year = windows(loaded, date(2025, 1, 1), END)
    assert [(d.account.id, a, z) for d, a, z in this_year] == [
        (b.account.id, date(2025, 1, 1), END),
        (pension.id, date(2025, 1, 1), date(2025, 3, 31)),
    ]
    now, before = costs_in(this_year, market), costs_in(a_year_earlier(this_year), market)
    assert now is not None and now.total == D(10) + D(7)
    # The other account's 6 (10/06/2024) and the pension's 50 (15/03/2024), not its 9 of May.
    assert before is not None and before.total == D(6) + D(50)
    # Its value counts over the same days as its costs: last year's January-March only, so its
    # 500 of June 2024 is outside it. The other account's month ends of 2024: January-May 0,
    # June 1,000.
    last_year = a_year_earlier(this_year)
    assert average_value(last_year, market) == D(1000) / 6

    # Valued only to 31/12/2024: in neither figure, though it had costs in early 2024.
    stale.health.valued_to = date(2024, 12, 31)
    this_year = windows(loaded, date(2025, 1, 1), END)
    assert [d.account.id for d, _, _ in this_year] == [b.account.id]
    before = costs_in(a_year_earlier(this_year), market)
    assert before is not None and before.total == D(6)
    assert costs_in([], market) is None


def test_the_average_value_counts_an_account_only_inside_its_window(session: Session) -> None:
    b = costs_book(session)
    x = session.query(Security).filter_by(tase_number="1100001").one()
    early = b.add_account("Early")
    b.add(early, x, date(2025, 1, 5), TransactionType.BUY, "5", "-600")
    market, loaded = Market(session, b.portfolio.id), b.loaded()
    stopped = next(d for d in loaded if d.account.id == early.id)
    stopped.health.valued_to = date(2025, 2, 28)
    # The first account's month ends: 31/01 and 28/02 1,200; 31/03-31/05 2,600; 30/06 2,340.
    # The early one holds 5 units at 120: 600 on 31/01 and 28/02, then nothing (its data
    # stops), not 650 a month to May and 585 in June as if it were still valued.
    # (1,800 + 1,800 + 2,600 * 3 + 2,340) / 6 = 13,740 / 6.
    assert average_value(windows(loaded, date(2025, 1, 1), END), market) == D(13740) / 6
    # Without the cut, its later months would count too: (13,740 + 650 * 3 + 585) / 6.
    stopped.health.valued_to = None
    assert average_value(windows(loaded, date(2025, 1, 1), END), market) == D(16275) / 6


def test_exposure_margin_and_slices() -> None:
    found = Allocation(date(2025, 6, 30), "ILS", [
        Holding(1, 10, "USD", D(600)), Holding(1, None, "USD", D(-200)),
        Holding(2, 11, "ILS", D(300)), Holding(2, None, "ILS", D(100))])  # fmt: skip
    assert (found.total, found.margin, found.exposure) == (D(800), D(-200), D(1000))
    assert found.exposure_share(found.holdings[0]) == pytest.approx(0.6)
    assert found.exposure_share(found.holdings[1]) is None  # the loan
    assert found.exposure_by(lambda h: h.currency) == {"USD": D(600), "ILS": D(400)}
    assert found.exposure_by(lambda h: h.account_id) == {1: D(600), 2: D(400)}
    nothing = Allocation(date(2025, 6, 30), "ILS", [Holding(1, None, "ILS", D(-5))])
    assert nothing.exposure == 0 and nothing.exposure_share(Holding(1, 3, "ILS", D(1))) is None


def test_kraken_fees_are_crypto(session: Session) -> None:
    b = Book(session)
    b.add(b.account, None, date(2024, 2, 1), TransactionType.CASH_DEPOSIT, None, "98", "2")
    session.add(FxRate(currency="USD", date=date(2024, 2, 1), source=FxSource.BOI,
                       rate_to_ils=D("3.5")))  # fmt: skip
    session.flush()
    data = AccountData.load(session, b.account)
    # Kraken's health has its own checks; only the institution and currency matter here.
    data.account.institution = Institution.KRAKEN
    data.transactions[0].currency = "USD"
    (year, *_) = account_costs(data, Market(session, b.portfolio.id), date(2024, 12, 31))
    assert (year.crypto, year.trading) == (D(7), D(0))  # 2 USD at 3.5


def test_allocation(session: Session, svc: ImportService) -> None:
    spark = load(svc, "s.xlsx", ms.spark_transactions_xlsx(), kind=AccountKind.HISHTALMUT,
                 period=YEAR, mappings=REMAP)  # fmt: skip
    load(svc, "sh.xlsx", ms.spark_holdings_xlsx(), account_id=spark.id, as_of=JUNE_30)
    found = allocation(
        [AccountData.load(session, spark)], Market(session, spark.portfolio_id), JUNE_30
    )
    cash = D(5000) - D("3704.50") - D(8) - D("7.90") - D(3) + D(1) - D(500)
    fund = [h for h in found.holdings if h.security_id is not None]
    assert [h.value for h in fund] == [30 * D(125)]
    assert [h for h in found.holdings if h.security_id is None] == [
        Holding(spark.id, None, "ILS", cash)
    ]
    assert found.total == 30 * D(125) + cash
    assert found.by(lambda h: h.currency) == {"ILS": found.total}
    by_kind = found.by(lambda h: "cash" if h.security_id is None else "securities")
    assert list(by_kind) == ["securities", "cash"]  # largest first
    assert found.weight(cash) == pytest.approx(float(cash / found.total))
    early = allocation(
        [AccountData.load(session, spark)], Market(session, spark.portfolio_id), date(2024, 1, 1)
    )
    assert early.holdings == [] and early.weight(D(1)) is None


def test_allocation_has_units_and_price_per_holding(session: Session) -> None:
    b = Book(session)
    fund = b.security("11", {date(2025, 1, 2): D("12.5"), date(2025, 3, 1): D("14")})
    coin = b.security("12", {date(2025, 1, 2): D("30000.5"), date(2025, 3, 1): D("30000.5")})
    b.add(b.account, fund, date(2025, 1, 2), TransactionType.BUY, "10", "-125")
    b.add(b.account, fund, date(2025, 2, 1), TransactionType.BUY, "5", "-70")
    b.add(b.account, fund, date(2025, 2, 10), TransactionType.SELL, "-3", "40")
    b.add(b.account, coin, date(2025, 1, 2), TransactionType.BUY, "0.12345678", "-3700")
    found = allocation(b.loaded(), Market(session, b.portfolio.id), date(2025, 3, 3))
    held = {h.security_id: h for h in found.holdings if h.security_id is not None}
    assert held[fund.id].quantity == D(12) and held[fund.id].price == D(14)
    assert held[fund.id].value == 12 * D(14)
    assert held[coin.id].quantity == D("0.12345678") and held[coin.id].price == D("30000.5")
    assert all(h.quantity is None and h.price is None for h in found.holdings
               if h.security_id is None)  # fmt: skip


def test_the_month_an_account_stops_in_counts_at_its_last_valued_day(session: Session) -> None:
    b = costs_book(session)
    x = session.query(Security).filter_by(tase_number="1100001").one()
    early = b.add_account("Early")
    b.add(early, x, date(2025, 1, 5), TransactionType.BUY, "5", "-600")
    market, loaded = Market(session, b.portfolio.id), b.loaded()
    stopped = next(d for d in loaded if d.account.id == early.id)
    stopped.health.valued_to = date(2025, 3, 15)
    # March counts the early account at 15/03 (5 units at 130 = 650), not nothing:
    # (1,800 + 1,800 + (2,600 + 650) + 2,600 + 2,600 + 2,340) / 6 = 14,390 / 6.
    assert average_value(windows(loaded, date(2025, 1, 1), END), market) == D(14390) / 6
    # A window inside one month still has a value: 650 at its last day.
    only = windows([stopped], date(2025, 3, 5), date(2025, 3, 10))
    assert average_value(only, market) == D(650)
