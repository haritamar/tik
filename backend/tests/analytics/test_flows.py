"""External flows, values and returns on synthetic imports, against hand-computed values.

Otsar (outside cash model), from make_synthetic, T = 01/01/2025, nothing held before:
  05/01 BUY 100 ETF          -1,505.00 (1,500 + 5 commission)
  10/01 BUY 50 MMF           -6,000.00
  03/02 SELL 20 MMF          +2,407.66 (2,420 - 12.34 tax)
  31/03 custody fee              -8.78 (7.50 + 1.28 tax)
  15/04 transfer out 40 ETF   +622.41 and -25.00 fee: 40 x 15.560253577702, between the buy at
                              15.00 (05/01) and the report's 16.00 (30/06), 100 of 176 days:
                              15 x (16/15)^(100/176). Not the transfer's own 15.50 (old#405)
  15/04 transfer fee            -10.00
  30/06 custody fee              -7.50
  30/06 closing: 60 ETF x 16.00 + 30 MMF x 122.00 (holdings report) = 4,620.00
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.flows import AnalyticsError, Flow, View, external_flows
from tik.analytics.market import Market, MarketError
from tik.analytics.returns import deflate, real_xirr, xirr
from tik.db.enums import (
    AccountKind,
    CashModel,
    FxSource,
    ImportStatus,
    Institution,
    PriceSource,
    PriceUnit,
    ReportKind,
    TransactionType,
)
from tik.db.models import Account, FxRate, Import, Portfolio, Price, Security, Transaction
from tik.ingest.staging import ImportService
from tik.reconcile.transfers import confirm_pair

from ..synthetic import make_synthetic as ms
from .helpers import JUNE_30, REMAP, YEAR, add_cpi, load


def amounts(flows: list[Flow]) -> list[tuple[date, D, str]]:
    return [(f.day, f.amount, f.kind) for f in flows]


def d(day: int, month: int) -> date:
    return date(2025, month, day)


ETF_15_04 = D("15.560253577702")  # see the top: estimated, not the transfer's own price
ETF_16_04 = D("15.565960508961")  # a day later: 15 x (16/15)^(101/176)
MOVED = 40 * ETF_15_04

OTSAR_NET = [
    (d(1, 1), D(0), "opening"),
    (d(5, 1), D("-1505"), "BUY"),
    (d(10, 1), D("-6000"), "BUY"),
    (d(3, 2), D("2407.66"), "SELL"),
    (d(31, 3), D("-8.78"), "FEE_CUSTODY"),
    (d(15, 4), MOVED, "SECURITY_TRANSFER_OUT"),
    (d(15, 4), D("-25"), "SECURITY_TRANSFER_OUT"),
    (d(15, 4), D("-10"), "FEE_OTHER"),
    (d(30, 6), D("-7.5"), "FEE_CUSTODY"),
    (d(30, 6), D("4620"), "closing"),
]


def test_outside_account_flows(session: Session, otsar: Account) -> None:
    flows = external_flows(session, Market(session, otsar.portfolio_id), otsar, date.min, JUNE_30)
    assert amounts(flows) == OTSAR_NET


def test_views(session: Session, otsar: Account) -> None:
    market = Market(session, otsar.portfolio_id)
    pre_tax = external_flows(session, market, otsar, date.min, JUNE_30, view=View.PRE_TAX)
    extra = [x for x in amounts(pre_tax) if x not in OTSAR_NET]
    assert extra == [(d(3, 2), D("12.34"), "SELL"), (d(31, 3), D("1.28"), "FEE_CUSTODY")]
    gross = external_flows(session, market, otsar, date.min, JUNE_30, view=View.GROSS_OF_FEES)
    extra = [x for x in amounts(gross) if x not in OTSAR_NET]
    assert extra == [
        (d(5, 1), D(5), "BUY"),
        (d(31, 3), D("7.5"), "FEE_CUSTODY"),  # the fee, not its tax, and not counted twice
        (d(15, 4), D(25), "SECURITY_TRANSFER_OUT"),
        (d(15, 4), D(10), "FEE_OTHER"),
        (d(30, 6), D("7.5"), "FEE_CUSTODY"),
    ]


def test_a_later_start_values_the_opening(session: Session, otsar: Account) -> None:
    market = Market(session, otsar.portfolio_id)
    flows = external_flows(session, market, otsar, d(10, 1), JUNE_30)
    # Held at the start of 10/01: 100 ETF, at 09/01's price: its trade 4 days earlier (15.00).
    assert flows[0] == Flow(d(10, 1), D(-1500), "opening", otsar.id)
    assert flows[1:] == external_flows(session, market, otsar, date.min, JUNE_30)[2:]
    assert market.approximate  # a trade price stood in
    # Far from any trade or report, between two of them: an estimate, and labelled as one.
    external_flows(session, market, otsar, d(1, 3), JUNE_30)
    assert any("(estimated between " in label for label in market.approximate)
    values = market.approximate_values()
    assert values == sorted(values, key=lambda v: (v.name, v.kind))
    assert {(v.what, v.kind) for v in values} <= {("price", "estimated"), ("price", "trade"),
                                                  ("rate", "fx_fallback")}  # fmt: skip
    assert all(v.days >= 1 and v.first <= v.last for v in values)
    estimated = [v for v in values if v.kind == "estimated"]
    assert estimated and all("(" in v.name for v in estimated)  # named with its number


def test_inside_account_flows(session: Session, svc: ImportService) -> None:
    spark = load(svc, "s.xlsx", ms.spark_transactions_xlsx(), kind=AccountKind.HISHTALMUT,
                 period=YEAR, mappings=REMAP)  # fmt: skip
    load(svc, "sh.xlsx", ms.spark_holdings_xlsx(), account_id=spark.id, as_of=JUNE_30)
    flows = external_flows(session, Market(session, spark.portfolio_id), spark, date.min, JUNE_30)
    cash = D(5000) - D("3704.50") - D(8) - D("7.90") - D(3) + D(1) - D(500)
    assert amounts(flows) == [
        (d(1, 1), D(0), "opening"),
        (d(2, 1), D(-5000), "CASH_DEPOSIT"),
        (d(1, 4), D(500), "CASH_WITHDRAWAL"),
        (d(30, 6), 30 * D(125) + cash, "closing"),  # fund at the report price, plus cash
    ]


def test_usd_and_missing_rates(session: Session, otsar: Account) -> None:
    market = Market(session, otsar.portfolio_id)
    with pytest.raises(MarketError, match="no USD exchange rate at all"):
        external_flows(session, market, otsar, date.min, JUNE_30, currency="USD")
    for day in (d(1, 1), d(5, 1), d(10, 1), d(3, 2), d(31, 3), d(15, 4), d(30, 6)):
        session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=D(4)))
    session.flush()
    usd = external_flows(
        session, Market(session, otsar.portfolio_id), otsar, date.min, JUNE_30, currency="USD"
    )
    assert [f.amount for f in usd] == [a / 4 for _, a, _ in OTSAR_NET]


def test_real_returns_deflate_each_flow(session: Session, otsar: Account) -> None:
    add_cpi(session)
    market = Market(session, otsar.portfolio_id)
    flows = external_flows(session, market, otsar, date.min, JUNE_30)
    real = deflate(flows, market, JUNE_30)
    # Known index: 30/06 -> May (102.0); 05/01 -> Nov (100.0); 03/02 -> Dec (100.2).
    assert real[1].amount == D("-1505") * D("102.0") / D("100.0")
    assert real[3].amount == D("2407.66") * D("102.0") / D("100.2")
    assert real[-1].amount == D(4620)  # the end's own shekels
    assert real_xirr(flows, market, JUNE_30) == xirr(real)
    nominal, deflated = xirr(flows), xirr(real)
    assert nominal.rate is not None and deflated.rate is not None
    assert deflated.rate < nominal.rate  # prices rose, so the real return is lower
    # Real XIRR carries its total too, and it trails the nominal one.
    assert deflated.cumulative is not None and nominal.cumulative is not None
    assert deflated.cumulative < nominal.cumulative


def test_xirr_known_values() -> None:
    year = [Flow(date(2023, 1, 1), D(-1000), "opening", 1),
            Flow(date(2024, 1, 1), D(1100), "closing", 1)]  # fmt: skip
    r = xirr(year)
    assert r.annualized and r.days == 365 and r.rate == pytest.approx(0.10)
    half = [Flow(date(2023, 1, 1), D(-1000), "opening", 1),
            Flow(date(2023, 7, 2), D(1050), "closing", 1)]  # fmt: skip
    r = xirr(half)
    assert not r.annualized and r.rate == pytest.approx(0.05)  # cumulative, not annualized
    assert r.cumulative == r.rate
    two = [Flow(date(2023, 1, 1), D(-1000), "opening", 1),
           Flow(date(2025, 1, 1), D(1210), "closing", 1)]  # fmt: skip
    r = xirr(two)  # 731 days: 10% a year, 21% in total
    assert r.annualized and r.rate is not None and r.cumulative is not None
    assert r.cumulative == pytest.approx(0.21, abs=1e-3)
    assert r.cumulative == pytest.approx((1 + r.rate) ** (731 / 365) - 1)
    assert xirr([]).rate is None
    assert xirr([]).cumulative is None
    assert xirr([Flow(date(2023, 1, 1), D(-1), "opening", 1)]).rate is None  # money only in
    same_day = [Flow(date(2023, 1, 1), D(-1), "opening", 1),
                Flow(date(2023, 1, 1), D(1), "closing", 1)]  # fmt: skip
    assert xirr(same_day).rate is None and xirr(same_day).cumulative is None


def bare_account(session: Session, portfolio_id: int, name: str) -> Account:
    """An account with one committed import window and no holdings report (health: warning)."""
    account = Account(portfolio_id=portfolio_id, institution=Institution.OTSAR, display_name=name,
                      account_kind=AccountKind.BANK_SECURITIES, cash_model=CashModel.OUTSIDE,
                      base_currency="ILS")  # fmt: skip
    session.add(account)
    session.flush()
    session.add(Import(portfolio_id=portfolio_id, account_id=account.id, file_name=name,
                       file_sha256="1" * 64, raw_path="x", imported_at=datetime.now(UTC),
                       status=ImportStatus.COMMITTED, report_kind=ReportKind.TRANSACTIONS,
                       period_from=YEAR[0], period_to=YEAR[1]))  # fmt: skip
    session.flush()
    return account


def test_portfolio_total_cancels_confirmed_transfers(session: Session, otsar: Account) -> None:
    other = bare_account(session, otsar.portfolio_id, "Other")
    out = session.scalars(select(Transaction).where(
        Transaction.type == TransactionType.SECURITY_TRANSFER_OUT)).one()  # fmt: skip
    imp_id = session.scalars(select(Import.id).where(Import.account_id == other.id)).one()
    inn = Transaction(account_id=other.id, import_id=imp_id, security_id=out.security_id,
                      fingerprint="in", value_date=d(15, 4),
                      type=TransactionType.SECURITY_TRANSFER_IN, raw_action="x", quantity=D(40),
                      currency="ILS", amount_ccy=D(0), raw_json={})  # fmt: skip
    session.add(inn)
    session.flush()
    portfolio = session.get(Portfolio, otsar.portfolio_id)
    assert portfolio is not None
    market = Market(session, portfolio.id)
    unpaired = external_flows(session, market, portfolio, date.min, JUNE_30)
    assert (d(15, 4), -MOVED, "SECURITY_TRANSFER_IN") in amounts(unpaired)
    confirm_pair(session, otsar.portfolio_id, out.id, inn.id)
    paired = amounts(external_flows(session, market, portfolio, date.min, JUNE_30))
    assert not [x for x in paired if x[2].startswith("SECURITY_TRANSFER") and abs(x[1]) == MOVED]
    assert (d(15, 4), D(-25), "SECURITY_TRANSFER_OUT") in paired  # the fee still left checking
    assert (d(30, 6), D(640), "closing") in paired  # 40 ETF x 16.00 in the other account
    # A re-import that changes one side breaks the pair: both sides are flows again.
    inn.quantity = D(30)
    session.flush()
    changed = amounts(
        external_flows(session, Market(session, portfolio.id), portfolio, date.min, JUNE_30)
    )
    assert (d(15, 4), MOVED, "SECURITY_TRANSFER_OUT") in changed
    assert (d(15, 4), -30 * ETF_15_04, "SECURITY_TRANSFER_IN") in changed
    # Sides on different days: the units are in neither account in between, so both stay
    # flows at market value instead of a loss on one day and a gain on the other.
    inn.quantity, inn.value_date = D(40), d(16, 4)
    session.flush()
    apart = amounts(
        external_flows(session, Market(session, portfolio.id), portfolio, date.min, JUNE_30)
    )
    assert (d(15, 4), MOVED, "SECURITY_TRANSFER_OUT") in apart
    assert (d(16, 4), -40 * ETF_16_04, "SECURITY_TRANSFER_IN") in apart
    # A range that leaves one side out keeps the other side's value.
    session.add(Price(security_id=mmf_id(session), date=d(15, 4), source=PriceSource.MANUAL,
                      close=D(12100), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    session.flush()
    early = amounts(
        external_flows(session, Market(session, portfolio.id), portfolio, date.min, d(15, 4))
    )
    assert (d(15, 4), MOVED, "SECURITY_TRANSFER_OUT") in early


def mmf_id(session: Session) -> int:
    found = session.scalar(select(Security.id).where(Security.tase_number == ms.MMF[0]))
    assert found is not None
    return found


def test_incomplete_accounts_refuse(session: Session, svc: ImportService) -> None:
    spark = load(svc, "s.xlsx", ms.spark_transactions_xlsx(), kind=AccountKind.HISHTALMUT,
                 period=YEAR, mappings=REMAP)  # fmt: skip
    load(svc, "sh.xlsx", ms.spark_holdings_xlsx(), account_id=spark.id, as_of=JUNE_30)
    load(svc, "early.xlsx", ms.spark_holdings_xlsx(share=D(80)), account_id=spark.id,
         as_of=date(2025, 1, 3))  # a report the transactions don't reproduce  # fmt: skip
    with pytest.raises(AnalyticsError, match="isn't complete"):
        external_flows(session, Market(session, spark.portfolio_id), spark, date.min, JUNE_30)


def test_spark_gross_of_fees(session: Session, svc: ImportService) -> None:
    spark = load(svc, "s.xlsx", ms.spark_transactions_xlsx(), kind=AccountKind.HISHTALMUT,
                 period=YEAR, mappings=REMAP)  # fmt: skip
    load(svc, "sh.xlsx", ms.spark_holdings_xlsx(), account_id=spark.id, as_of=JUNE_30)
    market = Market(session, spark.portfolio_id)
    net = external_flows(session, market, spark, date.min, JUNE_30)
    gross = external_flows(session, market, spark, date.min, JUNE_30, view=View.GROSS_OF_FEES)
    # Inside: fees are internal, so gross adds them as money back to the portfolio: the buy's
    # 2.50 commission and the fee rows (8 + 7.90 + 3, and the +1 adjustment as -1).
    assert sum(f.amount for f in gross) - sum(f.amount for f in net) == D("2.5") + D(8) + D(
        "7.9"
    ) + D(3) - D(1)


def test_a_tax_row_is_the_tax_itself(session: Session, otsar: Account) -> None:
    """Even if a parser also fills its tax column, the tax isn't added back twice."""
    imp_id = session.scalars(select(Import.id).where(Import.account_id == otsar.id)).first()
    tax = Transaction(account_id=otsar.id, import_id=imp_id, fingerprint="tax", value_date=d(2, 5),
                      type=TransactionType.TAX, raw_action="x", currency="ILS",
                      amount_ccy=D(-100), tax_il=D(100), raw_json={})  # fmt: skip
    session.add(tax)
    session.flush()
    pre = external_flows(
        session, Market(session, otsar.portfolio_id), otsar, date.min, JUNE_30, view=View.PRE_TAX
    )
    assert [x for x in amounts(pre) if x[0] == d(2, 5)] == [
        (d(2, 5), D(-100), "TAX"),  # outside: the tax left checking
        (d(2, 5), D(100), "TAX"),  # pre-tax: added back once
    ]
