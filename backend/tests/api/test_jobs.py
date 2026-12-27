"""The market data refresh job, settings and portfolio changes over the API."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tik.api.main import _refresh_at_start, create_app
from tik.config import Settings
from tik.db.enums import JobKind, JobStatus, TransactionType
from tik.db.models import Job, Portfolio
from tik.db.session import Database
from tik.marketdata.refresh import RefreshReport
from tik.notes import Note

from .test_routes import database, error


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def report_of(*general: str, failed: bool = False) -> RefreshReport:
    report = RefreshReport(failed=failed)
    for line in general:
        report.say(Note("cpi_new", line))
    return report


def fake_refresh(report: RefreshReport | Exception) -> Any:
    """The fake `refresh`; `.retry_failed` lists the flag of each call (old#494)."""

    def refresh(session: Session, today: date, retry_failed: bool = False) -> RefreshReport:
        refresh.retry_failed.append(retry_failed)  # type: ignore[attr-defined]
        assert today == date.today()
        if isinstance(report, Exception):
            raise report
        return report

    refresh.retry_failed = list[bool]()  # type: ignore[attr-defined]
    return refresh


@pytest.mark.postgres
def test_refresh_runs_in_the_background(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.post("/api/portfolios", json={"name": "Dana"})
    fake = fake_refresh(report_of("CPI: 2 new months"))
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake)
    resp = client.post("/api/marketdata/refresh")
    assert resp.status_code == 202
    started = resp.json()
    assert (started["kind"], started["status"]) == ("marketdata_refresh", "pending")
    # TestClient runs background tasks before it returns.
    job = client.get(f"/api/marketdata/jobs/{started['id']}").json()
    assert (job["status"], job["lines"], job["error"]) == ("succeeded", ["CPI: 2 new months"], None)
    assert job["started_at"] and job["finished_at"]
    assert fake.retry_failed == [True]  # the user's button asks Yahoo again after a failure

    monkeypatch.setattr("tik.api.routes.marketdata.refresh",
                        fake_refresh(report_of("FX: down", failed=True)))  # fmt: skip
    failed = client.get(
        f"/api/marketdata/jobs/{client.post('/api/marketdata/refresh').json()['id']}"
    )
    assert failed.json()["status"] == "failed" and failed.json()["lines"] == ["FX: down"]

    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake_refresh(RuntimeError("boom")))
    crashed = client.post("/api/marketdata/refresh").json()
    job = client.get(f"/api/marketdata/jobs/{crashed['id']}").json()
    assert (job["status"], job["error"]) == ("failed", "RuntimeError: boom")
    assert [j["id"] for j in client.get("/api/marketdata/jobs").json()] == [
        crashed["id"], failed.json()["id"], started["id"]
    ]  # fmt: skip
    error(client.get("/api/marketdata/jobs/999"), 404, "job_not_found")


@pytest.mark.postgres
def test_one_refresh_at_a_time(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    client.post("/api/portfolios", json={"name": "Dana"})
    # The jobs never run here, so the first stays pending (and this process's) throughout.
    monkeypatch.setattr("tik.api.routes.marketdata.run_refresh", lambda *_, **__: None)
    monkeypatch.setattr("tik.api.routes.marketdata._running", set())
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda _: client.post("/api/marketdata/refresh").status_code,
                              range(8)))  # fmt: skip
    assert sorted(codes) == [200] * 7 + [202]
    with database(client).sessions() as session:
        assert session.query(Job).count() == 1


@pytest.mark.postgres
def test_jobs_of_an_earlier_process_are_interrupted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.post("/api/portfolios", json={"name": "Dana"})
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake_refresh(RefreshReport()))
    now = datetime.now(UTC)
    with database(client).sessions() as session:
        dead = Job(
            kind=JobKind.MARKETDATA_REFRESH,
            status=JobStatus.RUNNING,
            created_at=now,
            started_at=now,
        )
        queued = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.PENDING, created_at=now)
        live = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.RUNNING, created_at=now,
                   started_at=now)  # fmt: skip
        session.add_all([dead, queued, live])
        session.commit()
        ids = dead.id, queued.id, live.id
    monkeypatch.setattr("tik.api.routes.marketdata._running", {ids[2]})  # this process runs it
    resp = client.post("/api/marketdata/refresh")
    assert (resp.status_code, resp.json()["id"]) == (200, ids[2])
    for job_id in ids[:2]:
        old = client.get(f"/api/marketdata/jobs/{job_id}").json()
        assert (old["status"], old["error"]) == ("failed", "interrupted")
    monkeypatch.setattr("tik.api.routes.marketdata._running", set())
    assert client.post("/api/marketdata/refresh").status_code == 202  # the old one died too


def test_job_lines_name_only_the_portfolios_securities(client: TestClient) -> None:
    from ..analytics.helpers import Book

    with database(client).sessions() as session:
        book = Book(session)
        mine = book.security("1111111", {})
        book.add(book.account, mine, date(2025, 1, 2), TransactionType.BUY, "1", "-1")
        other = Portfolio(name="Other")
        session.add(other)
        session.flush()
        mine_portfolio, book.portfolio = book.portfolio, other
        theirs_account = book.add_account("Theirs")
        theirs = book.security("2222222", {})
        book.add(theirs_account, theirs, date(2025, 1, 2), TransactionType.BUY, "1", "-1")
        job = Job(
            kind=JobKind.MARKETDATA_REFRESH,
            status=JobStatus.SUCCEEDED,
            created_at=datetime.now(UTC),
            result_json={
                "general": ["CPI: 1 new month"],
                # A renamed security is shown by its current name; one gone is hidden.
                "securities": [
                    [mine.id, "2 new price(s) from X"],
                    [theirs.id, "2 new price(s) from Y"],
                    [999, "gone"],
                ],
                "results": [
                    {
                        "security_id": None,
                        "level": "info",
                        "code": "cpi_new",
                        "params": {"count": 1, "up_to": "2025-10"},
                        "text": "CPI: 1 new month",
                    },
                    {
                        "security_id": mine.id,
                        "level": "info",
                        "code": "prices_new",
                        "params": {"count": 2, "provider": "yahoo"},
                        "text": "2 new price(s) from X",
                    },
                    {
                        "security_id": theirs.id,
                        "level": "failure",
                        "code": "prices_failed",
                        "params": {"provider": "funder"},
                        "text": "failed",
                    },
                    {
                        "security_id": 999,
                        "level": "info",
                        "code": "prices_new",
                        "params": {"count": 1, "provider": "yahoo"},
                        "text": "gone",
                    },
                ],
            },
        )
        mine.name = "Renamed"  # fmt: skip
        session.add(job)
        session.commit()
        job_id, portfolio_id, mine_id = job.id, mine_portfolio.id, mine.id
    seen = client.get(
        f"/api/marketdata/jobs/{job_id}", headers={"X-Tik-Portfolio": str(portfolio_id)}
    )
    assert seen.json()["lines"] == [
        "CPI: 1 new month", "Renamed (1111111): 2 new price(s) from X",
    ]  # fmt: skip
    # Structured: the portfolio's own securities by their current name; others' and gone ones left
    # out.
    assert seen.json()["results"] == [
        {"security_id": None, "security_name": None, "level": "info", "code": "cpi_new",
         "params": {"count": 1, "up_to": "2025-10"}, "text": "CPI: 1 new month"},
        {"security_id": mine_id, "security_name": "Renamed", "level": "info",
         "code": "prices_new", "params": {"count": 2, "provider": "yahoo"},
         "text": "2 new price(s) from X"},
    ]  # fmt: skip


def stored(client: TestClient, status: JobStatus, error: str | None, result: object) -> int:
    with database(client).sessions() as session:
        job = Job(kind=JobKind.MARKETDATA_REFRESH, status=status, created_at=datetime.now(UTC),
                  error=error, result_json=result)  # type: ignore[arg-type]  # fmt: skip
        session.add(job)
        session.commit()
        return job.id


def result_of(code: str, level: str, security_id: int | None = None, **params: object) -> dict:  # type: ignore[type-arg]
    return {"security_id": security_id, "level": level, "code": code, "params": params,
            "text": f"English text of {code}"}  # fmt: skip


def test_a_refresh_with_some_sources_failing_says_so_and_one_with_all_failing_says_that(
    client: TestClient,
) -> None:
    client.post("/api/portfolios", json={"name": "Dana"})
    partial = {"results": [result_of("fx_new", "info", count=1),
                           result_of("cpi_failed", "failure", reason="timeout")]}  # fmt: skip
    # CPI answered (even with something new) but no price or rate did, and one failed: all failed.
    cpi_only = {"results": [result_of("cpi_new", "info", count=0),
                            result_of("prices_failed", "failure", 1, provider="funder",
                                      reason="refused")]}  # fmt: skip
    total = {"results": [result_of("cpi_failed", "failure", reason="timeout"),
                         result_of("fx_failed", "failure", currency="USD",
                                   reason="refused")]}  # fmt: skip
    nothing_new = {"results": [result_of("prices_new", "info", provider="yahoo", count=0),
                               result_of("fx_failed", "failure", reason="refused")]}  # fmt: skip
    ids = {
        "partial": stored(client, JobStatus.FAILED, "some sources failed; see the lines", partial),
        "total": stored(client, JobStatus.FAILED, "some sources failed; see the lines", total),
        "nothing_new": stored(client, JobStatus.FAILED, "x", nothing_new),
        "cpi_only": stored(client, JobStatus.FAILED, "x", cpi_only),
    }
    codes = {
        k: client.get(f"/api/marketdata/jobs/{i}").json()["error_code"] for k, i in ids.items()
    }
    assert codes == {"partial": "refresh_partial", "total": "refresh_failed",
                     "nothing_new": "refresh_partial", "cpi_only": "refresh_failed"}  # fmt: skip
    # What the text says doesn't matter: the same results, another text.
    other = stored(client, JobStatus.FAILED, "something else entirely", partial)
    assert client.get(f"/api/marketdata/jobs/{other}").json()["error_code"] == "refresh_partial"


def test_a_job_stored_before_the_reasons_still_shows_with_one(client: TestClient) -> None:
    from ..analytics.helpers import Book

    with database(client).sessions() as session:
        book = Book(session)
        sec = book.security("1111111", {})
        book.add(book.account, sec, date(2025, 1, 2), TransactionType.BUY, "1", "-1")
        funds = [book.security(f"300000{i}", {}) for i in range(3)]
        for f in funds:
            book.add(book.account, f, date(2025, 1, 2), TransactionType.BUY, "1", "-1")
        session.commit()
        portfolio_id, sec_id, fund_ids = book.portfolio.id, sec.id, [f.id for f in funds]
    old = {
        "general": [], "securities": [],
        "results": [
            result_of("prices_failed", "failure", fund_ids[0], provider="funder")
            | {"text": "FUNDER:1 failed (HTTPError: HTTP Error 403: Forbidden)"},
            result_of("prices_failed", "failure", fund_ids[1], provider="funder")
            | {"text": "FUNDER:2 failed (TimeoutError: timed out)"},
            result_of("prices_failed", "failure", sec_id, provider="yahoo")
            | {"text": "X failed (its prices don't match the reports)"},
            result_of("cpi_failed", "failure") | {"text": "CPI: failed (CpiError: unexpected)"},
        ],
    }  # fmt: skip
    old_id = stored(client, JobStatus.FAILED, "some sources failed; see the lines", old)
    job = client.get(f"/api/marketdata/jobs/{old_id}",
                     headers={"X-Tik-Portfolio": str(portfolio_id)}).json()  # fmt: skip
    assert job["error"] == "some sources failed; see the lines"  # the English fallback stays
    assert job["error_code"] == "refresh_failed"  # nothing answered
    assert [(r["code"], r["params"]["reason"]) for r in job["results"]] == [
        ("prices_failed", "refused"), ("prices_failed", "timeout"),
        ("prices_failed", "mismatch"), ("cpi_failed", "changed"),
    ]  # fmt: skip
    # Older still: only the text, no results: partial, as it always said.
    oldest = stored(client, JobStatus.FAILED, "some sources failed; see the lines",
                    {"general": ["CPI: failed"], "securities": []})  # fmt: skip
    seen = client.get(f"/api/marketdata/jobs/{oldest}").json()
    assert seen["error_code"] == "refresh_partial"
    # A refresh that broke, with only the exception's text: tik's own error, whatever it was.
    broke = stored(client, JobStatus.FAILED, "URLError: <urlopen error [Errno 8] nodename>", None)
    seen = client.get(f"/api/marketdata/jobs/{broke}").json()
    assert seen["error_code"] == "refresh_broke" and "error_reason" not in seen
    cut = stored(client, JobStatus.FAILED, "interrupted", None)
    assert client.get(f"/api/marketdata/jobs/{cut}").json()["error_code"] == "interrupted"


def test_a_refresh_that_broke_is_tiks_own_error_with_no_source_blamed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.post("/api/portfolios", json={"name": "Dana"})
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake_refresh(TimeoutError("x")))
    job = client.get(f"/api/marketdata/jobs/{client.post('/api/marketdata/refresh').json()['id']}")
    out = job.json()
    assert (out["status"], out["error_code"]) == ("failed", "refresh_broke")
    assert out["error"] == "TimeoutError: x"  # English, for the CLI and logs, never shown


def test_each_portfolio_sees_only_the_failures_of_its_own_securities(client: TestClient) -> None:
    from ..analytics.helpers import Book

    with database(client).sessions() as session:
        book = Book(session)
        mine = book.security("1111111", {})
        book.add(book.account, mine, date(2025, 1, 2), TransactionType.BUY, "1", "-1")
        other = Portfolio(name="Other")
        session.add(other)
        session.flush()
        mine_portfolio, book.portfolio = book.portfolio, other
        theirs = book.security("2222222", {})
        book.add(
            book.add_account("Theirs"), theirs, date(2025, 1, 2), TransactionType.BUY, "1", "-1"
        )
        session.commit()
        mine_id, theirs_id, portfolio_id = mine.id, theirs.id, mine_portfolio.id
    report = {"results": [
        result_of("prices_failed", "failure", mine_id, provider="funder", reason="refused"),
        result_of("prices_failed", "failure", theirs_id, provider="funder", reason="refused"),
        result_of("fx_new", "info", count=1),
    ]}  # fmt: skip
    job_id = stored(client, JobStatus.FAILED, "some sources failed; see the lines", report)
    seen = client.get(f"/api/marketdata/jobs/{job_id}",
                      headers={"X-Tik-Portfolio": str(portfolio_id)}).json()  # fmt: skip
    assert [r["security_id"] for r in seen["results"] if r["code"] == "prices_failed"] == [mine_id]
    assert seen["error_code"] == "refresh_partial"


def test_bookkeeping_failures_are_contained() -> None:
    from tik.api.routes import marketdata

    class Broken:
        def sessions(self) -> object:
            raise RuntimeError("database is locked")

    marketdata._running.add(-1)
    marketdata.run_refresh(Broken(), -1)  # type: ignore[arg-type]
    assert -1 not in marketdata._running


def test_changes_need_a_writable_database(client: TestClient) -> None:
    import dataclasses

    dana = client.post("/api/portfolios", json={"name": "Dana"}).json()
    db = database(client)
    client.app.state.database = dataclasses.replace(db, read_only=True)  # type: ignore[attr-defined]
    error(client.post("/api/marketdata/refresh"), 409, "read_only")
    error(client.patch(f"/api/portfolios/{dana['id']}", json={"locale": "en"}), 409, "read_only")


def test_settings(client: TestClient, isolated_env: Path) -> None:
    out = client.get("/api/settings").json()
    assert out["data_dir"] == str(isolated_env.resolve()) and out["read_only"] is False
    assert out["cpi_convention"] == "known" and out["version"]


@pytest.mark.sqlite_only
def test_settings_say_a_rebuild_takes_a_backup_of_a_sqlite_file(client: TestClient) -> None:
    assert client.get("/api/settings").json()["rebuild_backup"] is True


@pytest.mark.postgres_only
def test_settings_say_a_rebuild_takes_no_backup_on_postgres(client: TestClient) -> None:
    assert client.get("/api/settings").json()["rebuild_backup"] is False


def test_update_portfolio(client: TestClient) -> None:
    dana = client.post("/api/portfolios", json={"name": "Dana"}).json()
    client.post("/api/portfolios", json={"name": "Noa"})
    url = f"/api/portfolios/{dana['id']}"
    assert client.patch(url, json={"locale": "en"}).json()["locale"] == "en"
    assert client.patch(url, json={"name": " Dana B "}).json()["name"] == "Dana B"
    assert client.patch(url, json={"name": "Dana B"}).status_code == 200  # unchanged
    error(client.patch(url, json={"name": "Noa"}), 409, "portfolio_exists")
    error(client.patch(url, json={"name": ""}), 422, "invalid_request")
    error(client.patch("/api/portfolios/99", json={}), 404, "portfolio_not_found")


def test_a_job_that_never_started_is_interrupted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.post("/api/portfolios", json={"name": "Dana"})
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake_refresh(RefreshReport()))
    with database(client).sessions() as session:
        lost = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.PENDING,
                   created_at=datetime.now(UTC) - timedelta(minutes=10))  # fmt: skip
        session.add(lost)
        session.commit()
        lost_id = lost.id
    monkeypatch.setattr("tik.api.routes.marketdata._running", {lost_id})
    assert client.post("/api/marketdata/refresh").status_code == 202
    assert client.get(f"/api/marketdata/jobs/{lost_id}").json()["error"] == "interrupted"


def test_a_job_given_up_on_does_not_start(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.api.routes import marketdata

    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake_refresh(RuntimeError("ran")))
    with database(client).sessions() as session:
        job = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.FAILED,
                  created_at=datetime.now(UTC), error="interrupted")  # fmt: skip
        session.add(job)
        session.commit()
        job_id = job.id
    marketdata.run_refresh(database(client), job_id)
    with database(client).sessions() as session:
        again = session.get_one(Job, job_id)
        assert (again.status, again.error, again.started_at) == (
            JobStatus.FAILED,
            "interrupted",
            None,
        )


# The refresh at app start.


def finished(session: Session, ago: timedelta, status: JobStatus = JobStatus.SUCCEEDED) -> None:
    at = datetime.now(UTC) - ago
    session.add(Job(kind=JobKind.MARKETDATA_REFRESH, status=status, created_at=at, finished_at=at))
    session.commit()


@pytest.mark.parametrize("server", [False, True])  # a server that runs its own tasks: the same
def test_refresh_at_start_runs_only_when_due(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, server: bool
) -> None:
    from tik.api.routes.marketdata import start_refresh_if_due

    if server:
        monkeypatch.setenv("TIK_MODE", "server")
        monkeypatch.setenv("TIK_TASK_RUNNER", "in_process")

    db = database(client)
    ran: list[date] = []
    flags: list[bool] = []

    def refresh(session: Session, today: date, retry_failed: bool = False) -> RefreshReport:
        ran.append(today)
        flags.append(retry_failed)
        return RefreshReport()

    monkeypatch.setattr("tik.api.routes.marketdata.refresh", refresh)
    assert start_refresh_if_due(db) is True  # never refreshed
    assert ran == [date.today()]
    assert flags == [False]  # the automatic refresh never repeats a failed request
    assert start_refresh_if_due(db) is False  # just did
    with db.sessions() as session:
        session.query(Job).delete()
        finished(session, timedelta(hours=23))
    assert start_refresh_if_due(db) is False  # fresh enough
    with db.sessions() as session:
        session.query(Job).delete()
        finished(session, timedelta(days=2))
    assert start_refresh_if_due(db) is True  # a day old
    with db.sessions() as session:
        session.query(Job).delete()
        finished(session, timedelta(days=2))
        finished(session, timedelta(minutes=10), JobStatus.FAILED)
    assert start_refresh_if_due(db) is False  # just tried and failed: not again at once
    assert len(ran) == 2
    # One already running (this process's): no second.
    monkeypatch.setattr("tik.api.routes.marketdata.run_refresh", lambda *_, **__: None)
    with db.sessions() as session:
        session.query(Job).delete()
        finished(session, timedelta(days=2))
    assert start_refresh_if_due(db) is True and start_refresh_if_due(db) is False
    db.read_only = True  # type: ignore[misc]
    with db.sessions() as session:
        session.query(Job).delete()
    assert start_refresh_if_due(db) is False  # another machine holds the data


def test_the_app_refreshes_at_start_when_its_settings_say_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from tik.config import get_settings

    refreshed: list[date] = []

    def refresh(session: Session, today: date, retry_failed: bool = False) -> RefreshReport:
        refreshed.append(today)
        return RefreshReport()

    monkeypatch.setattr("tik.api.routes.marketdata.refresh", refresh)
    with TestClient(create_app()) as off:  # the tests' default: no network at start
        assert off.app.state.refresh_thread is None
    assert refreshed == []
    with TestClient(create_app(settings=replace(get_settings(), auto_refresh=True))) as on:
        on.app.state.refresh_thread.join(timeout=30)
        on.post("/api/portfolios", json={"name": "Dana"})
        jobs = on.get("/api/marketdata/jobs").json()
    assert refreshed == [date.today()]
    assert [(j["kind"], j["status"]) for j in jobs] == [("marketdata_refresh", "succeeded")]


def test_the_refresh_at_start_starts_the_import_worker_unless_the_app_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New rates mark waiting previews due (#577)."""
    from dataclasses import replace

    from tik.config import get_settings

    kicked: list[bool] = []
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake_refresh(RefreshReport()))
    monkeypatch.setattr("tik.api.import_queue.kick_if_work", lambda *_: kicked.append(True))
    app = create_app(settings=replace(get_settings(), auto_refresh=True))
    with TestClient(app) as c:
        c.app.state.refresh_thread.join(timeout=30)  # type: ignore[attr-defined]
        assert kicked == [True]
        with database(c).sessions() as session:
            session.query(Job).delete()
            session.commit()
        app.state.stopping = True
        _refresh_at_start(app)
        with database(c).sessions() as session:
            assert session.query(Job).count() == 1
    assert kicked == [True]


def test_shutdown_stops_a_worker_the_refresh_started_as_the_app_began_to_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from dataclasses import replace

    from tik.api import import_queue
    from tik.config import get_settings

    asked = threading.Event()  # the refresh is over and asks for a worker
    looked = threading.Event()  # the shutdown has collected the workers to stop
    real_stop = import_queue.stop_threads
    workers: list[threading.Thread] = []

    def stop_threads() -> list[threading.Thread]:
        found = real_stop()
        looked.set()
        return found

    def run_queue(*_: object, stop: threading.Event) -> None:
        stop.wait(30)

    def kick(_tasks: object, db: Database, settings: Settings) -> None:
        asked.set()
        assert looked.wait(30)
        workers.append(import_queue._start_thread(db, settings, 0))

    monkeypatch.setattr(import_queue, "stop_threads", stop_threads)
    monkeypatch.setattr(import_queue, "run_queue", run_queue)
    monkeypatch.setattr(import_queue, "kick_if_work", kick)
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake_refresh(RefreshReport()))
    app = create_app(settings=replace(get_settings(), auto_refresh=True))
    with TestClient(app):
        assert asked.wait(30)
    [worker] = workers
    assert not worker.is_alive() and app.state.database is None


def test_a_failure_at_start_does_not_stop_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from tik.config import get_settings

    def broken(db: object, **_: object) -> bool:
        raise RuntimeError("no database")

    monkeypatch.setattr("tik.api.routes.marketdata.start_refresh_if_due", broken)
    with TestClient(create_app(settings=replace(get_settings(), auto_refresh=True))) as c:
        c.app.state.refresh_thread.join(timeout=30)
        assert c.get("/api/health").status_code == 200


def test_the_environment_turns_the_refresh_at_start_off_and_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tik.config import get_settings

    assert get_settings().auto_refresh is False  # the tests' environment
    monkeypatch.delenv("TIK_AUTO_REFRESH")
    assert get_settings().auto_refresh is True
    monkeypatch.setenv("TIK_AUTO_REFRESH", "Off")
    assert get_settings().auto_refresh is False


# Jobs a restart cut off.


def test_a_job_nothing_runs_reads_as_interrupted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.post("/api/portfolios", json={"name": "Dana"})
    now = datetime.now(UTC)
    with database(client).sessions() as session:
        gone = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.RUNNING, created_at=now,
                   started_at=now)  # fmt: skip
        mine = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.RUNNING, created_at=now,
                   started_at=now)  # fmt: skip
        session.add_all([gone, mine])
        session.commit()
        gone_id, mine_id = gone.id, mine.id
    monkeypatch.setattr("tik.api.routes.marketdata._running", {mine_id})
    out = client.get(f"/api/marketdata/jobs/{gone_id}").json()
    assert (out["status"], out["error"], out["error_code"]) == (
        "failed",
        "interrupted",
        "interrupted",
    )
    assert client.get(f"/api/marketdata/jobs/{mine_id}").json()["status"] == "running"
    listed = {j["id"]: j["status"] for j in client.get("/api/marketdata/jobs").json()}
    assert listed == {gone_id: "failed", mine_id: "running"}


def test_the_app_marks_earlier_jobs_interrupted_at_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tik.api.routes.marketdata._running", set())  # a new process runs none
    now = datetime.now(UTC)
    with TestClient(create_app()) as first:
        first.post("/api/portfolios", json={"name": "Dana"})
        with database(first).sessions() as session:
            session.add_all([
                Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.RUNNING, created_at=now),
                Job(kind=JobKind.FETCH_KRAKEN, status=JobStatus.PENDING, created_at=now),
                Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.SUCCEEDED, created_at=now),
            ])  # fmt: skip
            session.commit()
    with TestClient(create_app()) as second, database(second).sessions() as session:
        rows = [(j.status, j.error) for j in session.query(Job).order_by(Job.id)]
    assert rows == [(JobStatus.FAILED, "interrupted"), (JobStatus.FAILED, "interrupted"),
                    (JobStatus.SUCCEEDED, None)]  # fmt: skip


def test_marking_interrupted_leaves_a_read_only_database_alone(
    client: TestClient,
) -> None:
    from tik.api.routes.marketdata import mark_interrupted

    db = database(client)
    with db.sessions() as session:
        session.add(Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.RUNNING,
                        created_at=datetime.now(UTC)))  # fmt: skip
        session.commit()
    db.read_only = True  # type: ignore[misc]
    assert mark_interrupted(db) == 0
    db.read_only = False  # type: ignore[misc]
    assert mark_interrupted(db) == 1


def test_start_up_tolerates_a_missing_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    from tik.config import ConfigError

    def broken() -> None:
        raise ConfigError("no data directory")

    monkeypatch.setattr("tik.api.deps.get_settings", broken)
    with TestClient(create_app()) as c:  # neither marking nor refreshing can start; no crash
        assert c.app.state.refresh_thread is None  # type: ignore[attr-defined]


def test_shutdown_leaves_the_database_to_a_refresh_still_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from dataclasses import replace

    from tik.config import get_settings

    release = threading.Event()

    def slow(session: Session, today: date, retry_failed: bool = False) -> RefreshReport:
        release.wait(30)
        return RefreshReport()

    monkeypatch.setattr("tik.api.routes.marketdata.refresh", slow)
    monkeypatch.setattr("tik.api.main.THREAD_GRACE", 0.1)
    app = create_app(settings=replace(get_settings(), auto_refresh=True))
    with TestClient(app):
        pass
    assert app.state.database is not None  # not closed under the running refresh
    release.set()
    app.state.refresh_thread.join(timeout=30)
    app.state.database.close()
