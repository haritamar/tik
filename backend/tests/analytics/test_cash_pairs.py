"""A confirmed cash pair between two of the portfolio's accounts, against hand-computed values.

Two inside-cash accounts of one portfolio, holding USD (rate 4.0 until 02/03, then 4.4):
  A: 03/02 deposit 1,000 USD from outside (4,000 ILS in), 03/03 (Mon) withdrawal of 1,000 USD
  B: 04/03 (Tue) deposit of 1,000 USD (or 995)
The 1,000 USD sit at 4.0 and then 4.4, so the portfolio gains 400 ILS whichever account holds them.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy.orm import Session

from tik.analytics.flows import Flow, cancelled_pairs, external_flows, load_scope, scope_flows
from tik.analytics.market import Market
from tik.analytics.periods import change, period_return
from tik.analytics.series import Freq, value_series
from tik.db.enums import FxSource, TransactionType
from tik.db.models import FxRate, Portfolio, Transaction
from tik.reconcile.transfers import confirm_pair

from ..marketdata.conftest import session, settings
from ..test_cash_pairs import cash, inside

__all__ = ["session", "settings"]

W, DEP = TransactionType.CASH_WITHDRAWAL, TransactionType.CASH_DEPOSIT
D_ = date
END = date(2025, 3, 31)


class World:
    def __init__(self, session: Session, arrives: str = "1000") -> None:
        self.session = session
        self.portfolio = Portfolio(name="Portfolio")
        session.add(self.portfolio)
        session.flush()
        self.a = inside(session, self.portfolio, "A")
        self.b = inside(session, self.portfolio, "B")
        for a in (self.a, self.b):
            a.base_currency = "USD"
        for n in range(date(2025, 1, 1).toordinal(), END.toordinal() + 1):
            day = date.fromordinal(n)
            rate = D("4.0") if day < date(2025, 3, 3) else D("4.4")
            session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=rate))
        cash(session, self.a, DEP, D_(2025, 2, 3), "1000", "USD")
        self.out = cash(session, self.a, W, D_(2025, 3, 3), "1000", "USD")
        self.inn = cash(session, self.b, DEP, D_(2025, 3, 4), arrives, "USD")
        session.flush()

    def confirm(self) -> None:
        confirm_pair(self.session, self.portfolio.id, self.out.id, self.inn.id)

    def flows(self, scope: object = None) -> list[Flow]:
        market = Market(self.session, self.portfolio.id)
        return external_flows(self.session, market, scope or self.portfolio,
                              date.min, END)  # type: ignore[arg-type]  # fmt: skip

    def series(self) -> dict[date, tuple[D, D]]:
        loaded = load_scope(self.session, self.portfolio)
        points = value_series(
            loaded, Market(self.session, self.portfolio.id), date.min, END, Freq.DAY
        )
        return {p.day: (p.value, p.contributions) for p in points}


def kinds(flows: list[Flow]) -> list[tuple[date, D, str]]:
    return [(f.day, f.amount, f.kind) for f in flows]


def test_confirmed_pair_is_no_external_flow_at_the_total(session: Session) -> None:
    w = World(session)
    start = D_(2025, 1, 1)
    assert kinds(w.flows()) == [  # unconfirmed: two flows (account A's, then B's)
        (start, D(0), "opening"),
        (D_(2025, 2, 3), D(-4000), "CASH_DEPOSIT"),
        (D_(2025, 3, 3), D(4400), "CASH_WITHDRAWAL"),
        (END, D(0), "closing"),
        (start, D(0), "opening"),
        (D_(2025, 3, 4), D(-4400), "CASH_DEPOSIT"),
        (END, D(4400), "closing"),
    ]
    w.confirm()
    assert kinds(w.flows()) == [
        (start, D(0), "opening"),
        (D_(2025, 2, 3), D(-4000), "CASH_DEPOSIT"),
        (END, D(0), "closing"),
        (start, D(0), "opening"),
        (END, D(4400), "closing"),
    ]


def test_each_account_keeps_its_side_as_a_flow(session: Session) -> None:
    w = World(session)
    before = {a.id: kinds(w.flows(a)) for a in (w.a, w.b)}
    w.confirm()
    assert {a.id: kinds(w.flows(a)) for a in (w.a, w.b)} == before
    assert (D_(2025, 3, 3), D(4400), "CASH_WITHDRAWAL") in before[w.a.id]
    assert (D_(2025, 3, 4), D(-4400), "CASH_DEPOSIT") in before[w.b.id]
    # A list of one account is a scope of one side: nothing cancels.
    assert kinds(w.flows([w.b])) == before[w.b.id]  # type: ignore[arg-type]


def test_value_series_has_no_dip(session: Session) -> None:
    w = World(session)
    apart = w.series()
    assert apart[D_(2025, 3, 3)] == (D(0), D(-400))  # unconfirmed: out of the portfolio
    w.confirm()
    s = w.series()
    assert s[D_(2025, 3, 2)] == (D(4000), D(4000))
    assert s[D_(2025, 3, 3)] == (D(4400), D(4000))  # in transit: still 1,000 USD at 4.4
    assert s[D_(2025, 3, 4)] == (D(4400), D(4000))  # arrived
    assert s[END] == (D(4400), D(4000))
    assert min(v for v, _ in s.values() if v) == D(4000)  # nothing under what was put in


def test_twr_equals_the_return_without_the_move(session: Session) -> None:
    w = World(session)
    market = Market(session, w.portfolio.id)
    loaded = load_scope(session, w.portfolio)
    unconfirmed = period_return(loaded, market, date.min, END)
    w.confirm()
    confirmed = period_return(
        load_scope(session, w.portfolio), Market(session, w.portfolio.id), date.min, END
    )
    assert confirmed is not None and unconfirmed is not None
    # 4,000 became 4,400 and nothing else happened.
    assert confirmed.twr.rate == pytest.approx(0.10)
    assert unconfirmed.twr.rate == pytest.approx(0.10)  # two neutral flows end the same
    only_a = period_return(
        load_scope(session, w.a), Market(session, w.portfolio.id), date.min, D_(2025, 3, 2)
    )
    assert only_a is not None and only_a.twr.rate == pytest.approx(0.0)
    assert confirmed.mwr.rate is not None


def test_a_difference_shows_as_a_loss_not_a_flow(session: Session) -> None:
    w = World(session, arrives="995")  # 0.5% short
    w.confirm()
    flows = w.flows()
    assert not [f for f in flows if f.day in (D_(2025, 3, 3), D_(2025, 3, 4))]
    assert (END, D("4378"), "closing") in kinds(flows)  # 995 x 4.4
    s = w.series()
    assert s[D_(2025, 3, 3)][0] == D(4400)  # the 1,000 that left, in transit
    assert s[D_(2025, 3, 4)][0] == D(4378)  # the cost of the move, as a loss
    loaded = load_scope(session, w.portfolio)
    market = Market(session, w.portfolio.id)
    moved = change(loaded, market, date.min, END)
    assert moved is not None
    assert (moved.deposits, moved.closing, moved.gain) == (D(4000), D(4378), D(378))
    result = period_return(loaded, market, date.min, END)
    assert result is not None and result.twr.rate == pytest.approx(4378 / 4000 - 1)


def test_unconfirmed_pair_is_still_two_flows(session: Session) -> None:
    w = World(session)
    moved = change(load_scope(session, w.portfolio), Market(session, w.portfolio.id), date.min, END)
    assert moved is not None
    # In 4,000, out 4,400 and in again 4,400: net deposits 4,000, and the 400 is the gain.
    assert (moved.deposits, moved.closing, moved.gain) == (D(4000), D(4400), D(400))
    flows = w.flows()
    assert [f.amount for f in flows if f.kind.startswith("CASH")] == [D(-4000), D(4400), D(-4400)]


def test_pair_must_still_match(session: Session) -> None:
    w = World(session)
    w.confirm()
    rows = [w.out, w.inn]
    assert cancelled_pairs(rows) == {w.out.transfer_ref}
    assert cancelled_pairs(rows[:1]) == set()  # one side only
    w.inn.amount_ccy = D(900)  # a re-import changed it
    assert cancelled_pairs(rows) == set()
    w.inn.amount_ccy = D(1000)
    w.inn.currency = "ILS"
    assert cancelled_pairs(rows) == set()
    w.inn.currency = "USD"
    w.inn.value_date = D_(2025, 3, 2)  # before the withdrawal
    assert cancelled_pairs(rows) == set()
    w.inn.value_date = D_(2025, 3, 20)  # beyond the window
    assert cancelled_pairs(rows) == set()
    w.inn.value_date = D_(2025, 3, 4)
    w.inn.account_id = w.out.account_id
    assert cancelled_pairs(rows) == set()
    w.inn.account_id = w.b.id
    w.inn.type = TransactionType.CASH_WITHDRAWAL
    assert cancelled_pairs(rows) == set()


def test_same_day_pair_and_per_security_ignore(session: Session) -> None:
    w = World(session)
    w.inn.value_date = w.out.value_date
    w.confirm()
    loaded = load_scope(session, w.portfolio)
    assert not [f for f in scope_flows(loaded, Market(session, w.portfolio.id), date.min, END)
                if f.day == D_(2025, 3, 3)]  # fmt: skip
    s = w.series()
    assert s[D_(2025, 3, 3)] == (D(4400), D(4000))
    # A security's scope has no cash flows and no transit.
    only = scope_flows(loaded, Market(session, w.portfolio.id), date.min, END, security_id=999_999)
    assert {f.kind for f in only} == {"opening", "closing"} and not any(f.amount for f in only)


def test_transaction_total_flows_exclude_the_pair(session: Session) -> None:
    w = World(session)
    w.confirm()
    rows = session.query(Transaction).order_by(Transaction.id).all()
    assert cancelled_pairs(rows) == {w.out.transfer_ref}


def test_the_average_value_counts_cash_in_transit_across_a_month_end(session: Session) -> None:
    from tik.analytics.costs import average_value, windows

    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    a, b = inside(session, portfolio, "A"), inside(session, portfolio, "B")
    for acct in (a, b):
        acct.base_currency = "USD"
    for n in range(date(2025, 1, 1).toordinal(), date(2025, 4, 30).toordinal() + 1):
        session.add(FxRate(currency="USD", date=date.fromordinal(n), source=FxSource.BOI,
                           rate_to_ils=D(4)))  # fmt: skip
    cash(session, a, DEP, D_(2025, 1, 15), "1000", "USD")
    out = cash(session, a, W, D_(2025, 3, 28), "1000", "USD")
    inn = cash(session, b, DEP, D_(2025, 4, 1), "1000", "USD")
    session.flush()
    confirm_pair(session, portfolio.id, out.id, inn.id)
    loaded = load_scope(session, portfolio)
    parts = windows(loaded, date(2025, 1, 1), date(2025, 4, 30))
    # Month ends: 31/01 and 28/02 in A, 31/03 in transit, 30/04 in B: 4,000 USD at 4 each time.
    # Valuing the accounts one by one would leave 31/03 at 0 and give 3,000.
    assert average_value(parts, Market(session, portfolio.id)) == D(4000)


def test_transit_counts_only_once_the_sending_window_reaches_the_send_day(session: Session) -> None:
    """A is valued only to 20/03 (an earlier window, as in last year's); it sends cash on 28/03
    that B gets on 01/04. At 31/03 A is valued at 20/03 and still holds the cash, so the pair in
    transit would count it twice: it counts once (4,000), not twice (5,000)."""
    from tik.analytics.costs import average_value

    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    a, b = inside(session, portfolio, "A"), inside(session, portfolio, "B")
    for acct in (a, b):
        acct.base_currency = "USD"
    for n in range(date(2025, 1, 1).toordinal(), date(2025, 4, 30).toordinal() + 1):
        session.add(FxRate(currency="USD", date=date.fromordinal(n), source=FxSource.BOI,
                           rate_to_ils=D(4)))  # fmt: skip
    cash(session, a, DEP, D_(2025, 1, 15), "1000", "USD")
    out = cash(session, a, W, D_(2025, 3, 28), "1000", "USD")
    inn = cash(session, b, DEP, D_(2025, 4, 1), "1000", "USD")
    session.flush()
    confirm_pair(session, portfolio.id, out.id, inn.id)
    da, db = load_scope(session, portfolio)
    parts = [(da, date(2025, 1, 1), date(2025, 3, 20)), (db, date(2025, 1, 1), date(2025, 4, 30))]
    assert average_value(parts, Market(session, portfolio.id)) == D(4000)


# --- a pair across a year end ----------------------------------------------------------------


def year_end_world(
    session: Session, currency: str, in_day: date
) -> tuple[Portfolio, list[Transaction]]:
    """A holds 1,000 (USD or ILS) from 15/12/2025 and sends it on Tuesday 30/12; B gets it on
    `in_day`. USD is 4.0 shekels up to 30/12 and 4.4 from 31/12."""
    from ..test_cash_pairs import cash as cash_row

    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    a, b = inside(session, portfolio, "A"), inside(session, portfolio, "B")
    for acct in (a, b):
        acct.base_currency = currency
    for n in range(date(2025, 1, 1).toordinal(), date(2026, 1, 31).toordinal() + 1):
        day = date.fromordinal(n)
        if session.get(FxRate, ("USD", day, FxSource.BOI)) is None:
            rate = D("4.0") if day < date(2025, 12, 31) else D("4.4")
            session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=rate))
    cash_row(session, a, DEP, D_(2025, 12, 15), "1000", currency)
    out = cash_row(session, a, W, D_(2025, 12, 30), "1000", currency)
    inn = cash_row(session, b, DEP, in_day, "1000", currency)
    session.flush()
    confirm_pair(session, portfolio.id, out.id, inn.id)
    return portfolio, [out, inn]


def notes(session: Session, portfolio: Portfolio, currency: str = "ILS") -> list[Any]:
    from tik.api.routes.analytics import _year_end_transfers

    loaded = load_scope(session, portfolio)
    years = {2025, 2026}
    return _year_end_transfers(loaded, date(2026, 1, 31), currency, years)


def test_a_usd_pair_across_a_year_end_gets_a_note_and_the_years_keep_their_figures(
    session: Session,
) -> None:
    from tik.analytics.periods import by_year

    portfolio, _ = year_end_world(session, "USD", D_(2026, 1, 2))
    (note,) = notes(session, portfolio)
    assert note.code == "year_end_transfer"
    assert note.params == {"from_account": "A", "to_account": "B", "out_date": "2025-12-30",
                           "in_date": "2026-01-02", "currency": "USD"}  # fmt: skip
    market = Market(session, portfolio.id)
    loaded = load_scope(session, portfolio)
    years = by_year(loaded, market, date(2026, 1, 31))
    # The year returns, as computed before: the move from 4.0 to 4.4 is in neither year...
    assert [(y.start.year, y.twr.rate) for y in years] == [
        (2025, pytest.approx(0.0)), (2026, pytest.approx(0.0))]  # fmt: skip
    # ...yet the whole history has it: 4,000 became 4,400.
    whole = period_return(loaded, market, date.min, date(2026, 1, 31))
    assert whole is not None and whole.twr.rate == pytest.approx(0.10)
    # In dollars the money didn't move: no note.
    assert notes(session, portfolio, "USD") == []


def test_no_note_inside_one_year_or_for_shekels(session: Session) -> None:
    portfolio, _ = year_end_world(session, "USD", D_(2025, 12, 31))
    assert notes(session, portfolio) == []  # still 2025: both sides are one year's
    portfolio, _ = year_end_world(session, "ILS", D_(2026, 1, 2))
    assert notes(session, portfolio) == []  # shekels: nothing moves in the report's currency
    assert [n.code for n in notes(session, portfolio, "USD")] == ["year_end_transfer"]  # but in $
    # Both years must be among the rows shown.
    from tik.api.routes.analytics import _year_end_transfers

    assert (
        _year_end_transfers(load_scope(session, portfolio), date(2026, 1, 31), "USD", {2025}) == []
    )
