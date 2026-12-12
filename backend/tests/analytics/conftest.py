"""The migrated-database fixtures shared with the market data tests, and synthetic accounts."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.models import Account, Portfolio
from tik.ingest.staging import ImportService

from ..marketdata.conftest import session, settings
from ..synthetic import make_synthetic as ms
from .helpers import load

__all__ = ["otsar", "session", "settings", "svc"]


@pytest.fixture
def svc(session: Session, settings: Settings) -> ImportService:
    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    return ImportService(session, settings, portfolio.id, today=date(2026, 11, 1))


@pytest.fixture
def otsar(svc: ImportService) -> Account:
    account = load(svc, "o.xls", ms.otsar_transactions_xls())
    load(svc, "oh.xlsx", ms.otsar_holdings_xlsx(), account_id=account.id)
    return account
