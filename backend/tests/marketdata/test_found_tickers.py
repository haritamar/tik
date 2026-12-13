"""A found ticker for a foreign security bought through Otsar (old#547): by ISIN or Otsar's symbol,
accepted only when its closes match the holdings report prices, at most once a week, and below any
ticker set, catalogued or named in a report."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import (
    FeeSource,
    FetchStatus,
    Institution,
    PriceSource,
    PriceUnit,
    SecurityKind,
    SplitSource,
    TransactionType,
)
from tik.db.models import (
    FundFee,
    HoldingsSnapshot,
    Import,
    MarketdataFetch,
    Price,
    Security,
    SecuritySplit,
)
from tik.marketdata import edit, prices
from tik.marketdata.edit import set_ticker, ticker_origin
from tik.marketdata.found_tickers import REFUSED, SOURCE, find_tickers
from tik.marketdata.refresh import Quotes, RefreshReport, price_ticker, refresh, refresh_prices
from tik.marketdata.yahoo_ter import fee_ticker
from tik.reconcile.fund_questions import ticker_questions

from ..analytics.helpers import Book

TODAY = date(2025, 6, 10)
DAYS = [date(2025, 5, 30), date(2025, 6, 2), date(2025, 6, 6)]
REPORT = D("100")
ISIN = "IE00B3XXRP09"


class Fakes:
    """A search and a history: `listed` maps a query to symbols; `quotes` a symbol to its closes."""

    def __init__(self, listed: dict[str, list[str]], quotes: dict[str, Quotes]) -> None:
        self.listed, self.quotes = listed, quotes
        self.searched: list[str] = []
        self.asked: list[str] = []

    def search(self, query: str) -> list[str]:
        self.searched.append(query)
        return self.listed.get(query, [])

    def history(self, symbol: str, start: date, end: date) -> Quotes:
        self.asked.append(symbol)
        if isinstance(self.quotes.get(symbol), Exception):
            raise self.quotes[symbol]  # type: ignore[misc]
        return self.quotes.get(symbol, Quotes({}, "USD"))


def closes(price: str = "100", currency: str = "USD", **kw: object) -> Quotes:
    return Quotes({d: D(price) for d in DAYS}, currency, **kw)  # type: ignore[arg-type]


def foreign(
    session: Session,
    *,
    isin: str | None = ISIN,
    symbol: str | None = None,
    currency: str | None = "USD",
    report_price: D | None = REPORT,
    unit: PriceUnit = PriceUnit.MAJOR,
    kind: SecurityKind = SecurityKind.ETF,
    institution: Institution = Institution.OTSAR,
    name: str = "Foreign fund",
    number: str = "12345678",
) -> Security:
    book = Book(session)
    book.account.institution = institution
    s = Security(name=name, isin=isin, symbol=symbol, currency=currency, price_unit=unit,
                 kind=kind, tase_number=number)  # fmt: skip
    session.add(s)
    session.flush()
    book.add(book.account, s, date(2025, 1, 10), TransactionType.BUY, "10", "-1000")
    imp = session.scalars(select(Import)).first()
    assert imp is not None
    if report_price is not None:
        for day in DAYS:
            session.add(HoldingsSnapshot(account_id=book.account.id, import_id=imp.id, as_of=day,
                                         security_id=s.id, quantity=D(10), price=report_price,
                                         price_unit=unit))  # fmt: skip
    session.flush()
    return s


def run(session: Session, s: Security, fakes: Fakes, today: date = TODAY) -> RefreshReport:
    report = RefreshReport()
    find_tickers(session, [s], today, report, fakes.history, fakes.search)
    return report


def log(session: Session) -> list[FetchStatus]:
    return list(session.scalars(select(MarketdataFetch.status).where(
        MarketdataFetch.source == SOURCE).order_by(MarketdataFetch.id)))  # fmt: skip


def test_the_isin_route_stores_the_one_listing_in_its_currency(session: Session) -> None:
    s = foreign(session)
    fakes = Fakes({ISIN: ["VUSD.TA", "VUSD.L", "VUSD.SG"]}, {"VUSD.L": closes()})
    report = run(session, s, fakes)
    assert s.found_ticker == "VUSD.L" and fakes.asked == ["VUSD.L"]  # .TA and .SG never asked
    assert ticker_origin(session, s) == ("VUSD.L", "found")
    assert price_ticker(session, s) == "VUSD.L"
    assert fee_ticker(session, s) == "VUSD.L"
    [(sid, level, note)] = report.results
    assert (sid, level, note.code, note.params) == (s.id, "info", "ticker_found",
                                                    {"ticker": "VUSD.L"})  # fmt: skip
    assert log(session) == [FetchStatus.OK]


def test_the_refresh_prices_it_with_the_found_ticker(session: Session) -> None:
    s = foreign(session)
    fakes = Fakes({ISIN: ["VUSD.L"]}, {"VUSD.L": closes()})
    refresh(session, TODAY, lambda url: '{"month": [], "paging": {"last_page": 1}}',
            fakes.history, ter=lambda symbol: None, mix=lambda symbol: None,
            search=fakes.search)  # fmt: skip
    assert s.found_ticker == "VUSD.L"
    assert fakes.asked.count("VUSD.L") >= 2  # once to check, then to price it


def test_two_listings_in_the_currency_are_ambiguous(session: Session) -> None:
    s = foreign(session)
    fakes = Fakes({ISIN: ["A.L", "B.DE", "C.MI"]},
                  {"A.L": closes(), "B.DE": closes(), "C.MI": closes(currency="EUR")})  # fmt: skip
    run(session, s, fakes)
    assert s.found_ticker is None and log(session) == [FetchStatus.EMPTY]


def test_a_listing_in_another_currency_is_ignored(session: Session) -> None:
    s = foreign(session)
    fakes = Fakes({ISIN: ["A.L", "B.DE"]}, {"A.L": closes(), "B.DE": closes(currency="EUR")})
    run(session, s, fakes)
    assert s.found_ticker == "A.L"


def test_pence_listings_are_read_as_hundredths_and_at_most_five_are_tried(
    session: Session,
) -> None:
    s = foreign(session, currency="GBP", report_price=D("1"))
    fakes = Fakes({ISIN: [f"X{i}.L" for i in range(12)]}, {"X0.L": closes("100", "GBp")})
    run(session, s, fakes)
    assert s.found_ticker == "X0.L" and len(fakes.asked) == 5


@pytest.mark.parametrize("price", ["103", "97"])
def test_a_price_more_than_two_percent_off_is_not_stored(session: Session, price: str) -> None:
    s = foreign(session)
    run(session, s, Fakes({ISIN: ["VUSD.L"]}, {"VUSD.L": closes(price)}))
    assert s.found_ticker is None and ticker_origin(session, s) == (None, None)


def test_a_close_within_two_percent_is_stored(session: Session) -> None:
    s = foreign(session)
    run(session, s, Fakes({ISIN: ["VUSD.L"]}, {"VUSD.L": closes("101.5")}))
    assert s.found_ticker == "VUSD.L"


def test_a_split_after_the_report_day_is_undone(session: Session) -> None:
    s = foreign(session)
    # Yahoo adjusts old closes for a 4-for-1 split on 3 June: as traded they were 4x.
    quotes = Quotes({d: D("25") if d < date(2025, 6, 3) else D("100") for d in DAYS}, "USD",
                    splits={date(2025, 6, 3): D(4)})  # fmt: skip
    run(session, s, Fakes({ISIN: ["VUSD.L"]}, {"VUSD.L": quotes}))
    assert s.found_ticker == "VUSD.L"


def test_a_close_from_a_few_days_before_stands_in_and_no_close_in_reach_verifies_nothing(
    session: Session,
) -> None:
    s = foreign(session)
    near = Quotes({date(2025, 5, 28): D(100), date(2025, 5, 30): D(100)}, "USD")
    far = Quotes({date(2025, 4, 1): D(100)}, "USD")
    run(session, s, Fakes({ISIN: ["A.L"]}, {"A.L": far}))
    assert s.found_ticker is None
    session.query(MarketdataFetch).delete()
    run(session, s, Fakes({ISIN: ["A.L"]}, {"A.L": near}))
    assert s.found_ticker == "A.L"  # 2 and 6 June reach 30 May's close


def test_no_report_price_means_nothing_to_check_against(session: Session) -> None:
    s = foreign(session, report_price=None)
    fakes = Fakes({ISIN: ["VUSD.L"]}, {"VUSD.L": closes()})
    run(session, s, fakes)
    assert s.found_ticker is None and fakes.asked == [] and fakes.searched == []
    assert log(session) == []  # not an attempt: tried again as soon as a report price comes


def test_otsar_symbol_route(session: Session) -> None:
    s = foreign(session, isin=None, symbol="VOO")
    fakes = Fakes({}, {"VOO": closes()})
    run(session, s, fakes)
    assert s.found_ticker == "VOO" and fakes.searched == []


def test_the_symbol_route_follows_an_isin_that_finds_nothing(session: Session) -> None:
    s = foreign(session, symbol="VOO")
    fakes = Fakes({ISIN: ["VOO.MX"]}, {"VOO": closes()})  # the ISIN's only listing has no prices
    run(session, s, fakes)
    assert s.found_ticker == "VOO"


def test_the_symbol_of_another_broker_or_not_ticker_shaped_is_not_tried(
    session: Session,
) -> None:
    other = foreign(session, isin=None, symbol="VOO", institution=Institution.EXCELLENCE)
    fakes = Fakes({}, {"VOO": closes()})
    run(session, other, fakes)
    assert other.found_ticker is None and fakes.asked == []


@pytest.mark.parametrize("symbol", ["voo", "VOO.L", "TOOLONG", "VOO US", "ע.מטח"])
def test_a_symbol_that_is_not_ticker_shaped_is_not_tried(session: Session, symbol: str) -> None:
    s = foreign(session, isin=None, symbol=symbol)
    fakes = Fakes({}, {symbol: closes()})
    run(session, s, fakes)
    assert s.found_ticker is None and fakes.asked == []


def test_the_name_is_never_read(session: Session) -> None:
    s = foreign(session, isin=None, symbol=None, name="VOO")
    fakes = Fakes({}, {"VOO": closes()})
    run(session, s, fakes)
    assert s.found_ticker is None and fakes.asked == []


def test_precedence_own_then_catalog_then_report_then_found(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = foreign(session, name="VUSD LN")
    s.found_ticker = "FOUND"
    assert ticker_origin(session, s) == ("VUSD.L", "reports")  # a report's ticker beats found
    s.name = "Foreign fund"
    assert ticker_origin(session, s) == ("FOUND", "found")
    monkeypatch.setattr(prices, "catalog", lambda: {"12345678": "CAT"})
    monkeypatch.setattr(edit, "catalog", lambda: {"12345678": "CAT"})
    s.currency = "ILS"  # catalog tickers are for shekel securities
    assert ticker_origin(session, s) == ("CAT", "catalog")
    s.currency = "USD"
    set_ticker(session, s, "MINE")
    assert ticker_origin(session, s) == ("MINE", "set")
    set_ticker(session, s, None)  # clearing it falls back to the found one
    assert ticker_origin(session, s) == ("FOUND", "found")


def test_searched_at_most_once_a_week(session: Session) -> None:
    s = foreign(session)
    fakes = Fakes({}, {})
    run(session, s, fakes)
    run(session, s, fakes, TODAY + timedelta(days=6))
    assert fakes.searched == [ISIN]
    run(session, s, fakes, TODAY + timedelta(days=7))
    assert fakes.searched == [ISIN, ISIN]
    assert log(session) == [FetchStatus.EMPTY, FetchStatus.EMPTY]


def test_a_new_isin_is_searched_within_the_week(session: Session) -> None:
    s = foreign(session, isin=None, symbol="VOO")
    fakes = Fakes({ISIN: ["VUSD.L"]}, {"VUSD.L": closes()})
    run(session, s, fakes)
    assert s.found_ticker is None and fakes.searched == []
    s.isin = ISIN  # a later import adds it
    run(session, s, fakes, TODAY + timedelta(days=1))
    assert fakes.searched == [ISIN] and s.found_ticker == "VUSD.L"


def test_the_log_key_fits_its_column_whatever_the_symbol(session: Session) -> None:
    s = foreign(session, symbol="X" * 64)
    run(session, s, Fakes({}, {}))
    keys = list(
        session.scalars(select(MarketdataFetch.key).where(MarketdataFetch.source == SOURCE))
    )
    assert len(keys) == 1 and len(keys[0]) <= 64 and keys[0].startswith(f"{s.id}|")


def test_a_failing_search_is_logged_and_the_refresh_goes_on(session: Session) -> None:
    s = foreign(session)

    def broken(query: str) -> list[str]:
        raise OSError("down")

    fakes = Fakes({}, {})
    report = RefreshReport()
    find_tickers(session, [s], TODAY, report, fakes.history, broken)
    assert log(session) == [FetchStatus.ERROR] and report.results == [] and not report.failed
    error = session.scalars(select(MarketdataFetch.error)).one()
    assert error is not None and "OSError" in error
    find_tickers(session, [s], TODAY, report, fakes.history, broken)  # not again this week
    assert log(session) == [FetchStatus.ERROR]


def test_a_failing_history_is_logged_too(session: Session) -> None:
    s = foreign(session)
    run(session, s, Fakes({ISIN: ["A.L"]}, {"A.L": OSError("down")}))  # type: ignore[dict-item]
    assert log(session) == [FetchStatus.ERROR] and s.found_ticker is None


def test_shekel_securities_crypto_and_unknown_currency_are_never_searched(
    session: Session,
) -> None:
    fakes = Fakes({ISIN: ["A.L"]}, {"A.L": closes()})
    ils = foreign(session, currency="ILS", number="1")
    run(session, ils, fakes)
    unknown = foreign(session, isin="IE00B5BMR088", currency=None, number="2")
    run(session, unknown, fakes)
    crypto = foreign(session, isin="IE00B5BMR089", unit=PriceUnit.CRYPTO, number="3")
    run(session, crypto, fakes)
    assert fakes.searched == [] and log(session) == []


def test_a_security_with_a_ticker_is_not_searched(session: Session) -> None:
    s = foreign(session)
    s.ticker = "SET"
    fakes = Fakes({ISIN: ["A.L"]}, {"A.L": closes()})
    run(session, s, fakes)
    assert fakes.searched == []


def test_the_real_search_is_the_default(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from tik.marketdata import refresh as module

    seen: list[str] = []
    monkeypatch.setattr(module, "yahoo_search", lambda q: seen.append(q) or [])
    s = foreign(session)
    refresh(session, TODAY, lambda url: '{"month": [], "paging": {"last_page": 1}}',
            Fakes({}, {}).history)  # fmt: skip
    assert seen == [ISIN] and s.found_ticker is None


def refused_refresh(session: Session, s: Security, close: str = "200") -> RefreshReport:
    """Store what a found ticker brought (a Yahoo price, split and fee), then refresh its prices
    with closes the reports refuse."""
    s.found_ticker = "VUSD.L"
    session.add_all([
        Price(security_id=s.id, date=date(2025, 5, 1), source=PriceSource.YFINANCE,
              close=D("90"), currency="USD", unit=PriceUnit.MAJOR),
        SecuritySplit(security_id=s.id, date=date(2025, 3, 3), ratio=D("2"),
                      source=SplitSource.YFINANCE),
        FundFee(security_id=s.id, date_from=date(2025, 1, 1), date_to=TODAY,
                source=FeeSource.YAHOO, mgmt_fee_pct=D("0.07")),
    ])  # fmt: skip
    session.flush()
    report = RefreshReport()
    refresh_prices(session, Fakes({}, {"VUSD.L": closes(close)}).history, TODAY, report)
    session.flush()
    return report


def test_a_found_ticker_the_reports_refuse_is_dropped_and_the_question_returns(
    session: Session,
) -> None:
    s = foreign(session)
    portfolio_id = session.scalars(select(Import.portfolio_id)).one()
    report = refused_refresh(session, s)
    assert s.found_ticker is None and ticker_origin(session, s) == (None, None)
    assert session.scalars(select(Price).where(Price.source == PriceSource.YFINANCE)).all() == []
    assert session.scalars(select(SecuritySplit)).all() == []
    assert session.scalars(select(FundFee)).all() == []
    assert not report.failed  # nobody chose it: not a failed refresh
    dropped = [(sid, level, n.code, n.params) for sid, level, n in report.results]
    assert dropped == [(s.id, "warning", "found_ticker_dropped", {"ticker": "VUSD.L"})]
    assert report.scoped == []  # no portfolio's own figures: the note is the same for all
    [question] = ticker_questions(session, portfolio_id, TODAY)
    assert question.security_id == s.id
    assert session.scalars(select(MarketdataFetch.key).where(
        MarketdataFetch.source == REFUSED)).all() == [f"{s.id}|VUSD.L"]  # fmt: skip


def test_a_refused_symbol_is_never_found_again_but_another_listing_is(session: Session) -> None:
    s = foreign(session, symbol="VUSD")
    refused_refresh(session, s)
    later = TODAY + timedelta(days=7)
    fakes = Fakes({ISIN: ["VUSD.L"]}, {"VUSD.L": closes(), "VUSD": closes()})
    run(session, s, fakes, later)
    assert fakes.asked == ["VUSD"] and s.found_ticker == "VUSD"  # the symbol route instead


def test_a_found_ticker_the_reports_accept_stays(session: Session) -> None:
    s = foreign(session)
    report = refused_refresh(session, s, close="100")
    assert s.found_ticker == "VUSD.L" and not report.failed
    assert "found_ticker_dropped" not in [n.code for _, _, n in report.results]


def test_a_ticker_that_outranks_the_found_one_still_fails_when_refused(session: Session) -> None:
    s = foreign(session, name="VUSD LN")  # its reports name VUSD.L too: not the found one
    report = refused_refresh(session, s)
    assert s.found_ticker == "VUSD.L" and report.failed
    assert "found_ticker_dropped" not in [n.code for _, _, n in report.results]


def test_a_long_refused_symbol_is_kept_by_its_hash(session: Session) -> None:
    from tik.marketdata.found_tickers import _refused, _refused_key

    s = foreign(session)
    long = "X" * 70
    key = _refused_key(s, long)
    assert len(key) <= 64 and key != _refused_key(s, "Y" * 70)
    from tik.marketdata.refresh import _log

    _log(session, REFUSED, key, (TODAY, TODAY), 0, FetchStatus.ERROR)
    session.flush()
    assert _refused(session, s, [long, "VUSD.L"]) == {long}
    assert _refused(session, s, []) == set()
