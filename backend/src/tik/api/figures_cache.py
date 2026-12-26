"""The analytics responses and the Data checks, stored (old#528, old#557; docs/plan/10-analytics.md,
"The stored figures").

A response depends on the portfolio's rows, the shared market data, the day and the code. Each
cached endpoint's response is stored once per (portfolio, endpoint, normalised query parameters)
with the three stamps it was computed under: the data version (`dataversion.version_of`: on
Postgres a counter that every committed write to a table the figures read moves, from any
process), today's date (the server's and Israel's: the figures run "to today") and the code
version. A row is served only while all three still equal the current ones; otherwise the
request computes, stores and returns it. A stored response goes through its model again and is
serialised as a fresh one would be, so the bytes sent are the same and the OpenAPI schema is
unchanged.

On SQLite the cache is off (`token` is None): a row written to the file moves the file change
counter that is SQLite's data version, so every write of a row would invalidate every stored one
and make every open page refetch. SQLite is the local CLI and app, which has no wait to remove.

The race rule: the data version is read before any data the figures use (and the session's
loaded objects are dropped, so they are read again after it), and the row is stored under that
version. A write during the computation then only makes the row look older than it is, never
newer. Errors are never stored (an exception leaves `cached` before the store), and a failure
to read or write a row is logged (its type only) and the computed answer returned anyway.

Every read and write names the portfolio. No endpoint varies by user (they take the portfolio
and query parameters only), so the user isn't part of the key; the one thing a Data check reads
about the user (whether they are an admin: the same-fund pairs) is one of its parameters.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy import Engine, delete, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from tik import __version__, version
from tik.analytics.property_value import TRIED
from tik.api.routes.dataversion import version_of
from tik.db.models import AnalyticsCache
from tik.db.session import Database
from tik.reconcile.freshness import local_today

log = logging.getLogger(__name__)

KEEP_UNUSED = timedelta(days=7)  # a row nobody asked for in this long is dropped when one is stored


def token(session: Session) -> str | None:
    """The cache's data version, or None when the cache is off (SQLite, or a database without
    the counter)."""
    engine = session.get_bind().engine
    if engine.dialect.name != "postgresql":
        return None
    found = version_of(engine.url.render_as_string(hide_password=False), session)
    return None if found == "static" else found


def enabled(db: Database) -> bool:
    """Whether this database can have stored figures at all (Postgres), without touching it."""
    return db.engine.dialect.name == "postgresql"


def today() -> str:
    """The server's date and Israel's: the routes use the first, holdings dates the second."""
    return f"{date.today().isoformat()}|{local_today().isoformat()}"


def code_version() -> str:
    return version.commit() or __version__


def _normal(value: object) -> object:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, date):
        return value.isoformat()
    return value


def normalised(params: dict[str, object]) -> str:
    """Every parameter, defaults included, in one fixed text: enums by value, dates in ISO."""
    return json.dumps({k: _normal(v) for k, v in params.items()}, sort_keys=True)


_flights: dict[tuple[int, str, str], tuple[threading.Lock, int]] = {}
_flights_guard = threading.Lock()


@contextlib.contextmanager
def _single_flight(key: tuple[int, str, str]) -> Iterator[None]:
    """One computation of a key at a time in this process: a request that finds the warmer (or
    another request) computing the same figures waits, then looks again."""
    with _flights_guard:
        lock, users = _flights.get(key) or (threading.Lock(), 0)
        _flights[key] = (lock, users + 1)
    try:
        with lock:
            yield
    finally:
        with _flights_guard:
            lock, users = _flights[key]
            if users <= 1:
                del _flights[key]
            else:
                _flights[key] = (lock, users - 1)


_adapters: dict[Any, TypeAdapter[Any]] = {}


def _adapter(model: Any) -> TypeAdapter[Any]:
    """The response type's adapter, built once (a list of models has no methods of its own)."""
    found = _adapters.get(model)
    if found is None:
        found = _adapters[model] = TypeAdapter(model)
    return found


def _lookup[M](
    engine: Engine, key: tuple[int, str, str], stamps: tuple[str, str, str], model: type[M]
) -> M | None:
    portfolio_id, endpoint, params = key
    with Session(engine, expire_on_commit=False) as own:
        row = own.scalar(
            select(AnalyticsCache).where(
                AnalyticsCache.portfolio_id == portfolio_id,
                AnalyticsCache.endpoint == endpoint,
                AnalyticsCache.params == params,
            )
        )
        if row is None or (row.data_version, row.today, row.code_version) != stamps:
            return None
        found: M = _adapter(model).validate_json(row.body)
        return found


def _store(
    engine: Engine, key: tuple[int, str, str], stamps: tuple[str, str, str], body: str
) -> None:
    portfolio_id, endpoint, params = key
    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as own:
        dialect = own.get_bind().dialect.name
        insert = (postgresql if dialect == "postgresql" else sqlite).insert(AnalyticsCache)
        values = {
            "portfolio_id": portfolio_id, "endpoint": endpoint, "params": params,
            "data_version": stamps[0], "today": stamps[1], "code_version": stamps[2],
            "body": body, "computed_at": now,
        }  # fmt: skip
        own.execute(
            insert.values(**values).on_conflict_do_update(
                index_elements=["portfolio_id", "endpoint", "params"],
                set_={
                    k: v
                    for k, v in values.items()
                    if k not in {"portfolio_id", "endpoint", "params"}
                },
            )
        )
        # Rows for parameters nobody asks for any more would stay forever.
        own.execute(
            delete(AnalyticsCache).where(
                AnalyticsCache.portfolio_id == portfolio_id,
                AnalyticsCache.computed_at < now - KEEP_UNUSED,
            )
        )
        own.commit()


def cached[M](
    session: Session,
    portfolio_id: int,
    endpoint: str,
    params: dict[str, Any],
    model: type[M],
    compute: Callable[[], M],
) -> M:
    """The response of `endpoint` for these parameters: the stored one while it is current, else
    `compute()`, stored. `model` is the response's type: a model, or a list of one (the Data
    checks, old#557). `session` is the caller's (a request's): it is rolled back after a
    computation, never committed. Never fails because of the cache."""
    if session.info.get("uncached") or TRIED in session.info:  # a trial's are nobody's figures
        return compute()
    version_token = token(session)
    if version_token is None:
        return compute()
    engine = session.get_bind().engine
    # The version first, then everything the caller already loaded is read again. Ending the
    # read transaction also hands its connection back, so a request never holds one while it
    # looks up, waits for another computation of the same key, or stores (a fresh transaction
    # still reads only data committed after the version was read).
    session.rollback()
    key = (portfolio_id, endpoint, normalised(params))
    stamps = (version_token, today(), code_version())
    hit = _try_lookup(engine, key, stamps, model)
    if hit is not None:
        return hit
    with _single_flight(key):
        hit = _try_lookup(engine, key, stamps, model)
        if hit is not None:
            return hit
        found = compute()
        session.rollback()  # ends the read transaction; nothing it touched is kept
        try:
            _store(engine, key, stamps, _adapter(model).dump_json(found).decode())
        except Exception as e:  # type only: the answer is right, only its storing failed
            log.warning("couldn't store the %s figures (%s)", endpoint, type(e).__name__)
        return found


@contextlib.contextmanager
def uncached(session: Session) -> Iterator[None]:
    """Within it, `cached` computes from this session's own transaction, and leaves the session
    alone. For a change that checks under a lock what it is about to answer: a stored answer may
    be from before the lock, and looking for one ends the transaction and with it the lock."""
    session.info["uncached"] = True
    try:
        yield
    finally:
        del session.info["uncached"]


def _try_lookup[M](
    engine: Engine, key: tuple[int, str, str], stamps: tuple[str, str, str], model: type[M]
) -> M | None:
    try:
        return _lookup(engine, key, stamps, model)
    except Exception as e:  # type only
        log.warning("couldn't read the %s figures (%s)", key[1], type(e).__name__)
        return None
