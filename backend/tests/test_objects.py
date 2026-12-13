"""The contract of `tik.objects.ObjectStore`, on every kind: a directory, Google Cloud Storage
(over an in-memory stand-in for its client) and the fake the other tests use. Then what only the
Cloud Storage one does."""

from __future__ import annotations

import errno
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import ServiceUnavailable

from tik import gcs
from tik.config import ConfigError, Settings, get_settings, storage_backend
from tik.copy_db import CopyDbError, copy_raw
from tik.gcs import GcsObjects
from tik.ingest.raw_store import LocalRawStore
from tik.logsafe import safe_exception_text
from tik.objects import (
    AlreadyExistsError,
    LocalObjects,
    ObjectStore,
    StorageError,
    open_bucket,
    place,
)

from .fake_gcs import FakeClient
from .fake_storage import FakeBucket, FakeObjects

SRC = Path(__file__).parents[1] / "src" / "tik"


@dataclass
class Kind:
    store: ObjectStore
    save_at: Callable[[str, float], None]  # a file last written then


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    fake = FakeClient()
    monkeypatch.setattr(gcs, "client", lambda: fake)
    return fake


@pytest.fixture(params=["local", "gcs", "fake"])
def kind(request: pytest.FixtureRequest, tmp_path: Path) -> Kind:
    if request.param == "local":
        local = LocalObjects(tmp_path / "files")

        def age(name: str, when: float) -> None:
            local.save(name, b"x")
            os.utime(local.where(name), (when, when))

        return Kind(local, age)
    store: ObjectStore
    if request.param == "gcs":
        bucket = request.getfixturevalue("client").bucket("b")
        store = GcsObjects("b", "part/")
    else:
        bucket = FakeBucket("b")
        store = FakeObjects(bucket, "part/")

    def clocked(name: str, when: float) -> None:
        bucket.clock = lambda: when
        store.save(name, b"x")

    return Kind(store, clocked)


@pytest.fixture
def store(kind: Kind) -> ObjectStore:
    return kind.store


def test_a_file_is_saved_replaced_read_and_deleted(store: ObjectStore) -> None:
    assert not store.exists("7/a.csv")
    store.save("7/a.csv", b"one")
    store.save("7/a.csv", b"two")
    assert store.exists("7/a.csv") and store.read("7/a.csv") == b"two"
    assert store.where("7/a.csv").endswith("/7/a.csv")
    store.delete("7/a.csv")
    assert not store.exists("7/a.csv")
    store.delete("7/a.csv")  # already gone: nothing happens


def test_create_never_overwrites(store: ObjectStore, tmp_path: Path) -> None:
    dump = tmp_path / "a.dump"
    dump.write_bytes(b"first")
    store.create("a", dump)  # from a file
    store.create("b", b"second")  # from bytes
    for again in (b"other", dump):
        with pytest.raises(AlreadyExistsError):
            store.create("b", again)
    assert (store.read("a"), store.read("b")) == (b"first", b"second")


def test_a_missing_file_cannot_be_read(store: ObjectStore) -> None:
    for limit in (None, 3):
        with pytest.raises(FileNotFoundError):
            store.read("missing", limit)


def test_a_limited_read_takes_no_more_than_the_limit(store: ObjectStore) -> None:
    store.save("a", b"12345")
    assert [store.read("a", n) for n in (1, 4, 5, 6)] == [b"1", b"1234", b"12345", b"12345"]
    store.save("empty", b"")
    assert store.read("empty", 4) == store.read("empty") == b""


def test_list_names_every_file_relative_to_the_store(store: ObjectStore) -> None:
    assert list(store.list()) == []
    for name in ("b", "a", "7/c"):
        store.save(name, b"x")
    assert sorted(store.list()) == ["7/c", "a", "b"]


def test_delete_older_keeps_what_was_written_since(kind: Kind) -> None:
    kind.store.delete_older(2_000.0)  # nothing there yet
    kind.save_at("7/old", 999.0)
    kind.save_at("edge", 1_000.0)
    kind.save_at("new", 1_001.0)
    kind.store.delete_older(1_000.0)
    assert sorted(kind.store.list()) == ["edge", "new"]


# ---- a directory ----


@pytest.mark.parametrize("name", ["", "/etc/passwd", "../x", "a/../../x"])
def test_a_name_cannot_leave_the_directory(tmp_path: Path, name: str) -> None:
    store = LocalObjects(tmp_path / "files")
    with pytest.raises(ValueError, match="invalid file name"):
        store.save(name, b"x")
    with pytest.raises(ValueError, match="invalid file name"):
        store.read(name)


def test_a_failed_write_is_loud_and_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "file").write_bytes(b"")
    with pytest.raises(OSError):  # not "the name is taken": nothing was kept
        LocalObjects(tmp_path / "file").create("a", b"x")

    def full(*_: object) -> None:
        raise OSError("disk full")

    store = LocalObjects(tmp_path / "files")
    monkeypatch.setattr(os, "replace", full)
    with pytest.raises(OSError, match="disk full"):
        store.save("a", b"x")
    assert list((tmp_path / "files").iterdir()) == []


def test_a_directory_that_cannot_be_listed_is_not_an_empty_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalObjects(tmp_path)
    store.save("a", b"x")

    def scandir(_: object) -> None:
        raise PermissionError(errno.EACCES, "not yours", str(tmp_path))

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(PermissionError):
        list(store.list())
    with pytest.raises(PermissionError):
        store.delete_older(0.0)
    with pytest.raises(CopyDbError, match=r"listing failed \(PermissionError\)"):
        copy_raw(LocalRawStore(tmp_path), LocalRawStore(tmp_path / "to"))


def test_a_folder_inside_that_cannot_be_listed_is_passed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The directory can be a volume's root, with a `lost+found` only root may read."""
    store = LocalRawStore(tmp_path)
    key = store.put(b"x", ".csv")
    (tmp_path / "lost+found").mkdir()
    real = os.scandir

    def scandir(path: str) -> object:
        if Path(path).name == "lost+found":
            raise PermissionError(errno.EACCES, "not yours", path)
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    assert store.list() == [key]


def test_files_and_folders_that_go_meanwhile_are_passed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalObjects(tmp_path)
    for name in ("a", "b"):
        store.save(name, b"x")
    gone = [tmp_path / "gone", tmp_path / "a", tmp_path / "b"]
    monkeypatch.setattr(store, "_files", lambda: iter(gone))
    store.delete_older((tmp_path / "a").stat().st_mtime + 60)
    assert list(tmp_path.iterdir()) == []

    def scandir(_: object) -> None:
        raise FileNotFoundError(errno.ENOENT, "gone", str(tmp_path))

    monkeypatch.undo()
    monkeypatch.setattr(os, "scandir", scandir)
    assert list(store.list()) == []


def test_half_written_files_are_not_listed_and_go_once_old(tmp_path: Path) -> None:
    store = LocalObjects(tmp_path)
    (tmp_path / ".a.1.tmp").write_bytes(b"hal")
    assert list(store.list()) == []
    store.delete_older(0.0)
    assert (tmp_path / ".a.1.tmp").exists()
    store.delete_older((tmp_path / ".a.1.tmp").stat().st_mtime + 1)
    assert list(tmp_path.iterdir()) == []


def test_a_directory_takes_no_signed_uploads(tmp_path: Path) -> None:
    with pytest.raises(NotImplementedError):
        LocalObjects(tmp_path).sign_upload("a", 1, 1)


# ---- Google Cloud Storage ----


def test_gcs_keeps_the_objects_under_its_prefix(client: FakeClient) -> None:
    bucket = client.bucket("b")
    bucket.blob("other/x").upload_from_string(b"y")
    store = GcsObjects("b", "part/")
    store.save("a", b"1")
    assert bucket.names() == ["other/x", "part/a"] and list(store.list()) == ["a"]
    assert store.where("a") == "gs://b/part/a"


def test_gcs_leaves_the_refusal_to_the_service(client: FakeClient) -> None:
    """A backup's writer may only create objects: nothing is asked or read first."""
    store = GcsObjects("b")
    store.create("a", b"1")
    with pytest.raises(AlreadyExistsError):
        store.create("a", b"2")
    assert client.bucket("b").refused == 1 and client.bucket("b").calls == []


def test_a_gcs_outage_is_a_storage_error_not_a_missing_file(client: FakeClient) -> None:
    store = GcsObjects("b", "raw/")
    store.save("a", b"1")
    client.bucket("b").fail_reads = ServiceUnavailable("503 SECRETURL")
    with pytest.raises(StorageError, match=r"can't read a from the bucket") as e:
        store.read("a")
    assert e.value.reason == "ServiceUnavailable" and "SECRETURL" not in str(e.value)
    logged = safe_exception_text(e.value)  # the log says what it was, not what it said
    assert "ServiceUnavailable" in logged and "SECRETURL" not in logged


def test_gcs_signs_a_put_of_one_object_through_iam(
    client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import google.auth
    import google.auth.transport.requests

    refreshed: list[object] = []
    credentials = SimpleNamespace(
        token="tok", service_account_email="tik-run@example.iam", refresh=refreshed.append
    )
    monkeypatch.setattr(google.auth, "default", lambda *a, **k: (credentials, "proj"))
    monkeypatch.setattr(google.auth.transport.requests, "Request", lambda: "request")
    upload = GcsObjects("b").sign_upload("staging/1/a", 500, 15)
    assert refreshed == ["request"]
    (call,) = client.bucket("b").signed
    assert call.pop("expiration").total_seconds() == 900
    limit = {"x-goog-content-length-range": "0,500"}
    assert call == {
        "name": "staging/1/a",
        "version": "v4",
        "method": "PUT",
        "content_type": "application/octet-stream",
        "headers": limit,
        "service_account_email": "tik-run@example.iam",
        "access_token": "tok",
    }
    assert upload.url.endswith("/b/staging/1/a?signed")
    assert (upload.content_type, upload.headers) == ("application/octet-stream", limit)


def test_the_client_is_made_once_and_only_to_touch_a_file(monkeypatch: pytest.MonkeyPatch) -> None:
    from google.cloud import storage

    made: list[FakeClient] = []

    def make() -> FakeClient:
        made.append(FakeClient())
        return made[-1]

    monkeypatch.setattr(storage, "Client", make)
    gcs.client.cache_clear()
    try:
        store = open_bucket("b", "raw/")
        assert isinstance(store, GcsObjects) and made == []
        assert not store.exists("a") and not open_bucket("c").exists("a")
        assert len(made) == 1
    finally:
        gcs.client.cache_clear()


def test_only_the_gcs_module_knows_its_client() -> None:
    uses = re.compile(r"google\.(cloud|api_core)|from google import")
    found = [p.relative_to(SRC).as_posix() for p in SRC.rglob("*.py") if uses.search(p.read_text())]
    assert found == ["gcs.py"]


# ---- the settings ----


@pytest.mark.parametrize(
    ("env", "backend"),
    [
        ({}, "local"),
        ({"TIK_RAW_BUCKET": " "}, "local"),
        ({"TIK_RAW_BUCKET": "b"}, "gcs"),  # a deployment from before the setting
        ({"TIK_STORAGE": "", "TIK_RAW_BUCKET": "b"}, "gcs"),
        ({"TIK_STORAGE": " GCS ", "TIK_RAW_BUCKET": "b"}, "gcs"),
        ({"TIK_STORAGE": "local"}, "local"),
    ],
)
def test_the_settings_choose_where_files_go(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: dict[str, str], backend: str
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert storage_backend() == backend
    store = place(get_settings(), "raw/", tmp_path)
    assert isinstance(store, LocalObjects if backend == "local" else GcsObjects)
    assert store.where("a") == (f"{tmp_path}/a" if backend == "local" else "gs://b/raw/a")


@pytest.mark.parametrize(
    "env",
    [
        {"TIK_STORAGE": "s3", "TIK_RAW_BUCKET": "b"},
        {"TIK_STORAGE": "gcs"},
        {"TIK_STORAGE": "local", "TIK_RAW_BUCKET": "b"},
    ],
)
def test_contradicting_storage_settings_refuse_to_start(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    env: dict[str, str],
) -> None:
    from tik.api.main import create_app
    from tik.cli import main

    for name, value in env.items():
        monkeypatch.setenv(name, value)
    start: list[Callable[[], object]] = [storage_backend, get_settings, create_app]
    for refuses in start:
        with pytest.raises(ConfigError, match="TIK_STORAGE"):
            refuses()
    assert main(["serve", "--dist", str(tmp_path), "--no-open"]) == 1
    assert "TIK_STORAGE" in capsys.readouterr().out


def test_settings_built_by_hand_go_by_their_bucket(tmp_path: Path) -> None:
    hosted = Settings(data_dir=tmp_path, db_url="x", raw_store=tmp_path, raw_bucket="b")
    assert isinstance(place(hosted, "raw/", tmp_path), GcsObjects)
