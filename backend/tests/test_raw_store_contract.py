"""The raw store's contract, on the local directory and on a bucket (the fake one, and Cloud
Storage over a stand-in for its client), plus the factory that picks one."""

from __future__ import annotations

from pathlib import Path

import pytest

from tik import gcs
from tik.config import Settings, get_settings
from tik.gcs import GcsObjects
from tik.ingest.raw_store import BucketRawStore, LocalRawStore, RawStore, raw_store, sha256_hex
from tik.objects import StorageError

from .fake_gcs import FakeClient
from .fake_storage import FakeBucket


@pytest.fixture(params=["local", "bucket", "gcs"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> RawStore:
    if request.param == "local":
        return LocalRawStore(tmp_path / "raw")
    if request.param == "bucket":
        request.getfixturevalue("bucket")
    else:
        client = FakeClient()
        request.getfixturevalue("monkeypatch").setattr(gcs, "client", lambda: client)
    return BucketRawStore("test-bucket")


def test_put_keys_the_bytes_by_hash_and_is_idempotent(store: RawStore) -> None:
    key = store.put(b"report", ".XLSX")
    assert key == sha256_hex(b"report") + ".xlsx"
    assert store.put(b"report", ".xlsx") == key
    assert store.list() == [key]
    assert store.get(key) == b"report"
    assert store.has(key)


def test_a_missing_file(store: RawStore) -> None:
    assert not store.has("0" * 64)
    with pytest.raises(FileNotFoundError):
        store.get("0" * 64)
    assert store.list() == []


def test_has_kept_answers_like_has(store: RawStore) -> None:
    assert not store.has_kept("0" * 64)
    key = store.put(b"report", ".pdf")
    assert store.has_kept(key) and store.has_kept(key)
    store.delete(key)
    assert not store.has_kept(key)  # a delete forgets it
    assert not store.has_kept("../x")


def test_the_bucket_remembers_a_file_found_but_never_a_missing_one(bucket: FakeBucket) -> None:
    """old#556: once found, a committed import's file costs no request; a missing one is asked
    about every time, and a file found later is then remembered."""
    store = BucketRawStore("test-bucket")
    key = sha256_hex(b"report") + ".pdf"
    bucket.calls.clear()
    assert not store.has_kept(key) and not store.has_kept(key)
    assert bucket.calls == ["exists", "exists"]
    store.put(b"report", ".pdf")
    bucket.calls.clear()
    assert store.has_kept(key)
    assert BucketRawStore("test-bucket").has_kept(key)  # another store object, same process
    assert bucket.calls == ["exists"]
    assert not BucketRawStore("other-bucket").has_kept(key)  # another bucket's file isn't it
    assert BucketRawStore("test-bucket", "unreadable/").has_kept(key) is False  # nor another prefix
    bucket.calls.clear()
    assert store.has(key)  # plain `has()` always asks
    assert bucket.calls == ["exists"]


@pytest.mark.parametrize("key", ["../x", "a/b", "a\\b", ".hidden", ""])
def test_keys_cannot_leave_the_store(store: RawStore, key: str) -> None:
    assert not store.has(key)
    with pytest.raises(ValueError):
        store.get(key)


def test_list_is_sorted_and_where_names_the_file(store: RawStore) -> None:
    keys = {store.put(d, ".csv") for d in (b"b", b"a", b"c")}
    assert store.list() == sorted(keys)
    assert next(iter(keys)) in store.where(next(iter(keys)))


def test_the_bucket_keeps_files_under_raw_and_a_lost_race_keeps_the_first(
    bucket: FakeBucket,
) -> None:
    store = BucketRawStore("test-bucket")
    key = store.put(b"one", ".pdf")
    assert bucket.names() == [f"raw/{key}"]
    assert store.put(b"one", ".pdf") == key  # the second upload is refused, and that is fine
    assert bucket.refused == 1
    assert bucket.names() == [f"raw/{key}"]
    # Other prefixes are not the raw store's.
    bucket.put("staging/x", b"y")
    bucket.put("fetched/x", b"y")
    assert store.list() == [key]


def test_the_factory_picks_the_bucket_only_when_one_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = Settings(data_dir=tmp_path, db_url="x", raw_store=tmp_path / "raw")
    assert isinstance(raw_store(local), LocalRawStore)
    hosted = Settings(data_dir=tmp_path, db_url="x", raw_store=tmp_path / "raw", raw_bucket="b")
    got = raw_store(hosted)
    assert isinstance(got, BucketRawStore) and isinstance(got.objects, GcsObjects)
    assert got.objects.bucket_name == "b"
    monkeypatch.setenv("TIK_RAW_BUCKET", " hosted-bucket ")
    assert get_settings().raw_bucket == "hosted-bucket"
    monkeypatch.setenv("TIK_RAW_BUCKET", "")
    assert get_settings().raw_bucket is None


def test_building_the_store_needs_no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> None:
        raise AssertionError("a client was made")

    monkeypatch.setattr(gcs, "client", refuse)
    BucketRawStore("b")  # lazy: nothing is made until a file is touched
    with pytest.raises(AssertionError):
        BucketRawStore("b").has("0" * 64)


def test_secrets_stay_out_of_the_settings_repr() -> None:
    s = Settings(data_dir=Path("."), db_url="x", raw_store=Path("."), encryption_key="sekrit")
    assert "sekrit" not in repr(s)


def test_a_failing_bucket_read_is_an_oserror_so_callers_skip_the_file(
    bucket: FakeBucket, tmp_path: Path
) -> None:
    from sqlalchemy.orm import Session

    from tik.db.session import make_engine
    from tik.marketdata import maya
    from tik.marketdata.price_files import backfill_price_files

    store = BucketRawStore("test-bucket")
    key = store.put(b"x,y\n", maya.RAW_SUFFIX)
    bucket.fail_reads = StorageError("can't read it (503)", "ServiceUnavailable")
    with pytest.raises(OSError, match="can't read"):
        store.get(key)
    with pytest.raises(FileNotFoundError):  # a missing file is still not an outage
        bucket.fail_reads = None
        store.get("0" * 64)
    bucket.fail_reads = StorageError("can't read it (503)", "ServiceUnavailable")
    from tik.db.base import Base

    engine = make_engine(get_settings().db_url)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        assert backfill_price_files(session, get_settings()) == 0  # skipped, not failed
    engine.dispose()
