"""A linked pension's look-through in Allocation, and Data's suggestion to add the track files,
through the API (invented reports and mixes; see tests/test_track_estimate.py)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.db.models import Import, PensionTrackMix, Portfolio

from ..synthetic import make_synthetic as ms
from ..test_track_estimate import base
from .test_routes import database
from .test_track_links import PHX, account_id, client, fixed_today

pytestmark = pytest.mark.stored_figures  # checked against fresh figures on Postgres (old#541)

__all__ = ["account_id", "client", "fixed_today"]

DAY = {"day": "2025-12-31"}


def add_mix(client: TestClient, track_id: int) -> None:
    with database(client).sessions() as session:
        for code, _, pct in ms.MIX_MAIN:
            session.add(PensionTrackMix(track_id=track_id, month=date(2025, 12, 1), group_code=2,
                                        code=code, pct=D(pct)))  # fmt: skip
        session.commit()


def pension_row(client: TestClient, account_id: int) -> dict[str, Any]:
    held = client.get("/api/analytics/allocation", params=DAY).json()
    (row,) = [h for h in held["holdings"] if h["account_id"] == account_id]
    return row  # type: ignore[no-any-return]


def link_to(client: TestClient, account_id: int, track_id: int) -> None:
    assert (
        client.put(f"/api/health/tracks/{account_id}", json={"track_id": track_id}).status_code
        == 204
    )


@pytest.mark.postgres
def test_a_linked_pension_with_a_mix_is_looked_through(client: TestClient, account_id: int) -> None:
    before = pension_row(client, account_id)
    assert before["stock_share"] is None and before["classes"][0]["asset_class"] == "unclassified"
    link_to(client, account_id, 5002)
    add_mix(client, 5002)
    row = pension_row(client, account_id)
    assert (row["stock_basis"], row["stock_estimated"]) == ("track_mix", True)
    assert row["stock_share"] == 0.3075
    by = {c["asset_class"]: D(c["value"]) for c in row["classes"]}
    assert by == {"bonds": D("55750"), "stocks": D("30750"), "cash": D("6500"),
                  "unclassified": D("7000")}  # fmt: skip
    assert sum(by.values()) == D(row["value"]) == D(100000)
    held = client.get("/api/analytics/allocation", params=DAY).json()
    stocks = next(c for c in held["by_class"] if c["key"] == "stocks")
    assert D(stocks["value"]) == D("30750")
    assert held["stocks"]["share"] == 0.3075  # the pension is all there is
    assert client.delete(f"/api/health/tracks/{account_id}").status_code == 204
    assert pension_row(client, account_id)["stock_share"] is None  # unlinked: as before


def test_the_stock_exposure_is_the_stock_share_and_the_class_part(
    client: TestClient, account_id: int
) -> None:
    link_to(client, account_id, 5002)
    add_mix(client, 5002)
    with database(client).sessions() as session:  # 30.75% held, 60% exposure (invented)
        for code, pct in ((4751, "60"), (4752, "20"), (4761, "10")):
            session.add(PensionTrackMix(track_id=5002, month=date(2025, 12, 1), group_code=1000,
                                        code=code, pct=D(pct)))  # fmt: skip
        session.commit()
    row = pension_row(client, account_id)
    assert (row["stock_share"], row["stock_basis"], row["stock_estimated"]) == (
        0.6, "track_mix", True,
    )  # fmt: skip
    by = {c["asset_class"]: D(c["value"]) for c in row["classes"]}
    assert by["stocks"] == D("60000")  # the same number as the share
    assert sum(by.values()) == D(row["value"])
    held = client.get("/api/analytics/allocation", params=DAY).json()
    assert held["stocks"]["share"] == 0.6
    stocks = next(c for c in held["by_class"] if c["key"] == "stocks")
    assert D(stocks["value"]) == D("60000")


# --- Data's suggestion of the track files -------------------------------------------------------


def suggestions(client: TestClient) -> list[dict[str, Any]]:
    resp = client.get("/api/health/track-files")
    assert resp.status_code == 200, resp.text
    out: list[dict[str, Any]] = resp.json()
    return out


def states(client: TestClient) -> list[tuple[int, str, list[str]]]:
    return [(s["account_id"], s["note"]["code"], s["steps"]) for s in suggestions(client)]


def add_file(client: TestClient, data: bytes, name: str) -> None:
    (result,) = client.post("/api/imports", files=[("files", (name, data))]).json()
    key = result["tracks"]["key"]
    assert client.post(f"/api/imports/tracks/{key}/commit").status_code == 200


def add_csv(client: TestClient) -> None:
    data = ms.tracks_csv("pensia", ms.PENSIA_2024, "CURRENT_DATE", "cp1255")
    add_file(client, data, "pensia.csv")


def add_xml(client: TestClient) -> None:
    add_file(client, ms.pensia_mix_xml(202402), "mix.xml")


@pytest.fixture
def fund(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> int:
    """A pension account and no track data; the synthetic files' tracks are its company's."""
    for track, (name, kind, control, _) in list(ms.PENSIA_TRACKS.items()):
        monkeypatch.setitem(ms.PENSIA_TRACKS, track, (name, kind, control, PHX))
    return new_fund(client)


def new_fund(client: TestClient, name: str = "Fund", track: str | None = "מסלול מנייתי") -> int:
    with database(client).sessions() as session:
        portfolio = session.get(Portfolio, 1)
        assert portfolio is not None
        account = base(session, portfolio, track_name=track)
        account.display_name = name
        session.commit()
        return account.id


def test_the_list_of_tracks_comes_first_then_the_answer_then_the_mix(
    client: TestClient, fund: int
) -> None:
    (found,) = suggestions(client)
    assert found == {
        "account_id": fund,
        "note": {"code": "pension_no_track_data", "params": {"account": "Fund"},
                 "text": "Fund: no list of tracks"},
        "steps": ["tracks_csv", "answer", "mix"],
        "track_id": None, "track_name": None, "report_track": "מסלול מנייתי",
        "tracks_url": "https://data.gov.il/he/datasets/cma/pensia-net",
        "pensia_url": "https://pensyanet.cma.gov.il/",
    }  # fmt: skip
    assert client.get("/api/health/tracks").json() == []
    add_csv(client)
    assert states(client) == [(fund, "pension_no_track_mix", ["answer", "mix"])]
    (question,) = client.get("/api/health/tracks").json()
    assert question["open"] and question["suggested_id"] == 1002
    link_to(client, fund, 1002)
    (found,) = suggestions(client)
    assert (found["note"]["code"], found["steps"]) == ("pension_no_track_mix", ["mix"])
    assert (found["track_id"], found["track_name"]) == (1002, "מסלול מנייתי לדוגמה")
    assert found["report_track"] is None
    add_xml(client)
    assert suggestions(client) == []


def test_the_mix_may_be_added_before_the_list_of_tracks(client: TestClient, fund: int) -> None:
    add_xml(client)  # doesn't name the companies: the list is still what is missing
    assert states(client) == [(fund, "pension_no_track_data", ["tracks_csv", "answer"])]
    assert client.get("/api/health/tracks").json() == []
    add_csv(client)
    assert suggestions(client) == []  # only Data's question is left
    (question,) = client.get("/api/health/tracks").json()
    assert question["open"] and question["suggested_id"] == 1002
    link_to(client, fund, 1002)
    assert suggestions(client) == []
    assert pension_row(client, fund)["stock_basis"] == "track_mix"


def test_an_uploaded_mix_files_stock_exposure_is_the_stock_share(
    client: TestClient, fund: int
) -> None:
    """From the file itself: a reader that dropped group 1000 would give the 30.75% held
    (old#425)."""
    add_csv(client)
    add_xml(client)
    with database(client).sessions() as session:
        exposures = select(PensionTrackMix.code, PensionTrackMix.pct).where(
            PensionTrackMix.track_id == 1002, PensionTrackMix.group_code == 1000
        )
        assert {r.code: r.pct for r in session.execute(exposures)} == {
            4751: D(45), 4752: D("35.5"), 4761: D("15.25"),
        }  # fmt: skip
    link_to(client, fund, 1002)
    row = pension_row(client, fund)
    assert (row["stock_share"], row["stock_basis"], row["stock_estimated"]) == (
        0.45, "track_mix", True,
    )  # fmt: skip
    # The extra 14.25 points come from mutual funds 6, cash 4.5, deposits 2, government bonds 1.75
    by = {c["asset_class"]: D(c["value"]) for c in row["classes"]}
    assert by == {"stocks": D(45000), "bonds": D(54000), "unclassified": D(1000)}
    assert sum(by.values()) == D(row["value"])


def test_a_question_without_a_suggestion_looks_at_every_candidates_mix(
    client: TestClient, fund: int
) -> None:
    other = new_fund(client, "Other", None)
    add_csv(client)
    assert [s["report_track"] for s in suggestions(client)] == ["מסלול מנייתי", None]
    add_mix(client, 1001)  # not the track the first fund's report names
    assert states(client) == [(fund, "pension_no_track_mix", ["answer", "mix"])]
    assert other not in [s["account_id"] for s in suggestions(client)]


def test_none_of_these_asks_for_a_newer_list_and_the_answer_again(
    client: TestClient, fund: int
) -> None:
    other = new_fund(client, "Other")
    add_csv(client)
    assert client.put(f"/api/health/tracks/{fund}", json={"track_id": None}).status_code == 204
    link_to(client, other, 1001)
    # two accounts in different states
    assert states(client) == [
        (fund, "pension_track_missing", ["tracks_csv", "answer_again", "mix"]),
        (other, "pension_no_track_mix", ["mix"]),
    ]
    add_xml(client)
    assert states(client) == [(fund, "pension_track_missing", ["tracks_csv", "answer_again"])]
    assert client.delete(f"/api/health/tracks/{fund}").status_code == 204  # asked again
    assert suggestions(client) == []


def test_a_fund_pensia_net_does_not_list_gets_no_suggestion(client: TestClient, fund: int) -> None:
    """A managers' insurance policy: no fund type in its name, so no file could help."""
    with database(client).sessions() as session:
        imp = session.scalars(select(Import).where(Import.account_id == fund)).one()
        imp.summary_json = {**(imp.summary_json or {}), "account_name": "ביטוח מנהלים לדוגמה"}
        session.commit()
    assert suggestions(client) == []
