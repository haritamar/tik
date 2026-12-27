import ipaddress
import os
import shutil
import socket
import sqlite3
import threading
import traceback
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Any

# Before anything imports openpyxl (tik.demo's writers do): `make_synthetic` says why.
os.environ["OPENPYXL_LXML"] = "False"

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, event, pool, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from tik.config import Settings, get_settings, sqlite_url
from tik.db.migrate import alembic_config
from tik.db.models import Base
from tik.db.session import Database, make_engine, sqlite_path

from .demo.shared import SharedDemo, database_names, shared_demo
from .fake_storage import FakeBucket, FakeBuckets

# `--part=N/M`; no whole run in a headless worker's worktree; work shared between tests
pytest_plugins = ["tests.parts", "tests.whole_suite", "tests.shared_setup"]


@event.listens_for(Engine, "connect")
def _no_fsync(dbapi_connection: Any, _record: Any) -> None:
    """Tests never need a commit to survive a power cut: skip SQLite's fsync on every commit,
    which costs far more on CI's Linux disks than on a Mac."""
    if type(dbapi_connection).__module__.startswith("sqlite3"):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA synchronous=OFF")
        cursor.close()


# TIK_TEST_PG_URL: a Postgres server (any database on it, e.g. .../postgres) the tests may create
# and drop databases on. Set, every test gets its own database there (a copy of one built by
# alembic once per worker) instead of a SQLite file; unset, tests use SQLite. See `just test-pg`.
PG_URL = os.environ.get("TIK_TEST_PG_URL")


# Tests that are about Postgres by what they already say: marked `postgres` without saying it too.
POSTGRES_KINDS = {"postgres_only", "real_migrations"}


@pytest.hookimpl(tryfirst=True)  # before `-m` picks by marker
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if any(item.get_closest_marker(kind) for kind in POSTGRES_KINDS):
            item.add_marker("postgres")


def _pg_admin() -> Engine:
    assert PG_URL
    return create_engine(PG_URL, isolation_level="AUTOCOMMIT", poolclass=pool.NullPool)


def _pg_url_of(name: str) -> str:
    assert PG_URL
    return make_url(PG_URL).set(database=name).render_as_string(hide_password=False)


def _pg_name() -> str:
    return f"tik_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}_{uuid.uuid4().hex[:10]}"


def _pg_create(template: str | None = None, name: str | None = None) -> str:
    """A new database on the test server, from `template` when given. Returns its name."""
    name = name or _pg_name()
    sql = f'CREATE DATABASE "{name}"' + (f' TEMPLATE "{template}"' if template else "")
    engine = _pg_admin()
    with engine.connect() as conn:
        conn.execute(text(sql))
    engine.dispose()
    return name


def _pg_drop(name: str) -> None:
    engine = _pg_admin()
    with engine.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    engine.dispose()


# Databases named but not created yet, with the template of each: a test's database is made when
# something first connects to it, since many tests never do.
_pg_pending: dict[str, str | None] = {}
_pg_pending_lock = threading.Lock()


@event.listens_for(Engine, "do_connect")
def _pg_create_on_connect(_dialect: Any, _record: Any, _cargs: Any, cparams: Any) -> None:
    name = cparams.get("dbname")
    if name not in _pg_pending:
        return
    with _pg_pending_lock:  # another thread's first connection waits until the database is there
        if name in _pg_pending:
            _pg_create(_pg_pending[name], name)
            del _pg_pending[name]


@pytest.fixture(scope="session")
def pg_template() -> Iterator[str | None]:
    """A Postgres database upgraded to head by the real migrations, built once per worker."""
    if PG_URL is None:
        yield None
        return
    name = _pg_create()
    cfg = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    cfg.attributes["db_url"] = _pg_url_of(name)
    command.upgrade(cfg, "head")
    yield name
    _pg_drop(name)


@pytest.fixture(scope="session")
def migrated_template(tmp_path_factory: pytest.TempPathFactory) -> Callable[[], Path]:
    """A SQLite file upgraded to head, built once per worker on first use."""
    built: list[Path] = []
    upgrade = command.upgrade  # the real one: captured before any test patches it

    def template() -> Path:
        if not built:
            path = tmp_path_factory.mktemp("template") / "tik.db"
            cfg = Config(str(Path(__file__).parents[1] / "alembic.ini"))
            cfg.attributes["db_url"] = sqlite_url(path)
            upgrade(cfg, "head")
            built.append(path)
        return built[0]

    return template


@pytest.fixture(autouse=True)
def local_test_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """A browser on the local app has Host `localhost` and sends `X-Tik-Csrf` (old#633): every
    TestClient does too, unless the test says otherwise (a hosted app, which has its own checks
    and tests them with the client's own headers, is left as it is)."""
    from fastapi.testclient import TestClient

    original = TestClient.__init__

    def init(self: TestClient, app: Any, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("base_url", "http://localhost")
        auth = getattr(getattr(app, "state", None), "auth", None)
        if auth is not None and not auth.sign_in:
            kwargs["headers"] = {"X-Tik-Csrf": "1", **(kwargs.get("headers") or {})}
        original(self, app, *args, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", init)


@pytest.fixture(autouse=True)
def no_leftover_jobs() -> Iterator[None]:
    """`marketdata._running` is process-wide: a test that claims a job and never finishes it would
    make a later test in the same worker see that job as live."""
    from tik.api.routes import marketdata

    marketdata._running.clear()
    marketdata._claimed.clear()
    yield
    marketdata._running.clear()
    marketdata._claimed.clear()


@pytest.fixture(autouse=True)
def no_ticker_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refresh job searches Yahoo for a foreign security's ticker (old#547): no network in
    tests, so a refresh that isn't given a search finds nothing."""
    monkeypatch.setattr("tik.marketdata.refresh.yahoo_search", lambda query: [])


@pytest.fixture(autouse=True)
def no_bond_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refresh job asks OpenFIGI what a foreign security is (#38): no network in tests, so a
    refresh that isn't given a `post` finds that it knows nothing."""

    def nothing(path: str, body: Any) -> Any:
        return (
            [{"warning": "none"} for _ in body] if path == "mapping" else {"total": 0, "data": []}
        )

    monkeypatch.setattr("tik.marketdata.refresh.http_post", nothing)


@pytest.fixture(autouse=True)
def no_remembered_bucket_files() -> Iterator[None]:
    """The bucket files found present are remembered process-wide (`raw_store._found`); each test
    gets a fresh fake bucket under the same name."""
    from tik.ingest.raw_store import forget_found

    forget_found()
    yield
    forget_found()


@pytest.fixture(autouse=True)
def no_settling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The import queue's worker recomputes a due preview at once (it waits a few seconds for a run
    of commits to end, in production), so a test reads it right after the change."""
    monkeypatch.setattr("tik.ingest.queue.SETTLE", timedelta(0))
    monkeypatch.setattr("tik.api.import_queue.IDLE_WAIT", 0.01)


@pytest.fixture(autouse=True)
def worker_before_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """Locally a request starts the import queue's worker as a thread (old#524) that outlives it; a
    test waits for it, so a test client's `post` returns once the worker is done, as it did when
    the worker was the request's background task."""
    from tik.api import import_queue

    def start_and_wait(db: Any, settings: Any, job_id: int) -> None:
        import_queue._start_thread(db, settings, job_id).join(timeout=120)

    monkeypatch.setattr(import_queue, "_start_after_response", start_and_wait)


def _revision(path: Path) -> str | None:
    """The revision a SQLite file is at; None when it doesn't say."""
    with closing(sqlite3.connect(path)) as connection:
        try:
            rows = connection.execute("SELECT version_num FROM alembic_version").fetchall()
        except sqlite3.DatabaseError:  # no such table, or not a database: Alembic says so
            return None
    return rows[0][0] if len(rows) == 1 else None


@pytest.fixture(autouse=True)
def upgrade_from_template(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    migrated_template: Callable[[], Path],
) -> None:
    """Upgrading a new database to head copies the template instead of replaying every revision, and
    upgrading one that is at head already does nothing, as Alembic would find after reading every
    revision. The seed sync and the backfills in migrate() still run. test_migrations.py and the
    `migrations` CI job replay the revisions for real."""
    if request.node.get_closest_marker("real_migrations"):
        return
    upgrade = command.upgrade
    head = ScriptDirectory.from_config(alembic_config("sqlite://")).get_current_head()

    def from_template(config: Config, revision: str, *args: Any, **kwargs: Any) -> None:
        url = config.attributes.get("db_url")
        path = sqlite_path(url) if isinstance(url, str) else None
        if revision == "head" and path is not None:
            if not path.exists() or not path.stat().st_size:
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(migrated_template(), path)
                return
            if _revision(path) == head:
                return
        elif revision == "head" and url and _pg_pending.get(str(make_url(url).database)):
            return  # made from the template when something first connects
        upgrade(config, revision, *args, **kwargs)

    monkeypatch.setattr(command, "upgrade", from_template)


@pytest.fixture(autouse=True)
def isolated_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    """Never let a test touch the real data/ directory."""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("TIK_DATA_DIR", str(data_dir))
    monkeypatch.delenv("TIK_DB_URL", raising=False)
    monkeypatch.delenv("TIK_RAW_STORE", raising=False)
    local = ("TIK_MODE", "TIK_AUTH", "TIK_ALLOW_NETWORK", "K_SERVICE")  # the local mode
    for name in (
        *local,
        "TIK_CONNECTOR",
        "TIK_TASK_RUNNER",
        "TIK_TASK_JOB",
        "TIK_STORAGE",
        "TIK_RAW_BUCKET",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TIK_AUTO_REFRESH", "0")  # no refresh at app start (the network)
    monkeypatch.setenv("TIK_ADDRESS_LOOKUP", "0")  # nor a property's address looked up
    # This machine's lock ID: not ~/.config, and outside tmp_path (tests list its files).
    machine = tmp_path_factory.mktemp("machine") / "machine-id"
    monkeypatch.setenv("TIK_MACHINE_ID_FILE", str(machine))
    return data_dir


@pytest.fixture(autouse=True)
def postgres_db(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    isolated_env: Path,
    pg_template: str | None,
) -> Iterator[None]:
    """With TIK_TEST_PG_URL set, point TIK_DB_URL at a database of this test's own: an empty one
    for the migration tests, otherwise a copy of the migrated template. It is created when
    SQLAlchemy first connects to it, so a subprocess or psycopg can't be the first to."""
    if pg_template is None:
        if request.node.get_closest_marker("postgres_only"):
            pytest.skip("needs Postgres (TIK_TEST_PG_URL)")
        yield
        return
    if request.node.get_closest_marker("sqlite_only"):
        pytest.skip("SQLite only")
    empty = request.node.get_closest_marker("real_migrations") is not None
    name = _pg_name()
    _pg_pending[name] = None if empty else pg_template
    monkeypatch.setenv("TIK_DB_URL", _pg_url_of(name))
    try:
        yield
    finally:
        with _pg_pending_lock:
            created = name not in _pg_pending
            _pg_pending.pop(name, None)
        if created:
            _pg_drop(name)


def _demos_folder(factory: pytest.TempPathFactory) -> Path:
    """Where the run's shared demos are: one folder for all of its processes."""
    base = factory.getbasetemp()
    return (base.parent if "PYTEST_XDIST_WORKER" in os.environ else base) / "demos"


@pytest.fixture
def lay_demo(
    isolated_env: Path,
    postgres_db: None,
    upgrade_from_template: None,
    pg_template: str | None,
    tmp_path_factory: pytest.TempPathFactory,
) -> Callable[[date], SharedDemo]:
    """Give this test a copy of the whole demo as of a day, in place of its new database, before
    anything opens that one. The run builds each day's demo once (`tests/demo/shared.py`)."""

    def empty(name: str) -> str:
        _pg_drop(name)  # of a build that failed
        _pg_pending[name] = pg_template
        return _pg_url_of(name)

    def lay(day: date) -> SharedDemo:
        demo = shared_demo(_demos_folder(tmp_path_factory), day, empty if pg_template else None)
        settings = get_settings()
        path = sqlite_path(settings.db_url)
        if path is None:
            mine = str(make_url(settings.db_url).database)
            assert mine in _pg_pending, "the test's database is in use already"
            _pg_pending[mine] = demo.database
        else:
            assert not path.exists(), "the test's database is in use already"
        shutil.copytree(demo.folder, settings.data_dir, dirs_exist_ok=True)
        return demo

    return lay


@pytest.hookimpl(trylast=True)  # after the run's other processes ended
def pytest_sessionfinish(session: pytest.Session) -> None:
    factory: pytest.TempPathFactory | None = getattr(session.config, "_tmp_path_factory", None)
    if PG_URL is None or factory is None or "PYTEST_XDIST_WORKER" in os.environ:
        return
    for name in database_names(_demos_folder(factory)):
        _pg_drop(name)


# How often a stored figure is compared again when a write was committed during the comparison; one
# that still differs after the last is reported, so a check that never settles isn't passed over.
CHECK_TRIES = 10


@pytest.fixture(autouse=True)
def no_stored_figures(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[str]]:
    """The analytics figures are stored on Postgres (`tik.api.figures_cache`): off by default, so
    a test that replaces a computation or reads the figures after a write that bypasses the
    database's counter isn't served a stored answer. `tests/api/test_figures_cache.py` turns it
    on with a controlled token; a test marked `stored_figures` keeps the real one (on, on
    Postgres) and checks every stored answer, the Data checks' too (old#557), against a fresh
    computation (old#541). A change another request commits between the two makes them differ
    though each was right when it was read (#252): when they differ and the data version moved
    meanwhile, both are taken again, so only a difference with no write in between is reported.
    After every change made in the app the summary is warmed inline, so a change that the version
    missed is found when it changes that; the rest of the home page's figures and the Data checks
    only at a portfolio's first change and when the app stops, and the drill-downs never
    (#549: warming them all each time took most of the Postgres job's time).
    Yields the figures found outdated; the test fails when it ends if there are any. The warming
    when the app starts (old#549) is off for every test: it would race the test's own writes;
    `tests/api/test_figures_cache.py` turns it on where it tests it."""
    monkeypatch.setattr("tik.api.main._warm_at_start", lambda app: None)
    stale: list[str] = []  # the warmer logs an exception and goes on: collected, failed below
    if not request.node.get_closest_marker("stored_figures"):
        monkeypatch.setattr("tik.api.figures_cache.token", lambda session: None)
        yield stale
        return
    from tik.api import figures_cache, warming
    from tik.api.routes import analytics, datahealth

    real = figures_cache.cached

    def checked(
        session: Session,
        portfolio_id: int,
        endpoint: str,
        params: dict[str, Any],
        model: Any,
        compute: Callable[[], Any],
    ) -> Any:
        if session.info.get("uncached"):  # nothing stored to check, and its transaction goes on
            return compute()
        adapter = figures_cache._adapter(model)
        computed: list[bool] = []

        def computing() -> Any:
            computed.append(True)
            return compute()

        for _ in range(CHECK_TRIES):
            before = figures_cache.token(session)
            computed.clear()
            served = real(session, portfolio_id, endpoint, params, model, computing)
            if computed:  # it is the fresh one (always, on SQLite)
                return served
            fresh = compute()
            after = figures_cache.token(session)
            session.rollback()  # as `cached` leaves it: nothing the check read is kept
            if adapter.dump_json(served) == adapter.dump_json(fresh):
                return served
            if before == after:
                break  # nothing was written meanwhile: the answer is outdated
        stale.append(f"{endpoint} {figures_cache.normalised(params)}")
        return served

    asked: Counter[tuple[str, int]] = Counter()  # a database's portfolio: how many changes

    def every_time(*about: Any) -> warming.Figures:
        return [found for found in warming._to_warm(*about) if found[0] == "summary"]

    def warm(
        db: Database, portfolio_ids: Iterable[int] | None = None, settings: Settings | None = None
    ) -> None:
        """All of the home page at a portfolio's first change; its summary at
        every one, so that there is something of each version to compare the next change with."""
        every = warming.to_warm_at_start(db) if portfolio_ids is None else portfolio_ids
        for portfolio_id in every:
            asked[str(db.engine.url), portfolio_id] += 1
            first = asked[str(db.engine.url), portfolio_id] == 1
            which = warming._to_warm if first else every_time
            warming._warm_pass(db, [portfolio_id], settings, which)

    def ask(self: warming.Warmer, portfolio_id: int) -> None:
        """The app's warmer works inline: no thread outlives the test and its database."""
        warm(self._db, [portfolio_id], self._settings)

    def stop(self: warming.Warmer, timeout: float = 5.0) -> None:
        """The app stops: the whole home page again, for the changes after the first."""
        url = str(self._db.engine.url)
        again = [pid for (at, pid), times in asked.items() if at == url and times > 1]
        for pid in again:
            del asked[url, pid]
        warming.warm_homes(self._db, again, self._settings)

    monkeypatch.setattr(analytics, "cached", checked)
    monkeypatch.setattr(datahealth, "cached", checked)
    monkeypatch.setattr(warming.Warmer, "ask", ask)
    monkeypatch.setattr(warming.Warmer, "stop", stop)
    monkeypatch.setattr("tik.api.import_queue.warm", warm)  # after each upload that was read
    yield stale
    assert not stale, f"stored figures differ from a fresh computation: {stale}"


BACKEND = Path(__file__).parents[1]


def _is_local(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if host in (None, "", "localhost"):
        return True
    if PG_URL and host == make_url(PG_URL).host:  # the tests' own Postgres server, anywhere
        return True
    try:
        return ipaddress.ip_address(str(host)).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def no_network(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[str]]:
    """Unit tests never reach a real source, even through a default argument (#79). Looking up or
    connecting to another machine is refused, for Python's sockets and for curl (yfinance's HTTP
    client, which doesn't use them). tik catches most fetch errors and goes on, so each attempt is
    also kept, and the test fails when it ends. Yields the attempts."""
    attempts: list[str] = []
    if request.node.get_closest_marker("live"):
        yield attempts
        return

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access in a unit test")

    monkeypatch.setattr("tik.marketdata.refresh.http_get", refuse)
    monkeypatch.setattr("tik.marketdata.refresh.yfinance_history", refuse)

    def attempted(what: str) -> None:
        # The innermost frames in tik or the tests say which call it was.
        ours = [
            frame
            for frame in traceback.extract_stack()[:-2]
            if Path(frame.filename).is_relative_to(BACKEND)
            and "site-packages" not in frame.filename
        ]
        where = " < ".join(f"{Path(f.filename).name}:{f.lineno}" for f in reversed(ours[-4:]))
        attempts.append(f"{what} ({where})")
        refuse()

    lookup = socket.getaddrinfo

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if not _is_local(host):
            attempted(f"lookup of {host}")
        return lookup(host, *args, **kwargs)

    def guarded(
        connect: Callable[[socket.socket, Any], Any],
    ) -> Callable[[socket.socket, Any], Any]:
        def to(self: socket.socket, address: Any) -> Any:
            if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(address[0]):
                attempted(f"connection to {address[0]}")
            return connect(self, address)

        return to

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", guarded(socket.socket.connect_ex))
    monkeypatch.setattr("curl_cffi.Curl.perform", lambda *a, **k: attempted("a curl request"))
    yield attempts
    assert not attempts, f"network access in a unit test: {attempts}"


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    pg_name = _pg_create() if PG_URL else None
    engine = make_engine(_pg_url_of(pg_name) if pg_name else f"sqlite:///{tmp_path / 'models.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
    engine.dispose()
    if pg_name:
        _pg_drop(pg_name)


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeBucket]:
    """Hosted storage: `TIK_RAW_BUCKET` is set and buckets are in-memory fakes."""
    from tik import objects

    buckets = FakeBuckets()
    monkeypatch.setenv("TIK_RAW_BUCKET", "test-bucket")
    objects.set_bucket_opener(buckets.open)
    yield buckets.bucket("test-bucket")
    objects.set_bucket_opener(None)
