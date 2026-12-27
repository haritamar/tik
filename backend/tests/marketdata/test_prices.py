"""Prices: tickers, unit calibration, lookup, the refresh job and the CLI."""

from __future__ import annotations

import bisect
import re
import urllib.error
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from decimal import localcontext
from email.message import Message

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.analytics.helpers import Book
from tik.api.routes.marketdata import job_out
from tik.api.schemas import JobOut
from tik.cli import main
from tik.config import Settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    JobKind,
    JobStatus,
    PriceSource,
    PriceUnit,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    Job,
    Portfolio,
    Price,
    Security,
    Transaction,
)
from tik.db.session import open_database
from tik.marketdata.catalog import catalog, listing_kind
from tik.marketdata.other_listings import OtherListing, other_listings, tracks
from tik.marketdata.prices import (
    PRIORITY,
    PriceError,
    PricePoint,
    PriceQuote,
    PriceTable,
    calibrate,
    in_major,
    load_table,
    source_unit,
    ticker_for,
    yahoo_ticker,
)
from tik.marketdata.refresh import (
    Quotes,
    RefreshReport,
    first_needed_day,
    refresh_prices,
    yahoo_has_nothing,
)
from tik.marketdata.splits import split_factor

TODAY = date(2025, 3, 14)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("TLV:IS.FF201", "IS-FF201.TA"),
        ("LON:VUSD", "VUSD.L"),
        ("nasdaq:qqq", "QQQ"),
        (" IS-FF201.TA ", "IS-FF201.TA"),
        ("BTC-USD", "BTC-USD"),
        ("NYSE:BRK.B", "BRK-B"),
        ("LON:BT.A", "BT-A.L"),
        ("TLV: IS.FF201", "IS-FF201.TA"),
        ("^TA125.TA", "^TA125.TA"),
    ],
)
def test_yahoo_ticker(given: str, expected: str) -> None:
    assert yahoo_ticker(given) == expected


def test_yahoo_ticker_rejects() -> None:
    with pytest.raises(PriceError, match="unknown Google Finance exchange"):
        yahoo_ticker("XYZ:ABC")
    with pytest.raises(PriceError, match="doesn't look like a ticker"):
        yahoo_ticker("two words")
    with pytest.raises(PriceError, match="doesn't look like a ticker"):
        yahoo_ticker("")


def security(**kw: object) -> Security:
    defaults: dict[str, object] = {
        "tase_number": "1158989",
        "name": "Fund",
        "currency": "ILS",
        "price_unit": PriceUnit.AGOROT,
        "kind": SecurityKind.ETF,
    }
    return Security(**(defaults | kw))


def test_ticker_for_and_source_unit() -> None:
    assert ticker_for(security()) == "IS-FF201.TA"  # from the catalog
    fund = security(tase_number="5124573")  # a mutual fund: not in the catalog, so Funder
    assert ticker_for(fund) == "FUNDER"
    assert ticker_for(security(currency="USD")) is None
    assert ticker_for(security(tase_number=None, symbol="X")) is None
    assert ticker_for(security(tase_number="5124573", currency=None)) == "FUNDER"
    # a bond is never a fund: its catalog ticker, else none (priced from its reports)
    assert ticker_for(security(tase_number="5124573", kind=SecurityKind.BOND)) is None
    assert ticker_for(security(kind=SecurityKind.BOND)) == "IS-FF201.TA"
    assert ticker_for(security(ticker="IS-FF201.TA")) == "IS-FF201.TA"
    btc = security(tase_number=None, symbol="BTC", price_unit=PriceUnit.CRYPTO, currency="USD")
    assert ticker_for(btc) == "BTC-USD"
    assert source_unit("IS-FF201.TA", "ILA") == ("ILS", PriceUnit.AGOROT)
    assert source_unit("IS-FF201.TA", None) == ("ILS", PriceUnit.AGOROT)
    assert source_unit("VOD.L", "GBp") == ("GBP", PriceUnit.AGOROT)
    assert source_unit("VUSD.L", "USD") == ("USD", PriceUnit.MAJOR)
    assert source_unit("BTC-USD", "USD") == ("USD", PriceUnit.CRYPTO)


def test_calibrate() -> None:
    assert calibrate(D("37640"), D("37900"), PriceUnit.AGOROT) is PriceUnit.AGOROT
    assert calibrate(D("37640"), D("379"), PriceUnit.MAJOR) is PriceUnit.AGOROT
    assert calibrate(D("376.4"), D("37900"), PriceUnit.AGOROT) is PriceUnit.MAJOR
    with pytest.raises(PriceError, match=r"-50.0% off the holdings report"):
        calibrate(D("100"), D("200"), PriceUnit.MAJOR)
    with pytest.raises(PriceError, match="isn't positive"):
        calibrate(D("100"), D("0"), PriceUnit.MAJOR)


def p(day: int, source: PriceSource, price: str, unit: PriceUnit = PriceUnit.AGOROT) -> PricePoint:
    return PricePoint(date(2025, 3, day), source, D(price), unit, "ILS")


def test_table_priority_staleness_and_trades() -> None:
    table = PriceTable([
        p(3, PriceSource.HOLDINGS_REPORT, "10000"),
        p(3, PriceSource.YFINANCE, "10100"),
        p(4, PriceSource.MANUAL, "99", PriceUnit.MAJOR),
        p(4, PriceSource.YFINANCE, "10200"),
        p(28, PriceSource.TRANSACTION, "11000"),
    ])  # fmt: skip
    q = table.quote(date(2025, 3, 3))
    assert (q.price, q.currency, q.source) == (D(101), "ILS", PriceSource.YFINANCE)
    assert table.quote(date(2025, 3, 4)).price == D(99)  # manual wins
    later = table.quote(date(2025, 3, 10))  # last known
    assert (later.price, later.day, later.approximate) == (D(99), date(2025, 3, 4), False)
    trade = table.quote(date(2025, 3, 25))  # stale; a trade 3 days later stands in
    assert (trade.price, trade.approximate) == (D(110), True)
    # Nothing before the day: its first price after it, held back and labelled (old#444).
    first = table.quote(date(2025, 3, 1))
    assert (first.price, first.day, first.held, first.approximate, first.estimated) == (
        D(101), date(2025, 3, 3), "first_price", True, True)  # fmt: skip
    with pytest.raises(PriceError, match="no price on or shortly before 2025-03-01"):
        PriceTable([]).quote(date(2025, 3, 1))


def test_interpolation_between_real_prices() -> None:
    def at(day: int, price: str, currency: str = "ILS") -> PricePoint:
        return PricePoint(date(2025, 3, day), PriceSource.YFINANCE, D(price), PriceUnit.MAJOR,
                          currency)  # fmt: skip

    table = PriceTable([at(1, "100"), at(31, "121")])
    mid = table.quote(date(2025, 3, 16))  # 15 of 30 days: 100 * 1.21 ** 0.5
    assert (mid.price, mid.currency, mid.day) == (D("110.000000000000"), "ILS", date(2025, 3, 16))
    assert mid.approximate and mid.interpolated
    assert mid.estimated_between == (date(2025, 3, 1), date(2025, 3, 31))
    two_thirds = table.quote(date(2025, 3, 21))  # 100 * 1.21 ** (2/3) = 113.5508..., 12 places
    assert two_thirds.price == D("113.550812700200")
    # A real price still wins within the limits, and the stale one is exact, not estimated.
    near = PriceTable([at(1, "100"), at(31, "121")]).quote(date(2025, 3, 5))
    assert (near.price, near.approximate) == (D(100), False)


def test_interpolation_uses_trades_and_agorot_and_needs_both_sides() -> None:
    table = PriceTable([
        PricePoint(date(2025, 3, 1), PriceSource.HOLDINGS_REPORT, D("10000"), PriceUnit.AGOROT,
                   "ILS"),
        PricePoint(date(2025, 3, 31), PriceSource.TRANSACTION, D("121"), PriceUnit.MAJOR, "ILS"),
    ])  # fmt: skip
    assert table.quote(date(2025, 3, 16)).price == D("110.000000000000")
    after = table.quote(date(2025, 4, 30))  # nothing after: the trade stands in, as it is
    assert (after.price, after.day, after.last_known) == (D(121), date(2025, 3, 31), True)
    before = table.quote(date(2025, 2, 1))  # nothing before: the first price, held back
    assert (before.price, before.day, before.held) == (D(100), date(2025, 3, 1), "first_price")


def test_interpolation_falls_back_on_mixed_currencies_and_refuses_non_positive_prices() -> None:
    def pt(day: int, price: str, currency: str) -> PricePoint:
        return PricePoint(date(2025, 3, day), PriceSource.MANUAL, D(price), PriceUnit.MAJOR,
                          currency)  # fmt: skip

    mixed = PriceTable([pt(1, "100", "ILS"), pt(31, "30", "USD")]).quote(date(2025, 3, 16))
    assert (mixed.price, mixed.currency, mixed.day, mixed.last_known) == (
        D(100),
        "ILS",
        date(2025, 3, 1),
        True,
    )  # the earlier price as it is, never a blend of two currencies
    # A close of exactly 0 can mean a worthless security: within 10 days `quote` gives 0, so the
    # last known price is that 0 too (labelled), never an older positive price.
    assert PriceTable([pt(1, "0", "ILS")]).quote(date(2025, 3, 5)).price == 0
    zero = PriceTable([pt(1, "0", "ILS"), pt(31, "30", "ILS")]).quote(date(2025, 3, 16))
    assert (zero.price, zero.day, zero.last_known) == (D(0), date(2025, 3, 1), True)
    after_100 = PriceTable([pt(1, "100", "ILS"), pt(10, "0", "ILS")]).quote(date(2025, 6, 9))
    assert (after_100.price, after_100.day, after_100.last_known) == (D(0), date(2025, 3, 10), True)
    with pytest.raises(PriceError, match="no price"):
        PriceTable([pt(1, "-5", "ILS")]).quote(date(2025, 6, 9))  # a negative one never is
    # A later price that isn't positive can't be interpolated to, but the earlier one is real.
    only_before = PriceTable([pt(1, "100", "ILS"), pt(31, "0", "ILS")]).quote(date(2025, 3, 16))
    assert (only_before.price, only_before.last_known) == (D(100), True)


def test_a_transfers_price_is_the_last_known_only_when_nothing_else_is() -> None:
    def pt(day: date, price: str, source: PriceSource, basis: bool = False) -> PricePoint:
        return PricePoint(day, source, D(price), PriceUnit.MAJOR, "ILS", basis)

    d1, d2 = date(2025, 11, 1), date(2025, 11, 2)
    table = PriceTable([pt(d1, "100", PriceSource.MANUAL),
                        pt(d2, "40", PriceSource.TRANSACTION, basis=True)])  # fmt: skip
    for day in (date(2025, 11, 11), date(2025, 11, 12), date(2025, 11, 20)):
        q = table.quote(day)
        assert (q.price, q.day) == (D(100), d1), day  # the value doesn't jump when it turns old
        assert q.last_known == (day > date(2025, 11, 11))
    only = PriceTable([pt(d2, "40", PriceSource.TRANSACTION, basis=True)])
    q = only.quote(date(2025, 11, 20))  # nothing else: the transfer's price is all there is
    assert (q.price, q.day, q.last_known) == (D(40), d2, True)
    bought = PriceTable([pt(d1, "100", PriceSource.TRANSACTION),
                         pt(d2, "40", PriceSource.TRANSACTION, basis=True)])  # fmt: skip
    assert bought.quote(date(2025, 11, 20)).price == D(100)  # a buy is a market price


def test_a_bonus_issues_zero_priced_trade_is_skipped() -> None:
    table = PriceTable(
        [
            PricePoint(date(2025, 11, 1), PriceSource.MANUAL, D(1000), PriceUnit.MAJOR, "ILS"),
            PricePoint(date(2025, 11, 3), PriceSource.TRANSACTION, D(0), PriceUnit.MAJOR, "ILS"),
        ],
        [(date(2025, 11, 3), D(10))],  # 1:10 split
    )
    # 100 units (10 and the 90 of the bonus issue) at 100 each: 10,000, and it stays.
    for day in (date(2025, 11, 11), date(2025, 11, 12), date(2025, 12, 31)):
        q = table.quote(day)
        assert (q.price, q.day) == (D(100), date(2025, 11, 1)), day
    assert table.quote(date(2025, 11, 12)).last_known
    with pytest.raises(PriceError, match="no price"):
        PriceTable(
            [PricePoint(date(2025, 11, 3), PriceSource.TRANSACTION, D(0), PriceUnit.MAJOR, "ILS")]
        ).quote(date(2025, 12, 31))


NOV = date(2025, 11, 1)


def nov(day: int, price: str, source: PriceSource = PriceSource.TRANSACTION,
        basis: bool = False) -> PricePoint:  # fmt: skip
    return PricePoint(NOV + timedelta(days=day - 1), source, D(price), PriceUnit.MAJOR, "ILS",
                      basis)  # fmt: skip


@pytest.mark.parametrize("arrival", [nov(6, "40", basis=True), nov(6, "0"), nov(6, "-3"),
                                     nov(6, "0", basis=True)])  # fmt: skip
def test_units_that_arrive_without_a_market_price_cause_no_false_drop(arrival: PricePoint) -> None:
    """old#405: 10 units, last close 100 on 01/11, and 5 more on 06/11 by transfer at 40 (what they
    once cost) or as a bonus at 0: 1,500 on every day, through the days a trade is nearby."""
    table = PriceTable([nov(1, "100", PriceSource.YFINANCE), arrival])
    for day in range(6, 40):
        q = table.quote(NOV + timedelta(days=day - 1))
        assert (15 * q.price, q.day, q.last_known) == (D(1500), NOV, day > 11), day


def test_the_nearby_trade_is_a_buy_or_sell_even_when_a_transfer_is_nearer() -> None:
    table = PriceTable([nov(10, "40", basis=True), nov(11, "0"), nov(15, "100")])
    q = table.quote(date(2025, 11, 10))
    assert (q.price, q.day, q.last_known) == (D(100), date(2025, 11, 15), False)


def test_the_estimate_between_two_prices_ignores_transfers_and_zero_priced_trades() -> None:
    ends = [nov(1, "100", PriceSource.YFINANCE), nov(61, "121", PriceSource.YFINANCE)]
    table = PriceTable([*ends, nov(14, "40", basis=True), nov(20, "0"), nov(45, "30", basis=True),
                        nov(50, "0")])  # fmt: skip
    q = table.quote(NOV + timedelta(days=30))  # the middle: 100 * 1.21 ** 0.5
    assert (q.price, q.estimated_between) == (D(110), (NOV, NOV + timedelta(days=60)))
    for day in range(12, 61):  # a transfer or a bonus near the day changes nothing either
        at = NOV + timedelta(days=day - 1)
        assert table.quote(at) == PriceTable(ends).quote(at)
    # Only a transfer after the day: no estimate towards it, the last close stands in.
    q = PriceTable([ends[0], nov(45, "30", basis=True)]).quote(date(2025, 11, 20))
    assert (q.price, q.last_known) == (D(100), True)


def test_a_transfers_price_is_used_when_no_market_price_is_before_the_day() -> None:
    table = PriceTable([nov(10, "100", basis=True), nov(40, "121", PriceSource.YFINANCE)])
    for day in (3, 10, 17):  # near it; the close after the day is never carried backwards
        q = table.quote(NOV + timedelta(days=day - 1))
        assert (q.price, q.day, q.approximate) == (D(100), date(2025, 11, 10), True)
    assert table.quote(NOV + timedelta(days=24)).price == D(110)  # halfway to the close
    # Nothing before the day: the first market price after it is held back (a transfer's only
    # when there is none, as for an estimate).
    held = table.quote(date(2025, 11, 2))
    assert (held.price, held.day, held.held) == (D(121), date(2025, 12, 10), "first_price")
    alone = PriceTable([nov(10, "100", basis=True)]).quote(date(2025, 11, 2))
    assert (alone.price, alone.held) == (D(100), "first_price")
    two = PriceTable([nov(1, "100", basis=True), nov(31, "121", basis=True)])
    assert two.quote(date(2025, 11, 16)).price == D(110)  # transfers are all there is
    negative = PriceTable([nov(1, "-5", PriceSource.MANUAL), nov(14, "40", basis=True)])
    assert negative.quote(date(2025, 11, 14)).price == D(40)  # a negative price is no price
    with pytest.raises(PriceError, match="no price"):  # a bonus alone gives no price, not 0
        PriceTable([nov(10, "0")]).quote(date(2025, 11, 10))


def test_lookups_change_only_where_a_transfer_or_a_price_of_zero_was_used() -> None:
    """The rule before old#405 re-implemented, against random tables: the lookup gives the same
    quote, flags included, on every day that rule looked at no transfer and at no trade at zero
    or below. And such trades never matter where the others give a price."""
    import random

    def bad(p: PricePoint) -> bool:
        return p.source is PriceSource.TRANSACTION and (p.basis or p.price <= 0)

    def original(
        t: PriceTable, trades: list[PricePoint], day: date
    ) -> tuple[PriceQuote | None, list[PricePoint]]:
        """The old quote (None: it failed) and the points it looked at."""
        i = bisect.bisect_right(t.days, day)
        if i and day - t.days[i - 1] <= timedelta(days=10):
            p = t.best[t.days[i - 1]]
            return PriceQuote(t._carried(p, day), p.currency, p.day, p.source), [p]
        near = [x for x in trades if abs((x.day - day).days) <= 7]
        if near:
            p = min(near, key=lambda x: (abs((x.day - day).days), x.day))
            return PriceQuote(t._carried(p, day), p.currency, p.day, p.source), [p]
        before = [t.best[d] for d in t.days if d < day] + [x for x in trades if x.day < day]
        after = [t.best[d] for d in t.days if d > day] + [x for x in trades if x.day > day]
        if not before:
            return None, []
        p0 = max(before, key=lambda p: (p.day, -PRIORITY[p.source]))
        p1 = min(after, key=lambda p: (p.day, PRIORITY[p.source]), default=None)
        a = in_major(p0.price, p0.unit)
        if p1 is not None and p0.currency == p1.currency and a > 0 and p1.price > 0:
            fa, fb = split_factor(p0.day, t.splits), split_factor(p1.day, t.splits)
            a, b = a / fa, in_major(p1.price, p1.unit) / fb
            share = D((day - p0.day).days) / D((p1.day - p0.day).days)
            with localcontext() as ctx:
                ctx.prec = 40
                price = a * ((b / a).ln() * share).exp() * split_factor(day, t.splits)
                price = price.quantize(D(1).scaleb(-12))
            q = PriceQuote(price, p0.currency, day, p0.source, (p0.day, p1.day))
            return q, [p0, p1]
        looked = [p0] if p1 is None else [p0, p1]
        if a < 0:
            return None, looked
        carried = t._carried(p0, day)
        return PriceQuote(carried, p0.currency, p0.day, p0.source, last_known=True), looked

    def quote(t: PriceTable, day: date) -> PriceQuote | None:
        try:
            return t._quote(day)  # what a day with a price before it gets (not `_held`)
        except PriceError:
            return None

    rng = random.Random(405)
    sources = [PriceSource.MANUAL, PriceSource.YFINANCE, PriceSource.HOLDINGS_REPORT,
               PriceSource.TRANSACTION, PriceSource.TRANSACTION,
               PriceSource.OTHER_LISTING]  # fmt: skip
    units = [PriceUnit.MAJOR, PriceUnit.AGOROT]
    base = date(2025, 1, 1)
    same = changed = 0
    for _ in range(400):
        points = []
        for _ in range(rng.randrange(1, 8)):
            source = rng.choice(sources)
            basis = source is PriceSource.TRANSACTION and rng.random() < 0.4
            points.append(PricePoint(base + timedelta(days=rng.randrange(120)), source,
                                     D(rng.choice([-5, 0, 1, 5, 50, 100, 250])), rng.choice(units),
                                     rng.choice(["ILS", "ILS", "USD"]), basis))  # fmt: skip
        splits = [(base + timedelta(days=rng.randrange(120)), D(10))] if rng.random() < 0.5 else []
        table = PriceTable(points, splits)
        market = PriceTable([p for p in points if not bad(p)], splits)
        trades = sorted((p for p in points if p.source is PriceSource.TRANSACTION),
                        key=lambda p: p.day)  # fmt: skip
        for offset in range(-10, 200, 3):
            day = base + timedelta(days=offset)
            q = quote(table, day)
            want, looked = original(table, trades, day)
            if not any(bad(p) for p in looked):
                assert q == want
                same += 1
            elif q != want:
                changed += 1
            if (by_market := quote(market, day)) is not None:
                assert q == by_market
    assert same > 1000 and changed > 1000  # both really compared


def test_the_last_known_price_stands_in_however_old() -> None:
    def close(day: date, price: str, source: PriceSource = PriceSource.YFINANCE) -> PricePoint:
        return PricePoint(day, source, D(price), PriceUnit.MAJOR, "ILS")

    table = PriceTable([close(date(2025, 3, 1), "100")])
    assert table.quote(date(2025, 3, 11)).approximate is False  # 10 days: exact, as before
    for day in (date(2025, 3, 12), date(2025, 6, 9)):  # 11 and 100 days
        q = table.quote(day)
        assert (q.price, q.day, q.last_known, q.approximate, q.interpolated) == (
            D(100),
            date(2025, 3, 1),
            True,
            True,
            False,
        )
    back = table.quote(date(2025, 2, 28))  # carried backwards only as its own kind (old#444)
    assert (back.price, back.day, back.last_known, back.held) == (
        D(100), date(2025, 3, 1), False, "first_price")  # fmt: skip
    with_trade = PriceTable([close(date(2025, 3, 1), "100"),
                             close(date(2025, 3, 25), "108", PriceSource.TRANSACTION)])  # fmt: skip
    near = with_trade.quote(date(2025, 3, 31))  # a nearby trade still comes first
    assert (near.price, near.last_known, near.approximate) == (D(108), False, True)
    later = with_trade.quote(date(2025, 4, 30))  # the newest point, a trade here
    assert (later.price, later.day, later.last_known) == (D(108), date(2025, 3, 25), True)
    # A day between two prices is estimated as it always was.
    between = PriceTable([close(date(2025, 3, 1), "100"), close(date(2025, 3, 31), "121")])
    assert between.quote(date(2025, 3, 16)).last_known is False
    # A source's own close beats a report price the same day when carried.
    tie = PriceTable([close(date(2025, 3, 1), "100"),
                      close(date(2025, 3, 1), "90", PriceSource.HOLDINGS_REPORT)])  # fmt: skip
    assert tie.quote(date(2025, 6, 9)).price == D(100)


def test_a_last_known_price_is_put_in_the_terms_of_the_day_asked() -> None:
    splits = [(date(2025, 3, 20), D(10))]  # 1:10, after the last price
    as_traded = PriceTable([PricePoint(date(2025, 3, 1), PriceSource.MANUAL, D(500),
                                       PriceUnit.MAJOR, "ILS")], splits)  # fmt: skip
    q = as_traded.quote(date(2025, 6, 9))
    assert (q.price, q.last_known) == (D(50), True)
    assert as_traded.quote(date(2025, 3, 12)).price == D(500)  # before the split: as traded
    adjusted = PriceTable([PricePoint(date(2025, 3, 1), PriceSource.YFINANCE, D(50),
                                      PriceUnit.MAJOR, "ILS")], splits)  # fmt: skip
    assert adjusted.quote(date(2025, 6, 9)).price == D(50)


# --- DB ----------------------------------------------------------------------------------------


def holding(session: Session, sec: Security, as_of: date, price: str | None) -> HoldingsSnapshot:
    portfolio = session.scalars(select(Portfolio)).first()
    if portfolio is None:
        portfolio = Portfolio(name="Portfolio")
        session.add(portfolio)
        session.flush()
    account = session.scalars(select(Account)).first()
    if account is None:
        account = Account(portfolio_id=portfolio.id, institution=Institution.SPARK,
                          display_name="S",
                          account_kind=AccountKind.HISHTALMUT, cash_model=CashModel.INSIDE,
                          base_currency="ILS")  # fmt: skip
        session.add(account)
        session.flush()
    if sec.id is None:
        session.add(sec)
        session.flush()
    imp = Import(portfolio_id=portfolio.id, account_id=account.id, file_name="x",
                 file_sha256="0" * 64,
                 raw_path="x", imported_at=datetime(2025, 1, 1, tzinfo=UTC),
                 status=ImportStatus.COMMITTED)  # fmt: skip
    session.add(imp)
    session.flush()
    snap = HoldingsSnapshot(account_id=account.id, import_id=imp.id, as_of=as_of,
                            security_id=sec.id, quantity=D(10),
                            price=None if price is None else D(price))  # fmt: skip
    session.add(snap)
    session.flush()
    return snap


def no_page(url: str) -> str:
    """Funder without a page for the number, such as a bond it doesn't know."""
    raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)


class History:
    def __init__(self, closes: dict[date, D] | Exception, currency: str | None = "ILA") -> None:
        self.closes, self.currency = closes, currency
        self.calls: list[tuple[str, date, date]] = []

    def __call__(self, symbol: str, start: date, end: date) -> Quotes:
        self.calls.append((symbol, start, end))
        if isinstance(self.closes, Exception):
            raise self.closes
        return Quotes(dict(self.closes), self.currency)


def stored(session: Session) -> dict[date, D]:
    return {x.date: x.close for x in session.scalars(select(Price))}


def test_refresh_prices_calibrated_against_the_report(session: Session) -> None:
    fund = security(ticker="IS-FF201.TA")
    holding(session, fund, date(2025, 3, 8), "37900")  # a Saturday: Thursday's close is compared
    history = History({date(2025, 3, 6): D("37640"), date(2025, 3, 10): D("37700")})
    report = RefreshReport()
    refresh_prices(session, history, TODAY, report)
    assert history.calls == [("IS-FF201.TA", date(2025, 2, 26), TODAY)]
    assert report.lines == ["Fund (1158989): 2 new price(s) from IS-FF201.TA"]
    [(_, sid, level, note)] = report.scoped  # the provider as a code, never the ticker
    assert (sid, level, note.code) == (fund.id, "info", "prices_new")
    assert note.params == {"count": 2, "provider": "yahoo"}
    # The first fetch covers every portfolio's days, so the shared line has no count.
    assert [(i, n.code, n.params) for i, _, n in report.results] == [
        (fund.id, "prices_new", {"provider": "yahoo"})
    ]
    assert stored(session) == {date(2025, 3, 6): D("37640"), date(2025, 3, 10): D("37700")}
    row = session.scalars(select(Price)).first()
    assert row is not None and (row.unit, row.currency) == (PriceUnit.AGOROT, "ILS")
    quote = load_table(session, fund, session.scalars(select(Portfolio.id)).one()).quote(
        date(2025, 3, 12)
    )
    assert (quote.price, quote.source) == (D("377"), PriceSource.YFINANCE)
    # Next time: from the last stored close, which is updated (it may have been intraday).
    history.closes = {date(2025, 3, 10): D("37750"), date(2025, 3, 11): D("37800")}
    refresh_prices(session, history, TODAY, RefreshReport())
    assert history.calls[-1][1] == date(2025, 3, 10)
    assert stored(session)[date(2025, 3, 10)] == D("37750")
    assert len(stored(session)) == 3


def test_refresh_prices_refuses_a_wrong_ticker(session: Session) -> None:
    holding(session, security(ticker="TEVA.TA"), date(2025, 3, 6), "37900")
    report = RefreshReport()
    refresh_prices(session, History({date(2025, 3, 6): D("5000")}), TODAY, report)
    assert report.failed and "off the holdings report: wrong ticker?" in report.lines[0]
    assert stored(session) == {}


@pytest.mark.parametrize(
    ("history", "message"),
    [
        (History({}), "returned no prices: check the ticker"),
        (History({date(2025, 3, 6): D("-1")}), "unexpected"),
        (History({date(2025, 3, 6): D("1")}, currency="USD"), "quoted in USD, the security in ILS"),
        (History(OSError("down")), "OSError: down"),
    ],
)
def test_refresh_prices_failures(session: Session, history: History, message: str) -> None:
    holding(session, security(ticker="IS-FF201.TA"), date(2025, 3, 6), None)
    report = RefreshReport()
    refresh_prices(session, history, TODAY, report)
    assert report.failed and message in report.lines[0]


def test_refresh_prices_catalog_ticker_without_prices(session: Session) -> None:
    holding(session, security(), date(2025, 3, 6), None)  # the catalog's IS-FF201.TA
    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report)
    assert not report.failed  # a default Yahoo dropped is listed, not a failure
    assert report.lines == [
        "Yahoo has no prices for the default ticker of 1 security(ies), set one with "
        "`tik ticker`: Fund (1158989) (IS-FF201.TA)"
    ]
    # The API shows it per security, to the portfolios who hold it.
    assert [text for _, text in report.securities] == [
        "Yahoo has no prices for its default ticker IS-FF201.TA: set one"
    ]
    assert report.general == []
    assert [(lv, n.code) for _, lv, n in report.results] == [("warning", "default_ticker_unknown")]
    report = RefreshReport()
    refresh_prices(session, History(OSError("down")), TODAY, report)
    assert report.failed and "OSError: down" in report.lines[0]  # other failures stay loud


def test_refresh_prices_crypto_default_without_prices(session: Session) -> None:
    coin = security(tase_number=None, symbol="ZZZ", name="Coin", currency="USD",
                    price_unit=PriceUnit.CRYPTO, kind=SecurityKind.CRYPTO)  # fmt: skip
    holding(session, coin, date(2025, 3, 6), None)
    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report)
    assert not report.failed and report.lines[0].endswith("Coin (ZZZ) (ZZZ-USD)")


def test_yahoo_has_nothing() -> None:
    from yfinance import exceptions as yfe

    class Response:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

    class HTTPError(OSError):
        def __init__(self, status_code: int) -> None:
            self.response = Response(status_code)

    assert yahoo_has_nothing(yfe.YFPricesMissingError("X.TA", "no data"))
    assert yahoo_has_nothing(yfe.YFTzMissingError("X.TA"))
    assert yahoo_has_nothing(HTTPError(404))  # an unknown ticker
    assert not yahoo_has_nothing(HTTPError(503))  # an outage
    assert not yahoo_has_nothing(yfe.YFRateLimitError())
    assert not yahoo_has_nothing(OSError("timed out"))


def test_refresh_prices_currency_unknown_and_missing_tickers(session: Session) -> None:
    foreign = security(tase_number="999", currency=None, price_unit=PriceUnit.MAJOR,
                       ticker="VUSD.L")  # fmt: skip
    holding(session, foreign, date(2025, 3, 6), "28")
    holding(session, security(tase_number="5", name="No ticker"), date(2025, 3, 6), "100")
    cash = security(tase_number="9999905", name="Cash", kind=SecurityKind.CASH)
    holding(session, cash, date(2025, 3, 6), "1")
    report = RefreshReport()

    def not_a_fund(url: str) -> str:  # Funder redirects an unknown number to its 404 page
        raise urllib.error.HTTPError(url, 302, "Found", Message(), None)

    history = History({date(2025, 3, 6): D("28")}, currency=None)
    refresh_prices(session, history, TODAY, report, not_a_fund)
    assert "VUSD.L's currency isn't known" in report.lines[0]
    assert report.lines[1] == "no ticker for 1 security(ies), set with `tik ticker`: No ticker (5)"
    report = RefreshReport()
    refresh_prices(session, History({date(2025, 3, 6): D("28.1")}, "USD"), TODAY, report,
                   not_a_fund)  # fmt: skip
    assert "1 new price(s) from VUSD.L" in report.lines[0]  # not checked: report has no currency


def test_load_table_uses_reports_and_trades(session: Session) -> None:
    fund = security()
    holding(session, fund, date(2025, 3, 6), "37900")
    imp_id = session.scalars(select(Import.id)).first()
    account_id = session.scalars(select(Account.id)).first()
    session.add(Transaction(account_id=account_id, import_id=imp_id, security_id=fund.id,
                            fingerprint="f", value_date=date(2025, 4, 1), type=TransactionType.BUY,
                            raw_action="x", quantity=D(1), price=D("38000"),
                            price_unit=PriceUnit.AGOROT, currency="ILS", amount_ccy=D(-380),
                            raw_json={}))  # fmt: skip
    session.flush()
    table = load_table(session, fund, session.scalars(select(Portfolio.id)).one())
    assert table.quote(date(2025, 3, 7)).source is PriceSource.HOLDINGS_REPORT
    assert table.quote(date(2025, 3, 30)).price == D(380)


def test_load_table_marks_a_transfers_price_as_a_basis(session: Session) -> None:
    fund = security()
    holding(session, fund, date(2025, 3, 6), "37900")
    imp_id = session.scalars(select(Import.id)).first()
    account_id = session.scalars(select(Account.id)).first()
    for n, kind in enumerate([TransactionType.BUY, TransactionType.SECURITY_TRANSFER_IN]):
        session.add(Transaction(account_id=account_id, import_id=imp_id, security_id=fund.id,
                                fingerprint=f"t{n}", value_date=date(2025, 3, 7 + n), type=kind,
                                raw_action="x", quantity=D(1), price=D("100"),
                                price_unit=PriceUnit.MAJOR, currency="ILS", amount_ccy=D(-100),
                                raw_json={}))  # fmt: skip
    session.flush()
    table = load_table(session, fund, session.scalars(select(Portfolio.id)).one())
    assert [(t.day.day, t.basis) for t in table.trades] == [(7, False)]
    assert [(t.day.day, t.basis) for t in table.transfers] == [(8, True)]


def test_ticker_and_price_commands(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        fund = security()
        holding(s, fund, date(2025, 3, 6), "37900")
        coin = security(tase_number=None, symbol="BTC", name="Coin", currency="USD",
                        price_unit=PriceUnit.CRYPTO, kind=SecurityKind.CRYPTO)  # fmt: skip
        holding(s, coin, date(2025, 3, 6), None)
        london = security(tase_number="88000003", name="VUSD LN", currency="USD",
                          price_unit=PriceUnit.MAJOR)  # fmt: skip
        holding(s, london, date(2025, 3, 6), None)
        s.add(Price(security_id=fund.id, date=date(2025, 3, 6), source=PriceSource.YFINANCE,
                    close=D(1), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
        s.commit()
    db.close()
    capsys.readouterr()
    assert main(["ticker"]) == 0
    out = capsys.readouterr().out
    assert "Fund (1158989): IS-FF201.TA (catalog)" in out
    assert "Coin (BTC): BTC-USD (default)" in out
    assert "VUSD LN (88000003): VUSD.L (from reports)" in out
    assert main(["ticker", "1158989", "TLV:IS.FF201"]) == 0
    assert "IS-FF201.TA (from TLV:IS.FF201)" in capsys.readouterr().out
    assert main(["ticker", "nope", "X"]) == 1
    assert main(["ticker", "1158989"]) == 1  # neither a ticker nor --clear: nothing changes
    assert main(["ticker", "1158989", "XYZ:ABC"]) == 1
    assert main(["ticker", "1158989", "funder"]) == 0
    assert "Fund (1158989): FUNDER" in capsys.readouterr().out
    assert main(["ticker", "1158989", "X.TA", "--clear"]) == 1
    assert main(["ticker", "1158989", "--clear"]) == 0
    assert "ticker cleared" in capsys.readouterr().out
    assert main(["price", "1158989", "06/03/2025", "380.5", "--unit", "major"]) == 0
    assert main(["price", "1158989", "06/03/2025", "381"]) == 0  # replaces, in the report unit
    assert main(["price", "1158989", "32/03/2025", "1"]) == 1
    assert main(["price", "1158989", "06/03/2025", "-1"]) == 1
    assert main(["price", "1158989", "", "1"]) == 1
    assert main(["price", "1158989", "06/03/2025", "1.0000000000001"]) == 1
    assert main(["price", "1158989", "07/03/2025", "381.0000000000000"]) == 0  # 381 really
    assert main(["price", "nope", "06/03/2025", "1"]) == 1
    db = open_database(settings)
    with db.sessions() as s:
        rows = {(x.source, x.close, x.unit) for x in s.scalars(select(Price))}
        assert rows == {(PriceSource.MANUAL, D(381), PriceUnit.AGOROT)}  # fetched ones removed
        assert len(s.scalars(select(Price)).all()) == 2
    db.close()


@pytest.mark.live
def test_live_yahoo_tickers() -> None:  # pragma: no cover - network
    from tik.marketdata.refresh import yfinance_history

    tase = yfinance_history(yahoo_ticker("TLV:IS.FF201"), date(2026, 10, 1), date(2026, 10, 30))
    assert tase.closes and source_unit("IS-FF201.TA", tase.currency) == ("ILS", PriceUnit.AGOROT)
    london = yfinance_history(yahoo_ticker("LON:VUSD"), date(2026, 10, 1), date(2026, 10, 30))
    assert london.closes and london.currency == "USD"


def test_a_declared_unit_the_report_contradicts_fails(session: Session) -> None:
    """Yahoo says dollars but the closes are 100x the report: never store a unit that a later
    run would read differently."""
    fund = security(tase_number="7", currency="USD", price_unit=PriceUnit.MAJOR,
                    ticker="X.L")  # fmt: skip
    holding(session, fund, date(2025, 3, 6), "28")
    report = RefreshReport()
    refresh_prices(session, History({date(2025, 3, 6): D("2800")}, "USD"), TODAY, report)
    assert report.failed and "match the report only in agorot" in report.lines[0]
    assert stored(session) == {}


BOND = {"tase_number": "1109495", "name": "Bond", "kind": SecurityKind.BOND}
BOND_TICKER = "PLAZ-B1.TA"  # the catalog's, from TASE's corporate bonds list


@pytest.mark.parametrize("close", ["10670", "9330", "11000", "9000"])
def test_a_thinly_traded_bonds_last_trade_is_no_wrong_ticker(session: Session, close: str) -> None:
    """Yahoo has a bond's last trade, the report TASE's closing price: several percent apart."""
    bond = security(**BOND)
    assert ticker_for(bond) == BOND_TICKER
    holding(session, bond, date(2025, 3, 6), "10000")
    report = RefreshReport()
    refresh_prices(session, History({date(2025, 3, 6): D(close)}), TODAY, report, no_page)
    assert not report.failed, report.lines
    assert stored(session) == {date(2025, 3, 6): D(close)}
    # The next days aren't lost either, though the report stays the latest.
    refresh_prices(session, History({date(2025, 3, 10): D("10650")}), TODAY, report, no_page)
    assert not report.failed, report.lines
    assert stored(session) == {date(2025, 3, 6): D(close), date(2025, 3, 10): D("10650")}


@pytest.mark.parametrize(
    ("close", "currency", "message"),
    [
        ("106.7", "ILA", "match the report only in major"),  # shekels declared as agorot
        ("10670", "ILS", "match the report only in agorot"),  # agorot declared as shekels
        ("1067000", "ILA", "wrong ticker?"),
        ("11100", "ILA", "wrong ticker?"),  # 11% off
        ("8900", "ILA", "wrong ticker?"),
    ],
)
def test_a_bonds_unit_error_still_fails(
    session: Session, close: str, currency: str, message: str
) -> None:
    holding(session, security(**BOND), date(2025, 3, 6), "10000")
    report = RefreshReport()
    refresh_prices(session, History({date(2025, 3, 6): D(close)}, currency), TODAY, report, no_page)
    assert report.failed and message in report.lines[0]
    assert stored(session) == {}


@pytest.mark.parametrize(
    "kw",
    [
        BOND | {"ticker": "PLAZ-B2.TA"},  # a ticker the catalog didn't check for this bond
        {"kind": SecurityKind.BOND},  # not on a bond list, whatever its kind says
        {},
    ],
)
def test_only_a_bonds_catalog_ticker_gets_the_wider_limit(
    session: Session, kw: dict[str, object]
) -> None:
    holding(session, security(**kw), date(2025, 3, 6), "10000")
    report = RefreshReport()
    refresh_prices(session, History({date(2025, 3, 6): D("10670")}), TODAY, report)
    assert report.failed and "+6.7% off the holdings report: wrong ticker?" in report.lines[0]
    assert stored(session) == {}


def test_calibration_uses_stored_closes_and_trades(session: Session) -> None:
    fund = security(ticker="TEVA.TA")
    holding(session, fund, date(2025, 3, 6), None)  # no report price: a trade is the reference
    account_id = session.scalars(select(Account.id)).first()
    imp_id = session.scalars(select(Import.id)).first()
    session.add(Transaction(account_id=account_id, import_id=imp_id, security_id=fund.id,
                            fingerprint="t", value_date=date(2025, 3, 6), type=TransactionType.BUY,
                            raw_action="x", quantity=D(1), price=D("37900"), currency="ILS",
                            amount_ccy=D(-379), raw_json={}))  # fmt: skip
    session.flush()
    report = RefreshReport()
    refresh_prices(session, History({date(2025, 3, 6): D("5000")}), TODAY, report)
    assert report.failed and "wrong ticker?" in report.lines[0]
    # Closes stored before a report arrives are checked against it on the next run.
    session.add(Price(security_id=fund.id, date=date(2025, 3, 10), source=PriceSource.YFINANCE,
                      close=D("5000"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    fund.priced_ticker = "TEVA.TA"
    holding(session, fund, date(2025, 3, 11), "37900")
    report = RefreshReport()
    refresh_prices(session, History({date(2025, 3, 13): D("5010")}), TODAY, report)
    assert report.failed and "wrong ticker?" in report.lines[0]
    # A stored unit that no longer matches the declared one fails too.
    report = RefreshReport()
    refresh_prices(session, History({}, "USD"), TODAY, report)
    assert report.failed


def test_backfill_is_asked_once(session: Session) -> None:
    fund = security(ticker="IS-FF201.TA")
    holding(session, fund, date(2025, 1, 1), None)
    late = History({date(2025, 3, 3): D("37000")})  # Yahoo's history starts much later
    refresh_prices(session, late, TODAY, RefreshReport())
    refresh_prices(session, late, TODAY, RefreshReport())
    main = [c[1] for c in late.calls if c[0] == "IS-FF201.TA"]  # (SYNTH.L fills the gap, too)
    assert main == [date(2024, 12, 22), date(2025, 3, 3)]


def test_a_volatile_crypto_trade_is_no_false_alarm(session: Session) -> None:
    btc = security(tase_number=None, symbol="BTC", name="BTC", currency="USD",
                   price_unit=PriceUnit.CRYPTO, kind=SecurityKind.CRYPTO)  # fmt: skip
    holding(session, btc, date(2025, 3, 6), None)
    account_id = session.scalars(select(Account.id)).first()
    imp_id = session.scalars(select(Import.id)).first()
    session.add(Transaction(account_id=account_id, import_id=imp_id, security_id=btc.id,
                            fingerprint="c", value_date=date(2025, 3, 6),
                            type=TransactionType.CRYPTO_BUY, raw_action="x", quantity=D(1),
                            price=D("90000"), price_unit=PriceUnit.CRYPTO, currency="USD",
                            amount_ccy=D(-90000), raw_json={}))  # fmt: skip
    session.flush()
    report = RefreshReport()
    refresh_prices(session, History({date(2025, 3, 6): D("82000")}, "USD"), TODAY, report)
    assert not report.failed, report.lines  # 9% off a trade is a volatile day, not a bad ticker
    assert stored(session) == {date(2025, 3, 6): D("82000")}


def test_a_zero_report_price_falls_back_to_an_older_one(session: Session) -> None:
    fund = security(ticker="TEVA.TA")
    holding(session, fund, date(2025, 3, 6), "37900")
    holding(session, fund, date(2025, 3, 10), "0")
    report = RefreshReport()
    refresh_prices(session, History({date(2025, 3, 6): D("5000")}), TODAY, report)
    assert report.failed and "wrong ticker?" in report.lines[0]


def test_prices_reach_back_to_the_day_before_an_account_starts(session: Session) -> None:
    """The opening position at an account's start is valued at the previous close, even when
    the security's first transaction or report is later."""
    fund = security(ticker="IS-FF201.TA")
    snap = holding(session, fund, date(2025, 3, 8), None)
    session.add(Import(portfolio_id=session.scalars(select(Portfolio)).one().id,
                       account_id=snap.account_id,
                       report_kind=ReportKind.TRANSACTIONS, file_name="t", file_sha256="1" * 64,
                       raw_path="t", period_from=date(2025, 1, 1), period_to=date(2025, 3, 8),
                       imported_at=datetime(2025, 1, 1, tzinfo=UTC),
                       status=ImportStatus.COMMITTED))  # fmt: skip
    session.flush()
    history = History({date(2024, 12, 31): D("37000")})
    refresh_prices(session, history, TODAY, RefreshReport())
    assert history.calls[0][1] == date(2024, 12, 31) - timedelta(days=10)  # FX_LOOKBACK_DAYS


def test_report_tickers_for_excellence_foreign_funds(session: Session) -> None:
    from tik.marketdata.report_tickers import from_name, report_ticker

    assert from_name("VUSD LN") == "VUSD.L"
    assert from_name("VGWL GY") == "VGWL.DE"
    assert from_name("SYNTH ALL WORLD") is None
    assert from_name("ABC XX") is None  # an exchange code without a Yahoo suffix
    assert report_ticker(session, security()) is None  # a shekel security: the catalog's job
    btc = security(tase_number=None, symbol="BTC", price_unit=PriceUnit.CRYPTO, currency="USD")
    assert report_ticker(session, btc) is None

    long_name = security(tase_number="88000001", name="SYNTH ALL WORLD", currency="USD",
                         price_unit=PriceUnit.MAJOR)  # fmt: skip
    snap = holding(session, long_name, date(2025, 6, 30), None)

    def buy(day: int, fees: list[str]) -> None:
        raw: dict[str, object] = {f"commission{i}.שם נייר": f for i, f in enumerate(fees)}
        session.add(Transaction(account_id=snap.account_id, import_id=snap.import_id,
                                security_id=long_name.id, fingerprint=f"b{day}",
                                value_date=date(2025, 6, day), type=TransactionType.BUY,
                                raw_action="ק/חול", quantity=D(1), currency="USD",
                                amount_ccy=D(-1), raw_json=raw))  # fmt: skip
        session.flush()

    assert report_ticker(session, long_name) is None  # no fee rows yet
    buy(1, ["ע.מטחSYNA LN", "ע.מטחSYNU LN"])  # a day with two trades: can't tell
    assert report_ticker(session, long_name) is None
    buy(2, ["ע.מטחSYNA LN"])
    assert report_ticker(session, long_name) == "SYNA.L"
    buy(3, ["ע.מטחSYNB GY"])  # two different codes: no default
    assert report_ticker(session, long_name) is None


def test_a_fee_folded_into_another_funds_trade_isnt_trusted(session: Session) -> None:
    """Two dollar trades on one day: the day's fee rows go with the first, so a single fee there
    may be the other fund's."""
    from tik.marketdata.report_tickers import report_ticker

    first = security(tase_number="88000004", name="FIRST FUND", currency="USD",
                     price_unit=PriceUnit.MAJOR)  # fmt: skip
    snap = holding(session, first, date(2025, 6, 30), None)
    second = security(tase_number="88000005", name="SECOND FUND", currency="USD",
                      price_unit=PriceUnit.MAJOR)  # fmt: skip
    session.add(second)
    session.flush()
    for sec, fees, fp in (
        (first, {"commission0.שם נייר": "ע.מטחSECD LN"}, "t1"),
        (second, {}, "t2"),
    ):
        session.add(Transaction(account_id=snap.account_id, import_id=snap.import_id,
                                security_id=sec.id, fingerprint=fp, value_date=date(2025, 6, 1),
                                type=TransactionType.BUY, raw_action="ק/חול", quantity=D(1),
                                currency="USD", amount_ccy=D(-1), raw_json=fees))  # fmt: skip
    session.flush()
    assert report_ticker(session, first) is None


def test_refresh_uses_a_report_ticker(session: Session) -> None:
    fund = security(tase_number="88000002", name="VUSD LN", currency="USD",
                    price_unit=PriceUnit.MAJOR)  # fmt: skip
    holding(session, fund, date(2025, 3, 6), None)
    history = History({date(2025, 3, 6): D("80.5")}, currency="USD")
    refresh_prices(session, history, TODAY, RefreshReport())
    assert history.calls[0][0] == "VUSD.L"


class Listings:
    """A fake Yahoo with one history per ticker."""

    def __init__(self, by_ticker: dict[str, Quotes]) -> None:
        self.by_ticker = by_ticker
        self.calls: list[str] = []

    def __call__(self, symbol: str, start: date, end: date) -> Quotes:
        self.calls.append(symbol)
        q = self.by_ticker[symbol]
        return Quotes({d: c for d, c in q.closes.items() if start <= d <= end}, q.currency)


@pytest.fixture(autouse=True)
def abroad(monkeypatch: pytest.MonkeyPatch) -> None:
    """One invented listing abroad, of the fund `security()` makes."""
    invented = {"IS-FF201.TA": OtherListing("SYNTH.L", D(100), "USD", "london")}
    monkeypatch.setattr("tik.marketdata.refresh.other_listings", lambda: invented)


def other_listing_setup(
    session: Session, ratio: D, rates_from: date = date(2023, 12, 1), start: date = date(2024, 1, 1)
) -> tuple[Security, Listings]:
    """IS-FF201.TA's Yahoo history starts in February 2025 here; the account starts in 2024. Abroad,
    SYNTH.L has it all; with USD at 3.5, its close x 3.5 x 100 = `ratio` x the Tel Aviv price."""
    from tik.db.enums import FxSource
    from tik.db.models import FxRate

    fund = security()  # 1158989: IS-FF201.TA from the catalog
    snap = holding(session, fund, date(2025, 3, 31), None)
    portfolio = session.scalars(select(Portfolio)).one()
    session.add(Import(portfolio_id=portfolio.id, account_id=snap.account_id,
                       report_kind=ReportKind.TRANSACTIONS, file_name="t", file_sha256="1" * 64,
                       raw_path="t", period_from=start, period_to=date(2025, 3, 31),
                       imported_at=datetime(2025, 1, 1, tzinfo=UTC),
                       status=ImportStatus.COMMITTED))  # fmt: skip
    days = [date(2023, 12, 1) + timedelta(days=i) for i in range(500)]
    for d in days:
        if d >= rates_from:
            session.add(FxRate(currency="USD", date=d, source=FxSource.BOI, rate_to_ils=D("3.5")))
    session.flush()
    first_main = date(2025, 2, 5)
    main = {d: D(35000) for d in days if d >= first_main}
    abroad = {d: D(100) / ratio for d in days}  # x 3.5 x 100 = 35000 / ratio
    return fund, Listings({"IS-FF201.TA": Quotes(main, "ILA"), "SYNTH.L": Quotes(abroad, "USD")})


def test_early_prices_from_the_same_fund_abroad(session: Session) -> None:
    fund, listings = other_listing_setup(session, D(1))
    report = RefreshReport()
    refresh_prices(session, listings, TODAY, report)
    assert listings.calls == ["IS-FF201.TA", "SYNTH.L"]
    assert any("earlier price(s) from SYNTH.L (the same fund abroad)" in line
               for line in report.lines), report.lines  # fmt: skip
    early = load_table(session, fund, session.scalars(select(Portfolio.id)).one()).quote(
        date(2023, 12, 31)
    )
    assert (early.price, early.source, early.approximate) == (
        D(350), PriceSource.OTHER_LISTING, True
    )  # fmt: skip
    late = load_table(session, fund, session.scalars(select(Portfolio.id)).one()).quote(
        date(2025, 3, 3)
    )
    assert (late.source, late.approximate) == (PriceSource.YFINANCE, False)
    count = len(stored(session))
    refresh_prices(session, listings, TODAY, RefreshReport())  # nothing new the second time
    assert len(stored(session)) == count


def test_an_other_listing_that_doesnt_track_isnt_used(session: Session) -> None:
    fund, listings = other_listing_setup(session, D("1.05"))  # 5% apart: too far
    report = RefreshReport()
    refresh_prices(session, listings, TODAY, report)
    assert any("earlier prices from SYNTH.L failed" in line and "doesn't track" in line
               for line in report.lines), report.lines  # fmt: skip
    assert report.failed
    # Nothing was stored before it: the day is only its first price held back (old#444).
    held = load_table(session, fund, session.scalars(select(Portfolio.id)).one()).quote(
        date(2023, 12, 31)
    )
    assert held.held == "first_price" and held.source is not PriceSource.OTHER_LISTING


def test_an_old_rate_never_makes_a_stored_other_listing_price(session: Session) -> None:
    from tik.db.models import FxRate

    fund, listings = other_listing_setup(session, D(1))
    for row in session.scalars(select(FxRate).where(FxRate.date.between(
            date(2024, 2, 1), date(2025, 1, 31)))):  # fmt: skip
        session.delete(row)  # a hole in the rates: from 11/02/2024 on they would be old ones
    session.flush()
    report = RefreshReport()
    refresh_prices(session, listings, TODAY, report)
    assert not report.failed, report.lines
    days = set(session.scalars(select(Price.date).where(Price.source == PriceSource.OTHER_LISTING)))
    assert date(2024, 2, 10) in days  # a rate 10 days old is as before
    assert not days & {date(2024, 2, 11), date(2024, 6, 1), date(2025, 1, 31)}
    assert date(2025, 2, 4) in days  # rates are back
    table = load_table(session, fund, session.scalars(select(Portfolio.id)).one())
    assert table.quote(date(2024, 6, 1)).interpolated  # estimated between, never stored


def test_other_listings_data() -> None:
    number = {ticker: n for n, ticker in catalog().items()}
    for ticker, other in other_listings().items():
        assert listing_kind(number[ticker]) == "foreign_etf", ticker
        assert (other.factor, other.currency, other.place) == (100, "USD", "london"), ticker
    same = {date(2025, 1, d): D(1) for d in range(1, 25)}
    assert tracks(same, same)
    assert not tracks(dict(list(same.items())[:5]), same)  # too few shared days


def test_early_prices_need_rates_that_reach_back(session: Session) -> None:
    _, listings = other_listing_setup(session, D(1), rates_from=date(2025, 1, 1))
    report = RefreshReport()
    refresh_prices(session, listings, TODAY, report)
    assert report.failed
    assert any("no USD price with a rate goes back far enough" in line
               for line in report.lines), report.lines  # fmt: skip


def test_the_early_prices_failure_gives_no_date_of_another_portfolio(session: Session) -> None:
    """A's account starts before the stored rates; B, who holds the fund too, sees the line."""
    fund, listings = other_listing_setup(session, D(1), rates_from=date(2025, 1, 1))
    b = Book(session)
    b.portfolio.name = "Other"
    own = session.scalars(select(Import).where(Import.account_id == b.account.id)).one()
    own.period_from = date(2025, 3, 3)
    b.add(b.account, fund, date(2025, 3, 3), TransactionType.BUY, "1", "-350")
    assert first_needed_day(session, fund) == date(2023, 12, 31)  # A's
    assert first_needed_day(session, fund, b.portfolio.id) == date(2025, 3, 2)
    report = RefreshReport()
    refresh_prices(session, listings, TODAY, report)
    assert report.failed
    out = seen(session, report, fund, b.portfolio.id)
    [failure] = [r for r in out.results if r.code == "earlier_prices_failed"]
    assert any("earlier prices from SYNTH.L failed" in line for line in out.lines), out.lines
    shown = [*out.lines, failure.text, str(failure.params)]
    assert not any(re.search(r"\b(2023|2024)\b", text) for text in shown), shown


def seen(session: Session, report: RefreshReport, fund: Security, portfolio_id: int) -> JobOut:
    """The refresh as a portfolio sees it on Data."""
    job = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.SUCCEEDED,
              created_at=datetime.now(UTC),
              result_json={"general": report.general, "securities": report.securities,
                           "results": [{"security_id": sid, "level": level, "code": n.code,
                                        "params": n.params, "text": str(n)}
                                       for sid, level, n in report.results],
                           "scoped": [{"portfolio_id": pid, "security_id": sid, "level": level,
                                       "code": n.code, "params": n.params, "text": str(n)}
                                      for pid, sid, level, n in report.scoped]})  # fmt: skip
    session.add(job)
    session.flush()
    return job_out(session, job, {fund.id}, portfolio_id)


def figures(out: JobOut) -> list[tuple[str, object]]:
    return [(r.code, r.params.get("count")) for r in out.results]


def second_holder(session: Session, fund: Security, first: date) -> int:
    """Another portfolio, whose account starts and buys the fund on `first`."""
    b = Book(session)
    b.portfolio.name = "Other"
    own = session.scalars(select(Import).where(Import.account_id == b.account.id)).one()
    own.period_from = first
    b.add(b.account, fund, first, TransactionType.BUY, "1", "-350")
    return b.portfolio.id


LATER = 9999  # a portfolio with no rows of the fund when the refresh ran


@pytest.mark.parametrize(
    ("first", "main", "earlier"),
    [
        # Needs days from 02/03/2025 - 10: the Tel Aviv history has them all.
        (date(2025, 3, 3), 23, None),
        # Needs days from 31/01/2025 - 10, so 15 before Tel Aviv's first close, 05/02/2025.
        (date(2025, 2, 1), 38, 15),
    ],
)
def test_a_first_fetch_counts_only_the_days_each_holder_needs(
    session: Session, first: date, main: int, earlier: int | None
) -> None:
    """A holds the fund from 2024 and B from later: B isn't told of the hundreds of days that
    were fetched for A."""
    fund, listings = other_listing_setup(session, D(1))
    a = session.scalars(select(Portfolio.id)).one()
    b = second_holder(session, fund, first)
    report = RefreshReport()
    refresh_prices(session, listings, TODAY, report)
    assert not report.failed, report.lines
    by_source = {
        source: len(session.scalars(select(Price.date).where(Price.source == source)).all())
        for source in (PriceSource.YFINANCE, PriceSource.OTHER_LISTING)
    }
    everything = [("prices_new", by_source[PriceSource.YFINANCE]),
                  ("earlier_prices_new", by_source[PriceSource.OTHER_LISTING])]  # fmt: skip
    assert by_source[PriceSource.OTHER_LISTING] > 400
    assert figures(seen(session, report, fund, a)) == everything
    out = seen(session, report, fund, b)
    assert figures(out) == [("prices_new", main)] + (
        [] if earlier is None else [("earlier_prices_new", earlier)]
    )
    # Nor does the text, and a portfolio that holds the fund later gets no count at all.
    assert not any(str(by_source[PriceSource.OTHER_LISTING]) in line for line in out.lines)
    later = seen(session, report, fund, LATER)
    assert figures(later) == [("prices_new", None)]
    assert later.lines == ["Fund (1158989): new price(s) from IS-FF201.TA"]
    # The command prints each total once.
    assert [line for line in report.lines if "new price(s)" in line] == [
        f"Fund (1158989): {by_source[PriceSource.YFINANCE]} new price(s) from IS-FF201.TA"
    ]


def test_an_older_import_elsewhere_isnt_told_as_new_prices(session: Session) -> None:
    """B held the fund first. A's import moves the first needed day back, so the whole range is
    fetched again: B is told only of the day that is new to it."""
    fund = security(ticker="IS-FF201.TA")
    holding(session, fund, date(2025, 3, 10), None)
    b = session.scalars(select(Portfolio.id)).one()
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(500)]
    history = Listings({"IS-FF201.TA": Quotes(dict.fromkeys(days, D(35000)), "ILA")})
    day = date(2025, 3, 11)
    refresh_prices(session, history, day, RefreshReport())
    a = second_holder(session, fund, date(2024, 6, 1))
    report = RefreshReport()
    refresh_prices(session, history, day + timedelta(days=1), report)
    [(_, b_count)] = figures(seen(session, report, fund, b))
    [(_, a_count)] = figures(seen(session, report, fund, a))
    assert b_count == 1
    assert isinstance(a_count, int) and a_count > 200
    # Nothing new is the same for everyone.
    report = RefreshReport()
    refresh_prices(session, history, day + timedelta(days=1), report)
    assert report.scoped == []
    assert figures(seen(session, report, fund, LATER)) == [("prices_new", 0)]


@pytest.mark.parametrize("is_demo", [False, True])
def test_a_fetch_after_a_gap_counts_only_the_days_each_holder_needs(
    session: Session, is_demo: bool
) -> None:
    """The last stored close is from 40 days ago, for A alone; B bought two days ago. The demo,
    which never decides anything of a shared security, still has its own count."""
    fund = security(ticker="IS-FF201.TA")
    holding(session, fund, date(2025, 1, 10), None)
    a = session.scalars(select(Portfolio.id)).one()
    days = [date(2024, 12, 1) + timedelta(days=i) for i in range(200)]
    history = Listings({"IS-FF201.TA": Quotes(dict.fromkeys(days, D(35000)), "ILA")})
    refresh_prices(session, history, TODAY - timedelta(days=40), RefreshReport())
    b = second_holder(session, fund, TODAY - timedelta(days=2))
    session.get_one(Portfolio, b).is_demo = is_demo
    report = RefreshReport()
    refresh_prices(session, history, TODAY, report)
    assert figures(seen(session, report, fund, a)) == [("prices_new", 40)]
    # From the day before its account starts, less ten days: 13 days before today, and today.
    assert figures(seen(session, report, fund, b)) == [("prices_new", 14)]
    assert figures(seen(session, report, fund, LATER)) == [("prices_new", None)]


def test_a_gap_of_a_few_days_is_filled_too(session: Session) -> None:
    """The account starts five days before the Tel Aviv listing's first close."""
    fund, listings = other_listing_setup(session, D(1), start=date(2025, 1, 31))
    refresh_prices(session, listings, TODAY, RefreshReport())
    quote = load_table(session, fund, session.scalars(select(Portfolio.id)).one()).quote(
        date(2025, 1, 30)
    )
    assert quote.source is PriceSource.OTHER_LISTING


def test_an_other_listing_without_a_currency_fails(session: Session) -> None:
    _, listings = other_listing_setup(session, D(1))
    listings.by_ticker["SYNTH.L"] = Quotes(listings.by_ticker["SYNTH.L"].closes, None)
    report = RefreshReport()
    refresh_prices(session, listings, TODAY, report)
    assert report.failed
    assert any("SYNTH.L's currency isn't known" in line for line in report.lines), report.lines


def test_fx_currencies_include_other_listings(session: Session) -> None:
    from tik.marketdata.refresh import fx_currencies

    holding(session, security(), date(2025, 3, 31), None)  # held only in shekels
    assert "USD" in fx_currencies(session)


@pytest.mark.parametrize("gaps", [(5, 45, 11), (10, 46, 10), (46, 5, 5), (30, 30, 60), (56, 1, 1)])
def test_never_rough_agrees_with_every_day_looked_at(gaps: tuple[int, ...]) -> None:
    """The shortcut finds exactly the spans without a rough day up to the last close, and after it
    never hides one (a later trade makes the days before it a long gap)."""
    start = date(2025, 1, 1)
    days = [start]
    for gap in gaps:
        days.append(days[-1] + timedelta(days=gap))
    closes = [PricePoint(day, PriceSource.HOLDINGS_REPORT, D(100), PriceUnit.MAJOR, "ILS")
              for day in days]  # fmt: skip
    trade = PricePoint(days[-1] + timedelta(days=80), PriceSource.TRANSACTION, D(120),
                       PriceUnit.MAJOR, "ILS")  # fmt: skip
    alone, traded = PriceTable(closes), PriceTable([*closes, trade])
    whole = [start + timedelta(days=n) for n in range((days[-1] - start).days + 31)]
    for i in range(0, len(whole), 4):
        rough = {"alone": False, "traded": False}
        for last in whole[i:]:
            for name, table in (("alone", alone), ("traded", traded)):
                rough[name] |= table.quote(last).rough
                if table.never_rough(whole[i], last):
                    assert not rough[name], (name, whole[i], last)
                elif last <= days[-1]:
                    assert rough[name], (name, whole[i], last)
        assert alone.never_rough(whole[i], whole[-1]) is not rough["alone"]  # also after the last
    assert not alone.never_rough(start - timedelta(days=1), start)


def test_a_day_after_a_negative_close_is_still_looked_at() -> None:
    """A negative price is never carried, so an early report's prices may stand in after it, far
    apart."""
    start = date(2025, 1, 1)

    def point(n: int, price: int) -> PricePoint:
        return PricePoint(start + timedelta(days=n), PriceSource.HOLDINGS_REPORT, D(price),
                          PriceUnit.MAJOR, "ILS")  # fmt: skip

    table = PriceTable([point(0, -1)], early=[point(5, 100), point(95, 110)])
    day = start + timedelta(days=50)
    assert table.quote(day).rough and table.maybe_rough(day)
    assert not table.never_rough(start, day)


def test_maybe_rough_never_hides_a_rough_day() -> None:
    """With closes alone it is exact; a trade may only make it look at a day in vain."""
    start = date(2025, 1, 1)
    day = {n: start + timedelta(days=n) for n in range(-30, 400)}
    closes = [PricePoint(day[n], PriceSource.HOLDINGS_REPORT, D(100), PriceUnit.MAJOR, "ILS")
              for n in (0, 30, 75, 121, 200)]  # fmt: skip
    trades = [PricePoint(day[n], PriceSource.TRANSACTION, D(120), PriceUnit.MAJOR, "ILS")
              for n in (-20, 160, 290)]  # fmt: skip
    alone, traded = PriceTable(closes), PriceTable([*closes, *trades])
    in_vain = 0
    for at in day.values():
        assert alone.maybe_rough(at) is alone.quote(at).rough, at
        try:
            rough = traded.quote(at).rough
        except PriceError:
            rough = True
        assert traded.maybe_rough(at) or not rough, at
        in_vain += traded.maybe_rough(at) and not rough
    assert in_vain  # the trades that split the gap, and those that stand in for a day
