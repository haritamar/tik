"""Portfolios never price each other's holdings: a holdings report price or a trade price comes
only from the portfolio's own accounts; fetched and manual prices are shared (old#333)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.analytics.helpers import Book
from tests.marketdata.test_prices import History
from tik.analytics.market import Market, MarketError
from tik.db.enums import PriceSource, PriceUnit, SecurityKind, TransactionType
from tik.db.models import HoldingsSnapshot, Import, Price, Security, Transaction
from tik.marketdata.prices import PriceError, load_table
from tik.marketdata.refresh import RefreshReport, refresh_prices
from tik.reconcile.price_gaps import price_gaps

TODAY = date(2024, 12, 1)


def two_books(session: Session) -> tuple[Book, Book]:
    a, b = Book(session), Book(session)
    b.portfolio.name = "Other"
    imp = session.query(Import).filter(Import.account_id == b.account.id).one()
    imp.file_sha256 = "c" * 64
    session.flush()
    return a, b


def bare(session: Session, number: str = "500") -> Security:
    """A security with no fetched price at all."""
    sec = Security(tase_number=number, name=f"S{number}", currency="ILS",
                   price_unit=PriceUnit.MAJOR, kind=SecurityKind.MUTUAL_FUND)  # fmt: skip
    session.add(sec)
    session.flush()
    return sec


def trade(session: Session, book: Book, sec: Security, day: date, price: str) -> None:
    imp_id = session.query(Import.id).filter(Import.account_id == book.account.id).scalar()
    session.add(Transaction(
        account_id=book.account.id, import_id=imp_id, security_id=sec.id,
        fingerprint=f"{book.portfolio.id}{day}{price}", value_date=day,
        type=TransactionType.BUY, raw_action="x", quantity=D(1), price=D(price),
        price_unit=PriceUnit.MAJOR, currency="ILS", amount_ccy=-D(price), raw_json={},
    ))  # fmt: skip
    session.flush()


def report_price(session: Session, book: Book, sec: Security, day: date, price: str) -> None:
    imp_id = session.query(Import.id).filter(Import.account_id == book.account.id).scalar()
    session.add(HoldingsSnapshot(account_id=book.account.id, import_id=imp_id, as_of=day,
                                 security_id=sec.id, quantity=D(1), price=D(price)))  # fmt: skip
    session.flush()


def test_another_portfolios_trade_never_prices_this_one(session: Session) -> None:
    a, b = two_books(session)
    sec = bare(session)
    trade(session, b, sec, date(2024, 3, 1), "50")
    assert load_table(session, sec, b.portfolio.id).quote(date(2024, 3, 1)).price == D(50)
    assert load_table(session, sec, a.portfolio.id).trades == []
    with pytest.raises(PriceError):
        load_table(session, sec, a.portfolio.id).quote(date(2024, 3, 1))
    with pytest.raises(MarketError):
        Market(session, a.portfolio.id).quote(sec.id, date(2024, 3, 2))
    assert Market(session, b.portfolio.id).quote(sec.id, date(2024, 3, 2)).price == D(50)


def test_another_portfolios_report_price_never_prices_this_one(session: Session) -> None:
    a, b = two_books(session)
    sec = bare(session)
    report_price(session, a, sec, date(2024, 3, 1), "70")
    assert Market(session, a.portfolio.id).quote(sec.id, date(2024, 3, 5)).price == D(70)
    with pytest.raises(MarketError):
        Market(session, b.portfolio.id).quote(sec.id, date(2024, 3, 5))


def test_fetched_prices_are_shared(session: Session) -> None:
    a, b = two_books(session)
    sec = a.security("501", {date(2024, 3, 1): D(80)})  # a manual price: shared data
    trade(session, b, sec, date(2024, 3, 3), "99")  # b's trade never changes a's number
    for book in (a, b):
        quote = Market(session, book.portfolio.id).quote(sec.id, date(2024, 3, 3))
        assert (quote.price, quote.source) == (D(80), PriceSource.MANUAL)


def test_interpolation_uses_only_the_portfolios_own_points(session: Session) -> None:
    a, b = two_books(session)
    sec = bare(session)
    for day, price in ((date(2024, 1, 1), "100"), (date(2024, 3, 1), "121")):
        report_price(session, a, sec, day, price)
    trade(session, b, sec, date(2024, 2, 1), "500")  # would bend the estimate if it leaked
    quote = Market(session, a.portfolio.id).quote(sec.id, date(2024, 1, 31))
    assert quote.interpolated and quote.estimated_between == (date(2024, 1, 1), date(2024, 3, 1))
    assert quote.price == D("110")  # 100 * 1.21 ** (30 / 60): the geometric mean
    # b's lone trade has nothing to interpolate between: it is only held back (old#444), and a's
    # reports never price b's day.
    held = Market(session, b.portfolio.id).quote(sec.id, date(2024, 1, 20))
    assert (held.price, held.held) == (D("500"), "first_price")


def test_one_user_owning_both_is_still_isolated(session: Session) -> None:
    # Both portfolios belong to the same (local) user here: isolation is per portfolio.
    a, b = two_books(session)
    sec = bare(session)
    trade(session, a, sec, date(2024, 3, 1), "60")
    assert a.portfolio.id != b.portfolio.id
    assert load_table(session, sec, b.portfolio.id).trades == []


def test_price_gaps_are_per_portfolio(session: Session) -> None:
    a, b = two_books(session)
    sec = bare(session, "502")
    a.add(a.account, sec, date(2024, 1, 10), TransactionType.BUY, "10", "-1000")
    # b's arrive with no cost, which would be b's own estimate (old#444).
    b.add(b.account, sec, date(2024, 1, 10), TransactionType.SECURITY_TRANSFER_IN, "10", "0")
    for day in (date(2024, 1, 5), date(2024, 6, 5)):  # a's own trade prices bracket the holding
        trade(session, a, sec, day, "100")
    mine = price_gaps(session, a.portfolio.id, [a.account], TODAY)
    assert [g.security_id for g in mine] == [sec.id] and mine[0].days > 0
    assert mine[0].missing == 0
    # b holds the same fund but has no price of its own: a's never estimate b's days.
    [theirs] = price_gaps(session, b.portfolio.id, [b.account], TODAY)
    assert theirs.missing == theirs.days > 0


# --- the refresh's checks read each portfolio's own rows -------------------------------------

REFRESH_DAY = date(2025, 3, 20)
CLOSE_DAYS = [date(2025, 3, d) for d in (3, 4, 5, 6)]


def refreshing_security(session: Session) -> Security:
    sec = bare(session, "600")
    sec.ticker, sec.kind = "ABC.TA", SecurityKind.ETF
    session.flush()
    return sec


def run_refresh(session: Session, sec: Security) -> RefreshReport:
    closes = {d: D(100) for d in CLOSE_DAYS}
    report = RefreshReport()
    refresh_prices(session, History(closes, "ILS"), REFRESH_DAY, report)
    return report


def notes(report: RefreshReport, portfolio_id: int) -> list[str]:
    """The portfolio's own lines, without its count of new prices."""
    return [n.code for pid, _, _, n in report.scoped
            if pid == portfolio_id and n.code != "prices_new"]  # fmt: skip


def stored_days(session: Session, sec: Security) -> int:
    return len(session.scalars(select(Price).where(Price.security_id == sec.id)).all())


def test_another_portfolios_absurd_trades_do_not_block_the_prices(session: Session) -> None:
    a, b = two_books(session)
    sec = refreshing_security(session)
    trade(session, a, sec, date(2025, 3, 6), "100")  # agrees with the source
    for day in CLOSE_DAYS[:3]:
        trade(session, b, sec, day, "250")  # does not
    report = run_refresh(session, sec)
    assert not report.failed, report.lines
    assert stored_days(session, sec) == len(CLOSE_DAYS)
    assert notes(report, b.portfolio.id) == ["prices_disagree"]  # only B is told
    assert notes(report, a.portfolio.id) == []
    assert all(sid != sec.id or n.code == "prices_new" for sid, _, n in report.results)


def test_a_rejecting_holder_is_told_its_own_reason(session: Session) -> None:
    a, b = two_books(session)
    sec = refreshing_security(session)
    trade(session, a, sec, date(2025, 3, 6), "100")
    for day in CLOSE_DAYS[:3]:
        trade(session, b, sec, day, "250")
    trade(session, b, sec, date(2025, 3, 6), "100")  # the latest agrees; the median doesn't
    report = run_refresh(session, sec)
    assert not report.failed and stored_days(session, sec) == len(CLOSE_DAYS)
    [(portfolio_id, _, level, note)] = [s for s in report.scoped if s[3].code != "prices_new"]
    assert (portfolio_id, level, note.code) == (
        b.portfolio.id, "warning", "prices_disagree_split")  # fmt: skip
    assert "by a median -60% (a missing stock split?)" in str(note)
    assert "median is fine" not in str(note)


def test_an_odd_day_with_a_fine_median_is_still_price_differs(session: Session) -> None:
    a, b = two_books(session)
    sec = refreshing_security(session)
    trade(session, a, sec, date(2025, 3, 6), "100")
    trade(session, b, sec, CLOSE_DAYS[0], "250")
    for day in CLOSE_DAYS[1:]:
        trade(session, b, sec, day, "100")
    report = run_refresh(session, sec)
    assert notes(report, b.portfolio.id) == ["price_differs"]
    assert notes(report, a.portfolio.id) == []


def holder_without_prices(session: Session, sec: Security, name: str) -> Book:
    """A portfolio that holds the security with no priced row at all: nothing to compare."""
    book = Book(session)
    book.portfolio.name = name
    session.query(Import).filter(Import.account_id == book.account.id).one().file_sha256 = "d" * 64
    book.add(book.account, sec, date(2025, 3, 6), TransactionType.BUY, "1", "-1")
    return book


def test_a_holder_with_nothing_to_compare_accepts_the_prices(session: Session) -> None:
    a, b = two_books(session)
    sec = refreshing_security(session)
    c = holder_without_prices(session, sec, "Third")
    for book in (a, b):
        trade(session, book, sec, date(2025, 3, 6), "250")
    report = run_refresh(session, sec)
    assert not report.failed, report.lines
    assert stored_days(session, sec) == len(CLOSE_DAYS)
    codes = notes(report, a.portfolio.id)
    assert codes == notes(report, b.portfolio.id) == ["prices_disagree"]
    assert notes(report, c.portfolio.id) == []


def test_the_reasons_of_a_portfolio_with_rows_are_not_shown_to_one_without(
    session: Session,
) -> None:
    from tik.api.routes.marketdata import job_out
    from tik.db.enums import JobKind, JobStatus
    from tik.db.models import Job

    a = Book(session)
    sec = refreshing_security(session)
    a.add(a.account, sec, date(2025, 3, 6), TransactionType.BUY, "1", "-1")  # no price
    b = Book(session)
    b.portfolio.name = "Other"
    session.query(Import).filter(Import.account_id == b.account.id).one().file_sha256 = "c" * 64
    trade(session, b, sec, date(2025, 3, 6), "250")
    report = run_refresh(session, sec)
    assert not report.failed and stored_days(session, sec) == len(CLOSE_DAYS)
    assert notes(report, a.portfolio.id) == [] and notes(report, b.portfolio.id) == [
        "prices_disagree"
    ]
    job = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.SUCCEEDED,
              created_at=datetime.now(UTC),
              result_json={"general": report.general, "securities": report.securities,
                           "results": [], "scoped": [
                               {"portfolio_id": p, "security_id": s, "level": lv, "code": n.code,
                                "params": n.params, "text": str(n)}
                               for p, s, lv, n in report.scoped]})  # fmt: skip
    session.add(job)
    session.flush()
    assert not any("match" in x for x in job_out(session, job, {sec.id}, a.portfolio.id).lines)
    assert [r.code for r in job_out(session, job, {sec.id}, b.portfolio.id).results] == [
        "prices_new", "prices_disagree"
    ]  # fmt: skip


def test_the_refresh_refuses_only_when_every_holder_disagrees(session: Session) -> None:
    a, b = two_books(session)
    sec = refreshing_security(session)
    trade(session, a, sec, date(2025, 3, 6), "250")
    trade(session, b, sec, date(2025, 3, 6), "400")
    report = run_refresh(session, sec)
    assert report.failed and stored_days(session, sec) == 0
    # Each portfolio is told why from its own rows; the shared line carries no figures.
    for book in (a, b):
        assert notes(report, book.portfolio.id) == ["prices_failed"]
    texts = {str(n) for pid, _, _, n in report.scoped}
    assert len(texts) == 2  # each reason is its own
    shared = [str(n) for sid, _, n in report.results if sid == sec.id]
    assert shared and not any("%" in t or "250" in t or "400" in t for t in shared)
    assert not any("%" in t for _, t in report.securities)


def test_a_single_holders_failure_keeps_its_figures_to_itself(session: Session) -> None:
    a = Book(session)
    sec = refreshing_security(session)
    for day in CLOSE_DAYS[:3]:
        trade(session, a, sec, day, "250")
    trade(session, a, sec, date(2025, 3, 6), "100")
    report = run_refresh(session, sec)
    assert report.failed and stored_days(session, sec) == 0
    [(portfolio_id, _, level, note)] = report.scoped
    assert (portfolio_id, level, note.code) == (a.portfolio.id, "failure", "prices_failed")
    assert "by a median -60%" in str(note)
    assert [x for x in report.lines if "ABC.TA" in x] == [f"S600 (600): {note}"]  # said once
    assert report.securities == []
    [(_, level, shared)] = [r for r in report.results if r[0] == sec.id]
    assert (level, shared.code) == ("failure", "prices_failed")
    # Prices that the portfolio's own rows reject are a mismatch, never a source's failure.
    assert note.params["reason"] == shared.params["reason"] == "mismatch"
    assert str(shared) == "ABC.TA failed (its prices don't match the reports)"


def test_a_split_unlisted_line_is_for_the_portfolio_whose_account_caused_it(
    session: Session,
) -> None:
    from tests.marketdata.test_splits import SplitHistory, split_book, traded_closes

    book, fund = split_book(session)
    other = Book(session)
    other.portfolio.name = "Other"
    session.query(Import).filter(Import.account_id == other.account.id).one().file_sha256 = "e" * 64
    other.add(other.account, fund, date(2025, 3, 6), TransactionType.BUY, "5", "-100")
    report = RefreshReport()
    refresh_prices(session, SplitHistory(traded_closes(), {}), REFRESH_DAY, report)
    assert notes(report, book.portfolio.id) == ["split_unlisted"]
    assert "split_unlisted" not in notes(report, other.portfolio.id)
