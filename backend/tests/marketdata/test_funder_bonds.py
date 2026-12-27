"""Bonds from Funder's bond pages (#543): the page, and what the refresh does with it. Invented
values."""

from __future__ import annotations

import html
import json
import re
import urllib.error
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from email.message import Message

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.analytics.helpers import Book
from tik.api.routes.marketdata import job_out
from tik.db.enums import (
    FetchStatus,
    JobKind,
    JobStatus,
    KindSource,
    PriceSource,
    PriceUnit,
    SecurityKind,
    TransactionType,
)
from tik.db.models import FundExposure, Job, MarketdataFetch, Portfolio, Price, Security
from tik.marketdata import catalog, edit, prices
from tik.marketdata.edit import set_ticker
from tik.marketdata.funder import FunderError, bond_url, parse_bond_page
from tik.marketdata.kinds import derived_kind, from_bond_page, priced_as_a_fund
from tik.marketdata.refresh import (
    RefreshReport,
    fund_outcomes,
    funder_bond_number,
    funder_number,
    most_without_exposure,
    refresh_funds,
    refresh_prices,
)
from tik.reconcile.kind_questions import unknown_kind
from tik.reconcile.price_gaps import Site, price_gaps

from .test_funder import page as fund_page
from .test_prices import TODAY, History, holding, no_page, security

NUMBER, LISTED = "9100001", "1000001"
URL = f"https://funder.co.il/seco/{NUMBER}/s"
MARCH_5, MARCH_6, MARCH_10 = date(2025, 3, 5), date(2025, 3, 6), date(2025, 3, 10)
CLOSES = {MARCH_5: "98.4", MARCH_6: "98.52", MARCH_10: "95.1"}  # a coupon in between


def row(day: date, close: str, again: str | None = None) -> list[str]:
    """Day, change, close, volume, high, low, open, close again."""
    price = D(close.replace(",", ""))
    high, low, opened = str(price + 1), str(price - 1), str(price + D("0.5"))
    return [f"{day:%d/%m/%Y}", "-0.12", close, "123456", high, low, opened, again or close]


def bond_page(rows: object, number: str = NUMBER) -> str:
    """A bond page as Funder serves it: the rows escaped in a hidden text area, the script's own
    variable empty."""
    text = rows if isinstance(rows, str) else html.escape(json.dumps(rows))
    return (f'<html><input type="hidden" id="fundIDCurrent" value="{number}">'
            '<script>var tStockData = "";</script>'
            f'<textarea id="tStockDataRaw" style="display:none" aria-hidden="true">{text}'
            '</textarea><textarea id="tStockDataBRaw"></textarea></html>')  # fmt: skip


PAGE = bond_page([row(d, c) for d, c in CLOSES.items()])


def test_parse_bond_page() -> None:
    assert parse_bond_page(PAGE, NUMBER) == {d: D(c) for d, c in CLOSES.items()}
    assert parse_bond_page(bond_page([row(MARCH_5, "1,098.4")]), "0" + NUMBER) == {
        MARCH_5: D("1098.4")
    }
    assert parse_bond_page(bond_page([]), NUMBER) == {}
    assert parse_bond_page(bond_page(""), NUMBER) == {}


def test_bond_url() -> None:
    assert bond_url(NUMBER) == URL
    with pytest.raises(FunderError, match="needs a security number"):
        bond_url("GALIL")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("<html>redesigned</html>", "isn't the bond's"),
        (bond_page([], "9100002"), "isn't the bond's"),
        (PAGE.replace("tStockDataRaw", "other"), "no price history"),
        (PAGE + PAGE, "no price history"),
        (bond_page("[broken"), "unexpected Funder data: JSONDecodeError"),
        (bond_page({"x": 1}), "not a list of days"),
        (bond_page(["x"]), "not a row of 8 texts"),
        (bond_page([row(MARCH_5, "98")[:7]]), "not a row of 8 texts"),
        (bond_page([[*row(MARCH_5, "98")[:7], 98]]), "not a row of 8 texts"),
        (bond_page([["2025-03-05", *row(MARCH_5, "98")[1:]]]), "unexpected Funder data: Value"),
        (bond_page([row(MARCH_5, "98", "95")]), "two different Funder closing prices"),
        (bond_page([row(MARCH_5, "98", "-")]), "unexpected Funder price on 2025-03-05"),
        (bond_page([row(MARCH_5, "0")]), "unexpected Funder price on 2025-03-05"),
        (bond_page([row(MARCH_5, "1.0000000000001")]), "doesn't fit a money value"),
        (bond_page([row(MARCH_5, "98"), row(MARCH_5, "99")]), "two Funder prices on 2025-03-05"),
    ],
)
def test_parse_bond_page_rejects(text: str, message: str) -> None:
    with pytest.raises(FunderError, match=re.escape(message)):
        parse_bond_page(text, NUMBER)


def a_bond(session: Session, report_price: str | None = "98.52", **kw: object) -> Security:
    facts: dict[str, object] = {"tase_number": NUMBER, "name": "Bond", "kind": SecurityKind.BOND,
                                "kind_source": KindSource.REPORT}  # fmt: skip
    bond = security(**(facts | kw))
    holding(session, bond, MARCH_6, report_price)
    return bond


def run(session: Session, get: Callable[[str], str], yahoo: History | None = None,
        **kw: bool) -> RefreshReport:  # fmt: skip
    report = RefreshReport()
    refresh_prices(session, yahoo or History({}), TODAY, report, get, **kw)
    return report


def stored(session: Session, source: PriceSource = PriceSource.FUNDER) -> dict[date, D]:
    found = session.scalars(select(Price).where(Price.source == source))
    return {p.date: p.close for p in found}


ALL = {d: D(c) for d, c in CLOSES.items()}


def test_a_held_bond_gets_funders_prices_with_one_request(session: Session) -> None:
    bond = a_bond(session)
    urls: list[str] = []

    def get(url: str) -> str:
        urls.append(url)
        return PAGE

    report = run(session, get)
    assert urls == [URL] and not report.failed
    assert report.lines == [f"Bond ({NUMBER}): 3 new price(s) from FUNDER:BOND:{NUMBER}"]
    rows = session.scalars(select(Price)).all()
    assert {(r.date, r.close, r.source, r.unit, r.currency) for r in rows} == {
        (d, D(c), PriceSource.FUNDER, PriceUnit.AGOROT, "ILS") for d, c in CLOSES.items()
    }
    assert session.scalars(select(FundExposure)).all() == []  # a fund's page only
    assert bond.priced_ticker is None  # its ticker brought nothing
    # The next run adds only what is new, and corrects the last day, which may have been trading.
    later = bond_page([row(MARCH_5, "1"), row(MARCH_10, "95.2"), row(date(2025, 3, 11), "95.3")])
    assert not run(session, lambda _: later).failed
    assert stored(session) == ALL | {MARCH_10: D("95.2"), date(2025, 3, 11): D("95.3")}


def test_which_page_is_asked_for() -> None:
    bond = security(tase_number=NUMBER, kind=SecurityKind.BOND)
    assert funder_bond_number(bond) == NUMBER
    foreign = security(tase_number=NUMBER, kind=SecurityKind.BOND, currency="USD")
    assert funder_bond_number(foreign) is None  # a bank's own number
    assert funder_bond_number(security(tase_number=NUMBER)) is None


def test_a_foreign_securitys_number_has_no_bond_page(session: Session) -> None:
    assert not from_bond_page(session, security(currency="USD"))


def test_a_bond_set_to_funder_is_asked_for_as_a_bond(session: Session) -> None:
    bond = a_bond(session, ticker="FUNDER")
    assert funder_number(session, bond) is None
    assert not run(session, lambda url: PAGE if url == URL else no_page(url)).failed
    assert stored(session) == ALL


def test_a_server_never_asks_for_a_bond(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_TASK_JOB", "tik-task")
    a_bond(session)

    def never(url: str) -> str:
        raise AssertionError(f"asked {url}")

    report = run(session, never)
    assert [n.code for _, _, n in report.results] == ["prices_separate_none"]
    run(session, lambda _: PAGE, skip_funder=False)  # from a computer
    session.add(Price(security_id=1, date=date(2025, 3, 12), source=PriceSource.TASE_FILE,
                      close=D(95), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    [(_, _, note)] = run(session, never).results
    assert (note.code, note.params) == ("prices_separate", {"date": "2025-03-12"})


@pytest.mark.parametrize(
    ("price", "unit"),
    [
        ("80", PriceUnit.AGOROT),  # another bond's
        ("98.52", PriceUnit.MAJOR),  # a hundred times off
    ],
)
def test_prices_that_dont_match_the_report_are_refused(
    session: Session, price: str, unit: PriceUnit
) -> None:
    bond = a_bond(session, None)
    snap = holding(session, bond, MARCH_5, price)
    snap.price_unit = unit
    report = run(session, lambda _: PAGE)
    assert report.failed and stored(session) == {}
    [(_, _, level, note)] = report.scoped
    assert (level, note.code) == ("failure", "prices_failed")
    assert note.params == {"provider": "funder", "reason": "mismatch", "page": "bond"}


def history(closes: dict[date, str]) -> str:
    """A page with closes from ten days before the first report."""
    early = {date(2025, 2, day): "98.4" for day in (24, 26, 27)}
    return bond_page([row(d, c) for d, c in (early | closes).items()])


def test_every_report_is_checked_not_only_the_latest(session: Session) -> None:
    """Closes lowered for the coupons since would agree with the latest report only."""
    bond = a_bond(session, "110")
    holding(session, bond, MARCH_10, "95.1")
    report = run(session, lambda _: history(CLOSES))
    assert report.failed and stored(session) == {}
    assert "wrong ticker?" in report.lines[0]


def test_a_report_may_print_an_earlier_days_price(session: Session) -> None:
    """A partial redemption on the report's day, and the report has the close before it."""
    bond = a_bond(session, "98.4")
    holding(session, bond, MARCH_10, "88.6")
    dropped = history({MARCH_5: "98.4", MARCH_6: "88.5", MARCH_10: "88.6"})
    assert not run(session, lambda _: dropped).failed
    assert stored(session)[MARCH_6] == D("88.5")


def test_an_earlier_report_in_another_unit_is_refused(session: Session) -> None:
    bond = a_bond(session, "9852")  # as if the page's were in shekels
    holding(session, bond, MARCH_10, "95.1")
    report = run(session, lambda _: history(CLOSES))
    assert report.failed and "only in another unit" in report.lines[0]


def test_a_report_in_shekels_agrees(session: Session) -> None:
    bond = a_bond(session, None)
    holding(session, bond, MARCH_5, "0.984").price_unit = PriceUnit.MAJOR
    holding(session, bond, MARCH_10, "0")  # says nothing
    assert not run(session, lambda _: PAGE).failed
    assert stored(session) == ALL


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A catalog that has the bond's symbol on Yahoo."""
    monkeypatch.setattr(prices, "catalog", lambda: {LISTED: "BND-B1.TA"})
    monkeypatch.setattr(edit, "catalog", lambda: {LISTED: "BND-B1.TA"})
    monkeypatch.setattr(catalog, "_lists", lambda: {LISTED: catalog.BOND})


LISTED_PAGE = bond_page([row(d, c) for d, c in CLOSES.items()], LISTED)


@pytest.mark.usefixtures("listed")
def test_funders_prices_are_kept_beside_yahoos(session: Session) -> None:
    bond = a_bond(session, tase_number=LISTED)
    yahoo = History({MARCH_10: D("95.4")})
    for _ in range(2):  # neither replaces the other's, run after run
        assert not run(session, lambda _: LISTED_PAGE, yahoo).failed
        assert stored(session) == ALL
        assert stored(session, PriceSource.YFINANCE) == {MARCH_10: D("95.4")}
        assert bond.priced_ticker == "BND-B1.TA" and not bond.unit_changed
    # Another symbol drops Yahoo's only: Funder's page goes by the security number.
    set_ticker(session, bond, "OTHER.TA")
    assert stored(session, PriceSource.YFINANCE) == {} and stored(session) == ALL


@pytest.mark.usefixtures("listed")
def test_a_unit_yahoo_changed_stays_said(session: Session) -> None:
    bond = a_bond(session, tase_number=LISTED)
    run(session, lambda _: LISTED_PAGE, History({MARCH_10: D("95.4")}))
    report = run(session, lambda _: LISTED_PAGE, History({MARCH_10: D("0.954")}, "ILS"))
    assert report.failed and bond.unit_changed


@pytest.mark.usefixtures("listed")
def test_a_server_still_asks_yahoo(session: Session) -> None:
    a_bond(session, tase_number=LISTED)
    report = run(session, no_page, History({MARCH_10: D("95.4")}), skip_funder=True)
    assert [n.params for _, _, _, n in report.scoped] == [{"count": 1, "provider": "yahoo"}]


@pytest.mark.usefixtures("listed")
def test_a_bond_funder_doesnt_have(session: Session) -> None:
    a_bond(session, tase_number=LISTED)
    a_bond(session)
    report = run(session, no_page, History({MARCH_10: D("95.4")}))
    assert not report.failed
    found = {(i, level, n.code) for i, level, n in report.results if n.code != "prices_new"}
    assert found == {(1, "info", "funder_no_bond"), (2, "warning", "no_ticker")}


@pytest.mark.usefixtures("listed")
def test_a_bond_yahoo_lost_still_gets_funders_prices(session: Session) -> None:
    a_bond(session, tase_number=LISTED)
    report = run(session, lambda _: LISTED_PAGE)  # nothing under the catalog's symbol
    assert not report.failed and stored(session) == ALL
    assert "default_ticker_unknown" in {n.code for _, _, n in report.results}


def test_pages_moved_to_another_address_fail_loudly(session: Session) -> None:
    """Not the redirect to the page of an unknown number: every bond would silently lose Funder."""

    def moved(to: str) -> Callable[[str], str]:
        def get(url: str) -> str:
            headers = Message()
            headers["Location"] = to
            raise urllib.error.HTTPError(url, 301, "Moved", headers, None)

        return get

    a_bond(session)
    report = run(session, moved(f"https://www.funder.co.il/seco/{NUMBER}/s"))
    assert report.failed and "another address" in report.lines[0]
    assert not run(session, moved("/404")).failed


@pytest.mark.usefixtures("listed")
def test_only_funds_reads_bonds_too(session: Session) -> None:
    a_bond(session, tase_number=LISTED)
    a_bond(session)
    fund = security(tase_number="5100000", name="Fund", kind=SecurityKind.MONEY_MARKET)
    holding(session, fund, MARCH_6, "101.3")

    def get(url: str) -> str:
        if url == URL:
            return no_page(url)
        return LISTED_PAGE if "/seco/" in url else fund_page([{"c": "2025-03-06", "p": 101.3}])

    report = refresh_funds(session, TODAY, get)
    assert not report.failed
    assert fund_outcomes(session, report) == [
        f"bond {LISTED}: new price(s)",
        "fund 5100000: new price(s)",
        f"bond {NUMBER}: Funder doesn't have it",
        "1 fund(s) and 2 bond(s): 2 updated, 0 with nothing new, 0 failed, 1 not on Funder",
    ]


def test_bonds_dont_count_among_the_funds_without_exposure() -> None:
    funds = [(i, "funder_no_exposure", {}) for i in (1, 2)]
    bonds = [(i, "prices_new", {"provider": "funder", "page": "bond"}) for i in range(3, 9)]
    changed = most_without_exposure([*funds, *bonds])
    assert changed is not None and changed.code == "funder_most_no_exposure"


@pytest.mark.usefixtures("listed")
def test_one_sources_line_doesnt_hide_the_others(session: Session) -> None:
    """Funder's prices were refused by the portfolio's own reports, and Yahoo didn't answer: both
    are said."""
    a_bond(session, "80", tase_number=LISTED)
    report = run(session, lambda _: LISTED_PAGE, History(TimeoutError("timed out")))
    job = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.FAILED,
              created_at=datetime.now(UTC), result_json={
                  "results": [{"security_id": i, "level": lv, "code": n.code, "params": n.params,
                               "text": str(n)} for i, lv, n in report.results],
                  "scoped": [{"portfolio_id": p, "security_id": i, "level": lv, "code": n.code,
                              "params": n.params, "text": str(n)}
                             for p, i, lv, n in report.scoped]})  # fmt: skip
    session.add(job)
    session.flush()
    portfolio = session.scalars(select(Portfolio)).one()
    out = job_out(session, job, {1}, portfolio.id)
    assert sorted((r.code, r.params["provider"], r.params["reason"]) for r in out.results) == [
        ("prices_failed", "funder", "mismatch"),
        ("prices_failed", "yahoo", "timeout"),
    ]


def test_a_bonds_prices_are_no_evidence_of_a_fund(session: Session) -> None:
    """Once the answer that it is a bond is taken back, it is asked about again, not taken for a
    mutual fund."""
    bond = a_bond(session)
    run(session, lambda _: PAGE)
    bond.kind, bond.kind_source = SecurityKind.ETF, None
    session.flush()
    assert not priced_as_a_fund(session, bond)
    assert derived_kind(session, bond) is SecurityKind.ETF
    assert unknown_kind(session, bond)
    # A fund's page that did give prices is evidence, whatever else was read.
    session.add(MarketdataFetch(source="funder", key=f"FUNDER:{NUMBER}", range_from=None,
                                range_to=None, rows_received=1, status=FetchStatus.OK, error=None,
                                fetched_at=datetime.now(UTC)))  # fmt: skip
    session.flush()
    assert priced_as_a_fund(session, bond) and not unknown_kind(session, bond)


def test_data_suggests_a_file_only_for_days_funder_doesnt_cover(session: Session) -> None:
    book = Book(session)
    bond = security(tase_number=NUMBER, name="Bond", kind=SecurityKind.BOND)
    session.add(bond)
    session.flush()
    for day in (date(2024, 6, 5), date(2024, 9, 5)):
        session.add(Price(security_id=bond.id, date=day, source=PriceSource.TASE_FILE,
                          close=D(98), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    book.add(book.account, bond, date(2024, 6, 10), TransactionType.BUY, "1000", "-980")
    book.add(book.account, bond, date(2024, 8, 20), TransactionType.SELL, "-1000", "980")

    def gap() -> tuple[date, date]:
        [found] = price_gaps(session, book.portfolio.id, [book.account], TODAY)
        assert found.site is Site.TASE
        return found.first, found.last

    assert gap() == (date(2024, 6, 16), date(2024, 8, 20))
    weekly = [date(2024, 7, 2) + timedelta(days=7 * n) for n in range(8)]  # the page starts here
    assert not run(session, lambda _: bond_page([row(d, "98") for d in weekly])).failed
    assert gap() == (date(2024, 6, 16), date(2024, 7, 1))
