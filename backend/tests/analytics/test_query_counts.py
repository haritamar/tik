"""Holdings reports that disagree cost no more queries, however many there are (#541). All
figures are invented."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from tests.analytics.test_known import World, d
from tik.api.routes import analytics
from tik.db.enums import CashModel, Institution, SplitSource, TransactionType
from tik.db.models import Account, Portfolio, Security, SecuritySplit
from tik.reconcile.health import AccountRows, account_health
from tik.reconcile.last_state import last_checked, stated

END = d(20, 12)
PAGES: dict[str, Callable[[Session, Portfolio], Any]] = {
    "summary": lambda s, p: analytics.summary(s, p, END),
    "chart": lambda s, p: analytics.series(s, p, None, END),
    "returns": lambda s, p: analytics.returns(s, p, "year", END),
    "returns by security": lambda s, p: analytics.returns(s, p, "security", END),
    "costs": lambda s, p: analytics.costs(s, p, END),
    "allocation": lambda s, p: analytics.allocation_figures(s, p, END, "ILS", None, None),
}


def disagreeing(session: Session, reports: int, securities: int) -> World:
    """Two accounts (the cash inside, and outside) that bought each security once, and whose
    reports each state other units. Half the securities are foreign, with a ticker only their
    trades could name, and got a free purchase that looks like a split; one has no currency."""
    w = World(session)
    held = []
    w.rate("USD", d(1, 12, 2024), "3.5")
    for i in range(securities):
        currency = "USD" if i % 2 else "ILS"
        s = w.security(f"11{i:05}", {d(1, 12, 2024): "100"}, currency)
        s.found_ticker = f"T{i}" if i % 2 else None
        held.append(s)
    held[0].currency = None
    for name, cash in (("A", CashModel.INSIDE), ("B", CashModel.OUTSIDE)):
        account = w.account(name, Institution.EXCELLENCE, cash)
        rows = w.file(account, period=(d(1, 1), d(31, 12)))
        for i, s in enumerate(held):
            w.row(rows, d(5, 1), TransactionType.BUY, "-100", s, "10")
            if i % 2:
                w.row(rows, d(6, 1), TransactionType.BUY, "0", s, "10")
    more_reports(w, 0, reports)
    return w


def more_reports(w: World, start: int, stop: int) -> None:
    held = w.session.query(Security).order_by(Security.id).all()
    for account in w.session.query(Account).order_by(Account.id).all():
        for n in range(start, stop):
            day = d(1, 2) + timedelta(days=7 * n)
            w.holdings(account, day, {s: str(20 + n) for s in held}, "1000")
    w.session.commit()


def queries(session: Session, run: Callable[[], object]) -> int:
    count = [0]

    def counted(*_: object) -> None:
        count[0] += 1

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", counted)
    try:
        run()
    finally:
        event.remove(engine, "before_cursor_execute", counted)
    return count[0]


def page_queries(session: Session, w: World, page: str) -> int:
    portfolio_id = w.portfolio.id
    session.expunge_all()  # as in a request: nothing is held in memory
    portfolio = session.get_one(Portfolio, portfolio_id)
    return queries(session, lambda: PAGES[page](session, portfolio))


@pytest.mark.parametrize("page", PAGES)
def test_more_reports_that_disagree_cost_no_more_queries(session: Session, page: str) -> None:
    w = disagreeing(session, 3, 4)
    few = page_queries(session, w, page)
    w.portfolio = session.query(Portfolio).one()
    more_reports(w, 3, 15)
    many = page_queries(session, w, page)
    assert many == few, (few, many)


@pytest.mark.parametrize("securities", [4, 16])
def test_finding_the_state_that_passes_reads_nothing_per_step(
    session: Session, securities: int
) -> None:
    w = disagreeing(session, 20, securities)
    accounts = [a.id for a in session.query(Account).filter_by(portfolio_id=w.portfolio.id)]
    session.expunge_all()
    for account_id in accounts:
        health = account_health(session, session.get_one(Account, account_id))
        assert health.status == "fail"
        # When each report was imported; and what the first passing check asks of the data's end.
        assert queries(session, lambda h=health: last_checked(session, h)) <= 5  # type: ignore[misc]


def test_a_state_checked_over_the_rows_read_before_is_the_same(session: Session) -> None:
    w = disagreeing(session, 4, 5)
    s = session.query(Security).filter_by(tase_number="1100001").one()
    session.add(
        SecuritySplit(security_id=s.id, date=d(6, 1), ratio=D(2), source=SplitSource.MANUAL)
    )
    session.flush()
    days = [d(1, 2) + timedelta(days=7 * n) for n in range(4)]
    seen: set[str] = set()
    for account in session.query(Account).filter_by(portfolio_id=w.portfolio.id):
        rows = AccountRows(session, account)
        for until in (None, d(31, 12), days[2], d(1, 1)):
            for without in (frozenset[Any](), frozenset(days[1:]), frozenset(days)):
                again = account_health(session, account, until, without, rows)
                fresh = account_health(session, account, until, without)
                assert again == fresh
                seen |= {m.code for m in fresh.messages}
        found = last_checked(session, account_health(session, account))
        assert found is not None and found.ignored == frozenset(days[1:])
        named = [m for m in found.health.messages if m.code == "split_unlisted"]
        assert [m.params["security_name"] for m in named] == ["S1100003"]  # the other is recorded
        health = account_health(session, account)
        assert [x.day for x in stated(session, health, END)] == days[::-1]
    assert {"holdings_differ", "currency_unknown", "split_unlisted"} <= seen
