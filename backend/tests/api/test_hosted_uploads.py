"""Hosted uploads (old#147): a file over the direct cap goes to the bucket through a signed URL
(Cloud Storage and Google's credentials are fakes: no network) and is read back by
`/imports/from-staging`, handled exactly like a file sent in the request."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tik.api import main as api_main  # noqa: F401  (the app module, imported by create_app)
from tik.api.main import create_app
from tik.api.routes import imports

from ..fake_gcs import FakeBucket
from .test_imports import error, staged
from .test_track_files import PENSIA

SYNTHETIC = Path(__file__).parents[1] / "synthetic"
OTSAR = (SYNTHETIC / "otsar_transactions.xls").read_bytes()


@pytest.fixture
def client(bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    import google.auth
    import google.auth.transport.requests

    fake = SimpleNamespace(
        token="tok", service_account_email="tik-run@example.iam", refresh=lambda request: None
    )
    monkeypatch.setattr(google.auth, "default", lambda *a, **k: (fake, "proj"))
    monkeypatch.setattr(google.auth.transport.requests, "Request", lambda: object())
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def user_id(client: TestClient) -> int:
    me: dict[str, Any] = client.get("/api/me").json()
    return int(me["id"])


def put(bucket: FakeBucket, name: str, data: bytes) -> None:
    bucket.blob(name).upload_from_string(data)


def own_object(client: TestClient) -> str:
    return f"staging/{user_id(client)}/{uuid.uuid4().hex}"


def test_me_tells_the_direct_cap_hosted_and_not_locally(client: TestClient) -> None:
    assert client.get("/api/me").json()["direct_upload_max_bytes"] == 30 * 1024 * 1024


def test_the_signed_url_is_for_a_fresh_object_of_the_user(
    client: TestClient, bucket: FakeBucket
) -> None:
    resp = client.post("/api/imports/upload-url", json={"file_name": "t.csv", "size": 53_000_000})
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["object"].startswith(f"staging/{user_id(client)}/")
    assert out["url"].startswith("https://storage.example/test-bucket/staging/")
    assert out["content_type"] == "application/octet-stream" and out["expires_in_seconds"] == 900
    (call,) = bucket.signed
    assert call["version"] == "v4" and call["method"] == "PUT"
    assert call["content_type"] == "application/octet-stream"
    assert call["service_account_email"] == "tik-run@example.iam" and call["access_token"] == "tok"
    assert call["expiration"].total_seconds() == 900
    limit = {"x-goog-content-length-range": f"0,{100 * 1024 * 1024}"}
    assert call["headers"] == limit and out["headers"] == limit
    again = client.post("/api/imports/upload-url", json={"file_name": "t.csv", "size": 1}).json()
    assert again["object"] != out["object"]


def test_the_signed_url_refuses_what_no_kind_of_file_may_be(client: TestClient) -> None:
    error(
        client.post(
            "/api/imports/upload-url", json={"file_name": "t.csv", "size": 100 * 1024 * 1024 + 1}
        ),
        413,
        "track_file_too_large",
    )
    assert (
        client.post("/api/imports/upload-url", json={"file_name": "t.csv", "size": 0}).status_code
        == 422
    )


def test_from_staging_handles_the_file_like_an_upload_and_deletes_it(
    client: TestClient, bucket: FakeBucket
) -> None:
    name = own_object(client)
    put(bucket, name, OTSAR)
    resp = client.post(
        "/api/imports/from-staging",
        json={"object": name, "file_name": "otsar_transactions.xls", "modified": 1_700_000_000_000},
    )
    assert resp.status_code == 201, resp.text
    assert staged(resp.json())["file_name"] == "otsar_transactions.xls"
    assert not bucket.blob(name).exists()
    # A second time: it is gone.
    error(
        client.post("/api/imports/from-staging", json={"object": name, "file_name": "x.xls"}),
        404,
        "upload_not_found",
    )


def test_from_staging_reads_a_track_file(client: TestClient, bucket: FakeBucket) -> None:
    name = own_object(client)
    put(bucket, name, PENSIA)
    out = client.post(
        "/api/imports/from-staging", json={"object": name, "file_name": "tracks.csv"}
    ).json()
    assert out["kind"] == "tracks" and out["tracks"]["rows"] > 0


def test_another_users_object_or_a_made_up_name_is_not_found(
    client: TestClient, bucket: FakeBucket
) -> None:
    others = [
        f"staging/{user_id(client) + 1}/{uuid.uuid4().hex}",
        f"staging/{uuid.uuid4().hex}",  # a track file's staging key
        f"raw/{uuid.uuid4().hex}",
        f"staging/{user_id(client)}/../{uuid.uuid4().hex}",
        f"staging/{user_id(client)}/notahex",
    ]
    for name in others:
        put(bucket, name, OTSAR)
        error(
            client.post("/api/imports/from-staging", json={"object": name, "file_name": "a.xls"}),
            404,
            "upload_not_found",
        )
        assert bucket.blob(name).exists()  # untouched
    missing = own_object(client)
    error(
        client.post("/api/imports/from-staging", json={"object": missing, "file_name": "a.xls"}),
        404,
        "upload_not_found",
    )


def test_an_empty_object_is_an_empty_file_not_a_crash(
    client: TestClient, bucket: FakeBucket
) -> None:
    name = own_object(client)
    put(bucket, name, b"")
    resp = client.post("/api/imports/from-staging", json={"object": name, "file_name": "e.csv"})
    assert resp.status_code == 201 and resp.json()["error"] is None  # queued
    assert not bucket.blob(name).exists()
    failed = client.get(f"/api/imports/{resp.json()['staged']['id']}").json()
    assert failed["status"] == "failed" and failed["error"]["code"] == "unrecognized_file"


def test_a_file_over_its_limit_is_that_files_error(
    client: TestClient, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(imports, "MAX_FILE_BYTES", 10)
    name = own_object(client)
    put(bucket, name, b"x" * 11)
    out = client.post(
        "/api/imports/from-staging", json={"object": name, "file_name": "big.csv"}
    ).json()
    assert out["error"]["code"] == "file_too_large"
    assert not bucket.blob(name).exists()

    monkeypatch.setattr(imports, "MAX_TRACK_FILE_BYTES", len(PENSIA) - 1)
    name = own_object(client)
    put(bucket, name, PENSIA)
    out = client.post(
        "/api/imports/from-staging", json={"object": name, "file_name": "t.csv"}
    ).json()
    assert out["error"]["code"] == "track_file_too_large"


def test_a_direct_upload_over_the_cap_is_refused_and_one_per_request_still_works(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.config.DIRECT_UPLOAD_MAX_BYTES", len(OTSAR) - 1)
    resp = client.post("/api/imports", files=[("files", ("otsar_transactions.xls", OTSAR))])
    (out,) = resp.json()
    assert out["error"]["code"] == "direct_upload_too_large"
    ok = client.post("/api/imports", files=[("files", ("a.csv", b"x"))])
    assert ok.status_code == 201 and ok.json()[0]["error"] is None  # queued


def test_locally_both_routes_say_so_and_there_is_no_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TIK_RAW_BUCKET", raising=False)
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        assert c.get("/api/me").json()["direct_upload_max_bytes"] is None
        error(
            c.post("/api/imports/upload-url", json={"file_name": "a", "size": 1}),
            409,
            "uploads_direct",
        )
        error(
            c.post("/api/imports/from-staging", json={"object": "staging/1/a", "file_name": "a"}),
            409,
            "uploads_direct",
        )
