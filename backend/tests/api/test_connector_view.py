"""The view of staged rows inside the chat (docs/plan/21, "The view of staged rows"): what the
connector serves and what an answer gives it. The page itself is tested in the frontend
(`src/connector/view/`, `e2e/stagedRowsView.spec.ts`). Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from tik.api.main import create_app
from tik.config import REPO_ROOT
from tik.connector import rows as connector_rows
from tik.connector import view
from tik.connector.rows import Staged
from tik.connector.view import RowsView
from tik.db.enums import Locale
from tik.db.models import User

from .connector import MODERN, SITE, Assistant, server_env
from .test_auth import db, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import documents, pid  # noqa: F401 (fixtures)
from .test_connector_rows import NUMBER, YEAR, account, flat, imports, of_home, paid, sent
from .test_people import MANAGER, Browser

pytestmark = pytest.mark.postgres  # as the batches it shows

PAGE = "<!doctype html><title>the page</title>"
UI = "io.modelcontextprotocol/ui"


@pytest.fixture
def built(tmp_path: Path) -> Path:
    """The frontend's build, with the page."""
    file = tmp_path / "dist" / view.ROWS_FILE
    file.parent.mkdir(parents=True)
    file.write_text(PAGE)
    return tmp_path / "dist"


@pytest.fixture
def a(
    hosted: None, fake: Any, documents: Any, built: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Assistant]:
    server_env(monkeypatch)
    app = create_app(static_dir=built)
    with TestClient(app, base_url=SITE, headers={"X-Tik-Csrf": "1"}) as client:
        b = Browser(client, fake)
        b.enter(MANAGER)
        b.portfolio()
        found = Assistant(b)
        found.connect(pid(b), "prepare")
        yield found


def answered(a: Assistant, to: int, *rows: dict[str, Any], **over: Any) -> dict[str, Any]:
    resp = a.call("stage_rows", **sent(to, *rows, **over))
    found: dict[str, Any] = resp.json()["result"]
    assert found["isError"] is False, found
    return found


def shown(found: dict[str, Any]) -> dict[str, Any]:
    said: dict[str, Any] = found["_meta"][view.ROWS_KEY]
    return said


def test_only_the_tool_that_stages_rows_names_the_page_and_the_page_is_served(
    a: Assistant,
) -> None:
    tools = a.rpc("tools/list").json()["result"]["tools"]
    assert {t["name"]: t["_meta"] for t in tools if t.get("_meta")} == {
        "stage_rows": {"ui": {"resourceUri": view.ROWS_URI}}
    }
    [listed] = a.rpc("resources/list").json()["result"]["resources"]
    assert (listed["uri"], listed["mimeType"]) == (view.ROWS_URI, "text/html;profile=mcp-app")
    [page] = a.rpc("resources/read", {"uri": view.ROWS_URI}).json()["result"]["contents"]
    assert (page["text"], page["mimeType"]) == (PAGE, "text/html;profile=mcp-app")
    # Nothing from outside, and no permission of the browser's.
    assert page["_meta"] == {"ui": {"prefersBorder": True}}
    hello = {"protocolVersion": "2025-11-25", "capabilities": {},
             "clientInfo": {"name": "test", "version": "1"}}  # fmt: skip
    assert UI in a.rpc("initialize", hello).json()["result"]["capabilities"]["extensions"]
    assert a.rpc("resources/read", {"uri": view.ROWS_URI}, access="wrong").status_code == 401


def test_the_view_gets_each_row_as_sent_and_the_text_stays_complete(a: Assistant) -> None:
    to = account(a)
    rows = [
        paid(source_text="line 4", note="<b>gift</b>"),
        paid(),
        paid("2025-04-01", amount="", unclear=["amount"]),
    ]
    total = {"what": "money_in", "currency": "ILS", "amount": "900"}
    found = answered(a, to, *rows, source=" a letter ", totals=[total])
    [imp] = imports(a)
    assert shown(found) == {
        "language": "he",
        "source": "a letter",
        "of_property": False,
        "rows": [
            {"number": 1, "day": "2025-03-10", "action": "deposit", "amount": "100",
             "currency": "ILS", "note": "<b>gift</b>", "source_text": "line 4"},
            {"number": 2, "day": "2025-03-10", "action": "deposit", "amount": "100",
             "currency": "ILS"},
            {"number": 3, "day": "2025-04-01", "action": "deposit", "currency": "ILS",
             "unclear": ["amount"]},
        ],
        "more_rows": 0,
        "to_settle": [{
            "code": "added_rows_unclear", "params": {"rows": "3"},
            "text": found["structuredContent"]["to_settle"][0],
        }],
        "notes": [],
    }  # fmt: skip
    # What the view shows of the checks is in the answer everyone gets, as text too.
    said, text = found["structuredContent"], found["content"][0]["text"]
    assert [asked["row"] for asked in said["asked_about"]] == [2]
    assert said["approve_at"] == f"{SITE}/#/data?portfolio={pid(a.browser)}&file={imp.id}"
    assert said["approve_at"] in text and "row 2 may be" in text and "900" in text
    assert said["to_settle"][0] in text and "rows" not in said["account"]


def test_the_same_rows_again_are_shown_with_where_they_stand(a: Assistant) -> None:
    to = account(a)
    first = answered(a, to)
    again = answered(a, to)
    assert again["structuredContent"]["status"] == "already_waiting"
    assert again["structuredContent"]["approve_at"] == first["structuredContent"]["approve_at"]
    assert shown(again)["rows"] == shown(first)["rows"]
    b, imp = a.browser, imports(a)[0].id
    token = b.client.get(f"/api/imports/{imp}").json()["preview"]["token"]
    assert b.client.post(f"/api/imports/{imp}/commit", json={"seen": token}).status_code == 200
    saved = answered(a, to)["structuredContent"]
    # A saved one is no card on Data to go to.
    assert saved["status"] == "already_saved"
    assert saved["approve_at"] == f"{SITE}/#/data?portfolio={pid(b)}"


def test_the_view_is_in_the_persons_language(a: Assistant) -> None:
    with db(a.browser.client).sessions.begin() as s:
        s.execute(update(User).values(locale=Locale.EN))
    assert shown(answered(a, account(a)))["language"] == "en"


def test_a_refusal_shows_no_rows(a: Assistant) -> None:
    found = a.call("stage_rows", **sent(account(a), paid("2999-01-01"))).json()["result"]
    assert found["isError"] is True and "_meta" not in found


def test_without_full_details_the_view_says_no_more_than_the_answer(a: Assistant) -> None:
    """A property's figures: that the rows were compared or count instead, never with what."""
    b, home = a.browser, flat(a)
    costs = {"costs": [{"amount": "7654"}]}
    assert b.client.patch(f"/api/properties/{home}", json=costs).status_code == 200
    cost = of_home("purchase_costs", "8", "2025-03-02")

    def notes(row: dict[str, Any], source: str) -> list[dict[str, Any]]:
        found = answered(a, home, row, covers=None, source=source)
        said = shown(found)
        assert said["of_property"] is True and "7654" not in json.dumps(found)
        assert [n["text"] for n in said["notes"]] == found["structuredContent"]["notes"]
        assert [n["text"] for n in said["to_settle"]] == found["structuredContent"]["to_settle"]
        kept: list[dict[str, Any]] = said["to_settle"] + said["notes"]
        return [{k: n[k] for k in ("code", "params")} for n in kept]

    assert notes(cost, "a bill") == [{"code": "added_costs_replaced_unsaid", "params": {}}]
    # One that fits what the manager holds or the price, and one that doesn't: the same.
    compared = [{"code": "compared_in_tik", "params": {}}]
    for amount in ("900000", "900001"):
        row = of_home("purchase_payment", amount, "2025-03-02")
        assert notes(row, amount) == compared
    a.connect(pid(b), "prepare", "details")
    found = shown(answered(a, home, {**cost, "amount": "9"}, covers=None, source="another"))
    [note] = found["notes"]
    assert note["code"] == "added_costs_replaced" and "7654" in str(note["params"])


def test_a_note_hides_in_its_parameters_what_its_text_hides(a: Assistant) -> None:
    to = account(a)
    asked = answered(a, to, paid(), source=f"letter of {NUMBER}")
    names = _Hidden()
    note = connector_rows.Note(
        "added_rows_same_waiting", f"rows 1, 2 of {NUMBER} on 10/03/2025",
        rows="1, 2", source=f"letter of {NUMBER}", day="2025-03-10", count=2,
    )  # fmt: skip
    found = view.view_note(names, note, "text")  # type: ignore[arg-type]
    assert found.params == {"rows": "1, 2", "source": "hidden", "day": "2025-03-10", "count": 2}
    assert asked["structuredContent"]["status"] == "waiting"


class _Hidden:
    def note(self, text: str, rows: str | None = None) -> str:
        return "hidden"


def test_a_long_batch_says_how_many_rows_the_view_lacks(a: Assistant) -> None:
    rows = [
        paid(f"2025-{1 + n // 28:02}-{1 + n % 28:02}", str(n + 1), source_text="w" * 300,
             note="n" * 300)
        for n in range(200)
    ]  # fmt: skip
    found = answered(a, account(a), *rows, covers=YEAR)
    said = shown(found)
    assert said["more_rows"] > 0 and len(said["rows"]) + said["more_rows"] == 200
    assert len(json.dumps(found, ensure_ascii=False)) < 100_000


def test_a_client_of_the_new_protocol_gets_it_too(a: Assistant) -> None:
    found = a.call("stage_rows", version=MODERN, **sent(account(a))).json()["result"]
    assert shown(found)["rows"][0]["number"] == 1


@pytest.mark.parametrize("folder", [None, "elsewhere"])
def test_without_a_built_frontend_no_tool_names_a_page(tmp_path: Path, folder: str | None) -> None:
    assert view.apps(None if folder is None else tmp_path / folder) is None


def test_the_frontends_sample_is_an_answer() -> None:
    """What the page's tests show is what `stage_rows` can answer."""
    path = REPO_ROOT / "frontend" / "src" / "connector" / "view" / "sample.json"
    sample = json.loads(path.read_text("utf-8"))
    said = Staged.model_validate(sample["structuredContent"], extra="forbid")
    assert said.model_dump(mode="json", exclude={"invented"}) == sample["structuredContent"]
    data = {**sample["_meta"][view.ROWS_KEY]}
    empty = dict.fromkeys(view.ViewRow.model_fields)
    data["rows"] = [{**empty, **row} for row in data["rows"]]
    RowsView.model_validate(data, extra="forbid")
