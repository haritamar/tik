"""Approving staged files together on the server (old#502): one request records a run, the import
worker saves its files one by one in the order a person would, each as a commit with `batch`
would, and the Data page reads the run's progress from the pending list."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.api import import_queue
from tik.api.import_queue import commit_run_file
from tik.api.main import create_app
from tik.config import get_settings
from tik.db.enums import ErrorKind, ImportStatus, JobKind, JobStatus, ReportKind
from tik.db.models import (
    ErrorLog,
    HoldingsSnapshot,
    Import,
    ImportRun,
    Job,
    Transaction,
    User,
)
from tik.ingest import queue, runs
from tik.ingest.staging import ImportError_, ImportService
from tik.ingest.window_replace import Diff

from ..synthetic import make_synthetic as ms
from ..test_ingest_flow import rezip
from .test_import_queue import pending, work
from .test_imports import SYNTHETIC, commit, month_ends, staged, upload
from .test_routes import database, error


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Call it once the files are staged: no worker starts after a request from then on, so the
    run waits until the test runs one."""

    def hold() -> None:
        monkeypatch.setattr("tik.api.routes.imports.kick", lambda *_args: None)
        monkeypatch.setattr("tik.api.routes.imports.kick_if_work", lambda *_args: None)

    return hold


def body(*files: dict[str, Any]) -> dict[str, Any]:
    return {"files": [{"id": f["id"], "seen": f["preview"]["token"]} for f in files]}


def post(client: TestClient, *files: dict[str, Any]) -> Any:
    return client.post("/api/imports/approve", json=body(*files))


def run_row(client: TestClient, run_id: int) -> ImportRun:
    with database(client).sessions() as session:
        run = session.get_one(ImportRun, run_id)
        session.expunge(run)
        return run


def upload_ready(client: TestClient, count: int = 3) -> dict[str, dict[str, Any]]:
    days = month_ends(count)
    out = upload(
        client,
        "otsar_transactions.xls",
        **{f"{d}.xls": ms.otsar_statement_xls(day=d) for d in days},
    )
    files = {name: staged(f) for name, f in out.items()}
    assert all(f["preview"]["ready"] for f in files.values())
    return files


def committed(client: TestClient) -> int:
    with database(client).sessions() as session:
        return len(
            session.scalars(select(Import).where(Import.status == ImportStatus.COMMITTED)).all()
        )


# ---- the order -----------------------------------------------------------------------------


def fake(id: int, kind: ReportKind, **dates: date | None) -> Import:
    return Import(id=id, report_kind=kind, **dates)


def test_the_saving_order() -> None:
    t, h = ReportKind.TRANSACTIONS, ReportKind.HOLDINGS
    files = [
        fake(1, h, as_of=date(2025, 1, 31)),
        fake(2, t, period_from=date(2025, 3, 1), period_to=date(2025, 3, 31)),
        fake(3, t, period_from=date(2025, 1, 1), period_to=date(2025, 6, 30)),
        fake(4, t, period_from=date(2025, 1, 1), period_to=date(2025, 2, 28)),
        fake(5, h, as_of=date(2024, 12, 31)),
        fake(6, h),  # no date yet
        fake(7, t),  # no period yet
        fake(8, t, period_from=date(2025, 1, 1), period_to=date(2025, 2, 28)),  # tie with 4
        fake(9, h, as_of=date(2024, 12, 31)),  # tie with 5
    ]
    assert [i.id for i in runs.saving_order(files)] == [7, 4, 8, 3, 2, 6, 5, 9, 1]


# ---- a run ---------------------------------------------------------------------------------


@pytest.mark.postgres
def test_a_run_saves_its_files_in_order_with_one_backup(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = upload_ready(client, 3)
    seen: list[tuple[int, bool]] = []
    real = ImportService.commit

    def spy(self: ImportService, imp_id: int, *, backup: bool = True, **kw: Any) -> Any:
        seen.append((imp_id, backup))
        return real(self, imp_id, backup=backup, **kw)

    monkeypatch.setattr(ImportService, "commit", spy)
    ordered = [
        files["otsar_transactions.xls"],
        *[f for n, f in files.items() if n != "otsar_transactions.xls"],
    ]
    resp = post(client, *reversed(ordered))  # any order in
    assert resp.status_code == 201, resp.text  # the worker ran after the response
    out = resp.json()
    assert out["count"] == 4 and out["not_saved"] == [] and out["finished"] is False
    # Transactions before holdings, holdings by date; one backup, taken by the first.
    assert seen == [(f["id"], i == 0) for i, f in enumerate(ordered)]
    final = pending(client)
    assert (
        final["run"]["finished"] and final["run"]["saved"] == 4 and final["run"]["not_saved"] == []
    )
    assert final["run"]["id"] == out["id"] and final["run"]["finished_at"] is not None
    assert final["imports"] == [] and final["counts"]["saving"] == 0
    assert committed(client) == 4
    with database(client).sessions() as session:
        assert session.query(Transaction).count() == len(ms.OTSAR_TXS)
        assert (
            session.scalars(
                select(Import.commit_run_id).where(Import.commit_run_id.is_not(None))
            ).all()
            == []
        )
    backups = list(get_settings().backups_dir.glob("tik-import-*.db"))
    assert len(backups) == (1 if database(client).engine.dialect.name == "sqlite" else 0)


def test_the_run_shows_its_progress_and_holds_its_files(
    client: TestClient, held: Callable[[], None]
) -> None:
    files = upload_ready(client, 2)
    held()
    ids = [f["id"] for f in files.values()]
    run_id = post(client, *files.values()).json()["id"]
    mid = pending(client)
    assert mid["counts"]["saving"] == 3 and mid["counts"]["ready"] == 0
    assert mid["run"]["count"] == 3 and mid["run"]["saved"] == 0 and not mid["run"]["finished"]
    assert all(i["in_run"] for i in mid["imports"])
    # Nothing changes under the worker: no second run, no change, no save, no discard.
    error(post(client, *files.values()), 409, "approve_running")
    for imp_id in ids:
        error(client.patch(f"/api/imports/{imp_id}", json={"account_id": 1}), 409, "import_in_run")
        error(commit(client, imp_id), 409, "import_in_run")
        error(client.delete(f"/api/imports/{imp_id}"), 409, "import_in_run")
    # The page of the previous release saves a file of the run? It is held too (409 above). One
    # file handled by the worker: the list shows it.
    commit_run_file(database(client), get_settings(), run_id)
    after = pending(client)
    assert after["run"]["saved"] == 1 and after["counts"]["saving"] == 2
    assert [i["id"] for i in after["imports"] if i["in_run"]] and len(after["imports"]) == 2
    work(client)
    done = pending(client)
    assert done["run"]["finished"] and done["run"]["saved"] == 3 and done["counts"]["saving"] == 0
    # A new run once the last has finished.
    assert post(client).status_code == 422  # nothing approved is not a run
    assert client.get("/api/imports/pending").json()["run"]["id"] == run_id


def test_files_that_are_not_ready_or_not_as_seen_are_left_staged(client: TestClient) -> None:
    ready = upload_ready(client, 1)
    spark = staged(upload(client, "spark_transactions.xlsx")["spark_transactions.xlsx"])
    first, second = (
        ready["otsar_transactions.xls"],
        next(f for n, f in ready.items() if n != "otsar_transactions.xls"),
    )
    resp = client.post(
        "/api/imports/approve",
        json={"files": [
            {"id": first["id"], "seen": first["preview"]["token"]},
            {"id": spark["id"], "seen": "x"},  # asks: blocked
            {"id": second["id"], "seen": "not-what-was-seen"},
        ]},
    )  # fmt: skip
    assert resp.status_code == 201, resp.text
    run = pending(client)["run"]
    assert run["finished"] and run["saved"] == 1 and run["count"] == 3
    assert {(n["id"], n["code"]) for n in run["not_saved"]} == {
        (spark["id"], "import_blocked"),
        (second["id"], "preview_changed"),
    }
    assert {n["file_name"] for n in run["not_saved"]} == {spark["file_name"], second["file_name"]}
    listed = {i["id"]: i for i in pending(client)["imports"]}
    assert set(listed) == {spark["id"], second["id"]}
    assert all(not i["in_run"] and i["status"] == "staged" for i in listed.values())
    # The live preview is on the file (the page reads the stored one).
    with database(client).sessions() as session:
        left = session.get_one(Import, second["id"])
        assert left.preview_json is not None and left.commit_run_id is None
        # Computed with the approving user's rights, which the worker's recompute keeps (old#513).
        approver = session.scalars(select(ImportRun)).one().user_id
        assert (left.summary_json or {})["preview_by"] == approver


def test_a_file_that_would_replace_rows_is_left(client: TestClient) -> None:
    short = ms.otsar_transactions_xls([*ms.OTSAR_TXS[:-1]])
    out = upload(client, "otsar_transactions.xls", **{"short.xls": short})
    files = [staged(f) for f in out.values()]
    assert all(f["preview"]["ready"] for f in files)
    assert post(client, *files).status_code == 201
    run = pending(client)["run"]
    assert run["saved"] == 1
    assert [n["code"] for n in run["not_saved"]] == ["would_replace_rows"]


def test_a_holdings_report_saved_again_replaces_nothing(client: TestClient) -> None:
    """Two copies of a holdings report (other bytes, the same holdings): saving all saves both,
    with no "would replace" left, and the second changes nothing."""
    first = staged(upload(client, "excellence_holdings.xlsx")["excellence_holdings.xlsx"])
    data = (SYNTHETIC / "excellence_holdings.xlsx").read_bytes()
    copy = staged(upload(client, **{"copy.xlsx": rezip(data)})["copy.xlsx"])
    assert copy["preview"]["holdings_replaced"] == 0 and copy["preview"]["ready"]
    assert post(client, first, copy).status_code == 201
    run = pending(client)["run"]
    assert (run["saved"], run["not_saved"]) == (2, [])
    with database(client).sessions() as session:
        rows = session.scalars(select(HoldingsSnapshot)).all()
        assert {r.import_id for r in rows} == {copy["id"]}
        assert len(rows) == copy["preview"]["holdings_new"]


def test_a_file_that_would_remove_much_is_not_confirmed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = upload_ready(client, 0)
    only = files["otsar_transactions.xls"]
    monkeypatch.setattr(Diff, "warning", property(lambda self: True))
    assert post(client, only).status_code == 201
    run = pending(client)["run"]
    assert run["saved"] == 0 and [n["code"] for n in run["not_saved"]] == ["confirm_removals"]


def test_a_file_not_staged_when_asked_is_listed(
    client: TestClient, held: Callable[[], None]
) -> None:
    files = upload_ready(client, 2)
    mine, gone, saved = (files[n] for n in files)
    assert commit(client, saved["id"]).status_code == 200
    assert client.delete(f"/api/imports/{gone['id']}").status_code == 204
    held()
    resp = client.post(
        "/api/imports/approve",
        json={
            "files": [
                {"id": i, "seen": "s"}
                for i in (mine["id"], gone["id"], saved["id"], 9999, mine["id"])
            ]
        },
    )
    assert resp.status_code == 201, resp.text
    out = resp.json()
    assert out["count"] == 4 and not out["finished"]
    assert {(n["id"], n["file_name"], n["code"]) for n in out["not_saved"]} == {
        (gone["id"], gone["file_name"], "import_not_staged"),
        (saved["id"], saved["file_name"], "import_not_staged"),
        (9999, "", "import_not_found"),
    }


def test_nothing_to_save_is_a_finished_run(client: TestClient) -> None:
    resp = client.post("/api/imports/approve", json={"files": [{"id": 9999, "seen": "s"}]})
    out = resp.json()
    assert resp.status_code == 201 and out["finished"] and out["saved"] == 0 and out["finished_at"]
    assert (
        client.post("/api/imports/approve", json={"files": [{"id": 9999, "seen": "s"}]}).status_code
        == 201
    )


def test_a_file_discarded_during_the_run_is_listed(
    client: TestClient, held: Callable[[], None]
) -> None:
    files = upload_ready(client, 1)
    held()
    a, b = files.values()
    post(client, a, b)
    with database(client).sessions() as session:
        session.get_one(Import, b["id"]).status = ImportStatus.DISCARDED
        session.commit()
    work(client)
    run = pending(client)["run"]
    assert run["saved"] == 1 and [(n["id"], n["code"]) for n in run["not_saved"]] == [
        (b["id"], "import_not_staged")
    ]


def test_a_commit_that_breaks_is_logged_and_left(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = upload_ready(client, 1)
    a, b = files.values()
    real = ImportService.commit

    def broken(self: ImportService, imp_id: int, **kw: Any) -> Any:
        if imp_id == a["id"]:
            raise RuntimeError("boom")
        return real(self, imp_id, **kw)

    monkeypatch.setattr(ImportService, "commit", broken)
    assert post(client, a, b).status_code == 201
    run = pending(client)["run"]
    assert run["saved"] == 1 and [(n["id"], n["code"]) for n in run["not_saved"]] == [
        (a["id"], "commit_failed")
    ]
    with database(client).sessions() as session:
        assert session.get_one(Import, a["id"]).status is ImportStatus.STAGED
        assert session.query(ErrorLog).filter_by(kind=ErrorKind.IMPORT_COMMIT).count() == 1


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        (ImportService.__module__ + ".PreviewChangedError", "preview_changed"),
        (ImportService.__module__ + ".ReplacedError", "replaced_since_staged"),
        (ImportService.__module__ + ".ImportError_", "import_blocked"),
    ],
)
def test_a_commit_that_refuses_is_left_with_its_reason(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, raised: str, code: str
) -> None:
    import importlib

    module, name = raised.rsplit(".", 1)
    error_type = getattr(importlib.import_module(module), name)
    files = upload_ready(client, 0)
    only = files["otsar_transactions.xls"]

    def refuse(self: ImportService, imp_id: int, **kw: Any) -> Any:
        raise error_type("no")

    monkeypatch.setattr(ImportService, "commit", refuse)
    assert post(client, only).status_code == 201
    run = pending(client)["run"]
    assert run["saved"] == 0 and [n["code"] for n in run["not_saved"]] == [code]
    assert pending(client)["counts"]["saving"] == 0


def test_a_preview_that_cannot_be_kept_still_records_the_refusal(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = upload_ready(client, 0)
    only = files["otsar_transactions.xls"]
    calls = {"n": 0}
    real = import_queue.build_preview

    def flaky(*args: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("nope")
        return real(*args, **kw)

    monkeypatch.setattr(import_queue, "build_preview", flaky)
    resp = client.post(
        "/api/imports/approve", json={"files": [{"id": only["id"], "seen": "wrong"}]}
    )
    assert resp.status_code == 201
    run = pending(client)["run"]
    assert [n["code"] for n in run["not_saved"]] == ["preview_changed"]


def test_a_preview_that_cannot_be_computed_is_a_failed_file(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = upload_ready(client, 0)
    only = files["otsar_transactions.xls"]

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("no preview")

    monkeypatch.setattr(import_queue, "previewed", boom)
    assert post(client, only).status_code == 201
    run = pending(client)["run"]
    assert [n["code"] for n in run["not_saved"]] == ["commit_failed"]


# ---- the worker's side -----------------------------------------------------------------------


@pytest.mark.postgres
def test_a_run_takes_turns_with_queued_files_and_keeps_previews_for_after(
    client: TestClient, held: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    files = upload_ready(client, 2)
    held()
    post(client, *files.values())
    # A file of another portfolio waits, and a preview is due.
    other = client.post("/api/portfolios", json={"name": "Other"}).json()
    client.headers["X-Tik-Portfolio"] = "1"
    sent = client.post(
        "/api/imports",
        files=[("files", ("n.xls", ms.otsar_statement_xls(day=date(2011, 1, 31))))],
        headers={"X-Tik-Portfolio": str(other["id"])},
    ).json()
    assert sent[0]["staged"]["id"]
    new_id = sent[0]["staged"]["id"]
    order: list[str] = []
    real_process, real_due = import_queue.process, import_queue.refresh_due

    def active() -> bool:
        with database(client).sessions() as s:
            return runs.active_run(s) is not None

    def process(*a: Any, **k: Any) -> Any:
        order.append(f"process:{active()}")
        return real_process(*a, **k)

    def due(*a: Any, **k: Any) -> Any:
        order.append(f"due:{active()}")
        return real_due(*a, **k)

    monkeypatch.setattr(import_queue, "process", process)
    monkeypatch.setattr(import_queue, "refresh_due", due)
    monkeypatch.setattr(queue, "SETTLE", queue.SETTLE.__class__(0))
    work(client)
    # The queued file was read while the run was still going; previews waited for its end.
    assert "process:True" in order
    assert all(o == "due:False" for o in order if o.startswith("due"))
    assert snapshot_status(client, new_id) is ImportStatus.STAGED
    assert pending(client)["run"]["saved"] == 3


def snapshot_status(client: TestClient, import_id: int) -> ImportStatus:
    with database(client).sessions() as session:
        return session.get_one(Import, import_id).status


class Died(BaseException):
    """A worker killed in the middle of a file."""


def test_a_run_survives_a_dead_worker(
    client: TestClient, held: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    files = upload_ready(client, 2)
    held()
    run_id = post(client, *files.values()).json()["id"]
    real = ImportService.commit
    calls = {"n": 0}

    def dying(self: ImportService, imp_id: int, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise Died
        return real(self, imp_id, **kw)

    monkeypatch.setattr(ImportService, "commit", dying)
    with pytest.raises(Died):
        work(client)
    # The first file is saved and counted, the second is neither and still in the run.
    mid = run_row(client, run_id)
    assert mid.saved == 1 and mid.finished_at is None
    with database(client).sessions() as session:
        waiting = session.scalars(select(Import.id).where(Import.commit_run_id == run_id)).all()
        assert len(waiting) == 2
        job = session.scalars(
            select(Job).where(Job.kind == JobKind.IMPORT_QUEUE).order_by(Job.id.desc())
        ).first()
        assert job is not None
        assert job.status is JobStatus.RUNNING
    monkeypatch.setattr(ImportService, "commit", real)
    work(client)  # the next worker: the dead one is taken to have been interrupted
    done = run_row(client, run_id)
    assert done.saved == 3 and done.finished_at is not None and done.not_saved == []
    assert committed(client) == 3
    with database(client).sessions() as session:
        assert session.query(Transaction).count() == len(ms.OTSAR_TXS)


def test_a_run_stops_when_its_user_no_longer_manages(
    client: TestClient, held: Callable[[], None]
) -> None:
    files = upload_ready(client, 1)
    held()
    a, b = files.values()
    run_id = post(client, a, b).json()["id"]
    with database(client).sessions() as session:
        other = User(email="gone@example.com", name="gone")
        session.add(other)
        session.flush()
        session.get_one(ImportRun, run_id).user_id = other.id
        session.commit()
    work(client)
    run = pending(client)["run"]
    assert run["finished"] and run["saved"] == 0
    assert {(n["id"], n["code"]) for n in run["not_saved"]} == {
        (a["id"], "not_allowed"),
        (b["id"], "not_allowed"),
    }
    left = pending(client)
    assert left["counts"]["saving"] == 0 and left["counts"]["ready"] == 2
    assert committed(client) == 0


def test_a_run_of_a_user_who_is_gone_stops(client: TestClient, held: Callable[[], None]) -> None:
    files = upload_ready(client, 0)
    held()
    only = files["otsar_transactions.xls"]
    run_id = post(client, only).json()["id"]
    with database(client).sessions() as session:
        session.get_one(ImportRun, run_id).user_id = None
        session.commit()
    work(client)
    assert [n["code"] for n in pending(client)["run"]["not_saved"]] == ["not_allowed"]


def test_a_run_nothing_is_left_of_is_finished(client: TestClient, held: Callable[[], None]) -> None:
    files = upload_ready(client, 0)
    held()
    run_id = post(client, files["otsar_transactions.xls"]).json()["id"]
    with database(client).sessions() as session:
        for imp in session.scalars(select(Import).where(Import.commit_run_id == run_id)):
            imp.commit_run_id = None
        session.commit()
        assert queue.has_work(session)
    commit_run_file(database(client), get_settings(), run_id)
    commit_run_file(database(client), get_settings(), run_id)  # already finished: nothing
    commit_run_file(database(client), get_settings(), 999)  # no such run
    assert run_row(client, run_id).finished_at is not None


def test_a_second_portfolio_has_its_own_run(client: TestClient, held: Callable[[], None]) -> None:
    files = upload_ready(client, 0)
    held()
    post(client, files["otsar_transactions.xls"])
    other = client.post("/api/portfolios", json={"name": "Other"}).json()
    headers = {"X-Tik-Portfolio": str(other["id"])}
    # Its own list shows no run of the first, and its own request is no 409.
    assert client.get("/api/imports/pending", headers=headers).json()["run"] is None
    resp = client.post(
        "/api/imports/approve",
        json={"files": [{"id": files["otsar_transactions.xls"]["id"], "seen": "s"}]},
        headers=headers,
    )
    assert resp.status_code == 201 and resp.json()["not_saved"][0]["code"] == "import_not_found"


def spy_backups(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, bool]]:
    seen: list[tuple[int, bool]] = []
    real = ImportService.commit

    def spy(self: ImportService, imp_id: int, *, backup: bool = True, **kw: Any) -> Any:
        seen.append((imp_id, backup))
        return real(self, imp_id, backup=backup, **kw)

    monkeypatch.setattr(ImportService, "commit", spy)
    return seen


def test_a_refused_first_file_leaves_the_backup_to_the_first_saved(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = upload_ready(client, 1)
    a, b = (
        files["otsar_transactions.xls"],
        next(f for n, f in files.items() if n != "otsar_transactions.xls"),
    )
    seen = spy_backups(monkeypatch)
    resp = client.post(
        "/api/imports/approve",
        json={
            "files": [
                {"id": a["id"], "seen": "wrong"},
                {"id": b["id"], "seen": b["preview"]["token"]},
            ]
        },
    )
    assert resp.status_code == 201
    assert seen == [(b["id"], True)]  # a was refused before any save: b takes the backup
    assert pending(client)["run"]["saved"] == 1


def test_a_file_left_by_one_run_starts_the_next_afresh(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = upload_ready(client, 1)
    a = files["otsar_transactions.xls"]
    seen = spy_backups(monkeypatch)
    for _ in range(import_queue.MAX_ATTEMPTS + 1):  # refused, again and again: no worker died
        resp = client.post("/api/imports/approve", json={"files": [{"id": a["id"], "seen": "x"}]})
        assert resp.status_code == 201
        assert pending(client)["run"]["not_saved"][0]["code"] == "preview_changed"
    with database(client).sessions() as session:
        assert runs.COMMIT_ATTEMPTS not in (session.get_one(Import, a["id"]).summary_json or {})
    token = next(i for i in pending(client)["imports"] if i["id"] == a["id"])["preview"]["token"]
    resp = client.post("/api/imports/approve", json={"files": [{"id": a["id"], "seen": token}]})
    assert resp.status_code == 201
    assert seen == [(a["id"], True)]  # saved, with the backup of its own run
    assert pending(client)["run"]["saved"] == 1


def test_a_file_that_kills_its_worker_is_given_up_on(
    client: TestClient, held: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    files = upload_ready(client, 1)
    held()
    a, b = (
        files["otsar_transactions.xls"],
        next(f for n, f in files.items() if n != "otsar_transactions.xls"),
    )
    run_id = post(client, a, b).json()["id"]
    seen = spy_backups(monkeypatch)
    real = ImportService.commit

    def dying(self: ImportService, imp_id: int, **kw: Any) -> Any:
        if imp_id == a["id"]:
            seen.append((imp_id, kw["backup"]))
            raise Died
        return real(self, imp_id, **kw)

    monkeypatch.setattr(ImportService, "commit", dying)
    for _ in range(import_queue.MAX_ATTEMPTS):
        with pytest.raises(Died):
            work(client)
    work(client)  # the fourth: the file is left, the run goes on
    run = run_row(client, run_id)
    assert run.finished_at is not None and run.saved == 1
    assert [(n["id"], n["code"]) for n in run.not_saved] == [(a["id"], "commit_failed")]
    # One backup for the file that was tried again and again, none for the retries.
    assert [bk for i, bk in seen if i == a["id"]] == [True, False, False]
    with database(client).sessions() as session:
        assert session.get_one(Import, a["id"]).status is ImportStatus.STAGED
        assert session.query(ErrorLog).filter_by(kind=ErrorKind.IMPORT_COMMIT).count() == 1


def test_the_stale_discard_leaves_files_in_a_run(
    client: TestClient, held: Callable[[], None]
) -> None:
    files = upload_ready(client, 1)
    held()
    a, b = (
        files["otsar_transactions.xls"],
        next(f for n, f in files.items() if n != "otsar_transactions.xls"),
    )
    post(client, a)
    old = datetime.now(UTC) - timedelta(days=30)
    with database(client).sessions() as session:
        for imp in session.scalars(select(Import)):
            imp.imported_at = imp.ready_at = old
        service = ImportService(session, get_settings(), 1, admin=True)
        assert service.discard_stale(datetime.now(UTC)) == [b["id"]]
        session.commit()
    assert snapshot_status(client, a["id"]) is ImportStatus.STAGED
    assert snapshot_status(client, b["id"]) is ImportStatus.DISCARDED


@pytest.mark.postgres
def test_discarding_never_overwrites_a_saved_file(client: TestClient) -> None:
    files = upload_ready(client, 0)
    only = files["otsar_transactions.xls"]
    with database(client).sessions() as session:
        service = ImportService(session, get_settings(), 1, admin=True)
        assert session.get_one(Import, only["id"]).status is ImportStatus.STAGED  # cached
        with database(client).sessions() as other:
            other.get_one(Import, only["id"]).status = ImportStatus.COMMITTED
            other.commit()
        with pytest.raises(ImportError_):
            service.discard(only["id"])
        session.rollback()
    assert snapshot_status(client, only["id"]) is ImportStatus.COMMITTED


@pytest.mark.postgres
def test_a_discard_that_loses_to_the_worker_is_409(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    only = upload_ready(client, 0)["otsar_transactions.xls"]

    def lost(self: ImportService, imp_id: int) -> None:
        raise ImportError_("no longer staged")

    monkeypatch.setattr(ImportService, "discard", lost)
    error(client.delete(f"/api/imports/{only['id']}"), 409, "import_not_staged")
    assert snapshot_status(client, only["id"]) is ImportStatus.STAGED


@pytest.mark.postgres
def test_change_and_discard_take_the_portfolio_lock(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    only = upload_ready(client, 0)["otsar_transactions.xls"]
    locked: list[str] = []
    from tik.api.routes import imports as routes

    real = routes.lock_portfolio
    monkeypatch.setattr(routes, "lock_portfolio", lambda *a: (locked.append("x"), real(*a))[1])
    assert client.patch(f"/api/imports/{only['id']}", json={"mappings": []}).status_code == 200
    assert client.delete(f"/api/imports/{only['id']}").status_code == 204
    assert len(locked) == 2


def test_finishing_a_run_lets_go_of_a_leftover_files_attempts(
    client: TestClient, held: Callable[[], None]
) -> None:
    files = upload_ready(client, 1)
    held()
    a = files["otsar_transactions.xls"]
    run_id = post(client, a).json()["id"]
    with database(client).sessions() as session:
        imp = session.get_one(Import, a["id"])
        imp.summary_json = {**(imp.summary_json or {}), runs.COMMIT_ATTEMPTS: 2}
        runs.finish(session, session.get_one(ImportRun, run_id))
        session.commit()
    with database(client).sessions() as session:
        imp = session.get_one(Import, a["id"])
        assert imp.commit_run_id is None and imp.commit_order is None
        assert runs.COMMIT_ATTEMPTS not in (imp.summary_json or {})
