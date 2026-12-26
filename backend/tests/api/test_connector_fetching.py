"""An assistant asks tik to fetch an account's report (docs/plan/21, "Fetching a report"): what it
brings always waits for a person. No network: the fetch itself is replaced. Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

import threading
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from tik import user_keys
from tik.api.routes import fetches
from tik.config import get_settings
from tik.connector import fetching, prepared
from tik.db.enums import ErrorKind, ImportStatus, Institution, JobKind, JobStatus, Role
from tik.db.models import Account, ErrorLog, Import, Job, User
from tik.ingest.fetch import FetchError, auto_saves

from .connector import Assistant
from .test_auth import db, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import MANAGER, OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_connector_rows import account, get, number, paid, stage, stored
from .test_connector_rows import prepared as sent_list
from .test_fetches import (
    KRAKEN_ALL,
    KRAKEN_FIRST,
    KRAKEN_LATER,
    KRAKEN_LESS,
    NAME,
    REPORT,
    fake_fetch,
    ibkr_until,
)
from .test_user_keys import IBKR, KRAKEN, no_secret_in
from .uploads import previews_made

pytestmark = pytest.mark.postgres  # access control, locks and JSON in SQL

LATEST = KRAKEN_LATER.replace("2025-07-15", "2025-07-31")


@pytest.fixture(autouse=True)
def encryption_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_ENCRYPTION_KEY", Fernet.generate_key().decode())


@pytest.fixture(autouse=True)
def in_turn(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """The fetch runs before the tool answers, but in the test of its thread."""
    if "thread" not in request.node.name:
        monkeypatch.setattr(fetches, "fetch_in_thread", lambda *args: fetches.run_fetch(*args))


def by_person(a: Assistant, source: str = "kraken") -> dict[str, Any]:
    """ "Fetch now", or the first "Connect"; the job once it is over."""
    resp = a.browser.client.post(f"/api/imports/fetch/{source}")
    assert resp.status_code == 202, resp.text
    found: dict[str, Any] = get(a, f"/api/marketdata/jobs/{resp.json()['id']}")
    return found


@pytest.fixture
def connected(a: Assistant, monkeypatch: pytest.MonkeyPatch) -> tuple[Assistant, int]:
    """A person whose own keys fetched an account, which saves such reports without asking; and an
    assistant that may prepare. A newer report, that only adds a row, is there to fetch."""
    client = a.browser.client
    assert client.put("/api/me/keys/kraken", json=KRAKEN).status_code == 200
    fake_fetch(monkeypatch, (KRAKEN_FIRST, KRAKEN_LESS))
    first = by_person(a)
    saved = client.post(f"/api/imports/{first['import_id']}/commit", json={})
    assert saved.status_code == 200, saved.text
    fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    a.connect(pid(a.browser), "prepare")
    [made] = get(a, "/api/accounts")
    assert made["auto_save_fetches"] is True and made["fetchable"] is True
    return a, int(made["id"])


def fetch(a: Assistant, account_id: int) -> tuple[dict[str, Any], str]:
    resp = a.call("fetch_report", account_id=account_id)
    assert resp.status_code == 200, resp.text
    found = resp.json()["result"]
    assert found["isError"] is False, found
    previews_made()
    return found["structuredContent"], found["content"][0]["text"]


def refusal(a: Assistant, account_id: int) -> str:
    found = a.call("fetch_report", account_id=account_id).json()["result"]
    assert found["isError"] is True, found
    return str(found["content"][0]["text"])


def latest(a: Assistant) -> Import:
    with db(a.browser.client).sessions() as s:
        return s.scalars(select(Import).order_by(Import.id.desc())).first()  # type: ignore[return-value]


def jobs(a: Assistant) -> list[Job]:
    with db(a.browser.client).sessions() as s:
        kinds = (JobKind.FETCH_KRAKEN, JobKind.FETCH_IBKR)
        return list(s.scalars(select(Job).where(Job.kind.in_(kinds)).order_by(Job.id)))


def test_what_it_brings_waits_also_when_the_account_saves_without_asking(
    connected: tuple[Assistant, int],
) -> None:
    a, to = connected
    before = stored(a)
    data, text = fetch(a, to)
    assert data["started"] is True and data["always_waits"] is True
    assert data["approve_at"] in text and data["id"] in text
    imp = latest(a)
    assert imp.status is ImportStatus.STAGED and imp.file_name == KRAKEN_LATER
    assert stored(a) == before
    with db(a.browser.client).sessions() as s:
        me = s.scalars(select(User.id).where(User.email == MANAGER)).one()
        assert not auto_saves(s, s.get_one(Import, imp.id), me)
    shown = get(a, f"/api/imports/{imp.id}")
    assert shown["sent_by"] == {"assistant": "Helper", "fetched": True}
    assert shown["preview"] is not None
    [mine] = sent_list(a)
    assert (mine["id"], mine["status"], mine["account"]["id"]) == (data["id"], "waiting", to)
    assert "Kraken" in mine["what"] and "15/07/2025" in mine["says"]

    saved = a.browser.client.post(f"/api/imports/{imp.id}/commit", json={})
    assert saved.status_code == 200, saved.text
    assert stored(a) > before and sent_list(a)[0]["status"] == "saved"
    fetch(a, to)  # the same report again
    newest = sent_list(a)[0]
    assert newest["status"] == "ended" and "nothing new" in newest["says"]


def test_the_persons_own_fetch_of_the_same_report_doesnt_save_it(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, to = connected
    before = stored(a)
    fetch(a, to)
    waits = latest(a)
    again = by_person(a)
    assert (again["import_id"], again["saved"]) == (waits.id, False) and stored(a) == before
    # A later report of theirs takes its place, and goes by their setting.
    fake_fetch(monkeypatch, (LATEST, KRAKEN_ALL))
    later = by_person(a)
    assert later["saved"] is True and later["import_id"] != waits.id and stored(a) > before
    assert sent_list(a)[0]["status"] == "replaced"


def test_it_never_saves_a_report_the_person_had_waiting(
    connected: tuple[Assistant, int],
) -> None:
    a, to = connected
    client = a.browser.client
    client.patch(f"/api/accounts/{to}", json={"auto_save_fetches": False})
    theirs = by_person(a)
    assert theirs["saved"] is False
    client.patch(f"/api/accounts/{to}", json={"auto_save_fetches": True})
    before = stored(a)
    fetch(a, to)
    assert latest(a).id == theirs["import_id"] and latest(a).status is ImportStatus.STAGED
    assert stored(a) == before
    assert get(a, f"/api/imports/{theirs['import_id']}")["sent_by"] is None
    assert by_person(a)["saved"] is True  # theirs still goes by the setting


def test_a_discarded_one_is_declined_and_a_stale_one_ended(
    connected: tuple[Assistant, int],
) -> None:
    a, to = connected
    fetch(a, to)
    with db(a.browser.client).sessions.begin() as s:
        for imp in s.scalars(select(Import).where(Import.status == ImportStatus.STAGED)):
            imp.ready_at = datetime.now(UTC) - timedelta(days=31)
    fetch(a, to)
    first, second = sent_list(a)[0], sent_list(a)[1]
    assert (first["status"], second["status"]) == ("waiting", "ended")
    assert a.browser.client.delete(f"/api/imports/{latest(a).id}").status_code in (200, 204)
    assert [p["status"] for p in sent_list(a)] == ["declined", "ended"]


def test_list_accounts_says_which_tik_can_fetch(connected: tuple[Assistant, int]) -> None:
    a, to = connected
    other = account(a, "By hand")
    found = a.call("list_accounts").json()["result"]
    can = {x["id"]: x["tik_can_fetch"] for x in found["structuredContent"]["accounts"]}
    assert can == {to: True, other: False}
    assert found["content"][0]["text"].count("tik can fetch its report itself") == 1


def test_what_it_refuses(connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch) -> None:
    a, to = connected
    client = a.browser.client
    calls = fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    assert "no account with this id" in refusal(a, 999_999)
    assert "send_file" in refusal(a, account(a, "By hand"))
    # Keys that never fetched into this portfolio: the first fetch is the person's.
    broker = account(a, "IB", institution=Institution.IBKR, external_account_no="U0000001")
    assert "no keys of Interactive Brokers" in refusal(a, broker)
    assert client.put("/api/me/keys/ibkr", json=IBKR).status_code == 200
    assert "first fetch is theirs" in refusal(a, broker)
    second = a.browser.portfolio("Second")
    theirs = Assistant(a.browser)
    theirs.connect(second, "prepare")
    assert "no account with this id" in refusal(theirs, to)
    client.delete("/api/me/keys/kraken")
    assert "no keys of Kraken" in refusal(a, to)
    assert calls == [] and len(jobs(a)) == 1


def test_another_managers_keys_never_reach_the_account(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, to = connected
    calls = fake_fetch(monkeypatch, (KRAKEN_LATER, KRAKEN_ALL))
    share(a.browser, OTHER, Role.MANAGE)
    a.browser.enter(OTHER)
    assert a.browser.client.put("/api/me/keys/kraken", json=KRAKEN).status_code == 200
    second = Assistant(a.browser)
    second.connect(pid(a.browser), "prepare")
    [seen] = second.call("list_accounts").json()["result"]["structuredContent"]["accounts"]
    assert seen["tik_can_fetch"] is False
    assert "first fetch is theirs" in refusal(second, to) and calls == []


def test_a_day_has_room_for_so_many(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, to = connected
    monkeypatch.setattr(fetching, "MOST_A_DAY", 2)
    by_person(a)  # the person's own don't count
    fetch(a, to)
    fetch(a, to)
    assert "the most they may" in refusal(a, to)
    with db(a.browser.client).sessions.begin() as s:
        for job in s.scalars(select(Job)):
            job.created_at -= timedelta(days=2)
    fetch(a, to)


@pytest.mark.parametrize("by_assistant", [True, False])
def test_one_that_is_running_is_the_one(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch, by_assistant: bool
) -> None:
    a, to = connected
    monkeypatch.setattr(fetches, "run_fetch", lambda *_: None)  # stays pending
    if by_assistant:
        first, _ = fetch(a, to)
        assert sent_list(a)[0]["status"] == "reading"
    else:
        assert a.browser.client.post("/api/imports/fetch/kraken").status_code == 202
    count = len(jobs(a))
    data, text = fetch(a, to)
    assert data["started"] is False and data["always_waits"] is by_assistant
    assert len(jobs(a)) == count
    if by_assistant:
        assert data["id"] == first["id"] and "already fetching" in text
    else:
        assert data["id"] is None and "saved at once" in text and sent_list(a) == []


def test_a_fetch_for_another_portfolio_is_waited_for(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, to = connected
    monkeypatch.setattr(fetches, "run_fetch", lambda *_: None)
    second = a.browser.portfolio("Second")
    headers = {"X-Tik-Portfolio": str(second)}
    resp = a.browser.client.post("/api/imports/fetch/kraken", headers=headers)
    assert resp.status_code == 202, resp.text
    assert "for another portfolio" in refusal(a, to)


def test_why_it_failed_holds_nothing_of_the_error(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, to = connected
    fake_fetch(monkeypatch, FetchError("their secret words", ("http:403",)))
    fetch(a, to)
    [mine] = sent_list(a)
    assert mine["status"] == "failed" and "refused the connection" in mine["says"]
    fake_fetch(monkeypatch, FetchError("their secret words", ("http:500",)))
    fetch(a, to)
    newest = sent_list(a)[0]
    assert newest["says"] == prepared.COULDNT_FETCH
    assert "secret words" not in a.call("list_prepared").text
    no_secret_in(a.call("list_prepared").text)
    with db(a.browser.client).sessions() as s:
        assert {e.kind for e in s.scalars(select(ErrorLog))} == {ErrorKind.FETCH_FAILED}


def test_one_that_was_cut_off_failed(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, to = connected
    monkeypatch.setattr(fetches, "run_fetch", lambda *_: None)
    fetch(a, to)
    monkeypatch.setattr(prepared, "is_live", lambda _job: False)
    assert (sent_list(a)[0]["status"], sent_list(a)[0]["says"]) == (
        "failed", prepared.COULDNT_FETCH,
    )  # fmt: skip


def test_one_that_cant_start_says_so(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, to = connected

    def broken(*_: Any) -> None:
        raise RuntimeError("no more threads")

    monkeypatch.setattr(fetches, "fetch_in_thread", broken)
    assert "couldn't start the fetch" in refusal(a, to)
    assert jobs(a)[-1].status is JobStatus.FAILED and sent_list(a)[0]["status"] == "failed"


def test_the_thread_runs_it(connected: tuple[Assistant, int]) -> None:
    a, to = connected
    fetch(a, to)
    for thread in threading.enumerate():
        if thread.name == "fetch":
            thread.join(timeout=30)
    previews_made()
    assert jobs(a)[-1].status is JobStatus.SUCCEEDED
    assert latest(a).status is ImportStatus.STAGED


def test_a_broker_with_the_accounts_number(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without full details, nothing says the number, which the fetched file's name holds."""
    a, _ = connected
    client = a.browser.client
    assert client.put("/api/me/keys/ibkr", json=IBKR).status_code == 200
    fake_fetch(monkeypatch, (NAME, REPORT))
    first = by_person(a, "ibkr")
    assert client.post(f"/api/imports/{first['import_id']}/commit", json={}).status_code == 200
    with db(client).sessions() as s:
        made = s.scalars(select(Account).where(Account.institution == Institution.IBKR)).one()
    assert made.external_account_no
    _, text = fetch(a, made.id)
    assert made.external_account_no not in text + a.call("list_prepared").text


def test_a_newer_report_with_other_bytes_ends_the_one_that_waits(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interactive Brokers writes when it made a report, so no two are the same file."""
    a, _ = connected
    client = a.browser.client
    assert client.put("/api/me/keys/ibkr", json=IBKR).status_code == 200
    fake_fetch(monkeypatch, (NAME, REPORT))
    first = by_person(a, "ibkr")
    assert client.post(f"/api/imports/{first['import_id']}/commit", json={}).status_code == 200
    [to] = [x["id"] for x in get(a, "/api/accounts") if x["institution"] == "ibkr"]

    def bring(day: str, mark: str) -> None:
        report = ibkr_until(day) + f"<!-- {mark} -->".encode()
        fake_fetch(monkeypatch, (f"ibkr-flex-{mark}.xml", report))

    for mark in ("one", "two"):
        bring("20250731", mark)
        fetch(a, to)
    assert [p["status"] for p in sent_list(a)] == ["waiting", "replaced"]
    bring("20250715", "shorter")  # lacks days of the one that waits: both stay
    fetch(a, to)
    assert [p["status"] for p in sent_list(a)] == ["waiting", "waiting", "replaced"]
    bring("20250831", "theirs")
    assert by_person(a, "ibkr")["import_id"] == latest(a).id
    assert {p["status"] for p in sent_list(a)} == {"replaced"}


def test_a_report_whose_first_day_moves_ends_the_one_that_waits(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One of the last 365 days: the day it no longer has is in what is saved, or it stays."""
    a, _ = connected
    client = a.browser.client
    assert client.put("/api/me/keys/ibkr", json=IBKR).status_code == 200
    fake_fetch(monkeypatch, (NAME, REPORT))
    first = by_person(a, "ibkr")
    assert client.post(f"/api/imports/{first['import_id']}/commit", json={}).status_code == 200
    [to] = [x["id"] for x in get(a, "/api/accounts") if x["institution"] == "ibkr"]
    for start, end in (("20250601", "20250731"), ("20250602", "20250801")):
        fake_fetch(monkeypatch, (f"ibkr-flex-{end}.xml", ibkr_until(end, start=start)))
        fetch(a, to)
    assert [p["status"] for p in sent_list(a)] == ["waiting", "replaced"]
    with db(client).sessions.begin() as s:  # as if what is saved began later
        s.get_one(Import, first["import_id"]).period_from = date(2025, 6, 20)
    fake_fetch(monkeypatch, ("ibkr-flex-x.xml", ibkr_until("20250802", start="20250603")))
    fetch(a, to)
    assert [p["status"] for p in sent_list(a)] == ["waiting", "waiting", "replaced"]


def test_days_that_only_typed_rows_cover_keep_the_one_that_waits(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Typed rows that cover a period aren't a saved report: the official rows of the days that
    the newer report no longer has still wait."""
    a, _ = connected
    client = a.browser.client
    assert client.put("/api/me/keys/ibkr", json=IBKR).status_code == 200
    fake_fetch(monkeypatch, (NAME, REPORT))  # begins on 01/06/2025
    first = by_person(a, "ibkr")
    assert client.post(f"/api/imports/{first['import_id']}/commit", json={}).status_code == 200
    [to] = [x["id"] for x in get(a, "/api/accounts") if x["institution"] == "ibkr"]
    covers = {"first": "2025-01-01", "last": "2025-05-31"}
    typed, _ = stage(a, to, paid(), covers=covers)
    saved = client.post(f"/api/imports/{number(typed)}/commit", json={})
    assert saved.status_code == 200, saved.text
    with db(client).sessions() as s:
        rows = s.get_one(Import, number(typed))
        assert rows.status is ImportStatus.COMMITTED
        assert (rows.period_from, rows.period_to) == (date(2025, 1, 1), date(2025, 5, 31))
    for start, end in (("20250501", "20250731"), ("20250504", "20250801")):
        fake_fetch(monkeypatch, (f"ibkr-flex-{end}.xml", ibkr_until(end, start=start)))
        fetch(a, to)
    fetched = [p["status"] for p in sent_list(a) if p["id"] != typed["id"]]
    assert fetched == ["waiting", "waiting"]


def test_two_fetches_of_one_report_are_listed_once(connected: tuple[Assistant, int]) -> None:
    a, to = connected
    fetch(a, to)
    second, _ = fetch(a, to)
    assert [p["id"] for p in sent_list(a)] == [second["id"]]


def test_the_persons_waiting_copy_that_was_replaced_isnt_called_declined(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, to = connected
    a.browser.client.patch(f"/api/accounts/{to}", json={"auto_save_fetches": False})
    by_person(a)
    fetch(a, to)
    fake_fetch(monkeypatch, (LATEST, KRAKEN_ALL))
    by_person(a)
    assert [p["status"] for p in sent_list(a)] == ["replaced"]


def test_one_whose_import_is_gone_was_removed(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, to = connected
    fetch(a, to)
    with db(a.browser.client).sessions.begin() as s:
        job = s.get_one(Job, jobs(a)[-1].id)
        job.result_json = {**(job.result_json or {}), "import_id": 999_999}
    assert sent_list(a)[0]["status"] == "removed"
    monkeypatch.setattr(prepared, "SETTLED", 0)
    assert sent_list(a) == []


def test_a_job_run_elsewhere_doesnt_save_it_either(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`tik job run`, as a Cloud Run Job runs it, knows only the job's row."""
    from tik.cli import main

    a, to = connected
    before = stored(a)
    monkeypatch.setattr(fetches, "fetch_in_thread", lambda *_: None)
    fetch(a, to)
    assert main(["job", "run", str(jobs(a)[-1].id)]) == 0
    assert latest(a).status is ImportStatus.STAGED and stored(a) == before
    assert sent_list(a)[0]["status"] == "waiting"


def test_a_connection_that_only_reads_isnt_sent_to_the_tool(
    connected: tuple[Assistant, int],
) -> None:
    a, _ = connected
    reader = Assistant(a.browser)
    reader.connect(pid(a.browser))
    said = reader.call("list_accounts").json()["result"]["content"][0]["text"]
    assert "the person starts it in tik" in said and "fetch_report" not in said


def test_the_keys_are_the_persons_own(
    connected: tuple[Assistant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, to = connected
    used: list[dict[str, str] | None] = []

    def with_keys(source: str, say: Any = print, keys: dict[str, str] | None = None) -> Any:
        used.append(keys)
        return KRAKEN_LATER, KRAKEN_ALL

    monkeypatch.setattr(fetches, "fetch_report", with_keys)
    _, text = fetch(a, to)
    no_secret_in(text)
    with db(a.browser.client).sessions() as s:
        me = s.scalars(select(User.id).where(User.email == MANAGER)).one()
        assert used == [user_keys.load(s, get_settings(), me, "kraken")]
