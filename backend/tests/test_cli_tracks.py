"""`tik import FILE` with a Pensia-net / Gemel-net track file."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select

from tik.cli import main
from tik.config import get_settings
from tik.db.models import PensionTrackMix, PensionTrackMonth, PensionTrackMonthHistory, User
from tik.db.session import open_database
from tik.ingest import cli_tracks

from .synthetic import make_synthetic as ms


def count(model: type) -> int:
    db = open_database(get_settings())
    with db.sessions() as session:
        n = session.scalar(select(func.count()).select_from(model)) or 0
    db.close()
    return n


def write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def test_an_answer_of_no_writes_nothing_and_yes_stores(tmp_path: Path) -> None:
    path = write(tmp_path, "p.csv", ms.tracks_csv("pensia", ms.PENSIA_2023))
    out: list[str] = []
    asked: list[str] = []

    def no(q: str) -> str:
        asked.append(q)
        return "n"

    assert cli_tracks.run([path], get_settings(), no, out.append, False) == 0
    assert "skipped: not approved" in out and asked == ["Commit? [y/N] "]
    assert any("pensia tracks: 2 track(s) (2 new), 2 month(s) 11/2023 - 12/2023" in x for x in out)
    assert any("4 track-month(s): 4 new, 0 already stored and equal, 0 already" in x for x in out)
    assert count(PensionTrackMonth) == 0

    out.clear()
    assert cli_tracks.run([path], get_settings(), lambda q: "y", out.append, False) == 1
    assert "committed" in out and count(PensionTrackMonth) == 4
    out.clear()
    assert cli_tracks.run([path], get_settings(), lambda q: "", out.append, False) == 1
    assert "no changes" in out and out[-1].strip() == "1 of 1 track file(s) imported"


def test_a_restated_month_names_the_first_difference(tmp_path: Path) -> None:
    out: list[str] = []
    first = write(tmp_path, "a.csv", ms.tracks_csv("pensia", ms.PENSIA_2023))
    cli_tracks.run([first], get_settings(), lambda q: "", out.append, True)
    restated = dict(ms.PENSIA_2023)
    restated[(1001, 202311)] = ("9", "1500.5", "0.22", "1.5", "600.2", "300.1", "150.05")
    second = write(tmp_path, "b.csv", ms.tracks_csv("pensia", restated))
    out.clear()
    assert cli_tracks.run([second], get_settings(), lambda q: "", out.append, True) == 1
    assert "first difference: track 1001, 11/2023" in out
    assert any("1 already stored with other values (replaced when saved)" in x for x in out)


def test_the_cli_runs_as_the_local_operator_and_can_restore(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = write(tmp_path, "a.csv", ms.tracks_csv("pensia", ms.PENSIA_2023))
    cli_tracks.run([first], get_settings(), lambda q: "", lambda _: None, True)
    restated = dict(ms.PENSIA_2023)
    restated[(1001, 202311)] = ("9", "1500.5", "0.22", "1.5", "600.2", "300.1", "150.05")
    second = write(tmp_path, "b.csv", ms.tracks_csv("pensia", restated))
    cli_tracks.run([second], get_settings(), lambda q: "", lambda _: None, True)
    db = open_database(get_settings())
    with db.sessions() as session:
        (kept,) = session.scalars(select(PensionTrackMonthHistory)).all()
        local = session.scalar(select(User.id).where(User.is_local.is_(True)))
        assert kept.user_id == local is not None
    db.close()
    assert main(["shared-history", "list"]) == 0
    assert f"{kept.file_sha256}  replace  1 month(s)" in capsys.readouterr().out
    assert main(["shared-history", "restore"]) == 2  # no --file
    assert main(["shared-history", "restore", "--file", "e" * 64]) == 1
    assert main(["shared-history", "restore", "--file", kept.file_sha256]) == 0
    db = open_database(get_settings())
    with db.sessions() as session:
        row = session.get(PensionTrackMonth, (1001, date(2023, 11, 1)))
        assert row is not None and row.monthly_return_pct == Decimal(
            ms.PENSIA_2023[(1001, 202311)][0]
        )
    db.close()
    capsys.readouterr()
    assert main(["shared-history", "restore", "--file", kept.file_sha256]) == 0  # nothing to do
    assert "0 month(s) changed" in capsys.readouterr().out
    assert main(["shared-history", "restore", "--file", kept.file_sha256, "--undo"]) == 0
    # a newer file changes the month: the restore names it and changes nothing
    restated[(1001, 202311)] = ("8", "1500.5", "0.22", "1.5", "600.2", "300.1", "150.05")
    third = write(tmp_path, "c.csv", ms.tracks_csv("pensia", restated))
    cli_tracks.run([third], get_settings(), lambda q: "", lambda _: None, True)
    capsys.readouterr()
    assert main(["shared-history", "restore", "--file", kept.file_sha256]) == 1
    assert "1 month(s) skipped" in capsys.readouterr().out
    assert main(["shared-history", "list"]) == 0
    assert "restore" in capsys.readouterr().out


def test_shared_history_list_when_empty(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["shared-history", "list"]) == 0
    assert "was ever replaced" in capsys.readouterr().out


def test_the_mix_and_a_bad_file(tmp_path: Path) -> None:
    mix = write(tmp_path, "m.xml", ms.pensia_mix_xml())
    bad = write(
        tmp_path, "bad.csv", ms.tracks_csv("pensia", ms.PENSIA_2023).replace(b"ALPHA", b"X")
    )
    out: list[str] = []
    assert (
        cli_tracks.run([mix, bad, tmp_path / "gone.csv"], get_settings(), str, out.append, True)
        == 1
    )
    assert any(x.startswith("asset mix of pension tracks (pensia): 2 track(s)") for x in out)
    assert any(x.startswith("skipped: the header row isn't") for x in out)
    assert any(x.startswith("skipped:") and "gone.csv" in x for x in out)
    assert count(PensionTrackMix) == 34


def test_a_file_that_changes_only_a_fund_or_a_name_is_offered(tmp_path: Path) -> None:
    mix, csv = ms.pensia_mix_xml(), ms.tracks_csv("pensia", ms.PENSIA_2023)
    refund = mix.replace(b"<ID_KRN>50<", b"<ID_KRN>51<")
    rename = csv.replace("מסלול כללי לדוגמה".encode(), "מסלול כללי חדש".encode())
    stored = [write(tmp_path, "a.csv", csv), write(tmp_path, "a.xml", mix)]
    assert cli_tracks.run(stored, get_settings(), str, lambda _: None, True) == 2
    for name, data, line in [
        ("b.xml", refund, "2 stored track(s) with a new fund"),
        ("b.csv", rename, "1 stored track(s) with a new name or description"),
    ]:
        path = write(tmp_path, name, data)
        out: list[str] = []
        assert cli_tracks.run([path], get_settings(), lambda q: "y", out.append, False) == 1
        assert "committed" in out and any(x.endswith(line) for x in out)
        out.clear()
        cli_tracks.run([path], get_settings(), lambda q: "y", out.append, False)
        assert "no changes" in out and not any("stored track(s) with" in x for x in out)


def test_tik_import_routes_a_track_file_without_a_portfolio_match(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write(tmp_path, "g.csv", ms.tracks_csv("gemel", ms.GEMEL_2024, "CURRENT_DATE", "cp1255"))
    assert main(["import", str(path), "--portfolio", "Anything", "--yes"]) == 0
    assert "gemel tracks" in capsys.readouterr().out
    assert count(PensionTrackMonth) == 3


def test_another_machine_holding_the_data_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Held:
        hostname = "other-machine"

    monkeypatch.setattr(cli_tracks.lock, "held_elsewhere", lambda _path: Held())
    with pytest.raises(SystemExit, match="other-machine"):
        cli_tracks.run([tmp_path / "x.csv"], get_settings(), str, print, True)


def test_portfolio_is_optional_only_for_track_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    track = write(tmp_path, "t.csv", ms.tracks_csv("pensia", ms.PENSIA_2023))
    assert main(["import", str(track), "--yes"]) == 0
    assert count(PensionTrackMonth) == 4
    other = write(tmp_path, "r.xlsx", b"x")
    assert main(["import", str(track), str(other), "--yes"]) == 2
    assert "--portfolio is required" in capsys.readouterr().out
