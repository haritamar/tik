"""Which cash is a managed fund's balance: an account of a pension, gemel or hishtalmut kind that
has never held a security (docs/plan/10-analytics.md, Allocation). A self-directed account of such
a kind is a brokerage in all but tax: its cash is cash."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics import classification as cl
from tik.analytics.allocation import Allocation, Holding, classify_holdings, stock_figures
from tik.analytics.classification import Classifier, fund_balance_accounts, ira_accounts
from tik.db.enums import (
    AccountKind,
    AssetClass,
    CashModel,
    Institution,
    PriceUnit,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import Account, HoldingsSnapshot, Import, Portfolio, Security, Transaction

from ..test_track_link import session as session
from ..test_track_link import settings as settings

__all__ = ["session", "settings"]

DAY = date(2024, 3, 15)


@pytest.fixture
def portfolio(session: Session) -> Portfolio:
    p = Portfolio(name="Mine")
    session.add(p)
    session.flush()
    return p


def account(session: Session, portfolio: Portfolio, kind: AccountKind, name: str) -> Account:
    a = Account(
        portfolio_id=portfolio.id,
        institution=Institution.SPARK,
        display_name=name,
        account_kind=kind,
        cash_model=CashModel.INSIDE,
        base_currency="ILS",
    )
    session.add(a)
    session.flush()
    return a


def security(session: Session) -> Security:
    s = Security(
        isin="US0000000001",
        name="Synthetic ETF",
        currency="USD",
        price_unit=PriceUnit.MAJOR,
        kind=SecurityKind.ETF,
    )
    session.add(s)
    session.flush()
    return s


def an_import(session: Session, a: Account) -> Import:
    imp = Import(
        portfolio_id=a.portfolio_id,
        account_id=a.id,
        institution=a.institution,
        report_kind=ReportKind.TRANSACTIONS,
        file_name=f"r{a.id}.pdf",
        file_sha256=f"{a.id:064d}",
        raw_path="x",
        imported_at=datetime.now(UTC),
    )
    session.add(imp)
    session.flush()
    return imp


def buy(session: Session, a: Account, s: Security, day: date = date(2024, 1, 2)) -> None:
    session.add(
        Transaction(
            account_id=a.id,
            import_id=an_import(session, a).id,
            fingerprint=f"{a.id}" * 40,
            value_date=day,
            type=TransactionType.BUY,
            raw_action="buy",
            currency="USD",
            amount_ccy=D(-100),
            security_id=s.id,
            quantity=D(1),
            raw_json={},
        )
    )
    session.flush()


def snapshot(session: Session, a: Account, s: Security) -> None:
    session.add(
        HoldingsSnapshot(
            account_id=a.id,
            import_id=an_import(session, a).id,
            as_of=DAY,
            security_id=s.id,
            quantity=D(1),
        )
    )
    session.flush()


def test_only_a_balance_kind_that_never_held_a_security_is_a_fund_balance(
    session: Session, portfolio: Portfolio
) -> None:
    s = security(session)
    pension = account(session, portfolio, AccountKind.PENSION, "Pension")
    managed = account(session, portfolio, AccountKind.GEMEL, "Managed gemel")
    traded = account(session, portfolio, AccountKind.HISHTALMUT, "Self-directed")
    held = account(session, portfolio, AccountKind.GEMEL_LEHASHKAA, "Snapshot only")
    broker = account(session, portfolio, AccountKind.BROKERAGE, "Broker")
    buy(session, traded, s)
    snapshot(session, held, s)
    everyone = [pension, managed, traded, held, broker]
    assert fund_balance_accounts(session, everyone) == {pension.id, managed.id}
    assert fund_balance_accounts(session, []) == set()
    assert fund_balance_accounts(session, [broker]) == set()


def test_an_ira_is_a_provident_or_study_fund_that_holds_or_held_a_security(
    session: Session, portfolio: Portfolio
) -> None:
    """The rest of these kinds are managed funds; a taxable account or a pension is never an IRA,
    also with a security."""
    s = security(session)
    managed = account(session, portfolio, AccountKind.GEMEL, "Managed gemel")
    gemel = account(session, portfolio, AccountKind.GEMEL, "IRA gemel")
    traded = account(session, portfolio, AccountKind.HISHTALMUT, "IRA hishtalmut")
    held = account(session, portfolio, AccountKind.GEMEL_LEHASHKAA, "Snapshot only")
    broker = account(session, portfolio, AccountKind.BROKERAGE, "Broker")
    pension = account(session, portfolio, AccountKind.PENSION, "Pension")
    for a in (gemel, traded, broker, pension):
        buy(session, a, s)
    snapshot(session, held, s)
    everyone = [managed, gemel, traded, held, broker, pension]
    assert ira_accounts(session, everyone) == {gemel.id, traded.id, held.id}
    assert ira_accounts(session, [managed, broker]) == set()
    assert ira_accounts(session, []) == set()


def test_an_account_that_later_holds_only_cash_is_still_self_directed(
    session: Session, portfolio: Portfolio
) -> None:
    s = security(session)
    a = account(session, portfolio, AccountKind.HISHTALMUT, "Self-directed")
    buy(session, a, s, date(2020, 1, 2))  # long before the day: the account never stops being one
    assert fund_balance_accounts(session, [a]) == set()


def test_a_self_directed_accounts_cash_is_cash_a_funds_balance_is_not(
    session: Session, portfolio: Portfolio
) -> None:
    s = security(session)
    managed = account(session, portfolio, AccountKind.HISHTALMUT, "Managed")
    own = account(session, portfolio, AccountKind.HISHTALMUT, "Self-directed")
    buy(session, own, s)
    balances = fund_balance_accounts(session, [managed, own])
    found = Allocation(DAY, "ILS", [
        Holding(managed.id, None, "ILS", D(1000)),
        Holding(own.id, None, "ILS", D(2000)),
    ])  # fmt: skip
    figures = stock_figures(found, session, balances)
    assert [None if f is None else (f.pct, f.basis) for f in figures] == [
        None,
        (D(0), "kind"),
    ]
    inst = {managed.id: Institution.PHOENIX, own.id: Institution.SPARK}
    classified = classify_holdings(found, session, balances, inst)
    fund, cash = classified
    assert fund is not None and cash is not None
    assert fund.balance and fund.parts == {AssetClass.UNCLASSIFIED: D(1000)}
    assert fund.manager.kind is cl.ManagerKind.INSTITUTION
    assert cl.concentration_key(fund).kind is cl.ConcentrationKind.DIVERSIFIED
    assert not cash.balance and cash.parts == {AssetClass.CASH: D(2000)}
    assert cash.manager.kind is cl.ManagerKind.NONE
    assert cl.concentration_key(cash).kind is cl.ConcentrationKind.CASH


def test_a_linked_track_looks_through_only_a_fund_balance(session: Session) -> None:
    got = Classifier(session).of(None, D(100), False, DAY, Institution.SPARK, 1001)
    assert got is not None and got.parts == {AssetClass.CASH: D(100)}
