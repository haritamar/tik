"""Funder: parsing fund pages and pricing mutual funds in the refresh job. Invented values."""

from __future__ import annotations

import json
import urllib.error
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal as D
from email.message import Message

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.fund_metadata import Basis, FundFacts
from tik.api.routes.marketdata import job_out
from tik.db.enums import (
    FetchStatus,
    JobKind,
    JobStatus,
    PriceSource,
    PriceUnit,
    SecurityKind,
)
from tik.db.models import FundExposure, Job, MarketdataFetch, Price
from tik.marketdata import fund_catalog
from tik.marketdata.fund_catalog import FundEntry
from tik.marketdata.funder import (
    BOND_LABELS,
    EQUITY_LABELS,
    FX_LABELS,
    Exposure,
    FunderError,
    fund_url,
    parse_exposure,
    parse_fund_page,
)
from tik.marketdata.kinds import derived_kind, priced_as_a_fund
from tik.marketdata.refresh import RefreshReport, fund_outcomes, refresh_prices

from .test_prices import TODAY, History, holding, security


def holdings(
    equity: str | None = "98.5", fx: str | None = "12", bond: str | None = "3.25", version: int = 0
) -> str:
    """The holdings block: groups of items, the exposure lines among those of the group "other",
    under the labels' first or second version."""
    other = [{"aName": "invented holding", "perc": "40"}, {"aName": "x", "perc": "-1"}]
    for labels, value in ((EQUITY_LABELS, equity), (FX_LABELS, fx), (BOND_LABELS, bond)):
        if value is not None:
            other.append({"aName": labels[version], "perc": value})
    other += [{"aName": 'חשיפה שלילית לאג"ח ביום המסחר האחרון', "perc": "-7"},
              {"aName": "חשיפה לסיכון אשראי - צד שלישי", "perc": "8"}]  # fmt: skip
    groups = [{"title": "other", "holdingItemsList": other},
              {"title": "deposits", "holdingItemsList": [{"aName": "d", "perc": "5"}]}]  # fmt: skip
    return f"var fundHoldingItemsData = {json.dumps(groups, ensure_ascii=False)};\n"


def page(points: object, block: str | None = None) -> str:
    """A fund page as Funder serves it: data in JavaScript variables around the markup."""
    graph = json.dumps({"x": points})
    block = holdings() if block is None else block
    return ('<html><script>var lastUpdateFData = {"x":[{"lastUpdate":"13/03/25"}]};\n'
            f"var fundGraphData = {graph};\n{block}"
            'var fundData = {"x":[{"1day":0.01}]};</script><div>קרן</div></html>')  # fmt: skip


def test_parse_fund_page() -> None:
    html = page([{"c": "2025-03-06", "p": 101.25}, {"c": "2025-03-09T00:00:00", "p": 102}])
    assert parse_fund_page(html) == {date(2025, 3, 6): D("101.25"), date(2025, 3, 9): D(102)}
    assert parse_fund_page(page([])) == {}


@pytest.mark.parametrize(
    ("html", "message"),
    [
        ("<html>no data</html>", "no price history"),
        (page([{"c": "2025-03-06", "p": 0}]), "unexpected Funder price"),
        (page([{"c": "2025-03-06", "p": "101"}]), "unexpected Funder price"),
        (page([{"c": "2025-03-06", "p": True}]), "unexpected Funder price"),
        (page([{"c": "2025-03-06", "p": 1.5}, {"c": "2025-03-06", "p": 1.6}]), "two Funder prices"),
        (page([{"c": "06/03/2025", "p": 1.5}]), "unexpected Funder data: ValueError"),
        (page([{"p": 1.5}]), "unexpected Funder data: KeyError"),
        (page([{"c": "2025-03-06", "p": 1.0000000000001}]), "doesn't fit a money value"),
        ("var fundGraphData = {broken", "unexpected Funder data"),
    ],
)
def test_parse_rejects(html: str, message: str) -> None:
    with pytest.raises(FunderError, match=message):
        parse_fund_page(html)


def test_fund_url() -> None:
    assert fund_url("5100000") == "https://www.funder.co.il/fund/5100000"
    with pytest.raises(FunderError, match="needs a security number"):
        fund_url("BTC")


def test_refresh_prices_from_funder(session: Session) -> None:
    fund = security(tase_number="5100000", name="Kaspit", kind=SecurityKind.MONEY_MARKET,
                    ticker="FUNDER")  # fmt: skip
    holding(session, fund, date(2025, 3, 8), "101.30")
    urls: list[str] = []

    def get(url: str) -> str:
        urls.append(url)
        return page([{"c": "2025-03-06", "p": 101.25}, {"c": "2025-03-10", "p": 101.28}])

    yahoo = History({})
    report = RefreshReport()
    refresh_prices(session, yahoo, TODAY, report, get)
    assert not report.failed, report.lines
    assert urls == ["https://www.funder.co.il/fund/5100000"] and yahoo.calls == []
    assert report.lines == ["Kaspit (5100000): 2 new price(s) from FUNDER:5100000"]
    assert [n.params for _, _, _, n in report.scoped] == [{"count": 2, "provider": "funder"}]
    assert [n.params for _, _, n in report.results] == [{"provider": "funder"}]
    rows = session.scalars(select(Price)).all()
    assert {(r.date, r.close, r.source, r.unit, r.currency) for r in rows} == {
        (date(2025, 3, 6), D("101.25"), PriceSource.FUNDER, PriceUnit.AGOROT, "ILS"),
        (date(2025, 3, 10), D("101.28"), PriceSource.FUNDER, PriceUnit.AGOROT, "ILS"),
    }
    fetch = session.scalars(select(MarketdataFetch)).one()
    assert (fetch.source, fetch.key, fetch.status) == ("funder", "FUNDER:5100000", FetchStatus.OK)


def test_funder_page_changes_fail_loudly(session: Session) -> None:
    fund = security(tase_number="5100000", ticker="FUNDER")
    holding(session, fund, date(2025, 3, 8), "101.30")
    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report, lambda url: "<html>redesigned</html>")
    assert report.failed and "no price history" in report.lines[0]
    report = RefreshReport()
    wrong = page([{"c": "2025-03-06", "p": 250.0}])  # another fund's prices
    refresh_prices(session, History({}), TODAY, report, lambda url: wrong)
    assert report.failed and "wrong ticker?" in report.lines[0]
    assert session.scalars(select(Price)).all() == []


@pytest.mark.live
def test_live_funder_page() -> None:  # pragma: no cover - network
    from tik.marketdata.refresh import http_get

    prices = parse_fund_page(http_get(fund_url("5124573")))  # a public fund, not the portfolio's
    assert len(prices) > 100 and max(prices) > date(2026, 9, 1)


def test_a_funder_security_without_a_number_is_listed(session: Session) -> None:
    holding(
        session, security(tase_number=None, symbol="X", ticker="FUNDER"), date(2025, 3, 8), None
    )
    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report, lambda url: "")
    assert report.lines == ["no ticker for 1 security(ies), set with `tik ticker`: Fund (X)"]
    assert [text for _, text in report.securities] == ["no ticker: set one"]
    assert [(lv, n.code) for _, lv, n in report.results] == [("warning", "no_ticker")]


def test_a_tase_security_without_a_ticker_is_tried_on_funder(session: Session) -> None:
    fund = security(tase_number="5100000", name="Kaspit")  # no ticker
    holding(session, fund, date(2025, 3, 8), "101.30")
    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report,
                   lambda url: page([{"c": "2025-03-06", "p": 101.25}]))  # fmt: skip
    assert report.lines == ["Kaspit (5100000): 1 new price(s) from FUNDER:5100000"]
    assert fund.ticker is None  # still a default, not a setting


def test_a_default_funder_failure_other_than_not_found_is_loud(session: Session) -> None:
    holding(session, security(tase_number="5100000"), date(2025, 3, 8), "101.30")
    for answer in ("<html>redesigned</html>", OSError("down"), http_error(500)):
        report = RefreshReport()
        refresh_prices(session, History({}), TODAY, report, raising(answer))
        assert report.failed, answer
    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report, raising(http_error(404)))
    assert not report.failed
    assert report.lines == ["no ticker for 1 security(ies), set with `tik ticker`: Fund (5100000)"]
    fetch = session.scalars(select(MarketdataFetch).order_by(MarketdataFetch.id.desc())).first()
    assert fetch is not None and fetch.error and "Funder has no fund 5100000" in fetch.error


def test_a_number_funder_does_not_know_has_no_funder_prices_and_stays_an_etf(
    session: Session,
) -> None:
    """Funder's page 404s for ETF and share numbers, so stored Funder prices stay evidence of a
    mutual fund only (`kinds.priced_as_a_fund`)."""
    etf = security(tase_number="9999911")
    holding(session, etf, date(2025, 3, 8), "101.30")
    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report, raising(http_error(404)))
    assert not report.failed
    funder_prices = select(Price).where(Price.source == PriceSource.FUNDER)
    assert session.scalars(funder_prices).first() is None
    assert etf.kind is SecurityKind.ETF
    assert not priced_as_a_fund(session, etf)
    assert derived_kind(session, etf) is SecurityKind.ETF


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("u", code, "x", Message(), None)


def raising(answer: str | Exception) -> Callable[[str], str]:
    def get(url: str) -> str:
        if isinstance(answer, Exception):
            raise answer
        return answer

    return get


def both_labels(labels: tuple[str, str]) -> str:
    """A page with one figure under both of its labels."""
    items = [{"aName": label, "perc": "50"} for label in labels]
    groups = [{"title": "other", "holdingItemsList": items}]
    return f"var fundHoldingItemsData = {json.dumps(groups, ensure_ascii=False)};\n"


def test_the_labels_are_funders() -> None:
    """As its pages spell them: a typo here would lose the figure without a failure."""
    assert EQUITY_LABELS == (
        "שעור חשיפה למניות ביום המסחר האחרון",
        "חשיפה למניות ביום המסחר האחרון",
    )
    assert FX_LABELS == (
        'שעור חשיפה למט"ח ביום המסחר האחרון',
        'חשיפה למט"ח ביום המסחר האחרון',
    )
    assert BOND_LABELS == (
        "חשיפה חיובית לאגח ביום מסחר אחרון",
        'חשיפה חיובית לאג"ח ביום המסחר האחרון',
    )


def test_parse_exposure_under_the_other_labels() -> None:
    assert parse_exposure(page([], holdings(version=1))) == Exposure(D("98.5"), D("12"), D("3.25"))


def test_parse_exposure() -> None:
    assert parse_exposure(page([])) == Exposure(D("98.5"), D("12"), D("3.25"))
    assert parse_exposure(page([], holdings(bond=None))) == Exposure(D("98.5"), D("12"), None)
    # derivatives: negative and above 100 are kept as given
    assert parse_exposure(page([], holdings("101.5", "-2", "0"))) == Exposure(
        D("101.5"), D("-2"), D(0)
    )


@pytest.mark.parametrize(
    "block",
    [
        "",  # no block
        "var fundHoldingItemsData = [{broken",
        "var fundHoldingItemsData = {};\n",  # not a list of groups
        'var fundHoldingItemsData = [{"title": "t"}];\n',  # no items list
        holdings(None, None, None),  # none of the three lines
        holdings("abc"),
        holdings("NaN"),
        holdings("1.0000000000001"),
        holdings().replace(BOND_LABELS[0], EQUITY_LABELS[0]),  # two lines for one figure
        both_labels(EQUITY_LABELS),
        both_labels(FX_LABELS),
        both_labels(BOND_LABELS),
    ],
)
def test_parse_exposure_none(block: str) -> None:
    assert parse_exposure(page([], block)) is None


def _refresh(session: Session, html: str, today: date = TODAY) -> RefreshReport:
    report = RefreshReport()
    refresh_prices(session, History({}), today, report, lambda url: html)
    return report


def _fund(session: Session) -> int:
    fund = security(tase_number="5100000", name="Kaspit", kind=SecurityKind.MONEY_MARKET,
                    ticker="FUNDER")  # fmt: skip
    holding(session, fund, date(2025, 3, 8), "101.30")
    return fund.id


def test_refresh_stores_exposure_once_per_day(session: Session) -> None:
    fund_id = _fund(session)
    points = [{"c": "2025-03-06", "p": 101.25}]
    report = _refresh(session, page(points))
    assert not report.failed
    rows = session.scalars(select(FundExposure)).all()
    assert [(r.security_id, r.date, r.equity_exposure_pct, r.fx_exposure_pct,
             r.bond_exposure_pct) for r in rows] == [(fund_id, TODAY, D("98.5"), D("12"),
                                                      D("3.25"))]  # fmt: skip
    # the same day again: the first row stays
    _refresh(session, page(points, holdings("50", "1", None)))
    assert [r.equity_exposure_pct for r in session.scalars(select(FundExposure))] == [D("98.5")]
    # another day: a second row
    _refresh(session, page(points, holdings("60", "2", None)), date(2025, 3, 12))
    rows = session.scalars(select(FundExposure).order_by(FundExposure.date)).all()
    assert [(r.date, r.equity_exposure_pct, r.bond_exposure_pct) for r in rows] == [
        (date(2025, 3, 12), D("60"), None), (TODAY, D("98.5"), D("3.25"))]  # fmt: skip


@pytest.mark.parametrize("block", ["", "var fundHoldingItemsData = [{broken"])
def test_refresh_without_exposure_still_stores_prices(session: Session, block: str) -> None:
    fund_id = _fund(session)
    report = _refresh(session, page([{"c": "2025-03-06", "p": 101.25}], block))
    assert not report.failed
    assert len(session.scalars(select(Price)).all()) == 1
    assert session.scalars(select(FundExposure)).all() == []
    assert [(i, lv, n.code) for i, lv, n in report.results if n.code == "funder_no_exposure"] == [
        (fund_id, "info", "funder_no_exposure")
    ]


def test_a_page_with_no_share_figure_says_so_and_keeps_the_last_one(session: Session) -> None:
    fund_id = _fund(session)
    points = [{"c": "2025-03-06", "p": 101.25}]
    day2 = date(2025, 3, 12)
    first = _refresh(session, page(points, holdings("0", "2", "10")))  # no shares: a 0, not blank
    assert not any(n.code.startswith("funder_no") for _, _, n in first.results)
    report = _refresh(session, page(points, holdings(None, "3", "20")), day2)
    assert not report.failed
    assert [(i, lv, n.code) for i, lv, n in report.results if n.code.startswith("funder_no")] == [
        (fund_id, "info", "funder_no_share_exposure")
    ]
    assert "no share exposure on its page" in fund_outcomes(session, report)[0]
    facts = FundFacts(session)
    assert [
        (f.pct, f.as_of)
        for f in (facts.equity(fund_id, day2), facts.fx(fund_id, day2), facts.bonds(fund_id, day2))
        if f is not None
    ] == [(D(0), TODAY), (D(3), day2), (D(20), day2)]


def test_a_failed_price_check_stores_no_exposure(session: Session) -> None:
    _fund(session)
    report = _refresh(session, page([{"c": "2025-03-06", "p": 250.0}]))  # another fund's prices
    assert report.failed
    assert session.scalars(select(FundExposure)).all() == []


def test_a_page_without_figures_keeps_the_last_stored_one(session: Session) -> None:
    fund_id = _fund(session)
    points = [{"c": "2025-03-06", "p": 101.25}]
    day2, day3 = date(2025, 3, 12), date(2025, 3, 13)
    _refresh(session, page(points, holdings("60", "2", "10")), TODAY)
    for block in ("", "var fundHoldingItemsData = [{broken"):  # a page without it, a malformed one
        report = _refresh(session, page(points, block), day2)
        assert not report.failed
        assert [(i, n.code) for i, _, n in report.results if n.code == "funder_no_exposure"] == [
            (fund_id, "funder_no_exposure")]  # fmt: skip
    rows = session.scalars(select(FundExposure)).all()
    assert [r.date for r in rows] == [TODAY]  # nothing stored for the bad days, no 0 either
    got = FundFacts(session).equity(fund_id, day2)
    assert got is not None and (got.pct, got.basis, got.as_of) == (D("60"), Basis.FUNDER, TODAY)
    # a later good page adds its own figure, dated its day
    assert not _refresh(session, page(points, holdings("70", "3", None)), day3).failed
    facts = FundFacts(session)
    assert [
        (f.pct, f.as_of)
        for f in (facts.equity(fund_id, day3), facts.bonds(fund_id, day3))
        if f is not None
    ] == [(D("70"), day3), (D("10"), TODAY)]  # a blank bond is no 0


def test_without_any_stored_figure_the_band_is_used(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    fund_id = _fund(session)
    entry = FundEntry(number="5100000", kind="mutual_fund", share_band="2")
    monkeypatch.setattr(fund_catalog, "lookup", lambda n: entry)
    monkeypatch.setattr(fund_catalog, "as_of", lambda: {"mutual_fund": TODAY})
    _refresh(session, page([{"c": "2025-03-06", "p": 101.25}], ""))
    got = FundFacts(session).equity(fund_id, TODAY)
    assert got is not None and (got.pct, got.basis, got.estimated) == (D(20), Basis.BAND, True)


MOST = "Funder: most funds' pages have no exposure figures tik can read"
MOST_SHARES = "Funder: most funds' pages have no share exposure tik can read"


def _refresh_funds(
    session: Session, without: int, of: int, no_shares: int = 0
) -> tuple[RefreshReport, list[int]]:
    """A refresh of `of` funds, the first `without` of them with no exposure figures and the next
    `no_shares` with all but the share figure."""
    numbers = [f"510000{i}" for i in range(of)]
    ids = []
    for number in numbers:
        fund = security(tase_number=number, name=f"Fund {number}", ticker="FUNDER")
        holding(session, fund, date(2025, 3, 8), "101.30")
        ids.append(fund.id)
    blocks = {fund_url(n): "" for n in numbers[:without]}
    blocks |= {fund_url(n): holdings(None) for n in numbers[without : without + no_shares]}

    def get(url: str) -> str:
        return page([{"c": "2025-03-06", "p": 101.25}], blocks.get(url))

    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report, get)
    assert not report.failed
    return report, ids


@pytest.mark.parametrize(("without", "of", "said"), [(2, 3, 1), (1, 2, 0), (1, 1, 0), (0, 2, 0)])
def test_the_command_says_when_most_funds_have_no_figures(
    session: Session, without: int, of: int, said: int
) -> None:
    """Exactly half is not most, and one fund alone has its own line."""
    report, _ = _refresh_funds(session, without, of)
    assert sum(line.startswith(MOST) for line in report.lines) == said
    assert sum(line.startswith(MOST) for line in fund_outcomes(session, report)) == said
    # Counted over everyone's funds, so not among what the job keeps.
    assert not any(line.startswith(MOST) for line in report.general)
    assert not any(n.code == "funder_most_no_exposure" for _, _, n in report.results)


@pytest.mark.parametrize(
    ("without", "no_shares", "of", "said"),
    [
        (0, 2, 3, MOST_SHARES),
        (1, 1, 3, MOST_SHARES),  # neither alone is most
        (2, 1, 3, MOST),  # said once
        (0, 1, 2, None),
        (0, 1, 1, None),
    ],
)
def test_the_command_says_when_most_funds_have_no_share_figure(
    session: Session, without: int, no_shares: int, of: int, said: str | None
) -> None:
    report, _ = _refresh_funds(session, without, of, no_shares)
    for lines in (report.lines, fund_outcomes(session, report)):
        found = [line for line in lines if line.startswith("Funder: most")]
        assert len(found) == (said is not None)
        assert said is None or found[0].startswith(said)
    assert not any(line.startswith("Funder: most") for line in report.general)
    assert not any(n.code.startswith("funder_most") for _, _, n in report.results)


@pytest.mark.parametrize(
    ("without", "no_shares", "code", "text"),
    [
        (3, 0, "funder_most_no_exposure", MOST),
        (0, 3, "funder_most_no_share_exposure", MOST_SHARES),
    ],
)
def test_most_funds_without_figures_is_decided_from_the_portfolios_own(
    session: Session, without: int, no_shares: int, code: str, text: str
) -> None:
    report, ids = _refresh_funds(session, without, 5, no_shares)
    a, b, _, good, good2 = ids
    stored = {
        "general": report.general,
        "securities": report.securities,
        "results": [
            {"security_id": i, "level": level, "code": n.code, "params": n.params, "text": str(n)}
            for i, level, n in report.results
        ],
    }
    job = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.SUCCEEDED,
              created_at=datetime.now(UTC), result_json=stored)  # fmt: skip
    session.add(job)
    session.flush()

    def shown(*mine: int) -> bool:
        out = job_out(session, job, set(mine), 1)
        found = [r for r in out.results if r.code.startswith("funder_most")]
        assert [(r.security_id, r.level, r.code) for r in found] == [(None, "warning", code)] * len(
            found
        )
        assert sum(line.startswith(text) for line in out.lines) == len(found) <= 1
        return bool(found)

    assert shown(a, b) and shown(a, b, good) and shown(*ids)
    assert not shown(a)  # another portfolio's second fund would be told of
    assert not shown(a, good, good2)  # one of its three: most only with others' funds
    assert not shown(a, good) and not shown(good) and not shown()
