"""`POST /admin/rebuild`: the rebuild as a background job, and the guard that keeps writes from
racing it. Built on the synthetic scenario of test_rebuild.py (invented values)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.api.main import create_app
from tik.api.routes.marketdata import _running
from tik.config import Settings
from tik.db.enums import JobKind, JobStatus
from tik.db.models import Account, Import, Job, Transaction
from tik.db.session import open_database

from ..synthetic import make_synthetic as ms
from ..test_rebuild import build, dump, settings  # noqa: F401  (the fixture)
from .test_routes import database, error

HEADERS = {"X-Tik-Portfolio": "1"}


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:  # noqa: F811
    build(settings)
    app = create_app()
    with TestClient(app) as c:
        # `build` leaves a staged file with no stored preview: the app's start resumes the import
        # queue's worker for it, and a rebuild is refused while a worker runs.
        thread = app.state.queue_thread
        if thread is not None:
            thread.join(timeout=60)
            assert not thread.is_alive()
        yield c


def same(a: dict[str, list[str]], b: dict[str, list[str]]) -> bool:
    """The data is equal (the jobs table has the rebuild's own row, and a failed one is logged)."""
    own = ("jobs", "error_log")
    return {k: v for k, v in a.items() if k not in own} == {
        k: v for k, v in b.items() if k not in own
    }


def start(client: TestClient) -> dict[str, Any]:
    resp = client.post("/api/admin/rebuild", headers=HEADERS)
    assert resp.status_code == 202, resp.text
    # TestClient runs background tasks before it returns.
    job = client.get(f"/api/marketdata/jobs/{resp.json()['id']}", headers=HEADERS)
    out: dict[str, Any] = job.json()
    return out


@pytest.fixture
def running_rebuild(client: TestClient) -> Iterator[int]:
    """A rebuild this process is (pretending to be) running."""
    with database(client).sessions() as s:
        job = Job(kind=JobKind.REBUILD, status=JobStatus.RUNNING, created_at=datetime.now(UTC))
        s.add(job)
        s.commit()
        job_id = job.id
    _running.add(job_id)
    yield job_id
    _running.discard(job_id)


@pytest.mark.postgres
def test_the_rebuild_runs_as_a_job_and_counts_what_it_did(
    client: TestClient,
    settings: Settings,  # noqa: F811
) -> None:
    before = dump(settings)
    job = start(client)
    assert (job["kind"], job["status"], job["error"]) == ("rebuild", "succeeded", None)
    assert job["rebuild"] == {
        "imports_replayed": 9,
        "answers_reapplied": 5,
        "answers_dropped": 0,
        "maya_files": 1,
        "held_kept": 0,
        "securities_merged": 0,
        "corrections_left_out": 0,
    }
    assert job["started_at"] and job["finished_at"]
    assert same(dump(settings), before)
    listed = client.get("/api/marketdata/jobs", params={"kind": "rebuild"}, headers=HEADERS)
    assert [j["id"] for j in listed.json()] == [job["id"]]


@pytest.mark.postgres
def test_a_second_start_while_one_runs_is_refused(client: TestClient, running_rebuild: int) -> None:
    error(client.post("/api/admin/rebuild", headers=HEADERS), 409, "job_running")


def test_a_running_refresh_also_blocks_it(client: TestClient) -> None:
    with database(client).sessions() as s:
        job = Job(
            kind=JobKind.MARKETDATA_REFRESH,
            status=JobStatus.RUNNING,
            created_at=datetime.now(UTC),
        )
        s.add(job)
        s.commit()
        _running.add(job.id)
        job_id = job.id
    try:
        error(client.post("/api/admin/rebuild", headers=HEADERS), 409, "job_running")
    finally:
        _running.discard(job_id)


@pytest.mark.postgres
def test_writes_that_would_race_it_are_refused(client: TestClient, running_rebuild: int) -> None:
    refused = [
        client.post("/api/imports", files=[("files", ("a.csv", b"x"))], headers=HEADERS),
        client.post("/api/imports/1/commit", json={}, headers=HEADERS),
        client.delete("/api/imports/1", headers=HEADERS),
        client.post("/api/imports/prices/abc/commit", headers=HEADERS),
        client.delete("/api/imports/prices/abc", headers=HEADERS),
        client.post("/api/imports/tracks/abc/commit", headers=HEADERS),
        client.post("/api/health/transfers/pairs", json={"out_id": 1, "in_id": 2}, headers=HEADERS),
        client.delete("/api/health/transfers/answers/1", headers=HEADERS),
        client.put("/api/health/tracks/1", json={"track_id": None}, headers=HEADERS),
        client.delete("/api/health/tracks/1", headers=HEADERS),
        client.put(
            "/api/health/closed/1",
            json={"closed": True, "data_as_of": "2025-01-31"},
            headers=HEADERS,
        ),
        client.delete("/api/health/closed/1", headers=HEADERS),
        client.post("/api/health/quiet", json={}, headers=HEADERS),
        client.patch("/api/securities/1", json={}, headers=HEADERS),
        client.post("/api/securities/1/prices", json={}, headers=HEADERS),
        client.post("/api/securities/1/splits", json={}, headers=HEADERS),
        client.delete("/api/securities/1/splits/2025-01-01", headers=HEADERS),
        client.put("/api/securities/1/fund", json={}, headers=HEADERS),
        client.delete("/api/securities/1/fund", headers=HEADERS),
        client.put("/api/securities/1/classification", json={}, headers=HEADERS),
        client.post("/api/admin/currency-questions/1", json={"currency": "USD"}),
        client.post(
            "/api/admin/security-questions/1",
            json={"answer": "keep", "stored": None, "merges_with": None},
        ),
        client.delete("/api/admin/security-questions/1/answer"),
        client.post("/api/tags", json={"name": "x"}, headers=HEADERS),
        client.patch("/api/tags/1", json={"name": "x"}, headers=HEADERS),
        client.delete("/api/tags/1", headers=HEADERS),
        client.put("/api/securities/1/tags", json={"tag_ids": []}, headers=HEADERS),
        client.patch("/api/accounts/1", json={}, headers=HEADERS),
        client.patch("/api/me", json={"name": "x"}),
        client.post("/api/feedback", json={"note": "x"}),
        client.delete("/api/feedback/1"),
        client.post("/api/portfolios", json={"name": "Another"}),
        client.patch("/api/portfolios/1", json={"name": "Renamed"}),
        client.post("/api/marketdata/refresh", headers=HEADERS),
        client.post("/api/imports/fetch/kraken", headers=HEADERS),
    ]
    for resp in refused:
        error(resp, 409, "rebuild_running")
    # Reading still works.
    assert client.get("/api/accounts", headers=HEADERS).status_code == 200


def test_a_finished_rebuild_no_longer_blocks_writes(client: TestClient) -> None:
    start(client)
    resp = client.patch("/api/accounts/1", json={}, headers=HEADERS)
    assert resp.status_code != 409 or resp.json()["code"] != "rebuild_running"


def test_a_rebuild_that_cannot_start_names_it_and_changes_nothing(
    client: TestClient,
    settings: Settings,  # noqa: F811
) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        imp = s.scalars(select(Import).where(Import.file_name == "e.xlsx")).one()
        path = settings.raw_store / imp.raw_path
        data = path.read_bytes()
        path.unlink()
    db.close()
    before = dump(settings)
    job = start(client)
    assert (job["status"], job["error_code"]) == ("failed", "rebuild_refused")
    assert "e.xlsx" in job["error"] and job["rebuild"] is None
    assert job["problems"] == [{"code": "file_missing", "file": "e.xlsx"}]
    assert same(dump(settings), before)
    path.write_bytes(b"not a workbook")
    job = start(client)
    assert (job["status"], job["error_code"]) == ("failed", "rebuild_failed")
    assert same(dump(settings), before)
    assert len(dump(settings)["error_log"]) == 1  # the failure, for whoever runs tik
    path.write_bytes(data)
    assert start(client)["status"] == "succeeded"


def test_an_unexpected_error_is_a_failed_job(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise ValueError("boom")

    monkeypatch.setattr("tik.api.routes.admin.rebuild", boom)
    job = start(client)
    assert (job["status"], job["error_code"], job["error"]) == (
        "failed",
        "rebuild_failed",
        "something went wrong",
    )


def test_a_running_rebuild_keeps_refreshes_and_fetches_from_claiming(
    client: TestClient, running_rebuild: int
) -> None:
    from tik.api.errors import ApiError
    from tik.api.routes.marketdata import claim_job, start_refresh_if_due

    db = database(client)
    with db.sessions() as s:
        for kind in (JobKind.MARKETDATA_REFRESH, JobKind.FETCH_KRAKEN):
            with pytest.raises(ApiError):
                claim_job(s, kind)
    assert start_refresh_if_due(db) is False  # the refresh at app start waits too


def test_a_rebuild_is_visible_in_every_portfolio_to_the_local_user(client: TestClient) -> None:
    job = start(client)
    other = client.post("/api/portfolios", json={"name": "Second portfolio"}).json()["id"]
    seen = client.get(
        "/api/marketdata/jobs", params={"kind": "rebuild"}, headers={"X-Tik-Portfolio": str(other)}
    )
    assert [j["id"] for j in seen.json()] == [job["id"]]
    one = client.get(f"/api/marketdata/jobs/{job['id']}", headers={"X-Tik-Portfolio": str(other)})
    assert one.status_code == 200


def test_a_job_that_is_not_pending_is_left_alone_and_a_lost_row_is_only_logged(
    client: TestClient,
    settings: Settings,  # noqa: F811
) -> None:
    from tik.api.routes.admin import run_rebuild

    db = database(client)
    with db.sessions() as s:
        job = Job(kind=JobKind.REBUILD, status=JobStatus.FAILED, created_at=datetime.now(UTC))
        s.add(job)
        s.commit()
        job_id = job.id
    before = dump(settings)
    run_rebuild(db, settings, job_id)
    with db.sessions() as s:
        assert s.get_one(Job, job_id).status is JobStatus.FAILED
    run_rebuild(db, settings, 9999)  # no such row: logged, nothing raised
    assert same(dump(settings), before)


def test_data_health_lists_files_missing_and_an_identical_upload_restores_them(
    client: TestClient,
    settings: Settings,  # noqa: F811
) -> None:
    from tik.ingest.raw_store import sha256_hex

    def notes() -> list[dict[str, Any]]:
        resp = client.get("/api/health/rebuild", headers=HEADERS)
        assert resp.status_code == 200
        out: list[dict[str, Any]] = resp.json()
        return out

    assert notes() == []
    report = ms.otsar_transactions_xls(ms.OTSAR_TXS[:-1])
    maya_file = ms.maya_prices_csv()
    (settings.raw_store / f"{sha256_hex(report)}.xls").unlink()
    (settings.raw_store / f"{sha256_hex(maya_file)}.csv").unlink()
    found = {n["code"]: n for n in notes()}
    assert set(found) == {"raw_file_missing", "price_file_missing"}
    assert found["raw_file_missing"]["level"] == "warning"
    assert found["raw_file_missing"]["params"]["file"] == "o2.xls"
    account = found["raw_file_missing"]["params"]["account"]
    with database(client).sessions() as s:  # its name only: no codes or dates
        assert account in s.scalars(select(Account.display_name)).all()
    assert found["price_file_missing"]["params"]["security_name"]
    assert "Upload the same file again" in found["raw_file_missing"]["text"]
    # The same bytes again: nothing is imported (the report is already there), the copy is back.
    for name, data in (("o2.xls", report), ("prices.csv", maya_file)):
        resp = client.post("/api/imports", files=[("files", (name, data))], headers=HEADERS)
        assert resp.status_code == 201, resp.text
    assert notes() == []
    assert (settings.raw_store / f"{sha256_hex(report)}.xls").read_bytes() == report
    assert client.post("/api/admin/rebuild", headers=HEADERS).status_code == 202


def test_another_portfolios_missing_files_are_not_listed(
    client: TestClient,
    settings: Settings,  # noqa: F811
) -> None:
    from tik.ingest.raw_store import sha256_hex

    (
        settings.raw_store / f"{sha256_hex(ms.otsar_transactions_xls(ms.OTSAR_TXS[:-1]))}.xls"
    ).unlink()
    other = client.post("/api/portfolios", json={"name": "Other"})
    assert other.status_code in (200, 201), other.text
    mine = client.get("/api/health/rebuild", headers=HEADERS).json()
    assert [n["code"] for n in mine] == ["raw_file_missing"]
    theirs = client.get("/api/health/rebuild", headers={"X-Tik-Portfolio": str(other.json()["id"])})
    assert theirs.json() == []


@pytest.mark.postgres
def test_a_commit_that_fails_is_the_rebuilds_normal_failure(
    client: TestClient,
    settings: Settings,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import OperationalError

    from tik.api.routes import admin

    real = admin.rebuild
    failed: list[bool] = []

    def with_failing_commit(session: Any, *a: Any, **k: Any) -> Any:
        real_commit = session.commit

        def commit() -> None:
            if failed:
                real_commit()
                return
            failed.append(True)
            raise OperationalError("COMMIT", {}, Exception("database is locked"))

        session.commit = commit
        try:
            return real(session, *a, **k)
        finally:
            session.commit = real_commit

    before = dump(settings)
    monkeypatch.setattr(admin, "rebuild", with_failing_commit)
    job = start(client)
    assert (job["status"], job["error_code"]) == ("failed", "rebuild_failed")
    # The type only: the message (kept in the error log) may name another portfolio's rows.
    assert job["error"] == "OperationalError"
    assert "locked" not in job["error"]
    assert len(dump(settings)["error_log"]) == 1
    assert same(dump(settings), before)


def test_a_refusal_about_another_portfolios_file_names_nothing_of_it(
    client: TestClient,
    settings: Settings,  # noqa: F811
) -> None:
    with database(client).sessions() as s:
        imp = s.scalars(select(Import).where(Import.file_name == "e.xlsx")).one()
        (settings.raw_store / imp.raw_path).unlink()
    other = client.post("/api/portfolios", json={"name": "Other"})
    assert other.status_code in (200, 201), other.text
    headers = {"X-Tik-Portfolio": str(other.json()["id"])}
    resp = client.post("/api/admin/rebuild", headers=headers)
    assert resp.status_code == 202, resp.text
    job = client.get(f"/api/marketdata/jobs/{resp.json()['id']}", headers=headers).json()
    assert (job["status"], job["error_code"]) == ("failed", "rebuild_refused")
    assert job["problems"] == [{"code": "file_missing_other", "file": None}]
    for leak in ("e.xlsx", "excellence", "otsar", "import "):
        assert leak not in job["error"].lower()
    # The owner still sees which file it is.
    mine = start(client)
    assert mine["problems"] == [{"code": "file_missing", "file": "e.xlsx"}]


def test_a_refusal_about_another_portfolios_price_file_names_nothing_of_it(
    client: TestClient,
    settings: Settings,  # noqa: F811
) -> None:
    from tik.ingest.raw_store import sha256_hex

    maya_file = ms.maya_prices_csv()
    (settings.raw_store / f"{sha256_hex(maya_file)}.csv").unlink()
    other = client.post("/api/portfolios", json={"name": "Other"})
    assert other.status_code in (200, 201), other.text
    headers = {"X-Tik-Portfolio": str(other.json()["id"])}
    resp = client.post("/api/admin/rebuild", headers=headers)
    assert resp.status_code == 202, resp.text
    job = client.get(f"/api/marketdata/jobs/{resp.json()['id']}", headers=headers).json()
    assert (job["status"], job["error_code"]) == ("failed", "rebuild_refused")
    assert job["problems"] == [{"code": "price_file_other", "file": None}]
    assert sha256_hex(maya_file)[:12] not in job["error"]
    assert "Maya price file" not in job["error"]
    # The owner is told about its own file.
    mine = start(client)
    assert [p["code"] for p in mine["problems"]] == ["price_file"]


def test_a_price_file_no_portfolio_holds_is_said_so_with_what_to_do(
    client: TestClient,
    settings: Settings,  # noqa: F811
) -> None:
    """A Maya file the backfill found (no portfolio) on a security no portfolio holds any more:
    no Data page lists it, so every portfolio is told that, not to add it from a Data page."""
    from sqlalchemy import delete, update

    from tik.db.models import HoldingsSnapshot, PriceFile, Transaction
    from tik.ingest.raw_store import sha256_hex

    maya_file = ms.maya_prices_csv()
    sha = sha256_hex(maya_file)
    with database(client).sessions() as s:
        row = s.scalars(select(PriceFile).where(PriceFile.sha256 == sha)).first()
        assert row is not None
        security_id = row.security_id
        s.execute(update(PriceFile).where(PriceFile.sha256 == sha).values(portfolio_id=None))
        for model in (Transaction, HoldingsSnapshot):
            s.execute(delete(model).where(model.security_id == security_id))
        s.commit()
    (settings.raw_store / f"{sha}.csv").unlink()
    owner = client.get("/api/portfolios").json()[0]["id"]
    other = client.post("/api/portfolios", json={"name": "Other"})
    assert other.status_code in (200, 201), other.text
    for pid in (owner, other.json()["id"]):
        headers = {"X-Tik-Portfolio": str(pid)}
        resp = client.post("/api/admin/rebuild", headers=headers)
        assert resp.status_code == 202, resp.text
        job = client.get(f"/api/marketdata/jobs/{resp.json()['id']}", headers=headers).json()
        assert (job["status"], job["error_code"]) == ("failed", "rebuild_refused")
        assert job["problems"] == [{"code": "price_file_unheld", "file": None}]
        assert sha[:12] not in job["error"]


# ---- how far it is (#557) ----

FILES = 11  # the scenario's: 9 committed reports, a held one and a price file


def watch(client: TestClient, monkeypatch: pytest.MonkeyPatch, seen: list[dict[str, Any]]) -> None:
    """After each step of the rebuild, read its job as the page does."""
    from tik.api.routes import admin

    real = admin.ProgressRecorder.__call__

    def call(self: Any, done: int, total: int) -> None:
        real(self, done, total)
        seen.append(client.get(f"/api/marketdata/jobs/{self.job_id}", headers=HEADERS).json())

    monkeypatch.setattr(admin.ProgressRecorder, "__call__", call)


@pytest.mark.postgres
def test_a_running_rebuild_says_how_many_files_it_has_read(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.api.routes import admin, marketdata

    monkeypatch.setattr(admin, "PROGRESS_EVERY", 0.0)
    seen: list[dict[str, Any]] = []
    watch(client, monkeypatch, seen)
    job = start(client)
    assert [j["rebuild_progress"] for j in seen] == [
        {"done": n, "total": FILES} for n in range(FILES + 1)
    ]
    assert {j["status"] for j in seen} == {"running"}
    assert job["status"] == "succeeded" and job["rebuild_progress"] is None
    assert marketdata._progress == {}
    with database(client).sessions() as s:
        assert "progress" not in (s.get_one(Job, job["id"]).result_json or {})


def test_fewer_price_files_than_counted_still_ends_as_finishing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.api.routes import admin

    monkeypatch.setattr(admin, "PROGRESS_EVERY", 0.0)
    # As when the replay makes one of two securities that had the same file.
    monkeypatch.setattr("tik.ingest.rebuild.count_price_files", lambda _session: 2)
    seen: list[dict[str, Any]] = []
    watch(client, monkeypatch, seen)
    assert start(client)["status"] == "succeeded"
    assert [j["rebuild_progress"]["done"] for j in seen[-2:]] == [FILES, FILES + 1]
    assert seen[-1]["rebuild_progress"]["total"] == FILES + 1


@pytest.mark.postgres
def test_progress_is_not_written_for_each_file(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.api.routes import admin

    saved: list[dict[str, int]] = []
    monkeypatch.setattr(admin, "PROGRESS_EVERY", 3600.0)
    monkeypatch.setattr(admin.ProgressRecorder, "_save", lambda _self, p: saved.append(p))
    assert start(client)["status"] == "succeeded"
    assert saved == [{"done": 0, "total": FILES}, {"done": FILES, "total": FILES}]


@pytest.mark.postgres_only
def test_progress_is_readable_elsewhere_while_the_rebuilds_rows_are_not(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.api.routes import admin

    db = database(client)
    monkeypatch.setattr(admin, "PROGRESS_EVERY", 0.0)

    def ids(session: Any) -> set[int]:
        return set(session.scalars(select(Transaction.id)))

    with db.sessions() as s:
        before = ids(s)
    real = admin.rebuild
    checked: list[int] = []

    def looking(session: Any, *args: Any, progress: Any, **kwargs: Any) -> Any:
        def tell(done: int, total: int) -> None:
            progress(done, total)
            with db.sessions() as other:  # another connection
                stored = other.scalars(select(Job).where(Job.kind == JobKind.REBUILD)).one()
                assert (stored.result_json or {})["progress"] == {"done": done, "total": total}
                assert ids(other) == before
            assert ids(session) != before  # deleted, and partly written again
            checked.append(done)

        return real(session, *args, progress=tell, **kwargs)

    monkeypatch.setattr(admin, "rebuild", looking)
    assert start(client)["status"] == "succeeded"
    assert checked == list(range(FILES + 1))
    with db.sessions() as s:
        assert ids(s).isdisjoint(before)


@pytest.mark.postgres
def test_a_rebuild_that_fails_after_reporting_progress_changes_nothing(
    client: TestClient,
    settings: Settings,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tik.api.routes import admin, marketdata

    monkeypatch.setattr(admin, "PROGRESS_EVERY", 0.0)
    seen: list[dict[str, Any]] = []
    watch(client, monkeypatch, seen)

    def boom(*_: object) -> None:
        raise ValueError("boom")

    monkeypatch.setattr("tik.ingest.rebuild.mark_all_previews_due", boom)  # the last step
    before = dump(settings)
    job = start(client)
    assert seen[-1]["rebuild_progress"] == {"done": FILES, "total": FILES}
    assert (job["status"], job["error_code"]) == ("failed", "rebuild_failed")
    assert job["rebuild_progress"] is None and marketdata._progress == {}
    assert same(dump(settings), before)
    with database(client).sessions() as s:
        assert "progress" not in (s.get_one(Job, job["id"]).result_json or {})


@pytest.mark.postgres
def test_a_rebuild_that_cannot_record_its_progress_still_finishes(
    client: TestClient,
    settings: Settings,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tik.api.routes import admin

    monkeypatch.setattr(admin, "PROGRESS_EVERY", 0.0)
    tried: list[dict[str, int]] = []

    def broken(_self: object, progress: dict[str, int]) -> None:
        tried.append(progress)
        raise OSError("no connection")

    monkeypatch.setattr(admin.ProgressRecorder, "_save", broken)
    before = dump(settings)
    job = start(client)
    assert (job["status"], job["rebuild_progress"]) == ("succeeded", None)
    assert same(dump(settings), before)
    # Not tried for each file, which could make the rebuild wait each time.
    assert tried == [{"done": 0, "total": FILES}, {"done": FILES, "total": FILES}]


@pytest.mark.postgres
def test_a_rebuild_that_was_cut_off_shows_no_progress(client: TestClient) -> None:
    with database(client).sessions() as s:
        job = Job(
            kind=JobKind.REBUILD, status=JobStatus.RUNNING, created_at=datetime.now(UTC),
            result_json={"progress": {"done": 1, "total": 4}},
        )  # fmt: skip
        s.add(job)
        s.commit()
        job_id = job.id
    out = client.get(f"/api/marketdata/jobs/{job_id}", headers=HEADERS).json()
    assert (out["status"], out["error_code"]) == ("failed", "interrupted")
    assert out["rebuild_progress"] is None
