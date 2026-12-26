"""Declarative base with a constraint naming convention (needed for SQLite batch migrations)."""

from enum import StrEnum
from typing import Any

from sqlalchemy import Enum, MetaData, String, event, inspect
from sqlalchemy.orm import DeclarativeBase, Mapper

from tik.text import strip_nul

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# Tables the code no longer uses, left in the database until a later release drops them: the
# previous release still uses them, and a rollback must work (AGENTS.md, "Migrations"). `alembic
# check` and autogenerate ignore them. None at the moment.
RETIRED_TABLES: frozenset[str] = frozenset()
# The same for columns, as "table.column". Leaving the model is the first step: a mapped column is
# in every query of its table, so a release that still maps it breaks once it is dropped. Each is
# nullable or has a server default, since new rows no longer name it. #313 drops this one, once no
# release in use, or that a rollback goes back to, maps it.
RETIRED_COLUMNS: frozenset[str] = frozenset({"security_claims.newest_security"})


def str_enum(enum_cls: type[StrEnum], name: str) -> Enum:
    """Store a StrEnum by value as VARCHAR with a CHECK constraint (portable, no native enum)."""
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda cls: [member.value for member in cls],
        validate_strings=True,
    )


class ValueTooLong(ValueError):
    """A value too long for its column and not one tik may cut. Names the column, never the
    value (it may be report text)."""

    def __init__(self, column: str) -> None:
        super().__init__(f"a value is too long for {column}")
        self.column = column


# Columns holding text only for display (a name, a label, a route), where a cut loses nothing a
# match depends on. Every other bounded column (a key, a symbol, a number, a fingerprint, a tag's
# key, a URL) is never cut: its value would stand for something else, so a longer one is refused
# (`ValueTooLong`) and the file or request that brought it fails.
CUT_COLUMNS = frozenset(
    {
        "portfolios.name",
        "users.name",
        "accounts.display_name",
        "securities.name",
        "fund_metadata.source",
        "security_classifications.manager",
        "imports.file_name",
        "error_log.code",
        "error_log.stage",
        "error_log.route",
        "error_log.app_version",
        "feedback.route",
        "feedback.theme",
        "feedback.pointer",
        "feedback.app_version",
        "feedback.server_version",
    }
)
_LIMITS: dict[Mapper[Any], list[tuple[str, int | None, bool, str]]] = {}


def _clean_strings(mapper: Mapper[Any], _connection: object, target: object) -> None:
    """Postgres refuses a NUL in text and a string longer than its column (SQLite takes both).
    Each text written through the ORM leaves without NUL; a display-only `String(N)` one is cut to
    N (`CUT_COLUMNS`), any other too long raises `ValueTooLong`. Core inserts bypass this: their
    sources strip NUL themselves."""
    state = inspect(target)  # an update checks only what changed: old rows may be over-long
    columns = _LIMITS.get(mapper)
    if columns is None:
        columns = _LIMITS[mapper] = []
        for attr in mapper.column_attrs:
            col = attr.columns[0]
            if isinstance(col.type, String) and not isinstance(col.type, Enum):
                where = f"{getattr(mapper.local_table, 'name', '?')}.{col.name}"
                columns.append((attr.key, col.type.length, where in CUT_COLUMNS, where))
    for key, limit, may_cut, where in columns:
        value = vars(target).get(key)  # never loads an expired attribute during a flush
        if isinstance(value, str) and (
            state.transient or state.pending or state.attrs[key].history.has_changes()
        ):
            clean = strip_nul(value)
            if limit is not None and len(clean) > limit:
                if not may_cut:
                    raise ValueTooLong(where)
                clean = clean[:limit]
            if clean != value:
                setattr(target, key, clean)


event.listen(Base, "before_insert", _clean_strings, propagate=True)
event.listen(Base, "before_update", _clean_strings, propagate=True)
