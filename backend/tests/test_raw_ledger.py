"""Groundwork for `tik rebuild`: the missing-raw-file audit, the Maya price-file ledger and its
backfill, and the backups before Maya commits and transfer answers. Invented values."""

from __future__ import annotations

import dataclasses
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import Settings, get_settings
from tik.db.backup import BACKUPS_KEPT, backup_database, takes_backups
from tik.db.enums import CurrencySource, PriceSource, PriceUnit, SecurityKind
from tik.db.migrate import migrate
from tik.db.models import FundFee, Import, Portfolio, Price, PriceFile, Security
from tik.db.session import open_database, sqlite_path
from tik.importers.base import ReportFile
from tik.ingest.raw_store import LocalRawStore, sha256_hex
from tik.ingest.staging import ImportService
from tik.marketdata import maya
from tik.marketdata.price_files import (
    backfill_fund_fees,
    backfill_price_files,
    price_file_problems,
    replay_price_files,
)
from tik.marketdata.refresh import refresh
from tik.reconcile.raw_audit import raw_audit
from tik.reconcile.report import run as report
from tik.reconcile.transfers import confirm_arrival, suggest_arrivals

from .marketdata.test_maya import FILE, fund
from .synthetic import make_synthetic as ms
from .test_followups import load, two_accounts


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


def backups(settings: Settings) -> int:
    return len(list(settings.backups_dir.glob("tik-*.db"))) if settings.backups_dir.exists() else 0


# --- the audit -----------------------------------------------------------------------------------


def test_audit_names_an_import_whose_raw_file_is_gone(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    load(svc, "o.xls", ms.otsar_transactions_xls())
    assert raw_audit(session, settings) == []
    imp = session.scalars(select(Import)).one()
    store = LocalRawStore(settings.raw_store)
    data = store.get(imp.raw_path)
    (settings.raw_store / imp.raw_path).unlink()
    (missing,) = raw_audit(session, settings)
    assert (missing.import_id, missing.institution, missing.file_name) == (
        imp.id,
        "otsar",
        "o.xls",
    )
    assert raw_audit(session, settings, portfolio_id=imp.portfolio_id + 1) == []
    session.commit()
    lines: list[str] = []
    report("Portfolio", settings, lines.append)
    assert "files missing from the raw store: 1" in lines
    assert any(f"import {imp.id}: otsar, o.xls" in line for line in lines)
    store.put(data, ".xls")
    assert raw_audit(session, settings) == []


def test_audit_skips_a_derived_arrival_and_uncommitted_imports(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    _otsar, exc = two_accounts(svc)
    (s,) = suggest_arrivals(session, svc.portfolio_id)
    confirm_arrival(session, svc.portfolio_id, s.out_id, exc.id)
    derived = session.scalars(select(Import).where(Import.raw_path == "")).all()
    assert len(derived) == 1
    assert raw_audit(session, settings) == []
    staged = svc.stage(ReportFile("s.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS[:-1])))
    (settings.raw_store / staged.raw_path).unlink()
    assert raw_audit(session, settings) == []  # staged: not history yet


# --- the price-file ledger -----------------------------------------------------------------------


def files(session: Session) -> list[tuple[str, int | None]]:
    return [(p.sha256, p.portfolio_id) for p in session.scalars(select(PriceFile))]


def test_preview_records_nothing_and_commit_records_once_per_portfolio(
    session: Session, settings: Settings
) -> None:
    fund(session)
    pid = session.scalars(select(Portfolio)).first()
    assert pid is not None
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    maya.preview(session, FILE, pid.id)
    assert files(session) == []
    before = backups(settings)
    maya.commit(session, settings, FILE, pid.id)
    if sqlite_path(settings.db_url) is not None:  # only a SQLite file is backed up
        assert backups(settings) == before + 1
    maya.commit(session, settings, FILE, pid.id)
    assert files(session) == [(sha256_hex(FILE), pid.id)]
    maya.record_price_file(session, sha256_hex(FILE), other.id, 1)  # a second portfolio
    assert len(files(session)) == 2


# --- the backfill --------------------------------------------------------------------------------


def test_backfill_records_fully_stored_files_once_with_no_portfolio(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)
    pid = session.scalars(select(Portfolio)).first()
    assert pid is not None
    LocalRawStore(settings.raw_store).put(FILE, ".csv")
    assert backfill_price_files(session, settings) == 0  # prices not stored: skipped
    assert files(session) == []
    maya.commit(session, settings, FILE, pid.id)
    session.execute(delete(PriceFile))
    assert backfill_price_files(session, settings) == 1
    assert files(session) == [(sha256_hex(FILE), None)]
    assert backfill_price_files(session, settings) == 0  # idempotent
    assert len(files(session)) == 1

    # A file with one different close, one with a missing day, and non-Maya files are skipped.
    session.execute(delete(PriceFile))
    day = ms.MAYA_DAYS[0]
    changed = ms.maya_prices_csv(prices={**ms.MAYA_PRICES, day: ms.MAYA_PRICES[day] + 1})
    store = LocalRawStore(settings.raw_store)
    store.put(changed, ".csv")
    store.put(b"a,b\n1,2\n", ".csv")
    store.put(b"x", ".xls")
    unknown_fund = ms.maya_prices_csv().replace(ms.MAYA_FUND.encode(), b"99999999")
    store.put(unknown_fund, ".csv")
    session.execute(delete(Price).where(Price.security_id == sec.id, Price.date == ms.MAYA_DAYS[1]))
    session.add(
        Price(security_id=sec.id, date=ms.MAYA_DAYS[1], source=PriceSource.MAYA_FILE,
              close=D("1"), currency="ILS", unit=PriceUnit.AGOROT)
    )  # fmt: skip
    assert backfill_price_files(session, settings) == 0
    assert files(session) == []


def test_the_backfills_skip_a_foreign_security_with_the_funds_number(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)
    pid = session.scalars(select(Portfolio)).first()
    assert pid is not None
    maya.commit(session, settings, FILE, pid.id)
    session.execute(delete(FundFee))
    sec.currency = "USD"  # known only now: its number is its broker's own
    sec.currency_source = CurrencySource.REPORT
    session.flush()
    assert backfill_fund_fees(session, settings) == 0
    session.execute(delete(PriceFile))
    assert backfill_price_files(session, settings) == 0
    assert files(session) == []
    sec.currency = "ILS"  # the same rows on a shekel fund are matched
    session.flush()
    assert backfill_price_files(session, settings) == 1
    assert backfill_fund_fees(session, settings) > 0


def test_the_backfill_records_the_file_of_a_security_with_an_assumed_currency(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)
    pid = session.scalars(select(Portfolio)).first()
    assert pid is not None
    maya.commit(session, settings, FILE, pid.id)
    session.execute(delete(PriceFile))
    session.execute(delete(FundFee))
    sec.currency = "USD"  # assumed: no source
    # Another security with the number, and none of the file's days: no reason to doubt.
    session.add(Security(tase_number="0" + ms.MAYA_FUND, name="Twin", currency="ILS",
                         price_unit=PriceUnit.AGOROT, kind=SecurityKind.MUTUAL_FUND))  # fmt: skip
    session.flush()
    assert price_file_problems(session, settings) != []  # a rebuild would refuse
    assert backfill_price_files(session, settings) == 1
    assert [p.security_id for p in session.scalars(select(PriceFile))] == [sec.id]
    assert price_file_problems(session, settings) == []
    assert backfill_price_files(session, settings) == 0
    assert backfill_fund_fees(session, settings) == 0  # no figures are added meanwhile


def test_a_refresh_drops_another_funds_maya_rows_and_their_record(
    session: Session, settings: Settings
) -> None:
    """The file was added before the security's currency was known."""
    sec = fund(session)
    pid = session.scalars(select(Portfolio)).first()
    assert pid is not None
    maya.commit(session, settings, FILE, pid.id)
    session.add(Price(security_id=sec.id, date=ms.MAYA_DAYS[0], source=PriceSource.MANUAL,
                      close=D("7"), currency="USD", unit=PriceUnit.MAJOR))  # fmt: skip

    def offline(*_: object) -> str:
        raise OSError("no network")

    def after_refresh() -> tuple[list[str], int, int]:
        """The codes about another fund, and the rows left: Maya's prices, fees and records."""
        report = refresh(session, date(2026, 11, 1), get=offline, history=offline)  # type: ignore[arg-type]
        codes = [n.code for _, _, n in report.results if n.code == "other_fund_dropped"]
        prices = select(Price).where(Price.source == PriceSource.MAYA_FILE)
        rows = [*session.scalars(select(FundFee)), *session.scalars(select(PriceFile))]
        return codes, len(session.scalars(prices).all()), len(rows)

    kept = after_refresh()
    assert kept[0] == [] and kept[1] == len(ms.MAYA_DAYS) and kept[2] >= 2  # a shekel fund's
    sec.currency = "USD"  # assumed by tik: it may prove wrong, so nothing goes yet
    session.flush()
    assert after_refresh() == kept
    assert price_file_problems(session, settings) == []  # and a rebuild can still put them back
    sec.currency_source = CurrencySource.REPORT
    session.flush()
    # A rebuild before the next refresh isn't blocked: it reads the record as before.
    assert price_file_problems(session, settings) == []
    assert replay_price_files(session, settings) == 1
    assert after_refresh() == (["other_fund_dropped"], 0, 0)
    assert [p.source for p in session.scalars(select(Price))] == [PriceSource.MANUAL]  # its own
    assert after_refresh() == ([], 0, 0)
    # Neither a migrate nor a rebuild brings them back, and a rebuild isn't blocked.
    assert price_file_problems(session, settings) == []
    assert backfill_price_files(session, settings) == backfill_fund_fees(session, settings) == 0
    assert replay_price_files(session, settings) == 0
    # The raw file stays, and can be added again once the currency is corrected.
    assert LocalRawStore(settings.raw_store).get(sha256_hex(FILE) + ".csv") == FILE
    sec.currency, sec.currency_source = "ILS", CurrencySource.MANUAL
    session.flush()
    assert maya.commit(session, settings, FILE, pid.id).new_days == len(ms.MAYA_DAYS)


def test_migrate_runs_the_backfill(session: Session, settings: Settings) -> None:
    fund(session)
    pid = session.scalars(select(Portfolio)).first()
    assert pid is not None
    maya.commit(session, settings, FILE, pid.id)
    session.execute(delete(PriceFile))
    session.commit()
    migrate(settings)
    session.expire_all()
    assert files(session) == [(sha256_hex(FILE), None)]


# --- backups before transfer answers -------------------------------------------------------------


@pytest.mark.sqlite_only
def test_transfer_answers_back_up_first(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        portfolio = Portfolio(name="Portfolio")
        s.add(portfolio)
        s.flush()
        svc = ImportService(s, settings, portfolio.id, today=date(2026, 11, 1))
        _otsar, exc = two_accounts(svc, eod_as_of="10/07/2025")
        s.commit()
        exc_id = exc.id
    db.close()
    assert main(["quiet", "--portfolio", "Portfolio", "--confirm", str(exc_id)]) == 0
    capsys.readouterr()
    main(["transfers", "--portfolio", "Portfolio"])
    hint = next(x for x in capsys.readouterr().out.splitlines() if "--arrival" in x)
    out_id = hint.split()[-2]
    n = backups(settings)
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    assert backups(settings) == n  # listing doesn't back up
    assert main(["transfers", "--portfolio", "Portfolio", "--arrival", out_id, str(exc_id)]) == 0
    assert backups(settings) == n + 1
    assert main(["transfers", "--portfolio", "Portfolio", "--undo", out_id]) == 0
    assert backups(settings) == n + 2
    assert main(["transfers", "--portfolio", "Portfolio", "--outcome", out_id, "sold"]) == 0
    assert backups(settings) == n + 3


@pytest.mark.sqlite_only
def test_a_mistyped_answer_makes_no_backup_and_a_real_one_backs_up_the_database_as_it_was(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        portfolio = Portfolio(name="Portfolio")
        s.add(portfolio)
        s.flush()
        svc = ImportService(s, settings, portfolio.id, today=date(2026, 11, 1))
        _otsar, exc = two_accounts(svc, eod_as_of="10/07/2025")
        s.commit()
        exc_id = exc.id
    db.close()
    assert main(["quiet", "--portfolio", "Portfolio", "--confirm", str(exc_id)]) == 0
    n = backups(settings)
    argv = ["transfers", "--portfolio", "Portfolio"]
    assert main([*argv, "--confirm", "1", "2"]) == 1  # not a pair
    assert main([*argv, "--outcome", "9999", "sold"]) == 1
    assert main([*argv, "--undo", "9999"]) == 1
    assert main([*argv, "--arrival", "9999", "1"]) == 1
    capsys.readouterr()
    assert backups(settings) == n
    main(argv)
    hint = next(x for x in capsys.readouterr().out.splitlines() if "--arrival" in x)
    out_id = hint.split()[-2]
    assert main([*argv, "--arrival", out_id, str(exc_id)]) == 0
    (newest,) = sorted(settings.backups_dir.glob("tik-answer-*.db"))[-1:]
    with closing(sqlite3.connect(newest)) as old:
        assert old.execute(
            "select count(*) from transactions where transfer_ref is not null"
        ).fetchone() == (0,)  # before the answer


# --- backups by kind -----------------------------------------------------------------------------


@pytest.mark.sqlite_only
def test_backups_are_named_and_kept_by_kind(session: Session, settings: Settings) -> None:
    for kind in ("answer", "import"):
        for _ in range(BACKUPS_KEPT + 2):
            assert backup_database(session, settings, kind) is not None
    backup_database(session, settings, "rebuild")
    names = [p.name for p in settings.backups_dir.glob("tik-*.db")]
    assert len([n for n in names if n.startswith("tik-answer-")]) == BACKUPS_KEPT
    assert len([n for n in names if n.startswith("tik-import-")]) == BACKUPS_KEPT
    assert len([n for n in names if n.startswith("tik-rebuild-")]) == 1  # not pushed out
    with pytest.raises(ValueError, match="unknown backup kind"):
        backup_database(session, settings, "other")


@pytest.mark.sqlite_only
def test_backups_from_before_kinds_count_as_import_backups(
    session: Session, settings: Settings
) -> None:
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    old = [settings.backups_dir / f"tik-2020010{i}T000000000000Z.db" for i in range(1, 6)]
    for path in old:
        path.write_bytes(b"x")
    for _ in range(BACKUPS_KEPT - 3):
        backup_database(session, settings, "import")
    left = sorted(p.name for p in settings.backups_dir.glob("tik-2*.db"))
    assert left == [p.name for p in old[-3:]]  # the oldest two went, the newest 30 stay in all


def test_no_backup_of_a_database_that_is_not_a_sqlite_file(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = dataclasses.replace(settings, db_url="postgresql://user@localhost/tik")
    assert backup_database(session, other, "import") is None and not takes_backups(other)
    monkeypatch.setenv("TIK_DB_URL", f"sqlite:///{settings.data_dir / 'missing.db'}")
    assert backup_database(session, get_settings(), "import") is None  # no such file yet
    assert not takes_backups(get_settings())


# --- the backfill, again -------------------------------------------------------------------------


def test_backfill_skips_known_files_unreadable_ones_and_unknown_funds(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    fund(session)
    pid = session.scalars(select(Portfolio)).first()
    assert pid is not None
    maya.commit(session, settings, FILE, pid.id)
    store = LocalRawStore(settings.raw_store)
    # A recorded file isn't read at all.
    monkeypatch.setattr(LocalRawStore, "get", lambda *_: (_ for _ in ()).throw(AssertionError))
    assert backfill_price_files(session, settings) == 0
    monkeypatch.undo()
    # An unreadable file is skipped, not an error.
    session.execute(delete(PriceFile))

    def unreadable(self: LocalRawStore, key: str) -> bytes:
        raise PermissionError(key)

    monkeypatch.setattr(LocalRawStore, "get", unreadable)
    assert backfill_price_files(session, settings) == 0
    monkeypatch.undo()
    # A Maya file for a fund no security has: no single matching security.
    store.put(ms.maya_prices_csv().replace(ms.MAYA_FUND.encode(), b"99999999"), ".csv")
    session.execute(delete(Price))
    assert backfill_price_files(session, settings) == 0
    assert files(session) == []
