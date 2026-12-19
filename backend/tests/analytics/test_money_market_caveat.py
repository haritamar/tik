"""A money-market fund's days estimated between two known prices at most two months apart raise no
caveat (it tracks the Bank of Israel rate); a longer gap, or any other kind, keeps it."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics.market import Market
from tik.db.enums import KindSource, SecurityKind
from tik.marketdata.prices import within_months
from tik.reconcile.kind_questions import listed

from .helpers import Book


@pytest.mark.parametrize(
    ("earlier", "later", "within"),
    [
        (date(2025, 1, 10), date(2025, 3, 10), True),
        (date(2025, 1, 10), date(2025, 3, 11), False),
        (date(2024, 12, 31), date(2025, 2, 28), True),  # the last day of February
        (date(2024, 12, 31), date(2025, 3, 1), False),
        (date(2023, 12, 31), date(2024, 2, 29), True),  # a leap year
        (date(2025, 11, 15), date(2026, 1, 15), True),  # across a year end
        (date(2025, 11, 15), date(2026, 1, 16), False),
    ],
)
def test_within_two_calendar_months(earlier: date, later: date, within: bool) -> None:
    assert within_months(earlier, later, 2) is within


def _fund(book: Book, kind: SecurityKind, last: date, source: KindSource | None = None) -> int:
    sec = book.security("5100001", {date(2025, 1, 10): D(100), last: D(101)})
    sec.kind, sec.kind_source = kind, source
    book.session.flush()
    return sec.id


# The fund catalog's money market fund, and one in no list that the user said is one (#280).
@pytest.mark.parametrize("source", [None, KindSource.MANUAL])
def test_a_short_money_market_gap_is_no_caveat(session: Session, source: KindSource | None) -> None:
    assert not listed("5100001")
    book = Book(session)
    sid = _fund(book, SecurityKind.MONEY_MARKET, date(2025, 3, 10), source)
    market = Market(session, book.portfolio.id)
    quote = market.quote(sid, date(2025, 2, 10))
    assert quote.estimated_between == (date(2025, 1, 10), date(2025, 3, 10))
    assert D(100) < quote.price < D(101)  # still the same estimate, only not flagged
    assert market.approximate == set() and market.approximate_values() == []


@pytest.mark.parametrize(
    ("kind", "last"),
    [
        (SecurityKind.MONEY_MARKET, date(2025, 3, 11)),  # a day past two months
        (SecurityKind.MUTUAL_FUND, date(2025, 3, 10)),
        (SecurityKind.ETF, date(2025, 3, 10)),
    ],
)
def test_a_longer_gap_or_another_kind_keeps_the_caveat(
    session: Session, kind: SecurityKind, last: date
) -> None:
    book = Book(session)
    sid = _fund(book, kind, last)
    market = Market(session, book.portfolio.id)
    market.quote(sid, date(2025, 2, 10))
    assert [(v.kind, v.days) for v in market.approximate_values()] == [("estimated", 1)]
    assert len(market.approximate) == 1
