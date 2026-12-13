"""Fetching Kraken / Interactive Brokers from the app: a background job that stages the
report like an upload, never commits, and says what is wrong when it can't. No network: the
fetch itself is replaced."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from tik.api.main import create_app
from tik.config import get_settings
from tik.db.enums import Institution, JobKind, JobStatus
from tik.db.models import Import, Job, Transaction
from tik.ingest import ibkr_api, kraken_api
from tik.ingest.fetch import (
    KEY_NAMES,
    FetchError,
    MissingKeysError,
    fetch_report,
    fetchable,
    was_fetched,
)

from ..synthetic import make_synthetic as ms
from .test_routes import database, error
from .uploads import settle_one

REPORT = ms.ibkr_flex_xml()
NAME = ibkr_api.file_name(REPORT)


KRAKEN_FIRST = "kraken-spot-ledgers-2025-01-01-2025-06-30.csv"
KRAKEN_LATER = "kraken-spot-ledgers-2025-01-01-2025-07-15.csv"
KRAKEN_ALL = ms.kraken_csv().encode()
KRAKEN_LESS = ms.kraken_csv(ms.KRAKEN_ROWS[:-1]).encode()


@pytest.fixture(autouse=True)
def no_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No keys on the machine unless a test sets them; `.env` is never read."""
    monkeypatch.setattr("tik.ingest.fetch.ENV_FILE", tmp_path / "no.env")
    for names in KEY_NAMES.values():
        for name in names:
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def prime(client: TestClient, source: str, **headers: str) -> int:
    """Import a report flagged as fetched into a new account: the only kind that may fetch."""
    name, data = (KRAKEN_FIRST, KRAKEN_LESS) if source == "kraken" else (NAME, REPORT)
    up = client.post("/api/imports", files=[("files", (name, data))], headers=headers)
    imp = settle_one(client, up.json()[0], headers)["staged"]
    done = client.post(f"/api/imports/{imp['id']}/commit", json={}, headers=headers)
    assert done.status_code == 200, done.text
    with database(client).sessions() as session:  # as if a fetch had staged it
        row = session.get_one(Import, imp["id"])
        row.summary_json = {**(row.summary_json or {}), "fetched": source}
        session.commit()
    return int(imp["account_id"])


def fake_fetch(monkeypatch: pytest.MonkeyPatch, result: tuple[str, bytes] | Exception) -> list[str]:
    calls: list[str] = []

    def fetch(
        source: str, say: Callable[[str], None] = print, keys: dict[str, str] | None = None
    ) -> tuple[str, bytes]:
        calls.append(source)
        say("fetching...")
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr("tik.api.routes.fetches.fetch_report", fetch)
    return calls


def run(client: TestClient, source: str = "ibkr", **headers: str) -> dict[str, Any]:
    started = client.post(f"/api/imports/fetch/{source}", headers=headers)
    assert started.status_code == 202, started.text
    # TestClient runs background tasks before it returns.
    job = client.get(f"/api/marketdata/jobs/{started.json()['id']}", headers=headers)
    out: dict[str, Any] = job.json()
    return out


@pytest.mark.postgres
def test_a_fetch_stages_the_report_and_commits_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    prime(client, "kraken")
    with database(client).sessions() as session:
        before = session.scalar(select(func.count()).select_from(Transaction))
    calls = fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    started = client.post("/api/imports/fetch/kraken")
    assert started.status_code == 202
    assert (started.json()["kind"], started.json()["status"]) == ("fetch_kraken", "pending")
    job = client.get(f"/api/marketdata/jobs/{started.json()['id']}").json()
    assert (job["status"], job["error"], job["lines"]) == ("succeeded", None, ["fetching..."])
    assert calls == ["kraken"] and job["import_id"] is not None
    imp = client.get(f"/api/imports/{job['import_id']}").json()
    assert imp["status"] == "staged" and imp["file_name"] == KRAKEN_LATER
    assert imp["preview"]["diff"]["added"] == 1  # the usual preview, to confirm
    assert [i["id"] for i in client.get("/api/imports?status=staged").json()] == [imp["id"]]
    saved = get_settings().data_dir / "fetched" / KRAKEN_LATER
    assert saved.read_bytes() == KRAKEN_ALL  # beside what `tik fetch` writes
    with database(client).sessions() as session:
        assert session.scalar(select(func.count()).select_from(Transaction)) == before

    # Fetched again before it is saved: the copy waiting stays, and the job points to it.
    waiting = run(client, "kraken")
    assert (waiting["status"], waiting["import_id"]) == ("succeeded", imp["id"])
    assert [i["id"] for i in client.get("/api/imports?status=staged").json()] == [imp["id"]]
    # Confirmed; fetched again with nothing new and the same period: nothing to stage.
    assert client.post(f"/api/imports/{imp['id']}/commit", json={}).status_code == 200
    again = run(client, "kraken")
    assert (again["status"], again["import_id"]) == ("succeeded", None)
    assert again["lines"][-1].startswith("nothing new")
    # A later period with the same content stages a no-op that extends coverage.
    fake_fetch(monkeypatch, ("kraken-spot-ledgers-2025-01-01-2025-08-01.csv", KRAKEN_ALL))
    later = run(client, "kraken")
    assert later["import_id"] is not None
    preview = client.get(f"/api/imports/{later['import_id']}").json()["preview"]
    assert any(w["code"] == "no_new_rows" for w in preview["warnings"])


def test_a_fetch_needs_an_account_tik_fetched_before(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fake_fetch(monkeypatch, (NAME, REPORT))
    accounts = client.get("/api/accounts").json()
    assert accounts == []
    error(client.post("/api/imports/fetch/ibkr"), 409, "not_fetchable")
    # A Kraken account made from an export, not a fetch, doesn't get the keys either.
    up = client.post("/api/imports", files=[("files", ("kraken_ledgers.zip", ms.kraken_zip()))])
    client.post(f"/api/imports/{up.json()[0]['staged']['id']}/commit", json={})
    assert [a["fetchable"] for a in client.get("/api/accounts").json()] == [False]
    error(client.post("/api/imports/fetch/kraken"), 409, "not_fetchable")
    prime(client, "ibkr")
    assert sorted(a["fetchable"] for a in client.get("/api/accounts").json()) == [False, True]
    assert client.post("/api/imports/fetch/ibkr").status_code == 202
    assert calls == ["ibkr"]


def test_a_fetch_that_cannot_run_says_why(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    prime(client, "kraken")
    prime(client, "ibkr")
    fake_fetch(monkeypatch, MissingKeysError("kraken", "set the keys"))
    job = run(client, "kraken")
    assert (job["kind"], job["status"], job["error"]) == ("fetch_kraken", "failed", "set the keys")
    assert job["error_code"] == "keys_missing"
    assert job["error_names"] == ["KRAKEN_API_KEY", "KRAKEN_PRIVATE_KEY"]  # names only

    fake_fetch(monkeypatch, FetchError("Kraken: the key was refused"))
    job = run(client, "kraken")
    assert (job["error_code"], job["error"]) == ("fetch_failed", "Kraken: the key was refused")
    assert job["import_id"] is None

    fake_fetch(monkeypatch, ("junk.csv", b"a,b\n1,2\n"))
    job = run(client, "ibkr")
    assert (job["status"], job["error_code"]) == ("failed", "stage_failed")

    fake_fetch(monkeypatch, RuntimeError("secret detail"))
    job = run(client, "ibkr")
    assert (job["error_code"], job["error"]) == ("internal_error", "something went wrong")
    assert client.post("/api/imports/fetch/other").status_code == 422


@pytest.mark.postgres
def test_one_fetch_per_source_at_a_time(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    prime(client, "kraken")
    prime(client, "ibkr")
    monkeypatch.setattr("tik.api.routes.fetches.run_fetch", lambda *_: None)  # stays pending
    monkeypatch.setattr("tik.api.routes.marketdata._running", set())
    with ThreadPoolExecutor(6) as pool:
        codes = list(
            pool.map(lambda _: client.post("/api/imports/fetch/kraken").status_code, range(6))
        )
    assert sorted(codes) == [200] * 5 + [202]
    assert client.post("/api/imports/fetch/ibkr").status_code == 202  # another source
    with database(client).sessions() as session:
        kinds = sorted(session.scalars(select(Job.kind).where(Job.kind != JobKind.IMPORT_QUEUE)))
    assert kinds == [JobKind.FETCH_KRAKEN, JobKind.FETCH_IBKR] or len(kinds) == 2


def test_a_fetch_belongs_to_its_portfolio(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = client.post("/api/portfolios", json={"name": "Eli"}).json()["id"]
    mine = client.get("/api/portfolios").json()[0]["id"]
    assert mine != other
    prime(client, "ibkr", **{"X-Tik-Portfolio": str(mine)})
    prime(client, "kraken", **{"X-Tik-Portfolio": str(other)})  # the same ledger in both
    prime(client, "kraken", **{"X-Tik-Portfolio": str(mine)})
    fake_fetch(monkeypatch, (NAME, REPORT))
    job = run(client, "ibkr", **{"X-Tik-Portfolio": str(mine)})
    assert job["status"] == "succeeded"
    theirs = {"X-Tik-Portfolio": str(other)}
    error(client.get(f"/api/marketdata/jobs/{job['id']}", headers=theirs), 404, "job_not_found")
    assert client.get("/api/marketdata/jobs", headers=theirs).json() == []
    listed = client.get("/api/marketdata/jobs", headers={"X-Tik-Portfolio": str(mine)}).json()
    assert [j["id"] for j in listed] == [job["id"]]
    names = [i["file_name"] for i in client.get("/api/imports", headers=theirs).json()]
    assert names == [KRAKEN_FIRST]  # their own, not the fetched report's

    # While one portfolio's fetch is running, another can't start the same source's.
    monkeypatch.setattr("tik.api.routes.fetches.run_fetch", lambda *_: None)
    monkeypatch.setattr("tik.api.routes.marketdata._running", set())
    assert (
        client.post("/api/imports/fetch/kraken", headers={"X-Tik-Portfolio": str(mine)}).status_code
        == 202
    )
    error(client.post("/api/imports/fetch/kraken", headers=theirs), 409, "fetch_busy")


def test_bookkeeping_failure_is_contained(monkeypatch: pytest.MonkeyPatch) -> None:
    from tik.api.routes import fetches

    class Broken:
        def sessions(self) -> object:
            raise RuntimeError("locked")

    fetches._running.add(77)
    fetches.run_fetch(Broken(), get_settings(), 77, "ibkr")  # type: ignore[arg-type]
    assert 77 not in fetches._running


def test_a_job_given_up_on_is_not_run(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from tik.api.routes import fetches

    calls = fake_fetch(monkeypatch, (NAME, REPORT))
    client.get("/api/portfolios")
    db = database(client)
    with db.sessions() as session:
        job = Job(kind=JobKind.FETCH_IBKR, status=JobStatus.FAILED,
                  created_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
                  result_json={"portfolio_id": 1})  # fmt: skip
        session.add(job)
        session.commit()
        job_id = job.id
    fetches.run_fetch(db, get_settings(), job_id, "ibkr")
    assert calls == []


# fetch_report itself, with the broker calls replaced.


def test_fetch_report_kraken(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    said: list[str] = []
    monkeypatch.setattr(kraken_api, "read_keys", lambda env: ("k", "s"))
    monkeypatch.setattr(kraken_api, "signed_post", lambda k, s: lambda path, data: {})
    monkeypatch.setattr(kraken_api, "fetch_ledger", lambda post: {})
    monkeypatch.setattr(kraken_api, "to_export", lambda entries, today: ("ledgers.csv", "a,b\n"))
    assert fetch_report("kraken", said.append, tmp_path / ".env") == ("ledgers.csv", b"a,b\n")
    assert said[-1] == "0 entries"

    def refused(post: object) -> dict[str, Any]:
        raise kraken_api.KrakenApiError("Kraken: refused")

    monkeypatch.setattr(kraken_api, "fetch_ledger", refused)
    with pytest.raises(FetchError, match="refused") as caught:
        fetch_report("kraken", env_file=tmp_path / ".env")
    assert not isinstance(caught.value, MissingKeysError)


def test_fetch_report_without_keys_names_the_variables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("KRAKEN_API_KEY", "KRAKEN_PRIVATE_KEY", "IBKR_FLEX_TOKEN", "IBKR_FLEX_QUERY_ID"):
        monkeypatch.delenv(name, raising=False)
    for source, names in (("kraken", ("KRAKEN_API_KEY", "KRAKEN_PRIVATE_KEY")),
                          ("ibkr", ("IBKR_FLEX_TOKEN", "IBKR_FLEX_QUERY_ID"))):  # fmt: skip
        with pytest.raises(MissingKeysError) as caught:
            fetch_report(source, env_file=tmp_path / "missing.env")
        assert caught.value.names == names and names[0] in str(caught.value)
    with pytest.raises(FetchError, match="unknown source"):
        fetch_report("nope")


def test_fetch_report_ibkr(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(ibkr_api, "read_keys", lambda env: ("t", "q"))
    monkeypatch.setattr(ibkr_api, "fetch_statement", lambda t, q: REPORT)
    assert fetch_report("ibkr", env_file=tmp_path / ".env") == (NAME, REPORT)

    def failing(t: str, q: str) -> bytes:
        raise ibkr_api.IbkrApiError("IBKR: expired")

    monkeypatch.setattr(ibkr_api, "fetch_statement", failing)
    with pytest.raises(FetchError, match="expired"):
        fetch_report("ibkr")


def test_a_fetch_discards_staged_files_gone_stale(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    prime(client, "kraken")
    old = client.post("/api/imports", files=[("files", ("junk-report.xlsx", b""))])
    assert old.status_code == 201  # unreadable: nothing staged
    up = client.post("/api/imports", files=[("files", (KRAKEN_LATER, KRAKEN_ALL))])
    stale_id = up.json()[0]["staged"]["id"]
    with database(client).sessions() as session:
        stale = session.get_one(Import, stale_id)
        stale.imported_at = stale.ready_at = datetime.now(UTC) - timedelta(days=30)
        session.commit()
    fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    job = run(client, "kraken")
    assert job["status"] == "succeeded" and job["import_id"] not in (None, stale_id)
    with database(client).sessions() as session:
        assert session.get_one(Import, stale_id).status.value == "discarded"


def set_keys(monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    for name in KEY_NAMES[source]:
        monkeypatch.setenv(name, "not-a-real-secret")


def sources(client: TestClient) -> dict[str, Any]:
    body = client.get("/api/imports/fetch/sources").json()
    return {row["source"]: row for row in body}


def test_sources_say_what_is_configured_without_the_keys(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sources(client) == {
        "kraken": {"source": "kraken", "connectable": False, "account_id": None},
        "ibkr": {"source": "ibkr", "connectable": False, "account_id": None},
    }
    set_keys(monkeypatch, "kraken")
    found = sources(client)
    assert found["kraken"]["connectable"] and not found["ibkr"]["connectable"]
    assert "not-a-real-secret" not in client.get("/api/imports/fetch/sources").text
    account = prime(client, "ibkr")
    assert sources(client)["ibkr"] == {
        "source": "ibkr",
        "connectable": False,
        "account_id": account,
    }


def test_connecting_a_first_fetch_stages_a_flagged_import(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_fetch(monkeypatch, (NAME, REPORT))
    error(client.post("/api/imports/fetch/ibkr"), 409, "not_fetchable")  # no keys, no account
    set_keys(monkeypatch, "ibkr")
    job = run(client, "ibkr")
    assert job["status"] == "succeeded" and job["import_id"] is not None
    imp = client.get(f"/api/imports/{job['import_id']}").json()
    assert imp["status"] == "staged"
    assert client.post(f"/api/imports/{imp['id']}/commit", json={}).status_code == 200
    with database(client).sessions() as session:
        stored = session.get_one(Import, imp["id"])
        assert (stored.summary_json or {})["fetched"] == "ibkr"
        assert stored.account_id is not None
        assert fetchable(session, stored.account_id, Institution.IBKR)
    assert sources(client)["ibkr"]["account_id"] == imp["account_id"]


def test_the_flag_wins_and_the_file_name_is_only_a_fallback() -> None:
    kraken, name = Institution.KRAKEN, "kraken-spot-ledgers-2025-01-01-2025-06-30.csv"
    assert was_fetched(name, None, kraken) and was_fetched(name, {"rows": 3}, kraken)  # old
    assert was_fetched(name, {"fetched": "kraken"}, kraken)
    assert was_fetched("export.csv", {"fetched": "kraken"}, kraken)
    assert not was_fetched(name, {"fetched": "ibkr"}, kraken)
    assert not was_fetched(name, {"fetched": None}, kraken)  # an upload with the same name
    assert not was_fetched("x.xlsx", None, Institution.OTSAR)


def test_an_upload_named_like_a_fetch_is_not_a_fetch(client: TestClient) -> None:
    up = client.post("/api/imports", files=[("files", (KRAKEN_FIRST, KRAKEN_LESS))])
    staged = settle_one(client, up.json()[0])["staged"]
    assert client.post(f"/api/imports/{staged['id']}/commit", json={}).status_code == 200
    account = int(staged["account_id"])
    with database(client).sessions() as session:
        imp = session.scalars(select(Import)).one()
        assert imp.summary_json and imp.summary_json["fetched"] is None
        assert not fetchable(session, account, Institution.KRAKEN)
        # The same import as it was stored before the flag existed: the name still finds it.
        imp.summary_json = {k: v for k, v in imp.summary_json.items() if k != "fetched"}
        session.commit()
    with database(client).sessions() as session:
        assert fetchable(session, account, Institution.KRAKEN)


def test_the_keys_belong_to_the_first_portfolio_that_fetched(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_keys(monkeypatch, "kraken")
    other = client.post("/api/portfolios", json={"name": "Eli"}).json()["id"]
    mine = client.get("/api/portfolios").json()[0]["id"]
    a, b = {"X-Tik-Portfolio": str(mine)}, {"X-Tik-Portfolio": str(other)}
    account = prime(client, "kraken", **a)
    # Another portfolio is offered nothing and can't start a first fetch.
    found = client.get("/api/imports/fetch/sources", headers=b).json()
    assert [(r["source"], r["connectable"], r["account_id"]) for r in found] == [
        ("kraken", False, None),
        ("ibkr", False, None),
    ]
    error(client.post("/api/imports/fetch/kraken", headers=b), 409, "not_fetchable")
    # The first portfolio's repeat fetch still works.
    fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    assert run(client, "kraken", **a)["status"] == "succeeded"
    own = client.get("/api/imports/fetch/sources", headers=a).json()
    assert own[0]["account_id"] == account


def test_a_staged_first_fetch_holds_the_keys_too(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_keys(monkeypatch, "kraken")
    other = client.post("/api/portfolios", json={"name": "Eli"}).json()["id"]
    mine = client.get("/api/portfolios").json()[0]["id"]
    a, b = {"X-Tik-Portfolio": str(mine)}, {"X-Tik-Portfolio": str(other)}
    fake_fetch(monkeypatch, (KRAKEN_FIRST, KRAKEN_LESS))
    assert run(client, "kraken", **a)["status"] == "succeeded"  # staged, not confirmed
    found = client.get("/api/imports/fetch/sources", headers=b).json()
    assert found[0]["source"] == "kraken" and not found[0]["connectable"]
    error(client.post("/api/imports/fetch/kraken", headers=b), 409, "not_fetchable")


def test_fetch_report_with_given_keys_never_reads_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_env(env: Path) -> tuple[str, str]:
        raise AssertionError("read the machine's keys")

    monkeypatch.setattr(kraken_api, "read_keys", no_env)
    monkeypatch.setattr(ibkr_api, "read_keys", no_env)
    got: list[tuple[str, str]] = []
    monkeypatch.setattr(
        kraken_api, "signed_post", lambda k, s: got.append((k, s)) or (lambda path, data: {})
    )
    monkeypatch.setattr(kraken_api, "fetch_ledger", lambda post: {})
    monkeypatch.setattr(kraken_api, "to_export", lambda entries, today: ("l.csv", "a\n"))
    keys = {"api_key": "k1", "private_key": "s1"}
    assert fetch_report("kraken", keys=keys)[0] == "l.csv" and got == [("k1", "s1")]
    monkeypatch.setattr(ibkr_api, "fetch_statement", lambda t, q: f"{t}/{q}".encode())
    monkeypatch.setattr(ibkr_api, "file_name", lambda report: "ibkr.xml")
    out = fetch_report("ibkr", keys={"flex_token": "t1", "query_id": "9"})
    assert out == ("ibkr.xml", b"t1/9")
    hosted = MissingKeysError("kraken", "add your keys in Settings", hosted=True)
    assert hosted.names == ()
