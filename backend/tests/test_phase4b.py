"""Transfer pairs, account kinds, and matching a file to an account by its own signals."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import Settings, get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    PriceUnit,
    SecurityKind,
    TransactionType,
)
from tik.db.migrate import migrate
from tik.db.models import Account, HoldingsSnapshot, Import, Portfolio, Security, Transaction
from tik.db.session import Database, open_database
from tik.importers.base import ReportFile
from tik.ingest.staging import ImportService
from tik.reconcile.transfers import business_days_between, confirm_pair, suggest_pairs

from .synthetic import make_synthetic as ms


@pytest.fixture
def settings() -> Settings:
    s = get_settings()
    migrate(s)
    return s


@pytest.fixture
def session(settings: Settings) -> Iterator[Session]:
    db = open_database(settings)
    with db.sessions() as s:
        yield s
    db.close()


@pytest.fixture
def portfolio(session: Session) -> Portfolio:
    o = Portfolio(name="Portfolio")
    session.add(o)
    session.flush()
    return o


@pytest.fixture
def svc(session: Session, settings: Settings, portfolio: Portfolio) -> ImportService:
    return ImportService(session, settings, portfolio.id, today=date(2026, 11, 1))


def test_tax_advantaged_follows_the_kind() -> None:
    assert AccountKind.HISHTALMUT.tax_advantaged and AccountKind.GEMEL_LEHASHKAA.tax_advantaged
    assert not AccountKind.BROKERAGE.tax_advantaged


def test_business_days() -> None:
    friday, monday = date(2025, 1, 3), date(2025, 1, 6)
    assert business_days_between(friday, monday) == business_days_between(monday, friday) == 1
    assert business_days_between(monday, monday) == 0


# --- transfer pairs ----------------------------------------------------------------------------


def account(session: Session, portfolio: Portfolio, name: str) -> Account:
    a = Account(portfolio_id=portfolio.id, institution=Institution.OTSAR, display_name=name,
                account_kind=AccountKind.BANK_SECURITIES, cash_model=CashModel.OUTSIDE,
                base_currency="ILS")  # fmt: skip
    session.add(a)
    session.flush()
    return a


def transfer(
    session: Session, acct: Account, kind: TransactionType, day: date, qty: str, security: Security
) -> Transaction:
    imp = Import(portfolio_id=acct.portfolio_id, account_id=acct.id, file_name="x",
                 file_sha256="0" * 64,
                 raw_path="x", imported_at=datetime(2025, 1, 1, tzinfo=UTC),
                 status=ImportStatus.COMMITTED)  # fmt: skip
    session.add(imp)
    session.flush()
    t = Transaction(account_id=acct.id, import_id=imp.id, security_id=security.id,
                    fingerprint=f"{kind}-{day}-{qty}", value_date=day, type=kind, raw_action="x",
                    quantity=D(qty), currency="ILS", amount_ccy=D(0), raw_json={})  # fmt: skip
    session.add(t)
    session.flush()
    return t


@pytest.fixture
def etf(session: Session) -> Security:
    s = Security(tase_number="1", name="ETF", currency="ILS", price_unit=PriceUnit.AGOROT,
                 kind=SecurityKind.ETF)  # fmt: skip
    session.add(s)
    session.flush()
    return s


OUT, IN = TransactionType.SECURITY_TRANSFER_OUT, TransactionType.SECURITY_TRANSFER_IN


def test_transfer_pairs(session: Session, portfolio: Portfolio, etf: Security) -> None:
    a, b = account(session, portfolio, "A"), account(session, portfolio, "B")
    out = transfer(session, a, OUT, date(2025, 3, 3), "-40", etf)
    far = transfer(session, b, IN, date(2025, 4, 30), "40", etf)  # > 7 business days
    near = transfer(session, b, IN, date(2025, 3, 6), "40", etf)
    other_qty = transfer(session, b, IN, date(2025, 3, 4), "39", etf)
    transfer(session, a, IN, date(2025, 3, 3), "40", etf)  # same account: not a pair
    (pair,) = suggest_pairs(session, portfolio.id)
    assert (pair.out_id, pair.in_id, pair.security_id, pair.quantity, pair.business_days) == (
        out.id, near.id, etf.id, "40", 3,
    )  # fmt: skip
    ref = confirm_pair(session, portfolio.id, out.id, near.id)
    assert out.transfer_ref == near.transfer_ref == ref == f"transfer-{out.id}-{near.id}"
    assert suggest_pairs(session, portfolio.id) == []  # confirmed rows aren't suggested again
    with pytest.raises(ValueError, match="same units"):
        confirm_pair(session, portfolio.id, out.id, other_qty.id)
    with pytest.raises(ValueError, match="not a transfer out"):
        confirm_pair(session, portfolio.id, far.id, out.id)
    with pytest.raises(ValueError, match="not found"):
        confirm_pair(session, portfolio.id, 9999, far.id)
    with pytest.raises(ValueError, match="business days apart"):
        confirm_pair(session, portfolio.id, transfer(session, a, OUT, date(2025, 3, 3), "-40",
                     etf).id,
                     far.id)  # fmt: skip
    with pytest.raises(ValueError, match="same account"):
        confirm_pair(session, portfolio.id, transfer(session, b, OUT, date(2025, 3, 6), "-40",
                     etf).id,
                     far.id)  # fmt: skip
    with pytest.raises(ValueError, match="already paired"):
        confirm_pair(session, portfolio.id, out.id, transfer(session, b, IN, date(2025, 3, 4), "40",
                                                         etf).id)  # fmt: skip
    stranger = Portfolio(name="Stranger")
    session.add(stranger)
    session.flush()
    with pytest.raises(ValueError, match="not found"):
        confirm_pair(session, stranger.id, out.id, far.id)
    assert suggest_pairs(session, stranger.id) == []


def test_transfers_command(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["transfers", "--portfolio", "Nobody"]) == 1
    db = open_database(settings)
    with db.sessions() as s:
        portfolio = Portfolio(name="Portfolio")
        s.add(portfolio)
        s.flush()
        security = Security(tase_number="1", name="ETF", currency="ILS",
                            price_unit=PriceUnit.AGOROT, kind=SecurityKind.ETF)  # fmt: skip
        s.add(security)
        s.flush()
        a, b = account(s, portfolio, "A"), account(s, portfolio, "B")
        out = transfer(s, a, OUT, date(2025, 3, 3), "-40", security)
        inn = transfer(s, b, IN, date(2025, 3, 4), "40", security)
        s.commit()
        ids = (str(out.id), str(inn.id))
    db.close()
    capsys.readouterr()
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    assert f"out {ids[0]} -> in {ids[1]}" in capsys.readouterr().out
    assert main(["transfers", "--portfolio", "Portfolio", "--confirm", ids[1], ids[0]]) == 1
    assert "not a transfer out" in capsys.readouterr().out
    assert main(["transfers", "--portfolio", "Portfolio", "--confirm", *ids]) == 0
    assert f"paired as transfer-{ids[0]}-{ids[1]}" in capsys.readouterr().out
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    assert "no transfers to confirm" in capsys.readouterr().out


# --- account kinds and numbers -----------------------------------------------------------------


def test_spark_brokerage_with_a_typed_number(svc: ImportService) -> None:
    imp = svc.stage(ReportFile("s.xlsx", ms.spark_transactions_xlsx()))
    acct = svc.create_account(imp.id, "Fund", AccountKind.BROKERAGE, " 12345 ")
    assert (acct.external_account_no, acct.account_kind) == ("12345", AccountKind.BROKERAGE)
    other = svc.stage(ReportFile("h.xlsx", ms.spark_holdings_xlsx()))
    with pytest.raises(Exception, match="12345"):
        svc.create_account(other.id, "Again", AccountKind.HISHTALMUT, "12345")
    blank = svc.create_account(other.id, "Blank", AccountKind.HISHTALMUT, "  ")
    assert blank.external_account_no is None


# --- matching by running balance and quantities ------------------------------------------------

EARLY = ms.SPARK_TXS[:5]  # deposit, buy, three fees (through 01/03)
FEES_AND_WITHDRAWAL = [*ms.SPARK_TXS[2:5], ms.SPARK_TXS[6]]


def commit_spark(svc: ImportService, name: str, deposit: D, start: D = D(0)) -> int:
    txs = [dataclasses.replace(EARLY[0], amount=deposit), *EARLY[1:]]
    imp = svc.stage(
        ReportFile(f"{name}.xlsx", ms.spark_transactions_xlsx(txs, start_balance=start))
    )
    account_id = svc.create_account(imp.id, name, AccountKind.HISHTALMUT).id
    svc.commit(imp.id)
    return account_id


def test_running_balance_tells_apart_accounts_with_the_same_fund_and_fees(
    svc: ImportService,
) -> None:
    a = commit_spark(svc, "A", D("5000.00"))
    b = commit_spark(svc, "B", D("7000.00"))
    after_buy = D("7000.00") - D("3704.50")  # B's balance before its first fee
    probe = ms.spark_transactions_xlsx(FEES_AND_WITHDRAWAL, start_balance=after_buy)
    imp = svc.stage(ReportFile("probe.xlsx", probe))
    assert [(m.account_id, m.method, m.confident) for m in svc.preview(imp.id).matches] == [
        (b, "running balance", True)
    ]
    # A file whose balance continues neither account falls back to fingerprints.
    stray = svc.stage(ReportFile("stray.xlsx", ms.spark_transactions_xlsx(
        FEES_AND_WITHDRAWAL, start_balance=D("123.00"))))  # fmt: skip
    matches = svc.preview(stray.id).matches
    assert all(m.method != "running balance" for m in matches)
    assert not any(m.confident for m in matches)
    assert {a, b} >= {m.account_id for m in matches}


def test_running_balance_continuing_after_and_before(svc: ImportService) -> None:
    b = commit_spark(svc, "B", D("7000.00"), start=D(100))
    closing = D("7100.00") - D("3704.50") - D("8.00") - D("7.90") - D("3.00")
    later = svc.stage(ReportFile("later.xlsx", ms.spark_transactions_xlsx(
        [ms.SPARK_TXS[6]], start_balance=closing)))  # fmt: skip
    assert svc.preview(later.id).matches[0].method == "running balance"
    earlier = dataclasses.replace(EARLY[0], day=date(2024, 12, 1), amount=D(-5))
    before = svc.stage(ReportFile("before.xlsx", ms.spark_transactions_xlsx(
        [earlier], start_balance=D(105))))  # fmt: skip  # closes at B's opening, 100
    assert [(m.account_id, m.method) for m in svc.preview(before.id).matches] == [
        (b, "running balance")
    ]


def test_quantities_tell_apart_accounts_holding_the_same_fund(
    svc: ImportService, session: Session
) -> None:
    ids = []
    for name, share in (("A", D(80)), ("B", D(81))):  # only the share differs: same units
        imp = svc.stage(ReportFile(f"{name}.xlsx", ms.spark_holdings_xlsx(share)))
        ids.append(svc.create_account(imp.id, name, AccountKind.GEMEL_LEHASHKAA).id)
        svc.update(imp.id, as_of=date(2025, 6, 30))
        svc.commit(imp.id)
    probe = svc.stage(ReportFile("probe.xlsx", ms.spark_holdings_xlsx(D(79))))
    assert not any(m.confident for m in svc.preview(probe.id).matches)  # same fund, same units
    snapshot = session.scalars(
        select(HoldingsSnapshot).where(HoldingsSnapshot.account_id == ids[1])
    )
    snapshot.one().quantity = D(55)
    session.flush()
    assert [(m.account_id, m.method, m.confident) for m in svc.preview(probe.id).matches] == [
        (ids[0], "quantities", True)
    ]


def test_zero_balance_is_no_evidence(svc: ImportService) -> None:
    """An emptied account and a brand-new one both start or end at zero."""
    emptied = [
        ms.SparkTx(date(2025, 1, 2), "העברה מזומן בשח", "ישראל ישראלי", D("5000.00")),
        ms.SparkTx(date(2025, 2, 3), "העברה מזומן בשח", "ישראל ישראלי", D("-5000.00")),
    ]
    imp = svc.stage(ReportFile("old.xlsx", ms.spark_transactions_xlsx(emptied)))
    svc.create_account(imp.id, "Old", AccountKind.HISHTALMUT)
    svc.commit(imp.id)
    new = [ms.SparkTx(date(2025, 6, 1), "העברה מזומן בשח", "ישראל ישראלי", D("3000.00"))]
    probe = svc.stage(ReportFile("new.xlsx", ms.spark_transactions_xlsx(new)))
    assert not any(m.confident for m in svc.preview(probe.id).matches)


def test_unreadable_balance_is_no_balance() -> None:
    from tik.ingest.account_match import balance_of

    assert balance_of("1,234.50") == D("1234.50")
    assert balance_of(D(3)) == D(3) and balance_of(3) == D(3)
    assert balance_of("abc") is None and balance_of("") is None and balance_of(None) is None
    assert balance_of(True) is None


def test_reimport_keeps_a_confirmed_pair(svc: ImportService, session: Session) -> None:
    year = (date(2025, 1, 1), date(2025, 12, 31))
    remap = [("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)]
    imp = svc.stage(ReportFile("s.xlsx", ms.spark_transactions_xlsx()))
    acct = svc.create_account(imp.id, "S", AccountKind.HISHTALMUT)
    svc.update(imp.id, period=year, mappings=remap)
    svc.commit(imp.id)
    row = session.scalars(select(Transaction).where(Transaction.account_id == acct.id)).first()
    assert row is not None
    row.transfer_ref = "transfer-test"
    session.flush()
    again = svc.stage(
        ReportFile(
            "s2.xlsx",
            ms.spark_transactions_xlsx(
                [*ms.SPARK_TXS, dataclasses.replace(ms.SPARK_TXS[-1], day=date(2025, 5, 4))]
            ),
        )
    )
    svc.update(again.id, account_id=acct.id, period=year)
    preview = svc.preview(again.id)
    assert preview.diff is not None and not preview.diff.refreshed
    svc.commit(again.id)
    session.refresh(row)
    assert row.transfer_ref == "transfer-test"
    # A re-import that drops a paired row unpairs the other side.
    partner = session.scalars(select(Transaction).where(Transaction.id != row.id)).first()
    assert partner is not None
    partner.transfer_ref = row.transfer_ref = "transfer-pair"
    session.flush()
    shorter = svc.stage(ReportFile("s3.xlsx", ms.spark_transactions_xlsx(ms.SPARK_TXS[1:])))
    svc.update(shorter.id, account_id=acct.id, period=year)
    svc.commit(shorter.id)
    remaining = session.scalars(select(Transaction.transfer_ref)).all()
    assert "transfer-pair" not in remaining


def test_quantities_rolled_forward_from_transactions(svc: ImportService) -> None:
    """An account with transactions and holdings: its position is the opening rolled forward."""
    year = (date(2025, 1, 1), date(2025, 12, 31))
    remap = [("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)]
    imp = svc.stage(ReportFile("s.xlsx", ms.spark_transactions_xlsx()))
    acct = svc.create_account(imp.id, "S", AccountKind.HISHTALMUT)
    svc.update(imp.id, period=year, mappings=remap)
    svc.commit(imp.id)
    holdings = svc.stage(ReportFile("h.xlsx", ms.spark_holdings_xlsx(D(80))))
    svc.update(holdings.id, account_id=acct.id, as_of=date(2025, 6, 30))
    svc.commit(holdings.id)
    other = svc.stage(ReportFile("o.xlsx", ms.spark_holdings_xlsx(D(81))))
    svc.create_account(other.id, "Other", AccountKind.HISHTALMUT)
    svc.update(other.id, as_of=date(2025, 6, 30))
    svc.commit(other.id)
    from tik.db.models import HoldingsSnapshot as Snap

    other_snapshot = svc.session.scalars(select(Snap).where(Snap.account_id != acct.id)).one()
    other_snapshot.quantity = D(1)
    svc.session.flush()
    probe = svc.stage(ReportFile("p.xlsx", ms.spark_holdings_xlsx(D(79))))
    assert [(m.account_id, m.method) for m in svc.preview(probe.id).matches] == [
        (acct.id, "quantities")
    ]


def test_transfers_command_on_a_locked_database(
    settings: Settings, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.db import migrate as migrate_module

    db = open_database(settings)
    with db.sessions() as s:
        s.add(Portfolio(name="Portfolio"))
        s.commit()
    db.close()

    def locked(_settings: Settings) -> None:
        raise migrate_module.ReadOnlyError("locked")

    real_open = open_database

    def read_only(s: Settings) -> Database:
        handle = real_open(s)
        handle.read_only = True
        return handle

    monkeypatch.setattr("tik.cli.migrate", locked)
    monkeypatch.setattr("tik.db.session.open_database", read_only)
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    assert main(["transfers", "--portfolio", "Portfolio", "--confirm", "1", "2"]) == 1
    assert "locked by another machine" in capsys.readouterr().out
    assert main(["quiet", "--portfolio", "Portfolio", "--undo", "1"]) == 1
    assert "can't change quiet days" in capsys.readouterr().out


def test_default_portfolio_group_follows_the_kind() -> None:
    from tik.db.enums import PortfolioGroup

    retirement = {AccountKind.GEMEL, AccountKind.PENSION}
    assert {k.default_group for k in retirement} == {PortfolioGroup.RETIREMENT}
    assert AccountKind.PROPERTY.default_group is PortfolioGroup.REAL_ESTATE
    others = set(AccountKind) - retirement - {AccountKind.PROPERTY}
    assert {k.default_group for k in others} == {PortfolioGroup.INVESTMENTS}
