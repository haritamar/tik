"""A Pensia-net / Gemel-net track file through the Data page's upload: preview, commit by key,
the limits, and that a rebuild leaves the stored tracks alone."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from tik.api.main import create_app
from tik.api.routes import imports
from tik.config import get_settings
from tik.db.models import (
    PensionTrackMix,
    PensionTrackMixHistory,
    PensionTrackMonth,
    PensionTrackMonthHistory,
    User,
)
from tik.marketdata import pension_tracks as pt
from tik.marketdata import shared_history

from ..synthetic import make_synthetic as ms
from .test_routes import database, error
from .uploads import settled

PENSIA = ms.tracks_csv("pensia", ms.PENSIA_2023)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def upload(client: TestClient, data: bytes = PENSIA, name: str = "tracks.csv") -> dict[str, Any]:
    resp = client.post("/api/imports", files=[("files", (name, data))])
    assert resp.status_code == 201, resp.text
    (result,) = resp.json()
    assert isinstance(result, dict)
    return result


def months(client: TestClient) -> int:
    with database(client).sessions() as session:
        return session.scalar(select(func.count()).select_from(PensionTrackMonth)) or 0


@pytest.mark.postgres
def test_upload_preview_then_commit(client: TestClient) -> None:
    result = upload(client)
    assert result["kind"] == "tracks" and result["staged"] is None and result["error"] is None
    t = result["tracks"]
    assert t["key"] == pt.sha256_hex(PENSIA)
    assert {k: v for k, v in t.items() if k != "key"} == {
        "dataset": "pensia", "file_type": "csv", "first_month": "2023-11-01",
        "last_month": "2023-12-01", "months": 2, "tracks": 2, "new_tracks": 2, "rows": 4,
        "new": 4, "equal": 0, "differing": 0, "updated_tracks": 0, "first_differing_track": None,
        "first_differing_month": None, "first_differing_name": None,
    }  # fmt: skip
    assert months(client) == 0  # a preview writes nothing
    done = client.post(f"/api/imports/tracks/{t['key']}/commit")
    assert done.status_code == 200, done.text
    assert done.json()["new"] == 4 and months(client) == 4
    # the same file again: nothing to save
    again = upload(client)["tracks"]
    assert (again["new"], again["equal"], again["differing"]) == (0, 4, 0)
    # nothing is kept for a file with nothing to save, and the copy went when it was committed
    error(client.post(f"/api/imports/tracks/{t['key']}/commit"), 404, "track_file_not_found")


def test_a_restated_month_is_shown_and_replaced(client: TestClient) -> None:
    client.post(f"/api/imports/tracks/{upload(client)['tracks']['key']}/commit")
    restated = dict(ms.PENSIA_2023)
    restated[(1002, 202312)] = ("0.2", "805", "0.3", "1.2", "402.5", "100.25", "50")
    t = upload(client, ms.tracks_csv("pensia", restated))["tracks"]
    assert (t["new"], t["equal"], t["differing"]) == (0, 3, 1)
    assert (t["first_differing_track"], t["first_differing_month"]) == (1002, "2023-12-01")
    assert t["first_differing_name"] == "מסלול מנייתי לדוגמה"
    assert client.post(f"/api/imports/tracks/{t['key']}/commit").json()["differing"] == 1
    with database(client).sessions() as session:
        row = session.get(PensionTrackMonth, (1002, date(2023, 12, 1)))
        assert row is not None and str(row.monthly_return_pct) == "0.2"
        # the old and the new values are kept, exactly, with the file, the time and who
        (kept,) = session.scalars(select(PensionTrackMonthHistory)).all()
        old = ms.PENSIA_2023[(1002, 202312)]
        assert (kept.track_id, kept.month, kept.file_sha256) == (1002, date(2023, 12, 1), t["key"])
        local = session.scalar(select(User.id).where(User.is_local.is_(True)))
        assert kept.at.tzinfo is not None and kept.user_id == local is not None
        cols = pt.VALUE_COLUMNS
        assert [getattr(kept, f"old_{c}") for c in cols] == [D(v) for v in old]
        assert [getattr(kept, f"new_{c}") for c in cols] == [D(v) for v in restated[(1002, 202312)]]


def _restate(client: TestClient, base: dict[Any, Any], changes: dict[Any, Any]) -> str:
    data = ms.tracks_csv("pensia", {**base, **changes})
    key = upload(client, data)["tracks"]["key"]
    assert client.post(f"/api/imports/tracks/{key}/commit").status_code == 200
    return str(key)


def _return(session: Any, track: int = 1002) -> Any:
    row = session.get(PensionTrackMonth, (track, date(2023, 12, 1)))
    return row.monthly_return_pct


def _vals(r: str) -> tuple[str, ...]:
    return (r, "805", "0.3", "1.2", "402.5", "100.25", "50")


def test_restore_is_idempotent_and_undo_mirrors_it(client: TestClient) -> None:
    client.post(f"/api/imports/tracks/{upload(client)['tracks']['key']}/commit")
    key = _restate(client, ms.PENSIA_2023, {(1002, 202312): _vals("0.2")})
    settings = get_settings()
    original = D(ms.PENSIA_2023[(1002, 202312)][0])
    with database(client).sessions() as session:
        local = session.scalar(select(User.id).where(User.is_local.is_(True)))
        user = User(email="op@example.com", name="op")
        session.add(user)
        session.flush()
        assert not shared_history.restore(session, settings, "f" * 64).found
        first = shared_history.restore(session, settings, key, user.id)
        assert (first.changed, first.already, first.skipped) == (1, 0, [])
        assert _return(session) == original
        again = shared_history.restore(session, settings, key)  # a no-op
        assert (again.changed, again.already) == (0, 1)
        assert _return(session) == original
        undone = shared_history.restore(session, settings, key, undo=True)
        assert undone.changed == 1 and _return(session) == D("0.2")
        assert shared_history.restore(session, settings, key, undo=True).already == 1
        assert shared_history.restore(session, settings, key).changed == 1  # and back again
        assert _return(session) == original
        session.commit()
        log = [(h.action, h.months, h.user_id) for h in shared_history.listing(session)]
        assert log == [
            ("replace", 1, local),
            ("restore", 1, user.id),
            ("undo", 1, None),
            ("restore", 1, None),
        ]


def test_restore_skips_and_names_a_month_a_newer_file_changed(client: TestClient) -> None:
    client.post(f"/api/imports/tracks/{upload(client)['tracks']['key']}/commit")
    b = _restate(client, ms.PENSIA_2023, {(1002, 202312): _vals("0.2")})
    _restate(client, ms.PENSIA_2023, {(1002, 202312): _vals("0.9")})  # C, newer
    with database(client).sessions() as session:
        done = shared_history.restore(session, get_settings(), b)
        assert (done.changed, done.already) == (0, 0)
        assert done.skipped == [("month", 1002, date(2023, 12, 1))]
        assert _return(session) == D("0.9")  # C's value is kept
        undone = shared_history.restore(session, get_settings(), b, undo=True)
        assert undone.skipped == done.skipped and _return(session) == D("0.9")
        assert [h.action for h in shared_history.listing(session)] == ["replace", "replace"]


def test_the_mix_xml_and_the_other_csvs(client: TestClient) -> None:
    for data, name, dataset, file_type in [
        (
            ms.tracks_csv("pensia", ms.PENSIA_2024, "CURRENT_DATE", "cp1255"),
            "a.csv",
            "pensia",
            "csv",
        ),
        (ms.tracks_csv("gemel", ms.GEMEL_2023), "b.csv", "gemel", "csv"),
        (ms.tracks_csv("gemel", ms.GEMEL_2024, "CURRENT_DATE", "cp1255"), "c.csv", "gemel", "csv"),
        (ms.pensia_mix_xml(), "d.xml", "pensia", "mix"),
    ]:
        t = upload(client, data, name)["tracks"]
        assert (t["dataset"], t["file_type"]) == (dataset, file_type), name
        assert client.post(f"/api/imports/tracks/{t['key']}/commit").status_code == 200
    with database(client).sessions() as session:
        assert session.scalar(select(func.count()).select_from(PensionTrackMix)) == 34


def test_a_mix_that_changes_only_the_fund_waits_and_is_saved(client: TestClient) -> None:
    good = ms.pensia_mix_xml()
    bad = good.replace(b"<ID_KRN>50<", b"<ID_KRN>51<")
    for data, updated in [(good, 0), (bad, 2), (good, 2)]:
        t = upload(client, data, "mix.xml")["tracks"]
        assert t["updated_tracks"] == updated
        saved = client.post(f"/api/imports/tracks/{t['key']}/commit")
        assert saved.status_code == 200 and saved.json()["updated_tracks"] == updated
    assert upload(client, good, "mix.xml")["tracks"]["updated_tracks"] == 0


def test_unusable_files_say_why(client: TestClient) -> None:
    bad = upload(client, PENSIA.replace(b"MONTHLY_YIELD", b"MONTHLY_YIELDS", 1))
    assert bad["kind"] == "tracks" and bad["tracks"] is None
    assert bad["error"]["code"] == "track_invalid" and bad["error"]["details"] == {
        "reason": "header"
    }
    sums = upload(client, ms.pensia_mix_xml(main=ms.MIX_MAIN[:-1]), "m.xml")
    assert (
        sums["error"]["details"]["reason"] == "mix_sum"
        and sums["error"]["details"]["track"] == 1001
    )
    row = upload(client, PENSIA.replace(b",1500.5,", b",abc,"))
    assert row["error"]["details"] == {"reason": "number", "line": 2}


def test_an_id_in_both_datasets_is_refused(client: TestClient) -> None:
    client.post(f"/api/imports/tracks/{upload(client)['tracks']['key']}/commit")
    ms.GEMEL_TRACKS[1001] = ms.GEMEL_TRACKS[2001]
    try:
        data = ms.tracks_csv("gemel", {(1001, 202312): ms.GEMEL_2023[(2001, 202312)]})
    finally:
        del ms.GEMEL_TRACKS[1001]
    clash = upload(client, data, "g.csv")
    assert clash["error"]["code"] == "track_invalid"
    assert clash["error"]["details"]["reason"] == "id_clash"


def test_commit_checks_again_and_needs_a_known_key(client: TestClient) -> None:
    key = upload(client)["tracks"]["key"]
    ms.GEMEL_TRACKS[1001] = ms.GEMEL_TRACKS[2001]
    try:
        other = ms.tracks_csv("gemel", {(1001, 202312): ms.GEMEL_2023[(2001, 202312)]})
    finally:
        del ms.GEMEL_TRACKS[1001]
    # a gemel file stored under the same ids between the preview and the commit refuses it
    other_key = pt.stage(get_settings(), other)
    with database(client).sessions() as session:
        from tik.db.enums import TrackDataset
        from tik.db.models import PensionTrack

        session.add(PensionTrack(track_id=1001, dataset=TrackDataset.GEMEL))
        session.commit()
    refused = client.post(f"/api/imports/tracks/{key}/commit")
    error(refused, 409, "track_file_refused")
    assert refused.json()["details"]["reason"] == "id_clash"
    assert other_key
    assert months(client) == 0
    error(client.post("/api/imports/tracks/nope/commit"), 404, "track_file_not_found")
    error(client.post(f"/api/imports/tracks/{'0' * 64}/commit"), 404, "track_file_not_found")


@pytest.mark.postgres
def test_a_concurrent_commit_is_retried_then_reported(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = upload(client)["tracks"]["key"]
    real = pt.commit
    calls = []

    def flaky(*args: Any, **kwargs: Any) -> pt.TrackPreview:
        calls.append(1)
        if len(calls) == 1:
            raise IntegrityError("x", {}, Exception("unique"))
        return real(*args, **kwargs)

    monkeypatch.setattr(pt, "commit", flaky)
    assert client.post(f"/api/imports/tracks/{key}/commit").status_code == 200
    assert len(calls) == 2
    key = upload(client, ms.tracks_csv("gemel", ms.GEMEL_2023), "g.csv")["tracks"]["key"]

    def always(*args: Any, **kwargs: Any) -> pt.TrackPreview:
        raise IntegrityError("x", {}, Exception("unique"))

    monkeypatch.setattr(pt, "commit", always)
    error(client.post(f"/api/imports/tracks/{key}/commit"), 409, "track_file_conflict")


def test_size_limits(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A report may be 50 MB; a track file 100 MB (the biggest real one is about 53 MB)."""
    monkeypatch.setattr(imports, "MAX_FILE_BYTES", 10_000)
    monkeypatch.setattr(imports, "MAX_TRACK_FILE_BYTES", 40_000)
    junk = upload(client, b"x" * 10_001, "big.xlsx")
    assert junk["kind"] == "report" and junk["error"]["code"] == "file_too_large"
    assert "50 MB" in junk["error"]["message"]
    filler = ms.tracks_csv("pensia", {**ms.PENSIA_2023}) + b"\r\n" * 12_000
    assert 10_000 < len(filler) < 40_000
    ok = upload(client, filler, "t.csv")
    assert ok["tracks"]["rows"] == 4
    huge = upload(client, PENSIA + b"\r\n" * 40_000, "huge.csv")
    assert huge["kind"] == "report" and huge["error"]["code"] == "track_file_too_large"
    assert "100 MB" in huge["error"]["message"]


def test_a_report_in_the_same_upload_is_unaffected(client: TestClient) -> None:
    resp = client.post(
        "/api/imports",
        files=[("files", ("junk.csv", b"a,b\n1,2\n")), ("files", ("tracks.csv", PENSIA))],
    )
    junk, tracks = settled(client, resp.json()).values()
    assert junk["kind"] == "report" and junk["error"]["code"] == "unrecognized_file"
    assert tracks["kind"] == "tracks" and tracks["tracks"]["rows"] == 4


def test_a_rebuild_leaves_the_stored_tracks_alone(client: TestClient) -> None:
    from tik.ingest.rebuild import rebuild

    client.post(f"/api/imports/tracks/{upload(client)['tracks']['key']}/commit")
    mix = upload(client, ms.pensia_mix_xml(), "m.xml")["tracks"]["key"]
    client.post(f"/api/imports/tracks/{mix}/commit")
    before = months(client)
    with database(client).sessions() as session:
        rebuild(session, get_settings())
        assert session.scalar(select(func.count()).select_from(PensionTrackMix)) == 34
    assert months(client) == before == 4


def test_a_file_that_crashes_is_its_own_error_and_the_others_go_on(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(pt, "preview", boom)
    resp = client.post(
        "/api/imports",
        files=[("files", ("t.csv", PENSIA)), ("files", ("junk.csv", b"a,b\n1,2\n"))],
    )
    assert resp.status_code == 201
    crashed, junk = settled(client, resp.json()).values()
    assert crashed["kind"] == "tracks" and crashed["error"]["code"] == "internal_error"
    assert junk["error"]["code"] == "unrecognized_file"


def _mix_lines(session: Any, track: int) -> dict[tuple[int, int], tuple[Any, Any]]:
    return {
        (r.group_code, r.code): (r.amount_k, r.pct)
        for r in session.scalars(
            select(PensionTrackMix).where(
                PensionTrackMix.track_id == track, PensionTrackMix.month == date(2023, 12, 1)
            )
        )
    }


@pytest.mark.postgres
def test_a_restated_asset_mix_is_swapped_whole(client: TestClient) -> None:
    first = upload(client, ms.pensia_mix_xml(), "m.xml")["tracks"]["key"]
    client.post(f"/api/imports/tracks/{first}/commit")
    shifted = {"4701": "21.5", "4712": "16"}
    main = tuple((c, n, shifted.get(str(c), p)) for c, n, p in ms.MIX_MAIN)
    key = upload(client, ms.pensia_mix_xml(main=main), "m2.xml")["tracks"]["key"]
    assert client.post(f"/api/imports/tracks/{key}/commit").json()["differing"] == 2
    settings = get_settings()
    with database(client).sessions() as session:
        after = _mix_lines(session, 1001)
        assert after[(2, 4701)] == (D("21500.0"), D("21.5"))
        old = session.scalars(
            select(PensionTrackMixHistory).where(
                PensionTrackMixHistory.track_id == 1001,
                PensionTrackMixHistory.side == "old",
                PensionTrackMixHistory.code == 4701,
            )
        ).one()
        assert (old.pct, old.amount_k, old.file_sha256) == (D("20.5"), D("20500.0"), key)
        assert [(h.action, h.months) for h in shared_history.listing(session)] == [("replace", 2)]
        done = shared_history.restore(session, settings, key)
        assert (done.changed, done.skipped) == (2, [])
        before = _mix_lines(session, 1001)
        assert before[(2, 4701)] == (D("20500.0"), D("20.5")) and len(before) == len(after)
        assert shared_history.restore(session, settings, key).already == 2
        assert shared_history.restore(session, settings, key, undo=True).changed == 2
        assert _mix_lines(session, 1001) == after
        session.commit()


def test_a_mix_is_swapped_whole_when_the_line_sets_differ(client: TestClient) -> None:
    first = upload(client, ms.pensia_mix_xml(), "m.xml")["tracks"]["key"]
    client.post(f"/api/imports/tracks/{first}/commit")
    fewer = ms.pensia_mix_xml(main=ms.MIX_MAIN)  # same classes...
    fewer = fewer.replace(b"5101", b"5103")  # ...but one line of another set has a new code
    key = upload(client, fewer, "m3.xml")["tracks"]["key"]
    client.post(f"/api/imports/tracks/{key}/commit")
    with database(client).sessions() as session:
        changed = _mix_lines(session, 1001)
        assert (2, 4701) in changed and (4, 5103) in changed and (4, 5101) not in changed
        done = shared_history.restore(session, get_settings(), key)
        assert done.changed == 2
        restored = _mix_lines(session, 1001)
        assert (4, 5101) in restored and (4, 5103) not in restored  # not a union
        # a newer file changes the month: the restore skips it and names it
        newer = upload(
            client,
            ms.pensia_mix_xml(
                main=tuple(
                    (c, n, "21.5" if c == 4701 else ("16" if c == 4712 else p))
                    for c, n, p in ms.MIX_MAIN
                )
            ),
            "m4.xml",
        )["tracks"]["key"]
    client.post(f"/api/imports/tracks/{newer}/commit")
    with database(client).sessions() as session:
        skipped = shared_history.restore(session, get_settings(), key, undo=True).skipped
        assert [(k, t) for k, t, _ in skipped] == [("mix", 1001), ("mix", 1002)]
