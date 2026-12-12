"""A fund's listing abroad is a verified source: its days raise no "approximate" caveat."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

from sqlalchemy.orm import Session

from tik.analytics.market import Market
from tik.db.enums import PriceSource, PriceUnit
from tik.db.models import Price

from .helpers import Book


def _price(book: Book, security_id: int, day: date, source: PriceSource) -> None:
    book.session.add(Price(security_id=security_id, date=day, source=source, close=D(100),
                           currency="ILS", unit=PriceUnit.MAJOR))  # fmt: skip
    book.session.flush()


def test_other_listing_days_are_not_approximate(session: Session) -> None:
    book = Book(session)
    sec = book.security("1100001", {})
    for day in (date(2025, 1, 2), date(2025, 3, 10)):
        _price(book, sec.id, day, PriceSource.OTHER_LISTING)
    market = Market(session, book.portfolio.id)
    quote = market.quote(sec.id, date(2025, 1, 2))
    assert quote.source is PriceSource.OTHER_LISTING
    assert market.approximate == set() and market.approximate_values() == []
    # A day estimated between two of its closes is still an estimate, and says so.
    market.quote(sec.id, date(2025, 2, 10))
    assert [(v.kind, v.days) for v in market.approximate_values()] == [("estimated", 1)]
    assert len(market.approximate) == 1


def test_other_kinds_keep_the_caveat(session: Session) -> None:
    book = Book(session)
    abroad = book.security("1100001", {})
    traded = book.security("1100002", {})
    _price(book, abroad.id, date(2025, 1, 2), PriceSource.OTHER_LISTING)
    _price(book, traded.id, date(2025, 1, 2), PriceSource.TRANSACTION)
    market = Market(session, book.portfolio.id)
    market.quote(abroad.id, date(2025, 1, 2))
    market.quote(traded.id, date(2025, 1, 2))
    assert [(v.name, v.kind) for v in market.approximate_values()] == [
        ("S1100002 (1100002)", "trade")
    ]
