"""Column types that keep money exact and timestamps in UTC on every backend."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import DateTime, Dialect, Numeric, String
from sqlalchemy.sql import operators
from sqlalchemy.types import TypeDecorator, TypeEngine

MONEY_SCALE = 12  # Kraken ledgers carry up to 10 significant decimal places
MONEY_PRECISION = 30  # so up to 18 integer digits

# Values are stored canonically, so equality works in SQL. Ordering would compare text on SQLite
# ("10" < "9"), so ordering operators are blocked: compare in Python instead.
_BLOCKED_OPERATORS = {
    operators.lt,
    operators.le,
    operators.gt,
    operators.ge,
    operators.between_op,
    operators.not_between_op,
    operators.asc_op,
    operators.desc_op,
}


def canonical(value: Decimal) -> Decimal:
    """The value with trailing zeros removed and -0 as 0, exactly (no context rounding).

    One value has one representation, so stored text compares equal exactly when the numbers do.
    """
    sign, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)
    if digits[-1] and exponent <= 0:
        return value  # as nearly every stored value is: this runs for each one read
    if not any(digits):
        return Decimal(0)
    stripped = "".join(map(str, digits)).rstrip("0")
    exponent += len(digits) - len(stripped)
    if exponent > 0:  # keep integers in plain form: 1E+3 -> 1000
        stripped += "0" * exponent
        exponent = 0
    return Decimal((sign, tuple(int(d) for d in stripped), exponent))


def _digit_counts(value: Decimal) -> tuple[int, int]:
    """(significant decimal places, integer digits), exactly. Decimal.normalize() would round
    to the context precision, so count from the digit tuple instead."""
    _, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)
    trailing_zeros = len(digits) - len("".join(map(str, digits)).rstrip("0"))
    decimals = max(0, -(exponent + trailing_zeros)) if any(digits) else 0
    integer_digits = max(0, len(digits) + exponent) if any(digits) else 0
    return decimals, integer_digits


class MoneyComparisonError(TypeError):
    pass


class Money(TypeDecorator[Decimal]):
    """An exact Decimal with at most 12 significant decimal places and 18 integer digits.

    SQLite has no decimal type and would round-trip through float, so there the value is stored
    as a canonical decimal string (no trailing zeros, -0 as 0). Elsewhere it is NUMERIC(30, 12).
    Floats, NaN and values that don't fit are rejected, never rounded. Equality works in SQL;
    ordering (<, >, BETWEEN, ORDER BY via asc/desc) raises MoneyComparisonError: compare in
    Python. Values read back are canonical, so 1.50 comes back as 1.5.
    """

    impl = Numeric
    cache_ok = True

    class comparator_factory(TypeDecorator.Comparator[Decimal]):
        def operate(self, op: Any, *other: Any, **kwargs: Any) -> Any:
            if op in _BLOCKED_OPERATORS:
                raise MoneyComparisonError(
                    f"money columns can't be compared or ordered in SQL ({op.__name__}); "
                    "compare in Python"
                )
            return super().operate(op, *other, **kwargs)

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(48))
        return dialect.type_descriptor(Numeric(MONEY_PRECISION, MONEY_SCALE, asdecimal=True))

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        if not isinstance(value, Decimal):
            raise TypeError(f"money must be Decimal, got {type(value).__name__}: {value!r}")
        if not value.is_finite():
            raise ValueError(f"money must be finite, got {value}")
        decimals, integer_digits = _digit_counts(value)
        if decimals > MONEY_SCALE:
            raise ValueError(f"money has more than {MONEY_SCALE} decimal places: {value}")
        if integer_digits > MONEY_PRECISION - MONEY_SCALE:
            raise ValueError(
                f"money has more than {MONEY_PRECISION - MONEY_SCALE} integer digits: {value}"
            )
        value = canonical(value)
        if dialect.name == "sqlite":
            return format(value, "f")
        return value

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        return canonical(value if isinstance(value, Decimal) else Decimal(str(value)))


class UTCDateTime(TypeDecorator[datetime]):
    """A timezone-aware UTC datetime. Naive datetimes are rejected."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise ValueError(f"timestamp must be timezone-aware, got {value!r}")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        assert isinstance(value, datetime)
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
