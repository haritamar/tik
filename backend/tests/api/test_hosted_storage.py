"""Hosted storage: with `TIK_RAW_BUCKET` set, every file tik keeps and reads again is in the
bucket (an in-memory fake), none on the instance's disk, and a restart (a fresh, empty data
directory) loses nothing."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from tik import storage
from tik.api.main import create_app
from tik.config import get_settings
from tik.db.models import Import, PensionTrackMonth, Transaction
from tik.ingest.raw_store import sha256_hex
from tik.ingest.rebuild import rebuild
from tik.marketdata import pension_tracks as pt

from ..fake_gcs import FakeBucket
from ..synthetic import make_synthetic as ms
from .test_price_files import FILE as PRICES
from .test_price_files import add_fund
from .test_routes import database
from .test_track_files import PENSIA

SYNTHETIC = Path(__file__).parents[1] / "synthetic"


@pytest.fixture
def client(bucket: FakeBucket) -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def restart(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A new instance: its `/tmp` is empty (the bucket and the database live on)."""
    fresh = tmp_path / "tmp-after-restart"
    monkeypatch.setenv("TIK_DATA_DIR", str(fresh))
    return fresh


def test_import_commit_and_rebuild_use_the_bucket(
    client: TestClient, bucket: FakeBucket, isolated_env: Path
) -> None:
    data = (SYNTHETIC / "otsar_transactions.xls").read_bytes()
    up = client.post("/api/imports", files=[("files", ("otsar_transactions.xls", data))])
    imp = up.json()[0]["staged"]
    assert client.post(f"/api/imports/{imp['id']}/commit", json={}).status_code == 200
    key = sha256_hex(data) + ".xls"
    assert bucket.names("raw/") == [f"raw/{key}"]
    assert not (get_settings().raw_store).exists()  # nothing on the local disk

    with database(client).sessions() as session:
        before = session.scalar(select(func.count()).select_from(Transaction))
        assert before
        result = rebuild(session, get_settings())  # reads the original from the bucket
        after = session.scalar(select(func.count()).select_from(Transaction))
        assert after == before
        assert result is not None
    assert not (isolated_env / "raw").exists()


def test_a_staged_upload_survives_a_restart(
    client: TestClient, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = (SYNTHETIC / "otsar_transactions.xls").read_bytes()
    up = client.post("/api/imports", files=[("files", ("otsar_transactions.xls", data))])
    imp_id = up.json()[0]["staged"]["id"]
    fresh = restart(monkeypatch, tmp_path)  # the staged file's bytes are in the bucket
    assert client.get(f"/api/imports/{imp_id}").status_code == 200
    assert client.post(f"/api/imports/{imp_id}/commit", json={}).status_code == 200
    assert not (fresh / "raw").exists()


def test_a_maya_price_file_preview_and_commit_through_the_bucket(
    client: TestClient, bucket: FakeBucket
) -> None:
    add_fund(client)
    resp = client.post("/api/imports", files=[("files", ("prices.csv", PRICES))])
    key = resp.json()[0]["prices"]["key"]
    assert f"raw/{key}.csv" in bucket.names("raw/")
    done = client.post(f"/api/imports/prices/{key}/commit")
    assert done.status_code == 200, done.text
    assert client.post(f"/api/imports/prices/{'0' * 64}/commit").status_code == 404


def test_a_track_file_waits_in_the_bucket_between_preview_and_commit(
    client: TestClient, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    resp = client.post("/api/imports", files=[("files", ("tracks.csv", PENSIA))])
    key = resp.json()[0]["tracks"]["key"]
    assert bucket.names("staging/") == [f"staging/{key}.tracks"]
    fresh = restart(monkeypatch, tmp_path)  # a new instance: no track_uploads directory
    done = client.post(f"/api/imports/tracks/{key}/commit")
    assert done.status_code == 200, done.text
    assert bucket.names("staging/") == []  # dropped once committed
    assert not (fresh / pt.STAGING_DIR).exists()
    with database(client).sessions() as session:
        assert session.scalar(select(func.count()).select_from(PensionTrackMonth))


def test_old_staged_files_are_dropped_after_a_day(bucket: FakeBucket) -> None:
    settings = get_settings()
    first = pt.stage(settings, b"first", now=1_000.0)
    bucket.clock = lambda: 1_000.0
    bucket.blob(f"staging/{first}.tracks").upload_from_string(b"first")
    second = pt.stage(settings, b"second", now=1_000.0 + storage.STAGING_MAX_AGE + 5)
    assert bucket.names("staging/") == [f"staging/{second}.tracks"]
    with pytest.raises(FileNotFoundError):
        pt.staged(settings, first)
    assert pt.staged(settings, second) == b"second"
    pt.unstage(settings, second)
    pt.unstage(settings, second)  # gone already: fine
    with pytest.raises(FileNotFoundError):
        pt.staged(settings, "not-a-key")


def test_a_fetched_report_is_kept_in_the_bucket(
    client: TestClient,
    bucket: FakeBucket,
    monkeypatch: pytest.MonkeyPatch,
    isolated_env: Path,
    tmp_path: Path,
) -> None:
    from tik.api.routes import fetches

    # `save_fetched` is what a fetch (the app's job and the CLI) calls.
    assert storage.save_fetched(get_settings(), "ibkr-flex-x.xml", b"<x/>") is None
    assert bucket.names("fetched/") == ["fetched/ibkr-flex-x.xml"]
    assert not (isolated_env / "fetched").exists()
    # Names can't escape their prefix.
    storage.save_fetched(get_settings(), "../unreadable/evil", b"x")
    assert bucket.names("unreadable/") == [] and "fetched/evil" in set(bucket.names("fetched/"))
    # The job's staging step uses it and still stages the report like an upload.
    name, data = "kraken-spot-ledgers-2025-01-01-2025-06-30.csv", ms.kraken_csv().encode()
    db = database(client)
    restart(monkeypatch, tmp_path)
    portfolio_id = client.get("/api/portfolios").json()[0]["id"]
    import_id = fetches._stage(db, get_settings(), portfolio_id, name, data, "kraken")
    assert import_id is not None
    assert bucket.names("fetched/")[-1] == f"fetched/{name}"
    with db.sessions() as session:
        assert session.get_one(Import, import_id).status.value == "staged"
    assert not (get_settings().data_dir / "fetched").exists()


def test_a_scratch_file_is_a_real_file() -> None:
    path = storage.scratch_file("a/b.csv", b"1,2")
    assert path.read_bytes() == b"1,2" and path.name == "b.csv"


def test_local_mode_writes_where_it_always_did(isolated_env: Path) -> None:
    settings = get_settings()
    assert settings.raw_bucket is None
    path = storage.save_fetched(settings, "x.csv", b"1")
    assert path == isolated_env / "fetched" / "x.csv" and path.read_bytes() == b"1"
    key = pt.stage(settings, b"tracks")
    assert (isolated_env / pt.STAGING_DIR / f"{key}.tracks").read_bytes() == b"tracks"
    pt.unstage(settings, key)
    assert not (isolated_env / pt.STAGING_DIR / f"{key}.tracks").exists()


def test_hosted_cli_fetch_removes_its_scratch_copy(
    bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.cli import main

    seen: list[Path] = []

    def fake_run(paths: list[Path], *args: object) -> int:
        assert paths[0].read_bytes() == b"<x/>"
        seen.append(paths[0])
        return 1

    monkeypatch.setattr(
        "tik.ingest.fetch.fetch_report", lambda source, say: ("ibkr-flex-x.xml", b"<x/>")
    )
    monkeypatch.setattr("tik.ingest.cli_import.run", fake_run)
    assert main(["fetch", "ibkr", "--portfolio", "P"]) == 0
    assert bucket.names("fetched/") == ["fetched/ibkr-flex-x.xml"]
    assert seen and not seen[0].parent.exists()
