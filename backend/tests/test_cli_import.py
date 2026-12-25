"""`tik import` with scripted answers."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import get_settings
from tik.db.enums import ImportStatus
from tik.db.models import Account, Import, Portfolio, StagedTransaction, Transaction
from tik.db.session import make_engine, open_database
from tik.importers.base import ReportFile
from tik.ingest.cli_import import Options, run
from tik.ingest.staging import ImportError_, ImportService

from .synthetic import make_synthetic as ms


class Script:
    def __init__(self, answers: list[str]) -> None:
        self.answers = list(answers)
        self.questions: list[str] = []

    def __call__(self, question: str) -> str:
        self.questions.append(question)
        if not self.answers:
            raise AssertionError(f"unexpected question: {question}")
        return self.answers.pop(0)


@pytest.fixture
def files(tmp_path: Path) -> Iterator[dict[str, Path]]:
    out = {}
    for name, build in ms.FILES.items():
        path = tmp_path / name
        path.write_bytes(build())
        out[name] = path
    yield out


def lines() -> tuple[list[str], Callable[[str], None]]:
    captured: list[str] = []
    return captured, captured.append


def counts() -> tuple[int, int, int]:
    db = open_database(get_settings())
    with db.sessions() as s:
        result = (
            s.scalar(select(func.count()).select_from(Portfolio)) or 0,
            s.scalar(select(func.count()).select_from(Account)) or 0,
            s.scalar(select(func.count()).select_from(Transaction)) or 0,
        )
    db.close()
    return result


def test_interactive_otsar(files: dict[str, Path]) -> None:
    ask = Script(["y", "y"])  # create portfolio, commit: the account comes from the file's number
    out, write = lines()
    assert (
        run([files["otsar_transactions.xls"]], Options("Portfolio"), get_settings(), ask, write)
        == 1
    )
    assert any(line.startswith("new account: Otsar Ha-Hayal (otsar, bank securities, no. ...")
               for line in out), out  # fmt: skip
    assert any("added 7" in line for line in out)
    assert counts() == (1, 1, 7)
    # The same file again: already imported.
    out2, write2 = lines()
    run([files["otsar_transactions.xls"]], Options("Portfolio"), get_settings(), Script([]), write2)
    assert any("already imported" in line for line in out2)


def test_interactive_spark_with_mapping_and_period(files: dict[str, Path]) -> None:
    ask = Script([
        "y",                       # create portfolio
        "FEE_OTHER",               # the unknown action
        "4",                       # a new Spark account: its kind (brokerage)
        "01/01/2025 30/06/2025",   # edit the suggested period
        "y",                       # commit
    ])  # fmt: skip
    out, write = lines()
    assert (
        run([files["spark_transactions.xlsx"]], Options("Portfolio"), get_settings(), ask, write)
        == 1
    )
    assert any("What kind of Spark account" in q and "IRA" in q for q in ask.questions)
    assert any("period: 02/01/2025 - 01/04/2025 (suggested)" in line for line in out)
    assert any("first transaction to its last; check it against" in line for line in out)
    assert counts() == (1, 1, len(ms.SPARK_TXS))
    db = open_database(get_settings())
    with db.sessions() as session:
        account = session.scalars(select(Account)).one()
        assert (account.display_name, account.account_kind.value) == ("Spark", "brokerage")
        assert account.external_account_no is None
    db.close()


def make_portfolio() -> None:
    run([], Options("Portfolio"), get_settings(), Script(["y"]), lines()[1])


def test_assume_yes_stops_instead_of_guessing(files: dict[str, Path]) -> None:
    make_portfolio()
    out, write = lines()
    paths = [files["spark_transactions.xlsx"], files["spark_holdings.xlsx"],
             files["kraken_ledgers.zip"]]  # fmt: skip
    committed = run(paths, Options("Portfolio", assume_yes=True), get_settings(), Script([]), write)
    text = "\n".join(out)
    assert "skipped: unknown actions need a type" in text
    assert "skipped: a new Spark account needs its kind; run without --yes" in text
    assert committed == 1  # Kraken: one kind of account, nothing to decide
    assert "new account: Kraken (kraken, crypto" in text


def test_assume_yes_with_account_and_dates(files: dict[str, Path]) -> None:
    ask = Script(["y", "1", "y"])  # portfolio, kind (gemel), commit
    run([files["spark_holdings.xlsx"]], Options("Portfolio", as_of=date(2025, 6, 30)),
        get_settings(),
        ask, lines()[1])  # fmt: skip
    out, write = lines()
    committed = run([files["spark_holdings.xlsx"]], Options("Portfolio", assume_yes=True,
                    account_id=1,
                    as_of=date(2025, 6, 30)), get_settings(), Script([]), write)  # fmt: skip
    assert committed == 0  # identical bytes: already imported
    assert any("already imported" in line for line in out)


def test_declines(files: dict[str, Path]) -> None:
    make_portfolio()
    with pytest.raises(SystemExit, match="no portfolio"):
        run([files["otsar_transactions.xls"]], Options("Nobody"), get_settings(), Script(["n"]),
            lines()[1])  # fmt: skip
    out, write = lines()
    run(
        [files["otsar_transactions.xls"]],
        Options("Portfolio"),
        get_settings(),
        Script(["n"]),
        write,
    )
    assert any("skipped: not approved" in line for line in out)
    assert counts()[2] == 0
    out, write = lines()
    run([files["spark_holdings.xlsx"]], Options("Portfolio"), get_settings(), Script(["9"]), write)
    assert any("no account kind chosen" in line for line in out), out
    out, write = lines()
    run(
        [files["spark_transactions.xlsx"]],
        Options("Portfolio"),
        get_settings(),
        Script([""]),
        write,
    )
    assert any("an action was left unmapped" in line for line in out)
    out, write = lines()
    run(
        [files["spark_transactions.xlsx"]],
        Options("Portfolio"),
        get_settings(),
        Script(["NOPE"]),
        write,
    )
    assert any("unknown type 'NOPE'" in line for line in out)


def test_cli_entry_point(files: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("builtins.input", Script(["y", "y"]))
    assert main(["import", str(files["otsar_transactions.xls"]), "--portfolio", "Portfolio"]) == 0
    make_portfolio()
    assert main(["import", str(files["excellence_holdings.xlsx"]), "--portfolio", "Portfolio",
                 "--yes",
                 "--period", "01/01/2025", "30/06/2025", "--as-of", "30/06/2025"]) == 0  # fmt: skip


def test_existing_account_confident_match_and_dates(files: dict[str, Path]) -> None:
    settings = get_settings()
    # First import creates the Spark account; the period suggestion is accepted with Enter.
    run([files["spark_transactions.xlsx"]], Options("Portfolio"), settings,
        Script(["y", "FEE_OTHER", "3", "", "y"]), lines()[1])  # fmt: skip
    # Holdings of the same fund: the confident match is used without asking; type a date.
    out, write = lines()
    ask = Script(["30/06/2025", "y"])
    run([files["spark_holdings.xlsx"]], Options("Portfolio"), settings, ask, write)
    assert any(line.startswith("account: Spark Hishtalmut (spark, hishtalmut, transactions ")
               for line in out), out  # fmt: skip
    assert any("holdings at 2025-06-30" in line for line in out), out
    # The default holdings date is the file's own: the workbook's creation time.
    assert ask.questions[0] == "Holdings date [01/07/2025], Enter to accept: "
    copy = files["spark_holdings.xlsx"].with_name("copy.xlsx")
    copy.write_bytes(ms.spark_holdings_xlsx(share=ms.D(80)))
    out, write = lines()
    run([copy], Options("Portfolio"), settings, Script(["31/02/2025"]), write)
    assert any("skipped: invalid date '31/02/2025'" in line for line in out), out
    out, write = lines()
    run([copy], Options("Portfolio"), settings, Script(["", "y"]), write)
    assert any("holdings date: 01/07/2025" in line for line in out), out


def test_a_file_that_could_be_several_accounts(files: dict[str, Path]) -> None:
    """Two Spark accounts hold the same fund: the holdings file can't tell them apart."""
    settings = get_settings()
    run([files["spark_transactions.xlsx"]], Options("Portfolio"), settings,
        Script(["y", "FEE_OTHER", "3", "", "y"]), lines()[1])  # fmt: skip
    other = files["spark_transactions.xlsx"].with_name("other.xlsx")
    a_year_earlier = [dataclasses.replace(t, day=t.day.replace(year=2024)) for t in ms.SPARK_TXS]
    other.write_bytes(ms.spark_transactions_xlsx(a_year_earlier))
    # No overlap with the first account: asked, with the accounts listed; a new one, a gemel.
    ask = Script(["n", "1", "", "y"])  # (the action mapped on the first import is remembered)
    run([other], Options("Portfolio"), settings, ask, lines()[1])
    assert "Its number in the list above, or 'n' for a new account: " in ask.questions
    db = open_database(settings)
    with db.sessions() as s:
        assert [a.display_name for a in s.scalars(select(Account).order_by(Account.id))] == [
            "Spark Hishtalmut",
            "Spark Gemel",
        ]
    db.close()
    for i, (answer, chosen) in enumerate((("?", None), ("2", "Spark Gemel"), ("777", None))):
        holdings = files["spark_holdings.xlsx"].with_name(f"h{i}.xlsx")
        holdings.write_bytes(ms.spark_holdings_xlsx(share=ms.D(70 + i)))
        out, write = lines()
        ask = Script([answer, "30/06/2025", "y"])
        run([holdings], Options("Portfolio"), settings, ask, write)
        assert "Which spark account is this file from?" in out, out
        listed = [line for line in out if line.startswith("  [")]
        assert listed[0].startswith("  [1] Spark Hishtalmut (spark, hishtalmut, transactions ")
        if chosen is None:
            assert any("skipped: no account chosen" in line for line in out), out
        else:
            assert any("holdings at 2025-06-30" in line for line in out), out
    out, write = lines()
    run([files["spark_holdings.xlsx"]], Options("Portfolio", assume_yes=True,
        as_of=date(2025, 6, 30)), settings, Script([]), write)  # fmt: skip
    assert any("skipped: no confident account match; pass --account" in line for line in out), out


def test_explicit_period_and_bad_period_answer(files: dict[str, Path]) -> None:
    settings = get_settings()
    out, write = lines()
    year = (date(2025, 1, 1), date(2025, 12, 31))
    run([files["spark_transactions.xlsx"]], Options("Portfolio", period=year), settings,
        Script(["y", "FEE_OTHER", "1", "y"]), write)  # fmt: skip
    assert any("committed" in line for line in out)
    out, write = lines()
    run([files["kraken_ledgers.zip"]], Options("Portfolio"), settings, Script(["n"]), write)
    assert any("skipped: not approved" in line for line in out)


def test_read_only_data_dir(files: dict[str, Path]) -> None:
    from tik.db import lock

    settings = get_settings()
    run([files["otsar_transactions.xls"]], Options("Portfolio"), settings, Script(["y", "n"]),
        lines()[1])  # fmt: skip
    lock.acquire(settings.lock_path, lock.LockInfo("another-machine", 1))
    with pytest.raises(SystemExit, match="in use on another-machine"):
        run(
            [files["otsar_transactions.xls"]],
            Options("Portfolio"),
            settings,
            Script([]),
            lines()[1],
        )


def test_assume_yes_never_creates_portfolios_or_passes_the_warning(files: dict[str, Path]) -> None:
    with pytest.raises(SystemExit, match="run without --yes"):
        run([files["otsar_transactions.xls"]], Options("Typo", assume_yes=True), get_settings(),
            Script([]), lines()[1])  # fmt: skip
    run([files["otsar_transactions.xls"]], Options("Portfolio"), get_settings(),
        Script(["y", "y"]), lines()[1])  # fmt: skip
    partial = files["otsar_transactions.xls"].with_name("partial.xls")
    partial.write_bytes(ms.otsar_transactions_xls(ms.OTSAR_TXS[:2]))
    out, write = lines()
    run([partial], Options("Portfolio", assume_yes=True), get_settings(), Script([]), write)
    assert any("too many existing rows would be removed" in line for line in out), out
    assert counts()[2] == len(ms.OTSAR_TXS)


def test_bad_dates_and_empty_file(
    files: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["import", "x.xls", "--portfolio", "O", "--period", "soon", "later"]) == 2
    assert main(["import", "x.xls", "--portfolio", "O", "--as-of", "31/02/2025"]) == 2
    assert "bad date" in capsys.readouterr().out
    empty = files["kraken_ledgers.zip"].with_name("empty.zip")
    empty.write_bytes(ms.kraken_zip([], member="ledgers.csv"))
    out, write = lines()
    run([empty], Options("Portfolio"), get_settings(), Script(["y"]), write)
    assert any("no rows and no period" in line for line in out), out


def test_failed_commit_is_discarded(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_backup(self: ImportService) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ImportService, "backup", broken_backup)
    out, write = lines()
    paths = [files["otsar_transactions.xls"], files["excellence_holdings.xlsx"]]
    answers = Script(["y", "y", "y"])
    run(paths, Options("Portfolio"), get_settings(), answers, write)
    # The failure is reported and the run carries on with the next file.
    assert sum("skipped: unexpected OSError: disk full" in line for line in out) == 2, out
    db = open_database(get_settings())
    with db.sessions() as s:
        statuses = list(s.scalars(select(Import.status)))
        assert statuses == [ImportStatus.DISCARDED, ImportStatus.DISCARDED]
        assert s.scalar(select(func.count()).select_from(Transaction)) == 0
    db.close()


def test_same_securities_alone_is_only_a_suggestion(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another Spark account holding the same index fund in other quantities: asked, never
    attached silently."""
    settings = get_settings()
    run([files["spark_transactions.xlsx"]], Options("Portfolio"), settings,
        Script(["y", "FEE_OTHER", "3", "", "y"]), lines()[1])  # fmt: skip
    monkeypatch.setattr(
        ms, "SPARK_HOLDING", (ms.SPARK_HOLDING[0], ms.D(210), *ms.SPARK_HOLDING[2:])
    )
    other = files["spark_holdings.xlsx"].with_name("other_holdings.xlsx")
    other.write_bytes(ms.spark_holdings_xlsx())
    out, write = lines()
    run([other], Options("Portfolio", assume_yes=True, as_of=date(2025, 6, 30)), settings,
        Script([]), write)  # fmt: skip
    assert any("only looks like an existing account; pass --account" in line for line in out)
    ask = Script(["n", "n", "1", "30/06/2025", "y"])  # not that one; a new gemel account
    out, write = lines()
    run([other], Options("Portfolio"), settings, ask, write)
    assert ask.questions[0].startswith("Is this file from Spark Hishtalmut (spark, hishtalmut")
    assert any(line.startswith("new account: Spark Gemel") for line in out), out
    assert counts()[1] == 2


def test_a_numbered_file_with_a_new_number_gets_its_own_account(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    run([files["excellence_holdings.xlsx"]], Options("Portfolio"), settings, Script(["y", "y"]),
        lines()[1])  # fmt: skip
    monkeypatch.setattr(ms, "EXC_ACCOUNT", "999-111111")  # a second account, same securities
    second = files["excellence_holdings.xlsx"].with_name("second.xlsx")
    second.write_bytes(ms.excellence_holdings_xlsx())
    out, write = lines()
    run([second], Options("Portfolio"), settings, Script(["y"]), write)
    assert any(line.startswith("new account: Excellence (excellence, brokerage, no. ...1111")
               for line in out), out  # fmt: skip
    assert counts()[1] == 2


def test_a_numbered_file_asks_beside_an_account_with_no_number(files: dict[str, Path]) -> None:
    """One added by hand may be the file's: `--yes` stops, a typed file with the number the
    account had is still let in, and declining the file takes its number back."""
    typed = files["otsar_transactions.xls"].with_name("m.csv")
    typed.write_text(f"tik manual history,1\ninstitution,otsar\naccount number,{ms.OTSAR_ACCOUNT}\n"
                     "covers,01/12/2024,31/12/2024\n\n"
                     "date,action,security,name,quantity,price,currency,amount,fee,tax,note\n"
                     "10/12/2024,buy,2222222,ETF,1,15,ILS,,,,\n", encoding="utf-8")  # fmt: skip
    settings, report = get_settings(), files["otsar_transactions.xls"]

    def number() -> str | None:
        db = open_database(settings)
        with db.sessions() as s:
            found = s.scalars(select(Account)).one().external_account_no
        db.close()
        return found

    run([typed], Options("Portfolio"), settings, Script(["y", "y"]), lines()[1])
    assert number() == ms.OTSAR_ACCOUNT
    out, write = lines()
    run([report], Options("Portfolio", assume_yes=True), settings, Script([]), write)
    assert any("or run without --yes for a new account" in line for line in out), out
    run([report], Options("Portfolio"), settings, Script(["1", "n"]), lines()[1])
    assert number() == ms.OTSAR_ACCOUNT
    run([report], Options("Portfolio"), settings, Script(["1", "y"]), lines()[1])
    full = f"{ms.OTSAR_BRANCH}-{ms.OTSAR_ACCOUNT}"
    assert number() == full and counts()[1] == 1
    another = "11/12/2024,buy,2222222,ETF,1,15,ILS,,,,\n"
    typed.write_text(typed.read_text(encoding="utf-8") + another, encoding="utf-8")
    out, write = lines()
    run([typed], Options("Portfolio"), settings, Script(["1", "y"]), write)
    assert number() == full and counts()[1] == 1
    assert not any("not this account's" in line for line in out), out


def test_a_declined_file_leaves_no_account(files: dict[str, Path]) -> None:
    out, write = lines()
    run(
        [files["kraken_ledgers.zip"]],
        Options("Portfolio"),
        get_settings(),
        Script(["y", "n"]),
        write,
    )
    assert any("skipped: not approved" in line for line in out)
    assert counts()[:2] == (1, 0)
    out, write = lines()
    run([files["kraken_ledgers.zip"]], Options("Portfolio", assume_yes=True), get_settings(),
        Script([]), write)  # fmt: skip
    assert any(line == "committed" for line in out), out


def _in_the_app(action: Callable[[ImportService], object]) -> None:
    """What another session does in the same portfolio while the CLI runs."""
    engine = make_engine(get_settings().db_url)
    with Session(engine) as s:
        portfolio_id = s.scalars(select(Portfolio.id)).one()
        action(ImportService(s, get_settings(), portfolio_id, admin=True))
        s.commit()
    engine.dispose()


def _stage_with_new_account(service: ImportService, path: Path) -> None:
    imp = service.stage(ReportFile.from_path(path))
    service.create_account(imp.id, "From the app")


def _accounts_and_their_imports() -> list[tuple[str, list[ImportStatus]]]:
    engine = make_engine(get_settings().db_url)
    with Session(engine) as s:
        found = [
            (
                a.display_name,
                list(s.scalars(select(Import.status).where(Import.account_id == a.id))),
            )
            for a in s.scalars(select(Account).order_by(Account.id))
        ]
    engine.dispose()
    return found


def test_a_declined_file_keeps_an_account_the_app_created_meanwhile(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    make_portfolio()
    stage = ImportService.stage

    def stage_after_the_app(self: ImportService, *args: Any) -> Import:
        monkeypatch.setattr(ImportService, "stage", stage)
        # Before the CLI's first write: SQLite lets no one else write after it.
        _in_the_app(lambda app: _stage_with_new_account(app, files["otsar_transactions.xls"]))
        return stage(self, *args)

    monkeypatch.setattr(ImportService, "stage", stage_after_the_app)
    out, write = lines()
    run([files["kraken_ledgers.zip"]], Options("Portfolio"), get_settings(), Script(["n"]), write)
    assert any(line.startswith("new account: Kraken") for line in out), out
    assert any("skipped: not approved" in line for line in out), out
    assert _accounts_and_their_imports() == [("From the app", [ImportStatus.STAGED])]


@pytest.mark.parametrize("shared", [False, True])
def test_a_refused_commit_removes_only_the_account_it_created(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """The app creates an account of its own meanwhile, or puts a file in the CLI's new one."""
    make_portfolio()

    def use_the_new_account(app: ImportService) -> None:
        account = app.session.scalars(select(Account)).one()
        imp = app.stage(ReportFile.from_path(files["excellence_transactions.xlsx"]))
        app.update(imp.id, account_id=account.id)

    def refused(self: ImportService, imp_id: int) -> None:
        _in_the_app(
            use_the_new_account
            if shared
            else lambda app: _stage_with_new_account(app, files["otsar_transactions.xls"])
        )
        raise ImportError_("refused")

    monkeypatch.setattr(ImportService, "commit", refused)
    out, write = lines()
    run([files["excellence_holdings.xlsx"]], Options("Portfolio"), get_settings(), Script(["y"]),
        write)  # fmt: skip
    assert any("skipped: refused" in line for line in out), out
    found = _accounts_and_their_imports()
    if shared:
        assert len(found) == 1
        assert sorted(found[0][1]) == [ImportStatus.DISCARDED, ImportStatus.STAGED]
    else:
        assert found == [("From the app", [ImportStatus.STAGED])]


def test_an_account_other_rows_still_refer_to_is_kept(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another session links a row to the new account that the checks before the delete don't
    look at (as one added just after them would be): the database refuses the delete."""
    make_portfolio()

    def link_a_staged_row(app: ImportService) -> None:
        account_id = app.session.scalars(select(Account.id)).one()
        imp = app.stage(ReportFile.from_path(files["otsar_transactions.xls"]))
        assert imp.account_id is None  # only its rows refer to the account
        app.session.execute(
            update(StagedTransaction)
            .where(StagedTransaction.import_id == imp.id)
            .values(account_id=account_id)
        )

    def refused(self: ImportService, imp_id: int) -> None:
        _in_the_app(link_a_staged_row)
        raise ImportError_("refused")

    monkeypatch.setattr(ImportService, "commit", refused)
    out, write = lines()
    run([files["excellence_holdings.xlsx"]], Options("Portfolio"), get_settings(), Script(["y"]),
        write)  # fmt: skip
    assert any("skipped: refused" in line for line in out), out
    # Kept, and still the discarded import's: the whole removal is undone, not only the delete.
    assert _accounts_and_their_imports() == [("Excellence", [ImportStatus.DISCARDED])]


def test_assume_yes_refuses_a_future_file_date(files: dict[str, Path]) -> None:
    import io
    import os
    import time
    import zipfile

    stripped = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(ms.spark_holdings_xlsx())) as src,
        zipfile.ZipFile(stripped, "w") as dst,
    ):
        for item in src.infolist():
            if item.filename != "docProps/core.xml":
                dst.writestr(item, src.read(item.filename))
    future = files["spark_holdings.xlsx"].with_name("future.xlsx")
    future.write_bytes(stripped.getvalue())
    later = time.time() + 10 * 86400
    os.utime(future, (later, later))
    run([files["spark_transactions.xlsx"]], Options("Portfolio"), get_settings(),
        Script(["y", "FEE_OTHER", "3", "", "y"]), lines()[1])  # fmt: skip
    out, write = lines()
    run([future], Options("Portfolio", assume_yes=True), get_settings(), Script([]), write)
    assert any("own date is in the future; pass --as-of" in line for line in out), out


def test_a_typed_account_number_never_creates_an_account_silently(files: dict[str, Path]) -> None:
    """A manual file's number is typed by hand: with an Otsar account already there, a number
    that matches nothing is asked about, not taken as a new account."""
    run([files["otsar_transactions.xls"]], Options("Portfolio"), get_settings(), Script(["y", "y"]),
        lines()[1])  # fmt: skip
    typo = files["otsar_transactions.xls"].with_name("m.csv")
    typo.write_text("tik manual history,1\ninstitution,otsar\naccount number,999-1\n"
                    "covers,01/12/2024,31/12/2024\n\n"
                    "date,action,security,name,quantity,price,currency,amount,fee,tax,note\n"
                    "10/12/2024,buy,2222222,ETF,1,15,ILS,,,,\n", encoding="utf-8")  # fmt: skip
    out, write = lines()
    run([typo], Options("Portfolio", assume_yes=True), get_settings(), Script([]), write)
    assert any("no confident account match; pass --account" in line for line in out), out
    assert counts()[1] == 1
