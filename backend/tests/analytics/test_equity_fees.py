"""The weighted stock share on Allocation and the estimated fund fees on Costs, against
hand-computed values (invented figures). See docs/plan/09-fund-metadata.md
and docs/plan/10-analytics.md ("Costs")."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics import classification as cl
from tik.analytics.allocation import (
    Allocation,
    Holding,
    classify_holdings,
    stock_figures,
    stock_share,
)
from tik.analytics.costs import (
    FundFees,
    FundFeeState,
    account_costs,
    costs_in,
    fund_fees,
    scope_costs,
    windows,
)
from tik.analytics.flows import View
from tik.analytics.fund_metadata import FundFacts
from tik.analytics.market import Market
from tik.analytics.periods import period_return
from tik.db.enums import (
    AccountKind,
    AssetClass,
    FeeSource,
    Institution,
    PriceUnit,
    SecurityKind,
    TransactionType,
)
from tik.db.models import FundFee, FundMetadata, Security, SecurityClassification
from tik.marketdata import fund_catalog
from tik.marketdata.fund_catalog import FundEntry

from .helpers import Book

DAY = date(2025, 6, 30)


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> dict[str, FundEntry]:
    entries: dict[str, FundEntry] = {}
    monkeypatch.setattr(fund_catalog, "lookup", lambda n: entries.get(n.lstrip("0")))
    monkeypatch.setattr(fund_catalog, "as_of", lambda: {"mutual_fund": date(2026, 11, 20),
                                                        "etf": date(2026, 11, 21)})  # fmt: skip
    return entries


def sec(session: Session, number: str | None, kind: SecurityKind) -> Security:
    s = Security(tase_number=number, name=f"S{number}", currency="ILS",
                 price_unit=PriceUnit.MAJOR, kind=kind)  # fmt: skip
    session.add(s)
    session.flush()
    return s


def manual(session: Session, s: Security, **kw: object) -> None:
    session.add(FundMetadata(security_id=s.id, **kw))  # type: ignore[arg-type]
    session.flush()


# --- stock share ---


def test_weighted_stock_share_with_coverage(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    a = sec(session, "100", SecurityKind.MUTUAL_FUND)  # 60% (manual)
    lev = sec(session, "101", SecurityKind.ETF)  # 150% (manual: a leveraged fund)
    stock = sec(session, "102", SecurityKind.STOCK)  # 100, known
    coin = sec(session, None, SecurityKind.CRYPTO)  # 0, known
    money = sec(session, "103", SecurityKind.MONEY_MARKET)  # kind default 0, estimated
    unknown = sec(session, "104", SecurityKind.ETF)  # no figure
    band = sec(session, "105", SecurityKind.MUTUAL_FUND)  # band 2 -> 20, estimated
    catalog["105"] = FundEntry(number="105", kind="mutual_fund", share_band="2")
    manual(session, a, equity_exposure_pct=D(60))
    manual(session, lev, equity_exposure_pct=D(150))
    found = Allocation(DAY, "ILS", [
        Holding(1, a.id, "ILS", D(1000), D(10), D(100)),
        Holding(1, lev.id, "ILS", D(1000), D(10), D(100)),
        Holding(1, stock.id, "ILS", D(500), D(10), D(50)),
        Holding(1, coin.id, "ILS", D(500), D(1), D(500)),
        Holding(1, money.id, "ILS", D(1000), D(10), D(100)),
        Holding(1, unknown.id, "ILS", D(1000), D(10), D(100)),
        Holding(1, None, "ILS", D(500)),  # cash: 0, known
        Holding(1, None, "ILS", D(-300)),  # a loan: not exposure
        Holding(2, band.id, "ILS", D(400), D(4), D(100)),
        Holding(3, None, "ILS", D(700)),  # a pension's balance: unknown
    ])  # fmt: skip
    figures = stock_figures(found, session, {1: AccountKind.BROKERAGE, 2: AccountKind.BROKERAGE,
                                             3: AccountKind.PENSION})  # fmt: skip
    by = [None if f is None else (f.pct, f.basis, f.estimated) for f in figures]
    assert by == [
        (D(60), "manual", False), (D(150), "manual", False), (D(100), "kind", False),
        (D(0), "kind", False), (D(0), "kind", False), None, (D(0), "kind", False),
        None, (D(20), "band", True), None,
    ]  # fmt: skip
    pairs = list(zip(found.holdings, figures, strict=True))
    total = stock_share(pairs)
    # Known value: 1000+1000+500+500+1000+500+400 = 4900; stocks: 600+1500+500+0+0+0+80 = 2680.
    assert total.share == D(2680) / D(4900)
    # Exposure: the known + the unknown fund 1000 + the pension 700 (the loan is left out).
    assert total.coverage == D(4900) / D(6600)
    account_1 = stock_share([p for p in pairs if p[0].account_id == 1])
    assert account_1.share == D(2600) / D(4500) and account_1.coverage == D(4500) / D(5500)
    assert stock_share([p for p in pairs if p[0].account_id == 3]).share is None  # nothing known
    assert stock_share([]).coverage is None


def test_unknown_when_no_figure_and_leveraged_without_estimate(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    lev = sec(session, "200", SecurityKind.ETF)
    catalog["200"] = FundEntry(number="200", kind="etf", share_band="3",
                               features=("Leveraged",))  # fmt: skip
    found = Allocation(DAY, "ILS", [Holding(1, lev.id, "ILS", D(100), D(1), D(100))])
    assert stock_figures(found, session, {}) == [None]
    assert stock_share(zip(found.holdings, [None], strict=True)).share is None


def test_a_class_tag_feeds_the_stock_share(session: Session, catalog: dict[str, FundEntry]) -> None:
    stocks_tag = sec(session, "300", SecurityKind.ETF)
    bonds_tag = sec(session, "301", SecurityKind.MUTUAL_FUND)
    both = sec(session, "302", SecurityKind.ETF)  # a tag beats a manual percent
    open_tag = sec(session, "303", SecurityKind.ETF)  # a tag without a class: not set
    manual(session, both, equity_exposure_pct=D(70))
    now = datetime.now(UTC)
    session.add_all([
        SecurityClassification(security_id=stocks_tag.id, asset_class=AssetClass.STOCKS,
                               updated_at=now),
        SecurityClassification(security_id=bonds_tag.id, asset_class=AssetClass.BONDS,
                               updated_at=now),
        SecurityClassification(security_id=both.id, asset_class=AssetClass.REAL_ESTATE,
                               updated_at=now),
        SecurityClassification(security_id=open_tag.id, region=cl.Region.EUROPE, updated_at=now),
    ])  # fmt: skip
    session.flush()
    found = Allocation(DAY, "ILS", [Holding(1, s.id, "ILS", D(100), D(1), D(100))
                                    for s in (stocks_tag, bonds_tag, both, open_tag)])  # fmt: skip
    figures = stock_figures(found, session, {})
    assert [None if f is None else (f.pct, f.basis, f.estimated) for f in figures] == [
        (D(100), "manual", False),
        (D(0), "manual", False),
        (D(0), "manual", False),
        None,
    ]
    # An unclassified tag (not offered by the API) is unknown.
    row = session.get(SecurityClassification, stocks_tag.id)
    assert row is not None
    row.asset_class = AssetClass.UNCLASSIFIED
    assert stock_figures(found, session, {})[0] is None


def test_a_money_market_fund_is_zero_stocks_whatever_a_figure_says(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    money = sec(session, "400", SecurityKind.MONEY_MARKET)
    manual(session, money, equity_exposure_pct=D(10))
    found = Allocation(DAY, "ILS", [Holding(1, money.id, "ILS", D(100), D(1), D(100))])
    assert [(f.pct, f.basis) for f in stock_figures(found, session, {}) if f] == [(D(0), "kind")]
    (c,) = classify_holdings(found, session, {}, {})
    assert c is not None and c.parts == {AssetClass.MONEY_MARKET: D(100)}


def test_a_bond_is_zero_stocks_and_all_bonds(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    bond = sec(session, "420", SecurityKind.BOND)
    found = Allocation(DAY, "ILS", [Holding(1, bond.id, "ILS", D(100), D(1), D(100))])
    assert [(f.pct, f.basis) for f in stock_figures(found, session, {}) if f] == [(D(0), "kind")]
    (c,) = classify_holdings(found, session, {}, {})
    assert c is not None and c.parts == {AssetClass.BONDS: D(100)}


@pytest.mark.parametrize("cls", [AssetClass.REAL_ESTATE, AssetClass.COMMODITIES, AssetClass.CASH])
def test_other_class_tags_are_zero_stocks(session: Session, catalog: dict[str, FundEntry],
                                          cls: AssetClass) -> None:  # fmt: skip
    s = sec(session, "410", SecurityKind.ETF)
    session.add(SecurityClassification(security_id=s.id, asset_class=cls,
                                       updated_at=datetime.now(UTC)))  # fmt: skip
    session.flush()
    found = Allocation(DAY, "ILS", [Holding(1, s.id, "ILS", D(100), D(1), D(100))])
    (f,) = stock_figures(found, session, {})
    assert f is not None and (f.pct, f.basis) == (D(0), "manual")


def test_classes_agree_with_the_stock_figures_and_add_up_to_the_exposure(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    a = sec(session, "100", SecurityKind.MUTUAL_FUND)  # 60% (manual): the rest unknown
    lev = sec(session, "101", SecurityKind.ETF)  # 150%: a negative leverage line
    stock = sec(session, "102", SecurityKind.STOCK)
    coin = sec(session, None, SecurityKind.CRYPTO)
    money = sec(session, "103", SecurityKind.MONEY_MARKET)
    unknown = sec(session, "104", SecurityKind.ETF)
    band = sec(session, "105", SecurityKind.MUTUAL_FUND)  # band 2: 20% stocks (estimated)
    shares = sec(session, "106", SecurityKind.MUTUAL_FUND)  # a shares fund at 85%
    tagged = sec(session, "107", SecurityKind.ETF)  # tagged bonds
    catalog["105"] = FundEntry(number="105", kind="mutual_fund", share_band="2")
    catalog["106"] = FundEntry(number="106", kind="mutual_fund", share_band="4",
                               class_major="Israeli Shares", class_main="Stocks, General",
                               manager="Sigma")  # fmt: skip
    manual(session, a, equity_exposure_pct=D(60))
    manual(session, lev, equity_exposure_pct=D(150))
    session.add(SecurityClassification(security_id=tagged.id, asset_class=AssetClass.BONDS,
                                       updated_at=datetime.now(UTC)))  # fmt: skip
    session.flush()
    found = Allocation(DAY, "ILS", [
        Holding(1, a.id, "ILS", D("1000.01"), D(10), D(100)),
        Holding(1, lev.id, "ILS", D(1000), D(10), D(100)),
        Holding(1, stock.id, "ILS", D(500), D(10), D(50)),
        Holding(1, coin.id, "ILS", D(500), D(1), D(500)),
        Holding(1, money.id, "ILS", D(1000), D(10), D(100)),
        Holding(1, unknown.id, "ILS", D(1000), D(10), D(100)),
        Holding(1, None, "ILS", D(500)),
        Holding(1, None, "ILS", D(-300)),  # a loan: not exposure
        Holding(2, band.id, "ILS", D(400), D(4), D(100)),
        Holding(2, shares.id, "ILS", D("333.33"), D(4), D(100)),
        Holding(2, tagged.id, "ILS", D(200), D(2), D(100)),
        Holding(3, None, "ILS", D(700)),  # a pension's balance: unclassified
    ])  # fmt: skip
    kinds = {1: AccountKind.BROKERAGE, 2: AccountKind.BROKERAGE, 3: AccountKind.PENSION}
    figures = stock_figures(found, session, kinds)
    classified = classify_holdings(found, session, kinds, {3: Institution.PHOENIX})
    assert classified[7] is None  # the loan
    for h, f, c in zip(found.holdings, figures, classified, strict=True):
        if c is None:
            continue
        assert sum(c.parts.values()) == c.value
        if f is not None:  # the stocks part is exactly value x stock figure
            assert c.parts.get(AssetClass.STOCKS, D(0)) == h.value * f.pct / 100
    held = [c for c in classified if c is not None]
    agg = cl.aggregate(held)
    assert agg.exposure == found.exposure
    for total in (agg.by_class, agg.by_region, agg.by_style, agg.by_manager):
        assert sum((x.value for x in total), D(0)) == found.exposure
    assert next(x for x in agg.by_class if x.key == "leverage").value == D(-500)
    sigma = next(c for c in held if c.manager.name == "Sigma")
    assert sigma.parts == {AssetClass.STOCKS: D("333.33") * D("0.85"),
                           AssetClass.UNCLASSIFIED: D("333.33") * D("0.15")}  # fmt: skip
    pension = classified[-1]
    assert pension is not None and pension.manager.institution is Institution.PHOENIX


# --- fund fees ---


def book_with(session: Session, kind: SecurityKind, number: str, price: str = "100"
              ) -> tuple[Book, Security]:  # fmt: skip
    b = Book(session)
    s = b.security(number, {date(2024, 12, 31): D(price), date(2025, 1, 1): D(price),
                            date(2025, 1, 31): D(price)})  # fmt: skip
    s.kind = kind
    session.flush()
    return b, s


def month(b: Book) -> object:
    return windows(b.loaded(), date(2025, 1, 1), date(2025, 1, 31))


def near(a: D | None, b: D) -> bool:
    return a is not None and abs(a - b) < D("1e-9")


def test_mutual_fund_fee_is_management_plus_trustee_per_day(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    b, s = book_with(session, SecurityKind.MUTUAL_FUND, "300")
    catalog["300"] = FundEntry(number="300", kind="mutual_fund", management_fee=D("1.0"),
                               trustee_fee=D("0.2"))  # fmt: skip
    b.add(b.account, s, date(2025, 1, 1), TransactionType.BUY, "10", "-1000")
    b.add(b.account, s, date(2025, 1, 11), TransactionType.BUY, "10", "-1000")
    found = costs_in(month(b), Market(session, b.portfolio.id))  # type: ignore[arg-type]
    assert found is not None
    # 10 days at 1,000 and 21 days at 2,000, at 1.2% a year over 365.
    assert near(found.fund_fees, D(52000) * D("0.012") / 365)
    assert found.fund_fees_missing == frozenset()
    assert found.paid == 0  # nothing was paid: the total is the fund fees
    assert near(found.total, D(52000) * D("0.012") / 365)


def test_tase_etf_management_fee_and_manual_ter(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    b, etf = book_with(session, SecurityKind.ETF, "301")
    catalog["301"] = FundEntry(number="301", kind="etf", management_fee=D("0.4"))
    foreign = b.security("302", {date(2025, 1, 1): D(50), date(2025, 1, 31): D(50)})
    manual(session, foreign, ter_pct=D("0.25"))
    b.add(b.account, etf, date(2025, 1, 1), TransactionType.BUY, "10", "-1000")
    b.add(b.account, foreign, date(2025, 1, 1), TransactionType.BUY, "20", "-1000")
    found = costs_in(month(b), Market(session, b.portfolio.id))  # type: ignore[arg-type]
    assert found is not None
    # 31 days: 1,000 at 0.4% and 1,000 at 0.25%.
    assert near(found.fund_fees, D(31) * D(1000) * D("0.0065") / 365)


def test_maya_history_then_the_tase_figure_after_it(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    b, s = book_with(session, SecurityKind.MUTUAL_FUND, "303")
    catalog["303"] = FundEntry(number="303", kind="mutual_fund", management_fee=D("1.0"),
                               trustee_fee=D("0.2"))  # fmt: skip
    session.add(FundFee(security_id=s.id, date_from=date(2025, 1, 1), date_to=date(2025, 1, 15),
                        source=FeeSource.MAYA_FILE, mgmt_fee_pct=D("1.0"),
                        trustee_fee_pct=D("0.5")))  # fmt: skip
    session.flush()
    b.add(b.account, s, date(2025, 1, 1), TransactionType.BUY, "10", "-1000")
    found = costs_in(month(b), Market(session, b.portfolio.id))  # type: ignore[arg-type]
    assert found is not None
    # 15 days at 1.5% (Maya), 16 days at 1.2% (the TASE list), on 1,000.
    assert near(found.fund_fees, (15 * D("0.015") + 16 * D("0.012")) * 1000 / 365)


def test_fund_without_a_fee_is_named_never_zero(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    b, s = book_with(session, SecurityKind.ETF, "304")  # no catalog entry, no manual fee
    priced = b.security("305", {date(2025, 1, 1): D(100), date(2025, 1, 31): D(100)})
    manual(session, priced, mgmt_fee_pct=D(1))
    b.add(b.account, s, date(2025, 1, 1), TransactionType.BUY, "10", "-1000")
    b.add(b.account, priced, date(2025, 1, 1), TransactionType.BUY, "10", "-1000")
    found = costs_in(month(b), Market(session, b.portfolio.id))  # type: ignore[arg-type]
    assert found is not None
    assert near(found.fund_fees, D(31) * 1000 * D("0.01") / 365)  # only the one with a fee
    assert found.fund_fees_missing == frozenset({s.id})


def arrives_unvalued_until_the_20th(b: Book, s: Security) -> None:
    """10 units of `s` arrive on 1 January with no cost, quoted in euros, which have a rate only
    from the 20th: a day before it can't be valued (its first price, held back, has no rate:
    old#444)."""
    from tik.db.enums import FxSource
    from tik.db.models import FxRate, Price

    s.currency = "EUR"
    for price in b.session.query(Price).filter_by(security_id=s.id):
        price.currency = "EUR"
    for day in (date(2025, 1, 20), date(2025, 1, 31)):
        b.session.add(FxRate(currency="EUR", date=day, source=FxSource.BOI, rate_to_ils=D(1)))
    b.add(b.account, s, date(2025, 1, 1), TransactionType.SECURITY_TRANSFER_IN, "10", "0")


def test_unpriced_days_are_left_out_not_the_whole_period(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    b = Book(session)
    s = b.security("306", {date(2025, 1, 20): D(100)})  # nothing before the 20th
    manual(session, s, mgmt_fee_pct=D(1))
    arrives_unvalued_until_the_20th(b, s)
    found = costs_in(month(b), Market(session, b.portfolio.id))  # type: ignore[arg-type]
    assert found is not None and found.fund_fees_state is FundFeeState.MINIMUM
    # The 20th to the 31st, 12 days of 1,000 at 1%: the first 19 days can't be valued.
    assert near(found.fund_fees, 12 * D(1000) * D("0.01") / 365)
    assert found.fund_fees_unvalued == frozenset({s.id}) and found.minimum


def test_fund_fees_by_year_pace_and_returns_unchanged(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    b, s = book_with(session, SecurityKind.ETF, "307")
    b.add(b.account, s, date(2025, 1, 1), TransactionType.BUY, "10", "-1000", "5")
    market, loaded = Market(session, b.portfolio.id), b.loaded()
    before = period_return(loaded, market, date(2025, 1, 1), date(2025, 1, 31), "ILS",
                           View.GROSS_OF_FEES)  # fmt: skip
    manual(session, s, ter_pct=D("0.5"))
    facts = FundFacts(session)
    *_, year = account_costs(loaded[0], market, date(2025, 1, 31), "ILS", facts)
    fees = D(31) * 1000 * D("0.005") / 365
    assert near(year.fund_fees, fees) and year.paid == 5  # the commission alone
    assert near(year.total, 5 + fees)
    assert year.average_value is not None and year.share is not None
    assert year.share == pytest.approx(float((5 + fees) / year.average_value))
    scope = scope_costs(loaded, market, date(2025, 1, 1), date(2025, 1, 31), facts=facts)
    assert scope is not None and near(scope.fund_fees, fees)
    pace = scope.pace()
    assert pace is not None and near(pace, (5 + fees) * 365 / 31)
    after = period_return(loaded, market, date(2025, 1, 1), date(2025, 1, 31), "ILS",
                          View.GROSS_OF_FEES)  # fmt: skip
    assert before == after  # fund fees never enter the returns


# --- fix round: speed, missing funds, quiet valuation ---


def test_fund_fees_roll_positions_once_not_per_day(session: Session) -> None:
    """5,000 rows over two years with a fund held: well under a second (position() per
    transaction day rebuilt the whole history each time)."""
    import time
    from datetime import timedelta

    class Flat(Market):
        def value(self, security_id: int, quantity: D, day: date, to: str) -> D:
            return quantity * 100

    b = Book(session)
    s = b.security("400", {date(2024, 1, 1): D(100)})
    manual(session, s, ter_pct=D(1))
    for i in range(5000):
        day = date(2024, 1, 1) + timedelta(days=i % 700)
        b.add(b.account, s, day, TransactionType.BUY, "1", f"-{i + 1}", flush=False)
    session.flush()
    parts = windows(b.loaded(), date(2024, 1, 1), date(2025, 12, 31))
    started = time.perf_counter()
    found = fund_fees(parts, Flat(session, b.portfolio.id), FundFacts(session))
    assert time.perf_counter() - started < 1.0
    assert found.amount > 0 and found.state is FundFeeState.FULL


def test_account_without_funds_is_skipped(session: Session) -> None:
    b = Book(session)
    stock = sec(session, "401", SecurityKind.STOCK)
    stock.currency = "ILS"
    b.add(b.account, stock, date(2025, 1, 1), TransactionType.BUY, "10", "-100")
    found = fund_fees(windows(b.loaded(), date(2025, 1, 1), date(2025, 1, 31)),
                      Market(session, b.portfolio.id), FundFacts(session))  # fmt: skip
    assert found == FundFees(D(0), FundFeeState.NONE, frozenset(), frozenset())


def test_a_bond_has_no_fund_fee_and_is_never_missing_one(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    b, s = book_with(session, SecurityKind.BOND, "306")  # no fee anywhere: not a fund
    b.add(b.account, s, date(2025, 1, 1), TransactionType.BUY, "10", "-1000")
    found = fund_fees(month(b), Market(session, b.portfolio.id), FundFacts(session))  # type: ignore[arg-type]
    assert found == FundFees(D(0), FundFeeState.NONE, frozenset(), frozenset())


def test_unvalued_day_keeps_the_funds_without_a_fee(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    b = Book(session)
    priced_late = b.security("402", {date(2025, 1, 20): D(100)})
    manual(session, priced_late, mgmt_fee_pct=D(1))
    nofee = b.security("403", {date(2025, 1, 1): D(100)})
    arrives_unvalued_until_the_20th(b, priced_late)
    b.add(b.account, nofee, date(2025, 1, 1), TransactionType.BUY, "10", "-1000")
    found = costs_in(month(b), Market(session, b.portfolio.id))  # type: ignore[arg-type]
    assert found is not None and found.fund_fees_state is FundFeeState.MINIMUM
    assert found.fund_fees_missing == frozenset({nofee.id})
    assert found.fund_fees_unvalued == frozenset({priced_late.id})


def test_fee_valuation_leaves_the_approximate_prices_alone(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    b, s = book_with(session, SecurityKind.ETF, "404")  # priced 1 Jan and 31 Jan only
    manual(session, s, ter_pct=D(1))
    b.add(b.account, s, date(2025, 1, 1), TransactionType.BUY, "10", "-1000")
    market = Market(session, b.portfolio.id)
    found = costs_in(month(b), market)  # type: ignore[arg-type]
    assert found is not None and found.fund_fees is not None and found.fund_fees > 0
    assert market.approximate == set() and market.approximate_values() == []
    market.quote(s.id, date(2025, 1, 15))  # an ordinary valuation still records it
    assert market.approximate


def test_the_share_needs_an_average_value() -> None:
    from tik.analytics.costs import YearCosts

    row = YearCosts(date(2025, 1, 1), date(2025, 12, 31), D(1), D(0), D(0), D(2), year=2025)
    assert row.total == 3 and row.share is None
    row.average_value = D(300)
    assert row.share == pytest.approx(0.01)


def test_unknown_security_has_no_stock_figure(session: Session) -> None:
    found = Allocation(DAY, "ILS", [Holding(1, 99999, "ILS", D(10), D(1), D(10))])
    assert stock_figures(found, session, {}) == [None]
