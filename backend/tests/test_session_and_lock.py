import errno
import json
import multiprocessing
import os
import threading
import time
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from tik.config import get_settings, sqlite_url
from tik.db import lock
from tik.db.session import make_engine, open_database, sqlite_path

from . import lock_race_worker

OTHER_HOST = lock.LockInfo(hostname="some-other-machine", pid=1)


def test_sqlite_path() -> None:
    assert sqlite_path("sqlite:////tmp/x/tik.db") == Path("/tmp/x/tik.db")
    assert sqlite_path("sqlite://") is None
    assert sqlite_path("sqlite:///:memory:") is None
    assert sqlite_path("postgresql://u@h/db") is None


def test_sqlite_pragmas(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'sub' / 'tik.db'}")
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA journal_mode")).scalar() == "delete"
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
    assert (tmp_path / "sub").is_dir()  # parent created
    engine.dispose()


ODD_DIRS = ["a b", "q?mark", "h#ash", "pct%41", "עברית", "at@x:y", "My Drive"]


@pytest.mark.parametrize("dirname", ODD_DIRS)
def test_odd_paths_round_trip_read_write_and_read_only(tmp_path: Path, dirname: str) -> None:
    db_file = tmp_path / dirname / "tik.db"
    url = sqlite_url(db_file)
    assert sqlite_path(url) == db_file
    rw = make_engine(url)
    with rw.begin() as conn:
        conn.execute(text("CREATE TABLE t (x INTEGER)"))
        conn.execute(text("INSERT INTO t VALUES (7)"))
    rw.dispose()
    assert db_file.is_file()
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == ["tik.db"]
    ro = make_engine(url, read_only=True)
    with ro.connect() as conn:
        assert conn.execute(text("SELECT x FROM t")).scalar() == 7  # the same file, not a new one
        with pytest.raises(OperationalError, match="readonly"):
            conn.execute(text("INSERT INTO t VALUES (8)"))
    ro.dispose()
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == ["tik.db"]


def test_in_memory_enforces_foreign_keys() -> None:
    engine = make_engine("sqlite://")
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
    engine.dispose()


def test_read_only_engine_refuses_writes(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'tik.db'}"
    rw = make_engine(url)
    with rw.begin() as conn:
        conn.execute(text("CREATE TABLE t (x INTEGER)"))
    rw.dispose()
    ro = make_engine(url, read_only=True)
    with ro.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM t")).scalar() == 0
        with pytest.raises(OperationalError, match="readonly"):
            conn.execute(text("INSERT INTO t VALUES (1)"))
    ro.dispose()


def test_lock_acquire_and_release(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    result = lock.acquire(path)
    assert result == lock.LockResult(read_only=False, holder=None, acquired=True)
    assert lock.read_lock(path) == lock.current()
    lock.release(path)
    assert not path.exists()


def test_lock_held_by_other_machine_means_read_only(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    lock.acquire(path, OTHER_HOST)
    result = lock.acquire(path)
    assert result.read_only
    assert result.holder == OTHER_HOST
    lock.release(path)  # not ours: left in place
    assert lock.read_lock(path) == OTHER_HOST


def test_dead_local_lock_is_taken_over(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    dead = lock.LockInfo(hostname=lock.current().hostname, pid=2**22 + 12345)
    assert not lock.pid_alive(dead.pid)
    lock.acquire(path, dead)
    assert lock.acquire(path).acquired
    assert lock.read_lock(path) == lock.current()


def test_live_local_lock_is_shared_not_stolen(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    parent = lock.LockInfo(hostname=lock.current().hostname, pid=os.getppid())
    lock.acquire(path, parent)
    result = lock.acquire(path)
    assert result == lock.LockResult(read_only=False, holder=None, acquired=False)
    assert lock.read_lock(path) == parent


def test_lock_create_race_reevaluates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If another process links its lock first, we defer to it and leave no temp file behind."""
    path = tmp_path / ".lock"
    real_link = os.link

    def racing_link(src: object, dst: object) -> None:
        monkeypatch.setattr(os, "link", real_link)
        lock.acquire(path, OTHER_HOST)  # the other machine wins the race
        raise FileExistsError

    monkeypatch.setattr(os, "link", racing_link)
    result = lock.acquire(path)
    assert result.read_only
    assert result.holder == OTHER_HOST
    assert [p.name for p in tmp_path.iterdir()] == [".lock"]


def test_lock_file_never_visible_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lock appears with its contents (temp file + link), so no reader sees an empty file."""
    path = tmp_path / ".lock"
    me = lock.current()  # creates the machine ID before os.link is observed
    real_link = os.link
    seen: list[lock.LockInfo | None] = []

    def observing_link(src: object, dst: object) -> None:
        assert not path.exists()  # nothing visible before the link
        real_link(src, dst)  # type: ignore[arg-type]
        seen.append(lock.read_lock(path))

    monkeypatch.setattr(os, "link", observing_link)
    assert lock.acquire(path, me).acquired
    assert seen == [me]


@pytest.mark.parametrize("errno_code", [errno.EPERM, errno.ENOTSUP, errno.EXDEV])
def test_lock_works_without_hard_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, errno_code: int
) -> None:
    """Cloud-synced folders may refuse hard links; the lock falls back to an exclusive create."""
    path = tmp_path / ".lock"

    def no_links(src: object, dst: object) -> None:
        raise OSError(errno_code, os.strerror(errno_code))

    monkeypatch.setattr(os, "link", no_links)
    assert lock.acquire(path).acquired
    assert lock.read_lock(path) == lock.current()
    assert [p.name for p in tmp_path.iterdir()] == [".lock"]  # temp file cleaned up
    assert lock.acquire(path, OTHER_HOST).read_only  # and it still guards the data dir


def test_lock_fallback_race_reevaluates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / ".lock"
    real_open = os.open

    def no_links(src: object, dst: object) -> None:
        raise OSError(errno.ENOTSUP, "no hard links")

    def racing_open(p: object, flags: int, *args: int) -> int:
        if Path(str(p)) == path and flags & os.O_EXCL:
            monkeypatch.setattr(os, "open", real_open)
            path.write_text(json.dumps({"hostname": OTHER_HOST.hostname, "pid": OTHER_HOST.pid}))
            raise FileExistsError
        return real_open(p, flags, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "link", no_links)
    monkeypatch.setattr(os, "open", racing_open)
    result = lock.acquire(path)
    assert result.read_only
    assert result.holder == OTHER_HOST


def test_empty_lock_means_a_write_in_progress(tmp_path: Path) -> None:
    """An empty lock file is another process mid-create: wait for it instead of taking over."""
    path = tmp_path / ".lock"
    path.write_bytes(b"")

    def finish_write() -> None:
        time.sleep(0.1)
        path.write_text(json.dumps({"hostname": OTHER_HOST.hostname, "pid": OTHER_HOST.pid}))

    writer = threading.Thread(target=finish_write)
    writer.start()
    result = lock.acquire(path)
    writer.join()
    assert result.read_only
    assert result.holder == OTHER_HOST


def test_lock_that_stays_empty_is_taken_over(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    path.write_bytes(b"")
    started = time.monotonic()
    assert lock.acquire(path, empty_wait=0.1).acquired
    assert time.monotonic() - started >= 0.1
    assert lock.read_lock(path) == lock.current()


def test_broken_symlink_lock_fails_clearly(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    path.symlink_to(tmp_path / "nowhere")
    with pytest.raises(lock.LockError, match="broken symlink"):
        lock.acquire(path)
    assert [p.name for p in tmp_path.iterdir()] == [".lock"]  # no temp files left


def test_long_hostname(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    me = lock.LockInfo(hostname="h" * 300, pid=os.getpid())
    assert lock.acquire(path, me).acquired
    assert lock.read_lock(path) == me


def test_takeover_rechecks_when_someone_else_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If our takeover is immediately replaced by another machine's lock, we defer to it."""
    path = tmp_path / ".lock"
    path.write_text("corrupt")
    real_replace = os.replace

    def replace_then_lose(src: object, dst: object) -> None:
        real_replace(src, dst)  # type: ignore[arg-type]
        monkeypatch.setattr(os, "replace", real_replace)
        path.write_text(json.dumps({"hostname": OTHER_HOST.hostname, "pid": OTHER_HOST.pid}))

    monkeypatch.setattr(os, "replace", replace_then_lose)
    result = lock.acquire(path)
    assert result.read_only
    assert result.holder == OTHER_HOST


@pytest.mark.parametrize("no_links", [False, True], ids=["hard-links", "no-hard-links"])
def test_concurrent_creators_get_exactly_one_winner(tmp_path: Path, no_links: bool) -> None:
    """Separate processes posing as separate machines race to create the same lock."""
    workers, trials = 6, 15
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(workers)
    results = ctx.Queue()
    procs = [
        ctx.Process(
            target=lock_race_worker.race,
            args=(i, str(tmp_path), trials, no_links, barrier, results),
        )
        for i in range(workers)
    ]
    for p in procs:
        p.start()
    rows = [results.get(timeout=30) for _ in range(workers * trials)]
    for p in procs:
        p.join(timeout=30)
        assert p.exitcode == 0
    for trial in range(trials):
        outcome = [r for r in rows if r[0] == trial]
        winners = [r for r in outcome if r[2]]
        assert len(winners) == 1, (trial, outcome)
        winner_host = f"machine-{winners[0][1]}"
        for _, worker, acquired, read_only, holder in outcome:
            if not acquired:
                assert read_only and holder == winner_host, (trial, worker, holder)
    assert not list(tmp_path.glob("*.tmp"))


def test_corrupt_lock_is_overwritten(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    path.write_text("not json", encoding="utf-8")
    assert lock.acquire(path).acquired


def test_pid_alive_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(_pid: int, _sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "kill", deny)
    assert lock.pid_alive(1)


@pytest.mark.sqlite_only
def test_open_database_takes_and_releases_lock() -> None:
    settings = get_settings()
    db = open_database(settings)
    assert not db.read_only
    assert lock.read_lock(settings.lock_path) == lock.current()
    db.close()
    assert not settings.lock_path.exists()


@pytest.mark.sqlite_only
def test_open_database_read_only_when_other_machine_holds_lock(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = get_settings()
    make_engine(settings.db_url).dispose()
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (x INTEGER)"))
    engine.dispose()
    lock.acquire(settings.lock_path, OTHER_HOST)
    db = open_database(settings)
    assert db.read_only
    assert "some-other-machine" in caplog.text
    assert str(settings.lock_path) in caplog.text  # tells the user how to clear it
    db.close()
    assert lock.read_lock(settings.lock_path) == OTHER_HOST


def test_open_database_non_sqlite_skips_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_DB_URL", "sqlite://")
    db = open_database(get_settings())
    assert db.lock_path is None
    db.close()


# Machine IDs: which machine holds a lock no longer depends on the (unstable) hostname.


def _write_lock(path: Path, **data: object) -> None:
    path.write_text(json.dumps(data))


def test_lock_records_machine_id(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    lock.acquire(path)
    data = json.loads(path.read_text())
    assert data["machine"] == lock.machine_id()
    assert lock.read_lock(path) == lock.current()


def test_dead_local_lock_taken_over_after_hostname_changed(tmp_path: Path) -> None:
    # macOS renamed the host (network change) after a crash: still this machine, so take it over.
    path = tmp_path / ".lock"
    dead = 2**22 + 12345
    assert not lock.pid_alive(dead)
    _write_lock(path, hostname="old-name-on-another-network", pid=dead, machine=lock.machine_id())
    result = lock.acquire(path)
    assert result == lock.LockResult(read_only=False, holder=None, acquired=True)
    assert lock.read_lock(path) == lock.current()


def test_live_local_lock_shared_after_hostname_changed(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    _write_lock(path, hostname="old-name", pid=os.getppid(), machine=lock.machine_id())
    result = lock.acquire(path)
    assert result == lock.LockResult(read_only=False, holder=None, acquired=False)


def test_other_machine_id_with_same_hostname_is_read_only(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    other = lock.LockInfo(hostname=lock.current().hostname, pid=1, machine="0" * 32)
    lock.acquire(path, other)
    result = lock.acquire(path)
    assert result.read_only
    assert result.holder == other


def test_legacy_lock_without_machine_id_compares_hostnames(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    _write_lock(path, hostname="some-other-machine", pid=1)
    assert lock.acquire(path).read_only
    _write_lock(path, hostname=lock.current().hostname, pid=2**22 + 12345)
    assert lock.acquire(path).acquired
    assert lock.read_lock(path) == lock.current()


def test_lock_without_own_machine_id_compares_hostnames(tmp_path: Path) -> None:
    # This process couldn't store an ID: a lock with one is compared by hostname.
    path = tmp_path / ".lock"
    _write_lock(path, hostname="some-other-machine", pid=1, machine="0" * 32)
    me = lock.LockInfo(hostname="me", pid=os.getpid())
    assert lock.acquire(path, me).read_only
    assert json.loads(lock._payload(me)) == {"hostname": "me", "pid": os.getpid()}


def test_release_after_hostname_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / ".lock"
    lock.acquire(path)
    monkeypatch.setattr(lock.socket, "gethostname", lambda: "renamed-by-the-network")
    lock.release(path)
    assert not path.exists()


def test_held_elsewhere(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    assert lock.held_elsewhere(path) is None
    lock.acquire(path)
    assert lock.held_elsewhere(path) is None
    _write_lock(path, hostname="renamed", pid=1, machine=lock.machine_id())
    assert lock.held_elsewhere(path) is None
    path.unlink()
    lock.acquire(path, OTHER_HOST)
    assert lock.held_elsewhere(path) == OTHER_HOST


def test_machine_id_is_created_once_and_kept(tmp_path: Path) -> None:
    first = lock.machine_id()
    assert first is not None and len(first) == 32
    assert lock.machine_id() == first
    assert lock.machine_id_path().read_text().strip() == first


def test_machine_id_path_defaults_to_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TIK_MACHINE_ID_FILE")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert lock.machine_id_path() == tmp_path / "xdg" / "tik" / "machine-id"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert lock.machine_id_path() == tmp_path / "home" / ".config" / "tik" / "machine-id"


def test_machine_id_unwritable_falls_back_to_hostname(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setenv("TIK_MACHINE_ID_FILE", str(blocker / "machine-id"))  # parent is a file
    assert lock.machine_id() is None
    assert "using the hostname" in caplog.text
    assert lock.current().machine is None
    path = tmp_path / ".lock"
    assert lock.acquire(path).acquired
    assert "machine" not in json.loads(path.read_text())


def test_corrupt_machine_id_falls_back_to_hostname(caplog: pytest.LogCaptureFixture) -> None:
    # Never replaced: a lock written with the old ID would then look like another machine's.
    path = lock.machine_id_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not an id")
    assert lock.machine_id(empty_wait=0) is None
    assert lock.machine_id(empty_wait=0) is None
    assert caplog.text.count(str(path)) == 1  # warned once, with the file to delete
    assert path.read_text() == "not an id"


def test_unusable_machine_id_file_is_waited_for_once(monkeypatch: pytest.MonkeyPatch) -> None:
    path = lock.machine_id_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not an id")
    clock = [0.0]
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(lock.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(lock.time, "sleep", fake_sleep)
    assert lock.current().machine is None
    waited = len(sleeps)
    assert waited > 0
    assert lock.current().machine is None
    assert lock.current().machine is None
    assert len(sleeps) == waited  # no further waiting


def test_machine_id_being_written_is_waited_for(tmp_path: Path) -> None:
    path = lock.machine_id_path()
    path.write_text("")
    written = "a" * 32

    def finish() -> None:
        time.sleep(0.1)
        path.write_text(written + "\n")

    t = threading.Thread(target=finish)
    t.start()
    try:
        assert lock.machine_id() == written
    finally:
        t.join()


def test_machine_id_without_hard_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse_link(src: object, dst: object) -> None:
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(lock.os, "link", refuse_link)
    first = lock.machine_id()
    assert first is not None
    assert lock.machine_id() == first
    assert list(lock.machine_id_path().parent.glob("machine-id.*.tmp")) == []


def test_machine_id_create_race_uses_the_winners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = lock.machine_id_path()
    winner = "b" * 32
    real_link = os.link

    def lose(src: object, dst: object) -> None:
        path.write_text(winner + "\n")  # another process got there first
        real_link(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(lock.os, "link", lose)
    assert lock.machine_id() == winner


def test_machine_id_fallback_create_race_uses_the_winners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = lock.machine_id_path()
    winner = "c" * 32
    real_open = os.open

    def refuse_link(src: object, dst: object) -> None:
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    def lose(file: str, flags: int, mode: int = 0o777) -> int:
        if Path(file) == path:
            path.write_text(winner + "\n")
        return real_open(file, flags, mode)

    monkeypatch.setattr(lock.os, "link", refuse_link)
    monkeypatch.setattr(lock.os, "open", lose)
    assert lock.machine_id() == winner
