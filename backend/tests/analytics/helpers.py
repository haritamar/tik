"""Shared helpers for the analytics tests."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

from sqlalchemy.orm import Session

from tik.analytics.flows import AccountData, load_scope
from tik.analytics.series import month_end
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    PriceSource,
    PriceUnit,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import Account, Cpi, Import, Portfolio, Price, Security, Transaction
from tik.importers.base import ReportFile
from tik.ingest.staging import ImportService
from tik.marketdata.cpi import FIRST_PERIOD, shift

JUNE_30 = date(2025, 6, 30)
YEAR = (date(2025, 1, 1), date(2025, 12, 31))
REMAP = [("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)]


def load(svc: ImportService, name: str, data: bytes, **kw: object) -> Account:
    imp = svc.stage(ReportFile(name, data))
    account_id = kw.pop("account_id", None)
    kind = kw.pop("kind", None)
    if account_id is not None:
        svc.update(imp.id, account_id=account_id)  # type: ignore[arg-type]
    elif svc.preview(imp.id).account_id is None:
        svc.create_account(imp.id, name, kind)  # type: ignore[arg-type]
    if kw:
        svc.update(imp.id, **kw)  # type: ignore[arg-type]
    account_id = imp.account_id
    svc.commit(imp.id)
    account = svc.session.get(Account, account_id)
    assert account is not None
    return account


def add_cpi(session: Session) -> None:
    for period, value in [("2024-11", "100.0"), ("2024-12", "100.2"), ("2025-01", "100.5"),
                          ("2025-02", "101.0"), ("2025-03", "101.1"), ("2025-04", "101.6"),
                          ("2025-05", "102.0")]:  # fmt: skip
        session.add(Cpi(period=period, value=D(value), base_period="2024"))
    session.flush()


def flat_cpi(session: Session) -> None:
    """An index for every day, with no inflation: for tests that aren't about real returns, so
    that what they find in `problems` isn't the lack of one."""
    period = FIRST_PERIOD
    while period <= f"{date.today():%Y-%m}":
        session.add(Cpi(period=period, value=D(100), base_period="2024"))
        period = shift(period, 1)
    session.flush()


END = date(2025, 6, 30)
PRICES = {
    **{month_end(date(2024, m, 1)): D(100) for m in range(6, 12)},
    date(2024, 6, 10): D(100),
    date(2024, 12, 31): D(120),
    date(2025, 1, 31): D(120),
    date(2025, 2, 20): D(120),
    date(2025, 2, 28): D(120),
    date(2025, 3, 1): D(130),
    **{month_end(date(2025, m, 1)): D(130) for m in range(3, 6)},
    END: D(117),
}


class Book:
    _imports: dict[int, int | None]

    def __init__(self, session: Session, portfolio: Portfolio | None = None) -> None:
        """In a portfolio of its own, unless given one."""
        self.session = session
        if portfolio is None:
            portfolio = Portfolio(name="Portfolio")
            session.add(portfolio)
            session.flush()
        self.portfolio = portfolio
        self.account = self.add_account("Bank")

    def add_account(self, name: str) -> Account:
        account = Account(portfolio_id=self.portfolio.id, institution=Institution.OTSAR,
                          display_name=name, account_kind=AccountKind.BANK_SECURITIES,
                          cash_model=CashModel.OUTSIDE, base_currency="ILS")  # fmt: skip
        self.session.add(account)
        self.session.flush()
        imp = Import(portfolio_id=self.portfolio.id, account_id=account.id, file_name=name,
                     file_sha256=name[0] * 64, raw_path="x", imported_at=datetime.now(UTC),
                     status=ImportStatus.COMMITTED, report_kind=ReportKind.TRANSACTIONS,
                     period_from=date(2024, 1, 1), period_to=date(2025, 12, 31))  # fmt: skip
        self.session.add(imp)
        self.session.flush()
        return account

    def security(self, number: str, prices: dict[date, D]) -> Security:
        sec = Security(tase_number=number, name=f"S{number}", currency="ILS",
                       price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
        self.session.add(sec)
        self.session.flush()
        for day, close in prices.items():
            self.session.add(Price(security_id=sec.id, date=day, source=PriceSource.MANUAL,
                                   close=close, currency="ILS", unit=PriceUnit.MAJOR))  # fmt: skip
        self.session.flush()
        return sec

    def add(self, account: Account, sec: Security | None, day: date, kind: TransactionType,
            quantity: str | None, amount: str, commission: str = "0",
            flush: bool = True) -> None:  # fmt: skip
        """`flush=False` for a long run of rows: the query for the import would flush each one."""
        if not hasattr(self, "_imports"):
            self._imports = {}
        if account.id not in self._imports:
            self._imports[account.id] = (
                self.session.query(Import.id).filter(Import.account_id == account.id).scalar()
            )
        imp_id = self._imports[account.id]
        self.session.add(Transaction(
            account_id=account.id, import_id=imp_id, security_id=sec.id if sec else None,
            fingerprint=f"{day}{kind}{quantity}{amount}{sec.id if sec else ''}",
            value_date=day, type=kind, raw_action="x",
            quantity=D(quantity) if quantity else None, currency="ILS", amount_ccy=D(amount),
            commission=D(commission), raw_json={},
        ))  # fmt: skip
        if flush:
            self.session.flush()

    def loaded(self) -> list[AccountData]:
        return load_scope(self.session, self.portfolio)
