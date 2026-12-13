"""Pensia-net / Gemel-net track files: parsing (four headers, encodings, blanks), the asset-mix
XML, and the store (new, equal and differing months, idempotence, id clashes)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from tik import storage
from tik.config import get_settings
from tik.db.enums import TrackDataset
from tik.db.models import PensionTrack, PensionTrackMix, PensionTrackMonth
from tik.marketdata import pension_tracks as pt

from ..synthetic import make_synthetic as ms

TODAY = date(2026, 11, 27)
PENSIA_2023 = ms.tracks_csv("pensia", ms.PENSIA_2023)
PENSIA_2024 = ms.tracks_csv("pensia", ms.PENSIA_2024, "CURRENT_DATE", "cp1255")
GEMEL_2023 = ms.tracks_csv("gemel", ms.GEMEL_2023)
GEMEL_2024 = ms.tracks_csv("gemel", ms.GEMEL_2024, "CURRENT_DATE", "cp1255")
MIX = ms.pensia_mix_xml()


def rows(data: bytes) -> tuple[TrackDataset, list[pt.TrackRow]]:
    dataset, it = pt.parse_csv(data, TODAY)
    return dataset, list(it)


def commit(session: Session, data: bytes) -> pt.TrackPreview:
    found = pt.commit(session, get_settings(), data, TODAY)
    session.commit()
    return found


def refused(data: bytes) -> pt.TrackError:
    """The error the parser raises for a file (reading all of it)."""
    with pytest.raises(pt.TrackError) as e:
        _parse_all(data)
    return e.value


def _parse_all(data: bytes) -> None:
    if pt.looks_like_csv(data):
        _, it = pt.parse_csv(data, TODAY)
        list(it)
    else:
        pt.parse_mix(data, TODAY)


# --- detection and the four headers --------------------------------------------------------


def test_the_four_headers_are_detected_by_structure() -> None:
    for data, dataset in [
        (PENSIA_2023, TrackDataset.PENSIA),
        (PENSIA_2024, TrackDataset.PENSIA),
        (GEMEL_2023, TrackDataset.GEMEL),
        (GEMEL_2024, TrackDataset.GEMEL),
    ]:
        assert pt.looks_like_track_file(data)
        found, parsed = rows(data)
        assert found is dataset and parsed
    assert pt.looks_like_track_file(MIX) and not pt.looks_like_csv(MIX)
    assert not pt.looks_like_track_file(ms.maya_prices_csv())
    assert not pt.looks_like_track_file(b"")


def test_encodings_utf8_bom_and_windows_1255() -> None:
    assert PENSIA_2023.startswith(b"\xef\xbb\xbf") and not PENSIA_2024.startswith(b"\xef\xbb\xbf")
    _, a = rows(PENSIA_2023)
    _, b = rows(PENSIA_2024)
    assert a[0].name == "מסלול כללי לדוגמה" and b[0].name == "מסלול כללי לדוגמה"
    # neither UTF-8 nor Windows-1255 (0x81 is undefined in both)
    bad = PENSIA_2024.replace("דוגמה".encode("cp1255"), b"\x81\x81", 1)
    assert refused(bad).reason == "encoding"


def test_values_blank_is_unknown_and_negative_kept() -> None:
    _, parsed = rows(PENSIA_2023)
    by = {(r.track_id, r.month): r for r in parsed}
    r = by[(1001, date(2023, 12, 1))]
    assert r.values == (
        D("-0.45"),
        D("1510.75"),
        D("0.22"),
        D("1.5"),
        D("605"),
        D("301"),
        D("150.5"),
    )
    blank = by[(1002, date(2023, 11, 1))]
    assert blank.values == (None, D("800.4"), D("0.3"), None, D("400.2"), None, None)
    assert blank.managing_corporation == "חברה מנהלת א" and blank.target_population is None
    # a zero is a zero, not unknown
    _, gemel = rows(GEMEL_2023)
    assert gemel[1].values[3] == D("0")
    assert gemel[0].target_population == "כלל האוכלוסייה" and gemel[0].sub_specialization == 'חו"ל'
    assert gemel[1].specialization is None  # a blank text is unknown


def test_bad_headers_fail_loudly_with_a_reason() -> None:
    near = PENSIA_2023.replace(b"MONTHLY_YIELD", b"MONTHLY_YIELDS", 1)
    assert pt.looks_like_csv(near) and refused(near).reason == "header"
    no_tail = PENSIA_2023.replace(b",REPORTING_YEAR", b"", 1)
    assert refused(no_tail).reason == "header"
    assert refused(b"FUND_ID,x\r\n").reason == "header"
    assert refused(b"FUND_ID,\xef\xbb\xbf\r\n").reason == "header"


def test_bad_rows_name_their_line() -> None:
    lines = PENSIA_2023.decode("utf-8-sig").splitlines()

    def edit(index: int, old: str, new: str) -> bytes:
        copy = list(lines)
        copy[index] = copy[index].replace(old, new, 1)
        return "\r\n".join(copy).encode("utf-8-sig")

    for data, reason in [
        (edit(1, ",1500.5,", ",1,500.5,"), "columns"),
        (edit(1, ",1500.5,", ",abc,"), "number"),
        (edit(1, ",202311,", ",202313,"), "month"),
        (edit(1, ",202311,", ",203011,"), "month"),
        (edit(1, ",202311,", ",2023,"), "month"),
        (edit(1, "1001,", "x1001,"), "id"),
        (edit(1, ",1500.5,", ",1" + "0" * 20 + ","), "too_large"),
        (edit(1, ",1500.5,", ",1" + "0" * 70 + ","), "too_large"),
    ]:
        error = refused(data)
        assert error.reason == reason and error.params.get("line") == 2, reason


def test_more_than_twelve_decimals_fail_loudly() -> None:
    data = PENSIA_2023.replace(b",1500.5,", b",1500.1234567890123,", 1)
    e = refused(data)
    assert e.reason == "decimals" and e.params["line"] == 2
    ok = PENSIA_2023.replace(b",1500.5,", b",1500.123456789012,", 1)
    assert rows(ok)[1][0].values[1] == D("1500.123456789012")


def test_duplicate_months_identical_are_tolerated_and_different_fail(session: Session) -> None:
    text = PENSIA_2023.decode("utf-8-sig").splitlines()
    same = "\r\n".join([*text, text[1]]).encode("utf-8-sig")
    assert pt.preview(session, same, TODAY).rows == 4  # counted once
    other = "\r\n".join([*text, text[1].replace(",1500.5,", ",1500.6,")]).encode("utf-8-sig")
    with pytest.raises(pt.TrackError) as e:
        pt.preview(session, other, TODAY)
    assert e.value.reason == "duplicate" and e.value.params["track"] == 1001


# --- the asset-mix XML ---------------------------------------------------------------------


def test_mix_parses_every_row_and_skips_the_empty_one() -> None:
    mix = pt.parse_mix(MIX, TODAY)
    assert set(mix.mixes) == {(1001, date(2023, 12, 1)), (1002, date(2023, 12, 1))}
    lines = mix.mixes[(1001, date(2023, 12, 1))]
    assert len(lines) == 17  # 10 main classes + 2 traded + 2 Israel/abroad + 3 exposures
    stocks = lines[(2, 4705)]
    assert stocks == pt.MixLine("מניות", "עשרת הסוגים העיקריים", D("30750.0"), D("30.75"))
    assert lines[(4, 5102)].pct == D("20")
    assert lines[(1000, 4751)] == pt.MixLine("חשיפה למניות", "חשיפות", D("45000.0"), D("45"))
    assert mix.funds == {1001: (50, "קרן פנסיה לדוגמה"), 1002: (50, "קרן פנסיה לדוגמה")}
    assert sum(pct for (g, _), ln in lines.items() if g == 2 and (pct := ln.pct)) == D("100")


def test_mix_sum_off_by_more_than_the_tolerance_fails() -> None:
    off = tuple((c, n, p if c != 4705 else "31.5") for c, n, p in ms.MIX_MAIN)  # +0.75
    e = refused(ms.pensia_mix_xml(main=off))
    assert e.reason == "mix_sum" and e.params["track"] == 1001 and e.params["total"] == "100.75"
    near = tuple((c, n, p if c != 4705 else "31.1") for c, n, p in ms.MIX_MAIN)  # +0.35
    assert pt.parse_mix(ms.pensia_mix_xml(main=near), TODAY).mixes
    gone = tuple(row for row in ms.MIX_MAIN if row[0] != 4705)  # -30.75
    assert refused(ms.pensia_mix_xml(main=gone)).reason == "mix_sum"


def test_mix_without_group_two_or_with_a_blank_share_fails() -> None:
    text = MIX.decode()
    no_main = text.replace("<ID_SUG_NECHES_KVUTZA>2<", "<ID_SUG_NECHES_KVUTZA>9<")
    assert refused(no_main.encode()).reason == "mix_missing"
    blank = text.replace("<ACHUZ_SUG_NECHES>30.75<", "<ACHUZ_SUG_NECHES><", 1)
    assert refused(blank.encode()).reason == "mix_missing"


def test_mix_structure_errors() -> None:
    text = MIX.decode()
    assert refused(b"<ROOT><ROW>").reason == "xml_unreadable"
    assert refused(text.replace("<ROW/>", "<OTHER/>").encode()).reason == "xml_structure"
    gone = text.replace("<TKF_DIVUACH>202312</TKF_DIVUACH>", "", 1)
    assert refused(gone.encode()).reason == "xml_structure"
    assert (
        refused(text.replace("<ID_SUG_NECHES>4701<", "<ID_SUG_NECHES>x<").encode()).reason
        == "xml_id"
    )
    e = refused(text.replace(">30.75<", ">x<", 1).encode())
    assert e.reason == "xml_number" and "row" in e.params and "line" not in e.params
    assert refused(text.replace("202312", "203512", 1).encode()).reason == "xml_month"
    assert refused(b"<ROOT><ROW/></ROOT>").reason == "no_rows"
    # an entity or a DOCTYPE is refused before parsing
    bomb = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]>' + MIX.split(b"?>", 1)[1]
    assert refused(bomb).reason == "xml_unsafe"


def test_a_description_is_only_allowed_first() -> None:
    text = MIX.decode()
    assert "<ROWSET><DESCRIPTION></DESCRIPTION>" in text
    assert pt.parse_mix(MIX, TODAY).mixes
    moved = text.replace("<DESCRIPTION></DESCRIPTION>", "").replace(
        "<ROW/>", "<DESCRIPTION/><ROW/>"
    )
    assert refused(moved.encode()).reason == "xml_structure"


def test_mix_duplicates_identical_tolerated_different_fail() -> None:
    text = MIX.decode()
    first = text[text.index("<ROW><") : text.index("</ROW>") + 6]
    assert pt.parse_mix(text.replace("</ROWSET>", first + "</ROWSET>").encode(), TODAY).mixes
    changed = first.replace("<ACHUZ_SUG_NECHES>20.5<", "<ACHUZ_SUG_NECHES>20.6<")
    dup = refused(text.replace("</ROWSET>", changed + "</ROWSET>").encode())
    assert dup.reason == "duplicate" and dup.params["track"] == 1001
    assert dup.params["month"] == "2023-12-01"


# --- the store -----------------------------------------------------------------------------


def stored_months(session: Session) -> dict[tuple[int, date], PensionTrackMonth]:
    return {(m.track_id, m.month): m for m in session.scalars(select(PensionTrackMonth))}


def test_preview_commit_and_idempotent_reimport(session: Session) -> None:
    found = pt.preview(session, PENSIA_2023, TODAY)
    assert (found.dataset, found.file_type) == (TrackDataset.PENSIA, "csv")
    assert (found.first_month, found.last_month, found.months) == (
        date(2023, 11, 1),
        date(2023, 12, 1),
        2,
    )
    assert (found.tracks, found.new_tracks, found.rows) == (2, 2, 4)
    assert (found.new, found.equal, found.differing, found.first_differing) == (4, 0, 0, None)
    assert (
        session.scalar(select(func.count()).select_from(PensionTrackMonth)) == 0
    )  # nothing written

    committed = commit(session, PENSIA_2023)
    assert committed.new == 4 and committed.sha256 == found.sha256
    months = stored_months(session)
    assert len(months) == 4
    m = months[(1001, date(2023, 12, 1))]
    assert (m.monthly_return_pct, m.total_assets_m, m.mgmt_fee_pct, m.deposit_fee_pct) == (
        D("-0.45"),
        D("1510.75"),
        D("0.22"),
        D("1.5"),
    )
    assert (m.stock_exposure_m, m.foreign_exposure_m, m.fx_exposure_m) == (
        D("605"),
        D("301"),
        D("150.5"),
    )
    blank = months[(1002, date(2023, 11, 1))]
    assert blank.monthly_return_pct is None and blank.deposit_fee_pct is None
    track = session.get(PensionTrack, 1002)
    assert track is not None
    assert (track.dataset, track.name, track.meta_month) == (
        TrackDataset.PENSIA,
        "מסלול מנייתי לדוגמה",
        date(2023, 12, 1),
    )

    again = commit(session, PENSIA_2023)
    assert (again.new, again.equal, again.differing) == (0, 4, 0)
    assert len(stored_months(session)) == 4


def test_a_differing_month_is_counted_and_replaced(session: Session) -> None:
    commit(session, PENSIA_2023)
    restated = dict(ms.PENSIA_2023)
    restated[(1001, 202312)] = ("-0.5", "1510.75", "0.22", "1.5", "605", "301", "150.5")
    data = ms.tracks_csv("pensia", restated)
    found = pt.preview(session, data, TODAY)
    assert (found.new, found.equal, found.differing) == (0, 3, 1)
    assert found.first_differing == (1001, date(2023, 12, 1))
    assert found.first_differing_name == "מסלול כללי לדוגמה"
    assert stored_months(session)[(1001, date(2023, 12, 1))].monthly_return_pct == D("-0.45")
    commit(session, data)
    assert stored_months(session)[(1001, date(2023, 12, 1))].monthly_return_pct == D("-0.5")
    assert len(stored_months(session)) == 4


def test_a_blank_replacing_a_value_is_a_difference(session: Session) -> None:
    commit(session, PENSIA_2023)
    blanked = dict(ms.PENSIA_2023)
    blanked[(1001, 202311)] = ("", "1500.5", "0.22", "1.5", "600.2", "300.1", "150.05")
    assert pt.preview(session, ms.tracks_csv("pensia", blanked), TODAY).differing == 1


def test_a_newer_file_adds_months_and_the_latest_name_wins(session: Session) -> None:
    commit(session, PENSIA_2023)
    renamed = ms.tracks_csv("pensia", ms.PENSIA_2024, "CURRENT_DATE", "cp1255")
    renamed = renamed.replace(
        "מסלול מנייתי לדוגמה".encode("cp1255"), "מסלול מנייתי חדש".encode("cp1255")
    )
    found = commit(session, renamed)
    assert (found.new, found.new_tracks, found.tracks) == (4, 0, 2)
    assert len(stored_months(session)) == 8
    track = session.get(PensionTrack, 1002)
    assert (
        track is not None
        and track.name == "מסלול מנייתי חדש"
        and track.meta_month == date(2024, 2, 1)
    )
    # an older file again never takes the name back
    commit(session, PENSIA_2023)
    session.refresh(track)
    assert track.name == "מסלול מנייתי חדש" and track.meta_month == date(2024, 2, 1)


def test_gemel_keeps_its_own_fields(session: Session) -> None:
    commit(session, GEMEL_2023)
    commit(session, GEMEL_2024)
    track = session.get(PensionTrack, 2001)
    assert track is not None and track.dataset is TrackDataset.GEMEL
    assert (track.target_population, track.specialization, track.sub_specialization) == (
        "כלל האוכלוסייה",
        "מניות",
        'חו"ל',
    )
    assert track.managing_corporation == "חברה מנהלת ב" and track.meta_month == date(2024, 2, 1)
    assert len(stored_months(session)) == 5


def test_a_track_id_in_both_datasets_fails_loudly(session: Session) -> None:
    commit(session, PENSIA_2023)
    clash = dict(ms.GEMEL_2023)
    clash[(1001, 202312)] = clash.pop((2001, 202312))
    ms.GEMEL_TRACKS[1001] = ms.GEMEL_TRACKS[2001]
    try:
        data = ms.tracks_csv("gemel", clash)
    finally:
        del ms.GEMEL_TRACKS[1001]
    with pytest.raises(pt.TrackError) as e:
        pt.preview(session, data, TODAY)
    assert e.value.reason == "id_clash" and e.value.params["track"] == 1001
    with pytest.raises(pt.TrackError):
        pt.commit(session, get_settings(), data, TODAY)
    assert len(stored_months(session)) == 4  # nothing was written
    # and the mix of a gemel track
    commit(session, GEMEL_2023)
    session.add(PensionTrack(track_id=1003, dataset=TrackDataset.GEMEL))
    session.commit()
    ms.MIX_TRACKS[1003] = (50, "x")
    try:
        mix = ms.pensia_mix_xml(tracks=(1003,))
    finally:
        del ms.MIX_TRACKS[1003]
    with pytest.raises(pt.TrackError) as e2:
        pt.preview(session, mix, TODAY)
    assert e2.value.reason == "id_clash"


def test_a_file_with_no_rows_or_an_unrecognized_one(session: Session) -> None:
    header_only = PENSIA_2023.splitlines()[0] + b"\r\n"
    with pytest.raises(pt.TrackError) as e:
        pt.preview(session, header_only, TODAY)
    assert e.value.reason == "no_rows"
    with pytest.raises(pt.TrackError) as e2:
        pt.preview(session, b"hello", TODAY)
    assert e2.value.reason == "unrecognized"


def test_mix_store_new_equal_and_differing(session: Session) -> None:
    found = pt.preview(session, MIX, TODAY)
    assert (found.dataset, found.file_type, found.tracks, found.new_tracks) == (
        TrackDataset.PENSIA,
        "mix",
        2,
        2,
    )
    assert (found.rows, found.new, found.equal, found.differing) == (2, 2, 0, 0)
    commit(session, MIX)
    assert session.scalar(select(func.count()).select_from(PensionTrackMix)) == 34
    row = session.get(PensionTrackMix, (1001, date(2023, 12, 1), 2, 4705))
    assert row is not None
    assert (row.name, row.amount_k, row.pct) == ("מניות", D("30750"), D("30.75"))
    track = session.get(PensionTrack, 1001)
    assert track is not None
    assert (track.fund_id, track.fund_name, track.dataset, track.name) == (
        50,
        "קרן פנסיה לדוגמה",
        TrackDataset.PENSIA,
        None,
    )
    assert commit(session, MIX).equal == 2

    # the track's name comes later from a CSV, the fund stays
    commit(session, PENSIA_2023)
    session.refresh(track)
    assert track.name == "מסלול כללי לדוגמה" and track.fund_id == 50

    shifted = tuple(
        (c, n, p if c not in (4705, 4708) else {"4705": "28.75", "4708": "6.5"}[str(c)])
        for c, n, p in ms.MIX_MAIN
    )
    data = ms.pensia_mix_xml(main=shifted, tracks=(1001,))
    found = pt.preview(session, data, TODAY)
    assert (found.differing, found.first_differing, found.first_differing_name) == (
        1,
        (1001, date(2023, 12, 1)),
        "מסלול כללי לדוגמה",
    )
    commit(session, data)
    row = session.get(PensionTrackMix, (1001, date(2023, 12, 1), 2, 4705))
    assert row is not None
    session.refresh(row)
    assert row is not None and row.pct == D("28.75")
    assert session.scalar(select(func.count()).select_from(PensionTrackMix)) == 34  # replaced


def test_a_newer_fund_name_wins_and_an_older_never_takes_it_back(session: Session) -> None:
    commit(session, MIX)
    later = MIX.replace(b"202312", b"202401").replace(
        "קרן פנסיה לדוגמה".encode(), "קרן חדשה".encode()
    )
    commit(session, later)
    track = session.get(PensionTrack, 1001)
    assert track is not None and (track.fund_name, track.fund_month) == (
        "קרן חדשה",
        date(2024, 1, 1),
    )
    commit(session, MIX)
    session.refresh(track)
    assert track.fund_name == "קרן חדשה"


def test_a_correct_file_for_the_same_month_fixes_a_wrong_name_and_fund(session: Session) -> None:
    """Old names and funds aren't kept (old#326), so a commit of the correct file must fix them.
    (The app and `tik import` don't yet offer to commit a mix file that changes only the fund:
    old#386.)"""
    wrong_mix = MIX.replace("קרן פנסיה לדוגמה".encode(), "קרן שגויה".encode())
    wrong_csv = PENSIA_2023.replace("מסלול כללי לדוגמה".encode(), "מסלול שגוי".encode())
    commit(session, wrong_mix)
    commit(session, wrong_csv)
    track = session.get(PensionTrack, 1001)
    assert track is not None
    assert (track.name, track.fund_name) == ("מסלול שגוי", "קרן שגויה")
    commit(session, MIX)
    commit(session, PENSIA_2023)
    session.refresh(track)
    assert (track.name, track.fund_name) == ("מסלול כללי לדוגמה", "קרן פנסיה לדוגמה")


def test_a_large_file_is_read_without_per_row_queries(session: Session) -> None:
    """Guards the batching of preview and commit: a file of thousands of month rows costs a
    bounded number of SQL statements (a per-row lookup or insert would issue one or more per
    row), counted instead of timed so the test is fast and does not depend on the machine."""
    tracks = 60
    rows_ = {}
    for track in range(1, tracks + 1):
        ms.PENSIA_TRACKS[10_000 + track] = ms.PENSIA_TRACKS[1001]
        for month in range(97):
            year, mon = 2015 + month // 12, month % 12 + 1
            rows_[(10_000 + track, year * 100 + mon)] = ("0.5", "100", "0.2", "1", "50", "20", "10")
    try:
        data = ms.tracks_csv("pensia", rows_)
    finally:
        for track in range(1, tracks + 1):
            del ms.PENSIA_TRACKS[10_000 + track]
    total = tracks * 97
    assert len(rows_) == total == 5_820
    statements: list[str] = []

    def count(*args: object) -> None:
        statements.append("x")

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", count)
    try:
        found = pt.preview(session, data, TODAY)
        assert found.new == total
        commit(session, data)
        assert session.scalar(select(func.count()).select_from(PensionTrackMonth)) == total
        assert pt.preview(session, data, TODAY).equal == total
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(statements) < 200  # about 20 are used; per row it would be over 5,820


# --- staging an upload ---------------------------------------------------------------------


def test_staging_keeps_a_file_until_committed_and_drops_old_ones(tmp_path: Path) -> None:
    settings = get_settings()
    key = pt.stage(settings, PENSIA_2023, now=1000.0)
    assert key == pt.sha256_hex(PENSIA_2023) and pt.staged(settings, key) == PENSIA_2023
    pt.unstage(settings, key)
    with pytest.raises(FileNotFoundError):
        pt.staged(settings, key)
    pt.unstage(settings, key)  # already gone
    with pytest.raises(FileNotFoundError):
        pt.staged(settings, "../x")
    pt.unstage(settings, "../x")  # not a key: nothing happens
    old = pt.stage(settings, GEMEL_2023, now=1000.0)
    path = settings.data_dir / storage.STAGING_DIR / f"{old}.tracks"
    import os

    os.utime(path, (1000.0, 1000.0))
    pt.stage(settings, GEMEL_2024, now=1000.0 + storage.STAGING_MAX_AGE + 1)
    assert not path.exists()
    assert pt.is_track_file(tmp_path / "missing.csv") is False
    f = tmp_path / "p.csv"
    f.write_bytes(PENSIA_2023)
    assert pt.is_track_file(f)


def test_xml_that_is_not_utf8_is_refused_before_parsing() -> None:
    text = MIX.decode()
    assert refused(MIX.replace(b'encoding="UTF-8"', b'encoding="UTF-16"')).reason == "xml_encoding"
    assert refused(text.encode("utf-16")).reason == "xml_encoding"
    assert refused(MIX.replace("קרן".encode(), "קרן".encode("cp1255"))).reason == "xml_encoding"
    assert pt.parse_mix(b"\xef\xbb\xbf" + MIX, TODAY).mixes  # a UTF-8 BOM is fine
    plain = MIX.replace(b'<?xml version="1.0" encoding="UTF-8"?>\n', b"")
    assert pt.parse_mix(plain, TODAY).mixes  # no declaration: UTF-8


def test_a_changed_name_alone_is_counted_and_stored(session: Session) -> None:
    commit(session, PENSIA_2023)
    renamed = ms.tracks_csv("pensia", ms.PENSIA_2023).replace(
        "מסלול כללי לדוגמה".encode(), "מסלול כללי חדש".encode()
    )
    found = pt.preview(session, renamed, TODAY)
    assert (found.new, found.differing, found.updated_tracks, found.changes) == (0, 0, 1, 1)
    track = session.get(PensionTrack, 1001)
    assert track is not None and track.name == "מסלול כללי לדוגמה"  # a preview changes nothing
    assert commit(session, renamed).updated_tracks == 1
    session.refresh(track)
    assert track.name == "מסלול כללי חדש"
    assert pt.preview(session, renamed, TODAY).changes == 0
    # a track the file adds is not an update
    assert pt.preview(session, GEMEL_2023, TODAY).updated_tracks == 0


def test_a_changed_fund_alone_is_counted_and_stored(session: Session) -> None:
    other_id = MIX.replace(b"<ID_KRN>50<", b"<ID_KRN>51<")
    other_name = MIX.replace("קרן פנסיה לדוגמה".encode(), "קרן פנסיה אחרת".encode())
    first = pt.preview(session, MIX, TODAY)
    assert (first.new_tracks, first.updated_tracks) == (2, 0)  # a track the file adds isn't one
    assert commit(session, MIX).updated_tracks == 0
    track = session.get(PensionTrack, 1001)
    assert track is not None
    for data, fund in [
        (other_id, (51, "קרן פנסיה לדוגמה")),
        (other_name, (50, "קרן פנסיה אחרת")),
        (MIX, (50, "קרן פנסיה לדוגמה")),  # the correct file for the same month fixes it
    ]:
        before = (track.fund_id, track.fund_name)
        found = pt.preview(session, data, TODAY)
        assert (found.new, found.differing, found.equal) == (0, 0, 2)
        assert (found.updated_tracks, found.changes) == (2, 2)
        session.refresh(track)
        assert (track.fund_id, track.fund_name) == before  # a preview changes nothing
        assert commit(session, data).updated_tracks == 2
        session.refresh(track)
        assert (track.fund_id, track.fund_name) == fund
        assert pt.preview(session, data, TODAY).changes == 0
    # only the tracks whose fund differs are counted
    one = ms.pensia_mix_xml(tracks=(1001,)).replace(b"<ID_KRN>50<", b"<ID_KRN>51<")
    assert pt.preview(session, one, TODAY).updated_tracks == 1


def test_a_fund_from_an_older_month_or_a_file_without_one_is_not_a_change(
    session: Session,
) -> None:
    commit(session, MIX)
    commit(session, ms.pensia_mix_xml(month=202401))
    older = MIX.replace(b"<ID_KRN>50<", b"<ID_KRN>51<")
    assert pt.preview(session, older, TODAY).changes == 0
    none = ms.pensia_mix_xml(month=202401).replace(b"<ID_KRN>50<", b"<ID_KRN><")
    none = none.replace("<SHM_KRN>קרן פנסיה לדוגמה<".encode(), b"<SHM_KRN><")
    assert pt.preview(session, none, TODAY).changes == 0
    commit(session, none)
    track = session.get(PensionTrack, 1001)
    assert track is not None
    session.refresh(track)
    assert (track.fund_id, track.fund_month) == (50, date(2024, 1, 1))


def test_a_stored_tracks_first_fund_is_counted(session: Session) -> None:
    none = MIX.replace(b"<ID_KRN>50<", b"<ID_KRN><")
    none = none.replace("<SHM_KRN>קרן פנסיה לדוגמה<".encode(), b"<SHM_KRN><")
    commit(session, none)
    found = pt.preview(session, MIX, TODAY)
    assert (found.equal, found.updated_tracks, found.changes) == (2, 2, 2)


def test_staging_leaves_no_temporary_file_and_drops_stale_ones() -> None:
    settings = get_settings()
    root = settings.data_dir / storage.STAGING_DIR
    root.mkdir(parents=True)
    stale = root / ".abc.tmp"
    stale.write_bytes(b"x")
    import os

    os.utime(stale, (1000.0, 1000.0))
    pt.stage(settings, PENSIA_2023, now=1000.0 + storage.STAGING_MAX_AGE + 1)
    assert not stale.exists()
    assert [p.name for p in root.iterdir()] == [pt.sha256_hex(PENSIA_2023) + ".tracks"]


def test_staging_failure_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()

    def boom(*_a: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("os.replace", boom)
    with pytest.raises(OSError):
        pt.stage(settings, PENSIA_2023)
    assert list((settings.data_dir / storage.STAGING_DIR).iterdir()) == []
