"""The import flow over the API, on the synthetic files: upload, settle, review, commit."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.api import previews, warming
from tik.api.import_queue import refresh_due
from tik.api.main import create_app
from tik.api.routes import imports as import_routes
from tik.config import get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    CurrencySource,
    ImportStatus,
    Institution,
    ReportKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    ActionMapping,
    HoldingsSnapshot,
    Import,
    Security,
    StagedTransaction,
    Transaction,
)
from tik.importers.kraken import LOCAL_TZ
from tik.ingest.queue import mark_all_previews_due
from tik.ingest.staging import ImportError_, ImportService, Preview, ReplacedError
from tik.notes import Note

from ..synthetic import make_synthetic as ms
from .test_routes import database, error
from .uploads import settled

pytestmark = pytest.mark.stored_figures  # checked on Postgres (old#541, old#557)

SYNTHETIC = Path(__file__).parents[1] / "synthetic"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def recompute(client: TestClient) -> None:
    """What the worker does after something a preview reads changed behind the app (a row put in
    the database by hand, a method patched): every staged preview is marked due and recomputed."""
    db = database(client)
    with db.sessions() as session:
        mark_all_previews_due(session)
        session.commit()
    skipped: set[int] = set()
    while refresh_due(db, get_settings(), skipped):
        pass
    assert not skipped


def upload(client: TestClient, *names: str, **extra: bytes) -> dict[str, dict[str, Any]]:
    files = [("files", (n, (SYNTHETIC / n).read_bytes())) for n in names]
    files += [("files", (n, data)) for n, data in extra.items()]
    resp = client.post("/api/imports", files=files)
    assert resp.status_code == 201, resp.text
    return settled(client, resp.json())


def staged(result: dict[str, Any]) -> dict[str, Any]:
    assert result["error"] is None, result
    imp: dict[str, Any] = result["staged"]
    return imp


def commit(client: TestClient, imp_id: int, **body: Any) -> Any:
    return client.post(f"/api/imports/{imp_id}/commit", json=body)


def test_upload_takes_every_step_it_can(client: TestClient) -> None:
    out = upload(client, "otsar_transactions.xls", "kraken_ledgers.zip", "excellence_holdings.xlsx",
                 **{"junk.csv": b"a,b\n1,2\n", "Big.xlsx": b""})  # fmt: skip
    otsar = staged(out["otsar_transactions.xls"])
    # A numbered file no account has: a new account, named after the institution.
    assert otsar["account_id"] is not None and otsar["status"] == "staged"
    assert otsar["period_source"] == "file" and otsar["rows"] == len(ms.OTSAR_TXS)
    preview = otsar["preview"]
    assert preview["blockers"] == [] and preview["account_question"] is None
    assert preview["diff"]["added"] == len(ms.OTSAR_TXS) and not preview["diff"]["warning"]
    row = preview["diff"]["added_rows"][0]
    assert isinstance(row["amount_ccy"], str) and row["value_date"].startswith("2025")
    # No number, but no Kraken account yet: a new one too.
    assert staged(out["kraken_ledgers.zip"])["account_id"] is not None
    holdings = staged(out["excellence_holdings.xlsx"])
    assert holdings["as_of_source"] == "report" and holdings["preview"]["diff"] is None
    assert out["junk.csv"]["error"]["code"] == "unrecognized_file"
    assert out["Big.xlsx"]["error"]["code"] == "unrecognized_file"
    names = [a["display_name"] for a in client.get("/api/accounts").json()]
    assert names == ["Otsar Ha-Hayal", "Kraken", "Excellence"]

    # Uploaded again while it waits: it isn't added to the list a second time.
    waiting = upload(client, "kraken_ledgers.zip")["kraken_ledgers.zip"]
    assert waiting["staged"] is None and waiting["error"]["code"] == "already_waiting"
    names = [i["file_name"] for i in client.get("/api/imports?status=staged").json()]
    assert names.count("kraken_ledgers.zip") == 1

    assert commit(client, otsar["id"]).json()["status"] == "committed"
    again = upload(client, "otsar_transactions.xls")["otsar_transactions.xls"]
    assert again["error"]["code"] == "already_imported"
    # With its raw copy missing, the answer says the upload put it back.
    copy = next(get_settings().raw_store.glob("*.xls"))
    copy.unlink()
    restored = upload(client, "otsar_transactions.xls")["otsar_transactions.xls"]
    assert restored["error"]["code"] == "already_imported_restored" and copy.exists()
    listed = client.get("/api/imports").json()
    assert [i["file_name"] for i in listed][-1] == "otsar_transactions.xls"
    assert all(i["preview"] is None for i in listed)
    assert [
        i["status"] for i in client.get("/api/imports", params={"status": "committed"}).json()
    ] == ["committed"]
    error(client.patch(f"/api/imports/{otsar['id']}", json={}), 409, "import_not_staged")
    assert client.get(f"/api/imports/{otsar['id']}").json()["preview"] is None


@pytest.mark.postgres
def test_settle_what_tik_cannot_know(client: TestClient) -> None:
    spark = staged(upload(client, "spark_transactions.xlsx")["spark_transactions.xlsx"])
    preview = spark["preview"]
    assert spark["account_id"] is None and spark["period_source"] == "suggested"
    assert (spark["period_from"], spark["period_to"], spark["period_basis"]) == (
        "2025-01-02", "2025-04-01", "rows",
    )  # fmt: skip
    question = preview["account_question"]
    assert question == {"decision": "create", "suggested_account_id": None, "candidates": [],
                        "needs_kind": True, "may_create": True,
                        "default_name": "Spark", "number": None}  # fmt: skip
    assert set(preview["blockers"]) == {"assign an account", "map the unknown actions"}
    error(commit(client, spark["id"]), 409, "import_blocked")
    url = f"/api/imports/{spark['id']}"
    error(client.patch(url, json={"new_account": {}}), 422, "account_kind_required")
    error(client.patch(url, json={"account_id": 1, "new_account": {}}), 422, "account_conflict")
    unknown = preview["unknown_actions"][0]
    body = {
        "new_account": {"account_kind": "gemel", "account_number": "123"},
        "mappings": [unknown | {"type": "FEE_OTHER"}],
        "period": {"start": "2025-01-01", "end": "2025-06-30"},
    }
    settled = client.patch(url, json=body).json()
    assert settled["preview"]["blockers"] == [] and settled["period_source"] == "user"
    assert settled["period_basis"] is None
    account = next(
        a for a in client.get("/api/accounts").json() if a["id"] == settled["account_id"]
    )
    assert account["display_name"] == "Spark Gemel" and account["group"] == "retirement"
    assert account["external_account_no"] == "123"
    error(client.patch(url, json={"new_account": {"account_kind": "gemel"}}), 409, "account_set")
    error(client.patch(url, json={"as_of": "2025-06-30"}), 422, "not_for_this_report")
    for bad in ({"raw_action": "x", "type": "UNKNOWN"}, {"raw_action": " ", "type": "BUY"}):
        error(client.patch(url, json={"mappings": [bad]}), 422, "invalid_request")
    error(client.patch(url, json={"period": {"start": "2025-07-01", "end": "2025-01-01"}}), 422,
          "import_error")  # fmt: skip
    error(client.patch(url, json={"period": {"start": "2025-01-01", "end": "2999-12-31"}}), 422,
          "future_date")  # fmt: skip
    resp = client.post(f"/api/imports/{spark['id']}/commit")  # no body needed
    assert resp.json()["status"] == "committed"
    # The mapping is remembered for the next file.
    again = upload(client, **{"later.xlsx": ms.spark_transactions_xlsx(ms.SPARK_TXS[:3])})
    assert staged(again["later.xlsx"])["preview"]["unknown_actions"] == []


def test_a_period_set_too_short_can_be_widened(client: TestClient) -> None:
    spark = staged(upload(client, "spark_transactions.xlsx")["spark_transactions.xlsx"])
    url = f"/api/imports/{spark['id']}"
    unknown = spark["preview"]["unknown_actions"]
    short = {"start": "2025-01-03", "end": "2025-02-28"}
    body = {"new_account": {"account_kind": "gemel"}, "period": short}
    preview = client.patch(url, json=body).json()["preview"]
    (conflict,) = preview["conflicts"]
    assert conflict["code"] == "rows_outside_period"
    assert conflict["params"] == {"first": "2025-01-02", "last": "2025-04-01"}
    assert preview["diff"] is None and not preview["ready"]
    # What else the file asks is still asked.
    assert unknown and preview["unknown_actions"] == unknown
    error(commit(client, spark["id"]), 409, "import_blocked")
    wide = {"start": conflict["params"]["first"], "end": conflict["params"]["last"]}
    body = {"period": wide, "mappings": [unknown[0] | {"type": "FEE_OTHER"}]}
    widened = client.patch(url, json=body).json()["preview"]
    assert widened["conflicts"] == [] and widened["ready"]
    assert widened["diff"]["added"] == len(ms.SPARK_TXS)
    assert commit(client, spark["id"]).json()["status"] == "committed"


def test_a_suggestion_continues_a_file_saved_meanwhile(client: TestClient) -> None:
    """Two files wait for one account: saving the first moves the second's suggested start."""
    txs = ms.SPARK_TXS
    first = staged(upload(client, **{"a.xlsx": ms.spark_transactions_xlsx(txs[:3])})["a.xlsx"])
    second = staged(upload(client, **{"b.xlsx": ms.spark_transactions_xlsx(txs[3:5])})["b.xlsx"])
    assert (second["period_from"], second["period_basis"]) == ("2025-02-28", "rows")
    body = {
        "new_account": {"account_kind": "gemel"},
        "period": {"start": "2025-01-01", "end": "2025-02-10"},
    }
    first = client.patch(f"/api/imports/{first['id']}", json=body).json()
    url = f"/api/imports/{second['id']}"
    set_ = client.patch(url, json={"account_id": first["account_id"]}).json()
    assert (set_["period_from"], set_["period_basis"]) == ("2025-02-28", "rows")
    assert commit(client, first["id"]).json()["status"] == "committed"
    recompute(client)
    now = client.get(url).json()
    assert (now["period_from"], now["period_to"]) == ("2025-02-11", "2025-03-01")
    assert (now["period_source"], now["period_basis"]) == ("suggested", "continues")
    assert not now["preview_outdated"] and now["preview"]["diff"]["added"] == 2
    # It still waits for the user to confirm those dates.
    error(commit(client, now["id"], batch="first", seen=now["preview"]["token"]), 409,
          "needs_answer")  # fmt: skip


def test_holdings_date_and_account_choice(client: TestClient) -> None:
    spark = staged(upload(client, "spark_transactions.xlsx")["spark_transactions.xlsx"])
    new = {"new_account": {"account_kind": "hishtalmut"}}
    spark = client.patch(f"/api/imports/{spark['id']}", json=new).json()
    holdings = staged(upload(client, "spark_holdings.xlsx")["spark_holdings.xlsx"])
    # Its own date is a suggestion to confirm; the account isn't certain either.
    assert holdings["as_of_source"] == "file" and holdings["as_of"] is not None
    url = f"/api/imports/{holdings['id']}"
    # Tomorrow where the portfolio is (the route's reference), not on the test machine's clock.
    tomorrow = (datetime.now(LOCAL_TZ).date() + timedelta(days=1)).isoformat()
    error(client.patch(url, json={"as_of": tomorrow}), 422, "future_date")
    set_ = client.patch(url, json={"as_of": "2025-06-30"}).json()
    assert (set_["as_of"], set_["as_of_source"]) == ("2025-06-30", "user")
    question = set_["preview"]["account_question"]
    assert question["decision"] in ("confirm", "choose")
    assert [c["account_id"] for c in question["candidates"]] == [spark["account_id"]]
    assert "Spark" in question["candidates"][0]["label"]
    chosen = client.patch(url, json={"account_id": spark["account_id"]}).json()
    assert chosen["account_id"] == spark["account_id"]
    error(client.patch(url, json={"account_id": 999}), 404, "account_not_found")
    error(client.patch(url, json={"period": {"start": "2025-01-01", "end": "2025-02-01"}}), 422,
          "not_for_this_report")  # fmt: skip


def test_commit_asks_before_removing_rows(client: TestClient) -> None:
    first = staged(upload(client, "otsar_transactions.xls")["otsar_transactions.xls"])
    commit(client, first["id"])
    partial = upload(client, **{"partial.xls": ms.otsar_transactions_xls(ms.OTSAR_TXS[:2])})
    imp = staged(partial["partial.xls"])
    assert imp["preview"]["diff"]["warning"]
    resp = commit(client, imp["id"])
    error(resp, 409, "confirm_removals")
    assert resp.json()["details"]["existing_in_window"] == len(ms.OTSAR_TXS)
    assert commit(client, imp["id"], confirm_removals=True).json()["status"] == "committed"
    with database(client).sessions() as session:
        assert session.query(Transaction).count() == 2


def test_a_change_for_everyone_that_wasnt_shown_isnt_saved(client: TestClient) -> None:
    """An admin looked at the file while nobody else held its security; someone else does now."""
    first = staged(upload(client, "otsar_transactions.xls")["otsar_transactions.xls"])
    commit(client, first["id"])
    with database(client).sessions() as session:
        for security in session.scalars(select(Security)):
            security.currency = security.currency_source = None  # the holdings report states it
        session.commit()
    imp = staged(upload(client, "otsar_holdings.xlsx")["otsar_holdings.xlsx"])

    def warned(of: dict[str, Any]) -> bool:
        return "security_changes_for_all" in [w["code"] for w in of["preview"]["warnings"]]

    assert not warned(imp)
    client.post("/api/portfolios", json={"name": "Other"})
    client.headers["X-Tik-Portfolio"] = "1"
    with database(client).sessions() as session:
        other = Account(portfolio_id=2, institution=Institution.OTSAR, display_name="B",
                        account_kind=AccountKind.BANK_SECURITIES, cash_model=CashModel.OUTSIDE,
                        base_currency="ILS")  # fmt: skip
        session.add(other)
        session.flush()
        for security_id in session.scalars(select(Security.id)).all():
            session.add(HoldingsSnapshot(account_id=other.id, security_id=security_id,
                                         as_of=date(2025, 1, 31), quantity=D(1),
                                         import_id=first["id"]))  # fmt: skip
        session.commit()
    error(commit(client, imp["id"], seen=imp["preview"]["token"]), 409, "preview_changed")
    error(commit(client, imp["id"]), 409, "preview_changed")
    now = client.get(f"/api/imports/{imp['id']}").json()
    assert warned(now) and not now["preview_outdated"]  # the refusal kept what it saw
    saved = commit(client, imp["id"], seen=now["preview"]["token"])
    assert saved.json()["status"] == "committed"


@pytest.mark.postgres
def test_discard_removes_an_account_made_for_it(client: TestClient) -> None:
    kraken = staged(upload(client, "kraken_ledgers.zip")["kraken_ledgers.zip"])
    assert client.get("/api/accounts").json() != []
    resp = client.delete(f"/api/imports/{kraken['id']}")
    assert resp.status_code == 204
    assert client.get("/api/accounts").json() == []
    assert client.get(f"/api/imports/{kraken['id']}").json()["status"] == "discarded"
    error(client.delete(f"/api/imports/{kraken['id']}"), 409, "import_not_staged")
    error(client.delete("/api/imports/999"), 404, "import_not_found")


def test_an_account_another_file_uses_stays(client: TestClient) -> None:
    out = upload(client, "excellence_transactions.xlsx", "excellence_holdings.xlsx")
    tx, holdings = (
        staged(out["excellence_transactions.xlsx"]),
        staged(out["excellence_holdings.xlsx"]),
    )
    assert tx["account_id"] == holdings["account_id"]
    client.delete(f"/api/imports/{tx['id']}")
    assert [a["id"] for a in client.get("/api/accounts").json()] == [tx["account_id"]]
    assert client.delete(f"/api/imports/{holdings['id']}").status_code == 204


def test_stale_imports_are_discarded(client: TestClient) -> None:
    kraken = staged(upload(client, "kraken_ledgers.zip")["kraken_ledgers.zip"])
    with database(client).sessions() as session:
        imp = session.get_one(Import, kraken["id"])
        imp.imported_at = imp.ready_at = datetime.now(UTC) - timedelta(days=8)
        session.commit()
    upload(client, **{"junk.csv": b"x"})
    assert client.get(f"/api/imports/{kraken['id']}").json()["status"] == "discarded"
    with database(client).sessions() as session:
        assert session.query(Account).count() == 0


def test_a_file_held_for_an_answer_is_never_stale(client: TestClient) -> None:
    spark = staged(upload(client, "spark_transactions.xlsx")["spark_transactions.xlsx"])
    unknown = spark["preview"]["unknown_actions"][0]
    url = f"/api/imports/{spark['id']}"
    settled = client.patch(
        url,
        json={
            "new_account": {"account_kind": "gemel"},
            "period": {"start": "2025-01-01", "end": "2025-06-30"},
        },
    )
    account_id = settled.json()["account_id"]  # fmt: skip

    def age() -> None:
        with database(client).sessions() as session:
            imp = session.get_one(Import, spark["id"])
            imp.imported_at = imp.ready_at = datetime.now(UTC) - timedelta(8)
            session.commit()

    age()
    upload(client, **{"junk.csv": b"x"})
    assert client.get(url).json()["status"] == "staged"  # held: waits for the portfolio
    (health,) = client.get("/api/health/accounts").json()
    assert (health["account_id"], health["held_imports"]) == (account_id, 1)
    client.patch(url, json={"mappings": [unknown | {"type": "FEE_OTHER"}]})
    assert client.get("/api/health/accounts").json()[0]["held_imports"] == 0
    # Answered more than 7 days after the upload: the 7 days start again from the answer.
    upload(client, **{"junk.csv": b"x"})
    assert client.get(url).json()["status"] == "staged"
    with database(client).sessions() as session:
        imp = session.get_one(Import, spark["id"])
        answered = datetime.fromisoformat(imp.summary_json["answered_at"])  # type: ignore[index]
        assert datetime.now(UTC) - answered < timedelta(minutes=1)
        imp.summary_json = imp.summary_json | {  # type: ignore[operator]
            "answered_at": (answered - timedelta(8)).isoformat()
        }
        session.commit()
    upload(client, **{"junk.csv": b"x"})
    assert client.get(url).json()["status"] == "discarded"  # answered, then left: stale


def test_a_held_file_new_seeds_answer_no_longer_waits(client: TestClient) -> None:
    """A release adds seed rows: the stored rows stay UNKNOWN, but there is nothing to answer."""
    action = "שונות מזומן בשח"
    txs = [*ms.SPARK_TXS, replace(ms.SPARK_TXS[-1], action=action, description="אחר")]
    spark = staged(upload(client, **{"s.xlsx": ms.spark_transactions_xlsx(txs)})["s.xlsx"])
    assert len(spark["preview"]["unknown_actions"]) == 2
    url = f"/api/imports/{spark['id']}"
    client.patch(url, json={"new_account": {"account_kind": "gemel"}})

    def held() -> int:
        (health,) = client.get("/api/health/accounts").json()
        count: int = health["held_imports"]
        return count

    def seed(description: str) -> None:
        with database(client).sessions() as session:
            session.add(
                ActionMapping(
                    institution=Institution.SPARK,
                    raw_action=action,
                    description_regex=f"^{description}$",
                    normalized_type=TransactionType.FEE_OTHER,
                    priority=0,
                    is_seed=True,
                )
            )
            session.commit()

    assert held() == 1
    seed("התאמה")
    assert held() == 1  # the other action is still asked
    seed("אחר")
    assert held() == 0
    with database(client).sessions() as session:
        types = session.scalars(
            select(StagedTransaction.type).where(StagedTransaction.import_id == spark["id"])
        )
        assert TransactionType.UNKNOWN in set(types)  # not staged again
    recompute(client)
    assert client.get(url).json()["preview"]["unknown_actions"] == []


def test_a_refresh_replaced_meanwhile_is_its_own_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    kraken = staged(upload(client, "kraken_ledgers.zip")["kraken_ledgers.zip"])

    def replaced(*_: object) -> None:
        raise ReplacedError("a newer import has replaced this file's period")

    monkeypatch.setattr(ImportService, "_check_refresh", replaced)
    error(commit(client, kraken["id"]), 409, "replaced_since_staged")
    assert client.get(f"/api/imports/{kraken['id']}").json()["status"] == "staged"


def test_a_period_may_end_on_the_files_last_row(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row dated after today (a trade settling later, say): the period may reach it."""
    spark = staged(upload(client, "spark_transactions.xlsx")["spark_transactions.xlsx"])
    with database(client).sessions() as session:
        last = max(
            t.value_date
            for t in session.scalars(
                select(StagedTransaction).where(StagedTransaction.import_id == spark["id"])
            )
        )
    monkeypatch.setattr("tik.api.previews.today", lambda: last - timedelta(days=2))
    url = f"/api/imports/{spark['id']}"
    start = date(last.year, 1, 1).isoformat()
    after = {"period": {"start": start, "end": (last + timedelta(days=1)).isoformat()}}
    error(client.patch(url, json=after), 422, "future_date")
    reaching = client.patch(url, json={"period": {"start": start, "end": last.isoformat()}})
    assert reaching.status_code == 200 and reaching.json()["period_to"] == last.isoformat()


@pytest.mark.postgres
def test_imports_belong_to_their_portfolio(client: TestClient) -> None:
    kraken = staged(upload(client, "kraken_ledgers.zip")["kraken_ledgers.zip"])
    noa = {
        "X-Tik-Portfolio": str(client.post("/api/portfolios", json={"name": "Noa"}).json()["id"])
    }
    error(client.get(f"/api/imports/{kraken['id']}", headers=noa), 404, "import_not_found")
    error(client.post(f"/api/imports/{kraken['id']}/commit", headers=noa, json={}), 404,
          "import_not_found")  # fmt: skip
    assert client.get("/api/imports", headers=noa).json() == []


def test_upload_limits(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tik.api.routes.imports.MAX_FILE_BYTES", 10)
    out = upload(client, **{"big.csv": b"x" * 11})
    assert out["big.csv"]["error"]["code"] == "file_too_large"
    resp = client.post(
        "/api/imports", files=[("files", ("a.csv", b"x"))], data={"modified": [1, 2]}
    )
    error(resp, 422, "modified_mismatch")
    stamp = int(datetime(2025, 7, 1, tzinfo=UTC).timestamp() * 1000)
    data = (SYNTHETIC / "spark_holdings.xlsx").read_bytes()
    monkeypatch.setattr("tik.api.routes.imports.MAX_FILE_BYTES", 50 * 1024 * 1024)
    resp = client.post(
        "/api/imports", files=[("files", ("h.xlsx", data))], data={"modified": [stamp]}
    )
    (holdings,) = settled(client, resp.json()).values()
    assert holdings["staged"]["as_of"] in ("2025-07-01", "2025-06-30")


@pytest.mark.postgres
def test_failures_leave_the_import_staged(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.importers.base import ParseError

    def bad_parse(*_args: object, **_kw: object) -> None:
        raise ParseError("row 3: no date")

    with monkeypatch.context() as m:
        m.setattr(ImportService, "stage", bad_parse)
        out = upload(client, "kraken_ledgers.zip")["kraken_ledgers.zip"]
    assert out["error"] == {"code": "parse_error", "message": "row 3: no date", "details": {}}

    kraken = staged(upload(client, "kraken_ledgers.zip")["kraken_ledgers.zip"])

    def refuse(*_args: object, **_kw: object) -> None:
        raise ImportError_("can't commit yet: a race")

    def crash(*_args: object, **_kw: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(ImportService, "commit", refuse)
    error(commit(client, kraken["id"]), 409, "import_blocked")
    monkeypatch.setattr(ImportService, "commit", crash)
    with TestClient(client.app, raise_server_exceptions=False) as c:
        error(c.post(f"/api/imports/{kraken['id']}/commit", json={}), 500, "internal_error")
    assert client.get(f"/api/imports/{kraken['id']}").json()["status"] == "staged"


def test_one_bad_file_does_not_stop_the_others(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.ingest.staging import ImportService

    stage = ImportService.stage

    def flaky(self: ImportService, file: Any, *args: Any, **kwargs: Any) -> Any:
        if file.name == "bad.zip":
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return stage(self, file, *args, **kwargs)

    monkeypatch.setattr(ImportService, "stage", flaky)
    names = ["otsar_transactions.xls", "bad.zip", "kraken_ledgers.zip"]
    files = [("files", (n, (SYNTHETIC / n.replace("bad", "kraken_ledgers")).read_bytes()))
             for n in names]  # fmt: skip
    resp = client.post("/api/imports", files=files, data={"modified": [0, 10**17, 0]})
    out = settled(client, resp.json())
    assert out["bad.zip"]["error"]["code"] == "internal_error"
    assert out["otsar_transactions.xls"]["staged"] and out["kraken_ledgers.zip"]["staged"]
    resp = client.post("/api/imports", files=files[:1], data={"modified": [10**17]})
    assert resp.json()[0]["error"]["code"] == "internal_error"  # a timestamp out of range


def test_choosing_another_account_drops_the_one_made_for_the_file(client: TestClient) -> None:
    kept = client.post("/api/accounts", json={"institution": "kraken", "display_name": "Mine"})
    # Kraken files carry no number, and the portfolio's only Kraken account isn't a match yet.
    out = upload(client, **{"k.zip": ms.kraken_zip(ms.KRAKEN_ROWS[:2])})
    imp = staged(out["k.zip"])
    if imp["account_id"] == kept.json()["id"]:
        pytest.skip("matched the existing account")
    resp = client.patch(f"/api/imports/{imp['id']}", json={"account_id": kept.json()["id"]})
    assert resp.json()["account_id"] == kept.json()["id"]
    assert [a["id"] for a in client.get("/api/accounts").json()] == [kept.json()["id"]]


def test_an_account_other_rows_refer_to_stays(client: TestClient) -> None:
    from tik.db.models import QuietPeriod

    kraken = staged(upload(client, "kraken_ledgers.zip")["kraken_ledgers.zip"])
    with database(client).sessions() as session:
        session.add(QuietPeriod(account_id=kraken["account_id"], start=date(2025, 1, 1),
                                end=date(2025, 1, 2), confirmed_at=datetime.now(UTC)))  # fmt: skip
        session.commit()
    assert client.delete(f"/api/imports/{kraken['id']}").status_code == 204
    assert [a["id"] for a in client.get("/api/accounts").json()] == [kraken["account_id"]]


def test_upload_needs_a_writable_database(client: TestClient) -> None:
    import dataclasses

    db = database(client)
    client.app.state.database = dataclasses.replace(db, read_only=True)  # type: ignore[attr-defined]
    resp = client.post("/api/imports", files=[("files", ("a.csv", b"x"))])
    error(resp, 409, "read_only")


def approve(client: TestClient, imp: dict[str, Any], batch: str = "next") -> Any:
    """Commit it as one of several files approved together, from the preview it came with."""
    return commit(client, imp["id"], batch=batch, seen=imp["preview"]["token"])


def month_ends(count: int, year: int = 2009) -> list[date]:
    firsts = [date(year + m // 12, m % 12 + 1, 1) for m in range(1, count + 1)]
    return [first - timedelta(days=1) for first in firsts]


@pytest.mark.timeout(900)  # about a minute on Postgres, longer on a loaded CI runner
def test_many_files_are_approved_together(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """200 monthly statements and the transactions: all ready, all listed, one backup."""
    # Each approval marks the others' previews due; the worker recomputes them after the run (a
    # test client would run it inside every request: 200 times 200 previews).
    monkeypatch.setattr("tik.api.routes.imports.kick_if_work", lambda *_args: None)
    # The app's warmer keeps a set of portfolios to warm, so 200 approvals in a row warm a few
    # times in the background; the test's warmer works inline, which would warm (and check
    # against a fresh computation) after every one: on Postgres, over an hour (old#622). Collect
    # the asks as the app's set does and warm once at the end, checked as usual; the figures
    # after each single approval are not checked here (other stored_figures tests check per change).
    asked: dict[int, warming.Warmer] = {}
    monkeypatch.setattr(warming.Warmer, "ask", lambda self, pid: asked.setdefault(pid, self))
    days = month_ends(200)
    out = upload(client, "otsar_transactions.xls", "spark_transactions.xlsx",
                 **{f"{d}.xls": ms.otsar_statement_xls(day=d) for d in days})  # fmt: skip
    listed = client.get("/api/imports", params={"status": "staged"}).json()
    assert len(listed) == 202  # past the 200 the whole history is cut at
    assert not staged(out.pop("spark_transactions.xlsx"))["preview"]["ready"]  # asks
    files = [staged(f) for f in out.values()]
    assert all(f["preview"]["ready"] for f in files)
    for i, f in enumerate(files):
        resp = approve(client, f, "next" if i else "first")
        assert resp.status_code == 200, resp.text
    for pid, warmer in asked.items():
        warming.warm(warmer._db, [pid], warmer._settings)
    with database(client).sessions() as session:
        assert session.query(HoldingsSnapshot.as_of).distinct().count() == 200
        assert session.query(Transaction).count() == len(ms.OTSAR_TXS)
    backups = list(get_settings().backups_dir.glob("tik-import-*.db"))
    sqlite = database(client).engine.dialect.name == "sqlite"  # only a SQLite file is copied
    assert len(backups) == (1 if sqlite else 0)
    assert len(client.get("/api/imports", params={"status": "staged"}).json()) == 1


def test_a_file_that_asks_is_never_saved_in_a_batch(client: TestClient) -> None:
    spark = staged(upload(client, "spark_transactions.xlsx")["spark_transactions.xlsx"])
    url = f"/api/imports/{spark['id']}"
    error(approve(client, spark, "first"), 409, "import_blocked")
    unknown = spark["preview"]["unknown_actions"][0]
    body = {"new_account": {"account_kind": "gemel"}, "mappings": [unknown | {"type": "FEE_OTHER"}]}
    left = client.patch(url, json=body).json()
    # No blocker any more, but the period is still tik's suggestion.
    assert left["preview"]["blockers"] == [] and not left["preview"]["ready"]
    error(approve(client, left), 409, "needs_answer")
    period = {"start": "2025-01-01", "end": "2025-06-30"}
    settled = client.patch(url, json={"period": period}).json()
    assert settled["preview"]["ready"]
    error(commit(client, spark["id"], batch="first"), 422, "invalid_request")  # seen what?
    # The preview approved was of another period: not this one.
    error(approve(client, left), 409, "preview_changed")
    assert approve(client, settled).json()["status"] == "committed"


def test_a_holdings_date_from_the_file_is_asked_before_a_batch(client: TestClient) -> None:
    imp = staged(upload(client, "spark_holdings.xlsx")["spark_holdings.xlsx"])
    new = {"new_account": {"account_kind": "gemel"}}
    imp = client.patch(f"/api/imports/{imp['id']}", json=new).json()
    assert imp["preview"]["blockers"] == []
    assert imp["as_of_source"] == "file" and not imp["preview"]["ready"]
    error(approve(client, imp, "first"), 409, "needs_answer")
    url = f"/api/imports/{imp['id']}"
    assert client.patch(url, json={"as_of": imp["as_of"]}).json()["preview"]["ready"]


def test_a_batch_removes_and_rewrites_nothing(client: TestClient) -> None:
    """Each was ready when uploaded; the file saved before it makes the next replace something.
    It is refused without a removal warning to go by, and stays staged."""
    short = [*ms.OTSAR_TXS[:-1]]  # one row fewer: far below the 20% warning
    day = date(2025, 6, 30)
    other = [(g, n, name, q + 1, *rest) for g, n, name, q, *rest in ms.OTSAR_STATEMENT]
    out = upload(client, "otsar_transactions.xls",
                 **{"short.xls": ms.otsar_transactions_xls(short),
                    "a.xls": ms.otsar_statement_xls(day=day),
                    "b.xls": ms.otsar_statement_xls(other, day=day)})  # type: ignore[arg-type]  # fmt: skip
    files = {name: staged(f) for name, f in out.items()}
    assert all(f["preview"]["ready"] for f in files.values())
    approve(client, files["otsar_transactions.xls"], "first")
    error(approve(client, files["short.xls"], "next"), 409, "would_replace_rows")
    # The next one goes on, and the second statement of the same day doesn't replace the first.
    assert approve(client, files["a.xls"], "next").status_code == 200
    error(approve(client, files["b.xls"], "next"), 409, "would_replace_rows")
    for name in ("short.xls", "b.xls"):
        again = client.get(f"/api/imports/{files[name]['id']}").json()
        assert again["status"] == "staged" and not again["preview"]["ready"]
    assert not again["preview"]["blockers"]
    short_diff = client.get(f"/api/imports/{files['short.xls']['id']}").json()["preview"]["diff"]
    assert short_diff["removed"] == 1 and not short_diff["warning"]
    # On its own, after its preview, it is saved as before.
    assert commit(client, files["b.xls"]["id"]).json()["status"] == "committed"


def test_cash_and_typed_rows_count_as_replaced() -> None:
    preview = Preview(
        import_id=1, institution=Institution.IBKR, report_kind=ReportKind.HOLDINGS, account_id=1,
        period=None, as_of=date(2025, 6, 30), unknown_actions=[], warnings=[],
    )  # fmt: skip
    assert not preview.replaces_rows
    preview.cash_replaced = 1
    assert preview.replaces_rows
    preview.cash_replaced = 0
    preview.warnings.append(Note("corrections_replaced_by_report", "one typed row"))
    assert preview.replaces_rows


def test_a_file_whose_rows_went_elsewhere_can_be_seen_and_discarded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    kraken = staged(upload(client, "kraken_ledgers.zip")["kraken_ledgers.zip"])

    def refuse(*_args: object) -> None:
        raise ImportError_("these transaction ids belong to another account")

    monkeypatch.setattr(ImportService, "_diff", refuse)
    error(approve(client, kraken), 409, "import_blocked")
    url = f"/api/imports/{kraken['id']}"
    recompute(client)
    preview = client.get(url).json()["preview"]
    assert [c["code"] for c in preview["conflicts"]] == ["rows_dont_fit"]
    assert preview["blockers"] and not preview["ready"]
    assert client.delete(url).status_code == 204


def test_rows_another_account_has_are_named_as_such(client: TestClient) -> None:
    files = {"a.zip": ms.kraken_zip()}
    first = staged(upload(client, **files)["a.zip"])
    assert commit(client, first["id"]).json()["status"] == "committed"
    with database(client).sessions() as session:
        home = session.get_one(Account, first["account_id"])
        other = Account(
            portfolio_id=home.portfolio_id,
            institution=home.institution,
            account_kind=home.account_kind,
            display_name="Second",
            cash_model=home.cash_model,
            base_currency=home.base_currency,
        )
        session.add(other)
        session.flush()
        imp = session.get_one(Import, first["id"])
        imp.status, imp.account_id = ImportStatus.STAGED, other.id
        imp.preview_json = None
        session.commit()
    recompute(client)
    preview = client.get(f"/api/imports/{first['id']}").json()["preview"]
    assert [c["code"] for c in preview["conflicts"]] == ["rows_in_another_account"]


def test_a_currency_picked_by_hand_is_not_replaced_in_a_batch(client: TestClient) -> None:
    first = staged(upload(client, "otsar_statement.xls")["otsar_statement.xls"])
    assert approve(client, first, "first").status_code == 200
    number = ms.USD_STOCK[0]
    with database(client).sessions() as session:
        held = session.scalars(select(Security).where(Security.tase_number == number)).one()
        held.currency, held.currency_source = "EUR", CurrencySource.MANUAL
        session.commit()
    later = ms.otsar_statement_xls(day=date(2025, 7, 31))
    imp = staged(upload(client, **{"july.xls": later})["july.xls"])
    assert "currency_replaced" in [w["code"] for w in imp["preview"]["warnings"]]
    assert not imp["preview"]["ready"]
    error(approve(client, imp), 409, "would_replace_rows")
    with database(client).sessions() as session:
        held = session.scalars(select(Security).where(Security.tase_number == number)).one()
        assert held.currency == "EUR"


def test_a_file_that_does_more_once_another_is_saved_is_shown_again(client: TestClient) -> None:
    """A quarter that starts below the year before it: only once the year is saved does it book
    the difference as money out, which its approved preview didn't have."""
    year = ms.clal_yearly_pdf()
    closing = sum(ms.clal_yearly_closing(), D(0))
    quarter = ms.clal_quarterly_pdf(
        year=2024, quarter=1, opening=(closing - 200).quantize(D(1)), months=range(2, 3)
    )
    out = upload(client, **{"year.pdf": year, "quarter.pdf": quarter})
    first = staged(out["year.pdf"])
    second = staged(out["quarter.pdf"])
    if second["account_id"] is None:
        body = {"account_id": first["account_id"]}
        second = client.patch(f"/api/imports/{second['id']}", json=body).json()
    assert first["preview"]["ready"] and second["preview"]["ready"], (first, second)
    assert approve(client, first, "first").status_code == 200
    error(approve(client, second), 409, "preview_changed")
    again = client.get(f"/api/imports/{second['id']}").json()
    assert "statement_restated" in [w["code"] for w in again["preview"]["warnings"]]
    assert again["preview"]["diff"]["added"] == second["preview"]["diff"]["added"] + 1
    assert approve(client, again).json()["status"] == "committed"  # seen now


def test_rows_another_file_added_first_do_not_stop_a_batch(client: TestClient) -> None:
    """Two exports of the same rows, both ready: the second finds them there already."""
    rows = ms.otsar_transactions_xls(ms.OTSAR_TXS, title='תנועות בני"ע-אקסל מורחב ')
    out = upload(client, "otsar_transactions.xls", **{"same.xls": rows})
    for batch, name in (("first", "otsar_transactions.xls"), ("next", "same.xls")):
        assert approve(client, staged(out[name]), batch).status_code == 200
    with database(client).sessions() as session:
        assert session.query(Transaction).count() == len(ms.OTSAR_TXS)


@pytest.mark.postgres
def test_commits_of_a_portfolio_run_one_at_a_time(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two statements of one day approved at the same moment (two tabs): the second waits for the
    first and then sees it, instead of replacing it."""
    other = [(g, n, name, q + 1, *rest) for g, n, name, q, *rest in ms.OTSAR_STATEMENT]
    out = upload(client, **{"a.xls": ms.otsar_statement_xls(),
                            "b.xls": ms.otsar_statement_xls(other)})  # type: ignore[arg-type]  # fmt: skip
    both = threading.Barrier(2, timeout=1)
    real = ImportService.commit

    def slow(self: ImportService, *args: Any, **kw: Any) -> Any:
        with contextlib.suppress(threading.BrokenBarrierError):
            both.wait()  # both here at once only if nothing kept them apart
        return real(self, *args, **kw)

    monkeypatch.setattr(ImportService, "commit", slow)
    with ThreadPoolExecutor(2) as pool:
        found = list(pool.map(lambda f: approve(client, staged(f), "first"), out.values()))
    assert sorted(r.status_code for r in found) == [200, 409]
    assert next(r for r in found if r.status_code == 409).json()["code"] == "would_replace_rows"


@pytest.mark.postgres
def test_changes_to_a_file_sent_together_are_both_kept(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its account created and its period confirmed at the same moment (#22): both write the
    import's summary whole, so one that read it before the other was saved would undo that one."""
    spark = staged(upload(client, "spark_transactions.xlsx")["spark_transactions.xlsx"])
    assert (spark["account_id"], spark["period_source"]) == (None, "suggested")
    url = f"/api/imports/{spark['id']}"
    changes: list[dict[str, Any]] = [
        {"new_account": {"display_name": "Study", "account_kind": "hishtalmut"}},
        {"period": {"start": "2025-01-01", "end": "2025-04-02"}},
    ]
    together = threading.Barrier(2)
    both = threading.Barrier(2, timeout=1)
    real = previews.build_preview

    def slow(*args: Any, **kw: Any) -> Any:
        with contextlib.suppress(threading.BrokenBarrierError):
            both.wait()  # changed but not saved yet: the other has had time to read the file
        return real(*args, **kw)

    def change(body: dict[str, Any]) -> int:
        together.wait()
        return client.patch(url, json=body).status_code

    monkeypatch.setattr(import_routes, "build_preview", slow)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(change, changes)) == [200, 200]
    now = client.get(url).json()
    assert now["account_id"] is not None
    assert (now["period_source"], now["period_from"], now["period_to"]) == (
        "user", "2025-01-01", "2025-04-02",
    )  # fmt: skip
    with database(client).sessions() as session:
        summary = session.get_one(Import, spark["id"]).summary_json or {}
    assert summary["created_account_id"] == now["account_id"]
