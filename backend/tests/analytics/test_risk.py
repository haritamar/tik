"""Volatility, the worst fall and the Sharpe ratio, on a hand-made account. Invented values.

One outside account that buys 10 X on 01/01/2024, T, and two whole years of month-end prices.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics.flows import Flow, View
from tik.analytics.market import Market
from tik.analytics.periods import Growth, Mark, period_return
from tik.analytics.report import PortfolioReport, returns_by_security, risk_lines, risk_text
from tik.analytics.risk import Fall, Risk, monthly_returns, period_risk, worst_fall
from tik.analytics.series import month_end
from tik.db.enums import CashModel, FxSource, PriceSource, PriceUnit, TransactionType
from tik.db.models import Cpi, FxRate, Price, RiskFreeRate, Security
from tik.demo import standins
from tik.reconcile.unreported import TRACK_ESTIMATE

from .helpers import Book, flat_cpi

BUY, SELL = TransactionType.BUY, TransactionType.SELL
BEGIN, END = date(2024, 1, 1), date(2025, 12, 31)
ENDS = [month_end(date(y, m, 1)) for y in (2024, 2025) for m in range(1, 13)]
MONTHS = [f"{d:%Y-%m}" for d in ENDS]
# +3% and -1% in turn, 12 times: the mean is 1%, and each month is 2% from it.
EVEN = [D("0.03"), D("-0.01")] * 12
SPREAD = 0.02 * (24 / 23) ** 0.5  # the sample's standard deviation


def prices(returns: Sequence[D]) -> dict[date, D]:
    level, out = D(100), {BEGIN: D(100)}
    for day, r in zip(ENDS, returns, strict=True):
        level *= 1 + r
        out[day] = level.quantize(D("1e-12"))
    return out


def rates(session: Session, currency: str, rate: str, months: Sequence[str] = MONTHS) -> None:
    session.add_all(RiskFreeRate(currency=currency, month=m, rate=D(rate)) for m in months)
    session.flush()


def book_of(session: Session, returns: Sequence[D]) -> tuple[Book, Security]:
    b = Book(session)
    x = b.security("1100001", prices(returns))
    b.add(b.account, x, BEGIN, BUY, "10", "-1000")
    return b, x


def risk_of(
    b: Book,
    start: date = date.min,
    end: date = END,
    currency: str = "ILS",
    security_id: int | None = None,
) -> Risk:
    market = Market(b.session, b.portfolio.id)
    found = period_risk(b.loaded(), market, start, end, currency, security_id=security_id)
    assert found is not None
    return found


def test_the_figures_of_a_hand_computed_series(session: Session) -> None:
    b, x = book_of(session, EVEN)
    rates(session, "ILS", "2.4")  # 0.2% a month
    for risk in (risk_of(b), risk_of(b, security_id=x.id)):
        assert (risk.start, risk.end, risk.months, risk.why) == (BEGIN, END, 24, None)
        assert risk.nominal is not None
        assert risk.nominal.volatility == pytest.approx(SPREAD * 12**0.5)  # 7.08%
        assert risk.sharpe == pytest.approx((0.01 - 0.002) / SPREAD * 12**0.5)  # 1.36
        assert risk.nominal.fall.rate == pytest.approx(-0.01)
        assert (risk.nominal.fall.peak, risk.nominal.fall.trough) == (ENDS[0], ENDS[1])
        assert risk.real is None and risk.no_real is not None  # no index is stored
        assert risk.no_real.code == "no_cpi"


def test_the_rate_is_of_the_currency_the_returns_are_in(session: Session) -> None:
    b, _ = book_of(session, EVEN)  # a security in shekels
    rates(session, "ILS", "2.4")
    rates(session, "USD", "6")  # 0.5% a month
    for day in prices(EVEN):
        session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=D(4)))
        session.add(FxRate(currency="EUR", date=day, source=FxSource.BOI, rate_to_ils=D(4)))
    session.flush()
    in_dollars = risk_of(b, currency="USD")
    assert in_dollars.sharpe == pytest.approx((0.01 - 0.005) / SPREAD * 12**0.5)
    assert in_dollars.real is None and in_dollars.no_real is None  # real is in shekels only
    in_euros = risk_of(b, currency="EUR")
    assert in_euros.nominal is not None and in_euros.sharpe is None
    assert in_euros.no_sharpe is not None and in_euros.no_sharpe.code == "risk_no_series"


def test_each_month_takes_its_own_rate(session: Session) -> None:
    b, _ = book_of(session, EVEN)
    for month, r in zip(MONTHS, EVEN, strict=True):  # 1% below each month's return
        rates(session, "ILS", str((r - D("0.01")) * 1200), [month])
    steady = risk_of(b)
    assert steady.sharpe is None and steady.no_sharpe is not None
    assert steady.no_sharpe.code == "risk_steady"


def test_a_gap_in_the_rates_leaves_only_the_sharpe_out(session: Session) -> None:
    b, _ = book_of(session, EVEN)
    rates(session, "ILS", "2.4", [m for m in MONTHS if m != "2024-03"])
    risk = risk_of(b)
    assert risk.nominal is not None and risk.sharpe is None
    assert risk.no_sharpe is not None and risk.no_sharpe.code == "risk_no_rate"
    assert risk.no_sharpe.params == {"currency": "ILS", "month": "03/2024"}


def fall_series() -> list[D]:
    """Flat, but for -10%, -20% in April and May 2024, +50% in June and -5% in July."""
    out = [D(0)] * 24
    out[3], out[4], out[5], out[6] = D("-0.1"), D("-0.2"), D("0.5"), D("-0.05")
    return out


def deposit(b: Book, x: Security) -> None:
    """100 more units in the middle of the fall, at the price of that day and the one before."""
    for day in (14, 15):
        b.session.add(Price(security_id=x.id, date=date(2024, 4, day), source=PriceSource.MANUAL,
                            close=D(95), currency="ILS", unit=PriceUnit.MAJOR))  # fmt: skip
    b.add(b.account, x, date(2024, 4, 15), BUY, "100", "-9500")


def test_the_worst_fall_and_a_deposit_during_it(session: Session) -> None:
    b, x = book_of(session, fall_series())
    before = risk_of(b)
    assert before.nominal is not None
    assert before.nominal.fall.rate == pytest.approx(-0.28)  # 0.9 x 0.8 - 1
    assert (before.nominal.fall.peak, before.nominal.fall.trough) == (ENDS[2], ENDS[4])
    deposit(b, x)  # the value goes up from 1,000 to 7,920, and the figures still see the fall
    after = risk_of(b)
    assert after.nominal is not None
    assert after.nominal.fall.rate == pytest.approx(before.nominal.fall.rate)
    assert after.nominal.fall.trough == before.nominal.fall.trough
    assert after.nominal.volatility == pytest.approx(before.nominal.volatility)


def test_real_figures_follow_the_index_and_the_sharpe_does_not(session: Session) -> None:
    b, _ = book_of(session, [D(0)] * 24)
    rates(session, "ILS", "2.4")
    for i in range(27):  # up by 1% a month from the index known on 31/12/2023
        year, month = divmod(2023 * 12 + 10 + i, 12)
        session.add(Cpi(period=f"{year}-{month + 1:02d}", base_period="2022",
                        value=(D(100) * D("1.01") ** i).quantize(D("1e-9"))))  # fmt: skip
    session.flush()
    risk = risk_of(b)
    assert risk.nominal is not None and risk.real is not None
    assert risk.nominal.volatility == 0 and risk.nominal.fall == Fall(0.0)
    # the index known on 1 January is November's, and on 31 January December's
    assert risk.real.volatility == pytest.approx(0, abs=1e-6)
    assert risk.real.fall.rate == pytest.approx(1.01**-24 - 1)
    assert (risk.real.fall.peak, risk.real.fall.trough) == (BEGIN, END)
    assert risk.no_sharpe is not None and risk.no_sharpe.code == "risk_steady"


def test_fewer_than_24_whole_months_say_so(session: Session) -> None:
    b, _ = book_of(session, EVEN)
    late = risk_of(b, start=date(2024, 1, 2))  # January isn't whole
    assert late.nominal is None and late.sharpe is None and late.why is not None
    assert (late.why.code, late.why.params) == ("risk_too_short", {"months": 23, "needed": 24})
    early = risk_of(b, end=date(2025, 12, 30))
    assert early.why is not None and early.why.params["months"] == 23
    assert risk_of(b, start=date(2025, 12, 31)).months == 0


def test_months_with_nothing_held_do_not_count(session: Session) -> None:
    b, x = book_of(session, EVEN)
    sold = prices(EVEN)[ENDS[5]] * 10
    b.add(b.account, x, ENDS[5], SELL, "-10", str(sold))
    sold_out = risk_of(b)
    assert sold_out.nominal is None and sold_out.why is not None
    # June ends with nothing held
    assert (sold_out.why.code, sold_out.why.params["months"]) == ("risk_too_short", 5)


def test_a_month_bought_on_its_first_day_counts() -> None:
    marks = {
        date(2024, 1, 31): Mark(D("1.1"), False),
        date(2024, 2, 29): Mark(D("1.21"), True),
        date(2024, 3, 31): Mark(D("1.21"), False),
        date(2024, 4, 30): Mark(D("1.331"), True),
    }
    found = Growth(BEGIN, date(2024, 4, 30), BEGIN, D("1.331"), marks)
    flows = [Flow(date(2024, 2, 1), D(-5), "BUY", 1), Flow(date(2024, 4, 2), D(-5), "BUY", 1)]
    assert monthly_returns(found, BEGIN, flows, {date(2024, 2, 1): D(5)}) == {
        date(2024, 2, 29): pytest.approx(0.1)
    }


def test_a_scope_with_no_return_or_no_value_says_why(session: Session) -> None:
    b, x = book_of(session, EVEN)
    b.add(b.account, x, date(2024, 2, 1), SELL, "-20", "2000")  # short: a value below zero
    short = risk_of(b)
    assert short.nominal is None and short.why is not None and short.why.code == "risk_no_return"
    # No dollar rate at all: the value of a month's end can't be told.
    unvalued = risk_of(b, currency="USD")
    assert unvalued.nominal is None and unvalued.why is not None
    assert unvalued.why.code == "no_rate_at_all"


def test_an_account_whose_gain_comes_in_one_sum_is_left_out(session: Session) -> None:
    """As a pension's yearly report gives it: the months before it would look flat."""
    b, _ = book_of(session, EVEN)
    rates(session, "ILS", "2.4")
    fund = b.add_account("Fund")
    fund.cash_model = CashModel.INSIDE
    b.add(fund, None, BEGIN, TransactionType.CASH_DEPOSIT, None, "100000")
    alone = risk_of(b)
    b.add(fund, None, ENDS[11], TransactionType.FUND_RETURN, None, "7000")
    risk = risk_of(b)
    assert [(i, w.code) for i, w in risk.left_out] == [(fund.id, "risk_gain_in_one_sum")]
    assert risk.nominal is not None and risk.months == 24
    assert risk.nominal.volatility == pytest.approx(SPREAD * 12**0.5)  # the other account's
    assert alone.nominal is not None and alone.left_out == ()
    market = Market(session, b.portfolio.id)
    mine = [d for d in b.loaded() if d.account.id == fund.id]
    only = period_risk(mine, market, date.min, END)
    assert only is not None and only.nominal is None and only.why is not None
    assert only.why.code == "risk_gain_in_one_sum"
    lines = risk_lines(PortfolioReport(END, "ILS", View.NET), b.loaded(), market)
    assert lines[-1].startswith("  note: without Fund: its reports give the gain")
    # Out of the period, the sum changes nothing; nor does a month's own, from the track.
    later = period_risk(mine, market, date(2025, 1, 1), END)
    assert later is not None and later.why is not None and later.why.code == "risk_too_short"
    for t in mine[0].transactions:
        t.raw_json = {"estimate": TRACK_ESTIMATE}
    tracked = period_risk(mine, market, date.min, END)
    assert tracked is not None and tracked.nominal is not None


def test_a_late_fee_does_not_make_a_month_whole(session: Session) -> None:
    """Sold out in January 2024, a fee on 1 February, bought again on the 15th: February isn't a
    whole month."""
    b, x = book_of(session, EVEN)
    for day in (date(2024, 2, 14), date(2024, 2, 15)):
        session.add(Price(security_id=x.id, date=day, source=PriceSource.MANUAL,
                          close=D(100), currency="ILS", unit=PriceUnit.MAJOR))  # fmt: skip
    b.add(b.account, x, ENDS[0], SELL, "-10", "1030")
    b.add(b.account, None, date(2024, 2, 1), TransactionType.FEE_ACCOUNT, None, "-1")
    b.add(b.account, x, date(2024, 2, 15), BUY, "10", "-1000")
    risk = risk_of(b)
    assert risk.why is not None and risk.why.code == "risk_too_short"
    assert risk.why.params["months"] == 22  # without January (sold on its last day) and February


def test_a_total_with_an_account_valued_to_an_earlier_day(session: Session) -> None:
    """Its money leaves on its last day: the other account's months alone follow."""
    b, _ = book_of(session, EVEN)
    flat = b.add_account("Flat")
    y = b.security("1100002", dict.fromkeys([BEGIN, *ENDS], D(100)))
    b.add(flat, y, BEGIN, BUY, "10", "-1000")
    loaded = b.loaded()
    (early,) = [d for d in loaded if d.account.id == flat.id]
    early.health.valued_to = ENDS[11]
    market = Market(session, b.portfolio.id)
    risk = period_risk(loaded, market, date.min, END)
    assert risk is not None and risk.nominal is not None and risk.months == 24
    # Half of the money doesn't move in 2024, then all that is left does.
    level, expected = D(100), []
    for i, r in enumerate(EVEN):
        expected.append(float(level * r / (level + 100) if i < 12 else r))
        level *= 1 + r
    assert risk.nominal.volatility == pytest.approx(statistics.stdev(expected) * 12**0.5)


def test_a_fall_within_the_first_month_names_its_days(session: Session) -> None:
    b, _ = book_of(session, [D("-0.2"), *[D("0.01")] * 23])
    risk = risk_of(b)
    assert risk.nominal is not None
    assert (risk.nominal.fall.peak, risk.nominal.fall.trough) == (BEGIN, ENDS[0])
    assert "(01/01/2024 to 31/01/2024)" in risk_text(risk)


def test_the_report_counts_apart_what_the_risk_figures_rest_on(session: Session) -> None:
    b = Book(session)
    found = prices(EVEN)
    found[date(2024, 6, 10)] = found.pop(ENDS[5])  # June's last price is of days before its end
    x = b.security("1100001", found)
    b.add(b.account, x, BEGIN, BUY, "10", "-1000")
    market = Market(session, b.portfolio.id)
    lines = risk_lines(PortfolioReport(END, "ILS", View.NET), b.loaded(), market)
    assert lines[-1] == "  note: kinds of approximate values behind it: 1"
    assert market.approximate == set()
    lines = returns_by_security(session, b.loaded(), market, END, "ILS", View.NET)
    assert lines[-2].startswith("  risk: volatility")
    assert lines[-1] == "  note: kinds of approximate values behind it: 1"
    assert market.approximate == set()


def test_a_security_says_what_its_figures_rest_on_when_its_account_has_none(
    session: Session,
) -> None:
    b = Book(session)
    found = prices(EVEN)
    found[date(2024, 6, 10)] = found.pop(ENDS[5])
    a = b.security("1100001", found)
    other = b.security("1100002", prices(EVEN))
    other.currency = "EUR"  # no euro rate is stored: its month ends can't be valued
    for row in session.query(Price).filter_by(security_id=other.id):
        row.currency = "EUR"
    session.flush()
    b.add(b.account, a, BEGIN, BUY, "10", "-1000")
    b.add(b.account, other, BEGIN, BUY, "10", "-1000")
    market = Market(session, b.portfolio.id)
    account = risk_lines(PortfolioReport(END, "ILS", View.NET), b.loaded(), market)
    assert len(account) == 2 and account[1].startswith("Bank: none: ")
    lines = returns_by_security(session, b.loaded(), market, END, "ILS", View.NET)
    at = next(i for i, line in enumerate(lines) if line.startswith(f"{a.name} "))
    assert lines[at + 1].startswith("  risk: volatility")
    assert lines[at + 2] == "  note: kinds of approximate values behind it: 1"
    assert sum("approximate values behind" in line for line in lines) == 1
    assert market.approximate == set()


def test_no_figures_have_no_note_of_what_is_behind_them(session: Session) -> None:
    b = Book(session)
    x = b.security("1100001", {BEGIN: D(100), date(2024, 6, 10): D(101)})  # and none at the end
    b.add(b.account, x, BEGIN, BUY, "10", "-1000")
    market = Market(session, b.portfolio.id)
    end = date(2024, 6, 30)
    lines = risk_lines(PortfolioReport(end, "ILS", View.NET), b.loaded(), market)
    assert len(lines) == 2 and lines[1].startswith("Bank: none: needs at least 24 whole")
    lines = returns_by_security(session, b.loaded(), market, end, "ILS", View.NET)
    assert lines[-1].startswith("  risk: none: needs at least 24 whole")


def test_nothing_in_the_period(session: Session) -> None:
    b = Book(session)
    market = Market(session, b.portfolio.id)
    assert period_risk([], market, date.min, END) is None
    assert period_risk(b.loaded(), market, date.min, date(2023, 1, 1)) is None
    empty = period_risk(b.loaded(), market, date.min, END)
    assert empty is not None and empty.why is not None and empty.why.params["months"] == 0


def test_the_headline_return_is_the_growth_the_figures_use(session: Session) -> None:
    b, x = book_of(session, fall_series())
    deposit(b, x)
    flat_cpi(session)
    market = Market(session, b.portfolio.id)
    whole = period_return(b.loaded(), market, date.min, END)
    assert whole is not None and whole.twr.cumulative == pytest.approx(0.9 * 0.8 * 1.5 * 0.95 - 1)


def test_worst_fall() -> None:
    days = ENDS[:6]
    assert worst_fall([]) == worst_fall(zip(days, map(D, "112233"), strict=True)) == Fall(0.0)
    # From the last day of a high, to the first day of the low.
    found = worst_fall(zip(days, map(D, ("10", "10", "5", "5", "12", "7")), strict=True))
    assert found == Fall(-0.5, days[1], days[2])


def test_the_demo_has_rates_of_its_own_only_where_none_is_stored(session: Session) -> None:
    b = Book(session)
    b.portfolio.is_demo = True
    session.flush()
    for currency in ("ILS", "USD"):
        found = Market(session, b.portfolio.id).risk_free(currency, "2023-05")
        assert found == standins.risk_free(currency, "2023-05") and 0 < found < 8
    rates(session, "ILS", "2.4")
    assert Market(session, b.portfolio.id).risk_free("ILS", "2024-01") == D("2.4")


def test_the_report_prints_them(session: Session) -> None:
    b, _ = book_of(session, EVEN)
    rates(session, "ILS", "2.4")
    report = PortfolioReport(END, "ILS", View.NET)
    market = Market(session, b.portfolio.id)
    loaded = b.loaded()
    assert risk_lines(report, loaded, market) == [
        "Risk, from monthly time-weighted returns:",
        "Bank: volatility 7.08% a year, worst fall -1.00% (01/2024 to 02/2024), Sharpe 1.36; "
        f"real: none: {risk_of(b).no_real} (over 24 whole months)",
    ]
    assert risk_lines(report, [], market) == []
    assert risk_text(risk_of(b, start=date(2025, 1, 1))) == (
        "none: needs at least 24 whole months of returns, and there are 12"
    )
