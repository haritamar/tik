"""Shared fixtures: a migrated database in the test's own data directory."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy.orm import Session

from tik.config import Settings, get_settings
from tik.db.migrate import migrate
from tik.db.session import open_database


@pytest.fixture
def settings() -> Settings:
    s = get_settings()
    migrate(s)
    return s


@pytest.fixture
def session(settings: Settings) -> Iterator[Session]:
    db = open_database(settings)
    with db.sessions() as s:
        yield s
    db.close()


@pytest.fixture(autouse=True)
def no_risk_free_rates(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The other sources' tests list every request of a refresh: leave this source out of them."""
    if request.module.__name__.endswith("test_risk_free"):
        return
    monkeypatch.setattr("tik.marketdata.refresh.refresh_risk_free", lambda *args: None)
