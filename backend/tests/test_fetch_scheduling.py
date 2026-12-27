"""Hosted fetches per user (old#311) and the weekly scheduled fetches (old#146): one fetch per
(source, user) at a time, the fetched file under the user's prefix, and `tik job
scheduled-fetches` claiming a job for each manager's fetchable portfolio. No network."""

from __future__ import annotations

import base64
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.orm import Session

from tik import people, storage, user_keys
from tik.api import import_queue
from tik.api.errors import ApiError
from tik.api.routes import fetches, marketdata
from tik.cli import main
from tik.config import GOOGLE_ISSUER, get_settings
from tik.db.enums import JobKind, JobStatus, Role
from tik.db.models import Job, Membership, Portfolio, User
from tik.db.session import Database, open_database

from .fake_storage import FakeBucket

KEYS = {"kraken": {"api_key": "k1", "private_key": base64.b64encode(b"fake-bytes-0123").decode()}}


@pytest.fixture(autouse=True)
def encryption_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_ENCRYPTION_KEY", Fernet.generate_key().decode())


@pytest.fixture
def hosted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_TASK_JOB", "tik-task")
    monkeypatch.setenv("TIK_AUTH", "google")
    monkeypatch.setenv("TIK_ALLOWED_EMAILS", "a@x,b@x,nokeys@x")


@pytest.fixture
def db() -> Iterator[Database]:
    assert main(["migrate"]) == 0
    d = open_database(get_settings())
    yield d
    d.close()


def make_user(s: Session, email: str, roles: dict[int, Role], keys: tuple[str, ...] = ()) -> User:
    user = User(email=email, name=email, oidc_issuer=GOOGLE_ISSUER, oidc_sub=f"sub-{email}")
    s.add(user)
    s.flush()
    for portfolio_id, role in roles.items():
        s.add(Membership(user_id=user.id, portfolio_id=portfolio_id, role=role))
    for source in keys:
        values = KEYS["kraken"] if source == "kraken" else {"flex_token": "t", "query_id": "1"}
        user_keys.save(s, get_settings(), user, source, values)
    s.flush()
    return user


def portfolios(s: Session, n: int) -> list[int]:
    rows = [Portfolio(name=f"P{i}") for i in range(n)]
    s.add_all(rows)
    s.flush()
    return [p.id for p in rows]


@pytest.fixture
def fetchable_in(monkeypatch: pytest.MonkeyPatch) -> set[tuple[int, str]]:
    """Which (portfolio, source) have an account with a fetched report committed."""
    found: set[tuple[int, str]] = set()
    monkeypatch.setattr(
        fetches,
        "fetched_account",
        lambda _s, pid, inst, _uid=None: 1 if (pid, inst.value) in found else None,
    )
    return found


# ---- one fetch per (source, user) hosted ----


def test_two_users_fetch_the_same_source_at_once(
    db: Database, hosted: None, fetchable_in: set[tuple[int, str]]
) -> None:
    with db.sessions() as s:
        p1, p2, p3 = portfolios(s, 3)
        a = make_user(s, "a@x", {p1: Role.MANAGE, p3: Role.MANAGE}, ("kraken",))
        b = make_user(s, "b@x", {p2: Role.MANAGE}, ("kraken",))
        s.commit()
        fetchable_in |= {(p1, "kraken"), (p2, "kraken"), (p3, "kraken")}
        first, created = fetches.claim_fetch(s, "kraken", a, p1)
        assert created
        theirs, created = fetches.claim_fetch(s, "kraken", b, p2)  # not blocked by A's
        assert created and theirs.id != first.id
        again, created = fetches.claim_fetch(s, "kraken", a, p1)  # A twice: the same job
        assert (again.id, created) == (first.id, False)
        with pytest.raises(ApiError) as e:  # A, another portfolio: busy
            fetches.claim_fetch(s, "kraken", a, p3)
        assert e.value.code == "fetch_busy"
        # B's job survived A's claims (not marked interrupted).
        assert s.get_one(Job, theirs.id).status is JobStatus.PENDING


def test_a_rebuild_still_runs_alone(
    db: Database, hosted: None, fetchable_in: set[tuple[int, str]]
) -> None:
    with db.sessions() as s:
        (p1,) = portfolios(s, 1)
        a = make_user(s, "a@x", {p1: Role.MANAGE}, ("kraken",))
        s.add(Job(kind=JobKind.REBUILD, status=JobStatus.RUNNING, created_at=datetime.now(UTC),
                  started_at=datetime.now(UTC)))  # fmt: skip
        s.commit()
        fetchable_in.add((p1, "kraken"))
        with pytest.raises(ApiError) as e:
            fetches.claim_fetch(s, "kraken", a, p1)
        assert e.value.code == "job_running"


def test_locally_one_fetch_per_source_across_portfolios(
    db: Database, fetchable_in: set[tuple[int, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(marketdata, "_running", set())
    with db.sessions() as s:
        p1, p2 = portfolios(s, 2)
        local = s.query(User).filter(User.is_local.is_(True)).one()
        fetchable_in |= {(p1, "kraken"), (p2, "kraken")}
        _, created = fetches.claim_fetch(s, "kraken", local, p1)
        assert created
        with pytest.raises(ApiError) as e:
            fetches.claim_fetch(s, "kraken", local, p2)
        assert e.value.code == "fetch_busy"
        assert fetches.claim_fetch(s, "kraken", local, p1)[1] is False


# ---- the fetched file per user ----


def test_fetched_files_go_under_the_users_prefix(bucket: FakeBucket) -> None:
    settings = get_settings()
    storage.save_fetched(settings, "r.csv", b"one", 7)
    storage.save_fetched(settings, "r.csv", b"two", 8)
    assert bucket.names("fetched/") == ["fetched/7/r.csv", "fetched/8/r.csv"]


def test_a_local_fetched_file_stays_in_the_data_directory() -> None:
    settings = get_settings()
    path = storage.save_fetched(settings, "r.csv", b"x", 7)
    assert path == settings.data_dir / "fetched" / "r.csv" and path.read_bytes() == b"x"


# ---- tik job scheduled-fetches ----


def run_recorder(
    monkeypatch: pytest.MonkeyPatch, outcome: dict[str, Any] | None = None
) -> list[int]:
    ran: list[int] = []

    def fake(db: Database, settings: Any, job_id: int, source: str) -> None:
        ran.append(job_id)
        with db.sessions() as s:
            job = s.get_one(Job, job_id)
            job.status = JobStatus.FAILED if outcome else JobStatus.SUCCEEDED
            job.error = "x" if outcome else None
            job.result_json = {**(job.result_json or {}), **(outcome or {})}
            job.finished_at = datetime.now(UTC)
            s.commit()

    monkeypatch.setattr(fetches, "run_fetch", fake)
    return ran


def test_scheduled_fetches_pick_the_managed_fetchable_portfolios(
    db: Database,
    hosted: None,
    fetchable_in: set[tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with db.sessions() as s:
        p1, p2, p3, p4 = portfolios(s, 4)
        make_user(s, "a@x", {p1: Role.MANAGE, p2: Role.VIEW, p3: Role.MANAGE}, ("kraken",))
        make_user(s, "b@x", {p2: Role.MANAGE, p4: Role.MANAGE}, ("kraken", "ibkr"))
        make_user(s, "nokeys@x", {p1: Role.MANAGE})
        s.commit()
    # p1 and p2 fetched kraken; p3 has no fetched account; p4 fetched ibkr only.
    fetchable_in |= {(p1, "kraken"), (p2, "kraken"), (p4, "ibkr")}
    ran = run_recorder(monkeypatch)
    assert main(["job", "scheduled-fetches"]) == 0
    with db.sessions() as s:
        jobs = [(j.kind, j.result_json["portfolio_id"]) for j in s.query(Job).order_by(Job.id)]
        assert [j.id for j in s.query(Job).order_by(Job.id)] == ran
        assert {j.result_json["user_id"] for j in s.query(Job)} == {
            u.id for u in s.query(User).filter(User.email.in_(["a@x", "b@x"]))
        }
    # a: p1 (managed); p2 only viewed; b: p2 (managed), p4 ibkr. nokeys: nothing.
    assert sorted(jobs, key=str) == sorted(
        [
            (JobKind.FETCH_KRAKEN, p1),
            (JobKind.FETCH_KRAKEN, p2),
            (JobKind.FETCH_IBKR, p4),
        ],
        key=str,
    )
    assert "3 scheduled" in capsys.readouterr().out


def test_scheduled_fetches_leave_out_who_may_no_longer_sign_in(
    db: Database,
    hosted: None,
    fetchable_in: set[tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Their keys stay: allowed again, they are fetched for again. The app's own list counts as
    much as the settings."""
    with db.sessions() as s:
        p1, p2 = portfolios(s, 2)
        make_user(s, "a@x", {p1: Role.MANAGE}, ("kraken",))
        gone = make_user(s, "gone@x", {p1: Role.MANAGE, p2: Role.MANAGE}, ("kraken",)).id
        s.commit()
    fetchable_in |= {(p1, "kraken"), (p2, "kraken")}
    auth = get_settings().auth

    def who() -> set[str]:
        with db.sessions() as s:
            return {u.email for u, _, _ in fetches.scheduled_targets(s, auth)}

    assert who() == {"a@x"}
    ran = run_recorder(monkeypatch)
    assert main(["job", "scheduled-fetches"]) == 0
    assert len(ran) == 1
    with db.sessions() as s:
        assert user_keys.load(s, get_settings(), gone, "kraken") == KEYS["kraken"]
        assert people.allow(s, auth, "gone@x")
        s.commit()
    assert who() == {"a@x", "gone@x"}


def test_scheduled_fetches_skip_busy_and_rebuild(
    db: Database,
    hosted: None,
    fetchable_in: set[tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with db.sessions() as s:
        (p1,) = portfolios(s, 1)
        a = make_user(s, "a@x", {p1: Role.MANAGE}, ("kraken",))
        s.commit()
        fetchable_in.add((p1, "kraken"))
        s.add(Job(kind=JobKind.FETCH_KRAKEN, status=JobStatus.RUNNING,
                  created_at=datetime.now(UTC), started_at=datetime.now(UTC),
                  result_json={"portfolio_id": p1, "user_id": a.id}))  # fmt: skip
        s.commit()
    ran = run_recorder(monkeypatch)
    assert main(["job", "scheduled-fetches"]) == 0  # already running: skipped
    assert ran == []
    with db.sessions() as s:
        s.query(Job).delete()
        s.add(Job(kind=JobKind.REBUILD, status=JobStatus.RUNNING, created_at=datetime.now(UTC),
                  started_at=datetime.now(UTC)))  # fmt: skip
        s.commit()
    assert main(["job", "scheduled-fetches"]) == 0  # a rebuild runs: skipped
    assert ran == []


@pytest.mark.parametrize(
    ("code", "exit_code"),
    [("keys_missing", 0), ("keys_unreadable", 0), ("fetch_failed", 0), ("stage_failed", 0),
     ("internal_error", 1)],
)  # fmt: skip
def test_scheduled_fetches_exit_code(
    db: Database,
    hosted: None,
    fetchable_in: set[tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    exit_code: int,
) -> None:
    with db.sessions() as s:
        (p1,) = portfolios(s, 1)
        make_user(s, "a@x", {p1: Role.MANAGE}, ("kraken",))
        s.commit()
    fetchable_in.add((p1, "kraken"))
    run_recorder(monkeypatch, {"code": code})
    assert main(["job", "scheduled-fetches"]) == exit_code


def test_scheduled_fetches_wait_for_the_previews_a_save_left_due(
    db: Database,
    hosted: None,
    fetchable_in: set[tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a server that runs tasks in its own process a save starts the import worker here: the
    command doesn't close the database under it."""
    with db.sessions() as s:
        (p1,) = portfolios(s, 1)
        make_user(s, "a@x", {p1: Role.MANAGE}, ("kraken",))
        s.commit()
    fetchable_in.add((p1, "kraken"))
    closing = threading.Event()
    done: list[bool] = []

    def fetch(_db: Database, _settings: Any, _job_id: int, _source: str) -> None:
        closing.clear()  # opening the database closed another
        worker = threading.Thread(target=lambda: done.append(closing.wait(0.3)))
        import_queue._threads.append(worker)
        worker.start()

    monkeypatch.setattr(fetches, "run_fetch", fetch)
    close = Database.close

    def closed(self: Database) -> None:
        closing.set()
        close(self)

    monkeypatch.setattr(Database, "close", closed)
    main(["job", "scheduled-fetches"])
    assert done == [False]  # it ended before the database was closed


def test_scheduled_fetches_refuse_locally(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["job", "scheduled-fetches"]) == 1
    assert "only hosted" in capsys.readouterr().out


def test_scheduled_fetches_need_the_sign_in_settings(
    db: Database, hosted: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without them nobody counts as allowed: said as a failure, not as nothing to fetch."""
    monkeypatch.delenv("TIK_AUTH")
    assert main(["job", "scheduled-fetches"]) == 1
    assert "TIK_AUTH" in capsys.readouterr().out


def test_scheduled_fetches_stop_when_the_database_cannot_be_written(
    hosted: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.cli._writable_database", lambda _action: None)
    assert main(["job", "scheduled-fetches"]) == 1
