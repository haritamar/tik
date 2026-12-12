"""Returns per tag: a tag's securities across accounts, one-security tags equal that security's
return, overlap, the untagged and cash rows. Invented data."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics.flows import AccountData, AnalyticsError, View, external_flows
from tik.analytics.market import Market, MarketError
from tik.analytics.periods import TagGroup, by_security, by_tag, period_return
from tik.analytics.returns import xirr
from tik.db.enums import CashModel, TransactionType
from tik.db.models import Import, Security, Transaction
from tik.reconcile.transfers import confirm_pair

from .helpers import END, PRICES, Book, add_cpi

BUY, SELL, DEPOSIT = TransactionType.BUY, TransactionType.SELL, TransactionType.CASH_DEPOSIT


@pytest.fixture
def book(session: Session) -> Book:
    b = Book(session)
    other = b.add_account("Other")
    x = b.security("2100001", PRICES)
    y = b.security("2100002", PRICES)
    z = b.security("2100003", PRICES)
    b.add(b.account, x, date(2024, 6, 10), BUY, "10", "-1000")
    b.add(other, x, date(2024, 9, 10), BUY, "5", "-550")
    b.add(b.account, y, date(2024, 7, 1), BUY, "4", "-420")
    b.add(other, y, date(2025, 3, 1), SELL, "-2", "260")
    b.add(other, z, date(2025, 1, 5), BUY, "3", "-350")
    b.add(b.account, None, date(2025, 2, 1), TransactionType.FEE_CUSTODY, None, "-20")
    return b


def ids(book: Book) -> tuple[int, int, int]:
    secs = book.session.query(Security).order_by(Security.id).all()
    return secs[0].id, secs[1].id, secs[2].id


def test_a_tag_across_accounts_and_the_rest(book: Book) -> None:
    session, market = book.session, Market(book.session, book.portfolio.id)
    x, y, z = ids(book)
    loaded = book.loaded()
    tags = [
        TagGroup(1, "Alpha", frozenset({x, y})),  # across both accounts
        TagGroup(2, "Solo", frozenset({x})),  # one security: its own return
        TagGroup(3, "Empty", frozenset({999})),  # holds nothing: left out
    ]
    rows = by_tag(session, loaded, market, date.min, END, tags)
    assert [(r.kind, r.name) for r in rows] == [
        ("tag", "Alpha"), ("tag", "Solo"), ("untagged", ""), ("cash", ""),
    ]  # fmt: skip
    alpha, solo, untagged, cash = rows
    assert alpha.security_ids == (x, y) and untagged.security_ids == (z,)
    # A one-security tag is exactly that security's return.
    single = dict(by_security(session, loaded, market, date.min, END))[x]
    assert solo.period is not None
    assert solo.period.mwr == single.mwr and solo.period.twr == single.twr
    # A tag's flows are its securities' flows together.
    flows = external_flows(session, market, book.portfolio, date.min, END, security_id={x, y})
    assert alpha.period is not None and alpha.period.mwr == xirr(flows)
    assert alpha.period == period_return(loaded, market, date.min, END, security_id={x, y})
    # Values: units held at END at END's price (117), across the accounts.
    assert alpha.value == D(117) * (15 + 2) and solo.value == D(117) * 15
    assert untagged.value == D(117) * 3
    # The cash row is what the securities leave of the scope's value; it has no return.
    assert cash.period is None and cash.tag_id is None
    everything = alpha.value + untagged.value
    assert cash.value == _scope_total(loaded, market) - everything


def _scope_total(loaded: list[AccountData], market: Market) -> D:
    from tik.analytics.flows import begins, cash_in_transit, scope_value

    joined = begins(loaded, date.min)
    return scope_value(
        loaded, market, END, "ILS", joined, None, END, cash_in_transit(loaded, joined, END)
    )


def test_overlap_counts_a_security_in_both_tags(book: Book) -> None:
    market = Market(book.session, book.portfolio.id)
    x, y, z = ids(book)
    tags = [TagGroup(1, "A", frozenset({x, y})), TagGroup(2, "B", frozenset({y, z}))]
    rows = by_tag(book.session, book.loaded(), market, date.min, END, tags)
    a, b, cash = rows
    assert (a.kind, b.kind, cash.kind) == ("tag", "tag", "cash")  # nothing untagged
    assert y in a.security_ids and y in b.security_ids
    loaded = book.loaded()
    assert a.period == period_return(loaded, market, date.min, END, security_id={x, y})
    assert b.period == period_return(loaded, market, date.min, END, security_id={y, z})
    assert a.period is not None and b.period is not None and a.period.mwr != b.period.mwr
    assert a.value == D(117) * 17 and b.value == D(117) * 3 + D(117) * 2


def test_nothing_tagged_and_no_accounts(book: Book) -> None:
    market = Market(book.session, book.portfolio.id)
    rows = by_tag(book.session, book.loaded(), market, date.min, END, [])
    assert [r.kind for r in rows] == ["untagged", "cash"]
    assert len(rows[0].security_ids) == 3
    assert by_tag(book.session, [], market, date.min, END, []) == []


def test_a_tag_of_a_sold_security_is_kept_with_no_value(session: Session) -> None:
    b = Book(session)
    s = b.security("2100009", PRICES)
    b.add(b.account, s, date(2024, 6, 10), BUY, "10", "-1000")
    b.add(b.account, s, date(2025, 3, 1), SELL, "-10", "1300")
    rows = by_tag(
        session,
        b.loaded(),
        Market(session, b.portfolio.id),
        date.min,
        END,
        [TagGroup(1, "Sold", frozenset({s.id}))],
    )
    assert rows[0].name == "Sold" and rows[0].value == 0 and rows[0].period is not None
    assert rows[0].period.mwr.rate is not None


def test_a_missing_price_leaves_that_row_out(session: Session) -> None:
    b = Book(session)
    ok = b.security("2100010", PRICES)
    bare = b.security("2100011", {})
    b.add(b.account, ok, date(2024, 6, 10), BUY, "10", "-1000")
    b.add(
        b.account, bare, date(2024, 6, 10), TransactionType.SECURITY_TRANSFER_IN, "10", "0"
    )  # no price, nor a cost: nothing estimates it (old#444)
    tags = [TagGroup(1, "Fine", frozenset({ok.id})), TagGroup(2, "Bare", frozenset({bare.id}))]
    market, errors = Market(session, b.portfolio.id), []
    with pytest.raises(MarketError):
        by_tag(session, b.loaded(), market, date.min, END, tags)
    rows = by_tag(session, b.loaded(), market, date.min, END, tags, on_error=errors.append)
    assert [(r.kind, r.name) for r in rows] == [("tag", "Fine")]  # no cash line either
    assert len(errors) == 1  # the Bare tag's row; the cash line's failure isn't reported twice


def test_a_view_is_passed_through(session: Session) -> None:
    b = Book(session)
    x = b.security("2100020", PRICES)
    b.add(b.account, x, date(2024, 6, 10), BUY, "10", "-1005", "5")
    market = Market(session, b.portfolio.id)
    tags = [TagGroup(1, "Solo", frozenset({x.id}))]
    net = by_tag(session, b.loaded(), market, date.min, END, tags)[0]
    gross = by_tag(session, b.loaded(), market, date.min, END, tags, view=View.GROSS_OF_FEES)[0]
    assert net.period is not None and gross.period is not None
    expected = by_security(session, b.loaded(), market, date.min, END, view=View.GROSS_OF_FEES)
    assert gross.period.mwr == expected[0][1].mwr
    assert gross.period.mwr.rate > net.period.mwr.rate  # type: ignore[operator]


def test_a_transfer_between_two_accounts_inside_a_tag_cancels(session: Session) -> None:
    b = Book(session)
    other = b.add_account("Other")
    x = b.security("2100021", PRICES)
    b.add(b.account, x, date(2024, 6, 10), BUY, "10", "-1000")
    b.add(b.account, x, date(2025, 3, 1), TransactionType.SECURITY_TRANSFER_OUT, "-10", "0")
    b.add(other, x, date(2025, 3, 1), TransactionType.SECURITY_TRANSFER_IN, "10", "0")
    out, inn = (
        r[0]
        for r in session.query(Transaction.id)
        .filter(Transaction.type.in_([TransactionType.SECURITY_TRANSFER_OUT,
                                      TransactionType.SECURITY_TRANSFER_IN]))
        .order_by(Transaction.id)
    )  # fmt: skip
    confirm_pair(session, b.portfolio.id, out, inn)
    market = Market(session, b.portfolio.id)
    row = by_tag(session, b.loaded(), market, date.min, END, [TagGroup(1, "T", frozenset({x.id}))])[
        0
    ]
    same = dict(by_security(session, b.loaded(), market, date.min, END))[x.id]
    assert row.period is not None and row.period.mwr == same.mwr and row.period.twr == same.twr
    flows = external_flows(session, market, b.portfolio, date.min, END, security_id={x.id})
    assert [(f.day, f.amount) for f in flows if f.amount] == [
        (date(2024, 6, 10), D(-1000)), (END, D(1170))]  # fmt: skip
    assert row.value == D(1170)


def test_real_returns_per_tag(book: Book) -> None:
    add_cpi(book.session)
    market = Market(book.session, book.portfolio.id)
    x, y, _ = ids(book)
    row = by_tag(book.session, book.loaded(), market, date(2025, 1, 1), END,
                 [TagGroup(1, "A", frozenset({x, y}))])[0]  # fmt: skip
    expected = period_return(book.loaded(), market, date(2025, 1, 1), END, security_id={x, y})
    assert row.period is not None and row.period.real_mwr is not None
    assert row.period.real_mwr == expected.real_mwr and row.period.real_twr == expected.real_twr  # type: ignore[union-attr]


def test_cash_that_cannot_be_valued(session: Session) -> None:
    """Dollar cash with no rate: the cash line fails alone; it is left out when errors are
    collected, and raised when they are not."""
    b = Book(session)
    x = b.security("2100022", PRICES)
    b.add(b.account, x, date(2024, 6, 10), BUY, "10", "-1000")
    b.account.cash_model = CashModel.INSIDE  # its cash is part of the value
    b.session.add(Transaction(
        account_id=b.account.id, import_id=session.query(Import.id).scalar(), security_id=None,
        fingerprint="usd", value_date=date(2025, 1, 5), type=TransactionType.CASH_DEPOSIT,
        raw_action="x", currency="USD", amount_ccy=D(10), commission=D(0), raw_json={},
    ))  # fmt: skip
    session.flush()
    tags = [TagGroup(1, "T", frozenset({x.id}))]
    market, errors = Market(session, b.portfolio.id), []
    with pytest.raises((MarketError, AnalyticsError)):
        by_tag(session, b.loaded(), market, date.min, END, tags)
    rows = by_tag(session, b.loaded(), market, date.min, END, tags, on_error=errors.append)
    assert [r.kind for r in rows] == ["tag"] and errors == []


def test_an_outdated_account_that_fails_leaves_no_old_price(session: Session) -> None:
    """Valued only to 30/09/2025, when X's price is old and Y has none: their tag has no row, so
    X's price isn't named (old#406)."""
    b = Book(session)
    x, y = b.security("1", {date(2025, 3, 1): D(100)}), b.security("2", {})
    b.add(b.account, x, date(2025, 3, 1), TransactionType.BUY, "10", "-1000")
    b.add(
        b.account, y, date(2025, 3, 1), TransactionType.SECURITY_TRANSFER_IN, "1", "0"
    )  # no price, nor a cost: nothing estimates it (old#444)
    loaded, market, errors = b.loaded(), Market(session, b.portfolio.id), []
    loaded[0].health.valued_to = date(2025, 9, 30)
    tags = [TagGroup(1, "T", frozenset({x.id, y.id}))]
    end = date(2025, 10, 31)
    assert by_tag(session, loaded, market, date.min, end, tags, on_error=errors.append) == []
    assert len(errors) == 1 and market.approximate_values() == []


def test_an_outdated_accounts_scale_isnt_named_when_no_row_is_shown(session: Session) -> None:
    """Bank, valued only to 30/09/2025, can be scaled, but Other's Z (no price) is in the same
    tag, so there is no row at all and Bank's old price isn't named."""
    b = Book(session)
    x, z = b.security("1", {date(2025, 3, 1): D(100)}), b.security("2", {})
    b.add(b.account, x, date(2025, 3, 1), TransactionType.BUY, "10", "-1000")
    other = b.add_account("Other")
    b.add(
        other, z, date(2025, 3, 1), TransactionType.SECURITY_TRANSFER_IN, "1", "0"
    )  # no price, nor a cost: nothing estimates it (old#444)
    loaded, market, errors = b.loaded(), Market(session, b.portfolio.id), []
    loaded[0].health.valued_to = date(2025, 9, 30)
    end = date(2025, 10, 31)
    tags = [TagGroup(1, "T", frozenset({x.id, z.id}))]
    assert by_tag(session, loaded, market, date.min, end, tags, on_error=errors.append) == []
    assert len(errors) == 1 and market.approximate_values() == []
