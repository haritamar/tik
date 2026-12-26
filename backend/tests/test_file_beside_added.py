"""A manual file imported after rows that an assistant's batch added (#476): it doesn't replace
them, so a row that looks like one of them is asked about before the file is saved. Invented
values."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.api.main import create_app
from tik.api.previews import build_preview
from tik.config import Settings, get_settings
from tik.db.enums import ImportStatus
from tik.db.migrate import migrate
from tik.db.models import Account, Import, Portfolio, Transaction
from tik.db.session import open_database
from tik.importers.base import ReportFile
from tik.ingest.added_answers import Answer, answer, removal, remove
from tik.ingest.added_checks import Where
from tik.ingest.added_rows import ADDED
from tik.ingest.cli_import import Options, run
from tik.ingest.staging import (
    AlreadyImportedError,
    ImportError_,
    ImportService,
    PreviewChangedError,
)

from .api.test_routes import database, error
from .test_added import deposit, rebuilt, stored
from .test_added_checks import (
    amounts,
    broker,
    check,
    conflicts,
    flat,
    home_row,
    of_home,
    one,
    send,
)
from .test_cli_import import Script, lines
from .test_manual import correction, manual, official_otsar
from .test_property_rows import rows_file

Y2025 = "01/01/2025,31/12/2025"
REPAIR = "20/03/2025,repair,owner,ILS,500,,"


@pytest.fixture
def settings() -> Settings:
    s = get_settings()
    migrate(s)
    return s


@pytest.fixture
def session(settings: Settings) -> Iterator[Session]:
    db = open_database(settings)
    with db.sessions() as s:
        yield s
    db.close()


@pytest.fixture
def svc(session: Session, settings: Settings) -> ImportService:
    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    return ImportService(session, settings, portfolio.id, today=date(2026, 11, 1))


def home_file(*rows: str, covers: str = Y2025) -> ReportFile:
    return ReportFile("home.csv", rows_file(*rows, home="Flat", covers=covers))


def repair_added(svc: ImportService, home: Account, *amounts_: str) -> Import:
    rows = [home_row("repair", a, "2025-03-10", "owner") for a in amounts_ or ("500",)]
    imp = of_home(svc, home, *rows)
    svc.commit(imp.id)
    return imp


def file_deposits(svc: ImportService, account: Account, *rows: tuple[str, str]) -> Import:
    """A history file of a broker's account, staged."""
    text = [f"{day},deposit,,,,,ILS,{amount},,," for day, amount in rows]
    imp = svc.stage(manual(text, "excellence", covers=Y2025))
    svc.update(imp.id, account_id=account.id)
    return imp


def numbers(svc: ImportService, imp: Import) -> list[int]:
    """The rows of the file that it asks about."""
    return [n for n, r in check(svc, imp).rows.items() if r.alike]


def say(svc: ImportService, imp: Import, number: int, said: Answer) -> None:
    answer(svc, imp, [number], said, check(svc, imp).rows[number].alike[0].key)


@pytest.mark.parametrize(
    ("said", "left"), [(Answer.SAME, [-500]), (Answer.DIFFERENT, [-500, -500])]
)
def test_the_same_repair_in_a_batch_and_then_in_a_file(
    said: Answer, left: list[int], svc: ImportService, session: Session, settings: Settings
) -> None:
    batch = repair_added(svc, flat(svc, session))
    imp = svc.stage(home_file(REPAIR, "20/06/2025,repair,owner,ILS,90,,"))
    [number] = numbers(svc, imp)
    [other] = check(svc, imp).rows[number].alike
    assert (other.where, other.source, other.number) == (Where.SAVED, "added", 1)
    assert conflicts(svc, imp) == ["added_rows_alike"]
    with pytest.raises(ImportError_, match="can't commit yet"):
        svc.commit(imp.id)
    say(svc, imp, number, said)
    assert conflicts(svc, imp) == []
    [out] = build_preview(svc, imp).file_rows
    assert (out.number, out.row.day, out.row.amount) == (number, date(2025, 3, 20), -500)
    assert (out.same_as is not None) is (said is Answer.SAME)
    assert len(out.different) == (said is Answer.DIFFERENT) and out.alike == []
    svc.commit(imp.id)
    assert amounts(session) == [*left, -90]
    before = stored(session)
    rebuilt(session, settings)  # repeats the answer, and asks nothing
    assert stored(session) == before
    assert {i.status for i in (batch, imp)} == {ImportStatus.COMMITTED}


def test_two_equal_repairs_that_are_two(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    """The file lists both, and the batch had one of them."""
    repair_added(svc, flat(svc, session))
    imp = svc.stage(home_file(REPAIR, REPAIR))
    first, second = numbers(svc, imp)
    say(svc, imp, first, Answer.SAME)
    assert numbers(svc, imp) == [second]
    say(svc, imp, second, Answer.SAME)
    assert [w.code for w in svc.preview(imp.id).warnings] == ["added_rows_same_twice"]
    answer(svc, imp, [second], Answer.RESET)
    say(svc, imp, second, Answer.DIFFERENT)
    svc.commit(imp.id)
    assert amounts(session) == [-500, -500]
    before = stored(session)
    rebuilt(session, settings)
    assert stored(session) == before


def test_what_a_file_added_before_isnt_asked_about_again(
    svc: ImportService, session: Session
) -> None:
    """A longer copy of a saved file asks only about what it would add; a row left out before is
    asked about again, as this file is another one."""
    repair_added(svc, flat(svc, session), "500", "70")
    seventy = "11/03/2025,repair,owner,ILS,70,,"
    first = svc.stage(home_file(REPAIR, seventy))
    kept, out = numbers(svc, first)
    say(svc, first, kept, Answer.DIFFERENT)
    say(svc, first, out, Answer.SAME)
    svc.commit(first.id)
    longer = svc.stage(home_file(REPAIR, seventy, "01/09/2025,repair,owner,ILS,8,,"))
    assert numbers(svc, longer) == [out]
    say(svc, longer, out, Answer.SAME)
    svc.commit(longer.id)
    assert amounts(session) == [-500, -500, -70, -8]


def test_a_saved_file_read_differently_keeps_its_answers(
    svc: ImportService, session: Session
) -> None:
    """The same bytes again, after a parser fix: its rows are the ones that were answered."""
    repair_added(svc, flat(svc, session))
    file = home_file(REPAIR, "20/06/2025,repair,owner,ILS,90,,")
    imp = svc.stage(file)
    say(svc, imp, numbers(svc, imp)[0], Answer.SAME)
    svc.commit(imp.id)
    row = session.scalars(select(Transaction).where(Transaction.import_id == imp.id)).one()
    row.raw_description = "as an older parser read it"
    row.commission = D(1)
    session.flush()
    again = svc.stage(file)
    assert conflicts(svc, again) == [] and numbers(svc, again) == []
    svc.commit(again.id)
    assert amounts(session) == [-500, -90]


def test_what_isnt_alike_isnt_asked(svc: ImportService, session: Session) -> None:
    home = flat(svc, session)
    repair_added(svc, home)
    rows = ["20/03/2025,repair,owner,ILS,501,,", "20/08/2025,repair,owner,ILS,500,,",
            "20/03/2025,rent,owner,ILS,500,,"]  # fmt: skip
    imp = svc.stage(home_file(*rows))
    assert numbers(svc, imp) == [] and build_preview(svc, imp).file_rows == []
    # A batch that still waits asks itself, once the file is saved.
    waits = of_home(svc, home, home_row("repair", "501", "2025-03-21", "owner"), source="late")
    assert numbers(svc, imp) == []
    svc.commit(imp.id)
    assert conflicts(svc, waits) == ["added_rows_alike"]


def test_a_batch_saved_while_the_file_waits_is_asked_about(
    svc: ImportService, session: Session
) -> None:
    home = flat(svc, session)
    imp = svc.stage(home_file(REPAIR))
    assert conflicts(svc, imp) == []
    batch = repair_added(svc, home)
    assert conflicts(svc, imp) == ["added_rows_alike"]
    [number] = numbers(svc, imp)
    say(svc, imp, number, Answer.SAME)
    remove(svc, batch, removal(svc, batch).token)
    # What it was left out for is gone: it can't be saved without either.
    assert conflicts(svc, imp) == ["file_rows_same_gone"]
    assert build_preview(svc, imp).file_rows[0].same_gone
    answer(svc, imp, [number], Answer.RESET)
    assert conflicts(svc, imp) == [] and (imp.summary_json or {})[ADDED] == {}
    svc.commit(imp.id)
    assert amounts(session) == [-500]


def test_which_answers_a_file_takes(svc: ImportService, session: Session) -> None:
    repair_added(svc, flat(svc, session))
    imp = svc.stage(home_file(REPAIR))
    [number] = numbers(svc, imp)
    with pytest.raises(ImportError_, match="out of the file"):
        answer(svc, imp, [number], Answer.LEAVE_OUT)
    with pytest.raises(ImportError_, match="no row 99"):
        answer(svc, imp, [99], Answer.RESET)
    with pytest.raises(PreviewChangedError):
        answer(svc, imp, [number], Answer.SAME, "another")


def test_a_correction_beside_an_added_one(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    account = official_otsar(svc)
    buy = one("buy", "", "2025-06-10", security="2222222", name="ETF", quantity="3", price="15")
    del buy["amount"]
    batch = send(svc, account, buy, covers=None)
    for other in check(svc, batch).rows[1].alike if check(svc, batch).rows else ():
        answer(svc, batch, [1], Answer.DIFFERENT, other.key)
    svc.commit(batch.id)
    count = len(amounts(session))
    imp = svc.stage(correction(["11/06/2025,buy,2222222,ETF,3,15,ILS,,,,"]))
    svc.update(imp.id, account_id=account.id)
    [number] = numbers(svc, imp)
    say(svc, imp, number, Answer.SAME)
    svc.commit(imp.id)
    assert len(amounts(session)) == count
    shown = removal(svc, batch)
    assert [(r.import_id, r.number, r.may_add) for r in shown.left_elsewhere] == [
        (imp.id, number, True)
    ]
    remove(svc, batch, shown.token, [(imp.id, number)])
    assert len(amounts(session)) == count
    before = stored(session)
    rebuilt(session, settings)
    assert stored(session) == before


def test_a_conversion_is_left_out_whole(svc: ImportService, session: Session) -> None:
    account = broker(svc, session)
    svc.commit(send(svc, account, one("conversion_out", "370", "2025-03-01"),
                    one("conversion_in", "100", "2025-03-01", currency="USD")).id)  # fmt: skip
    imp = svc.stage(manual(["02/03/2025,conversion_out,,,,,ILS,370,,,",
                            "02/03/2025,conversion_in,,,,,USD,100,,,"],
                           "excellence", covers=Y2025))  # fmt: skip
    svc.update(imp.id, account_id=account.id)
    out, into = numbers(svc, imp)
    say(svc, imp, out, Answer.SAME)
    say(svc, imp, into, Answer.DIFFERENT)
    assert conflicts(svc, imp) == ["file_conversion_unpaired"]
    say_same = check(svc, imp).rows[into].different[0].key
    answer(svc, imp, [into], Answer.SAME, say_same)
    svc.commit(imp.id)
    assert amounts(session) == [-370, 100]


def test_removing_a_batch_offers_the_files_row(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    """The file has two equal rows, one of them saved: the other then takes a place of its own."""
    home = flat(svc, session)
    batch = repair_added(svc, home)
    # Alike in all that a fingerprint looks at: whose hands they went through isn't in it.
    imp = svc.stage(home_file("20/03/2025,repair,manager,ILS,500,,", REPAIR))
    first, second = numbers(svc, imp)
    say(svc, imp, first, Answer.SAME)
    say(svc, imp, second, Answer.DIFFERENT)
    svc.commit(imp.id)
    shown = removal(svc, batch)
    [left] = shown.left_elsewhere
    assert (left.import_id, left.source, left.number, left.action, left.may_add) == (
        imp.id, "home.csv", first, "repair", True)  # fmt: skip
    remove(svc, batch, shown.token, [(imp.id, first)])
    assert amounts(session) == [-500, -500]
    assert (imp.summary_json or {})["rows"] == 2

    def found() -> set[tuple[str, bool]]:
        rows = session.scalars(select(Transaction).where(Transaction.import_id == imp.id))
        return {(t.fingerprint, t.outside_cash) for t in rows}

    prints = {fp for fp, _ in found()}
    rebuilt(session, settings)
    assert {fp for fp, _ in found()} == prints and len(found()) == 2
    assert {outside for _, outside in found()} == {True, False}


def test_a_file_that_a_later_one_replaced_offers_nothing(
    svc: ImportService, session: Session
) -> None:
    batch = repair_added(svc, flat(svc, session))
    first = svc.stage(home_file(REPAIR))
    say(svc, first, numbers(svc, first)[0], Answer.SAME)
    svc.commit(first.id)
    assert len(removal(svc, batch).left_elsewhere) == 1
    elsewhere = svc.stage(home_file("01/02/2026,repair,owner,ILS,3,,",
                                    covers="01/01/2026,31/03/2026"))  # fmt: skip
    svc.commit(elsewhere.id)
    assert len(removal(svc, batch).left_elsewhere) == 1
    second = svc.stage(home_file("20/07/2025,repair,owner,ILS,60,,"))
    svc.commit(second.id)
    assert removal(svc, batch).left_elsewhere == ()


def test_a_history_row_isnt_added_back_inside_a_report(
    svc: ImportService, session: Session
) -> None:
    """A report saved since holds that day: the row would come back as history there."""
    account = broker(svc, session)
    batch = send(svc, account, deposit("2025-03-01"), deposit("2025-01-02", "7"))
    svc.commit(batch.id)
    imp = file_deposits(svc, account, ("02/03/2025", "100"))
    say(svc, imp, numbers(svc, imp)[0], Answer.SAME)
    svc.commit(imp.id)
    assert [r.may_add for r in removal(svc, batch).left_elsewhere] == [True]
    session.add(
        Import(
            portfolio_id=svc.portfolio_id, account_id=account.id, institution=account.institution,
            report_kind=imp.report_kind, file_name="r.xls", file_sha256="0" * 64, raw_path="r",
            imported_at=imp.imported_at, period_from=date(2025, 2, 1),
            period_to=date(2025, 4, 1), parser_version="excellence-1",
            status=ImportStatus.COMMITTED, summary_json={},
        )
    )  # fmt: skip
    session.flush()
    assert [r.may_add for r in removal(svc, batch).left_elsewhere] == [False]


@pytest.mark.parametrize("day", ["30/06/2025", "02/07/2025"])
def test_a_correction_after_the_latest_report_is_added_back(
    day: str, svc: ImportService, session: Session, settings: Settings
) -> None:
    """A corrections file may have such a row, though a batch may not."""
    account = official_otsar(svc)
    batch = send(svc, account, one("fee", "7", "2025-06-30"), covers=None)
    for other in check(svc, batch).rows[1].alike if check(svc, batch).rows else ():
        answer(svc, batch, [1], Answer.DIFFERENT, other.key)
    svc.commit(batch.id)
    before = amounts(session)
    imp = svc.stage(correction([f"{day},fee,,,,,ILS,7,,,"]))
    svc.update(imp.id, account_id=account.id)
    [number] = numbers(svc, imp)
    say(svc, imp, number, Answer.SAME)
    svc.commit(imp.id)
    shown = removal(svc, batch)
    assert [r.may_add for r in shown.left_elsewhere] == [True]
    remove(svc, batch, shown.token, [(imp.id, number)])
    assert amounts(session) == before
    rows = stored(session)
    rebuilt(session, settings)
    assert stored(session) == rows


def test_a_file_whose_row_was_lost_can_be_imported_again(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    batch = repair_added(svc, flat(svc, session))
    file = home_file(REPAIR, "20/06/2025,repair,owner,ILS,90,,")
    imp = svc.stage(file)
    say(svc, imp, numbers(svc, imp)[0], Answer.SAME)
    svc.commit(imp.id)
    with pytest.raises(AlreadyImportedError):
        svc.stage(file)
    remove(svc, batch, removal(svc, batch).token)  # and not added back
    assert amounts(session) == [-90]
    again = svc.stage(file)
    assert conflicts(svc, again) == ["file_rows_same_gone"]
    answer(svc, again, list(check(svc, again).rows), Answer.RESET)
    svc.commit(again.id)
    assert amounts(session) == [-500, -90]
    with pytest.raises(AlreadyImportedError):
        svc.stage(file)
    before = stored(session)
    rebuilt(session, settings)
    assert stored(session) == before


def test_an_answer_in_another_tab_is_seen_before_saving(settings: Settings) -> None:
    with TestClient(create_app()) as client:
        client.post("/api/portfolios", json={"name": "Dana"})
        with database(client).sessions() as s:
            portfolio = s.scalars(select(Portfolio)).one()
            svc = ImportService(s, settings, portfolio.id, today=date(2026, 11, 1))
            repair_added(svc, flat(svc, s))
            imp = svc.stage(home_file(REPAIR))
            imp_id, number = imp.id, numbers(svc, imp)[0]
            key = check(svc, imp).rows[number].alike[0].key
            s.commit()
        url = f"/api/imports/{imp_id}"

        def said(how: str) -> str:
            body = {"answers": [{"rows": [number], "answer": how, "other": key}]}
            token: str = client.patch(f"{url}/added", json=body).json()["preview"]["token"]
            return token

        first, second = said("different"), said("same")
        error(client.post(f"{url}/commit", json={"seen": first}), 409, "preview_changed")
        assert client.post(f"{url}/commit", json={"seen": second}).status_code == 200


def test_through_the_api(settings: Settings) -> None:
    with TestClient(create_app()) as client:
        client.post("/api/portfolios", json={"name": "Dana"})
        with database(client).sessions() as s:
            portfolio = s.scalars(select(Portfolio)).one()
            svc = ImportService(s, settings, portfolio.id, today=date(2026, 11, 1))
            portfolio_id = portfolio.id
            repair_added(svc, flat(svc, s))
            imp_id = svc.stage(home_file(REPAIR)).id
            s.commit()
        url = f"/api/imports/{imp_id}"
        with database(client).sessions() as s:
            svc = ImportService(s, settings, portfolio_id, today=date(2026, 11, 1))
            number = numbers(svc, s.get_one(Import, imp_id))[0]
            key = check(svc, s.get_one(Import, imp_id)).rows[number].alike[0].key
        said = {"rows": [number], "answer": "same", "other": key}
        body = client.patch(f"{url}/added", json={"answers": [said]}).json()
        [row] = body["preview"]["file_rows"]
        assert row["same_as"]["key"] == key and body["preview"]["ready"]
        assert body["preview"]["added"] is None
        leave = {"rows": [number], "answer": "leave_out"}
        response = client.patch(f"{url}/added", json={"answers": [leave]})
        error(response, 422, "import_error")


@pytest.mark.parametrize(
    ("answers", "saved", "left"),
    [(["y", "y"], 1, [-500]), (["n", "y"], 1, [-500, -500]), ([""], 0, [-500]), (None, 0, [-500])],
)
def test_in_the_terminal(
    answers: list[str] | None, saved: int, left: list[int], tmp_path: Path, svc: ImportService,
    session: Session, settings: Settings,
) -> None:  # fmt: skip
    repair_added(svc, flat(svc, session))
    session.commit()
    path = tmp_path / "home.csv"
    path.write_bytes(home_file(REPAIR).data)
    out, write = lines()
    ask: Callable[[str], str] = Script(list(answers or []))
    options = Options("Portfolio", assume_yes=answers is None)
    assert run([path], options, settings, ask, write) == saved
    session.expire_all()
    assert amounts(session) == [D(x) for x in left]
    if not saved:
        assert any(line.startswith("skipped: ") and "already added" in line for line in out)
    if answers:
        assert isinstance(ask, Script) and 'added from "added"' in ask.questions[0]


def test_the_terminal_says_which_units_and_keeps_a_lost_row(
    tmp_path: Path, svc: ImportService, session: Session, settings: Settings
) -> None:
    account = broker(svc, session)
    buy = one("buy", "", "2025-06-10", security="2222222", name="ETF", quantity="3", price="15")
    del buy["amount"]
    batch = send(svc, account, buy)
    svc.commit(batch.id)
    session.commit()
    path = tmp_path / "m.csv"
    path.write_bytes(
        manual(["11/06/2025,buy,3333333,Other,9,5,ILS,,,,"], "excellence", covers=Y2025).data
    )
    out, write = lines()
    ask = Script(["y", "y"])
    options = Options("Portfolio", account_id=account.id)
    assert run([path], options, settings, ask, write) == 1
    assert "Other 9 units -45 ILS" in ask.questions[0]
    assert "ETF 3 units -45 ILS" in ask.questions[0]
    session.expire_all()
    remove(svc, batch, removal(svc, batch).token)
    session.commit()
    assert amounts(session) == []
    assert run([path], options, settings, Script(["y"]), write) == 1
    assert any("now kept" in line for line in out)
    session.expire_all()
    assert amounts(session) == [-45]
