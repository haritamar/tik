"""An assistant sends an original file and a person approves it (docs/plan/21, "An original file"):
the address, what it takes and refuses, and how each kind of file waits on Data. Invented."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from starlette.requests import ClientDisconnect, Request

from tik import sent_files
from tik.api.routes import sent_files as route
from tik.config import get_settings
from tik.db.enums import ErrorKind, ImportStatus, PriceUnit, Role, SecurityKind, SentStatus
from tik.db.models import Connection, ConnectorFile, ErrorLog, Import, Security
from tik.ingest.raw_store import raw_store

from ..synthetic import make_synthetic as ms
from .connector import SITE, Assistant
from .test_auth import db, error, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import MANAGER, OTHER, a, b, back_in_time, documents, pid, share  # noqa: F401
from .test_connector_rows import account, get, imports, prepared, ready, stage  # noqa: F401
from .test_imports import SYNTHETIC
from .test_people import ADMIN, Browser
from .test_price_files import hold
from .test_properties import TAX_DEALS
from .test_properties import add as add_home
from .uploads import previews_made

pytestmark = pytest.mark.postgres  # access control, locks and the queue

REPORT = (SYNTHETIC / "excellence_holdings.xlsx").read_bytes()
PRICES = ms.maya_prices_csv()


@pytest.fixture
def boss(b: Browser, documents: Any) -> Assistant:
    """As `ready`, for tik's admin, who alone saves prices."""
    b.enter(ADMIN)
    b.portfolio()
    made = Assistant(b)
    made.connect(pid(b), "prepare")
    return made


def ask(a: Assistant, name: str = "report.xlsx") -> dict[str, Any]:
    resp = a.call("send_file", file_name=name)
    assert resp.status_code == 200, resp.text
    found = resp.json()["result"]
    assert found["isError"] is False, found
    data = found["structuredContent"]
    assert isinstance(data, dict)
    return data


def refusal(a: Assistant) -> str:
    found = a.call("send_file", file_name="r.xlsx").json()["result"]
    assert found["isError"] is True, found
    return str(found["content"][0]["text"])


def post(a: Assistant, address: str, data: bytes = REPORT, **headers: str) -> Any:
    """As `curl` does: no cookie, no token and none of the app's headers."""
    with a._alone() as client:
        return client.post(address.removeprefix(SITE), content=data, headers=headers)


def send(a: Assistant, data: bytes = REPORT, name: str = "report.xlsx") -> dict[str, Any]:
    resp = post(a, ask(a, name)["address"], data)
    assert resp.status_code == 201, resp.text
    assert resp.headers["cache-control"] == "no-store"
    previews_made()
    found = resp.json()
    assert isinstance(found, dict)
    return found


def places(a: Assistant) -> list[ConnectorFile]:
    with db(a.browser.client).sessions() as s:
        return list(s.scalars(select(ConnectorFile).order_by(ConnectorFile.id)))


def fund(a: Assistant) -> None:
    with db(a.browser.client).sessions.begin() as s:
        sec = Security(tase_number=ms.MAYA_FUND, name="Maya fund", currency="ILS",
                       price_unit=PriceUnit.AGOROT, kind=SecurityKind.MUTUAL_FUND)  # fmt: skip
        s.add(sec)
        s.flush()
        hold(s, pid(a.browser), sec)


# --- a report ------------------------------------------------------------------------------------


def test_a_report_waits_on_data_like_an_upload(ready: Assistant) -> None:
    a = ready
    found = ask(a, "holdings.xlsx")
    assert found["address"].startswith(f"{SITE}/api/connector/files/")
    assert found["address"] in found["command"] and found["most_bytes"] == 50 * 1024 * 1024
    assert prepared(a) == []  # an address isn't a file
    resp = post(a, found["address"])
    previews_made()
    assert resp.status_code == 201 and resp.json()["id"] == found["id"]
    assert "approves it at https://testserver/#/data?portfolio=" in resp.json()["message"]
    [imp] = imports(a)
    assert imp.status is ImportStatus.STAGED and imp.file_name == "holdings.xlsx"
    shown = get(a, f"/api/imports/{imp.id}")
    assert shown["sent_by"] == {"assistant": "Helper", "fetched": False}
    [mine] = prepared(a)
    assert (mine["id"], mine["status"]) == (found["id"], "waiting")
    assert "holdings.xlsx" in mine["what"] and "holdings, of" in mine["says"]
    assert get(a, "/api/imports/sent") == []  # that list is of the kinds that make no import

    saved = a.browser.client.post(f"/api/imports/{imp.id}/commit", json={})
    assert saved.status_code == 200, saved.text
    assert prepared(a)[0]["status"] == "saved"
    send(a)  # the same file again: refused by the worker, as an upload of it is
    first, second = prepared(a)[0], prepared(a)[1]
    assert (first["status"], second["status"]) == ("failed", "saved")
    assert "has this same file already" in first["says"]


def test_a_person_discards_it(ready: Assistant) -> None:
    send(ready)
    [imp] = imports(ready)
    assert ready.browser.client.delete(f"/api/imports/{imp.id}").status_code in (200, 204)
    assert prepared(ready)[0]["status"] == "declined"


def test_what_tik_cant_read_says_so_and_nothing_of_the_file(ready: Assistant) -> None:
    send(ready, b"secret words,1\n2,3\n", "x.csv")
    [mine] = prepared(ready)
    assert mine["status"] == "failed" and "secret" not in str(mine)


def test_it_waits_longer_than_an_upload_and_then_ends(ready: Assistant) -> None:
    send(ready)
    back_in_time(ready.browser, Import.imported_at, timedelta(days=20))
    back_in_time(ready.browser, Import.ready_at, timedelta(days=20))
    assert get(ready, "/api/imports")[0]["status"] == "staged"
    stage(ready, account(ready))  # any new batch lets the old go
    assert imports(ready)[0].status is ImportStatus.STAGED
    back_in_time(ready.browser, Import.imported_at, timedelta(days=11))
    back_in_time(ready.browser, Import.ready_at, timedelta(days=11))
    ask(ready)
    assert imports(ready)[0].status is ImportStatus.DISCARDED
    assert next(p for p in prepared(ready) if p["id"].startswith("file-"))["status"] == "ended"


# --- the address ---------------------------------------------------------------------------------


def test_an_address_takes_one_file_once(ready: Assistant) -> None:
    address = ask(ready)["address"]
    assert post(ready, address).status_code == 201
    error(post(ready, address), 404, "address_not_open")
    error(post(ready, address, b"other"), 404, "address_not_open")
    previews_made()
    assert len(imports(ready)) == 1


def test_an_address_ends(ready: Assistant) -> None:
    address = ask(ready)["address"]
    back_in_time(ready.browser, ConnectorFile.until, sent_files.LASTS)
    error(post(ready, address), 404, "address_not_open")
    error(post(ready, f"{SITE}/api/connector/files/never-given"), 404, "address_not_open")
    assert imports(ready) == []
    back_in_time(ready.browser, ConnectorFile.until, timedelta(days=2))
    ask(ready)
    assert len(places(ready)) == 1  # the old one is forgotten


def test_the_address_itself_is_not_stored(ready: Assistant) -> None:
    secret = ask(ready)["address"].rsplit("/", 1)[1]
    [place] = places(ready)
    assert secret not in str({c.key: getattr(place, c.key) for c in place.__table__.columns})


@pytest.mark.parametrize("change", ["permission", "role", "ended", "portfolio"])
def test_what_changed_since_it_was_given_stops_it(ready: Assistant, change: str) -> None:
    """The connection may prepare for one portfolio, which its address stays with."""
    a, address = ready, ask(ready)["address"]
    if change == "role":
        share(a.browser, OTHER, Role.MANAGE)
        share(a.browser, MANAGER, Role.VIEW)
    elif change == "ended":
        [of] = a.browser.client.get("/api/connector/connections").json()
        assert a.browser.client.delete(f"/api/connector/connections/{of['id']}").is_success
    else:
        elsewhere = a.browser.client.post("/api/portfolios", json={"name": "Second"}).json()["id"]
        with db(a.browser.client).sessions.begin() as s:
            connection = s.scalars(select(Connection)).one()
            if change == "permission":
                connection.allowed = "read"
            else:
                connection.portfolio_id = elsewhere
    error(post(a, address), 404, "address_not_open")
    assert imports(a) == []


def test_what_ends_while_the_file_is_on_its_way_stops_it(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, address, real = ready, ask(ready)["address"], route.lock_portfolio

    def meanwhile(session: Any, portfolio: Any) -> None:
        real(session, portfolio)
        session.scalars(select(Connection)).one().allowed = "read"
        session.flush()

    monkeypatch.setattr(route, "lock_portfolio", meanwhile)
    error(post(a, address), 404, "address_not_open")
    assert imports(a) == []


def test_no_database_connection_is_held_while_a_file_arrives(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A few slow uploads would leave none for the rest of tik."""
    address, held, real = ask(ready)["address"], [], Request.stream
    pool: Any = db(ready.browser.client).engine.pool

    async def slow(self: Request) -> AsyncIterator[bytes]:
        async for part in real(self):
            held.append(pool.checkedout())
            yield part

    monkeypatch.setattr(Request, "stream", slow)
    assert post(ready, address).status_code == 201
    assert held and set(held) == {0}


def test_a_file_that_takes_too_long_is_refused(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stalls(self: Request) -> AsyncIterator[bytes]:
        await asyncio.sleep(30)
        yield b"x"

    address = ask(ready)["address"]
    monkeypatch.setattr(sent_files, "LASTS", timedelta(milliseconds=50))
    monkeypatch.setattr(Request, "stream", stalls)
    error(post(ready, address), 404, "address_not_open")
    assert imports(ready) == []


def test_an_upload_that_is_cut_is_no_error_of_tiks(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cut(self: Request) -> AsyncIterator[bytes]:
        yield b"x"
        raise ClientDisconnect

    address = ask(ready)["address"]
    monkeypatch.setattr(Request, "stream", cut)
    error(post(ready, address), 400, "upload_cut")
    with db(ready.browser.client).sessions() as s:
        assert s.scalars(select(ErrorLog)).all() == []


def test_nothing_is_taken_during_a_rebuild(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    address = ask(ready)["address"]
    with monkeypatch.context() as during:
        during.setattr("tik.api.guard.rebuild_active", lambda session: True)
        error(post(ready, address), 409, "rebuild_running")
    assert post(ready, address).status_code == 201  # the address wasn't used up


def rebuild_begins_meanwhile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing runs when the address is used, and a rebuild does once the file is there."""
    real = Request.stream

    async def stream(self: Request) -> AsyncIterator[bytes]:
        async for part in real(self):
            yield part
        monkeypatch.setattr(route, "rebuild_active", lambda session: True)

    monkeypatch.setattr(Request, "stream", stream)


def test_a_rebuild_that_begins_while_the_file_is_on_its_way(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sent_files, "MOST", 1)
    address = ask(ready)["address"]
    assert "already wait" in refusal(ready)
    with monkeypatch.context() as during:
        rebuild_begins_meanwhile(during)
        refused = post(ready, address)
    error(refused, 409, "rebuild_running")
    assert "call send_file again for a new address" in refused.json()["message"]
    assert imports(ready) == []
    [place] = places(ready)
    assert place.status is SentStatus.ADDRESS
    assert prepared(ready) == []  # tik didn't refuse the file: nothing says it failed
    error(post(ready, address), 404, "address_not_open")
    again = send(ready)  # its place was given back at once
    [mine] = prepared(ready)
    assert (mine["id"], mine["status"]) == (again["id"], "waiting")


def test_a_rebuild_that_holds_the_database_gets_the_same_answer(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On SQLite nothing is written while a rebuild runs: the place ends by its time."""

    def locked(sent: ConnectorFile, now: datetime) -> None:
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    address = ask(ready)["address"]
    with monkeypatch.context() as during:
        rebuild_begins_meanwhile(during)
        during.setattr(sent_files, "give_back", locked)
        error(post(ready, address), 409, "rebuild_running")
    [place] = places(ready)
    assert place.status is SentStatus.ADDRESS and place.until > datetime.now(UTC)
    assert prepared(ready) == []


def test_a_transactions_report_is_told_by_its_period(ready: Assistant) -> None:
    send(ready, (SYNTHETIC / "otsar_transactions.xls").read_bytes(), "o.xls")
    assert " to " in prepared(ready)[0]["says"]


def test_only_who_may_prepare_gets_an_address(a: Assistant) -> None:
    a.connect(pid(a.browser))
    a.call("send_file", file_name="r.xlsx")
    assert places(a) == []


def test_the_size_is_datas(ready: Assistant, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sent_files, "MOST_BYTES", 2 * 1024 * 1024)
    address = ask(ready)["address"]
    big = b"x" * (2 * 1024 * 1024 + 1)
    refused = post(ready, address, big)
    error(refused, 413, "file_too_large")
    assert "2 MB" in refused.text
    # It said its size, so it was refused before it was read: the address still takes another.
    with ready._alone() as client:
        resp = client.post(address.removeprefix(SITE), content=iter([big]))  # says no size
    error(resp, 413, "file_too_large")
    error(post(ready, address), 404, "address_not_open")
    assert imports(ready) == []


def test_a_server_that_takes_less_in_one_request_says_so(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(get_settings()), "direct_upload_max_bytes", 1024 * 1024, raising=False)
    assert sent_files.most_bytes(get_settings()) == 1024 * 1024


# --- how many ------------------------------------------------------------------------------------


def test_the_limit_counts_addresses_and_files_and_not_batches(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sent_files.MOST == 50
    monkeypatch.setattr(sent_files, "MOST", 3)
    a, to = ready, account(ready)
    own = (SYNTHETIC / "otsar_transactions.xls").read_bytes()
    a.browser.client.post("/api/imports", files=[("files", ("own.xls", own))])
    previews_made()  # the person's own don't count
    send(a)
    send(a, b"a,b\n1,2\n", "junk.csv")  # a failed one is on Data until it is dismissed
    address = ask(a)["address"]
    assert "3 files that assistants sent" in refusal(a)
    stage(a, to)  # a batch is still taken
    assert post(a, address, (SYNTHETIC / "kraken_ledgers.zip").read_bytes()).status_code == 201
    previews_made()
    assert "3 files that assistants sent" in refusal(a)
    failed = next(i for i in imports(a) if i.status is ImportStatus.FAILED)
    a.browser.client.delete(f"/api/imports/{failed.id}")
    ask(a)
    assert "3 files" in refusal(a)
    back_in_time(a.browser, ConnectorFile.until, sent_files.LASTS)
    ask(a)  # an address whose time ended gives its place back


def test_fifty_files_wait_and_a_batch_is_still_taken(ready: Assistant) -> None:
    now = datetime.now(UTC)
    with db(ready.browser.client).sessions.begin() as s:
        connection = s.scalars(select(Connection)).one()
        for n in range(50):
            s.add(ConnectorFile(
                key_hash=f"{n:064}", portfolio_id=connection.portfolio_id,
                user_id=connection.user_id, connection_id=connection.id, assistant="Helper",
                file_name="p.csv", created_at=now, until=now, used_at=now, kind="prices",
                status=SentStatus.WAITING, raw_path="x",
            ))  # fmt: skip
    assert "50 files that assistants sent" in refusal(ready)
    stage(ready, account(ready))


# --- the kinds that make no import ---------------------------------------------------------------


def test_a_price_file_waits_until_it_is_saved(boss: Assistant) -> None:
    a, client = boss, boss.browser.client
    fund(a)
    before = len(imports(a))
    sent = send(a, PRICES, "prices.csv")
    assert len(imports(a)) == before
    [waits] = get(a, "/api/imports/sent")
    assert (waits["kind"], waits["file_name"], waits["assistant"]) == (
        "prices", "prices.csv", "Helper")  # fmt: skip
    read = get(a, f"/api/imports/sent/{waits['id']}")
    assert read["prices"]["new_days"] == 10
    [mine] = prepared(a)
    assert (mine["id"], mine["status"]) == (sent["id"], "waiting")
    save = f"/api/imports/prices/{read['prices']['key']}/commit"
    assert client.post(save).status_code == 200
    assert get(a, "/api/imports/sent") == [] and prepared(a)[0]["status"] == "saved"
    error(client.get(f"/api/imports/sent/{waits['id']}"), 404, "sent_file_not_found")


def test_a_price_file_is_discarded(boss: Assistant) -> None:
    fund(boss)
    send(boss, PRICES, "prices.csv")
    [waits] = get(boss, "/api/imports/sent")
    url = f"/api/imports/sent/{waits['id']}"
    assert boss.browser.client.delete(url).status_code == 204
    error(boss.browser.client.delete(url), 404, "sent_file_not_found")
    assert prepared(boss)[0]["status"] == "declined"


def test_a_list_of_homes_sold_waits_and_its_copy_goes(ready: Assistant) -> None:
    a, client = ready, ready.browser.client
    home = add_home(client, city="Haifa", area_sqm="70", index_series=None)["account_id"]
    send(a, TAX_DEALS, "deals.xls")
    [waits] = get(a, "/api/imports/sent")
    read = get(a, f"/api/imports/sent/{waits['id']}")["sales"]
    assert read["suggested"] == home
    path = places(a)[0].raw_path
    store = raw_store(get_settings())
    assert path is not None and store.get(path) == TAX_DEALS

    url = f"/api/properties/{home}/sales"
    shown = client.post(f"{url}/preview", json={"sales": read["sales"]}).json()
    body = {"sales": read["sales"], "amount": shown["amount"], "sent_file": waits["id"],
            "agreed": [c["key"] for c in shown["checks"] if c["asks"]]}  # fmt: skip
    error(client.post(url, json=body | {"agreed": []}), 409, "sales_unanswered")
    assert len(get(a, "/api/imports/sent")) == 1
    assert client.post(url, json=body).status_code == 200
    previews_made()
    assert get(a, "/api/imports/sent") == [] and prepared(a)[0]["status"] == "saved"
    with pytest.raises(FileNotFoundError):
        store.get(path)


def test_one_that_waits_too_long_ends(boss: Assistant) -> None:
    fund(boss)
    send(boss, PRICES, "prices.csv")
    back_in_time(boss.browser, ConnectorFile.used_at, timedelta(days=31))
    ask(boss)
    assert get(boss, "/api/imports/sent") == [] and prepared(boss)[0]["status"] == "ended"


def test_what_data_refuses_at_once_is_refused_and_nothing_kept(boss: Assistant) -> None:
    def refused(data: bytes, code: str) -> str:
        resp = post(boss, ask(boss)["address"], data)
        error(resp, 422, code)
        assert "Nothing of it was kept" in resp.text
        return str(resp.text)

    refused(b"", "empty_file")
    assert "doesn't hold" in refused(PRICES, "maya_unknown_fund")
    assert "no property" in refused(TAX_DEALS, "sales_no_property")
    wrong = PRICES.replace(PRICES.splitlines()[-1], b"x")
    said = post(boss, ask(boss)["address"], wrong)
    error(said, 422, "maya_invalid")
    assert "line" not in said.json()["message"]
    assert {p.status for p in places(boss)} == {SentStatus.REFUSED}
    listed = prepared(boss)
    assert len(listed) == 4
    for mine in listed:  # the same of each: nothing of the file or of what the portfolio has
        assert mine["status"] == "failed"
        assert mine["says"] == (
            "tik didn't take it, and kept nothing of it. The answer to its upload said why"
        )
    with db(boss.browser.client).sessions() as s:
        logged = s.scalars(select(ErrorLog).where(ErrorLog.kind == ErrorKind.PRICE_FILE_FAILED))
        assert all(e.file_sha256 is None for e in logged)
    assert get(boss, "/api/imports/sent") == []


def test_a_price_file_is_taken_only_from_the_admin(ready: Assistant) -> None:
    fund(ready)
    error(post(ready, ask(ready)["address"], PRICES), 422, "admin_file")
    assert get(ready, "/api/imports/sent") == []


def test_a_pension_track_file_is_the_admins(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.api.routes import imports as routes

    monkeypatch.setattr(routes.pension_tracks, "looks_like_track_file", lambda data: True)
    error(post(ready, ask(ready)["address"]), 422, "admin_file")


# --- who sees it ---------------------------------------------------------------------------------


def test_only_the_portfolios_manager_opens_and_discards_it(boss: Assistant) -> None:
    fund(boss)
    send(boss, PRICES, "prices.csv")
    [waits] = get(boss, "/api/imports/sent")
    client = boss.browser.client
    second = client.post("/api/portfolios", json={"name": "Second"}).json()["id"]
    headers = {"X-Tik-Portfolio": str(second)}
    url = f"/api/imports/sent/{waits['id']}"
    assert client.get("/api/imports/sent", headers=headers).json() == []
    error(client.get(url, headers=headers), 404, "sent_file_not_found")
    error(client.delete(url, headers=headers), 404, "sent_file_not_found")
