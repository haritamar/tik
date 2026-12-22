"""Fetching Kraken / Interactive Brokers from the app: a background job that stages the
report like an upload, saves it when it only adds rows to an account connected before, and says
what is wrong when it can't. No network: the fetch itself is replaced."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from tik.api.main import create_app
from tik.config import get_settings
from tik.db.enums import ClaimStatus, ErrorKind, Institution, JobKind, JobStatus
from tik.db.models import ErrorLog, Import, Job, Security, SecurityClaim, Transaction
from tik.ingest import ibkr_api, kraken_api, runs
from tik.ingest.fetch import (
    KEY_NAMES,
    FetchError,
    MissingKeysError,
    fetch_report,
    fetchable,
    save_if_ready,
    was_fetched,
)
from tik.ingest.staging import ImportError_, ImportService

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
def test_with_the_switch_off_a_fetch_stages_the_report_and_commits_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(client, prime(client, "kraken"), False)
    with database(client).sessions() as session:
        before = session.scalar(select(func.count()).select_from(Transaction))
    calls = fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    started = client.post("/api/imports/fetch/kraken")
    assert started.status_code == 202
    assert (started.json()["kind"], started.json()["status"]) == ("fetch_kraken", "pending")
    job = client.get(f"/api/marketdata/jobs/{started.json()['id']}").json()
    assert (job["status"], job["error"], job["lines"]) == ("succeeded", None, ["fetching..."])
    assert job["saved"] is False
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


def switch(client: TestClient, account_id: int, on: bool) -> None:
    done = client.patch(f"/api/accounts/{account_id}", json={"auto_save_fetches": on})
    assert done.status_code == 200 and done.json()["auto_save_fetches"] is on


def status(client: TestClient, job: dict[str, Any]) -> str:
    assert job["status"] == "succeeded", job
    return str(client.get(f"/api/imports/{job['import_id']}").json()["status"])


def transactions(client: TestClient) -> int:
    with database(client).sessions() as session:
        return session.scalar(select(func.count()).select_from(Transaction)) or 0


@pytest.mark.postgres
def test_a_fetch_that_only_adds_rows_is_saved_at_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = prime(client, "kraken")
    before = transactions(client)
    with database(client).sessions() as session:
        sqlite = session.get_bind().dialect.name == "sqlite"
    backups = get_settings().data_dir / "backups"
    taken = len(list(backups.glob("tik-*.db")))
    fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    job = run(client, "kraken")
    assert (job["status"], job["saved"], job["error"]) == ("succeeded", True, None)
    assert job["lines"][-1].startswith("saved")
    assert status(client, job) == "committed" and transactions(client) == before + 1
    assert len(list(backups.glob("tik-*.db"))) == taken + (1 if sqlite else 0)
    assert client.get("/api/imports/pending").json()["imports"] == []  # nothing waits
    history = {i["id"]: i["status"] for i in client.get("/api/imports").json()}
    assert history[job["import_id"]] == "committed"

    # Nothing new in a later period: saved as the no-op import that moves coverage on.
    fake_fetch(monkeypatch, ("kraken-spot-ledgers-2025-01-01-2025-08-01.csv", KRAKEN_ALL))
    later = run(client, "kraken")
    assert later["saved"] and status(client, later) == "committed"
    assert transactions(client) == before + 1
    [health] = client.get("/api/health/accounts").json()
    assert (health["account_id"], health["data_as_of"]) == (account, "2025-08-01")
    # The very same report again: nothing to save.
    again = run(client, "kraken")
    assert (again["import_id"], again["saved"]) == (None, False)


def ibkr_until(day: str, extra: int = 0, price: str = "111.5", start: str = "20250601") -> bytes:
    """The primed IBKR report, fetched again with a period ending on `day` and `extra` dollars
    deposited since."""
    deposit = {**ms.IBKR_CASH[0], "currency": "USD", "amount": str(extra),
               "dateTime": day, "reportDate": day, "settleDate": day,
               "transactionID": "9000009"}  # fmt: skip
    usd = {**ms.IBKR_CASH_REPORT[2], "endingCash": f"{291 + extra}.26"}
    report = ms.ibkr_flex_xml(
        cash=[*ms.IBKR_CASH, *([deposit] if extra else [])],
        positions=[{**ms.IBKR_POSITIONS[0], "reportDate": day, "markPrice": price,
                    "positionValue": str(Decimal(price) * 20)}],
        cash_report=[*ms.IBKR_CASH_REPORT[:2], usd],
        period=(start, day),
    )  # fmt: skip
    return report.replace(b"20250701;080000", b"20250801;080000")  # when IBKR generated it


@pytest.mark.postgres
def test_a_repeat_ibkr_fetch_is_saved_until_it_rewrites_something(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each fetch is a new file that holds the rows already saved and writes its snapshot again:
    identical values don't count as rewritten, a changed price or row does."""
    prime(client, "ibkr")
    rows = transactions(client)

    def fetched(report: bytes) -> dict[str, Any]:
        fake_fetch(monkeypatch, (ibkr_api.file_name(report), report))
        return run(client, "ibkr")

    same = ibkr_until("20250630")
    assert same != REPORT
    job = fetched(same)
    assert job["saved"] and status(client, job) == "committed"
    assert transactions(client) == rows

    later = fetched(ibkr_until("20250710", extra=100, price="112"))
    assert later["saved"] and transactions(client) == rows + 1

    # The last day again, with another price: what is saved for it would be replaced.
    repriced = fetched(ibkr_until("20250710", extra=100, price="113"))
    assert not repriced["saved"] and status(client, repriced) == "staged"
    client.delete(f"/api/imports/{repriced['import_id']}")

    # A row of the past revised by the broker: never without the user.
    revised = ibkr_until("20250711", extra=150)
    settles = b'reportDate="%s" settleDate'
    revised = revised.replace(settles % b"20250711", settles % b"20250710")
    job = fetched(revised)
    assert not job["saved"] and status(client, job) == "staged"
    preview = client.get(f"/api/imports/{job['import_id']}").json()["preview"]
    assert preview["ready"] is False and preview["diff"]["changed"] == 1
    assert transactions(client) == rows + 1


def test_a_first_connection_is_never_saved_by_itself(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_keys(monkeypatch, "ibkr")
    fake_fetch(monkeypatch, (NAME, REPORT))
    job = run(client, "ibkr")
    assert not job["saved"] and status(client, job) == "staged"
    assert client.get(f"/api/imports/{job['import_id']}").json()["preview"]["ready"] is True


def test_an_account_filled_only_from_files_waits_for_the_first_fetch(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The account exists and the fetch only adds to it, but no fetched report was saved into it."""
    up = client.post("/api/imports", files=[("files", (KRAKEN_FIRST, KRAKEN_LESS))])
    imp = settle_one(client, up.json()[0])["staged"]
    assert client.post(f"/api/imports/{imp['id']}/commit", json={}).status_code == 200
    set_keys(monkeypatch, "kraken")
    fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    job = run(client, "kraken")
    assert not job["saved"] and status(client, job) == "staged"
    assert client.get(f"/api/imports/{job['import_id']}").json()["account_id"] == imp["account_id"]


def test_an_upload_waiting_with_the_same_bytes_is_not_saved(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    prime(client, "kraken")
    up = client.post("/api/imports", files=[("files", (KRAKEN_LATER, KRAKEN_ALL))])
    waiting = settle_one(client, up.json()[0])["staged"]
    assert waiting["preview"]["ready"] is True
    fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    job = run(client, "kraken")
    assert job["import_id"] == waiting["id"] and not job["saved"]
    assert status(client, job) == "staged"


def test_a_fetched_copy_left_waiting_is_saved_by_a_later_fetch(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = prime(client, "kraken")
    switch(client, account, False)
    fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    first = run(client, "kraken")
    assert not first["saved"]
    switch(client, account, True)
    second = run(client, "kraken")
    assert second["import_id"] == first["import_id"] and second["saved"]
    assert status(client, second) == "committed"


def test_a_save_that_cannot_happen_leaves_the_file_waiting(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch still succeeds. Something unexpected is in the error log; a refusal isn't."""
    prime(client, "kraken")
    before = transactions(client)
    fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))

    def refused(*_: object, **__: object) -> None:
        raise ImportError_("it changed")

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("secret detail")

    for failing, logged in ((refused, 0), (broken, 1)):
        with monkeypatch.context() as m:
            m.setattr(ImportService, "commit", failing)
            job = run(client, "kraken")
        assert not job["saved"] and status(client, job) == "staged"
        with database(client).sessions() as session:
            errors = session.scalars(select(ErrorLog)).all()
            assert [e.kind for e in errors] == [ErrorKind.IMPORT_COMMIT] * logged
            assert "secret" not in str([(e.code, e.context, e.trace) for e in errors])
    assert transactions(client) == before


def test_a_save_has_no_admins_rights_over_a_shared_security(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The local user is an admin, but nobody has seen the report: what it says of a security
    another portfolio holds waits for an admin's answer."""
    other = client.post("/api/portfolios", json={"name": "Eli"}).json()["id"]
    mine = {"X-Tik-Portfolio": str(client.get("/api/portfolios").json()[0]["id"])}
    prime(client, "ibkr", **mine)
    prime(client, "ibkr", **{"X-Tik-Portfolio": str(other)})
    with database(client).sessions() as session:
        session.scalars(select(Security).where(Security.isin == ms.IBKR_ISIN)).one().currency = None
        session.commit()
    report = ibkr_until("20250710", extra=100)
    fake_fetch(monkeypatch, (ibkr_api.file_name(report), report))
    assert run(client, "ibkr", **mine)["saved"] is True
    with database(client).sessions() as session:
        security = session.scalars(select(Security).where(Security.isin == ms.IBKR_ISIN)).one()
        assert security.currency is None
        [claim] = session.scalars(select(SecurityClaim))
        assert (claim.security_id, claim.status) == (security.id, ClaimStatus.PENDING)


def test_whoever_no_longer_manages_the_portfolio_saves_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    prime(client, "kraken")
    fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    monkeypatch.setattr("tik.api.routes.fetches.still_manages", lambda *_: False)
    job = run(client, "kraken")
    assert not job["saved"] and status(client, job) == "staged"


def test_a_fetched_file_in_a_run_is_the_workers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Approved a moment before the fetch found it waiting: the run saves it, not the fetch."""
    account = prime(client, "kraken")
    switch(client, account, False)
    fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    waiting = run(client, "kraken")["import_id"]
    switch(client, account, True)
    with database(client).sessions() as session:
        portfolio_id = session.get_one(Import, waiting).portfolio_id
        runs.start_run(session, portfolio_id, None, [(waiting, "seen")])
        session.commit()
        service = ImportService(session, get_settings(), portfolio_id)
        assert save_if_ready(service, waiting) is None
        session.rollback()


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

    # What the UI words itself. The token's variable is named locally, where it is replaced.
    token = ["IBKR_FLEX_TOKEN"]
    for codes, reason, names in (
        (("ibkr:1012",), "token_expired", token),
        (("ibkr:1013",), "token_ip", token),
        (("http:403", "ibkr:1015"), "token_invalid", token),  # IBKR's reason, not the status
        (("http:403", "cloudflare:1010"), "fetch_refused", []),
        (("http:403", "ibkr:1014"), "fetch_failed", []),  # IBKR said why: its message shows
        (("http:503",), "fetch_failed", []),
    ):
        fake_fetch(monkeypatch, FetchError("no", codes))
        job = run(client, "ibkr")
        assert (job["error_code"], job["error_names"]) == (reason, names)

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
