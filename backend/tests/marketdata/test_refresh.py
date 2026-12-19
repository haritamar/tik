"""The refresh job, with fake sources: incremental, never overwriting, logging every attempt."""

from __future__ import annotations

import urllib.error
from datetime import UTC, date, datetime
from decimal import Decimal as D
from email.message import Message
from pathlib import Path

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import Settings, get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    FetchStatus,
    FxSource,
    ImportStatus,
    Institution,
    PriceUnit,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    Cpi,
    FxRate,
    HoldingsSnapshot,
    Import,
    MarketdataFetch,
    Portfolio,
    Security,
    Transaction,
)
from tik.db.session import open_database
from tik.marketdata import cpi
from tik.marketdata.refresh import Quotes, refresh
from tik.marketdata.yahoo_http import HttpStatusError

from .test_fx import boi

RECORDED = (Path(__file__).parent / "cbs_cpi_120010.json").read_text()
EMPTY = (Path(__file__).parent / "cbs_cpi_empty.json").read_text()
TODAY = date(2025, 1, 10)


def add_usd_transaction(session: Session, day: date = date(2025, 1, 6)) -> None:
    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    account = Account(portfolio_id=portfolio.id, institution=Institution.KRAKEN, display_name="K",
                      account_kind=AccountKind.CRYPTO, cash_model=CashModel.INSIDE,
                      base_currency="USD")  # fmt: skip
    session.add(account)
    session.flush()
    imp = Import(portfolio_id=portfolio.id, account_id=account.id, file_name="x",
                 file_sha256="0" * 64,
                 raw_path="x", imported_at=datetime(2025, 1, 1, tzinfo=UTC),
                 status=ImportStatus.COMMITTED)  # fmt: skip
    session.add(imp)
    session.flush()
    session.add(Transaction(account_id=account.id, import_id=imp.id, fingerprint="f",
                            value_date=day, type=TransactionType.CASH_DEPOSIT, raw_action="x",
                            currency="USD", amount_ccy=D(100), raw_json={}))  # fmt: skip
    session.flush()


class Sources:
    def __init__(self, boi_text: str | Exception = "", history: dict[date, D] | Exception = {}):  # noqa: B006
        self.boi_text, self.history_result = boi_text, history
        self.urls: list[str] = []
        self.symbols: list[tuple[str, date, date]] = []

    def get(self, url: str) -> str:
        self.urls.append(url)
        if "cbs.gov.il" in url:  # the whole recorded series, or nothing published yet
            return RECORDED if "startPeriod=01-1985" in url else EMPTY
        if isinstance(self.boi_text, Exception):
            raise self.boi_text
        return self.boi_text

    def history(self, symbol: str, start: date, end: date) -> Quotes:
        self.symbols.append((symbol, start, end))
        if isinstance(self.history_result, Exception):
            raise self.history_result
        return Quotes(self.history_result, "ILS")


def fetches(session: Session) -> list[tuple[str, str, FetchStatus, int]]:
    rows = session.scalars(select(MarketdataFetch).order_by(MarketdataFetch.id))
    return [(f.source, f.key, f.status, f.rows_received) for f in rows]


@pytest.mark.postgres
def test_cpi_first_fetch_then_incremental(session: Session) -> None:
    src = Sources()
    report = refresh(session, date(2026, 10, 1), src.get, src.history)
    assert session.query(Cpi).count() == 501
    assert report.lines == ["CPI: 501 new month(s), up to 2026-09"] and not report.failed
    [(sid, level, note)] = report.results
    assert (sid, level, note.code) == (None, "info", "cpi_new")
    assert note.params == {"count": 501, "up_to": "2026-09"}
    assert "startPeriod=01-1985&endPeriod=10-2026" in src.urls[0]
    cpi = session.get(Cpi, "2023-01")
    assert cpi is not None and (cpi.value, cpi.base_period) == (D("102.3"), "2022")
    # Next time only months after the last stored one are asked for; none are new.
    again = refresh(session, date(2026, 10, 20), src.get, src.history)
    assert "startPeriod=10-2026&endPeriod=10-2026" in src.urls[1]
    assert again.lines == ["CPI: 0 new month(s)"]
    assert again.results[0][2].params == {"count": 0}  # no month: nothing "up to"
    assert fetches(session) == [("cbs", "120010", FetchStatus.OK, 501),
                                ("cbs", "120010", FetchStatus.EMPTY, 0)]  # fmt: skip
    # Nothing to ask for within the latest stored month's own month.
    session.add(Cpi(period="2026-10", value=D(1), base_period="2024"))
    assert refresh(session, date(2026, 10, 25), src.get, src.history).lines == []


@pytest.mark.postgres
def test_cpi_fills_in_the_months_before_the_first_stored_one(session: Session) -> None:
    """A database that already holds the index from 2000-01, the series' earlier start."""
    for p in cpi.parse_page(RECORDED)[0]:
        if "2000-01" <= p.period < "2026-09":
            # One month differs from what CBS sends now: what is stored stays.
            value = D("99.9") if p.period == "2000-01" else p.value
            session.add(Cpi(period=p.period, value=value, base_period=p.base))
    session.flush()
    src = Sources()
    report = refresh(session, date(2026, 10, 1), src.get, src.history)
    assert "startPeriod=01-1985&endPeriod=10-2026" in src.urls[0]
    assert report.lines == ["CPI: 181 new month(s), up to 2026-09"] and not report.failed
    assert session.query(Cpi).count() == 501
    early, kept = session.get(Cpi, "1985-01"), session.get(Cpi, "2000-01")
    assert early is not None and (early.value, early.base_period) == (D("113.2"), "1980")
    assert kept is not None and kept.value == D("99.9")
    # From here on only newer months are asked for.
    refresh(session, date(2026, 10, 20), src.get, src.history)
    assert "startPeriod=10-2026&endPeriod=10-2026" in src.urls[1]
    # Only earlier months are new: no month the index is now "up to".
    session.execute(delete(Cpi).where(Cpi.period < "2000-01"))
    again = refresh(session, date(2026, 10, 1), src.get, src.history)
    assert again.lines == ["CPI: 180 new month(s)"]


def test_cpi_failure_stores_nothing(session: Session) -> None:
    def broken(url: str) -> str:
        return '{"month": [{"code": 120010, "date": [{"year": 2023}]}], "paging": {"last_page": 1}}'

    report = refresh(session, TODAY, broken, Sources().history)
    assert report.failed and "CPI: failed (CpiError" in report.lines[0]
    assert [(s, lv, n.code, n.params) for s, lv, n in report.results] == [
        (None, "failure", "cpi_failed", {"reason": "changed"})
    ]
    assert session.query(Cpi).count() == 0
    assert fetches(session)[0][2] is FetchStatus.ERROR


@pytest.mark.postgres
def test_fx_from_the_bank_of_israel(session: Session) -> None:
    add_usd_transaction(session)
    src = Sources(boi(("2025-01-02", "3.65"), ("2025-01-03", "3.656")))
    report = refresh(session, TODAY, src.get, src.history)
    assert "USD: 2 new Bank of Israel rate(s)" in report.lines
    fx = [n for _, _, n in report.results if n.code == "fx_new"]
    assert [n.params for n in fx] == [{"currency": "USD", "count": 2, "approximate": 0}]
    assert "RER_USD_ILS?startperiod=2024-12-27&endperiod=2025-01-10" in src.urls[1]
    rates = session.scalars(select(FxRate).order_by(FxRate.date)).all()
    assert [(r.date, r.source, r.rate_to_ils) for r in rates] == [
        (date(2025, 1, 2), FxSource.BOI, D("3.65")),
        (date(2025, 1, 3), FxSource.BOI, D("3.656")),
    ]
    # The next refresh starts after the last stored rate; a stray older row isn't re-added.
    src.boi_text = boi(("2025-01-03", "9"), ("2025-01-06", "3.636"))
    refresh(session, TODAY, src.get, src.history)
    assert "startperiod=2025-01-04" in src.urls[-1]
    assert session.query(FxRate).count() == 3
    assert session.get(FxRate, ("USD", date(2025, 1, 3), FxSource.BOI)).rate_to_ils == D("3.656")  # type: ignore[union-attr]
    assert src.symbols == []


def test_fx_falls_back_to_yfinance(session: Session) -> None:
    add_usd_transaction(session)
    src = Sources(OSError("down"), {date(2025, 1, 2): D("3.70"), date(2025, 1, 3): D("3.71")})
    report = refresh(session, TODAY, src.get, src.history)
    assert not report.failed
    assert src.symbols == [("ILS=X", date(2024, 12, 27), TODAY)]
    assert "USD: 2 new yfinance rate(s) (approximate)" in report.lines
    assert [(lv, n.code, n.params) for _, lv, n in report.results if n.code != "cpi_new"] == [
        (
            "warning",
            "fx_boi_failed",
            {"currency": "USD", "provider": "boi", "reason": "unavailable"},
        ),
        ("info", "fx_new", {"currency": "USD", "count": 2, "approximate": 1}),
    ]
    assert [f[:3] for f in fetches(session)[1:]] == [
        ("boi", "USD", FetchStatus.ERROR), ("yfinance", "ILS=X", FetchStatus.OK)
    ]  # fmt: skip
    # Both down: logged, reported, nothing stored or removed.
    src.history_result = ValueError("garbage")
    report = refresh(session, TODAY, src.get, src.history)
    assert report.failed and "yfinance failed too (ValueError: garbage)" in report.lines[-1]
    assert (
        report.results[-1][1:] == ("failure", report.results[-1][2])
        and report.results[-1][2].code == "fx_failed"
    )
    assert session.query(FxRate).count() == 2
    src.history_result = {date(2025, 1, 6): D("-1")}
    assert refresh(session, TODAY, src.get, src.history).failed


def test_nothing_to_fetch_without_foreign_data(session: Session) -> None:
    src = Sources(boi())
    refresh(session, TODAY, src.get, src.history)
    assert len(src.urls) == 1  # only CPI
    add_usd_transaction(session, day=date(2025, 1, 20))
    session.add(FxRate(currency="USD", date=TODAY, source=FxSource.BOI, rate_to_ils=D("3.6")))
    report = refresh(session, TODAY, src.get, src.history)
    assert not any(line.startswith("USD") for line in report.lines)


def test_cli(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    src = Sources()
    monkeypatch.setattr("tik.marketdata.refresh.http_get", src.get)
    monkeypatch.setattr("tik.marketdata.refresh.yfinance_history", src.history)
    assert main(["refresh-market-data"]) == 0
    assert "new month(s)" in capsys.readouterr().out
    assert get_settings() == settings


def not_found(url: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, 404, "Not Found", Message(), None)


def test_fx_no_rates_yet_is_empty_not_a_failure(session: Session) -> None:
    add_usd_transaction(session)
    session.add(FxRate(currency="USD", date=date(2025, 1, 3), source=FxSource.BOI,
                       rate_to_ils=D("3.6")))  # fmt: skip
    src = Sources(not_found("boi"))  # nothing published after Jan 3 yet
    report = refresh(session, TODAY, src.get, src.history)
    assert not report.failed and src.symbols == []
    assert "USD: 0 new Bank of Israel rate(s)" in report.lines
    assert fetches(session)[-1][:3] == ("boi", "USD", FetchStatus.EMPTY)
    # With nothing stored, a 404 means a series the Bank of Israel doesn't publish: fall back.
    session.add(Transaction(account_id=session.scalars(select(Transaction.account_id)).first(),
                            import_id=1, fingerprint="h", value_date=date(2025, 1, 6),
                            type=TransactionType.CASH_DEPOSIT, raw_action="x", currency="TRY",
                            amount_ccy=D(1), raw_json={}))  # fmt: skip
    session.flush()
    report = refresh(session, TODAY, src.get, src.history)
    assert any(line.startswith("TRY: Bank of Israel failed (HTTPError") for line in report.lines)
    assert [s[0] for s in src.symbols] == ["TRYILS=X"]
    # Any other HTTP error falls back too.
    src.boi_text = urllib.error.HTTPError("boi", 500, "Server Error", Message(), None)
    lines = refresh(session, TODAY, src.get, src.history).lines
    assert any("USD: Bank of Israel failed (HTTPError" in line for line in lines)


def test_fx_backfills_an_older_import(session: Session) -> None:
    add_usd_transaction(session)
    src = Sources(boi(("2025-01-02", "3.65")))
    refresh(session, TODAY, src.get, src.history)
    account_id = session.scalars(select(Transaction.account_id)).first()
    older = Transaction(account_id=account_id, import_id=1, fingerprint="g",
                        value_date=date(2024, 6, 3), type=TransactionType.CASH_DEPOSIT,
                        raw_action="x", currency="USD", amount_ccy=D(1), raw_json={})  # fmt: skip
    session.add(older)
    session.flush()
    src.boi_text = boi(("2024-06-03", "3.7"), ("2025-01-02", "9"))  # 01-02 is already stored
    src.urls.clear()
    refresh(session, TODAY, src.get, src.history)
    boi_urls = [u for u in src.urls if "boi" in u]
    assert "startperiod=2024-05-24&endperiod=2025-01-01" in boi_urls[0]
    assert "startperiod=2025-01-03&endperiod=2025-01-10" in boi_urls[1]
    rates = {r.date: r.rate_to_ils for r in session.scalars(select(FxRate))}
    assert rates == {date(2024, 6, 3): D("3.7"), date(2025, 1, 2): D("3.65")}


def add_first_rate(session: Session, day: date = date(2025, 1, 3)) -> None:
    session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=D("3.6")))
    session.add(FxRate(currency="USD", date=TODAY, source=FxSource.BOI, rate_to_ils=D("3.6")))
    session.flush()


@pytest.mark.parametrize("yahoo", [HttpStatusError(400), {}])
def test_fx_days_before_the_first_published_rate_are_not_a_failure(
    session: Session, yahoo: Exception | dict[date, D]
) -> None:
    add_usd_transaction(session, day=date(2024, 6, 3))
    add_first_rate(session)
    src = Sources(not_found("boi"), yahoo)
    report = refresh(session, TODAY, src.get, src.history)
    assert not report.failed
    assert not [n.code for _, _, n in report.results if n.code.startswith("fx_")]
    # The log still holds both answers, so the next refresh doesn't ask again.
    span = (date(2024, 5, 24), date(2025, 1, 2))
    rows = session.scalars(
        select(MarketdataFetch)
        .where(MarketdataFetch.source.in_(["boi", "yfinance"]))
        .order_by(MarketdataFetch.id)
    ).all()
    assert [(f.source, f.key, f.range_from, f.range_to) for f in rows] == [
        ("boi", "USD", *span),
        ("yfinance", "ILS=X", *span),
    ]
    assert rows[0].status is FetchStatus.ERROR and "HTTP Error 404" in (rows[0].error or "")
    if isinstance(yahoo, Exception):
        assert rows[1].status is FetchStatus.ERROR and "HTTP Error 400" in (rows[1].error or "")
    else:
        assert rows[1].status is FetchStatus.EMPTY
    assert src.symbols == [("ILS=X", *span)]
    assert not refresh(session, TODAY, src.get, src.history).failed
    assert len(src.symbols) == 1


@pytest.mark.parametrize(
    ("boi_answer", "yahoo"),
    [
        (404, HttpStatusError(500)),
        (404, HttpStatusError(429)),
        (404, OSError("down")),
        (500, HttpStatusError(400)),
        (400, HttpStatusError(400)),
    ],
)
def test_fx_other_failures_before_the_first_rate_still_fail(
    session: Session, boi_answer: int, yahoo: Exception
) -> None:
    add_usd_transaction(session, day=date(2024, 6, 3))
    add_first_rate(session)
    src = Sources(urllib.error.HTTPError("boi", boi_answer, "x", Message(), None), yahoo)
    report = refresh(session, TODAY, src.get, src.history)
    assert report.failed
    codes = [(lv, n.code) for _, lv, n in report.results if n.code.startswith("fx_")]
    assert codes == [("warning", "fx_boi_failed"), ("failure", "fx_failed")]


def test_fx_a_bank_of_israel_outage_before_the_first_rate_still_warns(session: Session) -> None:
    add_usd_transaction(session, day=date(2024, 6, 3))
    add_first_rate(session)
    src = Sources(urllib.error.HTTPError("boi", 500, "x", Message(), None), {})
    report = refresh(session, TODAY, src.get, src.history)
    codes = [(lv, n.code) for _, lv, n in report.results if n.code.startswith("fx_")]
    assert codes == [("warning", "fx_boi_failed"), ("info", "fx_new")]


def test_fx_yahoo_rates_before_the_first_published_one_are_kept_and_told(session: Session) -> None:
    add_usd_transaction(session, day=date(2024, 6, 3))
    add_first_rate(session)
    day = date(2024, 12, 30)
    src = Sources(not_found("boi"), {day: D("3.6")})
    report = refresh(session, TODAY, src.get, src.history)
    assert not report.failed
    codes = [(lv, n.code) for _, lv, n in report.results if n.code.startswith("fx_")]
    assert codes == [("warning", "fx_boi_failed"), ("info", "fx_new")]
    assert session.get(FxRate, ("USD", day, FxSource.YFINANCE)) is not None


def test_fx_a_currency_with_no_rates_at_all_still_fails(session: Session) -> None:
    add_usd_transaction(session)  # nothing stored: the 404 can mean an unpublished series
    src = Sources(not_found("boi"), HttpStatusError(400))
    assert refresh(session, TODAY, src.get, src.history).failed


@pytest.mark.postgres
def test_a_concurrent_refresh_keeps_its_values(session: Session) -> None:
    from tik.marketdata.refresh import RefreshReport, _commit

    session.add(FxRate(currency="USD", date=TODAY, source=FxSource.BOI, rate_to_ils=D(1)))
    session.commit()
    session.add(FxRate(currency="USD", date=TODAY, source=FxSource.BOI, rate_to_ils=D(2)))
    report = RefreshReport()
    _commit(session, report)
    assert "already stored by another refresh" in report.lines[0] and not report.failed
    assert session.scalars(select(FxRate.rate_to_ils)).all() == [D(1)]
    # An attempt rolled back with it is still logged, as failed.
    session.add(FxRate(currency="USD", date=TODAY, source=FxSource.BOI, rate_to_ils=D(3)))
    session.add(MarketdataFetch(source="boi", key="USD", rows_received=1, status=FetchStatus.OK,
                                fetched_at=datetime.now(UTC)))  # fmt: skip
    _commit(session, report)
    assert fetches(session) == [("boi", "USD", FetchStatus.ERROR, 0)]


@pytest.mark.postgres
def test_a_rate_collision_before_the_fallback_is_handled(
    settings: Settings, session: Session
) -> None:
    """The older days come from the Bank of Israel while another refresh stores one of them; then
    the newer days fall back to Yahoo, with the first ones still pending."""
    add_usd_transaction(session, date(2024, 6, 3))
    session.add(FxRate(currency="USD", date=date(2025, 1, 2), source=FxSource.BOI,
                       rate_to_ils=D("3.65")))  # fmt: skip
    session.commit()
    src = Sources(history={date(2025, 1, 6): D("3.6")})

    def get(url: str) -> str:
        if "boi" not in url:
            return src.get(url)
        if "endperiod=2025-01-01" not in url:
            raise OSError("down")
        other = open_database(settings)
        with other.sessions() as s:
            s.add(FxRate(currency="USD", date=date(2024, 6, 3), source=FxSource.BOI,
                         rate_to_ils=D("3.71")))  # fmt: skip
            s.commit()
        other.close()
        return boi(("2024-06-03", "3.7"))

    report = refresh(session, TODAY, get, src.history)
    assert any("already stored by another refresh" in x for x in report.lines)
    assert not report.failed
    rates = {r.date: r.rate_to_ils for r in session.scalars(select(FxRate))}
    assert rates == {date(2024, 6, 3): D("3.71"), date(2025, 1, 2): D("3.65")}
    attempts = [f for f in fetches(session) if f[0] != "cbs"]
    assert attempts and all(f[2] is FetchStatus.ERROR for f in attempts)


def test_cli_on_a_locked_database(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tik.db import migrate as migrate_module
    from tik.db.session import Database

    real_open = open_database

    def read_only(s: Settings) -> Database:
        handle = real_open(s)
        handle.read_only = True
        return handle

    monkeypatch.setattr("tik.db.session.open_database", read_only)
    assert main(["refresh-market-data"]) == 1

    def locked(_settings: Settings) -> None:
        raise migrate_module.ReadOnlyError("locked")

    monkeypatch.setattr("tik.cli.migrate", locked)
    assert main(["refresh-market-data"]) == 1
    assert capsys.readouterr().out.count("locked by another machine") == 2


def test_fx_reaches_back_to_statements_from_before_the_transactions(session: Session) -> None:
    """Their dollar securities need a rate from the first statement on; no prices are fetched."""
    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    account = Account(portfolio_id=portfolio.id, institution=Institution.OTSAR, display_name="O",
                      account_kind=AccountKind.BANK_SECURITIES, cash_model=CashModel.OUTSIDE,
                      base_currency="ILS")  # fmt: skip
    old = Security(tase_number="1", name="Old", currency="USD", price_unit=PriceUnit.MAJOR,
                   kind=SecurityKind.ETF, ticker="OLD")  # fmt: skip
    session.add_all([account, old])
    session.flush()
    imp = Import(portfolio_id=portfolio.id, account_id=account.id, file_name="x",
                 file_sha256="0" * 64, raw_path="x", imported_at=datetime(2025, 1, 1, tzinfo=UTC),
                 status=ImportStatus.COMMITTED, report_kind=ReportKind.TRANSACTIONS,
                 period_from=date(2024, 1, 1), period_to=date(2025, 1, 5))  # fmt: skip
    session.add(imp)
    session.flush()
    for day, units in ((date(2020, 5, 31), 3), (date(2025, 1, 5), 0)):
        session.add(HoldingsSnapshot(account_id=account.id, import_id=imp.id, as_of=day,
                                     security_id=old.id, quantity=D(units),
                                     price=D(1)))  # fmt: skip
    session.flush()
    src = Sources(boi(("2020-05-29", "3.5")))
    refresh(session, TODAY, src.get, src.history)
    assert "startperiod=2020-05-21" in next(u for u in src.urls if "boi" in u)
