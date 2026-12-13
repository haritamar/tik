"""Files tik can't read (old#142): hosted they go under `unreadable/` (a bucket rule deletes them
after 30 days), the user may decline once, and settling the error deletes the file; locally
they stay in the raw store for good. Invented bytes only."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tik.api.main import create_app
from tik.cli import main
from tik.config import get_settings
from tik.db.enums import Role
from tik.db.models import ErrorLog
from tik.ingest.raw_store import sha256_hex

from ..fake_storage import FakeBucket
from .test_access import as_user
from .test_routes import database, error
from .uploads import settle_one

BAD = b"this is not a report, invented bytes 1"
OTHER = b"this is not a report, invented bytes 2"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def send(client: TestClient, data: bytes = BAD) -> dict[str, object]:
    resp = client.post("/api/imports", files=[("files", ("x.csv", data, "text/csv"))])
    assert resp.status_code == 201, resp.text
    result: dict[str, object] = settle_one(client, resp.json()[0])["error"]
    return result


def rows(client: TestClient) -> list[ErrorLog]:
    with database(client).sessions() as session:
        found = list(session.query(ErrorLog).order_by(ErrorLog.id))
        session.expunge_all()
        return found


def test_hosted_a_file_tik_cant_read_goes_under_unreadable(
    client: TestClient, bucket: FakeBucket
) -> None:
    err = send(client)
    sha = sha256_hex(BAD)
    assert bucket.names() == [f"unreadable/{sha}.csv"]  # nothing under raw/
    (row,) = rows(client)
    assert row.file_sha256 == sha
    assert err["details"] == {"error_id": row.id, "kept_days": 30}


def test_hosted_declining_deletes_the_file_and_forgets_it(
    client: TestClient, bucket: FakeBucket
) -> None:
    details: dict[str, int] = send(client)["details"]  # type: ignore[assignment]
    assert client.delete(f"/api/errors/{details['error_id']}/file").status_code == 204
    assert bucket.names() == []
    assert rows(client)[0].file_sha256 is None
    # Sending the same file again is not asked about and is not kept.
    again = send(client)
    assert again["details"] == {} and bucket.names() == []


def test_declining_keeps_a_file_another_error_still_points_at(
    client: TestClient, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    first: dict[str, int] = send(client)["details"]  # type: ignore[assignment]
    pid = client.get("/api/portfolios").json()[0]["id"]
    as_user(client, monkeypatch, "noa@example.com", {pid: Role.MANAGE})
    send(client)
    as_user(client, monkeypatch, "dana@example.com", {pid: Role.MANAGE})  # not the owner
    error(client.delete(f"/api/errors/{first['error_id']}/file"), 404, "error_not_found")
    assert len(bucket.names()) == 1


def test_declining_refuses_other_users_missing_and_local(
    client: TestClient, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    details: dict[str, int] = send(client)["details"]  # type: ignore[assignment]
    pid = client.get("/api/portfolios").json()[0]["id"]
    as_user(client, monkeypatch, "noa@example.com", {pid: Role.MANAGE})
    error(client.delete(f"/api/errors/{details['error_id']}/file"), 404, "error_not_found")
    error(client.delete("/api/errors/999/file"), 404, "error_not_found")
    assert len(bucket.names()) == 1


def test_a_second_user_declining_leaves_the_first_users_file(
    client: TestClient, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    send(client)
    pid = client.get("/api/portfolios").json()[0]["id"]
    as_user(client, monkeypatch, "noa@example.com", {pid: Role.MANAGE})
    second: dict[str, int] = send(client)["details"]  # type: ignore[assignment]
    assert client.delete(f"/api/errors/{second['error_id']}/file").status_code == 204
    assert len(bucket.names()) == 1  # the first user's error still needs it


@pytest.mark.parametrize(
    "command", [["done", "E1", "--pr", "5", "-y"], ["wontfix", "E1", "--reason", "no", "-y"]]
)
def test_hosted_settling_the_error_deletes_the_file(
    client: TestClient, bucket: FakeBucket, command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    send(client)
    send(client, OTHER)
    assert len(bucket.names()) == 2
    assert main(["feedback", *command]) == 0
    assert bucket.names() == [f"unreadable/{sha256_hex(OTHER)}.csv"]
    assert "deleted 1 kept file" in capsys.readouterr().out
    assert main(["feedback", "file", "E1"]) == 1
    assert "expired after 30 days" in capsys.readouterr().out


def test_hosted_file_command_finds_the_kept_file(
    client: TestClient, bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    send(client)
    assert main(["feedback", "file", "E1"]) == 0
    assert capsys.readouterr().out.strip() == f"fake://test-bucket/unreadable/{sha256_hex(BAD)}.csv"


def test_hosted_file_command_says_the_user_declined(
    client: TestClient, bucket: FakeBucket, capsys: pytest.CaptureFixture[str]
) -> None:
    details: dict[str, int] = send(client)["details"]  # type: ignore[assignment]
    client.delete(f"/api/errors/{details['error_id']}/file")
    assert main(["feedback", "file", "E1"]) == 1
    assert "declined" in capsys.readouterr().out


def test_locally_the_file_stays_in_the_raw_store_with_no_question(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    err = send(client)
    assert err["details"] == {}
    kept = get_settings().raw_store / f"{sha256_hex(BAD)}.csv"
    assert kept.is_file()
    error(client.delete("/api/errors/1/file"), 404, "error_not_found")
    assert main(["feedback", "done", "E1", "--pr", "5", "-y"]) == 0
    assert kept.is_file() and "deleted" not in capsys.readouterr().out
    assert isinstance(kept, Path)


def test_hosted_a_fetched_report_tik_cant_read_goes_under_unreadable(
    client: TestClient, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    junk = b"a,b\n1,2\nfetched invented bytes\n"
    env = tmp_path / "keys.env"  # invented keys: `.env` is never read
    env.write_text("IBKR_FLEX_TOKEN=invented\nIBKR_FLEX_QUERY_ID=invented\n")
    monkeypatch.setattr("tik.ingest.fetch.ENV_FILE", env)
    for name in ("IBKR_FLEX_TOKEN", "IBKR_FLEX_QUERY_ID"):
        monkeypatch.delenv(name, raising=False)

    def fetch(source: str, say: object = print, keys: object = None) -> tuple[str, bytes]:
        return "junk.csv", junk

    monkeypatch.setattr("tik.api.routes.fetches.fetch_report", fetch)
    started = client.post("/api/imports/fetch/ibkr")
    job = client.get(f"/api/marketdata/jobs/{started.json()['id']}").json()
    assert job["error_code"] == "stage_failed"
    assert bucket.names("unreadable/") == [f"unreadable/{sha256_hex(junk)}.csv"]
    assert bucket.names("raw/") == []


def test_a_bucket_error_while_checking_a_declined_file_doesnt_break_the_answer(
    client: TestClient, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    details: dict[str, int] = send(client)["details"]  # type: ignore[assignment]
    client.delete(f"/api/errors/{details['error_id']}/file")

    def boom(*args: object, **kwargs: object) -> bool:
        raise OSError("bucket down")

    monkeypatch.setattr("tik.api.previews.release_file", boom)
    again = send(client)  # declined before: the release runs and fails
    assert again["code"] == "unrecognized_file" and again["details"] == {}


def test_a_missing_error_row_after_recording_gives_no_question(
    client: TestClient, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.api.previews.record_error", lambda *a, **k: 99999)
    err = send(client)
    assert err["code"] == "unrecognized_file" and err["details"] == {}


def test_a_failed_delete_while_settling_is_named_and_the_summary_still_prints(
    client: TestClient,
    bucket: FakeBucket,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    send(client)
    send(client, OTHER)

    def release(session: object, store: object, row: ErrorLog, **kw: object) -> bool:
        if row.id == 1:
            raise OSError("bucket down")
        return True

    monkeypatch.setattr("tik.errorlog.release_file", release)
    assert main(["feedback", "done", "E1", "E2", "--pr", "5", "-y"]) == 0
    out = capsys.readouterr().out
    assert "couldn't delete the kept file of E1 (OSError)" in out
    assert "deleted 1 kept file(s)" in out
