"""App factory: API under /api, prebuilt frontend served as static files."""

from __future__ import annotations

import fcntl
import logging
import os
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.routing import Route

from tik import __version__, version
from tik.api import deps, errors, figures_cache, import_queue, warming
from tik.api import session as session_cookie
from tik.api.errors import ErrorOut
from tik.api.heartbeat import Heartbeat, needed
from tik.api.local_guard import LocalGuard
from tik.api.routes import (
    admin,
    analytics,
    auth,
    connector,
    datahealth,
    dataversion,
    feedback,
    fetches,
    hosting,
    imports,
    marketdata,
    me,
    members,
    notifications,
    people,
    portfolios,
    properties,
    proposals,
    securities,
    sent_files,
    settings,
    tags,
    transactions,
)
from tik.api.security_headers import SecurityHeaders
from tik.api.warming import Warmer
from tik.config import (
    AuthConfig,
    ConfigError,
    Settings,
    connector_enabled,
    get_allowed_hosts,
    get_auth_config,
    get_hosting_note,
    is_server,
    storage_backend,
    task_runner,
    tasks_in_process,
)
from tik.connector import MCP_PATH, is_outside
from tik.connector.server import Endpoint

log = logging.getLogger(__name__)
THREAD_GRACE = 5.0  # seconds a refresh at start gets to finish when the app stops


class HealthResponse(BaseModel):
    status: str
    version: str
    commit: str | None = None


# Every route may fail with the one error shape.
router = APIRouter(prefix="/api", responses={"4XX": {"model": ErrorOut}})


@router.get("/health", response_model=HealthResponse, operation_id="getHealth")
def health() -> HealthResponse:
    return HealthResponse(status="ok", version=__version__, commit=version.commit())


for _area in (
    admin, auth, me, portfolios, dataversion, feedback, sent_files, imports, fetches, securities,
    transactions,
    analytics, datahealth, marketdata, settings, tags, members, people, properties,
    notifications, hosting, connector, proposals,
):  # fmt: skip
    router.include_router(_area.router)


def _refresh_at_start(app: FastAPI) -> None:
    """Refresh market data if it is due, in the background; never fails the app."""
    try:
        db = deps.open_app_database(app)

        def recompute() -> None:
            """The previews that new rates marked due, unless the app is stopping: nothing would
            stop that worker."""
            if not app.state.stopping:
                import_queue.kick_if_work(None, db, deps.app_settings(app))

        marketdata.start_refresh_if_due(db, then=recompute)
    except Exception:  # no database yet, read-only, a locked file: the button still works
        log.warning("couldn't refresh market data at start", exc_info=True)


def _mark_interrupted(app: FastAPI) -> None:
    """Jobs an earlier process was running when it stopped can't be finishing: say so now."""
    try:
        marketdata.mark_interrupted(deps.open_app_database(app))
    except Exception:  # no database yet, a locked file: reads still report them as interrupted
        log.warning("couldn't mark interrupted jobs at start", exc_info=True)


def _start_heartbeat(app: FastAPI) -> Heartbeat | None:
    """On a server that runs its own tasks: say which jobs are this process's, and end those of one
    that died. Never fails the app."""
    try:
        db = deps.open_app_database(app)
        if not needed(db):
            return None
        heartbeat = Heartbeat(db, deps.app_settings(app))
        heartbeat.start()
        return heartbeat
    except Exception as e:  # type only; without one, the clock judges this process's jobs
        log.warning("couldn't start the job heartbeat (%s)", type(e).__name__)
        return None


def _resume_import_queue(app: FastAPI) -> threading.Thread | None:
    """Files an earlier process was reading go back to the queue, and a worker starts if any wait
    (in this process: hosted jobs leave it to the sweep). Never fails the app."""
    try:
        return import_queue.resume_local(deps.open_app_database(app), deps.app_settings(app))
    except Exception:  # no database yet, a locked file: the next upload starts a worker
        log.warning("couldn't resume the import queue at start", exc_info=True)
        return None


def _first_process(app: FastAPI) -> bool:
    """Whether this is the instance's first process to ask: it takes a lock on a file in the data
    directory and keeps it while the process runs, so with `tik serve --workers 2` (old#558) one
    process warms at start, not each (the other would compute the same figures at the same time
    as the first visit). A process restarted while the first still runs doesn't warm either; one
    started after it stopped does. True when the lock can't be tried (no data directory)."""
    try:
        path = deps.app_settings(app).data_dir / "warm-at-start.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a")
    except Exception as e:  # type only
        log.warning("couldn't open the warm lock (%s)", type(e).__name__)
        return True
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:  # another process of this instance holds it
        handle.close()
        return False
    app.state.warm_lock = handle  # closed (released) when the app stops
    return True


def _warm_at_start(app: FastAPI) -> None:
    """After a deploy every stored figure is stale (it carries the code version): the app's warmer
    computes the home page's again, so the first visit finds them stored (old#549). Runs in a thread
    of its own, so it never delays or fails the start. Once per instance (`_first_process`)."""
    try:
        if not _first_process(app):
            return
        for portfolio_id in warming.to_warm_at_start(app.state.database):
            _warm_after_change(app, portfolio_id)
    except Exception as e:  # type only
        log.warning("couldn't warm the figures at start (%s)", type(e).__name__)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.refresh_thread = None
    if app.state.auth.sign_in:
        # Hosted: the schema must already be at head (the deploy migrates); refuse to serve if not.
        deps.open_app_database(app)
    if is_server() and tasks_in_process() and not os.environ.get("TIK_TASK_RUNNER", "").strip():
        log.warning("long tasks run in the app's process; TIK_TASK_RUNNER=in_process confirms it")
    _mark_interrupted(app)
    heartbeat = app.state.heartbeat = _start_heartbeat(app)  # before anything claims a job
    app.state.queue_thread = _resume_import_queue(app)
    try:
        auto = deps.app_settings(app).auto_refresh
    except ConfigError:
        auto = False
    if auto and tasks_in_process():  # else a scheduled job runs the daily refresh
        thread = threading.Thread(
            target=_refresh_at_start, args=(app,), name="refresh-at-start", daemon=True
        )
        app.state.refresh_thread = thread
        thread.start()
    app.state.warm_thread = None
    if app.state.database is not None and figures_cache.enabled(app.state.database):
        app.state.warm_thread = threading.Thread(
            target=_warm_at_start, args=(app,), name="warm-at-start", daemon=True
        )
        app.state.warm_thread.start()
    async with app.state.connector.running() if app.state.connector else nullcontext():
        yield
    with _warmer_lock:  # no warmer starts from here on (the start's thread may still be asking)
        app.state.stopping = True
    warmer: Warmer | None = app.state.warmer
    if warmer is not None:  # first: it reads the database that is closed below
        warmer.stop(THREAD_GRACE)
    if heartbeat is not None:  # before the workers are stopped: it may start one
        heartbeat.stop(THREAD_GRACE)
    threads = [
        t
        for t in (app.state.refresh_thread, app.state.queue_thread, app.state.warm_thread)
        if t is not None
    ]
    threads += [t for t in import_queue.stop_threads() if t not in threads]
    if heartbeat is not None:
        threads.append(heartbeat.thread)
    for thread in threads:
        thread.join(timeout=THREAD_GRACE)
    # A refresh that ended as the app began to stop may have started a worker after the look above.
    late = [t for t in import_queue.stop_threads() if t not in threads]
    for thread in late:
        thread.join(timeout=THREAD_GRACE)
    threads += late
    marketdata.set_beating(False)
    # A refresh or the queue's worker still running keeps its database (the process is ending; the
    # job ends as interrupted and the file it held goes back to the queue: locally at the next
    # start, on a server once its heartbeat is `marketdata.LOST_AFTER` old) rather than having it
    # closed underneath.
    if warmer is not None and warmer.thread is not None and warmer.thread.is_alive():
        threads.append(warmer.thread)
    if app.state.warm_lock is not None:
        app.state.warm_lock.close()
        app.state.warm_lock = None
    if app.state.database is not None and not any(t.is_alive() for t in threads):
        app.state.database.close()
        app.state.database = None


UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
CSRF_HEADER = "X-Tik-Csrf"


# The changes (POST, PUT, PATCH, DELETE under /api) that work with no session: ending one. (Signing
# in is `GET /api/auth/login` and `/callback`: not changes.) `test_every_route_needs_a_session...`
# in tests/api/test_auth.py is the list of routes that answer signed-out callers.
SIGNED_OUT_CHANGES = frozenset({"/api/auth/logout"})


def _csrf(auth: AuthConfig, request: Request) -> bool:
    """Whether a change request is one our own page made: it carries a header that no other site
    can send without a CORS preflight (and the app allows no CORS), and an `Origin`, if the
    browser sent one, is ours."""
    if request.headers.get(CSRF_HEADER) != "1":
        return False
    origin = request.headers.get("origin")
    return origin is None or origin == auth.public_url


def _changed_portfolio(request: Request) -> int | None:
    """The portfolio a change request was for, as the route's portfolio dependency checked it
    (`deps._portfolio`): None when the route took no portfolio."""
    found = getattr(request.state, "tik_portfolio_id", None)
    return found if isinstance(found, int) else None


def _warm_after_change(app: FastAPI, portfolio_id: int) -> None:
    """Ask the app's warmer (started on the first ask) to compute the home page's figures for the
    portfolio that was just changed. Nothing when the figures aren't stored (SQLite), or once the
    app is stopping."""
    db = app.state.database
    if db is None or not figures_cache.enabled(db):
        return
    with _warmer_lock:
        if app.state.stopping:
            return
        if app.state.warmer is None:
            app.state.warmer = Warmer(db, deps.app_settings(app))
        warmer: Warmer = app.state.warmer
    warmer.ask(portfolio_id)  # (ignored once the app's stop has stopped it)


_warmer_lock = threading.Lock()


def create_app(static_dir: Path | None = None, settings: Settings | None = None) -> FastAPI:
    """The app. The database opens on the first request that needs it (`tik.api.deps`), with
    `settings` or the environment's. A hosted app with no sign-in set up (or one
    missing a setting), or whose settings contradict each other on what runs long tasks or where
    files go, raises ConfigError here: it refuses to start."""
    task_runner()
    storage_backend()
    auth = settings.auth if settings is not None else get_auth_config()
    # Hosted, no public API documentation (`tik openapi` still works through `.openapi()`).
    app = FastAPI(
        title="tik",
        version=__version__,
        lifespan=_lifespan,
        docs_url=None if auth.sign_in else "/docs",
        redoc_url=None if auth.sign_in else "/redoc",
        openapi_url=None if auth.sign_in else "/openapi.json",
    )
    app.state.settings, app.state.database, app.state.auth = settings, None, auth
    app.state.hosting_note = get_hosting_note(auth)
    app.state.warmer = app.state.warm_thread = app.state.warm_lock = None
    app.state.stopping = False
    app.state.connector = Endpoint(auth, static_dir) if connector_enabled(auth) else None
    errors.install(app)
    app.include_router(router)
    app.include_router(connector.documents)
    if app.state.connector is not None:
        # An ASGI app of its own, for every method: it answers each itself.
        app.router.routes.append(Route(MCP_PATH, endpoint=app.state.connector))

    @app.middleware("http")
    async def warm_after_change(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """A change made in the app moves the data version: the home page's figures are computed
        again in the background, so the next visit finds them stored."""
        response = await call_next(request)
        path = request.url.path
        if (
            request.method in UNSAFE_METHODS
            and (path == "/api" or path.startswith("/api/"))
            and 200 <= response.status_code < 300
        ):
            try:
                portfolio_id = _changed_portfolio(request)
                if portfolio_id is not None:
                    _warm_after_change(app, portfolio_id)
            except Exception as e:  # never fails the change that was made
                log.warning("couldn't ask for the figures to be warmed (%s)", type(e).__name__)
        return response

    if auth.sign_in:

        @app.middleware("http")
        async def csrf(request: Request, call_next: Callable[[Request], Awaitable[Response]]):  # type: ignore[no-untyped-def]
            path = request.url.path
            if (
                request.method in UNSAFE_METHODS
                and (path == "/api" or path.startswith("/api/"))
                # An assistant's own requests: they carry no such header, and no cookie is read.
                and not is_outside(path)
            ):
                if not _csrf(auth, request):
                    return JSONResponse(
                        status_code=403,
                        content={
                            "code": "csrf",
                            "message": "this request didn't come from the app",
                            "details": {},
                        },
                    )
                # Signed out (no cookie, or one that is forged or too old): refused before the
                # body is read, with the answer the routes give (`deps.signed_out`). The signature
                # and age only: the user is looked up, and may be refused, by the dependencies.
                if (
                    path not in SIGNED_OUT_CHANGES
                    and session_cookie.signed_in(auth, request) is None
                ):
                    return JSONResponse(
                        status_code=401,
                        content={"code": "signed_out", "message": "sign in first", "details": {}},
                    )
            return await call_next(request)

    @app.get("/privacy", include_in_schema=False)
    def privacy() -> RedirectResponse:
        """The address the sign-in provider's consent screen links to; the page is the app's own."""
        return RedirectResponse("/#/privacy", status_code=302)

    if static_dir is not None and static_dir.is_dir():
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="frontend")
    if not auth.sign_in:
        # Last added is outermost: the Host and change checks run before anything else answers.
        app.add_middleware(LocalGuard, allowed_hosts=get_allowed_hosts())
    # Outermost of all: every answer, a refusal from the guard included, carries the headers.
    app.add_middleware(SecurityHeaders, docs_loose=not auth.sign_in)
    return app
