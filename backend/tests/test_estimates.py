"""Dating estimated transfers (`ingest/estimates.py`) on rows built directly: the two sides of a
transfer between two pension funds end on one day, and a row without its parsed date."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy.orm import Session

from tik.config import Settings, get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    ReportKind,
    TransactionType,
)
from tik.db.migrate import migrate
from tik.db.models import Account, Import, Portfolio, Transaction
from tik.db.session import open_database
from tik.ingest.estimates import FIRST_DEPOSIT, Balances, match_estimated_dates

W, D_ = TransactionType.CASH_WITHDRAWAL, TransactionType.CASH_DEPOSIT
WITHIN = "2024-01-01/2024-12-31"


@pytest.fixture
def session() -> Iterator[Session]:
    settings: Settings = get_settings()
    migrate(settings)
    db = open_database(settings)
    with db.sessions() as s:
        yield s
    db.close()


@pytest.fixture
def portfolio(session: Session) -> Portfolio:
    p = Portfolio(name="Test Portfolio")
    session.add(p)
    session.flush()
    return p


def account(session: Session, portfolio: Portfolio, name: str, statement: dict[str, str] | None):
    a = Account(portfolio_id=portfolio.id, institution=Institution.PHOENIX, display_name=name,
                account_kind=AccountKind.PENSION, cash_model=CashModel.INSIDE,
                base_currency="ILS")  # fmt: skip
    session.add(a)
    session.flush()
    imp = Import(portfolio_id=portfolio.id, account_id=a.id, file_name=name, file_sha256="0" * 64,
                 raw_path="x", imported_at=datetime(2025, 1, 1, tzinfo=UTC),
                 status=ImportStatus.COMMITTED, report_kind=ReportKind.TRANSACTIONS,
                 period_from=date(2024, 1, 1), period_to=date(2024, 12, 31),
                 summary_json={"statement": statement} if statement else None)  # fmt: skip
    session.add(imp)
    session.flush()
    return a


_n = 0


def row(session: Session, acct: Account, kind: TransactionType, day: date, amount: str,
        raw: dict[str, Any]) -> Transaction:  # fmt: skip
    global _n
    _n += 1
    imp = session.query(Import.id).filter(Import.account_id == acct.id).scalar()
    sign = D(amount) if kind is D_ else -D(amount)
    t = Transaction(account_id=acct.id, import_id=imp, fingerprint=f"e{_n}", value_date=day,
                    type=kind, raw_action="x", currency="ILS", amount_ccy=sign,
                    raw_json=raw)  # fmt: skip
    session.add(t)
    session.flush()
    return t


def test_a_first_deposit_matched_to_an_official_row_is_that_rows_other_side_only(
    session: Session, portfolio: Portfolio
) -> None:
    """Two near-equal withdrawals: a pension fund's mid-period transfer out (W) and a provident
    fund's official one (X, within 1% of it). The receiving pension fund's first-deposit row (D)
    matches X. One deposit can't explain two withdrawals, so W is not matched to D: it keeps its
    own estimate."""
    p1 = account(session, portfolio, "P1", None)
    p2 = account(session, portfolio, "P2", None)
    g = account(session, portfolio, "G", None)
    out = row(session, p1, W, date(2024, 7, 1), "10000",
              {"date_basis": "mid-period", "date_within": WITHIN})  # fmt: skip
    arrival = row(session, p2, D_, date(2024, 2, 10), "10000",
                  {"date_basis": FIRST_DEPOSIT, "date_within": WITHIN})  # fmt: skip
    official = row(session, g, W, date(2024, 4, 1), "10050", {})
    for _ in range(2):  # the second run changes nothing
        match_estimated_dates(session, portfolio.id)
        assert arrival.value_date == date(2024, 4, 1)
        assert arrival.raw_json["date_basis"] == "matched"
        assert arrival.raw_json["date_matched_row"] == str(official.id)
        assert out.value_date == date(2024, 7, 1)
        assert out.raw_json["date_basis"] == "mid-period"
        assert "date_matched_row" not in out.raw_json
        sides = [
            t.raw_json["date_matched_row"]
            for t in (out, arrival, official)
            if "date_matched_row" in t.raw_json
        ]
        assert len(sides) == len(set(sides))  # no row is the other side of two rows


def test_an_unmatched_first_deposit_still_anchors_at_its_estimate(
    session: Session, portfolio: Portfolio
) -> None:
    p1 = account(session, portfolio, "P1", None)
    p2 = account(session, portfolio, "P2", None)
    out = row(session, p1, W, date(2024, 7, 1), "10000",
              {"date_basis": "mid-period", "date_within": WITHIN})  # fmt: skip
    row(session, p2, D_, date(2024, 2, 10), "10000",
        {"date_basis": FIRST_DEPOSIT, "date_within": WITHIN})  # fmt: skip
    match_estimated_dates(session, portfolio.id)
    assert out.value_date == date(2024, 2, 10)


def test_a_row_without_its_parsed_date_counts_at_its_own_date(
    session: Session, portfolio: Portfolio
) -> None:
    """An own row the parser dated but didn't record the parsed date of (older data): the
    balance check uses its stored date instead of failing."""
    acct = account(session, portfolio, "P1", {"opening": "1000", "closing": "500"})
    out = row(session, acct, W, date(2024, 7, 1), "400",
              {"date_basis": "mid-period", "date_within": WITHIN})  # fmt: skip
    own = row(session, acct, W, date(2024, 3, 1), "100", {"self": True})
    balances = Balances(session, [out, own])
    assert balances.covers(out, date(2024, 7, 1))
    big = row(session, acct, W, date(2024, 2, 1), "900", {"self": True})
    assert not Balances(session, [out, own, big]).covers(out, date(2024, 7, 1))


def test_the_estimated_dates_note_has_a_code_for_one_day_and_one_for_a_range(
    session: Session, portfolio: Portfolio
) -> None:
    from tik.analytics.report import estimated_dates_note

    acct = account(session, portfolio, "P1", None)
    raw = {"date_basis": "mid-period", "date_within": WITHIN}
    row(session, acct, W, date(2024, 7, 1), "10", raw)
    (note,) = estimated_dates_note(session, acct, date(2024, 12, 31))
    assert (note.code, note.params) == (
        "estimated_dates_one_day",
        {"count": 1, "first": "2024-07-01", "last": "2024-07-01"},
    )
    row(session, acct, W, date(2024, 7, 1), "20", raw)
    (note,) = estimated_dates_note(session, acct, date(2024, 12, 31))
    assert note.code == "estimated_dates_one_day" and note.params["count"] == 2
    row(session, acct, W, date(2024, 9, 1), "30", raw)
    (note,) = estimated_dates_note(session, acct, date(2024, 12, 31))
    assert note.code == "estimated_dates"
    assert (note.params["first"], note.params["last"]) == ("2024-07-01", "2024-09-01")
    assert estimated_dates_note(session, acct, date(2024, 1, 1)) == []
