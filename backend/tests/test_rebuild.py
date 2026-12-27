"""`tik rebuild`: the result equals the original database, the user's answers included. Built on
the synthetic fixtures (invented values)."""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik import proposals
from tik.cli import main
from tik.config import Settings, get_settings
from tik.db.enums import (
    AccountKind,
    CurrencySource,
    ImportStatus,
    JobKind,
    JobStatus,
    KindSource,
    PortfolioGroup,
    PriceSource,
    PriceUnit,
    ProposalStatus,
    SecurityKind,
    TransactionType,
    TransferOutcome,
)
from tik.db.migrate import migrate
from tik.db.models import (
    Account,
    Base,
    Import,
    Job,
    Portfolio,
    PortfolioTag,
    Price,
    PriceFile,
    Proposal,
    Security,
    SecurityTag,
    StatementChange,
    Transaction,
)
from tik.db.session import open_database, sqlite_path
from tik.importers.base import ParseResult, ReportFile
from tik.importers.detect import parse_file as real_parse_file
from tik.ingest.raw_store import LocalRawStore, sha256_hex
from tik.ingest.rebuild import (
    RebuildFailed,
    RebuildRefused,
    RebuildResult,
    _replay_all,
    preflight,
    rebuild,
)
from tik.ingest.staging import COMMITTED_SEQ, ImportError_, ImportService
from tik.marketdata import maya, tase_history
from tik.marketdata.edit import set_manual_price
from tik.marketdata.price_files import PriceFileError
from tik.reconcile.quiet import confirm_quiet, suggest_quiet
from tik.reconcile.transfers import (
    DERIVED_ARRIVAL,
    confirm_arrival,
    confirm_pair,
    set_outcome,
    suggest_arrivals,
    suggest_cash_pairs,
    suggest_pairs,
    undo,
)
from tik.waiting import TransferOut

from .synthetic import make_synthetic as ms
from .test_followups import load, two_accounts

KRAKEN = "kraken-spot-ledgers-2025-01-01-2025-06-30.csv"
MAYA_PREVIEWED = {day: D("10050.00") + i for i, day in enumerate([date(2024, 3, 15)])}
HEAD = ["tik manual history,1", "institution,excellence", "account number,"]
COLS = "date,action,security,name,quantity,price,currency,amount,fee,tax,note"
MANUAL_A = [
    "01/01/2024,deposit,,,,,ILS,5000,,,",
    "10/01/2024,buy,7654321,Maya fund,10,100,ILS,,,,",
    "15/01/2024,transfer_out,ZZZ,Zed token,5,,ILS,,,,",
    "20/01/2024,withdrawal,,,,,ILS,100,,,",
    "25/01/2024,withdrawal,,,,,ILS,300,,,",
    "28/01/2024,transfer_out,YYY,Why token,2,,ILS,,,,",
]
MANUAL_B = [
    "01/01/2024,deposit,,,,,ILS,1000,,,",
    "16/01/2024,transfer_in,ZZZ,Zed token,5,,ILS,,,,",
    "21/01/2024,deposit,,,,,ILS,100,,,",
]


def manual(name: str, rows: list[str]) -> ReportFile:
    lines = [*HEAD, "covers,01/01/2024,31/12/2024", "", COLS, *rows]
    return ReportFile(name, ("\n".join(lines) + "\n").encode("utf-8-sig"))


_NOW = datetime(2026, 11, 20, tzinfo=UTC)


@pytest.fixture
def settings() -> Settings:
    s = get_settings()
    migrate(s)
    return s


_TEMPLATE: list[Path] = []


def build(settings: Settings) -> None:
    """Everything the equality test needs, committed to the scratch database. The scenario is
    built once per process in its own data directory (database, raw store, price files) and
    each test gets a copy in its own, so no test shares state with another. On Postgres there is
    no file to copy: the scenario is built in the test's own database."""
    if sqlite_path(settings.db_url) is None:
        migrate(settings)
        _build(settings)
        return
    if not _TEMPLATE:
        root = Path(tempfile.mkdtemp(prefix="tik-rebuild-template-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        saved = {k: os.environ.get(k) for k in ("TIK_DATA_DIR", "TIK_DB_URL", "TIK_RAW_STORE")}
        os.environ["TIK_DATA_DIR"] = str(root)
        os.environ.pop("TIK_DB_URL", None)
        os.environ.pop("TIK_RAW_STORE", None)
        try:
            template = get_settings()
            migrate(template)
            _build(template)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        _TEMPLATE.append(root)
    shutil.copytree(
        _TEMPLATE[0], settings.data_dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".lock")
    )


def _build(settings: Settings) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        portfolio = Portfolio(name="Portfolio")
        s.add(portfolio)
        s.flush()
        pid = portfolio.id
        svc = ImportService(s, settings, pid, today=date(2026, 11, 1))
        otsar, exc = two_accounts(svc, eod_as_of="10/07/2025")
        for q in suggest_quiet(s, settings, pid):
            confirm_quiet(s, settings, pid, q.account_id, q.start, q.end)
        # A re-import: a newer export of the same period without the last row.
        load(svc, "o2.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS[:-1]), account=otsar)
        # Kraken, and the same bytes again with a later period (checked through a later day).
        kraken = load(svc, KRAKEN, ms.kraken_csv().encode())
        later = svc.stage(ReportFile(KRAKEN.replace("06-30", "07-15"), ms.kraken_csv().encode()))
        svc.update(later.id, account_id=kraken.id)
        svc.commit(later.id)
        # A pension report whose transfer the user dated.
        phx = svc.stage(ReportFile("yearly.pdf", ms.phoenix_yearly_pdf()))
        svc.create_account(phx.id, "Phoenix")
        (estimated,) = svc.preview(phx.id).estimated
        svc.update(phx.id, row_dates={estimated.file_row_index: date(2024, 5, 1)})
        svc.commit(phx.id)
        # Manual history: a dated row each, a pair of securities, a pair of cash, and answers.
        for name, rows in (("a.csv", MANUAL_A), ("b.csv", MANUAL_B)):
            imp = svc.stage(manual(name, rows))
            svc.create_account(imp.id, f"Manual {name[0].upper()}")
            svc.commit(imp.id)
        # Answers about closing accounts (old#416): the columns live on the account, which a rebuild
        # keeps, so they must come back as they were.
        otsar.closed_through = date(2025, 6, 30)
        exc.kept_open_through = date(2025, 7, 10)
        # A file held for an answer (it never gets one).
        held = svc.stage(ReportFile("held.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS[:3])))
        assert held.status is ImportStatus.STAGED
        # The user's answers.
        (arrival,) = suggest_arrivals(s, pid)
        confirm_arrival(s, pid, arrival.out_id, exc.id)
        (pair,) = suggest_pairs(s, pid)
        confirm_pair(s, pid, pair.out_id, pair.in_id)
        (cash,) = suggest_cash_pairs(s, pid)
        confirm_pair(s, pid, cash.out_id, cash.in_id)
        rows = {
            (t.type, t.raw_action): t
            for t in s.scalars(select(Transaction).where(Transaction.transfer_ref.is_(None)))
            if t.type in (TransactionType.CASH_WITHDRAWAL, TransactionType.SECURITY_TRANSFER_OUT)
        }
        cash_out = next(
            t
            for k, t in rows.items()
            if k[0] is TransactionType.CASH_WITHDRAWAL and t.amount_ccy == -300
        )
        deposit = s.scalars(
            select(Transaction).where(
                Transaction.type == TransactionType.CASH_DEPOSIT,
                Transaction.account_id != cash_out.account_id,
            )
        ).first()
        assert deposit is not None
        # "No" for that deposit only: the rebuild keeps it with the deposit's key.
        set_outcome(
            s, pid, cash_out.id, TransferOutcome.NOT_A_TRANSFER,
            in_key=f"{deposit.account_id}:{deposit.fingerprint}",
        )  # fmt: skip
        assert cash_out.transfer_outcome_in_key == f"{deposit.account_id}:{deposit.fingerprint}"
        why = s.scalars(
            select(Transaction).where(
                Transaction.type == TransactionType.SECURITY_TRANSFER_OUT,
                Transaction.transfer_ref.is_(None),
                Transaction.quantity == D(-2),
            )
        ).one()
        set_outcome(s, pid, why.id, TransferOutcome.GIVEN)
        # Maya: one committed file, one previewed only; and a manual price.
        maya.commit(s, settings, ms.maya_prices_csv(), pid)
        previewed = ms.maya_prices_csv(prices=MAYA_PREVIEWED)
        maya.preview(s, previewed, pid)
        LocalRawStore(settings.raw_store).put(previewed, ".csv")
        stock = s.scalars(select(Security).where(Security.tase_number == ms.EXC_STOCK[0])).one()
        set_manual_price(s, stock, date(2025, 6, 20), D("160"))
        # A currency the user picked for a symbol-only security (the file's rows say ILS).
        why_token = s.scalars(select(Security).where(Security.symbol == "YYY")).one()
        why_token.currency, why_token.currency_source = "USD", CurrencySource.MANUAL  # picked
        # The user's tags (two tags overlapping on one security).
        keep = PortfolioTag(portfolio_id=pid, name="Keep", name_key="keep", created_at=_NOW)
        other = PortfolioTag(portfolio_id=pid, name="Other", name_key="other", created_at=_NOW)
        s.add_all([keep, other])
        s.flush()
        s.add_all(
            [SecurityTag(portfolio_tag_id=keep.id, security_id=stock.id),
             SecurityTag(portfolio_tag_id=other.id, security_id=stock.id)]
        )  # fmt: skip
        # An answer about a change between two old statements.
        s.add(StatementChange(account_id=s.scalars(select(Account.id)).first() or 0,
                              security_id=stock.id, start=date(2020, 1, 31),
                              end=date(2020, 2, 29), split=True, answered_at=_NOW))  # fmt: skip
        s.commit()
    db.close()


def canonical(session: Session) -> dict[str, list[str]]:
    """Every table without surrogate ids: rows are named by (account, fingerprint), pairs by
    their two sides, and derived arrivals by their sender."""
    txs = {t.id: t for t in session.scalars(select(Transaction))}

    def key(t: Transaction) -> Any:
        if t.raw_action == DERIVED_ARRIVAL:
            return ["arrival", key(txs[t.raw_json["derived_from_transaction"]])]
        return [t.account_id, t.fingerprint]

    keys = {i: json.dumps(key(t)) for i, t in txs.items()}
    imports = {i.id: i for i in session.scalars(select(Import))}
    names: dict[int, str] = {}
    for i in imports.values():
        derived = (i.summary_json or {}).get("derived_from_transaction")
        names[i.id] = f"derived {keys[derived]}" if derived is not None else f"import {i.id}"

    def norm(value: Any) -> Any:
        return value if isinstance(value, int | str | bool | type(None)) else str(value)

    def ref(text: str | None) -> str | None:
        if text is None:
            return None
        m = re.fullmatch(r"(transfer|cash)-(\d+)-(\d+)", text)
        assert m, text
        return f"{m[1]}: {keys[int(m[2])]} > {keys[int(m[3])]}"

    def raw(value: dict[str, Any]) -> dict[str, Any]:
        out = dict(value)
        if "derived_from_transaction" in out:
            out["derived_from_transaction"] = keys[out["derived_from_transaction"]]
        if "date_matched_row" in out:
            out["date_matched_row"] = keys[int(out["date_matched_row"])]
        return out

    dump: dict[str, list[str]] = {}
    for table in Base.metadata.sorted_tables:
        rows = []
        if table.name in {"data_version", "analytics_cache"}:
            continue  # a counter and stored figures, not data: they move with every write
        for row in session.execute(select(table)).mappings():
            r = {k: norm(v) if not isinstance(v, dict) else v for k, v in row.items()}
            if table.name == "jobs" and r["kind"] == "import_queue":
                continue  # the queue's worker runs whenever files are uploaded: not data
            if table.name == "transactions":
                r.pop("id")
                tx = txs[row["id"]]
                r["fingerprint"] = keys[row["id"]]
                r["external_id"] = tx.external_id
                r["transfer_ref"] = ref(tx.transfer_ref)
                r["raw_json"] = raw(tx.raw_json)
                r["import_id"] = names[tx.import_id]
            elif table.name == "imports":
                r.pop("id")
                r.pop("preview_due"), r.pop("preview_json")  # a rebuild marks previews due
                i = imports[row["id"]]
                derived = i.raw_path == ""
                r["name"] = names[i.id]
                if derived:
                    r["file_name"] = r["file_sha256"] = "derived"
                    r["summary_json"] = raw(i.summary_json or {})
            elif "import_id" in r and r["import_id"] is not None:
                r["import_id"] = names[row["import_id"]]
                if "id" in r:
                    r.pop("id")
            rows.append(json.dumps(r, sort_keys=True, default=str))
        dump[table.name] = sorted(rows)
    return dump


def reports(capsys: pytest.CaptureFixture[str]) -> str:
    """The output of `tik report` for every scope and section (a fixed end date)."""
    out = []
    capsys.readouterr()
    for group in [None, *(g.value for g in PortfolioGroup)]:
        for extra in (["--by", "year"], ["--by", "security"], ["--costs", "--allocation"]):
            argv = ["report", "--portfolio", "Portfolio", "--end", "31/12/2025", *extra]
            if group:
                argv += ["--group", group]
            code = main(argv)
            out.append(f"{argv} -> {code}\n{capsys.readouterr().out}")
    return "\n".join(out)


def run(settings: Settings, **kw: Any) -> RebuildResult:
    db = open_database(settings)
    try:
        with db.sessions() as s:
            return rebuild(s, settings, **kw)
    finally:
        db.close()


def dump(settings: Settings) -> dict[str, list[str]]:
    db = open_database(settings)
    try:
        with db.sessions() as s:
            return canonical(s)
    finally:
        db.close()


@pytest.fixture
def built(settings: Settings) -> Settings:
    build(settings)
    return settings


@pytest.mark.postgres
def test_rebuild_equals_the_original(built: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    before, text = dump(built), reports(capsys)
    assert "derived" in " ".join(before["imports"]) and before["price_files"]
    assert len(before["portfolio_tags"]) == 2 and len(before["security_tags"]) == 2
    assert len(before["quiet_periods"]) == 1 and before["staged_transactions"]
    assert any("not_a_transfer" in r for r in before["transactions"])
    assert any('"outcome' in r or "given" in r for r in before["transactions"])
    assert any("cash: " in r for r in before["transactions"])
    assert any('"owner"' in r for r in before["transactions"])  # the row date the user gave
    assert text.count("-> 0") >= 3
    result = run(built)
    assert result.imports_replayed == 9 and result.held_restaged == 1
    assert (result.answers_reapplied, result.answers_dropped) == (5, 0)
    assert result.maya_files == 1
    if sqlite_path(built.db_url) is not None:  # only a SQLite file is backed up
        assert result.backup is not None
        assert result.backup.name.startswith("tik-rebuild-")
    after = dump(built)
    assert after.keys() == before.keys()
    assert before["fund_fees"]  # the Maya file's fees are rebuilt too
    for table in before:
        assert after[table] == before[table], table
    assert reports(capsys) == text
    # The previewed-only file's days were never stored, before or after.
    db = open_database(built)
    with db.sessions() as s:
        days = {p.date for p in s.scalars(select(Price).where(Price.source == "maya_file"))}
        assert days == set(ms.MAYA_DAYS)
        assert not days & set(MAYA_PREVIEWED)
    db.close()


def test_a_second_rebuild_changes_nothing(built: Settings) -> None:
    run(built)
    first = dump(built)
    result = run(built)
    assert result.answers_dropped == 0
    assert dump(built) == first


@pytest.mark.postgres
def test_two_portfolios_with_the_same_transaction_ids(settings: Settings) -> None:
    """The same Kraken ledger in two portfolios replays into each one's own account (old#339)."""

    def rows(s: Session) -> list[tuple[int, str | None, D]]:
        found = s.scalars(select(Transaction).order_by(Transaction.account_id, Transaction.id))
        return [(t.account_id, t.external_id, t.amount_ccy) for t in found]

    db = open_database(settings)
    with db.sessions() as s:
        for name in ("A", "B"):
            portfolio = Portfolio(name=name)
            s.add(portfolio)
            s.flush()
            svc = ImportService(s, settings, portfolio.id)
            imp = svc.stage(ReportFile("k.zip", ms.kraken_zip()))
            svc.create_account(imp.id, "Kraken")
            svc.commit(imp.id)
        s.commit()
        before = rows(s)
    assert len({a for a, _, _ in before}) == 2
    assert run(settings).imports_replayed == 2
    with db.sessions() as s:
        assert rows(s) == before
    db.close()


def test_a_missing_raw_file_refuses_and_changes_nothing(built: Settings) -> None:
    before = dump(built)
    db = open_database(built)
    with db.sessions() as s:
        imp = s.scalars(select(Import).where(Import.file_name == "o2.xls")).one()
        (built.raw_store / imp.raw_path).unlink()
        s.rollback()
        with pytest.raises(RebuildRefused, match=r"o2\.xls") as refused:
            rebuild(s, built)
        assert refused.value.lines[0].startswith(f"import {imp.id}: otsar")
    db.close()
    assert dump(built) == before


def test_a_missing_maya_file_refuses(built: Settings) -> None:
    (built.raw_store / f"{sha256_hex(ms.maya_prices_csv())}.csv").unlink()
    with pytest.raises(RebuildRefused, match="price file"):
        run(built)


def test_a_running_job_refuses_unless_it_is_the_callers_own(built: Settings) -> None:
    db = open_database(built)
    with db.sessions() as s:
        job = Job(kind=JobKind.REBUILD, status=JobStatus.RUNNING, created_at=datetime.now(UTC))
        s.add(job)
        s.commit()
        with pytest.raises(RebuildRefused, match="a job is running"):
            preflight(s, built)
        preflight(s, built, ignore_job_id=job.id)
        job_id = job.id
    db.close()
    assert run(built, ignore_job_id=job_id).imports_replayed == 9


def test_a_file_that_no_longer_reads_rolls_back_and_names_it(built: Settings) -> None:
    before = dump(built)
    db = open_database(built)
    with db.sessions() as s:
        imp = s.scalars(select(Import).where(Import.file_name == "e.xlsx")).one()
        path = built.raw_store / imp.raw_path
        path.write_bytes(b"not a workbook")
        with pytest.raises(RebuildFailed, match=f"import {imp.id} \\(e.xlsx\\)"):
            rebuild(s, built)
    db.close()
    path.unlink()  # restore: the key is the old content's hash
    # Put the original bytes back so the dump can be read again by the same settings.
    LocalRawStore(built.raw_store).put(ms.excellence_transactions_xlsx(), ".xlsx")
    assert dump(built) == before


def test_a_held_file_that_cannot_be_read_stays_as_it_was(built: Settings) -> None:
    db = open_database(built)
    with db.sessions() as s:
        held = s.scalars(select(Import).where(Import.status == ImportStatus.STAGED)).one()
        (built.raw_store / held.raw_path).unlink()
    db.close()
    result = run(built)
    assert (result.held_restaged, result.held_kept) == (0, 1)


def test_an_answer_whose_row_no_longer_reads_is_dropped_and_counted(
    built: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parser change that no longer reads the sender's row of a pair: neither side is kept
    paired. The rest of the answers come back."""

    def changed(file: ReportFile, rules: Any) -> ParseResult:
        result = real_parse_file(file, rules)
        if file.name == "a.csv":
            result.transactions = [
                r
                for r in result.transactions
                if not (r.security is not None and r.security.key == "ZZZ")
            ]
        return result

    monkeypatch.setattr("tik.ingest.staging.parse_file", changed)
    result = run(built)
    assert (result.answers_reapplied, result.answers_dropped) == (4, 1)
    db = open_database(built)
    with db.sessions() as s:
        zed = s.scalars(
            select(Transaction).where(Transaction.type == TransactionType.SECURITY_TRANSFER_IN)
        ).all()
        assert [t.transfer_ref for t in zed if t.raw_action != DERIVED_ARRIVAL] == [None]
        assert (
            len(s.scalars(select(Transaction).where(Transaction.transfer_ref.is_not(None))).all())
            == 4
        )
    db.close()


def test_answers_that_cannot_be_keyed_or_refit_are_dropped(built: Settings) -> None:
    db = open_database(built)
    with db.sessions() as s:
        lone = s.scalars(
            select(Transaction).where(Transaction.transfer_ref.is_(None)).order_by(Transaction.id)
        ).first()
        assert lone is not None
        lone.transfer_ref = "transfer-1-2"  # a pairing with no other side
        # An outcome that doesn't fit the row's type any more.
        buy = s.scalars(
            select(Transaction).where(
                Transaction.type == TransactionType.BUY, Transaction.transfer_ref.is_(None)
            )
        ).first()
        assert buy is not None
        buy.transfer_outcome = TransferOutcome.SOLD
        s.commit()
    db.close()
    result = run(built)
    assert (result.answers_reapplied, result.answers_dropped) == (5, 2)


def test_the_cli_asks_then_rebuilds(
    built: Settings, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = dump(built)
    monkeypatch.setattr("builtins.input", lambda _: "n")
    assert main(["rebuild"]) == 1
    out = capsys.readouterr().out
    assert "9 import(s) and 1 price file(s)" in out and "nothing changed" in out
    # A backup is promised only where one is taken: of a SQLite file.
    assert ("after one backup" in out) is (sqlite_path(built.db_url) is not None)
    monkeypatch.setattr("tik.db.backup.takes_backups", lambda _: False)
    assert main(["rebuild"]) == 1
    out = capsys.readouterr().out
    assert "in place; your answers stay" in out and "backup" not in out
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert main(["rebuild"]) == 0
    out = capsys.readouterr().out
    assert "rebuilt: 9 import(s) read again, 5 answer(s) kept, 0 dropped" in out
    assert "1 price file(s)" in out
    assert main(["rebuild", "--yes"]) == 0
    assert dump(built) == before


def test_the_cli_names_what_stops_it_and_what_failed(
    built: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    db = open_database(built)
    with db.sessions() as s:
        imp = s.scalars(select(Import).where(Import.file_name == "e.xlsx")).one()
        path = built.raw_store / imp.raw_path
        data = path.read_bytes()
        path.unlink()
    db.close()
    assert main(["rebuild", "--yes"]) == 1
    out = capsys.readouterr().out
    assert "can't rebuild:" in out and "e.xlsx is missing from the raw store" in out
    path.write_bytes(b"not a workbook")
    assert main(["rebuild", "--yes"]) == 1
    assert "rebuild failed, nothing changed: import" in capsys.readouterr().out
    path.write_bytes(data)
    assert main(["rebuild", "--yes"]) == 0


def test_a_held_file_that_cannot_be_read_is_reported_by_the_cli(
    built: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    db = open_database(built)
    with db.sessions() as s:
        held = s.scalars(select(Import).where(Import.status == ImportStatus.STAGED)).one()
        (built.raw_store / held.raw_path).unlink()
    db.close()
    assert main(["rebuild", "--yes"]) == 0
    assert "1 held file(s) could not be read again" in capsys.readouterr().out


def test_the_cli_refuses_when_another_machine_holds_the_lock(
    built: Settings, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.cli._writable_database", lambda action: None)
    assert main(["rebuild", "--yes"]) == 1


@pytest.mark.postgres
def test_other_tables_keep_their_ids(built: Settings) -> None:
    """Accounts, securities and the imports' own ids don't change (imports keep their rows)."""
    db = open_database(built)
    with db.sessions() as s:
        before = (
            [a.id for a in s.scalars(select(Account).order_by(Account.id))],
            [
                (i.id, i.status)
                for i in s.scalars(select(Import).where(Import.raw_path != "").order_by(Import.id))
            ],
            len(s.scalars(select(PriceFile)).all()),
        )
        assert AccountKind.CRYPTO in {a.account_kind for a in s.scalars(select(Account))}
    db.close()
    run(built)
    db = open_database(built)
    with db.sessions() as s:
        after = (
            [a.id for a in s.scalars(select(Account).order_by(Account.id))],
            [
                (i.id, i.status)
                for i in s.scalars(select(Import).where(Import.raw_path != "").order_by(Import.id))
            ],
            len(s.scalars(select(PriceFile)).all()),
        )
    db.close()
    assert after == before


_unused: Callable[..., Iterator[None]] | None = None


def strip_commit_numbers(settings: Settings) -> None:
    """Make every import look like one committed before commit numbers existed."""
    db = open_database(settings)
    with db.sessions() as s:
        for imp in s.scalars(select(Import)):
            imp.summary_json = {
                k: v for k, v in (imp.summary_json or {}).items() if k != COMMITTED_SEQ
            }
        s.commit()
    db.close()


CORRECTION = "\n".join(
    [
        "tik manual history,1",
        "institution,otsar",
        f"account number,{ms.OTSAR_BRANCH}-{ms.OTSAR_ACCOUNT}",
        "kind,correction",
        "covers,01/03/2025,31/03/2025",
        "",
        COLS,
        "20/03/2025,fee,,,,,ILS,4,,,a fee the export left out",
        "",
    ]
).encode("utf-8-sig")


def build_corrections_first(settings: Settings) -> int:
    """A corrections file staged before the account's first official report, committed after it
    (the web app lets cards be committed in any order); returns the official file's import id."""
    db = open_database(settings)
    with db.sessions() as s:
        portfolio = Portfolio(name="Portfolio")
        s.add(portfolio)
        s.flush()
        svc = ImportService(s, settings, portfolio.id, today=date(2026, 11, 1))
        corrections = svc.stage(ReportFile("c.csv", CORRECTION))
        official = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
        account = svc.create_account(official.id, "Otsar")
        svc.commit(official.id)
        svc.update(corrections.id, account_id=account.id)
        svc.commit(corrections.id)
        assert (corrections.id, official.id) == (1, 2)
        s.commit()
        official_id = official.id
    db.close()
    return official_id


def test_imports_replay_in_the_order_they_were_committed(settings: Settings) -> None:
    build_corrections_first(settings)
    before = dump(settings)
    result = run(settings)
    assert result.imports_replayed == 2
    assert dump(settings) == before


def test_older_imports_without_a_commit_number_wait_for_the_one_that_blocks_them(
    settings: Settings,
) -> None:
    build_corrections_first(settings)
    strip_commit_numbers(settings)
    before = dump(settings)
    assert run(settings).imports_replayed == 2  # the corrections wait for the official report
    assert dump(settings) == before


def test_a_proposed_answer_outlives_the_rebuild(built: Settings) -> None:
    """Its question is named by what the rebuild keeps, not by a row's id (#307)."""
    db = open_database(built)

    def asked(s: Session) -> dict[str, proposals.Asked]:
        pid = s.scalars(select(Portfolio.id)).one()
        return proposals.by_subject(proposals.asked_now(s, built, pid))

    with db.sessions.begin() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        out = s.scalars(
            select(Transaction).where(Transaction.transfer_outcome == TransferOutcome.GIVEN)
        ).one()
        undo(s, pid, out.id)
        s.flush()
        q = asked(s)[proposals.transfer_subject(out)]
        old_id = out.id
        s.add(Proposal(
            portfolio_id=pid, subject=q.subject, asked=q.digest, question=q.key,
            answer={"answer": "given"}, reason="A letter.", source="Email",
            created_at=datetime.now(UTC),
        ))  # fmt: skip
    run(built)
    with db.sessions() as s:
        p, now = s.scalars(select(Proposal)).one(), asked(s)
        state = proposals.state(s, p, now, set(), datetime.now(UTC))
        assert (p.status, state) == (ProposalStatus.WAITING, proposals.State.OPEN)
        about = now[p.subject].about
        assert isinstance(about, TransferOut) and about.row.id != old_id
    db.close()


def test_an_older_import_that_stays_blocked_fails_the_rebuild(settings: Settings) -> None:
    official_id = build_corrections_first(settings)
    strip_commit_numbers(settings)
    db = open_database(settings)
    with db.sessions() as s:
        s.get_one(Import, official_id).period_from = date(2025, 4, 1)  # the correction is outside
        s.commit()
    db.close()
    before = dump(settings)
    with pytest.raises(RebuildFailed, match=r"import 1 \(c\.csv\).*corrections"):
        run(settings)
    assert dump(settings) == before


def test_overlapping_exports_committed_in_reverse_order_come_back_the_same(
    settings: Settings,
) -> None:
    """The later-staged file committed first, the earlier one second: the earlier one's rows
    win the window, and a rebuild keeps that."""
    db = open_database(settings)
    with db.sessions() as s:
        portfolio = Portfolio(name="Portfolio")
        s.add(portfolio)
        s.flush()
        svc = ImportService(s, settings, portfolio.id, today=date(2026, 11, 1))
        full = svc.stage(ReportFile("full.xlsx", ms.excellence_transactions_xlsx()))
        part = svc.stage(ReportFile("part.xlsx", ms.excellence_transactions_xlsx(ms.EXC_TXS[:3])))
        account = svc.create_account(full.id, "Excellence")
        svc.update(part.id, account_id=account.id)
        svc.update(part.id, mappings=[("מכירה", None, TransactionType.SELL)])
        svc.update(full.id, mappings=[("מכירה", None, TransactionType.SELL)])
        svc.commit(part.id)
        svc.commit(full.id)
        rows = len(s.scalars(select(Transaction)).all())
        assert rows == len(ms.EXC_TXS)
        s.commit()
    db.close()
    before = dump(settings)
    run(settings)
    assert dump(settings) == before


@pytest.mark.postgres
def test_new_transaction_ids_never_reuse_an_old_one(built: Settings) -> None:
    db = open_database(built)
    with db.sessions() as s:
        old = {t.id for t in s.scalars(select(Transaction))}
    db.close()
    run(built)
    db = open_database(built)
    with db.sessions() as s:
        new = {t.id for t in s.scalars(select(Transaction))}
        assert not s.scalars(select(Portfolio).where(Portfolio.name.like("rebuild:%"))).all()
        assert not s.scalars(
            select(Transaction).where(Transaction.fingerprint == "placeholder")
        ).all()
    db.close()
    assert new and min(new) > max(old) and not new & old


def test_maya_prices_no_recorded_file_reproduces_refuse_the_rebuild(built: Settings) -> None:
    db = open_database(built)
    with db.sessions() as s:
        fund = s.scalars(select(Security).where(Security.tase_number == ms.MAYA_FUND)).one()
        s.add(Price(security_id=fund.id, date=date(2023, 1, 2), source=PriceSource.MAYA_FILE,
                    close=D("5"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
        s.commit()
    db.close()
    before = dump(built)
    with pytest.raises(RebuildRefused, match=r"1 security\(ies\) aren't in any recorded"):
        run(built)
    assert dump(built) == before


def test_a_bonds_price_file_is_read_again_for_the_security_it_was_saved_for(
    built: Settings,
) -> None:
    """The file doesn't say its security's number: the record does (#37)."""
    bond_file = ms.tase_history_csv()
    db = open_database(built)

    def stored(s: Session) -> dict[tuple[int, date], D]:
        rows = s.scalars(select(Price).where(Price.source == PriceSource.TASE_FILE))
        return {(p.security_id, p.date): p.close for p in rows}

    with db.sessions() as s:
        bond = s.scalars(select(Security).where(Security.symbol == "YYY")).one()
        bond.tase_number, bond.currency = ms.TASE_BOND, "ILS"
        bond.kind, bond.kind_source = SecurityKind.BOND, KindSource.MANUAL
        pid = s.scalars(select(PriceFile.portfolio_id)).one()
        assert pid is not None
        tase_history.commit(s, built, bond_file, pid, bond.id)
        s.commit()
        expected = {(bond.id, day): close for day, close in ms.TASE_PRICES.items()}
        assert stored(s) == expected
    assert run(built).maya_files == 2
    with db.sessions() as s:
        assert stored(s) == expected
        s.execute(delete(PriceFile).where(PriceFile.sha256 == sha256_hex(bond_file)))
        s.commit()
    db.close()
    with pytest.raises(RebuildRefused, match=r"1 security\(ies\) aren't in any recorded"):
        run(built)


def test_a_maya_file_that_cannot_be_read_refuses(built: Settings) -> None:
    (built.raw_store / f"{sha256_hex(ms.maya_prices_csv())}.csv").write_bytes(b"not maya")
    with pytest.raises(RebuildRefused, match="can't be read"):
        run(built)


@pytest.mark.postgres
def test_any_error_in_the_run_is_a_failed_rebuild_and_rolls_back(
    built: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = dump(built)

    def boom(*_: object) -> int:
        raise PriceFileError("Maya price file abc: no longer fits")

    monkeypatch.setattr("tik.ingest.rebuild.replay_price_files", boom)
    with pytest.raises(RebuildFailed, match="PriceFileError"):
        run(built)
    assert main(["rebuild", "--yes"]) == 1
    assert "rebuild failed, nothing changed:" in capsys.readouterr().out
    assert dump(built) == before


@pytest.mark.postgres
def test_a_failing_final_commit_is_a_failed_rebuild_and_changes_nothing(
    built: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    before = dump(built)
    db = open_database(built)
    try:
        with db.sessions() as s:
            real_commit = s.commit
            raised: list[bool] = []

            def commit() -> None:
                if raised:
                    real_commit()
                    return
                raised.append(True)
                raise OperationalError("COMMIT", {}, Exception("database is locked"))

            monkeypatch.setattr(s, "commit", commit)
            with pytest.raises(RebuildFailed, match="OperationalError"):
                rebuild(s, built)
    finally:
        db.close()
    assert dump(built) == before


@pytest.mark.sqlite_only
def test_a_cache_restore_that_fails_after_an_error_still_rolls_back(
    built: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    from tik.ingest import rebuild as rebuild_module

    before = dump(built)
    real_cache = rebuild_module._page_cache
    calls: list[int] = []

    def page_cache(dbapi: object, size: int) -> int:
        calls.append(size)
        if len(calls) > 1:  # the restore: the connection is unusable after the error
            raise OperationalError("PRAGMA", {}, Exception("disk I/O error"))
        return real_cache(dbapi, size)  # type: ignore[arg-type]

    monkeypatch.setattr(rebuild_module, "_page_cache", page_cache)
    db = open_database(built)
    try:
        with db.sessions() as s:
            rolled_back: list[bool] = []
            real_rollback = s.rollback

            def rollback() -> None:
                rolled_back.append(True)
                real_rollback()

            monkeypatch.setattr(s, "rollback", rollback)
            with pytest.raises(RebuildFailed, match="OperationalError"):
                rebuild(s, built)
            assert rolled_back
    finally:
        db.close()
    assert len(calls) >= 2
    assert dump(built) == before


class FakeService:
    """Replays that fail until what they wait for was replayed."""

    def __init__(self, session: Session, needs: dict[int, int | None], write: bool = False) -> None:
        self.session, self.needs, self.write = session, needs, write
        self.order: list[int] = []

    def replay(self, imp: Import, *, commit: bool) -> None:
        if self.write:
            self.session.add(Portfolio(name=f"partial {imp.id}"))
            self.session.flush()
        need = self.needs[imp.id]
        if need is not None and need not in self.order:
            raise ImportError_("can't commit yet: a blocker")
        self.order.append(imp.id)


def legacy(n: int) -> list[Import]:
    return [
        Import(id=i, file_name=f"f{i}", summary_json={}, status=ImportStatus.STAGED)
        for i in range(1, n + 1)
    ]


def test_a_long_chain_of_waiting_imports_all_replay(settings: Settings) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        needs = {i: i + 1 if i < 7 else None for i in range(1, 8)}  # each waits for the next
        fake = FakeService(s, needs)
        result = RebuildResult()
        _replay_all(s, lambda _: fake, legacy(7), result)  # type: ignore[arg-type,return-value]
        assert fake.order == [7, 6, 5, 4, 3, 2, 1] and result.imports_replayed == 7
    db.close()


def test_what_stays_blocked_fails_naming_the_first_and_a_wait_undoes_its_writes(
    settings: Settings,
) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        fake = FakeService(s, {1: 3, 2: None, 3: 1}, write=True)  # 1 and 3 wait for each other
        with pytest.raises(RebuildFailed, match=r"import 1 \(f1\): can't commit yet"):
            _replay_all(s, lambda _: fake, legacy(3), RebuildResult())  # type: ignore[arg-type,return-value]
        names = {p.name for p in s.scalars(select(Portfolio))}
        assert names == {"partial 2"}  # the waiting imports' writes were rolled back
        s.rollback()
        fake = FakeService(s, {1: 2, 2: None}, write=True)
        _replay_all(s, lambda _: fake, legacy(2), RebuildResult())  # type: ignore[arg-type,return-value]
        assert {p.name for p in s.scalars(select(Portfolio))} == {"partial 2", "partial 1"}
    db.close()


def test_a_commit_numbered_import_that_is_blocked_fails_at_once(settings: Settings) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        imports = legacy(2)
        imports[0].summary_json = {COMMITTED_SEQ: 1}
        fake = FakeService(s, {1: 2, 2: 1})
        with pytest.raises(RebuildFailed, match=r"import 1 \(f1\)"):
            _replay_all(s, lambda _: fake, imports, RebuildResult())  # type: ignore[arg-type,return-value]
    db.close()


@pytest.mark.sqlite_only
def test_a_write_cannot_slip_in_while_the_rebuild_reads(
    built: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rebuild holds the write lock from its start: a writer that began meanwhile (an import
    commit, an answer) can't commit between what it reads and what it deletes; it waits or fails,
    never lost silently."""
    import sqlite3

    from tik.ingest import rebuild as module

    path = sqlite_path(built.db_url)
    assert path is not None
    outcomes: list[str] = []
    real = module._capture

    def capture(session: Session) -> Any:
        other = sqlite3.connect(path, timeout=0.05)
        try:
            other.execute("BEGIN IMMEDIATE")
            outcomes.append("wrote")
        except sqlite3.OperationalError as e:
            outcomes.append(str(e))
        finally:
            other.close()
        return real(session)

    monkeypatch.setattr(module, "_capture", capture)
    before = dump(built)
    run(built)
    assert outcomes == ["database is locked"]
    assert dump(built) == before


@pytest.mark.sqlite_only
def test_a_write_already_in_flight_refuses_the_rebuild_cleanly(built: Settings) -> None:
    import sqlite3

    path = sqlite_path(built.db_url)
    assert path is not None
    writer = sqlite3.connect(path)
    writer.execute("BEGIN IMMEDIATE")
    db = open_database(built)
    try:
        with db.sessions() as s:
            s.connection().exec_driver_sql("PRAGMA busy_timeout=50")
            with pytest.raises(RebuildRefused) as refused:
                rebuild(s, built)
        assert refused.value.coded == [{"code": "data_busy"}]
    finally:
        db.close()
        writer.rollback()
        writer.close()
    assert run(built).imports_replayed == 9


@pytest.mark.sqlite_only
def test_the_page_cache_is_raised_for_the_rebuild_only(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import text

    from tik.ingest import rebuild as module

    build(settings)
    seen: list[int] = []
    real = module._run

    def spy(session: Session, *args: Any) -> None:
        seen.append(session.execute(text("PRAGMA cache_size")).scalar_one())
        real(session, *args)

    monkeypatch.setattr(module, "_run", spy)
    db = open_database(settings)
    try:
        with db.sessions() as s:
            dbapi = s.connection().connection.dbapi_connection
            before = module._page_cache(dbapi)
            s.rollback()
            rebuild(s, settings)
            assert module._page_cache(dbapi) == before
            assert seen == [-module.REBUILD_CACHE_KIB] and before != seen[0]

            def clash(session: Session, *args: Any) -> None:
                # A flush error leaves the session needing a rollback.
                session.add(Portfolio(id=session.scalars(select(Portfolio.id)).first(), name="x"))
                session.flush()

            monkeypatch.setattr(module, "_run", clash)
            with pytest.raises(RebuildFailed, match="IntegrityError"):
                rebuild(s, settings)
            assert not s.in_transaction()  # rolled back
            assert module._page_cache(dbapi) == before  # and put back, on the same connection
    finally:
        db.close()
