"""Every capture point of the error log, over the API on synthetic files, and what is not logged.
A capture that fails never changes the answer. Invented values only."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from tik.api.main import create_app
from tik.config import Settings, get_settings
from tik.db.enums import ErrorKind, FeedbackStatus
from tik.db.models import ErrorLog
from tik.errorlog import CRASH_ROUTES, record_error
from tik.importers.base import ParseError
from tik.importers.kraken import KrakenLedgers
from tik.ingest import ibkr_api, kraken_api
from tik.ingest.fetch import FetchError, MissingKeysError, fetch_report
from tik.ingest.raw_store import sha256_hex
from tik.ingest.rebuild import preflight
from tik.reconcile.raw_audit import raw_audit

from ..synthetic import make_synthetic as ms
from ..test_rebuild import build, settings  # noqa: F401  (settings is a fixture)
from .test_fetches import fake_fetch, no_keys, run  # noqa: F401  (no_keys is a fixture)
from .test_rebuild_job import start as start_rebuild
from .test_routes import database, error
from .uploads import settle_one

SECRET = "Dana Levi 12-3456789"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


@pytest.fixture
def rebuild_client(settings: Settings) -> Iterator[TestClient]:  # noqa: F811
    build(settings)
    app = create_app()
    with TestClient(app) as c:
        # The staged file `build` leaves has no stored preview: the app's start resumes the import
        # queue's worker for it, and a rebuild is refused while a worker runs.
        thread = app.state.queue_thread
        if thread is not None:
            thread.join(timeout=60)
            assert not thread.is_alive()
        yield c


def logged(client: TestClient) -> list[ErrorLog]:
    with database(client).sessions() as session:
        found = list(session.scalars(select(ErrorLog).order_by(ErrorLog.id)))
        session.expunge_all()
        return found


def text(row: ErrorLog) -> str:
    return json.dumps({c.key: getattr(row, c.key) for c in ErrorLog.__table__.columns}, default=str)


def bad_kraken(wallet: str = SECRET) -> bytes:
    rows = list(ms.KRAKEN_ROWS)
    row = list(rows[0])
    row[2], row[6] = "not a time", wallet
    rows[0] = tuple(row)
    return ms.kraken_csv(rows).encode()


def upload(client: TestClient, name: str, data: bytes) -> dict[str, Any]:
    resp = client.post("/api/imports", files=[("files", (name, data))])
    assert resp.status_code == 201, resp.text
    out: dict[str, Any] = settle_one(client, resp.json()[0])
    return out


# --- upload -----------------------------------------------------------------------------------


def test_a_spreadsheet_far_too_large_has_its_own_code(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.importers import workbook

    from ..test_workbook import cell, xlsx

    monkeypatch.setattr(workbook, "MAX_CELLS", 10)
    out = upload(client, "big.xlsx", xlsx(f'<row r="1">{cell("Z1")}</row>').getvalue())
    assert out["error"]["code"] == "spreadsheet_too_large"
    assert "more than 10 cells" in out["error"]["message"]
    assert logged(client) == []  # nothing of tik's to look at


def test_a_file_nothing_recognises_is_logged_and_kept(client: TestClient) -> None:
    out = upload(client, "Dana Levi.csv", b"a,b\n1,2\n")
    assert out["error"]["code"] == "unrecognized_file"
    (row,) = logged(client)
    assert (row.kind, row.stage, row.code) == (
        ErrorKind.IMPORT_READ,
        "detect",
        "UnrecognizedFormatError",
    )
    assert row.user_id is not None and row.portfolio_id is not None
    assert row.file_sha256 == sha256_hex(b"a,b\n1,2\n")
    assert (get_settings().raw_store / f"{row.file_sha256}.csv").read_bytes() == b"a,b\n1,2\n"
    assert "Dana" not in text(row) and "Levi" not in text(row)
    mine = client.get("/api/feedback/mine").json()["errors"]
    assert [e["kind"] for e in mine] == ["import_read"]
    again = upload(client, "other name.csv", b"a,b\n1,2\n")
    assert again["error"]["code"] == "unrecognized_file"
    (row,) = logged(client)
    assert row.count == 2  # the same file, the same problem


def test_a_quarterly_policy_report_is_refused_by_design_and_not_logged(
    client: TestClient,
) -> None:
    out = upload(client, "quarter.pdf", ms.policy_quarterly_pdf())
    assert out["error"]["code"] == "policy_quarterly_not_read"
    assert logged(client) == []  # an expected answer, not a failure


def test_a_file_that_cannot_be_read_as_a_workbook_is_logged(client: TestClient) -> None:
    upload(client, "broken.xlsx", b"PK\x03\x04 not really a workbook")
    (row,) = logged(client)
    assert row.kind is ErrorKind.IMPORT_READ and row.stage in ("detect", "read")


def test_a_parse_failure_is_logged_with_where_and_nothing_of_the_file(client: TestClient) -> None:
    out = upload(client, "kraken.csv", bad_kraken())
    assert out["error"]["code"] == "parse_error"
    (row,) = logged(client)
    assert (row.kind, row.stage, row.code) == (ErrorKind.IMPORT_PARSE, "parse", "ParseError:kraken")
    assert row.location is not None and row.location["row"] == 1
    assert row.context is not None and row.context["excerpt"]["members"]
    body = text(row)
    for secret in ("Dana", "Levi", "3456789", "not a time", "kraken.csv"):
        assert secret not in body, secret
    assert (get_settings().raw_store / f"{row.file_sha256}.csv").is_file()
    # The kept file is no import: nothing lists it, and a rebuild sees nothing missing.
    assert client.get("/api/imports").json() == []
    with database(client).sessions() as session:
        assert raw_audit(session, get_settings()) == []  # nothing missing, no orphan complaint
        assert preflight(session, get_settings()) is None


def test_an_unexpected_crash_while_staging_is_logged(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr("tik.ingest.staging.ImportService.stage", boom)
    out = upload(
        client,
        "otsar_transactions.xls",
        (ms.__file__ and Path(ms.__file__).parent / "otsar_transactions.xls").read_bytes(),
    )
    assert out["error"]["code"] == "internal_error"
    (row,) = logged(client)
    assert (row.kind, row.stage, row.code) == (ErrorKind.IMPORT_PARSE, "parse", "RuntimeError")
    assert "Dana" not in text(row)


def test_expected_refusals_are_not_logged(client: TestClient) -> None:
    root = Path(ms.__file__).parent
    data = (root / "otsar_transactions.xls").read_bytes()
    first = upload(client, "otsar_transactions.xls", data)
    assert first["error"] is None
    client.post(f"/api/imports/{first['staged']['id']}/commit", json={})
    assert upload(client, "otsar_transactions.xls", data)["error"]["code"] == "already_imported"
    error(client.post("/api/imports/999/commit", json={}), 404, "import_not_found")
    assert client.get("/api/imports/999").status_code == 404
    assert logged(client) == []


# --- re-read, commit ----------------------------------------------------------------------------


def staged_kraken(client: TestClient) -> int:
    out = upload(client, "kraken.csv", ms.kraken_csv().encode())
    assert out["error"] is None, out
    return int(out["staged"]["id"])


def test_a_reread_that_breaks_a_check_is_logged(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    imp = staged_kraken(client)
    parse = KrakenLedgers.parse

    def broken(self: KrakenLedgers, file: Any) -> Any:
        return parse(self, type(file)(file.name, bad_kraken(), file.modified))

    monkeypatch.setattr(KrakenLedgers, "parse", broken)
    resp = client.patch(f"/api/imports/{imp}", json={"mappings": [
        {"raw_action": "deposit", "description": "", "type": "CASH_DEPOSIT"}]})  # fmt: skip
    error(resp, 422, "parse_error")
    (row,) = logged(client)
    assert (row.kind, row.stage) == (ErrorKind.IMPORT_PARSE, "reread")
    assert row.context is not None and row.context["institution"] == "kraken"
    assert row.file_sha256 == sha256_hex(ms.kraken_csv().encode())
    assert "Dana" not in text(row) and "not a time" not in text(row)


def test_a_reread_with_the_raw_file_gone_is_still_logged(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    imp = staged_kraken(client)
    for kept in get_settings().raw_store.iterdir():
        kept.unlink()

    def broken(*_: object, **__: object) -> None:
        raise ParseError("bad")

    monkeypatch.setattr("tik.api.routes.imports.ImportService.update", broken)
    body = {"mappings": [{"raw_action": "deposit", "description": "", "type": "CASH_DEPOSIT"}]}
    error(client.patch(f"/api/imports/{imp}", json=body), 422, "parse_error")
    (row,) = logged(client)
    assert (row.stage, row.file_sha256) == ("reread", None)


def test_a_commit_that_crashes_is_logged_once_as_a_commit_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    imp = staged_kraken(client)

    def boom(*_: object, **__: object) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr("tik.api.routes.imports.ImportService.commit", boom)
    with TestClient(client.app, raise_server_exceptions=False) as c:
        resp = c.post(f"/api/imports/{imp}/commit", json={})
    error(resp, 500, "internal_error")
    (row,) = logged(client)  # not again as a server error
    assert (row.kind, row.stage, row.code) == (ErrorKind.IMPORT_COMMIT, "commit", "RuntimeError")
    assert row.context is not None and row.context["institution"] == "kraken"
    assert SECRET not in text(row)


# --- unexpected 500s ----------------------------------------------------------------------------


def test_an_unexpected_500_keeps_the_route_template_and_who(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    imp = staged_kraken(client)

    def boom(*_: object, **__: object) -> None:
        raise KeyError(SECRET)

    monkeypatch.setattr("tik.api.routes.imports.import_out", boom)
    with TestClient(client.app, raise_server_exceptions=False) as c:
        resp = c.get(f"/api/imports/{imp}?note=Dana", headers={"X-Tik-Portfolio": "1"})
    error(resp, 500, "internal_error")
    (row,) = logged(client)
    assert (row.kind, row.stage, row.code) == (ErrorKind.SERVER_ERROR, "request", "KeyError")
    assert row.route == "/api/imports/{import_id}"
    assert row.user_id is not None and row.portfolio_id == 1
    body = text(row)
    assert f"/imports/{imp}" not in body and "Dana" not in body and "note" not in body


def test_a_500_without_a_resolvable_portfolio_is_still_logged(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise ValueError("x")

    imp = staged_kraken(client)
    monkeypatch.setattr("tik.api.routes.imports.import_out", boom)
    with TestClient(client.app, raise_server_exceptions=False) as c:
        c.get(f"/api/imports/{imp}", headers={"X-Tik-Portfolio": "999"})  # not theirs: 404
        c.get(f"/api/imports/{imp}", headers={"X-Tik-Portfolio": "abc"})  # not a number: 422
        c.get(f"/api/imports/{imp}")  # the only portfolio
    (row,) = logged(client)
    assert row.kind is ErrorKind.SERVER_ERROR and row.portfolio_id == 1


def test_client_errors_are_never_logged(client: TestClient) -> None:
    assert client.get("/api/nothing-here").status_code == 404
    assert client.post("/api/imports").status_code == 422
    assert logged(client) == []


def test_a_failing_capture_leaves_the_answer_as_it_was(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    imp = staged_kraken(client)

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr("tik.errorlog._write", broken)
    out = upload(client, "kraken.csv", bad_kraken())
    assert out["error"]["code"] == "parse_error" and SECRET not in out["error"]["message"]
    monkeypatch.setattr("tik.api.routes.imports.import_out", broken)
    with TestClient(client.app, raise_server_exceptions=False) as c:
        error(c.get(f"/api/imports/{imp}"), 500, "internal_error")
    assert logged(client) == []


def test_capture_can_be_turned_off_in_one_place(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.errorlog.enabled", lambda: False)
    upload(client, "x.csv", b"a,b\n")
    assert logged(client) == []


# --- price files, rebuild, fetch ----------------------------------------------------------------


def test_a_maya_file_that_cannot_be_read_is_logged_but_not_kept(client: TestClient) -> None:
    huge = (ms.MAYA_HEADER + "\r\n" + "x" * 200_000 + "\r\n").encode("utf-8-sig")
    out = upload(client, "maya.csv", huge)
    assert out["error"]["code"] == "maya_invalid"
    (row,) = logged(client)
    assert (row.kind, row.stage) == (ErrorKind.PRICE_FILE_FAILED, "price_file")
    assert row.code == "MayaError:maya" or row.code.startswith("Maya")
    assert not (get_settings().raw_store).exists() or list(get_settings().raw_store.iterdir()) == []
    assert "xxxx" not in text(row)


def test_an_unknown_fund_is_a_question_not_an_error(client: TestClient) -> None:
    out = upload(client, "maya.csv", ms.maya_prices_csv(fund="7654321"))
    assert out["error"]["code"] == "maya_unknown_fund"
    assert logged(client) == []


def test_a_crash_reading_a_price_or_track_file_is_logged(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr("tik.api.routes.imports.maya.preview", boom)
    assert upload(client, "maya.csv", ms.maya_prices_csv())["error"]["code"] == "internal_error"
    monkeypatch.setattr("tik.api.routes.imports.pension_tracks.preview", boom)
    track = (Path(ms.__file__).parent / "pensia_tracks_2024.csv").read_bytes()
    assert upload(client, "tracks.csv", track)["error"]["code"] == "internal_error"
    kinds = [(r.kind, r.stage) for r in logged(client)]
    assert kinds == [
        (ErrorKind.PRICE_FILE_FAILED, "price_file"),
        (ErrorKind.SERVER_ERROR, "request"),
    ]


def test_a_failed_rebuild_is_logged(
    rebuild_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise ValueError(SECRET)

    monkeypatch.setattr("tik.api.routes.admin.rebuild", boom)
    job = start_rebuild(rebuild_client)
    assert job["status"] == "failed"
    (row,) = logged(rebuild_client)
    assert (row.kind, row.stage, row.code) == (ErrorKind.REBUILD_FAILED, "rebuild", "ValueError")
    assert row.portfolio_id == 1 and SECRET not in text(row)


def test_a_rebuild_that_cannot_start_is_not_logged(
    rebuild_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.ingest.rebuild import RebuildRefused

    def refuse(*_: object, **__: object) -> None:
        raise RebuildRefused(["a file is missing"])

    monkeypatch.setattr("tik.api.routes.admin.rebuild", refuse)
    assert start_rebuild(rebuild_client)["status"] == "failed"
    assert logged(rebuild_client) == []


def test_a_failed_fetch_keeps_only_the_brokers_codes(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    no_keys: None,  # noqa: F811
) -> None:
    from .test_fetches import prime

    prime(client, "kraken")
    fake_fetch(
        monkeypatch,
        FetchError(f"Kraken: EAPI:Invalid key {SECRET}", ("EAPI:Invalid key", f"{SECRET} 12")),
    )
    job = run(client, "kraken")
    assert (job["status"], job["error_code"]) == ("failed", "fetch_failed")
    (row,) = logged(client)
    assert (row.kind, row.stage, row.code) == (ErrorKind.FETCH_FAILED, "fetch", "FetchError")
    assert row.context == {"institution": "kraken", "codes": ["EAPI:Invalid key"]}
    assert SECRET not in text(row) and row.portfolio_id == 1


def test_missing_keys_are_not_an_error_to_log(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    no_keys: None,  # noqa: F811
) -> None:
    from .test_fetches import prime

    prime(client, "kraken")
    fake_fetch(monkeypatch, MissingKeysError("kraken", "set the keys"))
    assert run(client, "kraken")["error_code"] == "keys_missing"
    assert logged(client) == []


def test_a_fetched_report_that_cannot_be_read_is_logged_and_kept(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    no_keys: None,  # noqa: F811
) -> None:
    from .test_fetches import prime

    prime(client, "kraken")
    junk = b"<nothing/>"
    fake_fetch(monkeypatch, ("kraken-spot-ledgers-2025-01-01-2025-09-01.csv", junk))
    assert run(client, "kraken")["error_code"] == "stage_failed"
    (row,) = logged(client)
    assert (row.kind, row.stage) == (ErrorKind.IMPORT_READ, "detect")
    assert row.file_sha256 == sha256_hex(junk) and row.context is not None
    assert row.context["institution"] == "kraken"


def test_an_unexpected_fetch_crash_is_logged(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    no_keys: None,  # noqa: F811
) -> None:
    from .test_fetches import prime

    prime(client, "kraken")
    fake_fetch(monkeypatch, RuntimeError(SECRET))
    assert run(client, "kraken")["error_code"] == "internal_error"
    (row,) = logged(client)
    assert (row.kind, row.code) == (ErrorKind.FETCH_FAILED, "RuntimeError")


def test_the_brokers_error_codes_travel_from_each_api() -> None:
    def kraken_fails(*_: Any, **__: Any) -> Any:
        raise kraken_api.KrakenApiError("Kraken: EAPI:Invalid key", ("EAPI:Invalid key",))

    def ibkr_fails(*_: Any, **__: Any) -> Any:
        raise ibkr_api.IbkrApiError("IBKR: nope (code 1018)", ("ibkr:1018",))

    def odd(*_: Any, **__: Any) -> Any:
        raise KeyError("x")

    import tik.ingest.fetch as fetch

    for patch, source, expected in (
        (kraken_fails, "kraken", ("EAPI:Invalid key",)),
        (odd, "kraken", ("type:KeyError",)),
    ):
        mp = pytest.MonkeyPatch()
        mp.setattr(kraken_api, "read_keys", lambda _env: ("k", "s"))
        mp.setattr(kraken_api, "signed_post", lambda *_: None)
        mp.setattr(kraken_api, "fetch_ledger", patch)
        with pytest.raises(FetchError) as caught:
            fetch_report(source, env_file=Path("/nonexistent"))
        mp.undo()
        assert caught.value.codes == expected
    mp = pytest.MonkeyPatch()
    mp.setattr(ibkr_api, "read_keys", lambda _env: ("t", "q"))
    mp.setattr(ibkr_api, "fetch_statement", ibkr_fails)
    with pytest.raises(FetchError) as caught:
        fetch.fetch_report("ibkr", env_file=Path("/nonexistent"))
    mp.undo()
    assert caught.value.codes == ("ibkr:1018",)


def test_the_apis_attach_codes_to_their_own_errors() -> None:
    def post(path: str, data: dict[str, str]) -> dict[str, Any]:
        return {"error": ["EAPI:Invalid key"]}

    import base64

    signed = kraken_api.signed_post("k", base64.b64encode(b"s").decode())
    assert signed is not None  # the real call needs the network: the shape is tested below
    error_ = ParseError("x")
    assert str(error_) == "x"

    def get(endpoint: str, params: dict[str, str]) -> bytes:
        return (
            b"<FlexStatementResponse><Status>Fail</Status>"
            b"<ErrorCode>1018</ErrorCode></FlexStatementResponse>"
        )

    with pytest.raises(ibkr_api.IbkrApiError) as caught:
        ibkr_api.fetch_statement("t", "q", get=get, wait=0)
    assert caught.value.codes == ("ibkr:1018",)

    def odd(endpoint: str, params: dict[str, str]) -> bytes:
        return b"<R><Status>Fail</Status><ErrorCode>ab-1</ErrorCode></R>"

    with pytest.raises(ibkr_api.IbkrApiError) as odd_caught:
        ibkr_api.fetch_statement("t", "q", get=odd, wait=0)
    assert odd_caught.value.codes == ()


def test_a_fetch_the_user_started_is_theirs(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    no_keys: None,  # noqa: F811
) -> None:
    from .test_fetches import prime

    prime(client, "kraken")
    fake_fetch(monkeypatch, FetchError("x", ("EAPI:Invalid key",)))
    run(client, "kraken")
    (row,) = logged(client)
    assert row.user_id is not None and row.user_id == client.get("/api/me").json()["id"]
    assert [e["kind"] for e in client.get("/api/feedback/mine").json()["errors"]] == [
        "fetch_failed"
    ]


def test_a_rebuild_the_user_started_is_theirs(
    rebuild_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise ValueError("x")

    monkeypatch.setattr("tik.api.routes.admin.rebuild", boom)
    start_rebuild(rebuild_client)
    (row,) = logged(rebuild_client)
    assert row.user_id is not None
    assert len(rebuild_client.get("/api/feedback/mine").json()["errors"]) == 1


def request_with(scope: dict[str, Any]) -> Any:
    from starlette.requests import Request

    return Request({"type": "http", "headers": [], **scope})


def test_the_route_template_names_parameters_and_never_keeps_a_value() -> None:
    from tik.api.errors import route_template

    hit = {"route": object(), "path": "/api/imports/5", "path_params": {"import_id": 5}}
    assert route_template(request_with(hit)) == "/api/imports/{import_id}"
    assert route_template(request_with({"path": "/x"})) is None  # no route matched
    spanning = {"route": object(), "path": "/api/files/a/b.csv", "path_params": {"p": "a/b.csv"}}
    assert route_template(request_with(spanning)) is None  # a value spanning segments


def test_a_capture_that_itself_breaks_is_silent() -> None:
    from tik.api.errors import _capture

    _capture(object(), RuntimeError(SECRET))  # type: ignore[arg-type]


# --- a busy database (old#215) ---------------------------------------------------------------


@pytest.mark.sqlite_only
def test_a_500_answers_promptly_while_the_database_is_locked(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    imp = staged_kraken(client)

    def boom(*_: object, **__: object) -> None:
        raise KeyError("x")

    monkeypatch.setattr("tik.api.routes.imports.import_out", boom)
    holder = sqlite3.connect(get_settings().data_dir / "tik.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with TestClient(client.app, raise_server_exceptions=False) as c:
            started = time.monotonic()
            resp = c.get(f"/api/imports/{imp}")
            took = time.monotonic() - started
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    error(resp, 500, "internal_error")
    assert took < 3
    assert logged(client) == []


# --- screen crashes (old#138) ----------------------------------------------------------------

CRASH = {"type": "TypeError", "path": "shell > page:returns", "route": "/returns"}


def test_a_screen_crash_stores_only_its_type_path_and_route(client: TestClient) -> None:
    for _ in range(2):
        assert client.post("/api/errors/client", json=CRASH).status_code == 204
    (row,) = logged(client)
    assert (row.kind, row.stage, row.code) == (ErrorKind.CLIENT_CRASH, "render", "TypeError")
    assert (row.route, row.context, row.count) == ("/returns", {"path": CRASH["path"]}, 2)
    assert row.user_id is not None and row.portfolio_id == 1
    assert row.trace is None and row.location is None and row.file_sha256 is None


def test_a_screen_crash_without_a_portfolio_is_still_recorded(client: TestClient) -> None:
    resp = client.post("/api/errors/client", json=CRASH, headers={"X-Tik-Portfolio": "999"})
    assert resp.status_code == 204
    (row,) = logged(client)
    assert row.portfolio_id is None


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "Type Error"},
        {"type": "1Error"},
        {"type": "E" * 61},
        {"path": "Shell"},
        {"path": "shell >page"},
        {"path": " > ".join(["a"] * 9)},
        {"path": "shell > page:" + "a" * 40},
        {"route": "/securities/123"},
        {"route": "returns"},
        {"route": "/a?b=c"},
        {"message": "secret 1234"},  # extra fields are refused, never dropped silently
        {"stack": "at x (file.js:1)"},
    ],
)
def test_a_malformed_screen_crash_is_refused_and_stores_nothing(
    client: TestClient, bad: dict[str, str]
) -> None:
    resp = client.post("/api/errors/client", json={**CRASH, **bad})
    error(resp, 422, "invalid_request")
    assert logged(client) == []


def test_a_screen_crash_on_a_route_the_app_has_no_page_for_is_refused(client: TestClient) -> None:
    for route in ("/made-up", "/returns/x", "/securities/:key"):
        resp = client.post("/api/errors/client", json={**CRASH, "route": route})
        error(resp, 422, "invalid_request")
    assert logged(client) == []


def test_the_crash_routes_are_the_frontends_pages_and_its_fallback() -> None:
    root = Path(__file__).resolve().parents[3] / "frontend" / "src"
    nav = (root / "shell" / "nav.ts").read_text()
    pages = re.search(r"export const PAGES[^=]*= \[(.*?)\];", nav, re.S)
    assert pages is not None
    paths = set(re.findall(r'path: "([^"]+)"', pages.group(1)))
    assert '?? "/not-found"' in (root / "feedback" / "crashReport.ts").read_text()
    assert paths and paths | {"/not-found"} == CRASH_ROUTES


def test_new_screen_crashes_past_the_cap_are_dropped_but_known_ones_still_count(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.api.routes.feedback.CRASH_OPEN_CAP", 2)
    for name in ("TypeError", "RangeError", "SyntaxError"):
        assert client.post("/api/errors/client", json={**CRASH, "type": name}).status_code == 204
    assert [r.code for r in logged(client)] == ["TypeError", "RangeError"]
    assert client.post("/api/errors/client", json=CRASH).status_code == 204
    assert [r.count for r in logged(client)] == [2, 1]
    # A closed row no longer counts against the cap.
    with database(client).sessions() as session:
        session.execute(
            update(ErrorLog)
            .where(ErrorLog.code == "RangeError")
            .values(status=FeedbackStatus.DONE, pr=1, closed_at=datetime.now(UTC))
        )
        session.commit()
    assert (
        client.post("/api/errors/client", json={**CRASH, "type": "SyntaxError"}).status_code == 204
    )
    assert [r.code for r in logged(client)] == ["TypeError", "RangeError", "SyntaxError"]


def test_the_crash_cap_is_per_user_and_leaves_other_kinds_alone(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.api.routes.feedback.CRASH_OPEN_CAP", 1)
    assert client.post("/api/errors/client", json=CRASH).status_code == 204
    with database(client).sessions() as session:
        other = session.scalars(select(ErrorLog)).one().user_id
    db = database(client)
    record_error(db, kind=ErrorKind.CLIENT_CRASH, stage="render", code="RangeError",
                 route="/returns", path="shell", user_id=None, cap=1)  # fmt: skip
    record_error(db, kind=ErrorKind.SERVER_ERROR, stage="request", code="KeyError",
                 user_id=other, cap=1)  # fmt: skip
    assert [r.code for r in logged(client)] == ["TypeError", "RangeError", "KeyError"]
