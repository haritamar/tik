"""In-app feedback: sending, masking, the params allow-list, the caller's own list, deleting."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from tik.api.main import create_app
from tik.config import GOOGLE_ISSUER
from tik.db.enums import ErrorKind, FeedbackStatus, Role
from tik.db.models import ErrorLog, Feedback, User

from .test_access import as_user
from .test_routes import database, error


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def two(client: TestClient) -> dict[str, int]:
    return {
        name: client.post("/api/portfolios", json={"name": name}).json()["id"]
        for name in ("Dana", "Noa")
    }


def send(client: TestClient, **body: object) -> dict[str, object]:
    resp = client.post("/api/feedback", json={"note": "The 2024 column is wrong", **body})
    assert resp.status_code == 201, resp.text
    out: dict[str, object] = resp.json()
    return out


def stored(client: TestClient, item_id: int) -> Feedback:
    with database(client).sessions() as session:
        row = session.get(Feedback, item_id)
        assert row is not None
        session.expunge(row)
        return row


def test_a_note_is_stored_as_written_with_its_context(client: TestClient) -> None:
    out = send(
        client,
        note="  Why is Dana Levi's total 123,456?  ",
        route="/returns",
        language="he",
        theme="dark",
        viewport_w=390,
        viewport_h=844,
        pointer="coarse",
        app_version="abc1234",
    )
    assert out["note"] == "Why is Dana Levi's total 123,456?"  # never masked, only stripped
    assert out["status"] == "open" and out["closed_on"] is None and out["reply"] is None
    assert "pr" not in out and "element" not in out and "params" not in out
    row = stored(client, int(str(out["id"])))
    assert (row.route, row.language, row.theme, row.pointer) == ("/returns", "he", "dark", "coarse")
    assert (row.viewport_w, row.viewport_h, row.app_version) == (390, 844, "abc1234")
    assert row.server_version and row.user_id is not None and row.portfolio_id is None


def test_the_element_text_and_label_are_masked_again(client: TestClient) -> None:
    out = send(
        client,
        element={
            "role": "row",
            "label": "Dana Levi dana@example.com 12-345678",
            "key": "home.netWorth",
            "path": "Home > WealthCard",
            "text": "Balance 1,234.56 on 31/12/2025 xqz ‹5› DD/MM/YYYY",
        },
    )
    element = stored(client, int(str(out["id"]))).element
    assert element is not None
    assert element["role"] == "row" and element["key"] == "home.netWorth"
    assert element["path"] == "Home > WealthCard"
    assert element["label"] == "‹14›@‹11› 99-999999"
    assert element["text"] == "‹7› 9,999.99 ‹2› DD/MM/YYYY ‹3› ‹5› DD/MM/YYYY"
    blob = repr(element)
    for private in ("Dana", "Levi", "example", "345678", "1,234", "2025"):
        assert private not in blob


def test_an_unknown_key_is_dropped_and_a_plural_key_is_kept(client: TestClient) -> None:
    out = send(client, element={"role": "row", "key": "home.nothing.here", "path": "Home"})
    element = stored(client, int(str(out["id"]))).element
    assert element == {"role": "row", "path": "Home"}
    out = send(client, element={"role": "row", "key": "home.accounts"})  # a plural base key
    assert stored(client, int(str(out["id"]))).element == {"role": "row", "key": "home.accounts"}


def test_a_path_with_a_long_digit_run_is_refused(client: TestClient) -> None:
    for path in ("page > row 2024", "card > acct12345", "a > 9999"):
        resp = client.post("/api/feedback", json={"note": "x", "element": {"path": path}})
        assert resp.status_code == 422, path
    resp = client.post("/api/feedback", json={"note": "x", "element": {"path": "card > row 12"}})
    assert resp.status_code == 201


def test_an_element_with_unknown_or_unsafe_fields_is_refused(client: TestClient) -> None:
    for element in ({"name": "x"}, {"role": "a b"}, {"label": "x" * 301}, {"key": "a b"}):
        resp = client.post("/api/feedback", json={"note": "x", "element": element})
        assert resp.status_code == 422, element


def test_the_url_params_are_allow_listed(client: TestClient) -> None:
    out = send(
        client,
        params={
            "range": "3y",
            "from": "2024-01-31",
            "to": "2024-02-30",  # not a date: dropped
            "growth": "10y",  # not a range: dropped
            "scope": "retirement",
            "account": "3",
            "security": "-4",  # not an id: dropped
            "in": "0",  # dropped
            "past": "1",
            "q": "dana levi",
            "token": "secret",
            "growthFrom": "2020-05-01",
        },
    )
    assert stored(client, int(str(out["id"]))).params == {
        "range": "3y",
        "from": "2024-01-31",
        "scope": "retirement",
        "account": 3,
        "past": "1",
        "q_len": 9,
        "growthFrom": "2020-05-01",
    }


def test_oversized_or_invalid_bodies_are_refused(client: TestClient) -> None:
    bad: list[dict[str, object]] = [
        {"note": ""},
        {"note": "   "},
        {"note": "x" * 5001},
        {"note": "x", "params": {f"p{i}": "1" for i in range(31)}},
        {"note": "x", "params": {"q": "x" * 201}},
        {"note": "x", "language": "fr"},
        {"note": "x", "theme": "blue"},
        {"note": "x", "pointer": "mouse"},
        {"note": "x", "viewport_w": 0},
        {"note": "x", "route": "returns"},
        {"note": "x", "app_version": "a b"},
        {"note": "x", "extra": 1},
    ]
    for body in bad:
        assert client.post("/api/feedback", json=body).status_code == 422, body


def test_a_viewer_can_send_to_a_portfolio_they_open_but_not_to_others(
    client: TestClient, two: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(client, monkeypatch, "noa@example.com", {two["Noa"]: Role.VIEW})
    out = send(client, portfolio_id=two["Noa"])
    assert stored(client, int(str(out["id"]))).portfolio_id == two["Noa"]
    error(
        client.post("/api/feedback", json={"note": "x", "portfolio_id": two["Dana"]}),
        404,
        "portfolio_not_found",
    )
    error(
        client.post("/api/feedback", json={"note": "x", "portfolio_id": 999}),
        404,
        "portfolio_not_found",
    )
    assert len(client.get("/api/feedback/mine").json()["feedback"]) == 1


@pytest.mark.postgres
def test_ids_beyond_the_database_range_are_refused_not_crashed(client: TestClient) -> None:
    for bad in (0, -1, 2**31):
        resp = client.post("/api/feedback", json={"note": "x", "portfolio_id": bad})
        assert resp.status_code == 422, bad
        assert client.delete(f"/api/feedback/{bad}").status_code == 422, bad
    error(client.delete(f"/api/feedback/{2**31 - 1}"), 404, "feedback_not_found")
    error(
        client.post("/api/feedback", json={"note": "x", "portfolio_id": 2**31 - 1}),
        404,
        "portfolio_not_found",
    )


def test_posting_on_a_read_only_database_is_refused(client: TestClient) -> None:
    db = database(client)
    client.app.state.database = dataclasses.replace(db, read_only=True)  # type: ignore[attr-defined]
    error(client.post("/api/feedback", json={"note": "x"}), 409, "read_only")
    error(client.delete("/api/feedback/1"), 409, "read_only")


def test_closed_on_is_the_local_date(client: TestClient) -> None:
    item = send(client)
    with database(client).sessions() as session:
        row = session.get(Feedback, int(str(item["id"])))
        assert row is not None
        row.status, row.pr = FeedbackStatus.DONE, 3
        row.closed_at = datetime(2026, 11, 20, 22, 30, tzinfo=UTC)  # 00:30 on the 21st, Israel
        session.commit()
    [mine] = client.get("/api/feedback/mine").json()["feedback"]
    assert mine["closed_on"] == "2026-11-21"


def _close(client: TestClient, item_id: int, status: FeedbackStatus) -> None:
    with database(client).sessions() as session:
        row = session.get(Feedback, item_id)
        assert row is not None
        row.status = status
        row.closed_at = datetime(2026, 11, 20, 8, tzinfo=UTC)
        if status is FeedbackStatus.DONE:
            row.pr = 77
            row.reason = "internal note"  # a done item's reason is never shown
        else:
            row.reason = "By design"
        session.commit()


def test_mine_lists_only_the_callers_items_and_errors_without_hidden_fields(
    client: TestClient, two: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    mine_open = send(client, note="mine open", params={"scope": "all"}, app_version="v1")
    mine_done = send(client, note="mine done")
    mine_wont = send(client, note="mine wont")
    _close(client, int(str(mine_done["id"])), FeedbackStatus.DONE)
    _close(client, int(str(mine_wont["id"])), FeedbackStatus.WONT_FIX)
    with database(client).sessions() as session:
        local = session.query(User).filter(User.is_local.is_(True)).one()
        other = User(
            email="eli@example.com", name="Eli", oidc_issuer=GOOGLE_ISSUER, oidc_sub="sub-eli"
        )
        session.add(other)
        session.flush()
        now = datetime(2026, 11, 21, tzinfo=UTC)
        session.add(Feedback(created_at=now, user_id=other.id, note="theirs"))
        for owner, fingerprint, kind in (
            (local.id, "a", ErrorKind.IMPORT_PARSE),
            (other.id, "b", ErrorKind.SERVER_ERROR),
            (None, "c", ErrorKind.FETCH_FAILED),
        ):
            session.add(
                ErrorLog(
                    first_seen_at=now,
                    last_seen_at=now,
                    count=3,
                    fingerprint=fingerprint,
                    kind=kind,
                    code="E1",
                    stage="read",
                    location={"sheet": 1},
                    context={"row": ["‹3›"]},
                    trace=[["tik/x.py", "f", 1]],
                    route="/api/x",
                    file_sha256="f" * 64,
                    user_id=owner,
                )
            )
        session.commit()
    body = client.get("/api/feedback/mine").json()
    assert [i["note"] for i in body["feedback"]] == ["mine wont", "mine done", "mine open"]
    wont, done, still_open = body["feedback"]
    assert done["status"] == "done" and done["closed_on"] == "2026-11-20"
    assert done["reply"] is None
    assert wont["status"] == "wont_fix" and wont["reply"] == "By design"
    assert still_open["closed_on"] is None and still_open["reply"] is None
    for item in body["feedback"]:
        assert set(item) == {"id", "created_at", "note", "status", "closed_on", "reply"}
    assert len(body["errors"]) == 1
    [err] = body["errors"]
    assert set(err) == {"id", "kind", "status", "first_seen", "last_seen", "closed_on"}
    assert err["kind"] == "import_parse" and err["status"] == "open"
    assert mine_open["id"] == still_open["id"]
    # The other user sees theirs only.
    as_user(client, monkeypatch, "noa@example.com", {two["Noa"]: Role.VIEW})
    assert client.get("/api/feedback/mine").json() == {"feedback": [], "errors": []}


def test_delete_own_open_item(client: TestClient) -> None:
    item = send(client)
    assert client.delete(f"/api/feedback/{item['id']}").status_code == 204
    assert client.get("/api/feedback/mine").json()["feedback"] == []
    error(client.delete(f"/api/feedback/{item['id']}"), 404, "feedback_not_found")


def test_delete_answers_the_same_404_for_closed_foreign_and_missing_items(
    client: TestClient, two: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    done, wont, plain = send(client), send(client), send(client)
    _close(client, int(str(done["id"])), FeedbackStatus.DONE)
    _close(client, int(str(wont["id"])), FeedbackStatus.WONT_FIX)
    for closed in (done, wont):
        error(client.delete(f"/api/feedback/{closed['id']}"), 404, "feedback_not_found")
    error(client.delete("/api/feedback/9999"), 404, "feedback_not_found")
    as_user(client, monkeypatch, "noa@example.com", {two["Noa"]: Role.VIEW})
    error(client.delete(f"/api/feedback/{plain['id']}"), 404, "feedback_not_found")
    assert stored(client, int(str(plain["id"]))).status is FeedbackStatus.OPEN
