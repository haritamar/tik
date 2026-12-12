"""Costs' one total: the paid costs plus the estimated fund fees, with a state for the fund fees
(none, full, minimum, unknown). Expected values are worked out by hand (invented figures): every
fund is 10 units at a flat price of 100, so 1,000 held, and a fee of 1% a year is
1,000 x 1% / 365 a day. See docs/plan/10-analytics.md, "Costs"."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from functools import partial

import pytest
from sqlalchemy.orm import Session

from tik.analytics.costs import FundFeeState, account_costs
from tik.analytics.flows import View
from tik.analytics.market import Market
from tik.analytics.periods import period_return
from tik.api.analytics_schemas import CostsOut, CostSumOut, YearCostsOut
from tik.api.routes import analytics
from tik.db.enums import (
    AccountKind,
    FxSource,
    PortfolioGroup,
    PriceSource,
    PriceUnit,
    SecurityKind,
    TransactionType,
)
from tik.db.models import Account, FundMetadata, FxRate, Import, Price, Security
from tik.marketdata import fund_catalog
from tik.marketdata.prices import PriceQuote, PriceTable

from .helpers import Book

END = date(2025, 1, 31)
FLAT = {d: D(100) for d in (date(2023, 12, 31), date(2024, 1, 1), date(2024, 1, 31),
                            date(2024, 12, 31), date(2025, 1, 1), date(2025, 1, 31))}  # fmt: skip
DAILY = D(1000) / 100 / 365  # one day of 1,000 at a fee of 1% a year
JAN = 31 * DAILY  # 310 / 365


@pytest.fixture(autouse=True)
def no_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fund_catalog, "lookup", lambda n: None)
    monkeypatch.setattr(fund_catalog, "as_of", lambda: {})


def near(a: D | None, b: D) -> bool:
    return a is not None and abs(a - b) < D("1e-12")


def fund(b: Book, number: str, fee: str | None, prices: dict[date, D] | None = None) -> Security:
    s = b.security(number, FLAT if prices is None else prices)
    if fee is not None:
        b.session.add(FundMetadata(security_id=s.id, ter_pct=D(fee)))
        b.session.flush()
    return s


def buy(b: Book, account: Account, s: Security, day: date, commission: str = "0") -> None:
    b.add(account, s, day, TransactionType.BUY, "10", "-1000", commission)


def arrive(b: Book, account: Account, s: Security, day: date, commission: str = "0") -> None:
    """Units that arrive with no price and no cost, so nothing estimates a day before their
    first price but that price itself, held back (old#444)."""
    b.add(account, s, day, TransactionType.SECURITY_TRANSFER_IN, "10", "0", commission)


def in_euros_from(b: Book, s: Security, day: date) -> None:
    """`s` quoted in euros, with a rate only from `day`: a day before it can't be valued."""
    s.currency = "EUR"
    for price in b.session.query(Price).filter_by(security_id=s.id):
        price.currency = "EUR"
    for at in (day, date(2025, 1, 31)):
        b.session.add(FxRate(currency="EUR", date=at, source=FxSource.BOI, rate_to_ils=D(1)))
    b.session.flush()


def with_rates(b: Book) -> Book:
    """4 shekels to the dollar all along, so a dollar figure is the shekel one over 4."""
    for day in (date(2023, 12, 31), date(2024, 1, 1), date(2024, 12, 31), date(2025, 1, 1),
                date(2025, 1, 31)):  # fmt: skip
        if b.session.get(FxRate, ("USD", day, FxSource.BOI)) is None:  # rates aren't per portfolio
            b.session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=D(4)))
            b.session.flush()
    b.session.flush()
    return b


def costs(b: Book, currency: str = "ILS", account: Account | None = None,
          group: PortfolioGroup | None = None) -> CostsOut:  # fmt: skip
    return analytics.costs(b.session, b.portfolio, end=END, currency=currency, group=group,
                           account_id=account.id if account else None)  # fmt: skip


def year(out: CostsOut, y: int = 2025, account: Account | None = None) -> YearCostsOut:
    rows = out.totals if account is None else out.rows
    return next(r for r in rows if r.year == y and (account is None or r.account_id == account.id))


# --- the examples: each builds a book and returns it with the accounts of interest ---


def full_fee(session: Session) -> Book:
    """One fund with a fee, held all January 2025; a commission of 5."""
    b = with_rates(Book(session))
    buy(b, b.account, fund(b, "1", "1"), date(2025, 1, 1), "5")
    return b


def one_without_a_fee(session: Session) -> Book:
    """A fund with a fee and one with none, both held all January."""
    b = with_rates(Book(session))
    buy(b, b.account, fund(b, "1", "1"), date(2025, 1, 1))
    buy(b, b.account, fund(b, "2", None), date(2025, 1, 1))
    return b


def a_day_unvalued_in_one_of_two(session: Session) -> Book:
    """Account A: a fund priced all January. Account B: a fund held from 1 January, quoted in
    euros, with a euro rate only from the 20th: its first 19 days are left out for that holding
    alone."""
    b = with_rates(Book(session))
    buy(b, b.account, fund(b, "1", "1"), date(2025, 1, 1))
    other = b.add_account("B")
    late = fund(b, "2", "1", {date(2025, 1, 20): D(100), date(2025, 1, 31): D(100)})
    in_euros_from(b, late, date(2025, 1, 20))
    arrive(b, other, late, date(2025, 1, 1))
    return b


def no_funds(session: Session) -> Book:
    """A pension that only pays a management fee, and a bank holding a stock."""
    b = with_rates(Book(session))
    pension = b.add_account("Pension")
    pension.account_kind = AccountKind.PENSION
    b.add(pension, None, date(2025, 1, 10), TransactionType.FEE_MGMT, None, "-12")
    stock = b.security("3", FLAT)
    stock.kind = SecurityKind.STOCK
    buy(b, b.account, stock, date(2025, 1, 1), "2")
    b.session.flush()
    return b


def funds_all_without_a_fee(session: Session) -> Book:
    b = with_rates(Book(session))
    buy(b, b.account, fund(b, "1", None), date(2025, 1, 1), "5")
    buy(b, b.account, fund(b, "2", None), date(2025, 1, 1))
    return b


def fund_with_a_fee_and_no_price(session: Session) -> Book:
    """Held, a fee figure, but not one price (nor a cost): nothing to count, and no average value
    either."""
    b = with_rates(Book(session))
    arrive(b, b.account, fund(b, "1", "1", {}), date(2025, 1, 1), "5")
    return b


def a_minimum_on_one_side_of_the_year(session: Session) -> Book:
    """A fund with a fee held from 01/01/2024; a second, with no fee, from 01/01/2025: this
    January is a minimum, the same days last year are complete."""
    b = with_rates(Book(session))
    buy(b, b.account, fund(b, "1", "1"), date(2024, 1, 1))
    buy(b, b.account, fund(b, "2", None), date(2025, 1, 1))
    return b


EXAMPLES: list[Callable[[Session], Book]] = [
    full_fee, one_without_a_fee, a_day_unvalued_in_one_of_two, no_funds, funds_all_without_a_fee,
    fund_with_a_fee_and_no_price, a_minimum_on_one_side_of_the_year,
]  # fmt: skip


# --- by hand ---


def test_a_fund_with_a_fee_is_in_the_total(session: Session) -> None:
    out = costs(full_fee(session))
    row = year(out)
    assert (row.trading, row.account_fees, row.crypto) == (D(5), D(0), D(0))
    assert row.fund_fees_state == "full" and row.total_is_minimum is False
    assert near(row.fund_fees, JAN)  # 31 days of 1,000 at 1%: 310 / 365
    assert row.total == D(5) + row.fund_fees  # the types add up to the total, exactly
    assert near(row.total, 5 + D(310) / 365)
    # The month-end value is 1,000.
    assert row.share == pytest.approx(float((5 + D(310) / 365) / 1000))
    assert (row.funds_without_fee, row.funds_unvalued) == ([], [])
    assert row.fund_fees_share == pytest.approx(float(JAN / 1000))
    assert out.all_time is not None and out.all_time.total == row.total  # 2024 had none
    assert out.to_date is not None
    assert near(out.to_date.pace, (5 + D(310) / 365) * 365 / 31)
    assert out.to_date.total_is_minimum is False


def test_one_fund_without_a_fee_makes_a_minimum_and_is_named(session: Session) -> None:
    b = one_without_a_fee(session)
    two = session.query(Security).filter_by(tase_number="2").one()
    out = costs(b)
    row = year(out)
    assert row.fund_fees_state == "minimum" and row.total_is_minimum is True
    assert near(row.fund_fees, JAN)  # only the fund with a fee: 310 / 365, not 620 / 365
    assert row.total == row.fund_fees  # nothing was paid
    assert row.funds_without_fee == [two.id] and row.funds_unvalued == []
    assert out.all_time is not None and out.all_time.total_is_minimum is True
    assert out.all_time.funds_without_fee == [two.id]
    assert out.to_date is not None and out.to_date.pace is not None
    assert out.to_date.total_is_minimum  # so is the pace, by the same flag


def test_a_day_that_cant_be_valued_is_left_out_for_that_holding_only(session: Session) -> None:
    b = a_day_unvalued_in_one_of_two(session)
    second = next(a for a in session.query(Account).all() if a.display_name == "B")
    late = session.query(Security).filter_by(tase_number="2").one()
    out = costs(b)
    first_row, second_row = year(out, account=b.account), year(out, account=second)
    assert first_row.fund_fees_state == "full" and near(first_row.fund_fees, JAN)
    # B: the days 20 to 31 January, 12 of them; 1 to 19 January can't be valued.
    assert second_row.fund_fees_state == "minimum" and near(second_row.fund_fees, 12 * DAILY)
    assert second_row.funds_unvalued == [late.id] and second_row.funds_without_fee == []
    total = year(out)  # the scope: A's whole month and B's 12 days
    assert total.fund_fees_state == "minimum" and near(total.fund_fees, 43 * DAILY)
    assert total.funds_unvalued == [late.id]
    assert first_row.total_is_minimum is False and total.total_is_minimum is True
    # One account on its own: A is complete, B a minimum.
    assert costs(b, account=b.account).totals[-1].total_is_minimum is False
    assert costs(b, account=second).totals[-1].total_is_minimum is True


def test_an_account_with_no_fund_has_zero_and_no_mark(session: Session) -> None:
    b = no_funds(session)
    out = costs(b)
    row = year(out)
    assert (row.trading, row.account_fees) == (D(2), D(12))
    assert row.fund_fees == D(0) and row.fund_fees_state == "none"
    assert row.total == D(14) and row.total_is_minimum is False
    pension = next(a for a in session.query(Account).all() if a.display_name == "Pension")
    mine = year(out, account=pension)
    assert (mine.fund_fees, mine.fund_fees_state, mine.total) == (D(0), "none", D(12))
    # Costs paid to the pension provider are a paid cost; no fund fee is estimated for the same
    # thing (a pension holds no securities).
    assert mine.account_fees == D(12)


def test_funds_that_all_lack_a_fee_are_unknown_and_the_total_is_the_paid_costs(
    session: Session,
) -> None:
    b = funds_all_without_a_fee(session)
    out = costs(b)
    row = year(out)
    assert row.fund_fees is None and row.fund_fees_state == "unknown"
    assert row.fund_fees_share is None
    assert row.total == D(5) and row.total_is_minimum is True  # the paid costs, as a minimum
    assert len(row.funds_without_fee) == 2
    # 2,000 held at the month's end: the share of the paid costs, a minimum like the total.
    assert row.share == pytest.approx(5 / 2000)
    assert out.all_time is not None and out.all_time.fund_fees is None
    assert out.all_time.total == D(5) and out.all_time.total_is_minimum is True


def test_a_fund_that_can_never_be_valued_is_unknown_and_has_no_share(session: Session) -> None:
    out = costs(fund_with_a_fee_and_no_price(session))
    row = year(out)
    assert row.fund_fees is None and row.fund_fees_state == "unknown"
    assert row.total == D(5) and row.total_is_minimum is True
    assert len(row.funds_unvalued) == 1
    # No average value (a month-end can't be valued): never a share of a smaller base.
    assert row.average_value is None and row.share is None
    assert out.to_date is not None and out.to_date.share is None and out.to_date.pace_share is None


def test_the_pace_and_the_same_period_last_year_say_which_side_is_a_minimum(
    session: Session,
) -> None:
    b = a_minimum_on_one_side_of_the_year(session)
    out = costs(b)
    now, before = out.to_date, out.same_period_last_year
    assert now is not None and before is not None
    assert (now.start, now.end, before.start, before.end) == (
        date(2025, 1, 1), END, date(2024, 1, 1), date(2024, 1, 31))  # fmt: skip
    # The same fund with a fee over the same 31 days both years; this year's second fund has no
    # fee figure.
    assert near(now.fund_fees, JAN) and near(before.fund_fees, JAN)
    assert now.total_is_minimum is True and before.total_is_minimum is False
    assert near(now.pace, JAN * 365 / 31) and now.pace is not None
    assert before.pace is None  # only the current year has a pace
    # Month-end values: 2,000 this January, 1,000 last.
    assert now.share == pytest.approx(float(JAN / 2000))
    assert before.share == pytest.approx(float(JAN / 1000))


def test_dollars_are_the_shekel_figures_over_the_rate(session: Session) -> None:
    b = a_day_unvalued_in_one_of_two(session)
    ils, usd = costs(b), costs(b, "USD")
    for a, z in ((year(ils), year(usd)), (ils.all_time, usd.all_time), (ils.to_date, usd.to_date)):
        assert a is not None and z is not None
        assert near(z.total, a.total / 4) and a.fund_fees_state == z.fund_fees_state
        assert z.fund_fees is not None and near(z.fund_fees, D(a.fund_fees or 0) / 4)
        assert a.share == pytest.approx(z.share)  # the same share in either currency


# --- everything agrees, over every example ---


def parts_add_up(r: YearCostsOut | CostSumOut) -> None:
    fees = r.fund_fees or D(0)
    assert r.total == r.trading + r.account_fees + r.crypto + fees
    assert r.total_is_minimum == (r.fund_fees_state in ("minimum", "unknown"))
    assert (r.fund_fees is None) == (r.fund_fees_state == "unknown")
    assert r.fund_fees_state != "none" or r.fund_fees == 0
    if r.fund_fees_state == "full":
        assert not r.funds_without_fee and not r.funds_unvalued
    if r.fund_fees_state in ("minimum", "unknown"):
        assert r.funds_without_fee or r.funds_unvalued


@pytest.mark.parametrize("build", EXAMPLES, ids=lambda f: f.__name__)
@pytest.mark.parametrize("currency", ["ILS", "USD"])
def test_every_place_shows_the_same_total(
    session: Session, build: Callable[[Session], Book], currency: str
) -> None:
    b = build(session)
    accounts = session.query(Account).all()
    scopes: list[tuple[str, dict[str, object]]] = [
        ("all", {}), ("group", {"group": PortfolioGroup.INVESTMENTS}),
        ("retirement", {"group": PortfolioGroup.RETIREMENT}),
        *[(a.display_name, {"account": a}) for a in accounts],
    ]  # fmt: skip
    for name, scope in scopes:
        out = costs(b, currency, **scope)  # type: ignore[arg-type]
        every = [*out.rows, *out.totals, *(x for x in (out.to_date, out.same_period_last_year,
                                                       out.all_time) if x)]  # fmt: skip
        for r in every:
            parts_add_up(r)
        # The scope's year rows are the accounts' rows added; a minimum anywhere is a minimum.
        for t in out.totals:
            mine = [r for r in out.rows if r.year == t.year]
            for key in ("trading", "account_fees", "crypto", "total"):
                assert near(getattr(t, key), sum((getattr(r, key) for r in mine), D(0))), name
            assert near(t.fund_fees or D(0), sum((r.fund_fees or D(0) for r in mine), D(0)))
            if any(r.total_is_minimum for r in mine):
                assert t.total_is_minimum, name
            assert t.total_is_minimum == any(r.total_is_minimum for r in mine) or not mine
        # All time is the years added; this year to date is the last year's row, the same days.
        if out.all_time is not None:
            assert near(out.all_time.total, sum((t.total for t in out.totals), D(0))), name
            assert out.all_time.total_is_minimum == any(t.total_is_minimum for t in out.totals)
        if out.to_date is not None and out.totals and out.totals[-1].year == END.year:
            last = out.totals[-1]
            assert (out.to_date.total, out.to_date.fund_fees, out.to_date.fund_fees_state) == (
                last.total,
                last.fund_fees,
                last.fund_fees_state,
            ), name
            assert out.to_date.share == last.share


def test_the_report_command_shows_the_page_totals(session: Session) -> None:
    from tik.analytics.report import costs_lines

    b = a_day_unvalued_in_one_of_two(session)
    out = costs(b)
    lines = costs_lines(b.loaded(), Market(session, b.portfolio.id), END, "ILS")
    scope = next(x for x in lines if x.startswith("All accounts 2025: "))
    total = year(out)
    assert f"total at least {total.total:,.2f} = " in scope
    assert f"fund fees (estimated) {total.fund_fees:,.2f}" in scope
    assert "days that couldn't be valued left out for S2" in scope


# --- scoping and returns ---


def test_another_portfolio_never_leaks_in(session: Session) -> None:
    mine = full_fee(session)
    other = with_rates(Book(session))  # a second portfolio, with a fund that has no fee
    other.portfolio.name = "Other"
    buy(other, other.account, fund(other, "11", None), date(2025, 1, 1), "9")
    assert mine.portfolio.id != other.portfolio.id
    row = year(costs(mine))
    assert row.fund_fees_state == "full" and near(row.total, 5 + D(310) / 365)
    theirs = year(costs(other))
    assert (theirs.fund_fees_state, theirs.total) == ("unknown", D(9))


def test_returns_are_the_same_with_and_without_fund_fees(session: Session) -> None:
    b = full_fee(session)
    market = Market(session, b.portfolio.id)
    loaded = b.loaded()
    before = {v: period_return(loaded, market, date(2025, 1, 1), END, "ILS", v)
              for v in (View.NET, View.GROSS_OF_FEES)}  # fmt: skip
    # Net and gross of fees differ by the paid costs alone (the 5 commission).
    assert before[View.NET] != before[View.GROSS_OF_FEES]
    s = session.query(Security).one()
    meta = session.get(FundMetadata, s.id)
    assert meta is not None
    meta.ter_pct = D("5")  # a larger fee changes the fund fees ...
    session.flush()
    (*_, row) = account_costs(loaded[0], market, END, "ILS")
    assert row.fund_fees_state is FundFeeState.FULL and near(row.fund_fees, 5 * JAN)
    after = {v: period_return(loaded, market, date(2025, 1, 1), END, "ILS", v)
             for v in (View.NET, View.GROSS_OF_FEES)}  # fmt: skip
    assert after == before  # ... and never the returns
    meta.ter_pct = None  # no fee figure at all: still the same
    session.flush()
    assert {v: period_return(loaded, market, date(2025, 1, 1), END, "ILS", v)
            for v in (View.NET, View.GROSS_OF_FEES)} == before  # fmt: skip


# --- speed: a day with no price costs no query ---


def _queries(session: Session, run: Callable[[], CostsOut]) -> tuple[int, CostsOut]:
    from sqlalchemy import event

    count = [0]

    def counted(*_: object) -> None:
        count[0] += 1

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", counted)
    try:
        result = run()
    finally:
        event.remove(engine, "before_cursor_execute", counted)
    return count[0], result


def _eight_years(session: Session, tag: str, never: int, late: int) -> Book:
    """Two accounts, 20 funds with a fee over 8 years: `never` are never priced, `late` are
    priced only from year 4, the rest always."""
    b = with_rates(Book(session))
    other = b.add_account("B")
    session.query(Import).update({"period_from": date(2018, 1, 1)})  # the accounts' T
    always = {date(2017, 12, 31): D(100), date(2025, 1, 31): D(100)}
    from_year_4 = {date(2021, 1, 1): D(100), date(2025, 1, 31): D(100)}
    for i in range(20):
        prices = {} if i < never else from_year_4 if i < never + late else always
        s = fund(b, f"{tag}{i:02d}", "1", prices)
        buy(b, b.account if i % 2 else other, s, date(2018, 1, 1))
    return b


def test_days_with_no_price_cost_no_query(session: Session) -> None:
    import time

    counts, seconds = {}, {}
    for name, never, late in (("priced", 0, 0), ("never", 1, 0), ("late", 0, 5)):
        b = _eight_years(session, name, never, late)
        session.commit()
        session.expunge_all()  # as in a request: no Security object is held in memory
        started = time.perf_counter()
        portfolio = b.portfolio
        counts[name], out = _queries(
            session,
            partial(analytics.costs, session, portfolio, END, "ILS", None, None),
        )
        assert min(r.year for r in out.totals) == 2018 and not out.problems
        seconds[name] = time.perf_counter() - started
    # The same number of queries however many days can't be valued (a few more for the
    # securities' own tables, never one per day: 8 years are about 2,900 days a fund).
    assert counts["never"] <= counts["priced"] + 10, counts
    assert counts["late"] <= counts["priced"] + 10, counts
    assert max(seconds.values()) < 15, seconds


def test_estimated_days_cost_no_query(session: Session) -> None:
    """Two prices years apart (every day between is an estimate) take as many queries as a
    price every month end, where no value the page shows is one (old#410)."""
    counts, estimated = {}, {}
    month_ends = [d for d in (date(2017, 12, 31) + timedelta(days=n) for n in range(2600))
                  if (d + timedelta(days=1)).day == 1]  # fmt: skip
    for name, days in (("monthly", month_ends), ("sparse", [])):
        b = _eight_years(session, name, 0, 0)
        for s in session.query(Security).filter(Security.tase_number.startswith(name)):
            session.add_all(
                Price(security_id=s.id, date=d, source=PriceSource.HOLDINGS_REPORT, close=D(100),
                      currency="ILS", unit=PriceUnit.MAJOR)
                for d in days
            )  # fmt: skip
        session.commit()
        session.expunge_all()
        counts[name], out = _queries(
            session, partial(analytics.costs, session, b.portfolio, END, "ILS", None, None)
        )
        assert not out.problems
        estimated[name] = sum(a.days for a in out.approximate)
    assert estimated["sparse"] > 1000 + estimated["monthly"], estimated
    assert counts["sparse"] <= counts["monthly"] + 10, counts
    assert counts["sparse"] < 400, counts


def test_a_price_is_computed_once_per_security_and_day(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = Book(session)
    ends = (date(2024, 1, 1), date(2024, 12, 31))
    one, two = (b.security(n, dict.fromkeys(ends, p)) for n, p in (("1", D(100)), ("2", D(200))))
    computed: list[date] = []
    quote = PriceTable.quote

    def counted(table: PriceTable, day: date) -> PriceQuote:
        computed.append(day)
        return quote(table, day)

    monkeypatch.setattr(PriceTable, "quote", counted)
    market = Market(session, b.portfolio.id)
    days = (date(2024, 6, 1), date(2024, 6, 2))
    for _ in range(3):
        for day in days:
            assert market.quote(one.id, day).price == 100
            assert market.quote(two.id, day).price == 200
    assert sorted(computed) == [days[0], days[0], days[1], days[1]]


def test_a_price_first_looked_up_unrecorded_is_still_recorded_later(session: Session) -> None:
    b = Book(session)
    s = b.security("1", {date(2024, 1, 1): D(100), date(2024, 12, 31): D(120)})
    market = Market(session, b.portfolio.id)
    day = date(2024, 6, 1)
    with market.unrecorded():
        first = market.quote(s.id, day)
    assert market.approximate_values() == []
    mark = market.mark()
    assert market.quote(s.id, day) == first
    market.forget_since(mark)
    assert market.approximate_values() == []
    assert market.quote(s.id, day) == first
    (value,) = market.approximate_values()
    assert (value.name, value.kind, value.days) == ("S1 (1)", "estimated", 1)


# --- accounts left out, and a fund held short ---


def test_an_account_that_cant_be_computed_makes_the_totals_it_misses_a_minimum(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.analytics.market import MarketError

    b = full_fee(session)
    late = b.add_account("Late")  # begins on 1 January 2025
    session.query(Import).filter(Import.account_id == late.id).update(
        {"period_from": date(2025, 1, 1)})  # fmt: skip
    buy(b, late, fund(b, "7", "1"), date(2025, 1, 1))
    real = analytics.account_costs

    def failing(d, *args, **kw):  # type: ignore[no-untyped-def]
        if d.account.id == late.id:
            raise MarketError("no price", "no_price")
        return real(d, *args, **kw)

    monkeypatch.setattr(analytics, "account_costs", failing)
    out = costs(b)
    # 2024: Late wasn't known yet, so nothing is missing; 2025 is at least what the bank cost.
    assert (year(out, 2024).accounts_left_out, year(out, 2024).total_is_minimum) == ([], False)
    row = year(out, 2025)
    assert row.accounts_left_out == [late.id] and row.total_is_minimum is True
    assert row.fund_fees_state == "full" and near(row.total, 5 + D(310) / 365)
    assert out.to_date is not None and out.to_date.accounts_left_out == [late.id]
    assert out.to_date.total_is_minimum and out.to_date.pace is not None
    assert out.all_time is not None and out.all_time.total_is_minimum
    # The period a year earlier ended before it began.
    before = out.same_period_last_year
    assert before is not None and before.accounts_left_out == [] and not before.total_is_minimum
    assert all(r.accounts_left_out == [] for r in out.rows)


def test_an_account_is_missing_only_from_periods_it_overlaps(session: Session) -> None:
    from tik.analytics.costs import left_out_by, left_out_entry
    from tik.analytics.flows import AccountData
    from tik.db.enums import CashModel, ImportStatus, Institution, ReportKind

    # Unknown days overlap everything; known ones need an overlap with the period.
    left = [(1, date(2025, 1, 1), date(2025, 6, 30)), (2, None, None)]
    assert left_out_by(left, date(2024, 1, 1), date(2024, 12, 31)) == frozenset({2})
    assert left_out_by(left, date(2025, 3, 1), date(2025, 3, 31)) == frozenset({1, 2})
    assert left_out_by(left, date(2025, 7, 1), date(2025, 12, 31)) == frozenset({2})

    # An account valued only to 30/06/2024 that fails: missing from 2024, not from 2025.
    b = full_fee(session)
    (data,) = b.loaded()
    data.health.valued_to = date(2024, 6, 30)
    entry = left_out_entry(session, data, END)
    assert entry == (b.account.id, date(2024, 1, 1), date(2024, 6, 30))
    assert left_out_by([entry], date(2024, 1, 1), date(2024, 12, 31)) == {b.account.id}
    assert left_out_by([entry], date(2025, 1, 1), date(2025, 12, 31)) == frozenset()
    # With incomplete data but a known opening (the status fails) it is still dated.
    data.health.valued_to = None
    data.health.fail("x", "incomplete")
    assert left_out_entry(session, data, END) == (b.account.id, date(2024, 1, 1), END)
    # An account with nothing imported has nothing to be missing.
    empty = Account(portfolio_id=b.portfolio.id, institution=Institution.OTSAR,
                    display_name="Empty", account_kind=AccountKind.BANK_SECURITIES,
                    cash_model=CashModel.OUTSIDE, base_currency="ILS")  # fmt: skip
    session.add(empty)
    session.flush()
    assert left_out_entry(session, AccountData.load(session, empty), END) is None
    # With a holdings report and no transactions yet it has: its assets are in no average.
    session.add(Import(portfolio_id=b.portfolio.id, account_id=empty.id,
                       institution=Institution.OTSAR, report_kind=ReportKind.HOLDINGS,
                       file_name="h", file_sha256="h" * 64, raw_path="x",
                       imported_at=datetime.now(UTC), as_of=date(2025, 6, 30),
                       status=ImportStatus.COMMITTED))  # fmt: skip
    session.flush()
    entry = left_out_entry(session, AccountData.load(session, empty), END)
    assert entry == (empty.id, None, END)
    assert left_out_by([entry], date(2025, 1, 1), date(2025, 12, 31)) == {empty.id}


def test_no_share_while_an_account_is_left_out(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A holds 1,000 and paid 10; the account left out holds 100,000 and paid 1. "At least
    10 / 1,000" would be false (the truth is 11 / 101,000), so there is no share at all; the
    totals and the pace in shekels stay minimums."""
    from tik.analytics.market import MarketError

    b = with_rates(Book(session))
    stock = b.security("5", FLAT)
    stock.kind = SecurityKind.STOCK
    b.add(b.account, stock, date(2025, 1, 1), TransactionType.BUY, "10", "-1000", "10")
    big = b.add_account("Big")
    b.add(big, stock, date(2025, 1, 1), TransactionType.BUY, "1000", "-100000", "1")
    whole = costs(b)
    assert year(whole).share == pytest.approx(11 / 101000)  # when nothing is left out
    real = analytics.account_costs

    def failing(d, *args, **kw):  # type: ignore[no-untyped-def]
        if d.account.id == big.id:
            raise MarketError("no price", "no_price")
        return real(d, *args, **kw)

    monkeypatch.setattr(analytics, "account_costs", failing)
    out = costs(b)
    row = year(out)
    assert row.total == D(10) and row.total_is_minimum is True
    assert row.accounts_left_out == [big.id]
    assert row.average_value == D(1000) and row.share is None  # never 10 / 1,000
    assert row.fund_fees_share is None
    assert out.to_date is not None and out.all_time is not None
    for sum_ in (out.to_date, out.all_time):
        assert sum_.share is None and sum_.pace_share is None and sum_.total == D(10)
    assert out.to_date.pace is not None and near(out.to_date.pace, D(10) * 365 / 31)
    # The accounts' own rows are exact.
    assert year(out, account=b.account).share == pytest.approx(0.01)
    # A minimum from fund fees alone keeps its share.
    funds = one_without_a_fee(session)
    assert year(costs(funds)).total_is_minimum and year(costs(funds)).share is not None


def test_a_fund_held_short_pays_no_fund_fee(session: Session) -> None:
    b = with_rates(Book(session))
    short, held = fund(b, "1", "1"), fund(b, "2", None)  # the short one even has no fee figure
    b.add(b.account, short, date(2025, 1, 1), TransactionType.SELL, "-10", "1000")
    row = year(costs(b))
    assert (row.fund_fees, row.fund_fees_state, row.funds_without_fee) == (D(0), "none", [])
    assert row.total_is_minimum is False
    # Beside a fund held long, only the long one counts, and the sum is complete.
    other = b.add_account("Long")
    buy(b, other, fund(b, "3", "1"), date(2025, 1, 1))
    assert held is not None
    full = year(costs(b))
    assert full.fund_fees_state == "full" and near(full.fund_fees, JAN)


def test_the_report_names_an_account_left_out_and_never_prints_at_least_n_a(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.analytics import report
    from tik.analytics.market import MarketError

    b = full_fee(session)
    late = b.add_account("Late")
    real = report.account_costs

    def failing(d, *args, **kw):  # type: ignore[no-untyped-def]
        if d.account.id == late.id:
            raise MarketError("no price", "no_price")
        return real(d, *args, **kw)

    monkeypatch.setattr(report, "account_costs", failing)
    lines = report.costs_lines(b.loaded(), Market(session, b.portfolio.id), END, "ILS")
    scope = next(x for x in lines if x.startswith("All accounts 2025: "))
    assert "total at least " in scope and scope.endswith("costs missing (all or in part) for Late")
    # 2024 holds nothing: no average value, so no share, and no "at least n/a".
    assert not any("n/a" in x for x in lines)
    assert next(x for x in lines if x.startswith("Bank 2024:")).endswith(
        "fund fees (estimated) 0.00"
    )
