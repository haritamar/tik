"""Stock splits: stored from Yahoo, undone at lookup, inferred from bonus rows, and the check of
Yahoo's closes against the portfolio's own prices. Invented values throughout: an ETF priced in
agorot, bought at about 4000 shekels a unit, split 1:100."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

import pandas as pd
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.market import Market
from tik.analytics.periods import period_return
from tik.analytics.series import Freq, value_series
from tik.cli import main
from tik.config import Settings
from tik.db.enums import (
    FetchStatus,
    ImportStatus,
    PriceSource,
    PriceUnit,
    Region,
    ReportKind,
    SecurityKind,
    SplitSource,
    TransactionType,
)
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    MarketdataFetch,
    Portfolio,
    Price,
    Security,
    SecuritySplit,
    Transaction,
)
from tik.db.session import open_database
from tik.ingest.merge_securities import merge_security
from tik.marketdata.edit import (
    SplitRefused,
    UnitMismatchError,
    set_manual_price,
    set_manual_split,
    set_ticker,
)
from tik.marketdata.prices import PriceError, PricePoint, PriceTable, load_table
from tik.marketdata.refresh import Quotes, RefreshReport, refresh_prices
from tik.marketdata.splits import (
    Bonus,
    SplitError,
    bonus_events,
    check_against_own_prices,
    parse_splits,
    split_factor,
    unexplained,
)
from tik.reconcile.health import account_bonuses, account_health

from ..analytics.helpers import Book
from .test_prices import TODAY, History, holding, security

SPLIT_DAY = date(2025, 3, 3)
BUY_DAY = date(2025, 2, 20)


def days(first: date, last: date) -> list[date]:
    return [date.fromordinal(n) for n in range(first.toordinal(), last.toordinal() + 1)]


def traded_closes() -> dict[date, D]:
    """Agorot, as traded: about 4000 shekels before the split, about 40 after it."""
    out = {d: D(400000) for d in days(BUY_DAY, date(2025, 3, 2))}
    out |= {d: D(4000) for d in days(SPLIT_DAY, date(2025, 3, 5))}
    out |= {d: D(4400) for d in days(date(2025, 3, 6), date(2025, 3, 10))}
    return out


def adjusted_closes() -> dict[date, D]:
    """What Yahoo sends: every close before the split divided by 100."""
    return {d: c / 100 if d < SPLIT_DAY else c for d, c in traded_closes().items()}


class SplitBook:
    """One account, two copies of the same history: `split` priced from Yahoo's adjusted closes
    (with its split stored when asked), `plain` from the same prices as traded."""

    def __init__(self, session: Session, record_split: bool = True) -> None:
        self.book = Book(session)
        self.split = self.make("1100001", adjusted_closes(), PriceSource.YFINANCE)
        self.plain = self.make("1100002", traded_closes(), PriceSource.MANUAL)
        if record_split:
            session.add(SecuritySplit(security_id=self.split.id, date=SPLIT_DAY, ratio=D(100),
                                      source=SplitSource.YFINANCE))  # fmt: skip
            session.flush()

    def make(self, number: str, closes: dict[date, D], source: PriceSource) -> Security:
        session = self.book.session
        sec = Security(tase_number=number, name=f"S{number}", currency="ILS",
                       price_unit=PriceUnit.AGOROT, kind=SecurityKind.ETF)  # fmt: skip
        session.add(sec)
        session.flush()
        for day, close in closes.items():
            session.add(Price(security_id=sec.id, date=day, source=source, close=close,
                              currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
        session.flush()
        self.book.add(self.book.account, sec, BUY_DAY, TransactionType.BUY, "10", "-40000")
        # The broker books the split as a zero-cost buy of the bonus units.
        self.book.add(self.book.account, sec, SPLIT_DAY, TransactionType.BUY, "990", "0")
        return sec


def test_value_is_smooth_across_the_split(session: Session) -> None:
    sb = SplitBook(session)
    market = Market(session, sb.book.portfolio.id)
    loaded = sb.book.loaded()
    window = (date(2025, 2, 27), date(2025, 3, 5))
    series = value_series(loaded, market, *window, Freq.DAY, security_id=sb.split.id)
    # 10 units x 4000 shekels before the split; 1000 units x 40 shekels on and after it.
    assert [p.value for p in series] == [D(40000)] * 7
    assert SPLIT_DAY in [p.day for p in series]  # including the day itself: no jump


def test_value_without_the_split_is_the_bug(session: Session) -> None:
    sb = SplitBook(session, record_split=False)
    market = Market(session, sb.book.portfolio.id)
    series = value_series(sb.book.loaded(), market, date(2025, 2, 27),
                          date(2025, 3, 1), Freq.DAY, security_id=sb.split.id)  # fmt: skip
    assert [p.value for p in series] == [D(400), D(400), D(400)]  # a hundredth of its worth


def test_returns_match_the_same_history_at_traded_prices(session: Session) -> None:
    sb = SplitBook(session)
    market = Market(session, sb.book.portfolio.id)
    loaded = sb.book.loaded()
    start, end = BUY_DAY, date(2025, 3, 10)
    a = period_return(loaded, market, start, end, security_id=sb.split.id)
    b = period_return(loaded, market, start, end, security_id=sb.plain.id)
    assert a is not None and b is not None
    assert a.twr == b.twr and a.mwr == b.mwr
    assert a.twr.rate == pytest.approx(0.1)  # 4000 -> 4400 agorot after the split, flat before
    x = value_series(loaded, market, start, end, Freq.DAY, security_id=sb.split.id)
    y = value_series(loaded, market, start, end, Freq.DAY, security_id=sb.plain.id)
    assert x == y


def test_only_yahoo_prices_are_unadjusted() -> None:
    splits = [(SPLIT_DAY, D(100))]

    def pt(source: PriceSource) -> PricePoint:
        return PricePoint(date(2025, 3, 1), source, D(4000), PriceUnit.AGOROT, "ILS")

    assert PriceTable([pt(PriceSource.YFINANCE)], splits).quote(date(2025, 3, 1)).price == D(4000)
    for source in (PriceSource.MANUAL, PriceSource.HOLDINGS_REPORT, PriceSource.FUNDER):
        assert PriceTable([pt(source)], splits).quote(date(2025, 3, 1)).price == D(40)


def test_a_stale_price_is_carried_across_a_split() -> None:
    splits = [(SPLIT_DAY, D(100))]
    point = PricePoint(date(2025, 3, 1), PriceSource.MANUAL, D(400000), PriceUnit.AGOROT, "ILS")
    table = PriceTable([point], splits)
    assert table.quote(date(2025, 3, 2)).price == D(4000)  # as traded, before the split
    assert table.quote(date(2025, 3, 4)).price == D(40)  # the day after: in the new terms
    after = PricePoint(date(2025, 3, 5), PriceSource.TRANSACTION, D(4000), PriceUnit.AGOROT, "ILS")
    trade = PriceTable([after], splits)
    assert trade.quote(date(2025, 3, 1)).price == D(4000)  # the later trade, in the old terms


def test_reverse_split() -> None:
    splits = [(SPLIT_DAY, D("0.1"))]  # 1 new unit for 10 old ones
    point = PricePoint(date(2025, 3, 1), PriceSource.YFINANCE, D(4000), PriceUnit.AGOROT, "ILS")
    table = PriceTable([point], splits)
    assert table.quote(date(2025, 3, 1)).price == D(4)  # adjusted up x10 by Yahoo: 400 as traded
    assert split_factor(date(2025, 3, 1), splits) == D("0.1")
    assert split_factor(SPLIT_DAY, splits) == D(1)
    two = [(date(2025, 1, 1), D(2)), (date(2025, 2, 1), D(5))]
    assert split_factor(date(2024, 12, 31), two) == D(10)


def test_interpolation_is_consistent_across_a_split() -> None:
    splits = [(date(2025, 2, 15), D(100))]
    before = PricePoint(date(2025, 1, 1), PriceSource.YFINANCE, D(4000), PriceUnit.AGOROT, "ILS")
    after = PricePoint(date(2025, 4, 1), PriceSource.YFINANCE, D(4400), PriceUnit.AGOROT, "ILS")
    table = PriceTable([before, after], splits)
    plain = PriceTable([before, after])  # the same points, no split: smooth in adjusted terms
    old = table.quote(date(2025, 2, 1))  # before the split: as traded, x100
    assert old.interpolated and old.price == pytest.approx(
        plain.quote(date(2025, 2, 1)).price * 100
    )
    new = table.quote(date(2025, 3, 1))  # after it: the same adjusted path, as is
    assert new.interpolated and new.price == plain.quote(date(2025, 3, 1)).price
    assert 40 < new.price < 44 and 4000 < old.price < 4400  # no drift from 4000 to 44


def test_parse_splits_from_a_stubbed_frame() -> None:
    # yfinance's `Ticker.splits`: a tz-aware series by the first day at the new terms.
    index = pd.DatetimeIndex(["2025-03-03", "2025-06-02", "2025-09-01"], tz="Asia/Jerusalem")
    series = pd.Series([100.0, 0.1, 0.0], index=index)
    assert parse_splits(series) == {date(2025, 3, 3): D(100), date(2025, 6, 2): D("0.1")}
    assert parse_splits(pd.Series([float("nan"), 1.0, -2.0], index=index)) == {}
    assert parse_splits(pd.Series([], dtype=float)) == {}


def test_bonus_events() -> None:
    bonus = [
        (date(2025, 2, 1), TransactionType.BUY, D(10), D(-40000)),
        (date(2025, 3, 3), TransactionType.BUY, D(990), D(0)),
    ]
    assert bonus_events(bonus) == [Bonus(SPLIT_DAY, D(100))]
    assert bonus_events(reversed(bonus)) == [Bonus(SPLIT_DAY, D(100))]  # sorted by day
    # Not splits: a gift worth 50% more, a free buy with nothing held, a paid buy, a sell.
    assert bonus_events([(date(2025, 2, 1), TransactionType.BUY, D(10), D(-1)),
                         (date(2025, 3, 3), TransactionType.BUY, D(5), D(0))]) == []  # fmt: skip
    assert bonus_events([(date(2025, 3, 3), TransactionType.BUY, D(990), D(0))]) == []
    assert bonus_events([(date(2025, 2, 1), TransactionType.BUY, D(10), D(-1)),
                         (date(2025, 3, 3), TransactionType.BUY, D(10), D(-1))]) == []  # fmt: skip
    assert bonus_events([(date(2025, 2, 1), TransactionType.BUY, D(10), D(-1)),
                         (date(2025, 3, 3), TransactionType.SELL, D(-5), D(0)),
                         (date(2025, 3, 4), TransactionType.BUY, None, D(0))]) == []  # fmt: skip
    # Two for one on an account that sold some first.
    two = [(date(2025, 2, 1), TransactionType.BUY, D(10), D(-1)),
           (date(2025, 2, 2), TransactionType.SELL, D(-4), D(1)),
           (date(2025, 3, 3), TransactionType.BUY, D(6), D(0))]  # fmt: skip
    assert bonus_events(two) == [Bonus(SPLIT_DAY, D(2))]


def test_unexplained_matches_ratio_within_days() -> None:
    found = [Bonus(SPLIT_DAY, D(100))]
    assert unexplained(found, [(date(2025, 3, 6), D(100))]) == []
    assert unexplained(found, [(date(2025, 2, 26), D(100))]) == []
    assert unexplained(found, [(date(2025, 3, 10), D(100))]) == found  # too far
    assert unexplained(found, [(SPLIT_DAY, D(50))]) == found  # another ratio
    assert unexplained(found, []) == found


def test_check_against_own_prices() -> None:
    own = [(date(2025, 2, 27), D(400000), PriceUnit.AGOROT),
           (date(2025, 3, 10), D(44), PriceUnit.MAJOR),
           (date(2025, 3, 1), D(0), PriceUnit.AGOROT),  # no price: ignored
           (date(2025, 1, 1), D(5), PriceUnit.AGOROT)]  # no close that day: ignored  # fmt: skip
    closes = adjusted_closes()
    splits = [(SPLIT_DAY, D(100))]
    assert check_against_own_prices(closes, PriceUnit.AGOROT, splits, own) == []
    with pytest.raises(SplitError, match="median -99%"):
        check_against_own_prices(closes, PriceUnit.AGOROT, [], own[:1])
    assert check_against_own_prices(closes, PriceUnit.AGOROT, [], []) == []  # nothing to compare
    # A fine median with one day twice as far is a warning naming the day, not a failure.
    many = [(d, D(4000), PriceUnit.AGOROT) for d in days(SPLIT_DAY, date(2025, 3, 5))]
    many.append((date(2025, 3, 6), D(2000), PriceUnit.AGOROT))
    assert check_against_own_prices(closes, PriceUnit.AGOROT, splits, many) == [
        "its close on 06/03/2025 is 2.20x your own price that day"]  # fmt: skip
    low = [(d, D(4000), PriceUnit.AGOROT) for d in days(SPLIT_DAY, date(2025, 3, 5))]
    low.append((date(2025, 3, 6), D(10000), PriceUnit.AGOROT))
    assert check_against_own_prices(closes, PriceUnit.AGOROT, splits, low) == [
        "its close on 06/03/2025 is 0.44x your own price that day"]  # fmt: skip


class SplitHistory(History):
    def __init__(self, closes: dict[date, D], splits: dict[date, D]) -> None:
        super().__init__(closes)
        self.splits = splits

    def __call__(self, symbol: str, start: date, end: date) -> Quotes:
        quotes = super().__call__(symbol, start, end)
        return Quotes(quotes.closes, quotes.currency, dict(self.splits))


def etf(session: Session) -> Security:
    """Held since a pre-split buy at its as-traded price, and in a holdings report after it."""
    fund = security(ticker="ETF.TA")
    holding(session, fund, date(2025, 3, 10), "4400")
    session.add(Transaction(
        account_id=session.scalars(select(Account.id)).first() or 1,
        import_id=1, security_id=fund.id, fingerprint="b", value_date=date(2025, 2, 27),
        type=TransactionType.BUY, raw_action="x", quantity=D(10), price=D(400000),
        price_unit=PriceUnit.AGOROT, currency="ILS", amount_ccy=D(-40000), raw_json={},
    ))  # fmt: skip
    session.flush()
    return fund


def stored_splits(session: Session) -> dict[date, tuple[D, SplitSource]]:
    return {s.date: (s.ratio, s.source) for s in session.scalars(select(SecuritySplit))}


def test_refresh_fails_loudly_when_the_split_is_missing(session: Session) -> None:
    etf(session)
    report = RefreshReport()
    refresh_prices(session, SplitHistory(adjusted_closes(), {}), TODAY, report)
    assert report.failed
    assert "ETF.TA failed (SplitError: its closes are off your own prices by a median" in (
        report.lines[0])  # fmt: skip
    assert not session.scalars(select(Price)).all()  # nothing stored
    [(_, level, note)] = report.results  # the provider as a code, not the ticker
    assert (level, note.code, note.params) == (
        "failure",
        "prices_failed",
        {"provider": "yahoo", "reason": "mismatch"},
    )


def test_refresh_stores_splits_idempotently(session: Session) -> None:
    fund = etf(session)
    history = SplitHistory(adjusted_closes(), {SPLIT_DAY: D(100)})
    report = RefreshReport()
    refresh_prices(session, history, TODAY, report)
    assert not report.failed, report.lines
    assert stored_splits(session) == {SPLIT_DAY: (D(100), SplitSource.YFINANCE)}
    n = len(session.scalars(select(Price)).all())
    assert n > 0
    again = RefreshReport()
    refresh_prices(session, history, TODAY, again)
    assert not again.failed
    assert stored_splits(session) == {SPLIT_DAY: (D(100), SplitSource.YFINANCE)}
    assert len(session.scalars(select(Price)).all()) == n
    assert len(history.calls) == 2  # no refetch of the history for a known split
    # What the table now reads is as traded.
    assert load_table(session, fund, session.scalars(select(Portfolio.id)).one()).quote(
        date(2025, 2, 27)
    ).price == D(4000)


def test_a_split_learned_later_refetches_the_prices(session: Session) -> None:
    fund = etf(session)
    # Fetched before the split was known (and nothing contradicts it: the only report is later).
    early = {d: c for d, c in adjusted_closes().items() if d >= date(2025, 3, 3)}
    first = RefreshReport()
    refresh_prices(session, SplitHistory(early, {}), TODAY, first)
    assert not first.failed, first.lines
    assert stored_splits(session) == {}
    history = SplitHistory(adjusted_closes(), {SPLIT_DAY: D(100)})
    report = RefreshReport()
    refresh_prices(session, history, TODAY, report)
    assert not report.failed, report.lines
    assert any("the stock splits changed; refetched all of ETF.TA's prices" in x
               for x in report.lines)  # fmt: skip
    assert len(history.calls) == 2 and history.calls[1][1] < SPLIT_DAY  # from the start
    assert load_table(session, fund, session.scalars(select(Portfolio.id)).one()).quote(
        date(2025, 2, 27)
    ).price == D(4000)


def test_a_changed_ratio_overwrites_and_is_logged(session: Session) -> None:
    fund = etf(session)
    session.add(SecuritySplit(security_id=fund.id, date=SPLIT_DAY, ratio=D(50),
                              source=SplitSource.YFINANCE))  # fmt: skip
    session.flush()
    report = RefreshReport()
    refresh_prices(session, SplitHistory(adjusted_closes(), {SPLIT_DAY: D(100)}), TODAY, report)
    assert not report.failed, report.lines
    assert any("the stock split on 03/03/2025 changed from 50 to 100" in x for x in report.lines)
    assert stored_splits(session) == {SPLIT_DAY: (D(100), SplitSource.YFINANCE)}


def test_a_manual_split_is_kept(session: Session) -> None:
    fund = etf(session)
    session.add(SecuritySplit(security_id=fund.id, date=SPLIT_DAY, ratio=D(100),
                              source=SplitSource.MANUAL))  # fmt: skip
    session.flush()
    report = RefreshReport()
    refresh_prices(session, SplitHistory(adjusted_closes(), {SPLIT_DAY: D(100)}), TODAY, report)
    assert stored_splits(session) == {SPLIT_DAY: (D(100), SplitSource.MANUAL)}


def split_book(
    session: Session, snapshot: str | None = "1000", rows: tuple = (), number: str = "1158989"
) -> tuple[Book, Security]:
    """An account that owns one ETF: its buys (`rows`: day, quantity, amount) and, when given,
    a holdings report on 10/03 with that many units, which gives its opening position."""
    book = Book(session)
    fund = Security(
        tase_number=number,
        name="Fund",
        currency="ILS",
        price_unit=PriceUnit.AGOROT,
        kind=SecurityKind.ETF,
        ticker="ETF.TA",
    )
    session.add(fund)
    session.flush()
    for day, qty, amount in rows or ((BUY_DAY, "10", "-40000"), (SPLIT_DAY, "990", "0")):
        book.add(book.account, fund, day, TransactionType.BUY, qty, amount)
    if snapshot is not None:
        imp = Import(portfolio_id=book.portfolio.id, account_id=book.account.id, file_name="h",
                     file_sha256="h" * 64, raw_path="x", imported_at=datetime.now(UTC),
                     status=ImportStatus.COMMITTED, report_kind=ReportKind.HOLDINGS)  # fmt: skip
        session.add(imp)
        session.flush()
        session.add(HoldingsSnapshot(account_id=book.account.id, import_id=imp.id,
                                     as_of=date(2025, 3, 10), security_id=fund.id,
                                     quantity=D(snapshot), price=D(4400),
                                     price_unit=PriceUnit.AGOROT))  # fmt: skip
        session.flush()
    return book, fund


def test_a_bonus_without_a_split_is_surfaced(session: Session) -> None:
    split_book(session)
    report = RefreshReport()
    refresh_prices(session, SplitHistory(traded_closes(), {}), TODAY, report)
    # Shared by every portfolio who holds the security: no date, no ratio.
    line = next(x for x in report.lines if "looks like a stock split" in x)
    assert "03/03/2025" not in line and "100" not in line and "tik health" in line
    # Explained by a split a few days off the booking: nothing to say.
    quiet = RefreshReport()
    refresh_prices(session, SplitHistory(traded_closes(), {date(2025, 3, 5): D(100)}), TODAY,
                   quiet)  # fmt: skip
    assert not any("stock split" in x and "looks like" in x for x in quiet.lines)


def test_a_collision_with_another_refresh_is_said_and_the_next_security_goes_on(
    settings: Settings, session: Session
) -> None:
    """Another refresh stores the same Yahoo close during the fetch. The account's bonus row makes
    the split check query everything it can while the new prices are pending."""
    _, first = split_book(session)
    second = security(tase_number="1159060", ticker="NEXT.TA")
    holding(session, second, date(2025, 3, 10), "4400")
    session.commit()
    first_id, second_id, day = first.id, second.id, date(2025, 3, 10)

    def history(symbol: str, _start: date, _end: date) -> Quotes:
        if symbol == "ETF.TA":
            other = open_database(settings)
            with other.sessions() as s:
                s.add(Price(security_id=first_id, date=day, source=PriceSource.YFINANCE,
                            close=D(4401), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
                s.commit()
            other.close()
        return Quotes({day: D(4400)}, "ILA")

    report = RefreshReport()
    refresh_prices(session, history, TODAY, report)
    assert not report.failed
    assert [(sid, note.code) for sid, _, note in report.results] == [
        (first_id, "prices_new"), (None, "stored_concurrently"), (second_id, "prices_new")
    ]  # fmt: skip
    assert [(pid, note.code) for pid, _, _, note in report.scoped if note.code != "prices_new"] == [
        (1, "split_unlisted")
    ]
    # The other refresh's close stays, and the collided attempt is logged as failed.
    assert {p.security_id: p.close for p in session.scalars(select(Price))} == {
        first_id: D(4401), second_id: D(4400)}  # fmt: skip
    assert [(f.key, f.status) for f in session.scalars(
        select(MarketdataFetch).order_by(MarketdataFetch.id))] == [
            ("ETF.TA", FetchStatus.ERROR), ("NEXT.TA", FetchStatus.OK)]  # fmt: skip


def test_no_inference_when_the_opening_position_is_unknown(session: Session) -> None:
    split_book(session, snapshot=None)  # no holdings report: what it held before is unknown
    report = RefreshReport()
    refresh_prices(session, SplitHistory(traded_closes(), {}), TODAY, report)
    assert not any("looks like" in x for x in report.lines)


def test_an_opening_position_is_part_of_the_holding(session: Session) -> None:
    # 1000 units from before the rows, a paid buy of 10 and a free gift of 10: not a split,
    # though the rows alone (10 -> 20) look like one.
    book, _fund = split_book(session, snapshot="1020", rows=(
        (date(2025, 3, 1), "10", "-40000"), (SPLIT_DAY, "10", "0")))  # fmt: skip
    assert account_bonuses(session, book.account) == {}
    book2, fund2 = split_book(
        session, snapshot="20", rows=((SPLIT_DAY, "10", "0"),), number="1159060"
    )
    assert account_bonuses(session, book2.account) == {fund2.id: [Bonus(SPLIT_DAY, D(2))]}


def test_health_warns_about_an_unrecorded_split(session: Session) -> None:
    book, fund = split_book(session)
    health = account_health(session, book.account)
    texts = [m.text for m in health.messages if "stock split" in m.text]
    assert len(texts) == 1
    assert "1158989 Fund" in texts[0] and "03/03/2025" in texts[0]
    assert "tik split 1158989 03/03/2025 100`" in texts[0]
    assert "Yahoo doesn't list this split" in texts[0]
    session.add(SecuritySplit(security_id=fund.id, date=SPLIT_DAY, ratio=D(100),
                              source=SplitSource.MANUAL))  # fmt: skip
    session.flush()
    again = account_health(session, book.account)
    assert not any("stock split" in m.text for m in again.messages)
    # A mutual fund (Funder) is priced as traded: no warning.
    fund.tase_number, fund.ticker = "5124573", None
    session.flush()
    session.query(SecuritySplit).delete()
    assert not any("stock split" in m.text for m in account_health(session, book.account).messages)


def test_a_removed_yahoo_split_is_dropped_and_prices_refetched(session: Session) -> None:
    fund = etf(session)
    refresh_prices(session, SplitHistory(adjusted_closes(), {SPLIT_DAY: D(100)}), TODAY,
                   RefreshReport())  # fmt: skip
    session.add(SecuritySplit(security_id=fund.id, date=date(2024, 1, 2), ratio=D(2),
                              source=SplitSource.MANUAL))  # fmt: skip
    session.flush()
    report = RefreshReport()
    # Yahoo corrects itself: no split, and closes as traded.
    refresh_prices(
        session,
        SplitHistory(
            traded_closes() | {d: c for d, c in traded_closes().items() if d >= SPLIT_DAY}, {}
        ),
        TODAY,
        report,
    )
    assert any("no longer lists the stock split on 03/03/2025" in x for x in report.lines)
    assert stored_splits(session) == {date(2024, 1, 2): (D(2), SplitSource.MANUAL)}  # manual kept


def test_a_stored_split_stays_when_yahoo_has_no_split_history(session: Session) -> None:
    etf(session)
    history = SplitHistory(adjusted_closes(), {SPLIT_DAY: D(100)})
    refresh_prices(session, history, TODAY, RefreshReport())
    prices = session.query(Price).count()

    def latest_only(symbol: str, start: date, end: date) -> Quotes:
        return Quotes({TODAY: max(adjusted_closes().items())[1]}, "ILA", {}, splits_known=False)

    report = RefreshReport()
    refresh_prices(session, latest_only, TODAY, report)
    assert not report.failed
    assert list(stored_splits(session)) == [SPLIT_DAY]
    assert session.query(Price).count() >= prices  # nothing refetched, nothing lost


def test_a_price_during_trading_is_not_kept_when_it_cannot_be_corrected(session: Session) -> None:
    """Yahoo gives only a bond's latest day: the next refresh can't fetch this one again."""
    etf(session)
    day = date(2025, 3, 6)

    def during(symbol: str, start: date, end: date) -> Quotes:
        return Quotes({day: D("4380")}, "ILA", splits_known=False, unfinished=day)

    def after(symbol: str, start: date, end: date) -> Quotes:
        return Quotes({day: D("4400")}, "ILA", splits_known=False)

    def stored() -> list[tuple[date, D]]:
        return [(p.date, p.close) for p in session.scalars(
            select(Price).where(Price.source == PriceSource.YFINANCE))]  # fmt: skip

    for history, expected in ((during, []), (after, [(day, D("4400"))])):
        report = RefreshReport()
        refresh_prices(session, history, day, report)
        assert not report.failed
        assert stored() == expected


def test_set_ticker_drops_fetched_splits_but_keeps_manual(session: Session) -> None:
    fund = etf(session)
    yahoo, mine = SplitSource.YFINANCE, SplitSource.MANUAL
    session.add_all(
        [
            SecuritySplit(security_id=fund.id, date=SPLIT_DAY, ratio=D(100), source=yahoo),
            SecuritySplit(security_id=fund.id, date=date(2024, 1, 2), ratio=D(2), source=mine),
        ]
    )
    session.flush()
    set_ticker(session, fund, "OTHER.TA")
    assert stored_splits(session) == {date(2024, 1, 2): (D(2), SplitSource.MANUAL)}


def test_merging_securities_moves_splits(session: Session) -> None:
    keep, dupe = (Security(tase_number=n, isin=i, name="F", currency="ILS",
                           price_unit=PriceUnit.AGOROT, kind=SecurityKind.ETF)
                  for n, i in (("1", "IL0000000001"), ("2", None)))  # fmt: skip
    session.add_all([keep, dupe])
    session.flush()
    d1, d2, d3 = SPLIT_DAY, date(2024, 1, 2), date(2023, 1, 2)
    session.add_all([
        SecuritySplit(security_id=keep.id, date=d1, ratio=D(100), source=SplitSource.YFINANCE),
        SecuritySplit(security_id=keep.id, date=d3, ratio=D(3), source=SplitSource.MANUAL),
        SecuritySplit(security_id=dupe.id, date=d1, ratio=D(50), source=SplitSource.MANUAL),
        SecuritySplit(security_id=dupe.id, date=d2, ratio=D(2), source=SplitSource.YFINANCE),
        SecuritySplit(security_id=dupe.id, date=d3, ratio=D(9), source=SplitSource.YFINANCE),
    ])  # fmt: skip
    session.flush()
    merge_security(session, dupe, keep)
    assert stored_splits(session) == {
        d1: (D(50), SplitSource.MANUAL),  # manual beat fetched
        d2: (D(2), SplitSource.YFINANCE),  # moved
        d3: (D(3), SplitSource.MANUAL),  # the survivor's own kept
    }
    assert all(sp.security_id == keep.id for sp in session.scalars(select(SecuritySplit)))


def test_manual_price_unit_check_uses_as_traded_prices(session: Session) -> None:
    fund = etf(session)
    refresh_prices(session, SplitHistory(adjusted_closes(), {SPLIT_DAY: D(100)}), TODAY,
                   RefreshReport())  # fmt: skip
    # A correct pre-split price (4000 shekels = 400000 agorot): the stored close is 4000 agorot.
    set_manual_price(session, fund, date(2025, 2, 25), D(400000), PriceUnit.AGOROT)
    # After the split the new terms apply; the old terms are the mix-up.
    set_manual_price(session, fund, date(2025, 3, 7), D(4400), PriceUnit.AGOROT)
    with pytest.raises(UnitMismatchError):
        set_manual_price(session, fund, date(2025, 3, 7), D(440000), PriceUnit.AGOROT)
    with pytest.raises(UnitMismatchError):
        set_manual_price(session, fund, date(2025, 2, 26), D(4000), PriceUnit.AGOROT)


def test_other_listing_prices_are_unadjusted_like_yahoo() -> None:
    splits = [(SPLIT_DAY, D(100))]
    other = PricePoint(date(2025, 3, 1), PriceSource.OTHER_LISTING, D(4000), PriceUnit.AGOROT,
                       "ILS")  # fmt: skip
    quote = PriceTable([other], splits).quote(date(2025, 3, 1))
    assert quote.price == D(4000) and quote.approximate  # 40 shekels adjusted: 4000 as traded


def test_split_command(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        fund = security(tase_number="1158989")
        s.add(fund)
        s.commit()
    db.close()
    ok = main(["split", "1158989", "03/03/2025", "100"])
    assert ok == 0 and "split of 100 from 03/03/2025, manual" in capsys.readouterr().out
    db = open_database(settings)
    with db.sessions() as s:
        assert stored_splits(s) == {SPLIT_DAY: (D(100), SplitSource.MANUAL)}
    db.close()
    assert main(["split", "1158989", "03/03/2025", "1"]) == 1
    assert main(["split", "1158989", "03/03/2025", "-2"]) == 1
    assert main(["split", "nope", "03/03/2025", "2"]) == 1
    assert main(["split", "1158989", "03/03/2999", "2"]) == 1
    assert main(["split", "1158989", "garbage", "2"]) == 1
    capsys.readouterr()
    assert main(["split", "1158989", "04/03/2025", "100", "--undo"]) == 1  # none that day
    assert "no split recorded by hand" in capsys.readouterr().out
    assert main(["split", "1158989", "03/03/2025", "100", "--undo"]) == 0
    db = open_database(settings)
    with db.sessions() as s:
        assert stored_splits(s) == {}
    db.close()


def test_an_odd_day_is_a_generic_warning(session: Session) -> None:
    fund = etf(session)
    account_id = session.scalars(select(Account.id)).first()
    session.add(Transaction(
        account_id=account_id, import_id=1, security_id=fund.id, fingerprint="odd",
        value_date=date(2025, 3, 6), type=TransactionType.SELL, raw_action="x", quantity=D(-1),
        price=D(2000), price_unit=PriceUnit.AGOROT, currency="ILS", amount_ccy=D(20),
        raw_json={},
    ))  # fmt: skip
    session.flush()
    report = RefreshReport()
    refresh_prices(session, SplitHistory(adjusted_closes(), {SPLIT_DAY: D(100)}), TODAY, report)
    assert not report.failed, report.lines
    line = next(x for x in report.lines if x.startswith("Fund (1158989): warning:"))
    assert "06/03/2025" not in line and "2.2" not in line


def test_manual_split_edge_cases(session: Session) -> None:
    fund = etf(session)
    with pytest.raises(PriceError, match="at most 12 decimal places"):
        set_manual_split(session, fund, SPLIT_DAY, D("1.0000000000001"))
    set_manual_split(session, fund, SPLIT_DAY, D(50))
    session.add(SecuritySplit(security_id=fund.id, date=date(2024, 5, 5), ratio=D(2),
                              source=SplitSource.YFINANCE))  # fmt: skip
    session.flush()
    # A day Yahoo lists keeps Yahoo's: the same ratio is fine, another is refused.
    set_manual_split(session, fund, date(2024, 5, 5), D(2))
    with pytest.raises(SplitRefused) as listed:
        set_manual_split(session, fund, date(2024, 5, 5), D(3))
    assert listed.value.code == "split_listed"
    assert stored_splits(session) == {SPLIT_DAY: (D(50), SplitSource.MANUAL),
                                      date(2024, 5, 5): (D(2), SplitSource.YFINANCE)}  # fmt: skip
    for kind, unit in (
        (SecurityKind.CRYPTO, PriceUnit.CRYPTO),
        (SecurityKind.CASH, PriceUnit.MAJOR),
    ):
        fund.kind, fund.price_unit = kind, unit
        with pytest.raises(SplitRefused) as unsupported:
            set_manual_split(session, fund, SPLIT_DAY, D(2))
        assert unsupported.value.code == "split_not_supported"
    fund.kind, fund.price_unit = SecurityKind.ETF, PriceUnit.AGOROT
    with pytest.raises(PriceError, match="past day"):
        set_manual_split(session, fund, date(2999, 1, 1), D(2))


def test_split_command_needs_a_date_and_a_ratio(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        s.add(security(tase_number="1158989"))
        s.commit()
    db.close()
    assert main(["split", "1158989", "", "2"]) == 1
    assert "give a date and a ratio" in capsys.readouterr().out


def test_merge_moves_tags_and_classification(session: Session) -> None:
    """Tag links move to the survivor (a pair it already has is dropped), and the survivor's own
    classification wins; foreign keys are on, so a missed table would fail the merge."""
    from datetime import UTC, datetime

    from tik.db.models import Portfolio, PortfolioTag, SecurityClassification, SecurityTag

    keep, dupe = (
        Security(tase_number=n, isin=i, name=f"S{n}", currency="ILS", price_unit=PriceUnit.MAJOR,
                 kind=SecurityKind.ETF)
        for n, i in (("1", "IL0000000001"), ("2", None))
    )  # fmt: skip
    p = Portfolio(name="P")
    session.add_all([keep, dupe, p])
    session.flush()
    now = datetime.now(UTC)
    both, only_dupe = (
        PortfolioTag(portfolio_id=p.id, name=n, name_key=n.lower(), created_at=now)
        for n in ("Both", "Dupe")
    )
    session.add_all([both, only_dupe])
    session.flush()
    session.add_all([
        SecurityTag(portfolio_tag_id=both.id, security_id=keep.id),
        SecurityTag(portfolio_tag_id=both.id, security_id=dupe.id),
        SecurityTag(portfolio_tag_id=only_dupe.id, security_id=dupe.id),
        SecurityClassification(security_id=keep.id, region=Region.ISRAEL, updated_at=now),
        SecurityClassification(security_id=dupe.id, region=Region.EUROPE, updated_at=now),
    ])  # fmt: skip
    session.flush()
    merge_security(session, dupe, keep)
    assert {(t.portfolio_tag_id, t.security_id) for t in session.scalars(select(SecurityTag))} == {
        (both.id, keep.id),
        (only_dupe.id, keep.id),
    }
    (row,) = session.scalars(select(SecurityClassification))
    assert (row.security_id, row.region) == (keep.id, Region.ISRAEL)


def test_merge_moves_a_classification_the_survivor_lacks(session: Session) -> None:
    from datetime import UTC, datetime

    from tik.db.models import SecurityClassification

    keep, dupe = (
        Security(tase_number=n, name=f"S{n}", currency="ILS", price_unit=PriceUnit.MAJOR,
                 kind=SecurityKind.ETF)
        for n in ("1", "2")
    )  # fmt: skip
    session.add_all([keep, dupe])
    session.flush()
    session.add(SecurityClassification(security_id=dupe.id, region=Region.EUROPE,
                                       updated_at=datetime.now(UTC)))  # fmt: skip
    session.flush()
    merge_security(session, dupe, keep)
    (row,) = session.scalars(select(SecurityClassification))
    assert (row.security_id, row.region) == (keep.id, Region.EUROPE)


def test_a_found_ticker_is_checked_for_unlisted_splits(session: Session) -> None:
    # A foreign fund priced by a ticker the refresh found (old#547) is Yahoo-priced like any other.
    book, fund = split_book(session)
    fund.ticker, fund.found_ticker, fund.currency = None, "FUND", "USD"
    session.flush()
    assert account_bonuses(session, book.account) == {fund.id: [Bonus(SPLIT_DAY, D(100))]}
    fund.found_ticker = None
    session.flush()
    assert account_bonuses(session, book.account) == {}
