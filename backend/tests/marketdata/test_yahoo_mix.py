"""A foreign ETF's asset mix from Yahoo: validated, stored dated, once a day per ticker, only for a
fund nothing better classifies, a bad or failed answer stores nothing, and a ticker change, a merge
and the refresh itself handle the rows (old#261). Invented figures and a fake fetch, no network."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.fund_metadata import Basis, FundFacts
from tik.db.enums import FetchStatus, SecurityKind
from tik.db.models import FundMetadata, FundYahooMix, MarketdataFetch, Security
from tik.ingest.merge_securities import merge_security
from tik.marketdata import fund_catalog
from tik.marketdata.edit import set_ticker
from tik.marketdata.fund_catalog import FundEntry
from tik.marketdata.refresh import Quotes, RefreshReport, refresh
from tik.marketdata.yahoo_mix import (
    MALFORMED,
    MISSING,
    Mix,
    _store,
    leveraged_text,
    parse_mix,
    refresh_mix,
    yahoo_asset_classes,
)

from .test_yahoo_ter import TODAY, Fake, etf

GOOD = {"cashPosition": 0.005, "stockPosition": 0.99, "bondPosition": 0.0,
        "preferredPosition": 0.001, "convertiblePosition": 0.0, "otherPosition": 0.004}  # fmt: skip


def run(
    session: Session,
    secs: list[Security],
    fake: Fake,
    today: date = TODAY,
    retry_failed: bool = False,
) -> RefreshReport:
    report = RefreshReport()
    refresh_mix(session, secs, today, report, fake, retry_failed)
    session.flush()
    return report


def rows(session: Session) -> list[FundYahooMix]:
    return list(session.scalars(select(FundYahooMix).order_by(FundYahooMix.security_id,
                                                              FundYahooMix.date)))  # fmt: skip


# --- parse_mix ---


def test_parse_keeps_exact_decimals_and_ignores_preferred_and_convertible() -> None:
    assert parse_mix(GOOD) == Mix(D("99"), D("0"), D("0.5"))
    assert parse_mix({"stockPosition": 0.9953, "otherPosition": 0.0047}) == Mix(
        D("99.53"), None, None)  # fmt: skip
    assert parse_mix({"stockPosition": 1, "bondPosition": D("0")}) == Mix(D(100), D(0), None)


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, MISSING),
        ({}, MISSING),
        ({"stockPosition": 0, "bondPosition": 0.0}, MISSING),  # all zeros: no data
        ({"bondPosition": 1.0}, MISSING),  # no stock figure: nothing to classify by
        ({"stockPosition": None, "cashPosition": None}, MISSING),
        ("junk", MALFORMED),
        ([0.5], MALFORMED),
        ({"stockPosition": "0.99"}, MALFORMED),
        ({"stockPosition": True}, MALFORMED),
        ({"stockPosition": float("nan")}, MALFORMED),
        ({"stockPosition": float("inf")}, MALFORMED),
        ({"stockPosition": 0.9, "otherPosition": -0.1, "bondPosition": 0.2}, MALFORMED),
        ({"stockPosition": 1.5, "otherPosition": -0.5}, MALFORMED),  # leveraged or inverse
        ({"stockPosition": 2.0}, MALFORMED),
        ({"stockPosition": 0.8}, MALFORMED),  # does not add up
        ({"stockPosition": 0.94}, MALFORMED),
        ({"stockPosition": 0.6, "bondPosition": 0.6}, MALFORMED),
    ],
)
def test_parse_refuses(raw: object, expected: str) -> None:
    assert parse_mix(raw) == expected


def test_parse_accepts_the_edges() -> None:
    assert isinstance(parse_mix({"stockPosition": 0.95}), Mix)
    assert isinstance(parse_mix({"stockPosition": 0.5, "bondPosition": 0.55}), Mix)
    assert parse_mix({"stockPosition": 0.5, "bondPosition": 0.56}) == MALFORMED


# --- the refresh ---


def test_stored_dated_and_read_as_an_estimate(session: Session) -> None:
    s = etf(session)
    report = run(session, [s], Fake({"VUSD.L": GOOD}))
    [row] = rows(session)
    assert (row.security_id, row.date, row.stock_pct, row.bond_pct, row.cash_pct) == (
        s.id, TODAY, D("99"), D("0"), D("0.5"))  # fmt: skip
    assert report.results == []
    eq = FundFacts(session).equity(s.id, TODAY)
    assert eq is not None and (eq.pct, eq.basis, eq.estimated, eq.as_of) == (
        D("99"), Basis.YAHOO, True, TODAY)  # fmt: skip


def test_once_a_day_and_the_second_security_reuses_the_answer(session: Session) -> None:
    a = etf(session)
    fake = Fake({"VUSD.L": GOOD})
    run(session, [a], fake)
    b = etf(session)  # the same ticker, imported after the day's refresh
    run(session, [a, b], fake)
    run(session, [a, b], fake)
    assert fake.asked == ["VUSD.L"]
    assert [(r.security_id, r.stock_pct) for r in rows(session)] == [(a.id, D(99)), (b.id, D(99))]
    run(session, [a, b], fake, TODAY + timedelta(days=1))
    assert fake.asked == ["VUSD.L"] * 2 and len(rows(session)) == 4


def test_not_asked_when_something_better_classifies_the_fund(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    by_isin = etf(session, "A.L")
    by_isin.isin = "IE00ISIN0001"
    by_hand = etf(session, "B.L")
    session.add(FundMetadata(security_id=by_hand.id, equity_exposure_pct=D(80), is_manual=True))
    fee_only = etf(session, "C.L")  # a manual fee only: the mix is still wanted
    session.add(FundMetadata(security_id=fee_only.id, ter_pct=D("0.3"), is_manual=True))
    listed = etf(session, "IS-FF1.TA", "7001")
    tase = etf(session, "TASE.TA")
    ils = etf(session, "D.L", currency="ILS")
    sold = etf(session, "E.L", held=False)
    fund = etf(session, "F.L", kind=SecurityKind.MUTUAL_FUND)
    session.flush()
    monkeypatch.setattr(
        fund_catalog, "foreign_etf_by_isin",
        lambda i: FundEntry(number="9", kind="foreign_etf",
                            classification="Foreign Shares-FX Geographical Stocks-Global - "
                            "emerging markets") if i == "IE00ISIN0001" else None,
    )  # fmt: skip
    monkeypatch.setattr(
        fund_catalog, "lookup",
        lambda n: FundEntry(number=n, kind="etf") if n == "7001" else None)  # fmt: skip
    fake = Fake({"C.L": GOOD})
    run(session, [by_isin, by_hand, fee_only, listed, tase, ils, sold, fund], fake)
    assert fake.asked == ["C.L"]
    assert tase.id not in {r.security_id for r in rows(session)}


@pytest.mark.parametrize("raw", [None, {}, {"stockPosition": 0}, "junk", {"stockPosition": 3.0},
                                 {"stockPosition": 0.5}])  # fmt: skip
def test_a_missing_or_malformed_answer_stores_nothing_and_says_so(
    session: Session, raw: object
) -> None:
    s = etf(session)
    fake = Fake({"VUSD.L": raw})
    report = run(session, [s], fake)
    assert rows(session) == []
    [(sid, level, note)] = report.results
    assert (sid, level) == (s.id, "warning")
    assert note.code in ("mix_missing", "mix_malformed")
    assert FundFacts(session).equity(s.id, TODAY) is None  # still unknown
    again = run(session, [s], fake)  # one request a day, whatever the answer
    assert fake.asked == ["VUSD.L"] and again.results == []


def test_a_failed_request_is_a_note_not_a_failure(session: Session) -> None:
    a, b = etf(session, "VUSD.L"), etf(session, "VFEM.L")
    report = run(session, [a, b], Fake({"VUSD.L": OSError("down"), "VFEM.L": GOOD}))
    assert not report.failed
    [(sid, _, note)] = report.results
    assert (sid, note.code, note.params["reason"]) == (a.id, "mix_failed", "unavailable")
    assert [r.security_id for r in rows(session)] == [b.id]
    assert [m.status for m in session.scalars(select(MarketdataFetch)
                                              .where(MarketdataFetch.source == "yahoo_mix")
                                              .order_by(MarketdataFetch.id))] == [
        FetchStatus.ERROR, FetchStatus.OK]  # fmt: skip


def test_a_ticker_change_forgets_the_old_funds_figures(session: Session) -> None:
    s = etf(session, "OLD.L")
    run(session, [s], Fake({"OLD.L": GOOD}))
    assert len(rows(session)) == 1
    set_ticker(session, s, "NEW.L")  # through the edit
    assert rows(session) == []
    run(session, [s], Fake({"NEW.L": {"stockPosition": 0.5, "bondPosition": 0.5}}))
    assert [r.stock_pct for r in rows(session)] == [D(50)]
    s.ticker = "OTHER.L"  # changed another way (a report's ticker, say): the next refresh drops
    session.flush()
    run(session, [s], Fake({"OTHER.L": GOOD}), TODAY + timedelta(days=1))
    assert [(r.date, r.stock_pct) for r in rows(session)] == [(TODAY + timedelta(days=1), D(99))]


def test_a_ticker_change_to_a_tase_one_drops_it_too(session: Session) -> None:
    s = etf(session, "OLD.L")
    run(session, [s], Fake({"OLD.L": GOOD}))
    s.ticker = "IS-FF1.TA"
    session.flush()
    run(session, [s], Fake({}), TODAY + timedelta(days=1))
    assert rows(session) == []


def test_merge_moves_rows_and_marks_and_the_survivors_own_win(session: Session) -> None:
    keep, dupe = etf(session, "VUSD.L"), etf(session, "VUSD.L")
    run(session, [dupe], Fake({"VUSD.L": GOOD}))
    session.add(FundYahooMix(security_id=keep.id, date=TODAY - timedelta(days=3),
                             stock_pct=D(10)))  # fmt: skip
    merge_security(session, dupe, keep)
    session.flush()
    assert sorted((r.security_id, r.date) for r in rows(session)) == [
        (keep.id, TODAY - timedelta(days=3)), (keep.id, TODAY)]  # fmt: skip
    marks = list(session.scalars(select(MarketdataFetch.key).where(
        MarketdataFetch.source == "yahoo_mix_for")))  # fmt: skip
    assert marks == [f"VUSD.L|{keep.id}"]
    # Both have the day: the survivor's own stays.
    a, b = etf(session, "VFEM.L"), etf(session, "VFEM.L")
    run(session, [a, b], Fake({"VFEM.L": GOOD}))
    row = session.get(FundYahooMix, (a.id, TODAY))
    assert row is not None
    row.stock_pct = D(42)
    merge_security(session, b, a)
    session.flush()
    assert [(r.security_id, r.stock_pct) for r in rows(session) if r.security_id == a.id] == [
        (a.id, D(42))]  # fmt: skip
    assert not [m for m in session.scalars(select(MarketdataFetch.key).where(
        MarketdataFetch.source == "yahoo_mix_for")) if m.endswith(f"|{b.id}")]  # fmt: skip


def test_through_refresh_and_a_failed_mix_is_only_a_warning(session: Session) -> None:
    s = etf(session)
    fake = Fake({"VUSD.L": GOOD})
    fee = Fake({"VUSD.L": 0.07})

    def history(symbol: str, start: date, end: date) -> Quotes:
        return Quotes({}, "USD")

    def get(url: str) -> str:
        return "" if "cbs" not in url else '{"month": [], "paging": {"last_page": 1}}'

    refresh(session, TODAY, get, history, fee, fake)
    assert fake.asked == ["VUSD.L"] and [r.security_id for r in rows(session)] == [s.id]
    boom = Fake({"VUSD.L": OSError("down")})
    later = refresh(session, TODAY + timedelta(days=1), get, history, fee, boom)
    assert [lvl for _, lvl, n in later.results if n.code == "mix_failed"] == ["warning"]
    assert not [n for _, lvl, n in later.results if lvl == "failure" and "mix" in n.code]


@pytest.mark.live
def test_live_public_ticker() -> None:  # pragma: no cover - network
    got = parse_mix(yahoo_asset_classes("SPY5.L"))
    assert isinstance(got, Mix) and got.stock > D(95)


# --- review fixes (old#261) ---


def test_a_tiny_position_or_float_residue_never_breaks_the_money_column(session: Session) -> None:
    got = parse_mix({"stockPosition": 0.9999999, "bondPosition": 1.23456789e-7,
                     "cashPosition": 5.55e-17})  # fmt: skip
    assert isinstance(got, Mix)
    assert got.stock == D("99.99999") and got.bond == D("0.000012") and got.cash == D("0")
    for value in (got.stock, got.bond, got.cash):
        assert value is not None and -value.as_tuple().exponent <= 6  # type: ignore[operator]
    s = etf(session)
    run(session, [s], Fake({"VUSD.L": {"stockPosition": 1, "bondPosition": 1.23456789e-7,
                                       "cashPosition": 5.55e-17}}))  # fmt: skip
    assert len(rows(session)) == 1


@pytest.mark.parametrize(
    "text",
    ["ProShares UltraPro QQQ", "Direxion Daily S&P 500 Bull 3X", "Daily Leveraged 2x Nasdaq",
     "Inverse Equity", "Short S&P 500", "Lyxor DAX x2 Short", "ProShares UltraShort QQQ",
     "WisdomTree Nasdaq 100 -1x Daily", "Ultra Technology", "Bear 3X",
     "Xtrackers ShortDAX Daily Swap", "SHORTMDAX", "LevDAX Daily", "LEVDAX", "Lev FTSE MIB",
     "LevEuroStoxx 50", "Levered Equity", "3xLong Nvidia", "3XSHORT Tesla", "x2Short Oil",
     "Daily S&P 500 Bull 1.5X", "Target 1.75x Long", "Nasdaq -0.5x", "DAX 1,5x", "DAX x1.5",
     "ProShares Short High Yield", "Short High-Yield", "Short Gilt", "UltraShort Gilt",
     "Short 7-10 Year Treasury", "Short Investment Grade Corporate", "2x Short Corp Bond",
     "Eurozone Government Bond Short Daily Swap", "Trading--Inverse Debt"])  # fmt: skip
def test_leveraged_and_inverse_names_are_recognised(text: str) -> None:
    assert leveraged_text(text)


@pytest.mark.parametrize(
    "text",
    ["Short Term Bond", "Short-Duration Government", "Ultrashort Bond", "Ultra-Short Income",
     "iShares Short Maturity Bond", "Vanguard Short-Term Treasury", "Large Blend", None,
     "iShares Core MSCI World", "Xtrackers S&P 500 Equal Weight", "Euro Stoxx 50",
     "Short Corp Bond", "Short Corporate Bonds", "Ultra Short Corp Bond",
     "Ultra-Short Dated Credit",
     "Muni National Short", "Muni Single State Short", "VanEck Short Muni",
     "VanEck Short High Yield Muni", "Short Duration High Yield", "Short Term Gilt",
     "Short Government", "Shorter Maturity Bond", "ShortTerm Bond",
     "iShares Treasury Bond 1.5 Years",
     "Next Level Equity", "Levi Growth", "Xtrackers DAX", "Bullet 2028", "Long Gilt",
     "Ultrashort Fixed Income", "Short Federal Bond", "Short Provincial Bond"])  # fmt: skip
def test_ordinary_and_short_bond_funds_are_not_refused(text: str | None) -> None:
    assert not leveraged_text(text)


def test_a_leveraged_category_or_name_stores_nothing(session: Session) -> None:
    ok = {"stockPosition": 1.0, "categoryName": "Large Blend"}
    assert isinstance(parse_mix(ok), Mix)
    assert (
        parse_mix({"stockPosition": 1.0, "categoryName": "Trading--Leveraged Equity"}) == MALFORMED
    )
    assert isinstance(parse_mix({"stockPosition": 1.0, "categoryName": "Ultrashort Bond"}), Mix)
    a, b = etf(session, "3LUS.L"), etf(session, "3LUS.L")
    a.name = "Some 3x Leveraged US"
    session.flush()
    fake = Fake({"3LUS.L": {"stockPosition": 1.0}})
    report = run(session, [a, b], fake)
    assert [r.security_id for r in rows(session)] == [b.id]  # b is an ordinary fund of the ticker
    assert [(sid, n.code) for sid, _, n in report.results] == [(a.id, "mix_malformed")]


@pytest.mark.parametrize("held", [True, False])
def test_a_mix_stored_before_the_name_was_recognised_is_dropped(
    session: Session, held: bool
) -> None:
    a, b = etf(session, held=held), etf(session)
    for s in (a, b):
        _store(session, s, "VUSD.L", Mix(D(99), D(0), D(1)), TODAY)
    assert len(rows(session)) == 2
    a.name = "ShortDAX Daily"
    session.flush()
    run(session, [a, b], Fake({"VUSD.L": GOOD}), TODAY + timedelta(days=1))
    assert {r.security_id for r in rows(session)} == {b.id}
    assert FundFacts(session).equity(a.id, TODAY) is None


def test_a_slightly_negative_cash_is_stored_as_zero(session: Session) -> None:
    got = parse_mix({"cashPosition": -0.03, "stockPosition": 1.0, "bondPosition": 0.03})
    assert got == Mix(D(100), D(3), D(0))  # the raw figures sum to 1.0
    assert isinstance(parse_mix({"cashPosition": -0.05, "stockPosition": 1.0}), Mix)
    assert (
        parse_mix({"cashPosition": -0.06, "stockPosition": 1.0, "bondPosition": 0.05}) == MALFORMED
    )
    assert (
        parse_mix({"cashPosition": 0.1, "stockPosition": 1.02, "bondPosition": -0.02}) == MALFORMED
    )
    assert (
        parse_mix({"cashPosition": 0.1, "stockPosition": -0.02, "bondPosition": 0.9}) == MALFORMED
    )
    assert parse_mix({"cashPosition": -0.04, "stockPosition": 1.05, "bondPosition": 0}) == Mix(
        D(105), D(0), D(0))  # fmt: skip
    assert parse_mix({"cashPosition": -0.04, "stockPosition": 0.9}) == MALFORMED  # sum 0.86


def test_stocks_above_a_hundred_keep_the_class_view_adding_up(session: Session) -> None:
    from tik.analytics.classification import LEVERAGE, Classifier
    from tik.db.enums import AccountKind, AssetClass

    s = etf(session)
    run(session, [s], Fake({"VUSD.L": {"cashPosition": -0.04, "stockPosition": 1.04,
                                       "bondPosition": 0.0}}))  # fmt: skip
    eq = FundFacts(session).equity(s.id, TODAY)
    assert eq is not None and eq.pct == D(104)
    got = Classifier(session).of(s.id, D(1000), AccountKind.BANK_SECURITIES, TODAY)
    assert got is not None
    assert got.parts[AssetClass.STOCKS] == D(1040) and got.parts[LEVERAGE] == D(-40)
    assert sum(got.parts.values(), D(0)) == D(1000)


def test_deleting_a_security_deletes_its_rows(session: Session) -> None:
    from sqlalchemy import delete

    s = etf(session, held=False)
    session.add(FundYahooMix(security_id=s.id, date=TODAY, stock_pct=D(99)))
    session.flush()
    assert len(rows(session)) == 1
    session.execute(delete(Security).where(Security.id == s.id))  # what the previous release does
    assert rows(session) == []


def _log_today(session: Session, status: FetchStatus) -> None:
    from tik.marketdata.refresh import _log

    _log(session, "yahoo_mix", "VUSD.L", (TODAY, TODAY), 0, status)
    session.flush()


def test_a_refresh_the_user_started_asks_again_after_a_failure_and_stores_the_figure(
    session: Session,
) -> None:
    s = etf(session)
    _log_today(session, FetchStatus.ERROR)
    fake = Fake({"VUSD.L": GOOD})
    run(session, [s], fake)  # the scheduled one
    assert fake.asked == [] and rows(session) == []
    run(session, [s], fake, retry_failed=True)
    assert fake.asked == ["VUSD.L"] and len(rows(session)) == 1
    run(session, [s], fake, retry_failed=True)  # answered now: not again
    assert fake.asked == ["VUSD.L"]


def test_a_retry_that_fails_again_logs_another_failure_and_the_warning(session: Session) -> None:
    s = etf(session)
    _log_today(session, FetchStatus.ERROR)
    fake = Fake({"VUSD.L": OSError("down")})
    report = run(session, [s], fake, retry_failed=True)
    assert fake.asked == ["VUSD.L"] and rows(session) == []
    statuses = list(session.scalars(
        select(MarketdataFetch.status).where(MarketdataFetch.source == "yahoo_mix")
        .order_by(MarketdataFetch.id)))  # fmt: skip
    assert statuses == [FetchStatus.ERROR, FetchStatus.ERROR]
    assert any("asset mix failed" in line for line in report.lines)


def test_a_refresh_the_user_started_does_not_ask_again_after_no_data_or_a_stored_answer(
    session: Session,
) -> None:
    s = etf(session)
    _log_today(session, FetchStatus.EMPTY)
    fake = Fake({"VUSD.L": GOOD})
    run(session, [s], fake, retry_failed=True)
    assert fake.asked == [] and rows(session) == []
    t = etf(session, "SPY5.L")
    fake = Fake({"SPY5.L": GOOD})
    run(session, [t], fake)
    run(session, [t], fake, retry_failed=True)
    assert fake.asked == ["SPY5.L"]
