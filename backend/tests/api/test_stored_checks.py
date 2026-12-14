"""The Data checks, stored like the figures (old#557): the same key, stamps and invalidation as
`tests/api/test_figures_cache.py` checks for the analytics; a stored response is the same bytes as
a fresh one; the badge's counts come from the same checks the Data page lists; the rebuild notes
(they read the raw file store) are never stored.

On SQLite the cache is off, so these tests turn it on with a controlled token, as
`test_figures_cache.py` does; on Postgres too (the real counter is covered there and by the tests
marked `stored_figures`, which check every Data check against a fresh computation)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.api import figures_cache, warming
from tik.api.analytics_schemas import (
    AccountHealthOut,
    ArrivalOut,
    CashPairOut,
    ClosedOut,
    KindQuestionOut,
    OpenCountsOut,
    PairOut,
    QuietOut,
    SplitQuestionOut,
    SplitsOut,
    TrackLinkOut,
    TransfersOut,
    UnmatchedOut,
)
from tik.api.main import create_app
from tik.api.routes import datahealth
from tik.db.enums import SecurityKind
from tik.db.models import Account, AnalyticsCache
from tik.ingest import same_fund

from .test_analytics import build
from .test_routes import database

# endpoint (as stored, after "health/") -> URL
CHECKS = {
    "accounts": "/api/health/accounts",
    "prices": "/api/health/prices",
    "missing": "/api/health/missing",
    "funds": "/api/health/funds",
    "same-funds": "/api/health/same-funds",
    "kinds": "/api/health/kinds",
    "track-files": "/api/health/track-files",
    "quiet": "/api/health/quiet",
    "quiet-confirmed": "/api/health/quiet/confirmed",
    "splits": "/api/health/splits",
    "transfers": "/api/health/transfers",
    "tracks": "/api/health/tracks",
    "closed": "/api/health/closed",
    "open-counts": "/api/health/open-counts",
}
# The functions that compute each (patched to count): the open counts compute through the others.
COMPUTE = {
    "accounts": "_accounts", "prices": "_prices", "missing": "_missing",
    "funds": "_funds", "track-files": "_track_files",
    "quiet": "_quiet", "quiet-confirmed": "confirmed_quiet", "splits": "_splits",
    "kinds": "kind_questions",
    "transfers": "_transfers", "tracks": "_tracks", "closed": "_closed",
    "open-counts": "count_open",
}  # fmt: skip
PAUSED: list[bool] = [False]


@dataclass
class Cache:
    version: int = 1
    counts: Counter[str] = field(default_factory=Counter)

    def bump(self) -> None:
        self.version += 1


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def _counting(state: Cache, name: str, original: Callable[..., Any]) -> Callable[..., Any]:
    def counting(*a: Any, **k: Any) -> Any:
        if not PAUSED[0]:
            state.counts[name] += 1
        return original(*a, **k)

    return counting


@pytest.fixture
def cache(monkeypatch: pytest.MonkeyPatch) -> Cache:
    state = Cache()
    monkeypatch.setattr(figures_cache, "token", lambda session: f"test:{state.version}")
    monkeypatch.setattr("tik.api.main._warm_after_change", lambda app, p: None)  # requests only
    for name, fn in COMPUTE.items():
        monkeypatch.setattr(datahealth, fn, _counting(state, name, getattr(datahealth, fn)))
    monkeypatch.setattr(same_fund, "asked", _counting(state, "same-funds", same_fund.asked))
    return state


@pytest.fixture
def accounts(client: TestClient) -> tuple[Account, Account]:
    return build(client, "10/07/2025")  # a quiet period to ask about


def get(client: TestClient, name: str) -> bytes:
    resp = client.get(CHECKS[name])
    assert resp.status_code == 200, resp.text
    return resp.content


def fresh(client: TestClient, name: str) -> bytes:
    PAUSED[0] = True
    try:
        with mock.patch.object(figures_cache, "token", lambda session: None):
            return get(client, name)
    finally:
        PAUSED[0] = False


def stored(client: TestClient) -> list[AnalyticsCache]:
    with database(client).sessions() as session:
        found = list(session.scalars(select(AnalyticsCache).order_by(AnalyticsCache.id)))
        session.expunge_all()
        return found


def test_each_check_is_stored_served_without_computing_and_the_same_bytes(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    assert get(client, "quiet") != b"[]"
    for name in CHECKS:
        if name == "open-counts":
            continue  # below, once its parts are stored
        first = get(client, name)
        computed = cache.counts[name]
        second = get(client, name)
        assert cache.counts[name] == computed, name  # a hit: no computing
        assert second == first, name
        assert fresh(client, name) == first, name
    cache.counts.clear()
    for name in CHECKS:
        get(client, name)
    assert cache.counts == Counter(**{"open-counts": 1})  # every part was stored
    get(client, "open-counts")
    assert cache.counts == Counter(**{"open-counts": 1})
    assert fresh(client, "open-counts") == get(client, "open-counts")
    assert {r.endpoint for r in stored(client)} == {f"health/{n}" for n in CHECKS}
    (same,) = [r for r in stored(client) if r.endpoint == "health/same-funds"]
    assert same.params == '{"is_admin": true}'  # what the answer depends on about the user


def test_a_first_request_computes_once_and_a_second_not_at_all(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    for name in CHECKS:
        if name == "open-counts":
            continue
        get(client, name)
        get(client, name)
        assert cache.counts[name] == 1, name


def test_the_badge_counts_are_one_request_served_from_the_table_after_the_first(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    first = client.get(CHECKS["open-counts"]).json()
    counted = ("open-counts", "quiet", "transfers", "accounts", "tracks", "closed", "splits",
               "same-funds", "kinds")  # fmt: skip
    assert cache.counts == Counter(dict.fromkeys(counted, 1))
    assert client.get(CHECKS["open-counts"]).json() == first
    assert cache.counts["open-counts"] == 1  # nothing changed: from the table
    # The counts agree with the lists the Data page shows.
    lists = {n: client.get(CHECKS[n]).json() for n in CHECKS}
    transfers = lists["transfers"]
    outflows = {
        x["out_id"] for k in ("pairs", "cash_pairs", "arrivals", "unmatched") for x in transfers[k]
    }
    assert first == {
        "questions": len(lists["quiet"]) + len(lists["splits"]["questions"]) + len(outflows)
        + sum(t["open"] for t in lists["tracks"]) + sum(c["open"] for c in lists["closed"])
        + len(lists["same-funds"]) + sum(k["answer"] is None for k in lists["kinds"]),
        "held_files": sum(h["held_imports"] for h in lists["accounts"]),
        "stale": sum(h["stale"] and not h["held_imports"] for h in lists["accounts"]),
    }  # fmt: skip
    assert first["questions"] >= 1 and first["stale"] >= 1  # the quiet period, a late report


def test_after_an_answer_the_checks_are_computed_again_and_equal_a_fresh_computation(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    before = {n: get(client, n) for n in CHECKS}
    (quiet,) = client.get(CHECKS["quiet"]).json()
    body = {"account_id": quiet["account_id"], "start": quiet["start"], "end": quiet["end"]}
    assert client.post("/api/health/quiet", json=body).status_code == 204
    assert get(client, "quiet") == before["quiet"]  # the version hasn't moved: still served
    cache.bump()  # the write is committed: the counter moves
    cache.counts.clear()
    for name in CHECKS:
        now = get(client, name)
        assert now == fresh(client, name), name
    assert cache.counts["quiet"] == 1 and cache.counts["open-counts"] == 1
    assert get(client, "quiet") == b"[]"
    assert get(client, "quiet-confirmed") != before["quiet-confirmed"]
    # The quiet period is answered; the arrival it uncovered is asked instead.
    assert len(client.get(CHECKS["transfers"]).json()["arrivals"]) == 1
    unknown = len(client.get(CHECKS["kinds"]).json())  # the books' invented numbers
    assert client.get(CHECKS["open-counts"]).json()["questions"] == 1 + unknown


def test_the_rebuild_notes_are_never_stored(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    for _ in range(2):
        assert client.get("/api/health/rebuild").status_code == 200
    assert not [r for r in stored(client) if "rebuild" in r.endpoint]


def test_one_portfolio_never_gets_the_checks_of_another(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    mine = get(client, "quiet")
    first = client.get("/api/portfolios").json()[0]["id"]
    other = client.post("/api/portfolios", json={"name": "Other"}).json()["id"]
    headers = {"X-Tik-Portfolio": str(other)}
    for name in CHECKS:
        resp = client.get(CHECKS[name], headers=headers)
        assert resp.status_code == 200, (name, resp.text)
    assert client.get(CHECKS["quiet"], headers=headers).json() == []
    assert client.get(CHECKS["open-counts"], headers=headers).json() == {
        "questions": 0, "held_files": 0, "stale": 0,
    }  # fmt: skip
    assert client.get(CHECKS["quiet"], headers={"X-Tik-Portfolio": str(first)}).content == mine


def test_warm_stores_the_badge_counts_for_an_admin_and_anyone_else(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    warming.warm(database(client))
    found = {(r.endpoint, r.params) for r in stored(client)}
    assert ("health/open-counts", '{"is_admin": true}') in found
    assert ("health/open-counts", '{"is_admin": false}') in found
    assert ("health/same-funds", '{"is_admin": false}') in found
    assert not [e for e, _ in found if "rebuild" in e]
    cache.counts.clear()
    for name in CHECKS:
        get(client, name)
    assert sum(cache.counts.values()) == 0  # the first visit after the warm: all from the table


def _account_health(held: int, stale: bool) -> AccountHealthOut:
    return AccountHealthOut.model_construct(held_imports=held, stale=stale)


def test_count_open_counts_each_transfer_out_once_and_held_files_apart() -> None:
    def pair(out_id: int) -> PairOut:
        return PairOut.model_construct(out_id=out_id)

    transfers = TransfersOut.model_construct(
        pairs=[pair(1), pair(1)],
        cash_pairs=[CashPairOut.model_construct(out_id=4)],
        arrivals=[ArrivalOut.model_construct(out_id=i) for i in (1, 2, 2)],
        unmatched=[UnmatchedOut.model_construct(out_id=3)],
        answered=[],
    )
    none = TransfersOut(pairs=[], cash_pairs=[], arrivals=[], unmatched=[], answered=[])
    splits = SplitsOut(questions=[], answered=[])
    quiet = [QuietOut.model_construct(), QuietOut.model_construct()]
    health = [_account_health(2, True), _account_health(0, True), _account_health(1, False)]
    counts = datahealth.count_open(quiet, transfers, health, [], [], splits, [], [])
    # Two quiet periods and four transfers out (1 to 4); a held account's lateness is held.
    assert counts == OpenCountsOut(questions=6, held_files=3, stale=1)
    tracks = [TrackLinkOut.model_construct(open=o) for o in (True, False, True)]
    closed = [ClosedOut.model_construct(open=o) for o in (True, False)]
    two_splits = SplitsOut.model_construct(
        questions=[SplitQuestionOut.model_construct(), SplitQuestionOut.model_construct()]
    )
    same = [mock.sentinel.pair]
    kinds = [KindQuestionOut.model_construct(answer=a) for a in (None, None, SecurityKind.BOND)]
    counts = datahealth.count_open([], none, [], tracks, closed, two_splits, same, kinds)  # type: ignore[arg-type]
    assert counts == OpenCountsOut(questions=2 + 1 + 2 + 1 + 2, held_files=0, stale=0)
