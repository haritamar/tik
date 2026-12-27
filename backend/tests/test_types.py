from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import ColumnElement, Numeric, String, delete, inspect, select, text, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from tik.db.enums import Locale
from tik.db.models import Account, Portfolio
from tik.db.types import Money, MoneyComparisonError, UTCDateTime, canonical

pytestmark = pytest.mark.postgres  # money on NUMERIC

SQLITE = sqlite.dialect()
POSTGRES = postgresql.dialect()


def make_account(session: Session, **overrides: object) -> Account:
    portfolio = session.scalars(select(Portfolio)).first()
    if portfolio is None:
        portfolio = Portfolio(name="Test Portfolio", locale=Locale.EN)
        session.add(portfolio)
        session.flush()
    fields: dict[str, object] = {
        "portfolio_id": portfolio.id,
        "institution": "spark",
        "display_name": "Test",
        "account_kind": "hishtalmut",
        "cash_model": "inside",
        "base_currency": "ILS",
    }
    fields.update(overrides)
    account = Account(**fields)
    session.add(account)
    session.flush()
    return account


@pytest.mark.parametrize(
    "value",
    [
        Decimal("12345678901234.12345678"),  # 22 significant digits: float would round this
        Decimal("-0.00000001"),
        Decimal("0"),
        Decimal("100"),
        Decimal("999999999999999999.999999999999"),
        Decimal("0.000000000001"),  # all 12 places
        Decimal("-999999999999999999.999999999999"),
        Decimal("1.500000000000"),  # trailing zeros: NUMERIC pads to 12 places, read back as 1.5
        Decimal("-100.000000000000"),
    ],
)
def test_money_round_trips_exactly(session: Session, value: Decimal) -> None:
    account = make_account(session, manual_cash_balance=value)
    session.commit()
    session.expire_all()
    loaded = session.get(Account, account.id)
    assert loaded is not None
    assert loaded.manual_cash_balance == value
    assert isinstance(loaded.manual_cash_balance, Decimal)


def test_money_rejects_float() -> None:
    with pytest.raises(TypeError, match="must be Decimal"):
        Money().process_bind_param(1.1, SQLITE)


@pytest.mark.parametrize("value", [Decimal("NaN"), Decimal("Infinity")])
def test_money_rejects_non_finite(value: Decimal) -> None:
    with pytest.raises(ValueError, match="finite"):
        Money().process_bind_param(value, SQLITE)


def test_money_scale_counts_significant_places_only() -> None:
    # Kraken-style values: 10 decimals, trailing zeros don't count.
    assert Money().process_bind_param(Decimal("0.0012345678"), SQLITE) == "0.0012345678"
    assert Money().process_bind_param(Decimal("0.123456789012"), SQLITE) == "0.123456789012"
    assert Money().process_bind_param(Decimal("1." + "0" * 39), SQLITE) == "1"
    with pytest.raises(ValueError, match="decimal places"):
        Money().process_bind_param(Decimal("0.0000000000001"), SQLITE)


def test_money_integer_digits_limited_on_every_backend() -> None:
    biggest = Decimal("999999999999999999.999999999999")  # 18 + 12 digits
    assert Money().process_bind_param(biggest, SQLITE) == str(biggest)
    for dialect in (SQLITE, POSTGRES):
        with pytest.raises(ValueError, match="integer digits"):
            Money().process_bind_param(Decimal("1E+18"), dialect)


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        ("-0", "0"),
        ("-0.00", "0"),
        ("0E-40", "0"),
        ("1.50", "1.5"),
        ("-12.3400", "-12.34"),
        ("1E+3", "1000"),
        ("100", "100"),
    ],
)
def test_money_is_stored_canonically(value: str, stored: str) -> None:
    assert Money().process_bind_param(Decimal(value), SQLITE) == stored
    assert Money().process_bind_param(Decimal(value), POSTGRES) == Decimal(stored)
    assert Money().process_result_value(stored, SQLITE) == Decimal(stored)


def test_money_cannot_be_ordered_in_sql() -> None:
    col = Account.manual_cash_balance
    for expr in (
        lambda: col > Decimal(9),
        lambda: col >= Decimal(9),
        lambda: col < Decimal(9),
        lambda: col <= Decimal(9),
        lambda: col.between(Decimal(0), Decimal(1)),
        lambda: col.desc(),
        lambda: col.asc(),
    ):
        with pytest.raises(MoneyComparisonError):
            expr()


def test_money_equality_works_in_sql(session: Session) -> None:
    for i, raw in enumerate(["1.50", "-0", "10", "9", "100"]):
        make_account(session, external_account_no=str(i), manual_cash_balance=Decimal(raw))
    session.commit()

    def numbers(where: ColumnElement[bool]) -> list[str | None]:
        return sorted(session.scalars(select(Account.external_account_no).where(where)).all())

    col = Account.manual_cash_balance
    assert numbers(col == Decimal("1.5")) == ["0"]  # stored canonically, so 1.50 == 1.5
    assert numbers(col == Decimal("0.000")) == ["1"]  # -0 stored as 0
    assert numbers(col.in_([Decimal("10.0"), Decimal("9")])) == ["2", "3"]
    assert len(numbers(col != Decimal("100"))) == 4
    assert numbers(col.is_(None)) == []
    assert numbers(col == None) == []  # noqa: E711


def test_orm_update_and_delete_on_money_columns(session: Session) -> None:
    account = make_account(session, manual_cash_balance=Decimal("1"))
    session.commit()
    for sync in ("auto", "evaluate", "fetch", False):
        session.execute(
            update(Account)
            .where(Account.id == account.id)
            .values(manual_cash_balance=Decimal("4.20")),
            execution_options={"synchronize_session": sync},
        )
        session.commit()
        assert session.get(Account, account.id).manual_cash_balance == Decimal("4.2")  # type: ignore[union-attr]
    session.execute(
        delete(Account).where(Account.manual_cash_balance == Decimal("4.2")),
        execution_options={"synchronize_session": "auto"},
    )
    session.commit()
    assert session.get(Account, account.id) is None


def test_money_none_passes_through() -> None:
    assert Money().process_bind_param(None, SQLITE) is None
    assert Money().process_result_value(None, SQLITE) is None


def test_money_dialect_impls() -> None:
    assert isinstance(Money().load_dialect_impl(SQLITE), String)
    pg = Money().load_dialect_impl(POSTGRES)
    assert isinstance(pg, Numeric)
    assert (pg.precision, pg.scale) == (30, 12)
    assert Money().process_bind_param(Decimal("1.5"), POSTGRES) == Decimal("1.5")
    assert Money().process_result_value(Decimal("1.5"), POSTGRES) == Decimal("1.5")


def test_money_sqlite_storage_is_plain_decimal_string() -> None:
    assert Money().process_bind_param(Decimal("1E+3"), SQLITE) == "1000"
    assert Money().process_bind_param(Decimal("1E-12"), SQLITE) == "0.000000000001"


def test_utc_datetime_converts_to_utc() -> None:
    israel = timezone(timedelta(hours=3))
    stored = UTCDateTime().process_bind_param(datetime(2026, 1, 1, 12, tzinfo=israel), SQLITE)
    assert stored == datetime(2026, 1, 1, 9)
    loaded = UTCDateTime().process_result_value(stored, SQLITE)
    assert loaded == datetime(2026, 1, 1, 9, tzinfo=UTC)


def test_utc_datetime_rejects_naive() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        UTCDateTime().process_bind_param(datetime(2026, 1, 1), SQLITE)


def test_utc_datetime_none_and_aware_results() -> None:
    assert UTCDateTime().process_bind_param(None, SQLITE) is None
    assert UTCDateTime().process_result_value(None, SQLITE) is None
    aware = datetime(2026, 1, 1, 12, tzinfo=timezone(timedelta(hours=2)))
    assert UTCDateTime().process_result_value(aware, POSTGRES) == datetime(
        2026, 1, 1, 10, tzinfo=UTC
    )


def test_money_column_is_numeric_on_postgres(session: Session) -> None:
    """On Postgres (TIK_TEST_PG_URL, the `postgres` CI job) money is NUMERIC(30, 12), not text."""
    if session.get_bind().dialect.name != "postgresql":
        pytest.skip("SQLite stores money as canonical text")
    column = next(
        c
        for c in inspect(session.get_bind()).get_columns("accounts")
        if c["name"] == "manual_cash_balance"
    )
    assert isinstance(column["type"], Numeric)
    assert (column["type"].precision, column["type"].scale) == (30, 12)
    account = make_account(session, manual_cash_balance=Decimal("1.5"))
    session.commit()
    raw = session.execute(
        text("SELECT manual_cash_balance::text FROM accounts WHERE id = :id"), {"id": account.id}
    ).scalar_one()
    assert raw == "1.500000000000"  # stored padded, read back canonical
    session.expire_all()
    loaded = session.get(Account, account.id)
    assert loaded is not None and loaded.manual_cash_balance == Decimal("1.5")
    assert str(loaded.manual_cash_balance) == "1.5"


@pytest.mark.parametrize(
    ("given", "kept"),
    [("1.5", "1.5"), ("1.50", "1.5"), ("1000", "1000"), ("1E+3", "1000"), ("10.0", "10"),
     ("-0.00", "0"), ("0E+5", "0"), ("-7", "-7"), ("-0.0100", "-0.01"),
     ("123456789012345678.123456789012", "123456789012345678.123456789012")],
)  # fmt: skip
def test_a_value_has_one_canonical_form(given: str, kept: str) -> None:
    assert str(canonical(Decimal(given))) == kept
