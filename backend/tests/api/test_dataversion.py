"""The data version: a token that changes with a write from any connection."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from tik.api.main import create_app
from tik.api.routes.dataversion import version_of
from tik.config import get_settings


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


@pytest.mark.sqlite_only
def test_the_token_changes_after_a_write_from_another_connection(client: TestClient) -> None:
    first = client.get("/api/data-version")
    assert first.status_code == 200
    assert client.get("/api/data-version").json() == first.json()  # reading changes nothing
    path = get_settings().data_dir / "tik.db"
    other = sqlite3.connect(path)  # not the app's: like the CLI
    other.execute("INSERT INTO portfolios (name, locale) VALUES ('Out of band', 'he')")
    other.commit()
    other.close()
    changed = client.get("/api/data-version").json()
    assert changed != first.json()
    assert client.get("/api/data-version").json() == changed


def test_other_backends_and_missing_files_have_a_token() -> None:
    assert version_of("postgresql://u@h/db") == "static"
    assert version_of("sqlite:///:memory:") == "static"
    assert version_of("sqlite:////nonexistent/tik.db") == "-:-:-"


def test_an_update_in_the_same_tick_and_size_still_changes_the_token(
    tmp_path: os.PathLike[str],
) -> None:
    """A file system with coarse times (HFS+, exFAT) can give two commits one mtime; an update
    keeps the size. SQLite's file change counter still moves."""
    path = os.path.join(tmp_path, "t.db")
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute("CREATE TABLE t (v TEXT)")
    db.execute("INSERT INTO t VALUES ('a')")
    db.commit()
    url = f"sqlite:///{path}"
    before, stat = version_of(url), os.stat(path)
    db.execute("UPDATE t SET v = 'b'")
    db.commit()
    db.close()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))  # the same tick
    assert os.stat(path).st_size == stat.st_size
    assert version_of(url) != before
