"""Value series, time-weighted returns and returns by year and by security, on a hand-made
account with hand-computed values. Invented values.

One outside account, T = 01/01/2024, nothing held before; prices at month ends:
  10/06/2024 BUY 10 X at 100       -1,000
  31/12/2024 X at 120              (2024: +20%)
  01/03/2025 BUY 10 X at 130       -1,300   (X at 120 on 28/02)
  30/06/2025 X at 117              (end: 20 X = 2,340)
TWR: 2024 = 1.2 - 1 = 20%; 2025 = 1200/1200 x 2600/(1200+1300) x 2340/2600 - 1 = -6.4%;
the whole period = 1.2 x 0.936 - 1 = 12.32%.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
import pyxirr
from sqlalchemy.orm import Session

from tik.analytics.flows import AccountData, Flow, View, external_flows, positions_at
from tik.analytics.market import Market
from tik.analytics.periods import Change, by_security, by_year, change, period_return, twr
from tik.analytics.returns import xirr
from tik.analytics.series import Freq, Point, month_end, series_dates, value_series, week_end
from tik.api.routes import analytics
from tik.db.enums import (
    CashModel,
    FxSource,
    PortfolioGroup,
    TransactionType,
)
from tik.db.models import Cpi, FxRate, Security, Transaction
from tik.marketdata.cpi import shift
from tik.reconcile.transfers import confirm_pair

from .helpers import END, PRICES, Book


@pytest.fixture
def book(session: Session) -> Book:
    b = Book(session)
    x = b.security("1100001", PRICES)
    b.add(b.account, x, date(2024, 6, 10), TransactionType.BUY, "10", "-1000")
    b.add(b.account, x, date(2025, 3, 1), TransactionType.BUY, "10", "-1300")
    return b


def test_series_dates() -> None:
    assert month_end(date(2024, 2, 10)) == date(2024, 2, 29)
    assert month_end(date(2024, 12, 1)) == date(2024, 12, 31)
    assert series_dates(date(2024, 11, 15), date(2025, 1, 10), Freq.MONTH) == [
        date(2024, 11, 30), date(2024, 12, 31), date(2025, 1, 10)]  # fmt: skip
    assert series_dates(date(2024, 1, 30), date(2024, 2, 1), Freq.DAY) == [
        date(2024, 1, 30), date(2024, 1, 31), date(2024, 2, 1)]  # fmt: skip
    assert series_dates(date(2024, 1, 31), date(2024, 1, 31), Freq.MONTH) == [date(2024, 1, 31)]
    assert series_dates(date(2024, 2, 1), date(2024, 1, 31), Freq.DAY) == []


def test_week_series_dates() -> None:
    assert week_end(date(2025, 3, 1)) == date(2025, 3, 2)  # a Saturday
    assert week_end(date(2025, 3, 2)) == date(2025, 3, 2)  # a Sunday is its own week end
    assert week_end(date(2025, 3, 3)) == date(2025, 3, 9)  # a Monday
    # Week ends, then the last day when it isn't one.
    assert series_dates(date(2025, 2, 26), date(2025, 3, 12), Freq.WEEK) == [
        date(2025, 3, 2), date(2025, 3, 9), date(2025, 3, 12)]  # fmt: skip
    # A range ending on a Sunday doesn't repeat it; one inside a week is a single point.
    assert series_dates(date(2025, 2, 26), date(2025, 3, 9), Freq.WEEK) == [
        date(2025, 3, 2), date(2025, 3, 9)]  # fmt: skip
    assert series_dates(date(2025, 3, 3), date(2025, 3, 5), Freq.WEEK) == [date(2025, 3, 5)]
    assert series_dates(date(2025, 3, 5), date(2025, 3, 4), Freq.WEEK) == []


def test_weekly_value_series_with_a_flow_inside_a_week(book: Book) -> None:
    market = Market(book.session, book.portfolio.id)
    # The second buy is on Saturday 1 March, inside the week ending Sunday 2 March: that point
    # has it, the week ending 23 February doesn't, and the partial last week is cut at `end`.
    weekly = value_series(book.loaded(), market, date(2025, 2, 17), date(2025, 3, 5), Freq.WEEK)
    assert weekly == [
        Point(date(2025, 2, 23), D(1200), D(1200)),  # 10 X at 120, brought in as the opening
        Point(date(2025, 3, 2), D(2600), D(2500)),  # 20 X at 130; 1,300 more in
        Point(date(2025, 3, 5), D(2600), D(2500)),
    ]  # fmt: skip
    # The same days from the daily series agree with the weekly points.
    daily = {
        p.day: p
        for p in value_series(book.loaded(), market, date(2025, 2, 17), date(2025, 3, 5), Freq.DAY)
    }
    assert all(daily[p.day] == p for p in weekly)
    assert len(daily) == 17


def test_value_series(book: Book) -> None:
    market = Market(book.session, book.portfolio.id)
    points = value_series(book.loaded(), market, date(2024, 5, 1), END)
    assert points[0] == Point(date(2024, 5, 31), D(0), D(0))
    assert points[1] == Point(date(2024, 6, 30), D(1000), D(1000))
    assert points[7] == Point(date(2024, 12, 31), D(1200), D(1000))
    assert points[9] == Point(date(2025, 2, 28), D(1200), D(1000))
    assert points[10] == Point(date(2025, 3, 31), D(2600), D(2300))
    assert points[-1] == Point(END, D(2340), D(2300))
    # From a later start, the opening value counts as contributed.
    later = value_series(book.loaded(), market, date(2025, 1, 1), date(2025, 2, 28))
    assert later == [Point(date(2025, 1, 31), D(1200), D(1200)),
                     Point(date(2025, 2, 28), D(1200), D(1200))]  # fmt: skip
    assert value_series(book.loaded(), market, date(2026, 1, 1), END) == []
    daily = value_series(book.loaded(), market, date(2025, 2, 27), date(2025, 3, 1), Freq.DAY)
    assert [p.value for p in daily] == [D(1200), D(1200), D(2600)]
    assert positions_at(book.session, book.account, date(2025, 3, 1)).quantities == {
        book.session.query(Security.id).scalar(): D(20)}  # fmt: skip


def test_twr_and_mwr_by_year(book: Book) -> None:
    market = Market(book.session, book.portfolio.id)
    years = by_year(book.loaded(), market, END)
    assert [(y.start, y.end, y.partial) for y in years] == [
        (date(2024, 6, 10), date(2024, 12, 31), True),  # from the first money in
        (date(2025, 1, 1), END, True),  # year to date
    ]
    first, second = years
    assert first.twr.rate == pytest.approx(0.2) and not first.twr.annualized
    assert first.mwr.rate == pytest.approx(0.2) and not first.mwr.annualized  # one buy
    assert second.twr.rate == pytest.approx(-0.064)
    # MWR: the rate that zeroes -1200 on 01/01, -1300 on 01/03 and +2340 on 30/06.
    assert second.mwr.rate is not None and second.mwr.rate < second.twr.rate  # added before a fall
    annual = (1 + second.mwr.rate) ** (365 / 180) - 1
    npv = pyxirr.xnpv(annual, [date(2025, 1, 1), date(2025, 3, 1), END], [-1200, -1300, 2340])
    assert npv == pytest.approx(0, abs=1e-6)
    assert first.real_twr is None and first.inflation is None  # no CPI stored


def test_whole_period_and_chaining(book: Book) -> None:
    market = Market(book.session, book.portfolio.id)
    whole = period_return(book.loaded(), market, date.min, END)
    assert whole is not None and not whole.partial
    assert whole.start == date(2024, 6, 10)  # T is 01/01/2024, but nothing was invested
    days = (END - date(2024, 6, 10)).days  # annualized over the time invested, like XIRR
    assert whole.twr.annualized and whole.twr.days == days
    assert whole.twr.rate == pytest.approx(1.1232 ** (365 / days) - 1)
    flows = external_flows(book.session, market, book.portfolio, date.min, END)
    assert whole.mwr == xirr(flows)
    assert period_return(book.loaded(), market, date(2026, 1, 1), END) is None


def test_a_period_from_a_chosen_start(book: Book) -> None:
    market, loaded = Market(book.session, book.portfolio.id), book.loaded()
    # From 01/03: 10 X (120 on 28/02) = 1,200 opening and 1,300 bought that day, 2,340 at the end.
    mar = period_return(loaded, market, date(2025, 3, 1), END)
    assert mar is not None and mar.start == date(2025, 3, 1)
    assert mar.mwr.rate == pytest.approx(2340 / 2500 - 1) and not mar.mwr.annualized
    assert mar.twr.rate == pytest.approx(2600 / 2500 * 2340 / 2600 - 1)  # -6.4%
    assert mar.twr.days == (END - date(2025, 3, 1)).days and not mar.twr.annualized
    # From 01/04: 20 X at the 31/03 close (130) = 2,600 opening, 2,340 at the end: -10%.
    apr = period_return(loaded, market, date(2025, 4, 1), END)
    assert apr is not None and apr.start == date(2025, 4, 1)
    assert apr.mwr.rate == pytest.approx(-0.1) and apr.twr.rate == pytest.approx(-0.1)
    assert apr.twr.days == 90
    # Before T, or before the first money in: the whole period, as with no start.
    whole = period_return(loaded, market, date.min, END)
    assert period_return(loaded, market, date(2000, 1, 1), END) == whole
    assert period_return(loaded, market, date(2024, 1, 1), END) == whole
    # A year back (30/06/2024, 10 X at 100 held): annualized from there, 1.2 x 0.936 - 1.
    year = period_return(loaded, market, date(2024, 6, 30), END)
    assert year is not None and year.twr.annualized and year.twr.days == 365
    assert year.twr.rate == pytest.approx(0.1232)


def test_change_splits_deposits_from_gain(book: Book) -> None:
    market, loaded = Market(book.session, book.portfolio.id), book.loaded()
    # 2025: 10 X at 120 on 1/1, 1,300 bought, 20 X at 117 at the end.
    assert change(loaded, market, date(2025, 1, 1), END) == Change(
        date(2025, 1, 1), END, D(1200), D(1300), D(-160), D(2340))  # fmt: skip
    # 2024 starts empty: everything is deposits and the price's gain.
    found = change(loaded, market, date(2024, 1, 1), date(2024, 12, 31))
    assert found is not None and (found.opening, found.deposits, found.gain) == (0, 1000, 200)
    # Joining after the start: the account's opening is money it brings in.
    early = change(loaded, market, date(2023, 1, 1), END)
    assert early is not None and (early.opening, early.deposits) == (0, 2300)
    assert change(loaded, market, date(2025, 7, 1), date(2025, 6, 30)) is None


def test_change_of_an_account_valued_to_an_earlier_day(book: Book) -> None:
    market, loaded = Market(book.session, book.portfolio.id), book.loaded()
    # Valued only to 31/03/2025 (a pension's latest report, say): the year stops there, with
    # 20 X at that month end's 130 = 2,600; 1,200 at the start, 1,300 bought, so +100 gain.
    loaded[0].health.valued_to = date(2025, 3, 31)
    assert change(loaded, market, date(2025, 1, 1), END) == Change(
        date(2025, 1, 1), date(2025, 3, 31), D(1200), D(1300), D(100), D(2600))  # fmt: skip
    # Valued only to a day before the year starts: nothing of it is known in the year.
    loaded[0].health.valued_to = date(2024, 12, 31)
    assert change(loaded, market, date(2025, 1, 1), END) is None


def test_the_api_s_change_gain_and_all_time_returns(book: Book) -> None:
    """The figures Home and Returns read, by hand from the module docstring's account."""
    session, portfolio = book.session, book.portfolio
    out = analytics.summary(session, portfolio, end=END)
    (line,) = out.lines
    assert out.total is not None and (line.group, line.share, line.valued_to) == (
        PortfolioGroup.INVESTMENTS, 1.0, None)  # fmt: skip
    for found in (line.this_year, out.total.this_year):
        # 10 X at 120 on 1/1; 1,300 bought; 20 X at 117 = 2,340 at the end.
        assert found is not None
        assert (found.opening, found.deposits, found.gain, found.change, found.closing) == (
            D(1200), D(1300), D(-160), D(1140), D(2340))  # fmt: skip
    points = {p.day: p for p in analytics.series(session, portfolio, end=END).points}
    assert (points[date(2024, 12, 31)].contributions, points[date(2024, 12, 31)].gain) == (
        D(1000), D(200))  # fmt: skip
    assert (points[END].value, points[END].contributions, points[END].gain) == (
        D(2340), D(2300), D(40))  # fmt: skip
    years = analytics.returns(session, portfolio, end=END)
    (whole,) = years.all_time
    # TWR 1.2 x 0.936 - 1 = 12.32% from 10/06/2024, annualized over its 385 days.
    assert whole.twr.rate == pytest.approx(1.12320 ** (365 / 385) - 1, abs=1e-9)
    assert whole.twr.annualized and whole.valued_to is None and years.end == END
    one = analytics.returns(session, portfolio, by="security", end=END, yearly=True)
    sec = book_security(book)
    assert [(r.security_id, r.start) for r in one.rows] == [
        (sec, date(2024, 6, 10)), (sec, date(2025, 1, 1))]  # fmt: skip
    assert one.rows[0].twr.rate == pytest.approx(0.2)
    assert [r.security_id for r in one.all_time] == [sec]  # the whole history
    assert one.all_time[0].twr.rate == pytest.approx(whole.twr.rate)  # its only security


def book_security(book: Book) -> int:
    return next(iter(book.loaded()[0].position(END).quantities))


def test_selling_everything_and_dividends(session: Session) -> None:
    b = Book(session)
    x = b.security("1100002", {date(2024, 3, 1): D(100), date(2024, 3, 30): D(110),
                               date(2024, 3, 31): D(110), date(2024, 4, 29): D(150),
                               date(2024, 4, 30): D(150)})  # fmt: skip
    b.add(b.account, x, date(2024, 3, 1), TransactionType.BUY, "10", "-1000")
    b.add(b.account, x, date(2024, 3, 31), TransactionType.DIVIDEND, None, "50")
    b.add(b.account, x, date(2024, 4, 30), TransactionType.SELL, "-10", "1500")
    market = Market(session, b.portfolio.id)
    flows = external_flows(session, market, b.portfolio, date.min, date(2024, 4, 30))
    r = twr(b.loaded(), market, flows, "ILS")
    # 1000 -> 1100, then 50 out at the end of 31/03; 1100 -> 1500, all of it out.
    assert r.rate == pytest.approx(1150 / 1000 * 1500 / 1100 - 1)
    # Nothing invested in a period: no return rather than 0%.
    idle = external_flows(session, market, b.portfolio, date(2024, 5, 1), date(2024, 5, 31))
    assert twr(b.loaded(), market, idle, "ILS").rate is None


def test_real_returns(book: Book) -> None:
    session = book.session
    # Known index: 01/01 -> Nov 2024; 01/03 -> Jan 2025; 30/06 -> May 2025.
    for period, value in [("2024-11", "100"), ("2024-12", "100"), ("2025-01", "101"),
                          ("2025-02", "101"), ("2025-03", "101"), ("2025-04", "102"),
                          ("2025-05", "102")]:  # fmt: skip
        session.add(Cpi(period=period, value=D(value), base_period="2024"))
    session.flush()
    market = Market(session, book.portfolio.id)
    found = period_return(book.loaded(), market, date(2025, 1, 1), END, year=True)
    assert found is not None and found.inflation == pytest.approx(0.02)
    # Real TWR, each value in shekels of 30/06 (x 102/CPI known that day): 01/01 x 1.02,
    # 28/02 and 01/03 x 102/101. The 1.04 and 0.9 steps keep their factor; the first step
    # loses January-February's inflation: 1200 x 102/101 / (1200 x 1.02).
    expected = D(1200) / D(1224) * D("0.936")
    assert found.real_twr is not None
    assert found.real_twr.rate == pytest.approx(float(expected) - 1)
    assert found.real_mwr is not None and found.real_mwr.rate < found.mwr.rate  # type: ignore[operator]
    assert found.real_mwr.cumulative == found.real_mwr.rate  # a calendar year: its own total
    for day in (date(2024, 12, 31), date(2025, 2, 28), date(2025, 3, 1), END):
        session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=D(4)))
    session.flush()
    usd = period_return(
        book.loaded(), Market(session, book.portfolio.id), date(2025, 1, 1), END, "USD", year=True
    )
    assert usd is not None and usd.real_twr is None and usd.real_mwr is None  # shekels only
    assert usd.twr.rate == pytest.approx(-0.064)  # one rate throughout


def test_an_empty_opening_before_the_index_starts_needs_no_index(session: Session) -> None:
    """The account opens empty on 01/01/2024; its first money comes once the index has begun."""
    b = Book(session)
    x = b.security("1100009", {date(2024, 6, 10): D(100), END: D(120)})
    b.add(b.account, x, date(2024, 6, 10), TransactionType.BUY, "10", "-1000")
    month = "2024-04"
    while month <= "2025-05":
        value = D(110) if month == "2025-05" else D(100)
        session.add(Cpi(period=month, value=value, base_period="2024"))
        month = shift(month, 1)
    session.flush()
    loaded = b.loaded()
    assert loaded[0].start == date(2024, 1, 1)
    found = period_return(loaded, Market(session, b.portfolio.id), date.min, END)
    assert found is not None and found.start == date(2024, 6, 10) and found.no_real is None
    assert found.inflation == pytest.approx(0.1)
    for real in (found.real_mwr, found.real_twr):  # 1,200 for 1,100 in the end's shekels
        assert real is not None and real.cumulative == pytest.approx(1200 / 1100 - 1)


def test_by_security_matches_the_account(session: Session) -> None:
    """With one security and no account fees, MWR by security equals MWR by account."""
    b = Book(session)
    x = b.security("1100003", PRICES)
    b.add(b.account, x, date(2024, 6, 10), TransactionType.BUY, "10", "-1005", "5")
    b.add(b.account, x, date(2025, 3, 1), TransactionType.SELL, "-4", "515", "5")
    b.add(b.account, None, date(2025, 3, 31), TransactionType.FEE_CUSTODY, None, "-7")
    market = Market(session, b.portfolio.id)
    rows = by_security(session, b.loaded(), market, date.min, END)
    assert [sid for sid, _ in rows] == [x.id]
    flows = external_flows(session, market, b.portfolio, date.min, END)
    without_fee = [f for f in flows if f.kind != "FEE_CUSTODY"]
    assert rows[0][1].mwr == xirr(without_fee)
    gross = by_security(session, b.loaded(), market, date.min, END, view=View.GROSS_OF_FEES)
    assert gross[0][1].mwr.rate > rows[0][1].mwr.rate  # type: ignore[operator]


def test_by_security_cancels_transfers_between_accounts(session: Session) -> None:
    b = Book(session)
    other = b.add_account("Other")
    x = b.security("1100004", PRICES)
    b.add(b.account, x, date(2024, 6, 10), TransactionType.BUY, "10", "-1000")
    b.add(b.account, x, date(2025, 3, 1), TransactionType.SECURITY_TRANSFER_OUT, "-10", "0")
    b.add(other, x, date(2025, 3, 1), TransactionType.SECURITY_TRANSFER_IN, "10", "0")
    from tik.reconcile.transfers import confirm_pair

    out, inn = session.query(Transaction.id).filter(Transaction.type.in_([
        TransactionType.SECURITY_TRANSFER_OUT, TransactionType.SECURITY_TRANSFER_IN,
    ])).order_by(Transaction.id).all()  # fmt: skip
    confirm_pair(session, b.portfolio.id, out[0], inn[0])
    market = Market(session, b.portfolio.id)
    ((sid, row),) = by_security(session, b.loaded(), market, date.min, END)
    flows = external_flows(session, market, b.portfolio, date.min, END, security_id=sid)
    assert [(f.day, f.amount) for f in flows if f.amount] == [
        (date(2024, 6, 10), D(-1000)), (END, D(1170))]  # fmt: skip
    assert row.twr.annualized and row.twr.rate == pytest.approx(1.17 ** (365 / row.twr.days) - 1)


def test_degenerate_cases(session: Session) -> None:
    b = Book(session)
    market = Market(session, b.portfolio.id)
    assert twr([], market, [], "ILS").rate is None
    assert by_year([], market, END) == []
    assert value_series([], market, date.min, END) == []
    # Income from a security that was never held (a missing report): no meaningful return.
    x = b.security("1100005", {})
    b.add(b.account, x, date(2024, 3, 1), TransactionType.DIVIDEND, None, "50")
    ((_, row),) = by_security(session, b.loaded(), market, date.min, date(2024, 3, 31))
    assert row.twr.rate is None


FLAT = {date(2024, 3, 1) + timedelta(days=n): D(100) for n in range(0, 60)}


def test_a_transfer_in_transit_doesnt_move_twr(session: Session) -> None:
    """Out on 01/03, in on 05/03, another buy on 03/03; prices flat: no return either way."""
    b = Book(session)
    other = b.add_account("Other")
    x, y = b.security("1100006", FLAT), b.security("1100007", FLAT)
    b.add(b.account, x, date(2024, 3, 1), TransactionType.BUY, "10", "-1000")
    b.add(b.account, x, date(2024, 3, 10), TransactionType.SECURITY_TRANSFER_OUT, "-10", "0")
    b.add(b.account, y, date(2024, 3, 12), TransactionType.BUY, "5", "-500")
    b.add(other, x, date(2024, 3, 14), TransactionType.SECURITY_TRANSFER_IN, "10", "0")
    out, inn = (t for (t,) in session.query(Transaction.id).filter(Transaction.type.in_([
        TransactionType.SECURITY_TRANSFER_OUT, TransactionType.SECURITY_TRANSFER_IN,
    ])).order_by(Transaction.id))  # fmt: skip
    confirm_pair(session, b.portfolio.id, out, inn)
    found = period_return(b.loaded(), Market(session, b.portfolio.id), date.min, date(2024, 4, 15))
    assert found is not None
    assert found.twr.rate == pytest.approx(0) and found.mwr.rate == pytest.approx(0)


def test_fee_rows_of_a_security_are_not_attributed_in_any_view(session: Session) -> None:
    b = Book(session)
    x = b.security("1100008", FLAT)
    b.add(b.account, x, date(2024, 3, 1), TransactionType.BUY, "10", "-1000")
    b.add(b.account, x, date(2024, 3, 20), TransactionType.FEE_CUSTODY, None, "-10")
    market = Market(session, b.portfolio.id)
    for view in View:
        ((_, row),) = by_security(session, b.loaded(), market, date.min, date(2024, 4, 15),
                                  view=view)  # fmt: skip
        assert row.twr.rate == pytest.approx(0) and row.mwr.rate == pytest.approx(0), view


def test_income_after_selling_everything(session: Session) -> None:
    b = Book(session)
    x = b.security("1100009", FLAT)
    b.add(b.account, x, date(2024, 3, 1), TransactionType.BUY, "10", "-1000")
    b.add(b.account, x, date(2024, 3, 20), TransactionType.SELL, "-10", "1000")
    b.add(b.account, x, date(2024, 3, 25), TransactionType.DIVIDEND, None, "50")
    found = period_return(b.loaded(), Market(session, b.portfolio.id), date.min, date(2024, 4, 15))
    assert found is not None
    # The dividend belongs to the holding that was sold: 1000 -> 1000 + 50.
    assert found.twr.rate == pytest.approx(0.05)


@pytest.mark.parametrize(
    ("kind", "with_security"), [(TransactionType.TAX, True), (TransactionType.FEE_ACCOUNT, False)]
)
def test_charges_after_selling_everything(
    session: Session, kind: TransactionType, with_security: bool
) -> None:
    b = Book(session)
    x = b.security("1100010", FLAT)
    b.add(b.account, x, date(2024, 3, 1), TransactionType.BUY, "10", "-1000")
    b.add(b.account, x, date(2024, 3, 20), TransactionType.SELL, "-10", "1000")
    b.add(b.account, x if with_security else None, date(2024, 3, 25), kind, None, "-20")
    found = period_return(b.loaded(), Market(session, b.portfolio.id), date.min, date(2024, 4, 15))
    assert found is not None
    # The charge belongs to the holding that was sold: 1000 -> 1000 - 20.
    assert found.twr.rate == pytest.approx(-0.02)


def test_a_year_of_only_fees_on_an_empty_account(session: Session) -> None:
    b = Book(session)
    b.add(b.account, None, date(2024, 3, 25), TransactionType.FEE_ACCOUNT, None, "-20")
    found = period_return(b.loaded(), Market(session, b.portfolio.id), date.min, date(2024, 4, 15))
    assert found is not None and found.twr.rate is None  # nothing was ever invested


def test_a_year_starting_with_nothing_held_is_partial(book: Book) -> None:
    (first, _) = by_year(book.loaded(), Market(book.session, book.portfolio.id), END)
    assert first.partial and first.start == date(2024, 6, 10)  # T is 01/01, the buy in June


class _Inflation:
    def inflation(self, day: date, end: date) -> D:
        return D("1.05") if day < end else D(1)


def _twr_from_opening(
    monkeypatch: pytest.MonkeyPatch, opening: str, real: bool = False
) -> float | None:
    """One account opened at T with `opening` (cash), first deposit of 1,000 months later,
    1,100 at the end."""
    t, deposit, end = date(2024, 1, 1), date(2024, 6, 1), date(2024, 12, 31)
    v0 = D(opening)

    def fake_scope_value(*args: object) -> D:
        day = args[2]
        assert isinstance(day, date)
        return v0 if day < deposit else v0 + 1000 if day < end else v0 + 1100  # v0 stays

    monkeypatch.setattr("tik.analytics.periods.scope_value", fake_scope_value)
    flows = [Flow(t, -v0, "opening", 1), Flow(deposit, D(-1000), "deposit", 1),
             Flow(end, D(-1100), "closing", 1)]  # fmt: skip
    loaded = [SimpleNamespace(account=SimpleNamespace(id=1), transactions=[])]
    result = twr(loaded, _Inflation(), flows, "ILS", real=real)  # type: ignore[arg-type]
    return result.rate


@pytest.mark.parametrize("real", [False, True])
def test_twr_treats_rounding_dust_as_an_empty_account(
    monkeypatch: pytest.MonkeyPatch, real: bool
) -> None:
    clean = _twr_from_opening(monkeypatch, "0", real)
    assert clean is not None
    for dust in ["-0.03", "0.03", "-0.9"]:  # cents of FX residue, either sign
        assert _twr_from_opening(monkeypatch, dust, real) == pytest.approx(clean, abs=1e-4)


def test_twr_still_has_no_rate_for_a_really_negative_opening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _twr_from_opening(monkeypatch, "-5") is None


def _twr_of(
    monkeypatch: pytest.MonkeyPatch, flows: list[Flow], value: Callable[[date], D]
) -> float | None:
    monkeypatch.setattr(
        "tik.analytics.periods.scope_value",
        lambda *args: value(args[2]),  # type: ignore[misc]
    )
    loaded = [SimpleNamespace(account=SimpleNamespace(id=1), transactions=[])]
    return twr(loaded, _Inflation(), flows, "ILS").rate  # type: ignore[arg-type]


def test_twr_dust_left_after_a_full_withdrawal(monkeypatch: pytest.MonkeyPatch) -> None:
    t, out, end = date(2024, 1, 1), date(2024, 6, 1), date(2024, 12, 31)
    flows = [Flow(t, D(-1000), "opening", 1), Flow(out, D(1100), "sell", 1),
             Flow(end, D(0), "closing", 1)]  # fmt: skip

    def history(residue: str) -> Callable[[date], D]:
        return lambda day: D(1000) if day < out else D(residue)

    clean = _twr_of(monkeypatch, flows, history("0"))
    assert clean == pytest.approx(0.1)
    # The residue itself is half a unit in 1,100: 0.05% of the step it ends.
    assert _twr_of(monkeypatch, flows, history("-0.5")) == pytest.approx(clean, abs=1e-3)


def test_twr_a_small_position_keeps_its_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    t, end = date(2024, 1, 1), date(2024, 12, 31)
    flows = [Flow(t, D("-0.8"), "opening", 1), Flow(end, D("-1.1"), "closing", 1)]
    mid = date(2024, 6, 30)
    rate = _twr_of(monkeypatch, flows, lambda d: D("0.8") if d < mid else D("1.1"))
    assert rate == pytest.approx(0.375, abs=0.01)  # 1.1 / 0.8 - 1, annualized over ~a year


def test_twr_cash_residue_crossing_one_unit_through_fx(monkeypatch: pytest.MonkeyPatch) -> None:
    t, end = date(2024, 1, 1), date(2024, 12, 31)
    flows = [Flow(t, D("-0.999"), "opening", 1), Flow(end, D("-1.002"), "closing", 1)]
    mid = date(2024, 6, 30)
    rate = _twr_of(monkeypatch, flows, lambda d: D("0.999") if d < mid else D("1.002"))
    assert rate == pytest.approx(1.002 / 0.999 - 1, abs=1e-4)


def test_period_return_end_to_end_with_a_dust_opening(session: Session) -> None:
    """A foreign-cash residue of -0.03 USD at T gives the same returns as no residue."""

    def build(residue: str | None) -> tuple[list[AccountData], Market]:
        b = Book(session)
        b.account.cash_model = CashModel.INSIDE
        x = b.security(f"11{len(session.new)}{residue}"[:7].ljust(7, "0"), PRICES)
        b.add(b.account, None, date(2024, 6, 10), TransactionType.CASH_DEPOSIT, None, "1000")
        b.add(b.account, x, date(2024, 6, 10), TransactionType.BUY, "10", "-1000")
        b.add(b.account, None, date(2025, 3, 1), TransactionType.CASH_DEPOSIT, None, "1300")
        b.add(b.account, x, date(2025, 3, 1), TransactionType.BUY, "10", "-1300")
        loaded = b.loaded()
        opening = loaded[0].health.opening
        assert opening is not None
        if residue is not None:
            opening.cash = {"USD": D(residue)}
        return loaded, Market(session, b.portfolio.id)

    for day in [date(2023, 12, 31) + timedelta(days=3 * i) for i in range(260)]:
        session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=D(4)))
    session.flush()
    clean, market = build(None)
    base = period_return(clean, market, date.min, END)
    dusty_loaded, market = build("-0.03")
    dusty = period_return(dusty_loaded, market, date.min, END)
    assert base is not None and dusty is not None and base.twr.rate is not None
    assert dusty.twr.rate == pytest.approx(base.twr.rate, abs=1e-3)  # the 0.12 itself
    assert dusty.mwr.rate == pytest.approx(base.mwr.rate, abs=1e-3)  # type: ignore[arg-type]


def _dust_then_deposit(monkeypatch: pytest.MonkeyPatch, first: str, second: str) -> float | None:
    """`first` from T, `second` from 01/03, a deposit of 1,000 on 01/06, 1,100 at the end."""
    t, mid, deposit, end = date(2024, 1, 1), date(2024, 3, 1), date(2024, 6, 1), date(2024, 12, 31)
    flows = [Flow(t, -D(first), "opening", 1), Flow(deposit, D(-1000), "deposit", 1),
             Flow(end, D(-1100), "closing", 1)]  # fmt: skip

    def value(day: date) -> D:
        if day < mid:
            return D(first)
        return D(second) if day < deposit else D(1000) if day < end else D(1100)

    return _twr_of(monkeypatch, flows, value)


def test_twr_dust_to_dust_steps_measure_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _dust_then_deposit(monkeypatch, "0.02", "-0.02") == pytest.approx(0.1, abs=1e-4)
    assert _dust_then_deposit(monkeypatch, "0.03", "0.04") == pytest.approx(0.1, abs=1e-4)


def test_twr_a_scope_under_the_threshold_throughout_has_a_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t, mid, end = date(2024, 1, 1), date(2024, 6, 30), date(2024, 12, 31)
    flows = [Flow(t, D("-0.5"), "opening", 1), Flow(end, D("-0.6"), "closing", 1)]
    rate = _twr_of(monkeypatch, flows, lambda d: D("0.5") if d < mid else D("0.6"))
    assert rate == pytest.approx(0.2)


def test_cumulative_twr_is_the_chained_growth_before_annualizing(book: Book) -> None:
    market = Market(book.session, book.portfolio.id)
    whole = period_return(book.loaded(), market, date.min, END)
    assert whole is not None and whole.twr.annualized and whole.twr.rate is not None
    assert whole.twr.cumulative == pytest.approx(0.1232)  # 1.2 x 0.936 - 1, by hand
    assert whole.twr.rate == pytest.approx((1 + 0.1232) ** (365 / whole.twr.days) - 1)
    assert whole.twr.cumulative == pytest.approx((1 + whole.twr.rate) ** (whole.twr.days / 365) - 1)
    # XIRR's total is its yearly rate compounded over its days.
    assert whole.mwr.rate is not None and whole.mwr.cumulative is not None
    assert whole.mwr.cumulative == pytest.approx((1 + whole.mwr.rate) ** (whole.mwr.days / 365) - 1)
    # Not annualized: equal to the rate.
    first = by_year(book.loaded(), market, END)[0]
    assert not first.twr.annualized
    assert first.twr.cumulative == first.twr.rate == pytest.approx(0.2)


def test_cumulative_twr_with_dust_and_without_a_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    t, end = date(2024, 1, 1), date(2024, 12, 31)
    mid = date(2024, 6, 30)
    flows = [Flow(t, D("-0.8"), "opening", 1), Flow(end, D("-1.1"), "closing", 1)]
    monkeypatch.setattr(
        "tik.analytics.periods.scope_value",
        lambda *args: D("0.8") if args[2] < mid else D("1.1"),  # type: ignore[misc]
    )
    loaded = [SimpleNamespace(account=SimpleNamespace(id=1), transactions=[])]
    result = twr(loaded, _Inflation(), flows, "ILS")  # type: ignore[arg-type]
    assert result.cumulative == pytest.approx(1.1 / 0.8 - 1, abs=0.01)
    assert twr(loaded, _Inflation(), [], "ILS").cumulative is None  # type: ignore[arg-type]
