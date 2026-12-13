"""A foreign ETF's expense ratio from Yahoo: stored dated, ranked below a manual entry, once a day,
never for a fund TASE lists, and a bad answer stores nothing."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.fund_metadata import Basis, FundFacts
from tik.db.enums import FeeSource, FetchStatus, PriceUnit, SecurityKind, TransactionType
from tik.db.models import FundFee, FundMetadata, MarketdataFetch, Security
from tik.marketdata import fee_listings, fund_catalog
from tik.marketdata.fund_catalog import FundEntry
from tik.marketdata.refresh import Quotes, RefreshReport, refresh
from tik.marketdata.yahoo_ter import parse_ter, refresh_ter, yahoo_expense_ratio

from ..api.test_fund_details import book_of


def holding(session: Session, sec: Security, day: date, _price: None) -> None:
    book = book_of(session)
    if sec.id is None:
        session.add(sec)
        session.flush()
    book.add(book.account, sec, day, TransactionType.BUY, "10", "-1000")


TODAY = date(2025, 6, 10)


class Fake:
    def __init__(self, values: dict[str, object]) -> None:
        self.values, self.asked = values, list[str]()

    def __call__(self, symbol: str) -> object:
        self.asked.append(symbol)
        value = self.values[symbol]
        if isinstance(value, Exception):
            raise value
        return value


def etf(session: Session, ticker: str | None = "VUSD.L", number: str | None = None,
        kind: SecurityKind = SecurityKind.ETF, held: bool = True,
        currency: str = "USD") -> Security:  # fmt: skip
    s = Security(name=f"Fund {ticker}", symbol=ticker, ticker=ticker, tase_number=number,
                 currency=currency, price_unit=PriceUnit.MAJOR, kind=kind)  # fmt: skip
    session.add(s)
    session.flush()
    if held:
        holding(session, s, date(2025, 3, 6), None)
    return s


def run(
    session: Session,
    secs: list[Security],
    fake: Fake,
    today: date = TODAY,
    retry_failed: bool = False,
) -> RefreshReport:
    report = RefreshReport()
    refresh_ter(session, secs, today, report, fake, retry_failed)
    session.flush()
    return report


def rows(session: Session) -> list[FundFee]:
    return list(session.scalars(select(FundFee).order_by(FundFee.date_from)))


def test_stored_dated_and_estimated(session: Session) -> None:
    s = etf(session)
    report = run(session, [s], Fake({"VUSD.L": 0.07}))
    [row] = rows(session)
    assert (row.source, row.mgmt_fee_pct, row.date_from, row.date_to) == (
        FeeSource.YAHOO, D("0.07"), TODAY, TODAY)  # fmt: skip
    assert report.results == []
    figure = FundFacts(session).fee(s.id, TODAY)
    assert figure is not None
    assert (figure.pct, figure.basis, figure.estimated, figure.as_of) == (
        D("0.07"), Basis.YAHOO, True, TODAY)  # fmt: skip


def test_manual_ranks_above_yahoo_and_blank_manual_does_not(session: Session) -> None:
    s = etf(session)
    run(session, [s], Fake({"VUSD.L": "0.20"}))
    session.add(FundMetadata(security_id=s.id, equity_exposure_pct=D(100), is_manual=True))
    session.flush()
    figure = FundFacts(session).fee(s.id, TODAY)
    assert figure is not None and figure.basis is Basis.YAHOO  # a manual row without a fee
    row = session.get(FundMetadata, s.id)
    assert row is not None
    row.ter_pct = D("0.5")
    session.flush()
    figure = FundFacts(session).fee(s.id, TODAY)
    assert figure is not None and (figure.pct, figure.basis) == (D("0.5"), Basis.MANUAL)


def test_once_a_day_and_same_figure_extends_the_run(session: Session) -> None:
    s = etf(session)
    fake = Fake({"VUSD.L": 0.07})
    run(session, [s], fake)
    run(session, [s], fake)
    assert fake.asked == ["VUSD.L"]
    run(session, [s], fake, TODAY + timedelta(days=1))
    [row] = rows(session)
    assert (row.date_from, row.date_to) == (TODAY, TODAY + timedelta(days=1))
    fake.values["VUSD.L"] = 0.09  # the fund changed its fee: a new run
    run(session, [s], fake, TODAY + timedelta(days=2))
    assert [(r.date_from, r.mgmt_fee_pct) for r in rows(session)][-1] == (
        TODAY + timedelta(days=2), D("0.09"))  # fmt: skip
    facts = FundFacts(session)
    old, new = facts.fee(s.id, TODAY), facts.fee(s.id, TODAY + timedelta(days=3))
    assert old is not None and new is not None and (old.pct, new.pct) == (D("0.07"), D("0.09"))
    early = facts.fee(s.id, TODAY - timedelta(days=30))  # before any row: the earliest
    assert early is not None and early.pct == D("0.07")


def test_not_for_tase_listed_funds_or_other_kinds(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        fund_catalog, "lookup", lambda n: FundEntry(number=n, kind="etf") if n == "123" else None
    )
    listed = etf(session, "IS-FF201.TA", "123")
    ta = etf(session, "TASE-X.TA", "999")  # not in the catalog, but a TASE ticker
    fund = etf(session, "FUNDER", None, SecurityKind.MUTUAL_FUND)
    crypto = etf(session, "BTC-USD")
    none = etf(session, None)
    fake = Fake({})
    run(session, [listed, ta, fund, crypto, none], fake)
    assert fake.asked == [] and rows(session) == []


def test_not_for_funds_bought_in_tel_aviv_or_not_held_today_or_with_a_manual_fee(
    session: Session,
) -> None:
    ils = etf(session, "VUSD.L", currency="ILS")  # a manual foreign ticker, bought in ILS
    sold = etf(session, "VFEM.L", held=False)  # traded once, not held
    hand = etf(session, "VWRD.L")
    session.add(FundMetadata(security_id=hand.id, ter_pct=D("0.3"), is_manual=True))
    kept = etf(session, "XDWD.L")
    fake = Fake({"XDWD.L": 0.2})
    run(session, [ils, sold, hand, kept], fake)
    assert fake.asked == ["XDWD.L"] and [r.security_id for r in rows(session)] == [kept.id]


@pytest.mark.parametrize("answer", [None, "junk", OSError("down")])
def test_one_request_a_day_whatever_the_answer(session: Session, answer: object) -> None:
    s = etf(session)
    fake = Fake({"VUSD.L": answer})
    first = run(session, [s], fake)
    second = run(session, [s], fake)
    assert fake.asked == ["VUSD.L"] and len(first.results) == 1 and second.results == []
    assert [(f.source, f.key) for f in session.scalars(select(MarketdataFetch))] == [
        ("yahoo_ter", "VUSD.L")]  # fmt: skip
    run(session, [s], fake, TODAY + timedelta(days=1))  # the next day it asks again
    assert fake.asked == ["VUSD.L"] * 2


def test_through_refresh_and_the_report_ticker_path(session: Session) -> None:
    s = Security(name="VUSD LN", currency="USD", price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)
    holding(session, s, date(2025, 3, 6), None)
    fake = Fake({"VUSD.L": 0.07})

    def history(symbol: str, start: date, end: date) -> Quotes:
        return Quotes({}, "USD")

    def get(url: str) -> str:
        return "" if "cbs" not in url else '{"month": [], "paging": {"last_page": 1}}'

    refresh(session, TODAY, get, history, fake, mix=lambda symbol: None)
    assert fake.asked == ["VUSD.L"]
    [row] = rows(session)
    assert (row.security_id, row.mgmt_fee_pct) == (s.id, D("0.07"))


@pytest.mark.parametrize("raw", [None, "n/a", "nan", float("nan"), -0.1, 11, True, [0.1]])
def test_missing_or_malformed_stores_nothing_and_says_so(session: Session, raw: object) -> None:
    s = etf(session)
    report = run(session, [s], Fake({"VUSD.L": raw}))
    assert rows(session) == []
    [(sid, level, note)] = report.results
    assert (sid, level) == (s.id, "warning")
    assert note.code == ("ter_missing" if raw is None else "ter_malformed")
    assert FundFacts(session).fee(s.id, TODAY) is None  # so Data keeps asking


def test_a_failed_fetch_is_a_note_not_a_failure(session: Session) -> None:
    a, b = etf(session, "VUSD.L"), etf(session, "VFEM.L")
    report = run(session, [a, b], Fake({"VUSD.L": OSError("down"), "VFEM.L": 0.18}))
    assert not report.failed
    assert [(n.code) for _, _, n in report.results] == ["ter_failed"]
    (_, _, failed) = report.results[0]
    assert (failed.params["provider"], failed.params["reason"]) == ("yahoo", "unavailable")
    assert [r.security_id for r in rows(session)] == [b.id]


def test_parse_ter() -> None:
    assert parse_ter(0.07) == D("0.07")
    assert parse_ter(" 0.2 ") == D("0.2")
    assert parse_ter(0) == D(0)
    assert parse_ter(D("0.18")) == D("0.18")


@pytest.mark.live
def test_live_public_ticker() -> None:  # pragma: no cover - network
    assert parse_ter(yahoo_expense_ratio("IUSA.L")) == D("0.07")


# --- two securities with one ticker (old#388) ---


def twins(session: Session, ticker: str = "VUSD.L") -> tuple[Security, Security]:
    return etf(session, ticker), etf(session, ticker)


def test_two_securities_with_one_ticker_both_get_the_fee_from_one_request(
    session: Session,
) -> None:
    a, b = twins(session)
    fake = Fake({"VUSD.L": 0.07})
    run(session, [a, b], fake)
    run(session, [a, b], fake)  # and the same day again: still one request
    assert fake.asked == ["VUSD.L"]
    assert {(r.security_id, r.mgmt_fee_pct) for r in rows(session)} == {
        (a.id, D("0.07")), (b.id, D("0.07"))}  # fmt: skip
    for s in (a, b):
        figure = FundFacts(session).fee(s.id, TODAY)
        assert figure is not None and (figure.pct, figure.basis) == (D("0.07"), Basis.YAHOO)


def test_a_security_without_a_fee_gets_the_stored_answer_of_a_ticker_asked_today(
    session: Session,
) -> None:
    a = etf(session)
    fake = Fake({"VUSD.L": 0.07})
    run(session, [a], fake)
    b = etf(session)  # imported after the day's refresh
    run(session, [a, b], fake)
    assert fake.asked == ["VUSD.L"]
    assert {r.security_id for r in rows(session)} == {a.id, b.id}
    assert all(r.date_to == TODAY for r in rows(session))
    assert len(rows(session)) == 2  # the first one's row isn't doubled


def test_a_security_not_held_is_not_asked_for_and_does_not_hide_the_others(
    session: Session,
) -> None:
    sold = etf(session, held=False)
    fake = Fake({"VUSD.L": 0.07})
    run(session, [sold], fake)  # not held: not asked
    assert fake.asked == [] and rows(session) == []
    a, b = twins(session)
    run(session, [a], fake)
    run(session, [sold, a, b], fake)  # b takes a's answer
    assert fake.asked == ["VUSD.L"] and {r.security_id for r in rows(session)} == {a.id, b.id}


def test_one_of_two_with_a_manual_fee_keeps_it_and_the_other_gets_yahoo(
    session: Session,
) -> None:
    a, b = twins(session)
    session.add(FundMetadata(security_id=a.id, ter_pct=D("0.3"), is_manual=True))
    fake = Fake({"VUSD.L": 0.07})
    run(session, [a, b], fake)
    assert [r.security_id for r in rows(session)] == [b.id]
    fa, fb = FundFacts(session).fee(a.id, TODAY), FundFacts(session).fee(b.id, TODAY)
    assert fa is not None and fb is not None
    assert (fa.pct, fa.basis, fb.pct, fb.basis) == (D("0.3"), Basis.MANUAL, D("0.07"), Basis.YAHOO)
    # The manual one is alone and answered: nothing is asked.
    only = etf(session, "VWRD.L")
    session.add(FundMetadata(security_id=only.id, ter_pct=D("0.3"), is_manual=True))
    run(session, [only], fake)
    assert fake.asked == ["VUSD.L"]


@pytest.mark.parametrize("answer", [None, "junk", OSError("down")])
def test_a_bad_answer_is_a_note_for_each_and_no_second_request_that_day(
    session: Session, answer: object
) -> None:
    a, b = twins(session)
    fake = Fake({"VUSD.L": answer})
    report = run(session, [a, b], fake)
    assert sorted(sid for sid, _, _ in report.results) == sorted([a.id, b.id])
    assert len({n.code for _, _, n in report.results}) == 1
    late = etf(session)  # imported afterwards: nothing to reuse, nothing asked
    again = run(session, [a, b, late], fake)
    assert fake.asked == ["VUSD.L"] and again.results == [] and rows(session) == []


# --- foreign ETFs listed in Tel Aviv, through the listing abroad (old#388) ---

ISIN = "IE00B6YX5C33"


def tase_foreign(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    ticker: str | None = "SPY5.DE",
    issuer: fee_listings.IssuerFee | None = None,
    isin: str = ISIN,
) -> Security:
    monkeypatch.setattr(
        fund_catalog, "lookup",
        lambda n: FundEntry(number=n, kind="foreign_etf", isin=ISIN) if n == "7001" else None,
    )  # fmt: skip
    monkeypatch.setattr(
        fee_listings, "listings",
        lambda: {"7001": fee_listings.FeeListing("7001", isin, ticker, "test", issuer)},
    )  # fmt: skip
    return etf(session, "IS-FF1.TA", "7001", currency="ILS")


def test_a_tel_aviv_foreign_etf_gets_the_fee_of_its_listing_abroad(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = tase_foreign(monkeypatch, session)
    fake = Fake({"SPY5.DE": 0.07})
    run(session, [s], fake)
    assert fake.asked == ["SPY5.DE"]
    figure = FundFacts(session).fee(s.id, TODAY)
    assert figure is not None
    assert (figure.pct, figure.basis, figure.estimated, figure.as_of) == (
        D("0.07"), Basis.YAHOO, True, TODAY)  # fmt: skip
    assert (s.ticker, s.currency) == ("IS-FF1.TA", "ILS")  # prices and currency are untouched
    session.add(FundMetadata(security_id=s.id, ter_pct=D("0.5"), is_manual=True))
    session.flush()
    manual = FundFacts(session).fee(s.id, TODAY)
    assert manual is not None and manual.basis is Basis.MANUAL


def test_a_tel_aviv_foreign_etf_and_the_same_fund_bought_abroad_share_one_request(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = tase_foreign(monkeypatch, session)
    abroad = etf(session, "SPY5.DE")
    fake = Fake({"SPY5.DE": 0.07})
    run(session, [s, abroad], fake)
    assert fake.asked == ["SPY5.DE"] and len(rows(session)) == 2


def test_the_issuers_figure_wins_is_not_an_estimate_and_asks_nothing(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    issuer = fee_listings.IssuerFee(D("0.12"), "factsheet", date(2026, 12, 1))
    s = tase_foreign(monkeypatch, session, issuer=issuer)
    fake = Fake({"SPY5.DE": 0.2})
    run(session, [s], fake)
    assert fake.asked == []
    figure = FundFacts(session).fee(s.id, TODAY)
    assert figure is not None
    assert (figure.pct, figure.basis, figure.estimated, figure.as_of) == (
        D("0.12"), Basis.ISSUER, False, date(2026, 12, 1))  # fmt: skip
    session.add(FundFee(security_id=s.id, date_from=TODAY, date_to=TODAY,
                        source=FeeSource.YAHOO, mgmt_fee_pct=D("0.2")))  # fmt: skip
    session.flush()
    again = FundFacts(session).fee(s.id, TODAY)
    assert again is not None and again.basis is Basis.ISSUER


@pytest.mark.parametrize("case", ["withheld", "changed_isin", "unlisted"])
def test_a_withheld_entry_a_missing_entry_or_a_changed_isin_gives_no_fee(
    session: Session, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    fake = Fake({"SPY5.DE": 0.07})
    s = tase_foreign(
        monkeypatch, session, ticker=None if case == "withheld" else "SPY5.DE",
        isin="IE0000000000" if case == "changed_isin" else ISIN)  # fmt: skip
    if case == "unlisted":
        monkeypatch.setattr(fee_listings, "listings", lambda: {})
    run(session, [s], fake)
    assert fake.asked == [] and rows(session) == []
    assert FundFacts(session).fee(s.id, TODAY) is None
    # not even a stored Yahoo row is read for it
    session.add(FundFee(security_id=s.id, date_from=TODAY, date_to=TODAY,
                        source=FeeSource.YAHOO, mgmt_fee_pct=D("0.2")))  # fmt: skip
    session.flush()
    assert FundFacts(session).fee(s.id, TODAY) is None


def test_the_fund_leaves_the_fee_questions_once_it_has_a_fee(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.reconcile.fund_questions import fee_questions

    s = tase_foreign(monkeypatch, session)
    from tik.db.models import Portfolio

    pid = session.scalars(select(Portfolio.id)).first()
    assert pid is not None
    assert [q.security_id for q in fee_questions(session, pid, TODAY)] == [s.id]
    run(session, [s], Fake({"SPY5.DE": 0.07}))
    assert fee_questions(session, pid, TODAY) == []


# --- a fee follows the ticker it was asked for (old#388 review) ---


def fees_of(session: Session, security: Security) -> list[tuple[date, D | None]]:
    return [(r.date_from, r.mgmt_fee_pct) for r in rows(session) if r.security_id == security.id]


def test_a_corrected_ticker_never_takes_the_answer_of_the_old_one(session: Session) -> None:
    from tik.marketdata.edit import set_ticker

    x, y = etf(session, "WRONG.L"), etf(session, "VUSD.L")
    fake = Fake({"WRONG.L": 0.65, "VUSD.L": 0.07})
    run(session, [x, y], fake)
    assert fees_of(session, x) == [(TODAY, D("0.65"))]
    before = fees_of(session, y)
    set_ticker(session, x, "VUSD.L")  # the user corrects it, and it refreshes again the same day
    assert fees_of(session, x) == []  # the old ticker's figure is gone, for every day
    run(session, [x, y], fake)
    assert fake.asked == ["WRONG.L", "VUSD.L"]  # no second request
    assert fees_of(session, x) == [(TODAY, D("0.07"))]
    assert fees_of(session, y) == before == [(TODAY, D("0.07"))]  # Y is untouched
    figure = FundFacts(session).fee(x.id, TODAY)
    assert figure is not None and figure.pct == D("0.07")


def test_a_ticker_change_drops_the_old_rows_of_past_days_but_not_a_manual_fee(
    session: Session,
) -> None:
    from tik.marketdata.edit import set_ticker

    x = etf(session, "WRONG.L")
    run(session, [x], Fake({"WRONG.L": 0.65}))
    run(session, [x], Fake({"WRONG.L": 0.65}), TODAY + timedelta(days=1))
    session.add(FundMetadata(security_id=x.id, ter_pct=D("0.3"), is_manual=True))
    set_ticker(session, x, "VUSD.L")
    assert rows(session) == []
    manual = FundFacts(session).fee(x.id, TODAY)
    assert manual is not None and (manual.pct, manual.basis) == (D("0.3"), Basis.MANUAL)
    set_ticker(session, x, "VUSD.L")  # the same ticker again changes nothing
    assert session.get(FundMetadata, x.id) is not None


def test_a_ticker_that_changes_another_way_drops_the_rows_at_the_next_refresh(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = tase_foreign(monkeypatch, session)
    other = etf(session, "VUSD.L")
    run(session, [s, other], Fake({"SPY5.DE": 0.07, "VUSD.L": 0.07}))
    assert len(fees_of(session, s)) == 1
    monkeypatch.setattr(  # the mapping moved to another listing
        fee_listings, "listings",
        lambda: {"7001": fee_listings.FeeListing("7001", ISIN, "VFEM.L", "test")},
    )  # fmt: skip
    run(session, [s, other], Fake({"VFEM.L": 0.18, "VUSD.L": 0.07}), TODAY + timedelta(days=1))
    assert fees_of(session, s) == [(TODAY + timedelta(days=1), D("0.18"))]
    monkeypatch.setattr(  # and then withdrawn
        fee_listings, "listings",
        lambda: {"7001": fee_listings.FeeListing("7001", ISIN, None, "test")},
    )  # fmt: skip
    run(session, [s, other], Fake({}), TODAY + timedelta(days=1))
    assert fees_of(session, s) == [] and len(fees_of(session, other)) == 1


def test_a_new_figure_the_day_the_last_row_started_replaces_it(session: Session) -> None:
    from tik.marketdata import yahoo_ter

    s = etf(session)
    yahoo_ter._store(session, s, "VUSD.L", D("0.07"), TODAY)
    yahoo_ter._store(session, s, "VUSD.L", D("0.09"), TODAY)  # no second row for the same day
    assert fees_of(session, s) == [(TODAY, D("0.09"))]
    yahoo_ter._store(session, s, "VUSD.L", D("0.09"), TODAY + timedelta(days=1))
    assert [(r.date_from, r.date_to) for r in rows(session)] == [(TODAY, TODAY + timedelta(days=1))]


def test_one_securitys_problem_keeps_the_others_rows_and_the_fetch_log(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.marketdata import yahoo_ter

    a, b = twins(session)
    real = yahoo_ter._store

    def broken(sess: Session, sec: Security, ticker: str, ter: D, today: date) -> None:
        if sec.id == a.id:
            sess.add(FundFee(security_id=a.id, date_from=today, date_to=today,
                             source=FeeSource.YAHOO, mgmt_fee_pct=ter))  # fmt: skip
            sess.add(FundFee(security_id=a.id, date_from=today, date_to=today,
                             source=FeeSource.YAHOO, mgmt_fee_pct=ter))  # fmt: skip
        real(sess, sec, ticker, ter, today)

    monkeypatch.setattr(yahoo_ter, "_store", broken)
    report = run(session, [a, b], Fake({"VUSD.L": 0.07}))
    assert fees_of(session, b) == [(TODAY, D("0.07"))] and fees_of(session, a) == []
    assert [(sid, n.code) for sid, _, n in report.results] == [(a.id, "ter_failed")]
    assert report.results[0][2].params["reason"] == "other"  # tik's own storing, not the source
    assert [(f.source, f.key) for f in session.scalars(
        select(MarketdataFetch).where(MarketdataFetch.source == "yahoo_ter"))] == [
        ("yahoo_ter", "VUSD.L")]  # fmt: skip


# --- set_ticker forgets only when the fee ticker changes; one repeat request (old#388 round 2) ---


def test_a_price_ticker_change_keeps_the_fee_that_comes_through_the_mapping(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.marketdata.edit import set_ticker

    s = tase_foreign(monkeypatch, session)
    run(session, [s], Fake({"SPY5.DE": 0.07}))
    set_ticker(session, s, "IS-FF2.TA")  # one .TA ticker for another
    assert fees_of(session, s) == [(TODAY, D("0.07"))]


def test_setting_by_hand_the_ticker_a_report_already_names_keeps_the_fee(
    session: Session,
) -> None:
    from tik.marketdata.edit import set_ticker

    s = Security(name="VUSD LN", currency="USD", price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)
    holding(session, s, date(2025, 3, 6), None)
    run(session, [s], Fake({"VUSD.L": 0.07}))
    assert s.ticker is None and len(rows(session)) == 1
    set_ticker(session, s, "VUSD.L")
    assert len(rows(session)) == 1


def test_a_wrong_ticker_corrected_back_the_same_day_has_its_fee_after_the_next_refresh(
    session: Session,
) -> None:
    from tik.marketdata.edit import set_ticker

    s = etf(session, "VUSD.L")
    fake = Fake({"VUSD.L": 0.07, "WRONG.L": 0.65})
    run(session, [s], fake)
    set_ticker(session, s, "WRONG.L")
    set_ticker(session, s, "VUSD.L")
    assert rows(session) == []
    run(session, [s], fake)  # asked today with a good answer, nothing stored: once more
    assert fake.asked == ["VUSD.L", "VUSD.L"]
    assert fees_of(session, s) == [(TODAY, D("0.07"))]
    run(session, [s], fake)
    assert fake.asked == ["VUSD.L", "VUSD.L"]


def log_asked(session: Session, status: FetchStatus, ticker: str = "VUSD.L") -> None:
    from tik.marketdata.refresh import _log

    _log(session, "yahoo_ter", ticker, (TODAY, TODAY), 1 if status is FetchStatus.OK else 0, status)
    session.flush()


def test_a_good_answer_with_nothing_stored_is_asked_once_more_then_reused(
    session: Session,
) -> None:
    a, b = twins(session)
    log_asked(session, FetchStatus.OK)  # the day of the upgrade: asked, but no mark was written
    fake = Fake({"VUSD.L": 0.07})
    for _ in range(3):
        run(session, [a, b], fake)
    assert fake.asked == ["VUSD.L"]
    assert {r.security_id for r in rows(session)} == {a.id, b.id}


@pytest.mark.parametrize("answer", [None, "junk", OSError("down")])
def test_a_repeat_that_gives_nothing_is_not_followed_by_another(
    session: Session, answer: object
) -> None:
    s = etf(session)
    log_asked(session, FetchStatus.OK)
    fake = Fake({"VUSD.L": answer})
    for _ in range(3):
        run(session, [s], fake)
    assert fake.asked == ["VUSD.L"] and rows(session) == []


@pytest.mark.parametrize("status", [FetchStatus.EMPTY, FetchStatus.ERROR])
def test_an_earlier_answer_without_a_fee_or_a_failed_one_is_not_asked_again(
    session: Session, status: FetchStatus
) -> None:
    s = etf(session)
    log_asked(session, status)
    fake = Fake({"VUSD.L": 0.07})
    for _ in range(3):
        run(session, [s], fake)
    assert fake.asked == [] and rows(session) == []


def test_a_refresh_the_user_started_asks_again_after_a_failure_and_stores_the_figure(
    session: Session,
) -> None:
    s = etf(session)
    log_asked(session, FetchStatus.ERROR)
    fake = Fake({"VUSD.L": 0.07})
    run(session, [s], fake)  # the scheduled one
    assert fake.asked == [] and rows(session) == []
    run(session, [s], fake, retry_failed=True)
    assert fake.asked == ["VUSD.L"] and len(rows(session)) == 1
    run(session, [s], fake, retry_failed=True)  # now answered: not again
    assert fake.asked == ["VUSD.L"]


def log_statuses(session: Session) -> list[FetchStatus]:
    return list(session.scalars(
        select(MarketdataFetch.status).where(MarketdataFetch.source == "yahoo_ter")
        .order_by(MarketdataFetch.id)))  # fmt: skip


def test_a_retry_that_fails_again_logs_another_failure_and_the_warning(session: Session) -> None:
    s = etf(session)
    log_asked(session, FetchStatus.ERROR)
    fake = Fake({"VUSD.L": OSError("down")})
    report = run(session, [s], fake, retry_failed=True)
    assert fake.asked == ["VUSD.L"] and rows(session) == []
    assert log_statuses(session) == [FetchStatus.ERROR, FetchStatus.ERROR]
    assert any("expense ratio failed" in line for line in report.lines)


def test_a_refresh_the_user_started_does_not_ask_again_after_no_data(session: Session) -> None:
    s = etf(session)
    log_asked(session, FetchStatus.EMPTY)
    fake = Fake({"VUSD.L": 0.07})
    run(session, [s], fake, retry_failed=True)
    assert fake.asked == [] and rows(session) == []


def test_a_refresh_the_user_started_does_not_ask_again_after_a_stored_answer(
    session: Session,
) -> None:
    s = etf(session)
    fake = Fake({"VUSD.L": 0.07})
    run(session, [s], fake)
    run(session, [s], fake, retry_failed=True)
    assert fake.asked == ["VUSD.L"] and len(rows(session)) == 1
