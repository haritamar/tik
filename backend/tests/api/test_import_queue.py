"""The upload queue (old#502): an upload only stores and queues; a worker stages each file, stores
its preview and leaves it staged or failed; one request lists it all; the previews are marked due
when an input changes and recomputed once."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.api import import_queue
from tik.api.import_queue import kick, kick_if_work, resume_local, run_queue
from tik.api.main import create_app
from tik.api.previews import store_preview_on
from tik.api.routes import marketdata
from tik.api.routes.marketdata import claim_job
from tik.config import get_settings
from tik.db.base import ValueTooLong
from tik.db.enums import ImportStatus, JobKind, JobStatus, Role
from tik.db.models import Account, ErrorLog, Import, Job, Membership, Portfolio, User
from tik.db.session import Database
from tik.file_codes import FileCode
from tik.importers.base import ParseError, UnreadReportError
from tik.ingest import queue
from tik.ingest.raw_store import sha256_hex
from tik.ingest.staging import STALE_AFTER, ImportError_, ImportService
from tik.reconcile.track_estimate import DERIVED_PARSERS

from ..synthetic import make_synthetic as ms
from .test_imports import commit
from .test_routes import database, error

SYNTHETIC = Path(__file__).parents[1] / "synthetic"
JUNK = b"a,b\n1,2\n"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> None:
    """No worker starts after an upload: the files stay queued until the test runs one."""
    monkeypatch.setattr("tik.api.routes.imports.kick", lambda *_args: None)


def send(client: TestClient, **files: bytes) -> dict[str, dict[str, Any]]:
    resp = client.post("/api/imports", files=[("files", (n, d)) for n, d in files.items()])
    assert resp.status_code == 201, resp.text
    return {f["file_name"]: f for f in resp.json()}


def sample(name: str) -> bytes:
    return (SYNTHETIC / name).read_bytes()


def work(client: TestClient, **kw: Any) -> int:
    """Run a worker to the end, as the job a kick starts: its job id."""
    db = database(client)
    with db.sessions() as session:
        job, created = claim_job(session, JobKind.IMPORT_QUEUE)
        assert created
        job_id = job.id
    run_queue(db, get_settings(), job_id, **kw)
    return job_id


def snapshot(client: TestClient, import_id: int) -> Import:
    with database(client).sessions() as session:
        imp = session.get_one(Import, import_id)
        session.expunge(imp)
        return imp


def pending(client: TestClient) -> dict[str, Any]:
    resp = client.get("/api/imports/pending")
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def raw_names() -> set[str]:
    root = get_settings().raw_store
    return {p.name for p in root.iterdir()} if root.exists() else set()


def stale(client: TestClient, import_id: int, days: int = 8, **fields: Any) -> None:
    with database(client).sessions() as session:
        imp = session.get_one(Import, import_id)
        imp.imported_at = imp.ready_at = datetime.now(UTC) - timedelta(days=days)
        for name, value in fields.items():
            setattr(imp, name, value)
        session.commit()


# ---- the upload only stores ------------------------------------------------------------------


def test_an_upload_only_stores_and_queues(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def parsed(*_a: object, **_k: object) -> None:
        raise AssertionError("a request read a report")

    monkeypatch.setattr(ImportService, "stage", parsed)
    monkeypatch.setattr(ImportService, "preview", parsed)
    stamp = int(datetime(2025, 7, 1, tzinfo=UTC).timestamp() * 1000)
    data = sample("otsar_transactions.xls")
    resp = client.post(
        "/api/imports",
        files=[("files", ("a.xls", data)), ("files", ("b.csv", JUNK))],
        data={"modified": [stamp, stamp]},
    )
    assert resp.status_code == 201, resp.text
    a, b = resp.json()
    for out in (a, b):
        assert out["error"] is None and out["kind"] == "report"
        imp = out["staged"]
        assert imp["status"] == "queued" and imp["preview"] is None
        assert imp["institution"] is None and imp["report_kind"] is None
        assert imp["preview_outdated"] is False and imp["error"] is None
    row = snapshot(client, a["staged"]["id"])
    assert row.status is ImportStatus.QUEUED and row.queued_at == row.imported_at
    assert row.file_sha256 == sha256_hex(data) and row.raw_path == f"{sha256_hex(data)}.xls"
    assert row.file_modified == datetime(2025, 7, 1, tzinfo=UTC)
    assert row.uploaded_by is not None and row.preview_json is None
    assert raw_names() == {row.raw_path, f"{sha256_hex(JUNK)}.csv"}
    listed = pending(client)
    assert listed["counts"] == {"queued": 2, "processing": 0, "ready": 0, "needs_answer": 0,
                                "updating": 0, "failed": 0, "saving": 0}  # fmt: skip
    assert [i["id"] for i in listed["imports"]] == [b["staged"]["id"], a["staged"]["id"]]
    assert client.get("/api/imports").json() == []  # the history is of what was read
    queued = client.get("/api/imports", params={"status": "queued"}).json()
    assert len(queued) == 2
    # Not a staged file: nothing to settle or approve yet.
    url = f"/api/imports/{a['staged']['id']}"
    error(client.patch(url, json={}), 409, "import_not_staged")
    error(client.post(f"{url}/commit", json={}), 409, "import_not_staged")


def test_an_upload_starts_a_worker_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[int] = []
    monkeypatch.setattr(
        "tik.api.import_queue._start_after_response",
        lambda _db, _s, job_id: launched.append(job_id),
    )
    send(client, **{"a.csv": JUNK})
    send(client, **{"b.csv": b"x,y\n"})  # the first worker hasn't started: it will find this too
    assert len(launched) == 1
    with database(client).sessions() as session:
        jobs = session.scalars(select(Job)).all()
    assert [(j.kind, j.status, j.result_json) for j in jobs] == [
        (JobKind.IMPORT_QUEUE, JobStatus.PENDING, None)
    ]
    # No portfolio on the row: nobody's job list shows it.
    assert client.get("/api/marketdata/jobs").json() == []
    error(client.get(f"/api/marketdata/jobs/{jobs[0].id}"), 404, "job_not_found")


def test_a_file_that_is_not_a_report_is_checked_where_it_was(client: TestClient) -> None:
    resp = client.post("/api/imports", files=[("files", ("big.csv", b"x" * 20))])
    assert resp.json()[0]["staged"]["status"] == "queued"  # the limit is applied below
    from tik.api.routes import imports

    imports.MAX_FILE_BYTES, old = 10, imports.MAX_FILE_BYTES
    try:
        out = send(client, **{"big2.csv": b"x" * 20})
    finally:
        imports.MAX_FILE_BYTES = old
    assert (
        out["big2.csv"]["error"]["code"] == "file_too_large" and out["big2.csv"]["staged"] is None
    )


# ---- the worker ------------------------------------------------------------------------------


@pytest.mark.postgres
def test_the_worker_stages_each_file_oldest_first_and_stores_its_preview(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = send(client, **{"o.xls": sample("otsar_transactions.xls"), "k.zip": ms.kraken_zip()})
    order: list[int] = []
    real = import_queue.process
    monkeypatch.setattr(
        "tik.api.import_queue.process", lambda db, s, i: (order.append(i), real(db, s, i))
    )
    job_id = work(client)
    ids = [out["o.xls"]["staged"]["id"], out["k.zip"]["staged"]["id"]]
    assert order == ids
    for import_id in ids:
        row = snapshot(client, import_id)
        assert row.status is ImportStatus.STAGED and row.parser_version is not None
        assert row.processing_since is None and row.ready_at is not None
        assert row.preview_json is not None and row.preview_due is None
        assert row.account_id is not None  # the steps tik takes alone
    with database(client).sessions() as session:
        job = session.get_one(Job, job_id)
        assert job.status is JobStatus.SUCCEEDED and job.finished_at and job.error is None
    assert job_id not in marketdata._running
    listed = pending(client)
    assert listed["counts"]["ready"] == 2 and listed["counts"]["queued"] == 0

    # Reading never computes: a preview that can't be computed doesn't matter to a read.
    def refuse(*_a: object, **_k: object) -> None:
        raise AssertionError("a read computed a preview")

    monkeypatch.setattr(ImportService, "preview", refuse)
    one = client.get(f"/api/imports/{ids[0]}").json()
    assert one["preview"]["ready"] and one["preview_outdated"] is False
    assert [i["preview"]["ready"] for i in pending(client)["imports"]] == [True, True]


def test_a_file_the_worker_reads_keeps_its_modified_time_and_uploader(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[datetime | None, bool]] = []
    real = ImportService.stage

    def spy(self: ImportService, file: Any, *a: Any, **k: Any) -> Import:
        seen.append((file.modified, self.admin))
        return real(self, file, *a, **k)

    monkeypatch.setattr(ImportService, "stage", spy)
    stamp = int(datetime(2025, 7, 1, tzinfo=UTC).timestamp() * 1000)
    resp = client.post(
        "/api/imports", files=[("files", ("h.xlsx", sample("spark_holdings.xlsx")))],
        data={"modified": [stamp]},
    )  # fmt: skip
    import_id = resp.json()[0]["staged"]["id"]
    work(client)
    assert seen == [(datetime(2025, 7, 1, tzinfo=UTC), True)]  # the local user is an admin
    assert snapshot(client, import_id).as_of in (
        datetime(2025, 7, 1).date(),
        datetime(2025, 6, 30).date(),
    )
    # Another uploader, an unknown one and none are no admin: never more than the uploader's.
    with database(client).sessions() as session:
        for uploaded_by in (None, 4242):
            session.add(
                Import(
                    portfolio_id=1,
                    file_name="h.xlsx",
                    file_sha256="0",
                    raw_path="x",
                    imported_at=datetime.now(UTC),
                    queued_at=datetime.now(UTC),
                    status=ImportStatus.QUEUED,
                    uploaded_by=uploaded_by,
                )
            )
        session.commit()
        user = User(email="x@example.com", name="x")
        session.add(user)
        session.flush()
        portfolio = session.get_one(Portfolio, 1)
        session.add(Membership(user_id=user.id, portfolio_id=1, role=Role.MANAGE))
        session.flush()
        settings = get_settings()
        assert not import_queue.acts_as_admin(session, settings, user.id, portfolio)
        assert not import_queue.acts_as_admin(session, settings, 4242, portfolio)
        assert not import_queue.acts_as_admin(session, settings, None, portfolio)
        local = session.scalars(select(User).where(User.is_local.is_(True))).one()
        assert import_queue.acts_as_admin(session, settings, local.id, portfolio)


def _member(client: TestClient, role: Role | None, email: str = "m@example.com") -> int:
    """A user of portfolio 1 with this role (None: not a member): their id."""
    with database(client).sessions() as session:
        user = User(email=email, name="m")
        session.add(user)
        session.flush()
        if role is not None:
            session.add(Membership(user_id=user.id, portfolio_id=1, role=role))
        session.commit()
        return user.id


def test_a_file_whose_uploader_no_longer_manages_the_portfolio_is_not_read(
    client: TestClient, held: None
) -> None:
    """old#513: a member removed (or made a viewer) after uploading: the worker doesn't stage their
    queued files, so nothing of them, such as an account, reaches the portfolio."""
    removed = _member(client, Role.MANAGE)
    viewer = _member(client, Role.MANAGE, "v@example.com")
    stays = _member(client, Role.MANAGE, "s@example.com")
    out = send(
        client,
        **{"a.xls": sample("otsar_transactions.xls"), "b.xlsx": sample("spark_holdings.xlsx")},
    )
    ids = {name: f["staged"]["id"] for name, f in out.items()}
    with database(client).sessions() as session:
        session.get_one(Import, ids["a.xls"]).uploaded_by = removed
        session.get_one(Import, ids["b.xlsx"]).uploaded_by = viewer
        session.execute(
            Membership.__table__.delete().where(Membership.user_id == removed)  # type: ignore[attr-defined]
        )
        for m in session.scalars(select(Membership).where(Membership.user_id == viewer)):
            m.role = Role.VIEW
        session.commit()
    names = raw_names()
    work(client)
    for import_id in ids.values():
        row = snapshot(client, import_id)
        assert row.status is ImportStatus.FAILED and row.processing_since is None
        assert row.error_json is not None and row.error_json["code"] == "uploader_left"
        assert row.ready_at is not None and row.preview_json is None
    with database(client).sessions() as session:
        assert session.scalars(select(Account)).all() == []  # no account made for them
        assert session.scalars(select(ErrorLog)).all() == []  # expected: nothing to log
    assert raw_names() < names  # their raw copies go, as a failed file's do
    # The same file from a member who still manages it is read.
    (again,) = send(client, **{"a.xls": sample("otsar_transactions.xls")}).values()
    with database(client).sessions() as session:
        session.get_one(Import, again["staged"]["id"]).uploaded_by = stays
        session.commit()
    work(client)
    assert snapshot(client, again["staged"]["id"]).status is ImportStatus.STAGED


def test_a_recomputed_preview_has_the_rights_of_whoever_computed_the_stored_one(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """old#513: the worker recomputes a preview with the rights of the user whose rights computed
    the stored one (the uploader, or who last patched it or had a commit refused), not always
    the uploader's, and only while they still manage the portfolio."""
    member = _member(client, Role.MANAGE)
    admin = _member(client, Role.MANAGE, "admin@example.com")
    monkeypatch.setattr(
        type(get_settings().auth), "is_admin", lambda _self, email: email == "admin@example.com"
    )
    (jan,) = staged_ids(client, **months("2025-01-31")).values()
    assert snapshot(client, jan).summary_json["preview_by"] is not None  # type: ignore[index]
    seen: list[bool] = []
    real = import_queue.build_preview

    def spy(service: ImportService, imp: Import, *a: Any) -> Any:
        seen.append(service.admin)
        return real(service, imp, *a)

    monkeypatch.setattr("tik.api.import_queue.build_preview", spy)

    def refresh(by: object, *, remove: bool = False) -> bool:
        with database(client).sessions() as session:
            imp = session.get_one(Import, jan)
            summary = dict(imp.summary_json or {})
            if by == "missing":
                summary.pop("preview_by", None)
            else:
                summary["preview_by"] = by
            imp.summary_json, imp.preview_due = summary, datetime.now(UTC) - timedelta(minutes=5)
            if remove:
                session.execute(
                    Membership.__table__.delete().where(Membership.user_id == admin)  # type: ignore[attr-defined]
                )
            session.commit()
        seen.clear()
        assert import_queue.refresh_due(database(client), get_settings())
        (rights,) = seen
        # The recompute keeps who the rights are of.
        assert snapshot(client, jan).summary_json.get("preview_by", "missing") == by  # type: ignore[union-attr]
        return rights

    assert refresh(admin) is True
    assert refresh(member) is False  # the uploader is the local admin, but the member patched it
    assert refresh(None) is False  # a fetched file: no one's rights
    assert refresh("missing") is True  # stored by an older release: the uploader's
    assert refresh(admin, remove=True) is False  # an admin no longer in the portfolio: none


def test_a_patch_and_a_refused_commit_record_whose_rights_the_preview_has(
    client: TestClient,
) -> None:
    (jan,) = staged_ids(client, **months("2025-01-31")).values()
    with database(client).sessions() as session:
        local = session.scalars(select(User).where(User.is_local.is_(True))).one().id
        session.get_one(Import, jan).summary_json = {}
        session.commit()
    error(commit(client, jan, batch="first", seen="1.2"), 409, "preview_changed")
    assert snapshot(client, jan).summary_json == {"preview_by": local}


def test_each_failure_is_told_as_the_upload_told_it(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = ImportService.stage
    raised: dict[str, Exception] = {
        "refused.csv": ImportError_("these rows belong to another account"),
        "long.csv": ValueTooLong("transactions.security_key"),
        "parse.csv": ParseError("row 3: no date"),
        "unread.csv": UnreadReportError(FileCode.POLICY_QUARTERLY_NOT_READ, "isn't read yet"),
        "bug.csv": RuntimeError("bug"),
    }

    def flaky(self: ImportService, file: Any, *a: Any, **k: Any) -> Import:
        if file.name in raised:
            raise raised[file.name]
        return real(self, file, *a, **k)

    monkeypatch.setattr(ImportService, "stage", flaky)
    files = {n: JUNK + n.encode() for n in raised}
    files |= {"ok.xls": sample("otsar_transactions.xls"), "junk.csv": JUNK}
    out = send(client, **files)
    work(client)
    codes = {}
    for name, result in out.items():
        imp = client.get(f"/api/imports/{result['staged']['id']}").json()
        codes[name] = (imp["status"], imp["error"] and imp["error"]["code"])
    assert codes == {
        "refused.csv": ("failed", "import_error"),
        "long.csv": ("failed", "value_too_long"),
        "parse.csv": ("failed", "parse_error"),
        "unread.csv": ("failed", "policy_quarterly_not_read"),
        "bug.csv": ("failed", "internal_error"),
        "ok.xls": ("staged", None),  # one bad file never stops the others
        "junk.csv": ("failed", "unrecognized_file"),
    }
    long = client.get(f"/api/imports/{out['long.csv']['staged']['id']}").json()["error"]
    assert long["details"] == {"field": "transactions.security_key"}
    assert "bug" not in str(long)  # a crash's message is never the user's
    row = snapshot(client, out["refused.csv"]["staged"]["id"])
    assert row.ready_at is not None and row.processing_since is None and row.error_json
    listed = pending(client)
    assert listed["counts"]["failed"] == 6 and listed["counts"]["ready"] == 1
    # The error log has what it had: the crash, the parse error and the unrecognised file.
    with database(client).sessions() as session:
        assert len(session.scalars(select(ErrorLog)).all()) == 3


def test_an_already_imported_file_keeps_the_raw_copy_of_the_import(client: TestClient) -> None:
    data = sample("otsar_transactions.xls")
    first = send(client, **{"o.xls": data})["o.xls"]["staged"]["id"]
    assert commit(client, first).status_code == 200
    copy = f"{sha256_hex(data)}.xls"
    again = send(client, **{"o.xls": data})["o.xls"]["staged"]["id"]
    row = client.get(f"/api/imports/{again}").json()
    assert row["status"] == "failed" and row["error"]["code"] == "already_imported"
    assert copy in raw_names()  # the committed import's file, same key
    # With the copy missing, the upload puts it back and says so.
    (get_settings().raw_store / copy).unlink()
    third = send(client, **{"o.xls": data})["o.xls"]["staged"]["id"]
    assert (
        client.get(f"/api/imports/{third}").json()["error"]["code"] == "already_imported_restored"
    )
    assert copy in raw_names()


def test_the_raw_copy_of_a_failed_file_goes_unless_another_import_needs_it(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_a: object, **_k: object) -> None:
        raise ImportError_("no")

    monkeypatch.setattr(ImportService, "stage", refuse)
    a = send(client, **{"x.csv": JUNK})["x.csv"]["staged"]["id"]
    b = send(client, **{"x.csv": JUNK})["x.csv"]["staged"]["id"]  # the same bytes again
    key = f"{sha256_hex(JUNK)}.csv"
    assert snapshot(client, a).raw_path == snapshot(client, b).raw_path == key
    import_queue.process(database(client), get_settings(), _claim(client))
    assert snapshot(client, a).status is ImportStatus.FAILED
    assert key in raw_names()  # the second upload is still queued and needs it
    import_queue.process(database(client), get_settings(), _claim(client))
    assert snapshot(client, b).status is ImportStatus.FAILED
    assert key not in raw_names()


def _claim(client: TestClient) -> int:
    with database(client).sessions() as session:
        found = queue.claim_next(session)
    assert found is not None
    return found


def test_a_failed_file_the_error_log_keeps_stays_in_the_local_store(client: TestClient) -> None:
    out = send(client, **{"junk.csv": JUNK})["junk.csv"]["staged"]["id"]
    assert client.get(f"/api/imports/{out}").json()["error"]["code"] == "unrecognized_file"
    assert f"{sha256_hex(JUNK)}.csv" in raw_names()  # kept for whoever runs tik, as before
    with database(client).sessions() as session:
        assert session.scalars(select(ErrorLog)).one().file_sha256 == sha256_hex(JUNK)
    assert client.delete(f"/api/imports/{out}").status_code == 204
    assert f"{sha256_hex(JUNK)}.csv" in raw_names()  # the open error still points at it


def test_a_missing_raw_file_fails_that_file_only(client: TestClient, held: None) -> None:
    out = send(client, **{"o.xls": sample("otsar_transactions.xls"), "k.zip": ms.kraken_zip()})
    (get_settings().raw_store / f"{sha256_hex(sample('otsar_transactions.xls'))}.xls").unlink()
    work(client)
    states = {n: client.get(f"/api/imports/{r['staged']['id']}").json()["status"]
              for n, r in out.items()}  # fmt: skip
    assert states == {"o.xls": "failed", "k.zip": "staged"}


@pytest.mark.postgres
def test_a_worker_that_died_leaves_files_that_go_back_to_the_queue(
    client: TestClient, held: None
) -> None:
    out = send(client, **{"a.xls": sample("otsar_transactions.xls"), "k.zip": ms.kraken_zip()})
    dead, fresh = (out[n]["staged"]["id"] for n in ("a.xls", "k.zip"))
    now = datetime.now(UTC)
    with database(client).sessions() as session:
        for import_id, since in ((dead, now - timedelta(minutes=20)), (fresh, now)):
            imp = session.get_one(Import, import_id)
            imp.status, imp.processing_since = ImportStatus.PROCESSING, since
        session.commit()
        assert queue.requeue_stale(session) == 1  # only the one held past the timeout
    assert snapshot(client, dead).status is ImportStatus.QUEUED
    assert snapshot(client, dead).processing_since is None
    assert snapshot(client, fresh).status is ImportStatus.PROCESSING
    assert pending(client)["counts"] | {"x": 0} == {"queued": 1, "processing": 1, "ready": 0,
        "needs_answer": 0, "updating": 0, "failed": 0, "saving": 0, "x": 0}  # fmt: skip
    work(client)  # the worker puts back the stale ones itself and reads the file
    assert snapshot(client, dead).status is ImportStatus.STAGED
    assert snapshot(client, fresh).status is ImportStatus.PROCESSING  # held by a live worker


@pytest.mark.postgres
def test_claiming_is_atomic_and_oldest_first(client: TestClient, held: None) -> None:
    out = send(client, **{"a.csv": JUNK, "b.csv": b"1", "c.csv": b"2"})
    ids = [r["staged"]["id"] for r in out.values()]
    with database(client).sessions() as session:
        first = queue.claim_next(session)
        second = queue.claim_next(session)
    assert [first, second] == ids[:2]
    assert snapshot(client, ids[0]).status is ImportStatus.PROCESSING
    assert snapshot(client, ids[0]).processing_since is not None
    with database(client).sessions() as session:
        assert queue.claim_next(session) == ids[2]
        assert queue.claim_next(session) is None


@pytest.mark.postgres
def test_a_claim_lost_to_another_worker_takes_the_next_file(client: TestClient, held: None) -> None:
    out = send(client, **{"a.csv": JUNK, "b.csv": b"1"})
    first, second = (r["staged"]["id"] for r in out.values())
    db = database(client)
    with db.sessions() as mine, db.sessions() as theirs:
        real = mine.scalar
        taken: list[int] = []

        def scalar(*args: Any, **kw: Any) -> Any:
            found = real(*args, **kw)
            if not taken:  # another worker takes it between the look and the update
                taken.append(found)
                assert queue.claim_next(theirs) == found
            return found

        mine.scalar = scalar  # type: ignore[method-assign]
        assert queue.claim_next(mine) == second
    assert taken == [first]


# ---- the worker's end ------------------------------------------------------------------------


@pytest.mark.postgres
def test_a_file_queued_as_the_worker_finishes_is_not_left_without_one(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker looked, found nothing, and an upload commits its file before the worker decides
    to finish: it must see the file inside the locks, and go on."""
    real = import_queue._step
    calls: list[bool] = []

    def late(db: Database, settings: Any, skipped: set[int], *turn: Any) -> bool:
        worked = real(db, settings, skipped, *turn)
        if not calls:
            calls.append(True)
            send(client, **{"late.xls": sample("otsar_transactions.xls")})  # lands after the look
        return worked

    monkeypatch.setattr("tik.api.import_queue._step", late)
    job_id = work(client)
    with database(client).sessions() as session:
        (imp,) = session.scalars(select(Import)).all()
        assert imp.status is ImportStatus.STAGED
        assert session.get_one(Job, job_id).status is JobStatus.SUCCEEDED
    # The upload that comes after the finish gets a worker of its own.
    send(client, **{"after.csv": JUNK})
    with database(client).sessions() as session:
        jobs = session.scalars(select(Job).order_by(Job.id)).all()
    assert [j.status for j in jobs] == [JobStatus.SUCCEEDED, JobStatus.SUCCEEDED]


def test_a_worker_stops_taking_files_after_its_time_budget(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TIK_TASK_JOB", "tik-task")  # hosted: another worker is started by the sweep
    out = send(client, **{"a.csv": JUNK})
    job_id = work(client, budget=timedelta(seconds=-1))
    assert snapshot(client, out["a.csv"]["staged"]["id"]).status is ImportStatus.QUEUED
    with database(client).sessions() as session:
        assert session.get_one(Job, job_id).status is JobStatus.SUCCEEDED
    work(client)  # the next one (an upload, or the sweep) takes it
    assert snapshot(client, out["a.csv"]["staged"]["id"]).status is ImportStatus.FAILED


def test_a_local_worker_has_no_time_budget(client: TestClient, held: None) -> None:
    """Nothing starts another one locally after it stops, so it only stops when nothing is left."""
    out = send(client, **{"a.csv": JUNK})
    work(client, budget=timedelta(seconds=-1))
    assert snapshot(client, out["a.csv"]["staged"]["id"]).status is ImportStatus.FAILED


def test_on_a_server_the_apps_own_worker_keeps_the_budget_and_leaves_anothers_file(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the tasks in the app's process, the scheduled sweep is another process: past the time
    limit it would take the worker for dead, and at the app's start it may be reading a file."""
    out = send(client, **{"a.csv": JUNK, "b.csv": b"x,y\n"})
    a, b = (out[n]["staged"]["id"] for n in ("a.csv", "b.csv"))
    db = database(client)
    with db.sessions() as session:
        assert queue.claim_next(session) == a  # the sweep's worker holds it
    monkeypatch.setenv("TIK_MODE", "server")
    monkeypatch.setenv("TIK_TASK_RUNNER", "in_process")
    work(client, budget=timedelta(seconds=-1))
    assert snapshot(client, b).status is ImportStatus.QUEUED
    thread = resume_local(db, get_settings())
    assert thread is not None
    thread.join(timeout=60)
    assert snapshot(client, b).status is ImportStatus.FAILED
    assert snapshot(client, a).status is ImportStatus.PROCESSING


def test_a_worker_that_keeps_breaking_ends_failed(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(client, **{"a.csv": JUNK})

    def broken(*_a: object, **_k: object) -> bool:
        raise RuntimeError("secret value 123")

    monkeypatch.setattr("tik.api.import_queue._step", broken)
    job_id = work(client)
    with database(client).sessions() as session:
        job = session.get_one(Job, job_id)
        assert job.status is JobStatus.FAILED and job.error == "queue_failed"
        assert "secret" not in str(job.result_json)
    assert job_id not in marketdata._running


def test_a_job_given_up_on_is_left_alone(client: TestClient, held: None) -> None:
    db = database(client)
    with db.sessions() as session:
        job, _ = claim_job(session, JobKind.IMPORT_QUEUE)
        job_id = job.id
        job.status, job.error = JobStatus.FAILED, "interrupted"
        session.commit()
    run_queue(db, get_settings(), job_id)
    with db.sessions() as session:
        assert session.get_one(Job, job_id).error == "interrupted"


def test_a_rebuild_keeps_the_files_waiting(client: TestClient, held: None) -> None:
    out = send(client, **{"a.csv": JUNK})
    db = database(client)
    with db.sessions() as session:
        rebuild, created = claim_job(session, JobKind.REBUILD)
        assert created
    kick(BackgroundTasks(), db, get_settings())  # refused a worker, not an error
    with db.sessions() as session:
        assert session.scalars(select(Job.kind)).all() == [JobKind.REBUILD]
        session.get_one(Job, rebuild.id).status = JobStatus.SUCCEEDED
        session.commit()
    marketdata._running.discard(rebuild.id)
    tasks = BackgroundTasks()
    kick(tasks, db, get_settings())  # now it may start (and finds its file)
    assert len(tasks.tasks) == 1
    asyncio.run(tasks())
    assert snapshot(client, out["a.csv"]["staged"]["id"]).status is ImportStatus.FAILED


def test_kick_never_fails_the_upload(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("secret")

    monkeypatch.setattr("tik.api.import_queue.claim_job", boom)
    out = send(client, **{"a.csv": JUNK})
    assert out["a.csv"]["staged"]["status"] == "queued"
    kick_if_work(BackgroundTasks(), database(client), get_settings())  # a look that fails too
    monkeypatch.setattr("tik.ingest.queue.has_work", boom)
    kick_if_work(BackgroundTasks(), database(client), get_settings())


def test_kick_if_work_starts_nothing_when_there_is_none(client: TestClient) -> None:
    tasks = BackgroundTasks()
    kick_if_work(tasks, database(client), get_settings())
    assert tasks.tasks == []
    with database(client).sessions() as session:
        assert session.scalars(select(Job)).all() == []


# ---- the list --------------------------------------------------------------------------------


def test_the_list_counts_what_each_file_waits_for(client: TestClient, held: None) -> None:
    out = send(client, **{"ready.xls": sample("otsar_transactions.xls"),
                          "asks.xlsx": sample("spark_transactions.xlsx"),
                          "junk.csv": JUNK, "fresh.csv": b"1"})  # fmt: skip
    ids = {n: r["staged"]["id"] for n, r in out.items()}
    with database(client).sessions() as session:
        for _ in range(3):
            assert queue.claim_next(session) is not None
    for name in ("ready.xls", "asks.xlsx", "junk.csv"):
        import_queue.process(database(client), get_settings(), ids[name])
    with database(client).sessions() as session:  # the last is being read
        queued = session.get_one(Import, ids["fresh.csv"])
        queued.status, queued.processing_since = ImportStatus.PROCESSING, datetime.now(UTC)
        session.commit()
    listed = pending(client)
    assert listed["counts"] == {"queued": 0, "processing": 1, "ready": 1, "needs_answer": 1,
                                "updating": 0, "failed": 1, "saving": 0}  # fmt: skip
    assert [i["id"] for i in listed["imports"]] == sorted(ids.values(), reverse=True)
    by_name = {i["file_name"]: i for i in listed["imports"]}
    assert by_name["ready.xls"]["preview"]["ready"] and by_name["asks.xlsx"]["preview"]["blockers"]
    assert (
        by_name["junk.csv"]["error"]["code"] == "unrecognized_file"
        and not by_name["junk.csv"]["preview"]
    )
    # A preview marked due, and one never stored, are updating.
    with database(client).sessions() as session:
        session.get_one(Import, ids["ready.xls"]).preview_due = datetime.now(UTC)
        session.get_one(Import, ids["asks.xlsx"]).preview_json = None
        session.commit()
    listed = pending(client)
    assert listed["counts"]["updating"] == 2 and listed["counts"]["ready"] == 0
    assert {i["file_name"]: i["preview_outdated"] for i in listed["imports"]}["ready.xls"] is True
    # One an older release stored, that this one can't read, is recomputed like a missing one.
    with database(client).sessions() as session:
        session.get_one(Import, ids["ready.xls"]).preview_json = {"old": True}
        session.commit()
    assert client.get(f"/api/imports/{ids['ready.xls']}").json()["preview"] is None


def test_the_list_leaves_out_the_diffs_rows_the_file_itself_has(
    client: TestClient, held: None
) -> None:
    # Hundreds of staged files are listed on every poll: each card shows the counts, and the
    # rows (up to SHOWN_ROWS per list) are read from the file's own GET (old#514).
    out = send(client, **{"ready.xls": sample("otsar_transactions.xls")})
    (imp_id,) = (r["staged"]["id"] for r in out.values())
    work(client)
    full = client.get(f"/api/imports/{imp_id}").json()["preview"]
    assert full["diff"]["added"] > 0 and full["diff"]["added_rows"]
    (listed,) = pending(client)["imports"]
    rows = {"added_rows": [], "removed_rows": [], "changed_rows": []}
    assert listed["preview"] == {**full, "diff": {**full["diff"], **rows}}  # the token too
    assert not listed["preview_outdated"]
    assert pending(client)["counts"]["ready"] == 1
    # The rows aren't read for the list, so a row it couldn't read doesn't hide the preview there.
    with database(client).sessions() as session:
        imp = session.get_one(Import, imp_id)
        stored = dict(imp.preview_json or {})
        imp.preview_json = {**stored, "diff": {**stored["diff"], "added_rows": [{"x": 1}]}}
        session.commit()
    assert pending(client)["imports"][0]["preview"]["token"] == full["token"]
    assert client.get(f"/api/imports/{imp_id}").json()["preview"] is None


def test_the_list_keeps_to_the_portfolio_and_to_uploaded_files(
    client: TestClient, held: None
) -> None:
    send(client, **{"mine.csv": JUNK})
    other = client.post("/api/portfolios", json={"name": "Noa"}).json()["id"]
    noa, mine = {"X-Tik-Portfolio": str(other)}, {"X-Tik-Portfolio": "1"}
    files = [("files", ("n.csv", b"1"))]
    assert client.post("/api/imports", files=files, headers=noa).status_code == 201
    theirs = client.get("/api/imports/pending", headers=noa).json()["imports"]
    assert [i["file_name"] for i in theirs] == ["n.csv"]
    with database(client).sessions() as session:  # a derived import and an old one with no parser
        session.add(
            Import(
                portfolio_id=1,
                file_name="d",
                file_sha256="0",
                raw_path="",
                imported_at=datetime.now(UTC),
                parser_version=DERIVED_PARSERS[0],
                status=ImportStatus.COMMITTED,
            )
        )
        session.commit()
    assert client.get("/api/imports", headers=mine).json() == []
    ours = client.get("/api/imports/pending", headers=mine).json()["imports"]
    assert [i["file_name"] for i in ours] == ["mine.csv"]
    # The history takes the queued row (no parser yet) once asked for by status.
    queued = client.get("/api/imports", params={"status": "queued"}, headers=mine).json()
    assert len(queued) == 1


# ---- discarding ------------------------------------------------------------------------------


def test_a_queued_file_is_discarded_and_its_raw_copy_goes(client: TestClient, held: None) -> None:
    out = send(client, **{"a.csv": JUNK})["a.csv"]["staged"]["id"]
    assert f"{sha256_hex(JUNK)}.csv" in raw_names()
    assert client.delete(f"/api/imports/{out}").status_code == 204
    assert snapshot(client, out).status is ImportStatus.DISCARDED
    assert raw_names() == set()
    error(client.delete(f"/api/imports/{out}"), 409, "import_not_staged")
    assert pending(client)["imports"] == []


def test_a_queued_file_twice_keeps_the_raw_copy_the_other_needs(
    client: TestClient, held: None
) -> None:
    a = send(client, **{"a.csv": JUNK})["a.csv"]["staged"]["id"]
    b = send(client, **{"a.csv": JUNK})["a.csv"]["staged"]["id"]
    assert client.delete(f"/api/imports/{a}").status_code == 204
    assert raw_names() == {f"{sha256_hex(JUNK)}.csv"}
    assert client.delete(f"/api/imports/{b}").status_code == 204
    assert raw_names() == set()


def test_a_file_being_read_cannot_be_discarded(client: TestClient, held: None) -> None:
    out = send(client, **{"a.csv": JUNK})["a.csv"]["staged"]["id"]
    _claim(client)
    error(client.delete(f"/api/imports/{out}"), 409, "import_busy")
    assert snapshot(client, out).status is ImportStatus.PROCESSING
    assert raw_names() != set()


@pytest.mark.postgres
def test_a_discard_that_loses_to_the_worker_says_busy(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = send(client, **{"a.csv": JUNK})["a.csv"]["staged"]["id"]
    real = ImportService.discard_unread

    def taken_first(self: ImportService, imp_id: int) -> bool:
        _claim(client)  # the worker's claim commits between the look and the discard
        return real(self, imp_id)

    monkeypatch.setattr(ImportService, "discard_unread", taken_first)
    error(client.delete(f"/api/imports/{out}"), 409, "import_busy")


def test_a_failed_file_is_discarded_and_other_files_are_not_found_or_final(
    client: TestClient,
) -> None:
    out = send(client, **{"junk.csv": JUNK})["junk.csv"]["staged"]["id"]
    assert client.get(f"/api/imports/{out}").json()["status"] == "failed"
    assert client.delete(f"/api/imports/{out}").status_code == 204
    assert snapshot(client, out).status is ImportStatus.DISCARDED
    error(client.delete("/api/imports/999"), 404, "import_not_found")
    other = send(client, **{"j2.csv": b"zz"})["j2.csv"]["staged"]["id"]
    noa = client.post("/api/portfolios", json={"name": "Noa"}).json()["id"]
    error(client.delete(f"/api/imports/{other}", headers={"X-Tik-Portfolio": str(noa)}), 404,
          "import_not_found")  # fmt: skip


# ---- the 7 days ------------------------------------------------------------------------------


def test_a_file_waiting_for_the_worker_is_never_stale(client: TestClient, held: None) -> None:
    out = send(client, **{"a.csv": JUNK, "b.csv": b"1"})
    queued, processing = (r["staged"]["id"] for r in out.values())
    stale(client, queued)
    stale(client, processing, status=ImportStatus.PROCESSING, processing_since=datetime.now(UTC))
    with database(client).sessions() as session:
        service = ImportService(session, get_settings(), 1)
        assert service.discard_stale(datetime.now(UTC)) == []
    send(client, **{"c.csv": b"2"})  # an upload runs the stale check too
    assert snapshot(client, queued).status is ImportStatus.QUEUED
    assert snapshot(client, processing).status is ImportStatus.PROCESSING


def test_the_seven_days_count_from_when_the_file_was_ready(client: TestClient) -> None:
    kraken = send(client, **{"k.zip": ms.kraken_zip()})["k.zip"]["staged"]["id"]
    with database(client).sessions() as session:  # uploaded long ago, ready a moment ago
        imp = session.get_one(Import, kraken)
        imp.imported_at = datetime.now(UTC) - timedelta(days=30)
        session.commit()
    send(client, **{"x.csv": JUNK})
    assert snapshot(client, kraken).status is ImportStatus.STAGED
    stale(client, kraken, days=STALE_AFTER.days + 1)
    send(client, **{"y.csv": b"1"})
    assert snapshot(client, kraken).status is ImportStatus.DISCARDED
    with database(client).sessions() as session:
        assert session.scalar(select(Import.id).where(Import.id == kraken)) is not None


def test_a_file_with_no_ready_time_counts_from_its_upload(client: TestClient) -> None:
    kraken = send(client, **{"k.zip": ms.kraken_zip()})["k.zip"]["staged"]["id"]
    with database(client).sessions() as session:  # staged before the queue existed
        imp = session.get_one(Import, kraken)
        imp.ready_at, imp.imported_at = None, datetime.now(UTC) - timedelta(days=8)
        session.commit()
    send(client, **{"x.csv": JUNK})
    assert snapshot(client, kraken).status is ImportStatus.DISCARDED


def test_a_failed_file_goes_after_seven_days_with_its_raw_copy(client: TestClient) -> None:
    def refuse(*_a: object, **_k: object) -> None:
        raise ImportError_("no")

    with pytest.MonkeyPatch.context() as m:
        m.setattr(ImportService, "stage", refuse)
        out = send(client, **{"x.csv": JUNK})["x.csv"]["staged"]["id"]
    assert snapshot(client, out).status is ImportStatus.FAILED
    # Its copy was kept by another upload of the same bytes, queued meanwhile and since discarded.
    (get_settings().raw_store).mkdir(parents=True, exist_ok=True)
    (get_settings().raw_store / f"{sha256_hex(JUNK)}.csv").write_bytes(JUNK)
    send(client, **{"z.csv": b"1"})
    assert snapshot(client, out).status is ImportStatus.FAILED  # not old enough
    stale(client, out, days=6)
    send(client, **{"z2.csv": b"2"})
    assert snapshot(client, out).status is ImportStatus.FAILED
    stale(client, out, days=8)
    send(client, **{"z3.csv": b"3"})
    assert snapshot(client, out).status is ImportStatus.DISCARDED
    assert f"{sha256_hex(JUNK)}.csv" not in raw_names()


# ---- previews: marked due and recomputed -----------------------------------------------------


def staged_ids(client: TestClient, **files: bytes) -> dict[str, int]:
    out = send(client, **files)
    return {n: r["staged"]["id"] for n, r in out.items()}


def due(client: TestClient) -> dict[int, bool]:
    with database(client).sessions() as session:
        return {i.id: i.preview_due is not None for i in session.scalars(select(Import))}


def spark_and_otsar() -> dict[str, bytes]:
    return {
        "s.xlsx": sample("spark_transactions.xlsx"),
        "s2.xlsx": sample("spark_holdings.xlsx"),
        "o.xls": sample("otsar_transactions.xls"),
    }


def months(*days: str) -> dict[str, bytes]:
    from datetime import date

    return {f"{d}.xls": ms.otsar_statement_xls(day=date.fromisoformat(d)) for d in days}


@pytest.mark.postgres
def test_a_commit_marks_the_same_accounts_and_accountless_previews_due(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.api.routes.imports.kick_if_work", lambda *_a: None)
    files = months("2025-01-31", "2025-02-28")
    files |= {"k.zip": ms.kraken_zip(), "s.xlsx": sample("spark_transactions.xlsx")}
    ids = staged_ids(client, **files)
    jan, feb, kraken, spark = (
        ids["2025-01-31.xls"],
        ids["2025-02-28.xls"],
        ids["k.zip"],
        ids["s.xlsx"],
    )
    work(client)
    with database(client).sessions() as session:
        a = {i: session.get_one(Import, i).account_id for i in ids.values()}
    assert a[jan] == a[feb] and a[spark] is None and a[kraken] not in (None, a[jan])
    assert not any(due(client).values())
    assert (
        commit(
            client,
            jan,
            batch="first",
            seen=client.get(f"/api/imports/{jan}").json()["preview"]["token"],
        ).status_code
        == 200
    )
    # The same account's other file and the one with no account; not another account's.
    assert due(client) == {jan: False, feb: True, kraken: False, spark: True}
    # Another portfolio's staged file isn't touched by this portfolio's commit.
    with database(client).sessions() as session:
        assert queue.mark_previews_due(session, 999, accountless=True) == 0
        assert queue.mark_previews_due(session, 1) == 0  # nothing named: nothing marked


def test_a_new_account_marks_the_accountless_previews_due(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.api.routes.imports.kick_if_work", lambda *_a: None)
    monkeypatch.setattr("tik.api.routes.portfolios.kick_if_work", lambda *_a: None)
    ids = staged_ids(client, **spark_and_otsar())
    work(client)
    spark, spark2, otsar = ids["s.xlsx"], ids["s2.xlsx"], ids["o.xls"]
    assert not any(due(client).values())
    # The file settled through its own PATCH: its own preview is recomputed, not just marked.
    body = {"new_account": {"account_kind": "gemel"}}
    assert client.patch(f"/api/imports/{spark}", json=body).status_code == 200
    assert due(client) == {spark: False, spark2: True, otsar: False}
    # An account made by hand does the same, and so does renaming one.
    work(client)
    assert not any(due(client).values())
    created = client.post("/api/accounts", json={"institution": "kraken", "display_name": "K"})
    assert due(client)[spark2] and not due(client)[otsar]
    work(client)
    client.patch(f"/api/accounts/{created.json()['id']}", json={"display_name": "K2"})
    assert due(client)[spark2]
    work(client)
    client.patch(f"/api/accounts/{created.json()['id']}", json={"report_cadence": "monthly"})
    assert not due(client)[spark2]  # not in any preview


def test_mappings_mark_the_institutions_other_files_due(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.api.routes.imports.kick_if_work", lambda *_a: None)
    ids = staged_ids(client, **spark_and_otsar())
    work(client)
    spark = ids["s.xlsx"]
    unknown = client.get(f"/api/imports/{spark}").json()["preview"]["unknown_actions"][0]
    resp = client.patch(
        f"/api/imports/{spark}", json={"mappings": [unknown | {"type": "FEE_OTHER"}]}
    )
    assert resp.status_code == 200
    assert due(client) == {spark: False, ids["s2.xlsx"]: True, ids["o.xls"]: False}


def test_discarding_a_file_whose_account_was_made_for_it_marks_the_accountless_due(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.api.routes.imports.kick_if_work", lambda *_a: None)
    ids = staged_ids(
        client, **{"k.zip": ms.kraken_zip(), "s.xlsx": sample("spark_transactions.xlsx")}
    )
    work(client)
    assert not any(due(client).values())
    assert client.delete(f"/api/imports/{ids['k.zip']}").status_code == 204  # drops its new account
    assert due(client)[ids["s.xlsx"]]


def test_a_rebuild_and_a_deploy_mark_every_staged_preview_due(client: TestClient) -> None:
    ids = staged_ids(
        client, **{"k.zip": ms.kraken_zip(), "o.xls": sample("otsar_transactions.xls")}
    )
    assert not any(due(client).values())
    from tik.cli import main
    from tik.ingest.rebuild import rebuild

    with database(client).sessions() as session:
        rebuild(session, get_settings())
        session.commit()
    assert all(due(client).values())
    work(client)
    assert not any(due(client).values())
    with database(client).sessions() as session:
        assert queue.mark_all_previews_due(session) == len(ids)
        session.commit()
    work(client)
    assert main(["migrate"]) == 0  # every run: what a preview was computed from may differ
    assert all(due(client).values())


def test_a_stored_preview_this_release_cannot_read_is_recomputed(client: TestClient) -> None:
    (jan,) = staged_ids(client, **months("2025-01-31")).values()
    with database(client).sessions() as session:
        session.get_one(Import, jan).preview_json = {"from": "an older release"}
        session.commit()
    assert client.get(f"/api/imports/{jan}").json()["preview_outdated"]
    from tik.cli import main

    assert main(["migrate"]) == 0  # each deploy
    work(client)
    again = client.get(f"/api/imports/{jan}").json()
    assert not again["preview_outdated"] and again["preview"] is not None


def test_a_preview_is_stored_with_the_patch_and_recomputed_by_the_worker(
    client: TestClient,
) -> None:
    spark = staged_ids(client, **{"s.xlsx": sample("spark_transactions.xlsx")})["s.xlsx"]
    url = f"/api/imports/{spark}"
    body = {
        "new_account": {"account_kind": "gemel"},
        "period": {"start": "2025-01-01", "end": "2025-06-30"},
    }
    patched = client.patch(url, json=body).json()
    stored = snapshot(client, spark)
    assert stored.preview_json is not None and stored.preview_due is None
    assert stored.preview_json["token"] == patched["preview"]["token"]
    assert patched["preview_outdated"] is False
    assert client.get(url).json()["preview"] == patched["preview"]
    # The worker's refresh is the same preview.
    with database(client).sessions() as session:
        session.get_one(Import, spark).preview_due = datetime.now(UTC)
        session.commit()
    assert client.get(url).json()["preview_outdated"] is True
    work(client)
    again = client.get(url).json()
    assert again["preview_outdated"] is False and again["preview"] == patched["preview"]


def test_a_commit_still_previews_live_whatever_is_stored(client: TestClient) -> None:
    ids = staged_ids(client, **months("2025-01-31"))
    (jan,) = ids.values()
    token = client.get(f"/api/imports/{jan}").json()["preview"]["token"]
    with database(client).sessions() as session:  # a stored preview that says something else
        imp = session.get_one(Import, jan)
        imp.preview_json = imp.preview_json | {"token": "1.2"}  # type: ignore[operator]
        session.commit()
    error(commit(client, jan, batch="first", seen="1.2"), 409, "preview_changed")
    assert commit(client, jan, batch="first", seen=token).status_code == 200


@pytest.mark.postgres
def test_a_refresh_stores_only_if_nothing_marked_the_preview_due_meanwhile(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    (jan,) = staged_ids(client, **months("2025-01-31")).values()
    first = datetime.now(UTC) - timedelta(minutes=1)
    with database(client).sessions() as session:
        session.get_one(Import, jan).preview_due = first
        session.commit()
    real = import_queue.build_preview

    def marked_meanwhile(service: ImportService, imp: Import) -> Any:
        out = real(service, imp)
        with database(client).sessions() as other:  # a commit marks it due again
            other.get_one(Import, jan).preview_due = datetime.now(UTC)
            other.commit()
        return out

    monkeypatch.setattr("tik.api.import_queue.build_preview", marked_meanwhile)
    assert import_queue.refresh_due(database(client), get_settings())
    assert due(client)[jan]  # still due: the change made meanwhile wasn't lost
    monkeypatch.setattr("tik.api.import_queue.build_preview", real)
    assert import_queue.refresh_due(database(client), get_settings())
    assert not due(client)[jan]
    assert not import_queue.refresh_due(database(client), get_settings())  # nothing left
    with database(client).sessions() as session:
        assert queue.store_preview(session, jan, {}, first) is False  # a stale writer
        # Nothing due but a preview stored: a writer that began on a row with none is stale too.
        assert queue.store_preview(session, jan, {"k": 1}, None) is False
        session.get_one(Import, jan).preview_json = None
        session.commit()
        assert queue.store_preview(session, jan, {"k": 1}, None) is True


def test_a_refresh_keeps_a_preview_a_patch_stored_on_a_row_that_had_none(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    (jan,) = staged_ids(client, **months("2025-01-31")).values()
    with database(client).sessions() as session:  # staged before the queue: no stored preview
        imp = session.get_one(Import, jan)
        imp.preview_json, imp.preview_due = None, None
        session.commit()
    real = import_queue.build_preview
    patched: dict[str, Any] = {}

    def patch_meanwhile(service: ImportService, imp: Import) -> Any:
        out = real(service, imp)
        with database(client).sessions() as other:  # a PATCH stores its own preview
            row = other.get_one(Import, jan)
            preview = real(ImportService(other, get_settings(), row.portfolio_id), row)
            store_preview_on(row, preview, by=None)
            row.preview_json = {**(row.preview_json or {}), "by_patch": True}
            patched.update(row.preview_json)
            other.commit()
        return out

    monkeypatch.setattr("tik.api.import_queue.build_preview", patch_meanwhile)
    assert import_queue.refresh_due(database(client), get_settings())
    with database(client).sessions() as session:
        row = session.get_one(Import, jan)
        assert row.preview_json == patched  # the PATCH's preview stands
        assert row.preview_json is not None and row.preview_json["by_patch"]
        assert row.preview_due is None
    assert not import_queue.refresh_due(database(client), get_settings())  # nothing left


def test_a_failed_recompute_keeps_a_preview_a_patch_stored_on_a_row_that_had_none(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    (jan,) = staged_ids(client, **months("2025-01-31")).values()
    with database(client).sessions() as session:
        imp = session.get_one(Import, jan)
        imp.preview_json, imp.preview_due = None, None
        session.commit()
    real = import_queue.build_preview
    patched: dict[str, Any] = {}

    def fails_while_a_patch_stores(service: ImportService, imp: Import) -> Any:
        if not patched:
            with database(client).sessions() as other:
                row = other.get_one(Import, jan)
                store_preview_on(
                    row, real(ImportService(other, get_settings(), row.portfolio_id), row), by=None
                )
                patched.update(row.preview_json or {})
                other.commit()
        raise RuntimeError("boom")

    monkeypatch.setattr("tik.api.import_queue.build_preview", fails_while_a_patch_stores)
    assert import_queue.refresh_due(database(client), get_settings(), set())
    with database(client).sessions() as session:
        assert session.get_one(Import, jan).preview_json == patched  # not `preview_failed`


def test_a_preview_that_cannot_be_computed_is_skipped_not_looped_on(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    (jan,) = staged_ids(client, **months("2025-01-31")).values()
    with database(client).sessions() as session:
        session.get_one(Import, jan).preview_due = datetime.now(UTC)
        session.commit()

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("secret value")

    monkeypatch.setattr("tik.api.import_queue.build_preview", boom)
    job_id = work(client)  # ends: the preview is tried once in a run
    assert not due(client)[jan]  # and not tried every sweep after it
    with database(client).sessions() as session:
        assert session.get_one(Job, job_id).status is JobStatus.SUCCEEDED
        assert not queue.has_work(session)
    shown = client.get(f"/api/imports/{jan}").json()
    assert not shown["preview_outdated"]
    assert [c["code"] for c in shown["preview"]["conflicts"]] == ["preview_failed"]
    assert not shown["preview"]["ready"]
    assert client.delete(f"/api/imports/{jan}").status_code == 204  # it can be discarded


def test_previews_settle_before_they_are_recomputed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    (jan,) = staged_ids(client, **months("2025-01-31")).values()
    monkeypatch.setattr("tik.ingest.queue.SETTLE", timedelta(minutes=1))
    now = datetime.now(UTC)
    with database(client).sessions() as session:
        session.get_one(Import, jan).preview_due = now
        session.commit()
        assert queue.next_due(session) is None  # marked a moment ago: a commit may follow
        assert queue.has_work(session)  # but a worker has it to do
        assert queue.next_due(session, now=now + timedelta(minutes=2)) == (
            jan,
            now.replace(tzinfo=UTC),
        )
        session.get_one(Import, jan).preview_json = None  # never stored: no reason to wait
        session.commit()
        assert queue.next_due(session) == (jan, now)


# ---- starting the worker ---------------------------------------------------------------------


def test_the_local_start_puts_files_back_and_starts_a_worker(
    client: TestClient, held: None
) -> None:
    out = send(client, **{"a.xls": sample("otsar_transactions.xls"), "b.csv": JUNK})
    a, b = (r["staged"]["id"] for r in out.values())
    with database(client).sessions() as session:  # a process that died while reading it
        imp = session.get_one(Import, a)
        imp.status, imp.processing_since = ImportStatus.PROCESSING, datetime.now(UTC)
        session.commit()
    db = database(client)
    thread = resume_local(db, get_settings())
    assert isinstance(thread, threading.Thread)
    thread.join(timeout=30)
    assert snapshot(client, a).status is ImportStatus.STAGED
    assert snapshot(client, b).status is ImportStatus.FAILED
    assert resume_local(db, get_settings()) is None  # nothing left: no worker
    assert not any(t.name == "import-queue" and t.is_alive() for t in threading.enumerate())


def test_the_local_start_leaves_a_read_only_database_and_a_rebuild_alone(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(client, **{"b.csv": JUNK})
    db = database(client)
    with db.sessions() as session:
        claim_job(session, JobKind.REBUILD)
    assert resume_local(db, get_settings()) is None  # a rebuild runs: the files wait
    monkeypatch.setattr(db, "read_only", True, raising=False)
    assert resume_local(db, get_settings()) is None


def test_the_app_resumes_the_queue_when_it_starts(tmp_path: Path, held: None) -> None:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        out = send(c, **{"a.xls": sample("otsar_transactions.xls")})
        a = out["a.xls"]["staged"]["id"]
        with database(c).sessions() as session:
            imp = session.get_one(Import, a)
            imp.status, imp.processing_since = ImportStatus.PROCESSING, datetime.now(UTC)
            session.commit()
    app = create_app()
    with TestClient(app):
        thread = app.state.queue_thread
        assert isinstance(thread, threading.Thread)
        thread.join(timeout=30)
        with database(TestClient(app)).sessions() as session:
            assert session.get_one(Import, a).status is ImportStatus.STAGED


def test_an_app_that_cannot_resume_still_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("locked")

    monkeypatch.setattr("tik.api.import_queue.resume_local", boom)
    app = create_app()
    with TestClient(app) as c:
        assert c.get("/api/health").status_code == 200
        assert app.state.queue_thread is None


def test_queue_helpers_do_nothing_when_nothing_is_asked(client: TestClient) -> None:
    with database(client).sessions() as session:
        assert queue.requeue_stale(session) == 0
        assert queue.claim_next(session) is None
        assert queue.next_due(session) is None
        assert not queue.has_work(session)


def test_a_file_that_kills_its_worker_is_failed_after_three_attempts(
    client: TestClient, held: None
) -> None:
    out = send(client, **{"a.csv": JUNK, "k.zip": ms.kraken_zip()})
    dead, other = (out[n]["staged"]["id"] for n in ("a.csv", "k.zip"))
    db = database(client)
    for attempt in (1, 2, 3):  # a worker takes it and dies (the process goes, nothing is recorded)
        with db.sessions() as session:
            assert queue.claim_next(session) == dead
            assert queue.requeue_stale(session, everything=True) == 1
        assert snapshot(client, dead).summary_json["attempts"] == attempt  # type: ignore[index]
    work(client)  # the fourth: not read again
    gone = client.get(f"/api/imports/{dead}").json()
    assert gone["status"] == "failed" and gone["error"]["code"] == "internal_error"
    assert snapshot(client, other).status is ImportStatus.STAGED  # the others were not stalled


def test_a_rebuild_that_ends_starts_the_worker_again(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.api.routes.admin import run_rebuild

    send(client, **{"a.csv": JUNK})
    db = database(client)
    started: list[int] = []
    monkeypatch.setattr(
        import_queue, "_start_thread", lambda _db, _s, job_id: started.append(job_id)
    )
    with db.sessions() as session:
        rebuild, _ = claim_job(session, JobKind.REBUILD, {"portfolio_id": 1, "user_id": 1})
        rebuild_id = rebuild.id
    run_rebuild(db, get_settings(), rebuild_id)
    assert len(started) == 1  # locally a thread, no request to hang a task on
    with db.sessions() as session:
        queued = session.scalars(select(Job).where(Job.kind == JobKind.IMPORT_QUEUE)).all()
    assert [j.id for j in queued] == started


def test_the_worker_a_start_resumes_ends_its_job_when_nothing_is_left(tmp_path: Path) -> None:
    """A staged file with no stored preview (staged before the queue) is read by the worker the
    app starts, and its job does not stay live afterwards (it would refuse a rebuild)."""
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        out = send(c, **{"a.xls": sample("otsar_transactions.xls")})
        a = out["a.xls"]["staged"]["id"]
        with database(c).sessions() as session:
            session.get_one(Import, a).preview_json = None
            session.commit()
    app = create_app()
    with TestClient(app) as c:
        thread = app.state.queue_thread
        assert thread is not None
        thread.join(timeout=60)
        assert not thread.is_alive()
        with database(c).sessions() as session:
            jobs = session.scalars(select(Job).where(Job.kind == JobKind.IMPORT_QUEUE)).all()
            assert jobs and all(j.status is JobStatus.SUCCEEDED for j in jobs)
            assert session.get_one(Import, a).preview_json is not None
        assert c.post("/api/admin/rebuild").status_code != 409  # no live job refuses it


def test_a_thread_started_without_a_request_is_waited_for_at_stop(
    client: TestClient, held: None
) -> None:
    out = send(client, **{"a.csv": JUNK})
    kick(None, database(client), get_settings())
    (thread,) = import_queue.running_threads()  # the app joins it before closing the database
    thread.join(timeout=60)
    assert import_queue.running_threads() == []
    assert snapshot(client, out["a.csv"]["staged"]["id"]).status is ImportStatus.FAILED


# ---- the same bytes, uploaded while the other upload fails (old#512) ----------------------------


def test_an_upload_puts_back_a_copy_deleted_before_its_row_was_recorded(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upload B puts the copy; the worker failing upload A of the same bytes checks, sees no
    other row (B's isn't committed) and deletes it; B commits. B's copy must be there."""
    from tik.api.routes import imports as routes

    real = routes.raw_store
    puts: list[str] = []

    class DeletedAfterPut:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def put(self, data: bytes, suffix: str) -> str:
            key: str = self.inner.put(data, suffix)
            if not puts:
                self.inner.delete(key)  # A's release, between B's put and B's commit
            puts.append(key)
            return key

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

    monkeypatch.setattr(routes, "raw_store", lambda s: DeletedAfterPut(real(s)))
    b = send(client, **{"x.csv": JUNK})["x.csv"]["staged"]["id"]
    assert snapshot(client, b).status is ImportStatus.QUEUED
    assert len(puts) == 2 and f"{sha256_hex(JUNK)}.csv" in raw_names()


def test_an_upload_whose_copy_check_fails_is_still_queued(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.ingest.raw_store import LocalRawStore

    def broken(*_a: object) -> bool:
        raise OSError("down")

    monkeypatch.setattr(LocalRawStore, "has", broken)
    out = send(client, **{"x.csv": JUNK})["x.csv"]
    assert (
        out["error"] is None and snapshot(client, out["staged"]["id"]).status is ImportStatus.QUEUED
    )


def test_a_release_puts_back_a_copy_another_upload_recorded_while_it_deleted(
    client: TestClient, held: None
) -> None:
    """A discard (no bytes at hand) checks, sees no other row, and deletes; between the check
    and the delete upload B of the same bytes was recorded (and found its copy there). The
    release reads the bytes before deleting and puts them back."""
    a = send(client, **{"x.csv": JUNK})["x.csv"]["staged"]["id"]
    key = f"{sha256_hex(JUNK)}.csv"
    db = database(client)
    store = import_queue.raw_store(get_settings())

    class RecordedDuringDelete:
        def delete(self, k: str) -> None:
            with db.sessions() as other:  # B commits its row, then the delete lands
                b = other.get_one(Import, a)
                other.add(
                    Import(
                        portfolio_id=b.portfolio_id,
                        file_name="x.csv",
                        file_sha256=b.file_sha256,
                        raw_path=k,
                        imported_at=b.imported_at,
                        status=ImportStatus.QUEUED,
                        queued_at=b.queued_at,
                        uploaded_by=b.uploaded_by,
                    )
                )
                other.commit()
            store.delete(k)

        def __getattr__(self, name: str) -> Any:
            return getattr(store, name)

    with db.sessions() as session:
        imp = session.get_one(Import, a)
        imp.status = ImportStatus.DISCARDED
        session.commit()
        assert queue.release_raw(session, RecordedDuringDelete(), imp)  # type: ignore[arg-type]
    assert key in raw_names()


def test_a_release_of_a_copy_already_gone_deletes_nothing_more(
    client: TestClient, held: None
) -> None:
    a = send(client, **{"x.csv": JUNK})["x.csv"]["staged"]["id"]
    (get_settings().raw_store / f"{sha256_hex(JUNK)}.csv").unlink()
    store = import_queue.raw_store(get_settings())
    with database(client).sessions() as session:
        imp = session.get_one(Import, a)
        imp.status = ImportStatus.DISCARDED
        session.commit()
        assert queue.release_raw(session, store, imp)
    assert raw_names() == set()


# ---- what counts against a file, and a clean stop (old#516) -------------------------------------


def test_a_preview_that_fails_once_is_tried_again_before_it_is_stored_as_failed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    (jan,) = staged_ids(client, **months("2025-01-31")).values()
    with database(client).sessions() as session:
        session.get_one(Import, jan).preview_due = datetime.now(UTC) - timedelta(minutes=1)
        session.commit()
    real = import_queue.build_preview
    calls: list[int] = []

    def flaky(service: ImportService, imp: Import, *a: Any) -> Any:
        calls.append(imp.id)
        if len(calls) == 1:
            raise RuntimeError("connection reset")  # a passing failure
        return real(service, imp, *a)

    monkeypatch.setattr("tik.api.import_queue.build_preview", flaky)
    skipped: set[int] = set()
    assert import_queue.refresh_due(database(client), get_settings(), skipped)
    assert calls == [jan, jan] and skipped == set()
    assert not due(client)[jan]
    shown = client.get(f"/api/imports/{jan}").json()
    assert "preview_failed" not in [c["code"] for c in shown["preview"]["conflicts"]]


def test_a_preview_that_fails_twice_is_stored_as_failed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    (jan,) = staged_ids(client, **months("2025-01-31")).values()
    with database(client).sessions() as session:
        session.get_one(Import, jan).preview_due = datetime.now(UTC) - timedelta(minutes=1)
        session.commit()
    calls: list[int] = []

    def boom(_service: ImportService, imp: Import, *_a: Any) -> None:
        calls.append(imp.id)
        raise RuntimeError("secret value")

    monkeypatch.setattr("tik.api.import_queue.build_preview", boom)
    skipped: set[int] = set()
    assert import_queue.refresh_due(database(client), get_settings(), skipped)
    assert calls == [jan] * import_queue.PREVIEW_TRIES and skipped == {jan}
    shown = client.get(f"/api/imports/{jan}").json()
    assert [c["code"] for c in shown["preview"]["conflicts"]] == ["preview_failed"]


def test_a_preview_whose_failure_cannot_be_kept_still_counts_as_done(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    (jan,) = staged_ids(client, **months("2025-01-31")).values()
    with database(client).sessions() as session:
        session.get_one(Import, jan).preview_due = datetime.now(UTC) - timedelta(minutes=1)
        session.commit()

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("secret value")

    monkeypatch.setattr("tik.api.import_queue.build_preview", boom)
    monkeypatch.setattr("tik.api.import_queue.unchecked_preview", boom)
    skipped: set[int] = set()
    assert import_queue.refresh_due(database(client), get_settings(), skipped)
    assert skipped == {jan} and due(client)[jan]  # still due, but not again in this run


def test_a_file_read_normally_or_put_back_cleanly_is_not_counted(
    client: TestClient, held: None
) -> None:
    out = send(client, **{"a.xls": sample("otsar_transactions.xls"), "b.xls": JUNK})
    a, b = (out[n]["staged"]["id"] for n in ("a.xls", "b.xls"))
    db = database(client)
    stop = threading.Event()
    stop.set()  # the app is stopping: the worker takes nothing
    with db.sessions() as session:
        job, _ = claim_job(session, JobKind.IMPORT_QUEUE)
        job_id = job.id
    run_queue(db, get_settings(), job_id, stop=stop)
    with db.sessions() as session:
        assert session.get_one(Job, job_id).status is JobStatus.SUCCEEDED
    assert snapshot(client, a).status is ImportStatus.QUEUED
    with db.sessions() as session:
        assert queue.requeue_stale(session, everything=True) == 0  # nothing held at the start
    work(client)
    assert snapshot(client, a).status is ImportStatus.STAGED
    assert queue.ATTEMPTS not in (snapshot(client, a).summary_json or {})
    assert queue.ATTEMPTS not in (snapshot(client, b).summary_json or {})


def test_only_a_stale_file_a_worker_held_is_put_back_and_counted(
    client: TestClient, held: None
) -> None:
    out = send(client, **{"a.csv": JUNK, "b.csv": JUNK + b"3,4\n"})
    a, b = (out[n]["staged"]["id"] for n in ("a.csv", "b.csv"))
    db = database(client)
    now = datetime.now(UTC)
    with db.sessions() as session:
        assert queue.claim_next(session, now - queue.PROCESSING_TIMEOUT * 2) == a  # a dead one
        assert queue.claim_next(session, now) == b  # one still being read
        assert queue.requeue_stale(session, now) == 1
    assert snapshot(client, a).status is ImportStatus.QUEUED
    assert snapshot(client, a).summary_json[queue.ATTEMPTS] == 1  # type: ignore[index]
    assert snapshot(client, b).status is ImportStatus.PROCESSING
    assert queue.ATTEMPTS not in (snapshot(client, b).summary_json or {})


def test_a_file_failed_for_killing_its_worker_logs_its_type_without_a_traceback(
    client: TestClient, held: None, caplog: pytest.LogCaptureFixture
) -> None:
    out = send(client, **{"a.csv": JUNK})
    dead = out["a.csv"]["staged"]["id"]
    with database(client).sessions() as session:
        imp = session.get_one(Import, dead)
        imp.summary_json = {**(imp.summary_json or {}), queue.ATTEMPTS: import_queue.MAX_ATTEMPTS}
        session.commit()
    work(client)
    assert client.get(f"/api/imports/{dead}").json()["error"]["code"] == "internal_error"
    (record,) = [r for r in caplog.records if "unexpected error staging" in r.message]
    assert "WorkerDied" in record.getMessage() and record.exc_info is None
    assert "NoneType" not in caplog.text


def test_the_app_asks_its_workers_to_stop_between_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[bool] = []

    def worker(_db: object, _s: object, _job: int, *, stop: threading.Event) -> None:
        seen.append(stop.wait(30))  # set by the app stopping, long before this times out

    monkeypatch.setattr(import_queue, "run_queue", worker)
    thread = import_queue._start_thread(None, None, 0)  # type: ignore[arg-type]
    assert import_queue.running_threads() == [thread]
    assert import_queue.stop_threads() == [thread]
    thread.join(timeout=30)
    assert seen == [True] and import_queue.running_threads() == []


def test_a_worker_asked_to_stop_finishes_its_file_and_takes_no_other(
    client: TestClient, held: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = send(client, **{"a.csv": JUNK, "b.csv": JUNK + b"3,4\n"})
    a, b = (out[n]["staged"]["id"] for n in ("a.csv", "b.csv"))
    real = import_queue.process
    stop = threading.Event()

    def then_stop(db: Database, settings: Any, import_id: int) -> None:
        real(db, settings, import_id)
        stop.set()  # the app stops while the first file is read

    monkeypatch.setattr(import_queue, "process", then_stop)
    job_id = work(client, stop=stop)
    assert snapshot(client, a).status is ImportStatus.FAILED  # read to the end
    assert snapshot(client, b).status is ImportStatus.QUEUED  # not taken
    with database(client).sessions() as session:
        assert queue.requeue_stale(session, everything=True) == 0  # nothing held
        assert session.get_one(Job, job_id).status is JobStatus.SUCCEEDED


def test_stopping_the_app_during_an_upload_stops_its_worker_between_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker an upload starts is a thread, not the request's background task (old#524): the
    response doesn't wait for it, and the app stopping asks it to stop after the file in hand."""
    monkeypatch.setattr(import_queue, "_start_after_response", import_queue._start_thread)
    # Only this test's worker: another test's thread may have left its stop event set.
    monkeypatch.setattr(import_queue, "_stops", set())
    monkeypatch.setattr(import_queue, "_threads", [])
    real = import_queue.process
    reading = threading.Event()

    def until_the_app_stops(db: Database, settings: Any, import_id: int) -> None:
        reading.set()
        for _ in range(3000):  # until the app's shutdown sets the worker's stop event
            with import_queue._threads_lock:
                if any(stop.is_set() for stop in import_queue._stops):
                    break
            threading.Event().wait(0.01)
        real(db, settings, import_id)

    monkeypatch.setattr(import_queue, "process", until_the_app_stops)
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        out = send(c, **{"a.csv": JUNK, "b.csv": JUNK + b"3,4\n"})  # returns while it reads
        assert reading.wait(30)
        db = database(c)
    a, b = (out[n]["staged"]["id"] for n in ("a.csv", "b.csv"))
    try:
        assert import_queue.running_threads() == []  # the app waited for it
        with db.sessions() as session:
            assert session.get_one(Import, a).status is ImportStatus.FAILED  # read to the end
            assert session.get_one(Import, b).status is ImportStatus.QUEUED  # not taken
            assert queue.requeue_stale(session, everything=True) == 0  # nothing held
            (job,) = session.scalars(select(Job).where(Job.kind == JobKind.IMPORT_QUEUE)).all()
            assert job.status is JobStatus.SUCCEEDED
    finally:
        db.close()
