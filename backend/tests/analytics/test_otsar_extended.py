"""The extended Otsar export (USD rows, income, exchanges) imported with its holdings report:
positions reconcile, and the flows are the money that crossed the boundary (hand-computed)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.flows import AccountData, View, external_flows, load_scope, positions_at
from tik.analytics.market import Market, MarketError
from tik.analytics.periods import period_return
from tik.db.enums import FxSource, PriceSource, PriceUnit, TransactionType
from tik.db.models import Account, FxRate, Price, Security, Transaction
from tik.ingest.staging import ImportService
from tik.reconcile.transfers import transfer_questions

from ..synthetic import make_synthetic as ms
from .helpers import JUNE_30, Book, load
from .test_flows import amounts, d

USD_RATE = D(4)


@pytest.fixture
def extended(svc: ImportService, session: Session) -> Account:
    account = load(svc, "o.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS_EXTENDED))
    load(svc, "oh.xlsx", ms.otsar_holdings_xlsx(), account_id=account.id)
    for day in sorted({t.day for t in ms.OTSAR_TXS_EXTRA if t.currency == "USD"}):
        session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=USD_RATE))
    session.flush()
    return account


def test_positions_reconcile_with_the_holdings_report(session: Session, extended: Account) -> None:
    health = AccountData.load(session, extended).health
    assert health.status == "ok", [m.text for m in health.messages]
    by_number = {
        s.tase_number: q
        for s_id, q in positions_at(session, extended, JUNE_30).quantities.items()
        if (s := session.get(Security, s_id)) is not None
    }
    assert by_number == {ms.ETF[0]: D(60), ms.MMF[0]: D(30)}
    # The exchange moved units between two securities on its day (positions are never a flow).
    exchanged = {
        s.tase_number: q
        for s_id, q in positions_at(session, extended, d(12, 5)).quantities.items()
        if (s := session.get(Security, s_id)) is not None
    }
    assert exchanged[ms.EX_B[0]] == D(10) and ms.EX_A[0] not in exchanged


def test_exchange_is_no_flow_and_raises_no_question(session: Session, extended: Account) -> None:
    flows = external_flows(
        session, Market(session, extended.portfolio_id), extended, date.min, JUNE_30
    )
    day = [(a, k) for x, a, k in amounts(flows) if x == d(12, 5)]
    assert day == [(D(-3), "INTERNAL_TRANSFER")]  # only the giver's fees, paid from checking
    exchange = session.scalars(
        select(Transaction).where(Transaction.type == TransactionType.INTERNAL_TRANSFER)
    ).all()
    assert len(exchange) == 2 and all(t.transfer_ref is None for t in exchange)
    questions = transfer_questions(session, extended.portfolio_id)
    # The only open question is the transfer out of ETF units the base fixture has.
    assert not (questions.pairs or questions.arrivals or questions.cash_pairs)
    assert [(u.quantity, u.value_date) for u in questions.unmatched] == [("40", d(15, 4))]


EXPECTED_NET = [
    (d(1, 1), D(0), "opening"),
    (d(5, 1), D("-1505"), "BUY"),
    (d(10, 1), D("-6000"), "BUY"),
    (d(3, 2), D("2407.66"), "SELL"),
    (d(10, 3), D("-500"), "BUY"),  # EX_A
    (d(20, 3), D("-200"), "BUY"),  # EX_C
    (d(31, 3), D("-8.78"), "FEE_CUSTODY"),
    # 40 x 15 x (16/15)^(100/176): between the buy and the report, not the transfer's price
    (d(15, 4), 40 * D("15.560253577702"), "SECURITY_TRANSFER_OUT"),
    (d(15, 4), D("-25"), "SECURITY_TRANSFER_OUT"),
    (d(15, 4), D("-10"), "FEE_OTHER"),
    (d(20, 4), D("-3200"), "BUY"),  # 800 USD
    (d(22, 4), D("-3930"), "BUY"),  # 982.50 USD
    (d(24, 4), D("-10000"), "BUY"),
    (d(2, 5), D("36"), "DIVIDEND"),  # 12 - 3 withheld = 9 USD
    (d(2, 5), D("6"), "TAX_REFUND"),  # 1.50 USD
    (d(2, 5), D("0"), "TAX_REFUND"),  # a refund of 0
    (d(10, 5), D("3"), "TAX_REFUND"),  # 0.75 USD, a tax correction in the portfolio's favour
    (d(12, 5), D("-3"), "INTERNAL_TRANSFER"),  # the exchange: its fees only
    (d(15, 5), D("6.10"), "INTEREST"),
    (d(15, 5), D("16.80"), "INTEREST"),  # 4.20 USD
    (d(20, 5), D("4040"), "SELL"),
    (d(2, 6), D("3514"), "SELL"),  # 878.50 USD after its fee
    (d(5, 6), D("520"), "SELL"),
    (d(10, 6), D("4000"), "SELL"),  # the bond's redemption, 1000 USD
    (d(20, 6), D("6120"), "SELL"),
    (d(25, 6), D("225"), "SELL"),
    (d(30, 6), D("-7.5"), "FEE_CUSTODY"),
    (d(30, 6), D("4620"), "closing"),
]


def test_flows(session: Session, extended: Account) -> None:
    flows = external_flows(
        session, Market(session, extended.portfolio_id), extended, date.min, JUNE_30
    )
    assert sorted(amounts(flows), key=lambda x: (x[0], x[2], x[1])) == sorted(
        EXPECTED_NET, key=lambda x: (x[0], x[2], x[1])
    )


def test_views_add_back_the_exchange_fee_once(session: Session, extended: Account) -> None:
    market = Market(session, extended.portfolio_id)
    gross = external_flows(session, market, extended, date.min, JUNE_30, view=View.GROSS_OF_FEES)
    net = external_flows(session, market, extended, date.min, JUNE_30)
    extra = [x for x in amounts(gross) if x not in amounts(net)]
    assert (d(12, 5), D(3), "INTERNAL_TRANSFER") in extra  # 2 commission + 1 custody
    assert (d(2, 6), D(6), "SELL") in extra  # 1.50 USD of commission
    pre_tax = external_flows(session, market, extended, date.min, JUNE_30, view=View.PRE_TAX)
    extra = [x for x in amounts(pre_tax) if x not in amounts(net)]
    assert (d(2, 5), D(12), "DIVIDEND") in extra  # 3 USD withheld
    assert (d(2, 5), D(-6), "TAX_REFUND") in extra and (d(10, 5), D(-3), "TAX_REFUND") in extra


def test_exchange_legs_are_flows_at_market_value_for_a_security(
    session: Session, extended: Account
) -> None:
    """In every view, and without the giver's fee (3), which isn't attributed to a security."""
    ids = {}
    for number, close in ((ms.EX_A[0], "5.5"), (ms.EX_B[0], "54")):
        security = session.scalar(select(Security).where(Security.tase_number == number))
        assert security is not None
        ids[number] = security.id
        session.add(Price(security_id=security.id, date=d(12, 5), source=PriceSource.MANUAL,
                          close=D(close), currency="ILS", unit=PriceUnit.MAJOR))  # fmt: skip
    session.flush()
    market = Market(session, extended.portfolio_id)
    giver, receiver = ids[ms.EX_A[0]], ids[ms.EX_B[0]]
    out, into = D(550), D(-540)  # 100 units x 5.5 left, 10 units x 54 arrived
    for view in View:
        for scope, expected in (
            (giver, [out]),
            (receiver, [into]),
            (list(ids.values()), [out, into]),
        ):
            flows = external_flows(
                session, market, extended, date.min, JUNE_30, view=view, security_id=scope
            )
            legs = [f for f in flows if f.kind == "INTERNAL_TRANSFER"]
            assert sorted(f.amount for f in legs) == sorted(expected)
            assert {f.day for f in legs} == {d(12, 5)}
    # Bought at 500, left at 550: the giver's own return, not a loss of everything.
    found = period_return(
        load_scope(session, extended), market, date.min, JUNE_30, security_id=giver
    )
    assert found is not None and found.twr.cumulative == pytest.approx(0.1)


@pytest.mark.parametrize(
    ("arrived", "after"),
    [("40", "10"), ("4", "15.625")],  # Kraken's wallets; 40 consolidated into 4 (1000 / 64)
)
def test_a_move_within_one_security_is_no_flow_for_it(
    session: Session, arrived: str, after: str
) -> None:
    b = Book(session)
    security = b.security("1", {d(1, 1): D(10), d(11, 5): D(10), d(12, 5): D(after),
                                JUNE_30: D(after)})  # fmt: skip
    b.add(b.account, security, d(1, 1), TransactionType.BUY, "100", "-1000")
    b.add(b.account, security, d(12, 5), TransactionType.INTERNAL_TRANSFER, "-40", "0")
    b.add(b.account, security, d(12, 5), TransactionType.INTERNAL_TRANSFER, arrived, "0")
    market = Market(session, b.portfolio.id)
    flows = external_flows(
        session, market, b.account, date.min, JUNE_30, security_id=security.id
    )  # fmt: skip
    assert [f for f in flows if f.kind == "INTERNAL_TRANSFER"] == []
    found = period_return(b.loaded(), market, date.min, JUNE_30, security_id=security.id)
    assert found is not None and found.twr.cumulative == pytest.approx(0)


def exchanges(session: Session, last_price: bool = True) -> tuple[Book, list[int]]:
    """S1 -> S2 and S2 -> S3 on one day, at flat prices 10, 20 and 40: nothing gained."""
    b = Book(session)
    days = (d(1, 1), d(11, 5), d(12, 5), JUNE_30)
    one, two = (b.security(n, dict.fromkeys(days, D(p))) for n, p in (("1", 10), ("2", 20)))
    three = b.security("3", dict.fromkeys(days, D(40)) if last_price else {})
    b.add(b.account, one, d(1, 1), TransactionType.BUY, "100", "-1000")
    b.add(b.account, two, d(1, 1), TransactionType.BUY, "10", "-200")
    for security, units in ((one, "-100"), (two, "50"), (two, "-20"), (three, "10")):
        b.add(b.account, security, d(12, 5), TransactionType.INTERNAL_TRANSFER, units, "0")
    return b, [one.id, two.id, three.id]


def test_two_exchanges_of_a_security_on_one_day_stay_flows(session: Session) -> None:
    b, ids = exchanges(session)
    market = Market(session, b.portfolio.id)
    for scope in (*ids, ids):
        found = period_return(b.loaded(), market, date.min, JUNE_30, security_id=scope)
        assert found is not None
        assert found.twr.cumulative == pytest.approx(0)
        assert found.mwr.rate == pytest.approx(0, abs=1e-6)


def test_an_exchange_leg_without_a_price_is_an_error_for_its_security_only(
    session: Session,
) -> None:
    b, (one, _, three) = exchanges(session, last_price=False)
    market = Market(session, b.portfolio.id)
    with pytest.raises(MarketError):
        period_return(b.loaded(), market, date.min, JUNE_30, security_id=three)
    assert period_return(b.loaded(), market, date.min, JUNE_30, security_id=one) is not None
