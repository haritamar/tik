from pathlib import Path

from fastapi.testclient import TestClient

from tik import __version__
from tik.api.main import create_app


def test_health() -> None:
    client = TestClient(create_app())
    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body.keys() == {"status", "version", "commit"}
    assert body["status"] == "ok" and body["version"] == __version__


def test_serves_static_frontend(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html>tik</html>", encoding="utf-8")
    client = TestClient(create_app(static_dir=tmp_path))
    assert client.get("/").text == "<html>tik</html>"
    assert client.get("/api/health").status_code == 200


def test_missing_static_dir_is_ignored(tmp_path: Path) -> None:
    client = TestClient(create_app(static_dir=tmp_path / "nope"))
    assert client.get("/").status_code == 404
