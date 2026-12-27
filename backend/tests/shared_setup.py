"""Work that gives every test the same result, done once per test process (#549).

A pytest plugin (tests/conftest.py loads it). Each test makes its own database and usually its own
app, and SQLAlchemy, FastAPI and Alembic keep what they worked out with the engine, the app or the
config, so each test paid for all of it again. Here it is kept by what it was made from instead:

- the SQL of a statement, by the kind of database (`_share_sql`);
- a route's parameters and dependencies, by the route's function (`_share_routes`);
- the migration files, by their folder (`_share_migration_files`);
- the text of a PDF, by its bytes (`_share_pdf_text`).

Nothing a test wrote is kept: only what the code and the committed files say. What is shared across
the processes of a run (the demo) is in `tests/demo/shared.py`.
"""

from collections.abc import Callable, Hashable
from functools import cached_property
from hashlib import sha256
from typing import Any

import fastapi.routing
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.util import LRUCache

from tik.importers import base

# --- the SQL of a statement ----------------------------------------------------------------------

# What a dialect's SQL and conversions depend on, besides its class. Some are set when it first
# connects; one that hasn't yet only equals others that haven't.
_SETTINGS = (
    "paramstyle",
    "server_version_info",
    "default_schema_name",
    "max_identifier_length",
    "native_datetime",
    "use_insertmanyvalues",
    "insertmanyvalues_page_size",
    "insertmanyvalues_max_parameters",
    "supports_native_boolean",
    "update_returning",
    "delete_returning",
    "insert_returning",
    "_backslash_escapes",
    "_json_serializer",
    "_json_deserializer",
    "_has_native_hstore",
)
_SQL: LRUCache[Any, Any] = LRUCache(5000)


def _same_dialect(self: Any, other: object) -> bool:
    return self is other or (
        type(self) is type(other)
        and all(getattr(self, name, None) == getattr(other, name, None) for name in _SETTINGS)
    )


def _share_sql() -> None:
    """SQLAlchemy keeps compiled statements per engine, by a key that starts with the dialect: two
    engines' dialects with the same settings are equal here, and the engines share one store."""
    for dialect in (SQLiteDialect_pysqlite, PGDialect_psycopg):
        dialect.__eq__ = _same_dialect  # type: ignore[assignment,method-assign]
        dialect.__hash__ = lambda self: hash(type(self))  # type: ignore[assignment,method-assign]
    init = Engine.__init__

    # `create_engine` reads which options an engine takes from this signature.
    def sharing(
        self: Engine,
        pool: Any,
        dialect: Any,
        url: Any,
        logging_name: Any = None,
        echo: Any = None,
        query_cache_size: int = 500,
        execution_options: Any = None,
        hide_parameters: bool = False,
    ) -> None:
        init(self, pool, dialect, url, logging_name, echo, query_cache_size,
             execution_options, hide_parameters)  # fmt: skip
        self.update_execution_options(compiled_cache=_SQL)

    Engine.__init__ = sharing  # type: ignore[method-assign]


# --- a route's parameters and dependencies -------------------------------------------------------


def _share_routes() -> None:
    """Every app works out the parameters of all its routes on its first request, from the same
    functions. The answer is only read afterwards."""
    build: Callable[..., Any] = fastapi.routing._build_dependant_with_parameterless_dependencies
    kept: dict[Hashable, Any] = {}

    def once(*, path: str, call: Callable[..., Any], dependencies: Any) -> Any:
        # The `Depends` are compared by which one they are; `kept` holds them, so no id is reused.
        key = (path, call, *map(id, dependencies))
        if key not in kept:
            kept[key] = (
                build(path=path, call=call, dependencies=dependencies),
                list(dependencies),
            )
        return kept[key][0]

    fastapi.routing._build_dependant_with_parameterless_dependencies = once


# --- the migration files -------------------------------------------------------------------------


def _share_migration_files() -> None:
    """Alembic imports every revision for each command, also to find that there is nothing to do."""
    read = ScriptDirectory.from_config
    kept: dict[str | None, ScriptDirectory] = {}

    def once(config: Config) -> ScriptDirectory:
        folder = config.get_main_option("script_location")
        if folder not in kept:
            kept[folder] = read(config)
        return kept[folder]

    ScriptDirectory.from_config = once  # type: ignore[method-assign,assignment]


# --- the text of a PDF ---------------------------------------------------------------------------


def _share_pdf_text() -> None:
    """The same synthetic PDFs are read again at each step of each import. One that can't be read
    isn't kept: reading it also says why."""
    pages = base.ReportFile.__dict__["_pdf_pages"]
    assert isinstance(pages, cached_property)
    read = pages.func
    kept: LRUCache[Any, Any] = LRUCache(500)

    def once(file: base.ReportFile) -> Any:
        # `page_text` too: a test may replace it.
        key = (file.suffix, sha256(file.data).digest(), base.page_text)
        found = kept.get(key)
        if found is None:
            found = read(file)
            if found:
                kept[key] = found
        return found

    pages.func = once


_share_sql()
_share_routes()
_share_migration_files()
_share_pdf_text()
