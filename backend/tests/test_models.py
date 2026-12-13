from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from tik.db.enums import (
    AccountKind,
    CashModel,
    ErrorKind,
    FeedbackStatus,
    ImportStatus,
    Institution,
    PriceSource,
    PriceUnit,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    Portfolio,
    Price,
    Security,
    StagedTransaction,
    Transaction,
)

pytestmark = pytest.mark.postgres  # column types and constraints


def graph(session: Session) -> tuple[Portfolio, Account, Import, Security]:
    portfolio = Portfolio(name="Portfolio A")
    session.add(portfolio)
    session.flush()
    account = Account(
        portfolio_id=portfolio.id,
        institution=Institution.OTSAR,
        external_account_no="000-000000",
        display_name="Securities",
        account_kind=AccountKind.BANK_SECURITIES,
        cash_model=CashModel.OUTSIDE,
        base_currency="ILS",
    )
    security = Security(
        tase_number="1000001",
        name="Synthetic ETF",
        currency="ILS",
        price_unit=PriceUnit.AGOROT,
        kind=SecurityKind.ETF,
    )
    session.add_all([account, security])
    session.flush()
    imp = Import(
        portfolio_id=portfolio.id,
        account_id=account.id,
        institution=Institution.OTSAR,
        file_name="synthetic.xls",
        file_sha256="0" * 64,
        raw_path="raw/0.xls",
        imported_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    session.add(imp)
    session.flush()
    return portfolio, account, imp, security


def txn(account: Account, imp: Import, **overrides: object) -> Transaction:
    fields: dict[str, object] = {
        "account_id": account.id,
        "import_id": imp.id,
        "fingerprint": "f" * 40,
        "value_date": date(2026, 1, 2),
        "type": TransactionType.BUY,
        "raw_action": "קניה בבורסה",
        "currency": "ILS",
        "amount_ccy": Decimal("-1236.50"),
        "raw_json": {"row": 1},
    }
    fields.update(overrides)
    return Transaction(**fields)


def test_transaction_round_trip_with_defaults(session: Session) -> None:
    _, account, imp, security = graph(session)
    t = txn(account, imp, security_id=security.id, quantity=Decimal("10"))
    session.add(t)
    session.commit()
    session.expire_all()
    loaded = session.get(Transaction, t.id)
    assert loaded is not None
    assert loaded.type is TransactionType.BUY
    assert loaded.amount_ccy == Decimal("-1236.50")
    assert loaded.commission == Decimal(0)  # cost components default to zero
    assert loaded.raw_json == {"row": 1}
    assert imp.status is ImportStatus.STAGED


def test_foreign_keys_are_enforced(session: Session) -> None:
    _, account, imp, _ = graph(session)
    session.add(txn(account, imp, security_id=999))
    with pytest.raises(IntegrityError):
        session.flush()


def test_external_id_unique_but_nulls_allowed(session: Session) -> None:
    _, account, imp, _ = graph(session)
    session.add_all([txn(account, imp), txn(account, imp)])  # two NULL external ids
    session.flush()
    other = Account(
        portfolio_id=account.portfolio_id,
        institution=account.institution,
        display_name="Second",
        account_kind=account.account_kind,
        cash_model=account.cash_model,
        base_currency=account.base_currency,
    )
    session.add(other)
    session.flush()
    session.add_all([txn(account, imp, external_id="TX1"), txn(other, imp, external_id="TX1")])
    session.flush()  # unique per account, not across them
    session.add(txn(account, imp, external_id="TX1"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_enum_check_constraint_rejects_unknown_value(session: Session) -> None:
    graph(session)
    session.commit()
    with pytest.raises(IntegrityError):
        session.execute(text("UPDATE accounts SET cash_model = 'sideways'"))


def test_enum_rejects_invalid_string_in_orm(session: Session) -> None:
    portfolio, *_ = graph(session)
    session.add(
        Account(
            portfolio_id=portfolio.id,
            institution="not-a-broker",
            display_name="x",
            account_kind=AccountKind.CRYPTO,
            cash_model=CashModel.INSIDE,
            base_currency="USD",
        )
    )
    with pytest.raises(StatementError):
        session.flush()


def test_account_number_unique_per_institution(session: Session) -> None:
    portfolio, account, *_ = graph(session)
    session.add(
        Account(
            portfolio_id=portfolio.id,
            institution=Institution.OTSAR,
            external_account_no=account.external_account_no,
            display_name="dup",
            account_kind=AccountKind.BANK_SECURITIES,
            cash_model=CashModel.OUTSIDE,
            base_currency="ILS",
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


def test_staged_rows_need_no_account(session: Session) -> None:
    portfolio, _, _, _ = graph(session)
    imp = Import(
        portfolio_id=portfolio.id,
        file_name="unassigned.xlsx",
        file_sha256="1" * 64,
        raw_path="raw/1.xlsx",
        imported_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    session.add(imp)
    session.flush()
    session.add(
        StagedTransaction(
            import_id=imp.id,
            fingerprint="s" * 40,
            value_date=date(2026, 1, 3),
            type=TransactionType.UNKNOWN,
            raw_action="שונות מזומן בשח",
            currency="ILS",
            amount_ccy=Decimal("-5"),
            raw_json={},
        )
    )
    session.flush()


def test_one_holdings_row_per_security_and_date(session: Session) -> None:
    _, account, imp, security = graph(session)
    for _ in range(2):
        session.add(
            HoldingsSnapshot(
                account_id=account.id,
                import_id=imp.id,
                as_of=date(2026, 1, 31),
                security_id=security.id,
                quantity=Decimal("10"),
            )
        )
    with pytest.raises(IntegrityError):
        session.flush()


def test_price_primary_key_includes_source(session: Session) -> None:
    *_, security = graph(session)
    for source in (PriceSource.YFINANCE, PriceSource.MANUAL):
        session.add(
            Price(
                security_id=security.id,
                date=date(2026, 1, 2),
                source=source,
                close=Decimal("12340"),
                currency="ILS",
                unit=PriceUnit.AGOROT,
            )
        )
    session.flush()
    session.expunge_all()  # so the duplicate reaches the DB instead of the identity map
    session.add(
        Price(
            security_id=security.id,
            date=date(2026, 1, 2),
            source=PriceSource.MANUAL,
            close=Decimal("1"),
            currency="ILS",
            unit=PriceUnit.AGOROT,
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


def _feedback_row(model: type, n: int, **fields: object) -> object:
    from tik.db.models import Feedback

    now = datetime(2026, 1, 1, tzinfo=UTC)
    if model is Feedback:
        return Feedback(created_at=now, note="n", **fields)
    return model(
        first_seen_at=now, last_seen_at=now, fingerprint=f"fp{n}", kind=ErrorKind.SERVER_ERROR,
        **fields,
    )  # fmt: skip


@pytest.mark.parametrize("table", ["feedback", "error_log"])
def test_status_fields_check(session: Session, table: str) -> None:
    from tik.db.models import ErrorLog, Feedback, User

    model = Feedback if table == "feedback" else ErrorLog
    user = User(email="u@example.com", name="u")
    session.add(user)
    session.flush()
    extra = {"user_id": user.id}

    def attempt(n: int, **fields: object) -> None:
        row = _feedback_row(model, n, **extra, **fields)  # type: ignore[arg-type]
        session.add(row)
        session.flush()

    closed = datetime(2026, 2, 1, tzinfo=UTC)
    attempt(0, status=FeedbackStatus.OPEN)
    attempt(1, status=FeedbackStatus.DONE, pr=5, closed_at=closed)
    attempt(2, status=FeedbackStatus.DONE, pr=5, reason="note", closed_at=closed)
    attempt(3, status=FeedbackStatus.WONT_FIX, reason="by design", closed_at=closed)
    invalid = [
        {"status": FeedbackStatus.OPEN, "pr": 5},
        {"status": FeedbackStatus.OPEN, "reason": "r"},
        {"status": FeedbackStatus.OPEN, "closed_at": closed},
        {"status": FeedbackStatus.DONE, "closed_at": closed},
        {"status": FeedbackStatus.DONE, "pr": 5},  # no closing time
        {"status": FeedbackStatus.DONE, "pr": 0, "closed_at": closed},
        {"status": FeedbackStatus.DONE, "pr": 5, "reason": "", "closed_at": closed},
        {"status": FeedbackStatus.WONT_FIX, "closed_at": closed},
        {"status": FeedbackStatus.WONT_FIX, "reason": "r"},  # no closing time
        {"status": FeedbackStatus.WONT_FIX, "reason": "", "closed_at": closed},
    ]
    for n, fields in enumerate(invalid, start=10):
        with pytest.raises(IntegrityError), session.begin_nested():
            attempt(n, **fields)


def test_error_log_checks(session: Session) -> None:
    from tik.db.models import ErrorLog

    now = datetime(2026, 1, 1, tzinfo=UTC)
    base = {"first_seen_at": now, "last_seen_at": now, "kind": ErrorKind.IMPORT_READ}
    session.add(ErrorLog(fingerprint="a", **base))
    session.flush()
    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(ErrorLog(fingerprint="a", **base))  # fingerprints are unique
        session.flush()
    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(ErrorLog(fingerprint="b", count=0, **base))
        session.flush()
    with pytest.raises(IntegrityError), session.begin_nested():
        session.execute(text("update error_log set kind = 'nope'"))
    with pytest.raises(IntegrityError), session.begin_nested():
        session.execute(text("update error_log set status = 'nope'"))


def test_feedback_needs_a_user_and_a_valid_language(session: Session) -> None:
    from tik.db.models import Feedback

    now = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(Feedback(created_at=now, note="n"))  # no user
        session.flush()
    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(Feedback(created_at=now, note="n", user_id=999))  # no such user
        session.flush()
