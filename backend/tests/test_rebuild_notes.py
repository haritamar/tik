"""What Data health tells before a rebuild (files missing, same-symbol merges) and what the
rebuild reports after it. Built on the synthetic scenario of test_rebuild.py."""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import Settings
from tik.db.enums import CurrencySource, ImportStatus, PriceSource, PriceUnit
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    Portfolio,
    Price,
    PriceFile,
    Security,
    Transaction,
)
from tik.db.session import open_database
from tik.importers.base import ReportFile
from tik.ingest.raw_store import sha256_hex
from tik.ingest.staging import AlreadyImportedError, ImportService
from tik.reconcile.rebuild_notes import (
    file_notes,
    same_symbol_notes,
    same_symbol_pairs,
    securities_with_rows,
)

from .fake_storage import FakeBucket
from .synthetic import make_synthetic as ms
from .test_rebuild import build, run, settings  # noqa: F401  (the fixture)


@pytest.fixture
def built(settings: Settings) -> Settings:  # noqa: F811
    build(settings)
    return settings


def with_split_symbol(session: Session) -> tuple[Security, Security]:
    """The state a database from before the symbol merge can hold: the transfer-in row of the
    ZZZ token that account B reported sits on a second ZZZ security, in dollars (assumed)."""
    older = session.scalars(
        select(Security).where(Security.symbol == "ZZZ").order_by(Security.id)
    ).first()
    assert older is not None
    newer = Security(symbol="ZZZ", name="Zed token (USD)", currency="USD",
                     price_unit=PriceUnit.MAJOR, kind=older.kind)  # fmt: skip
    session.add(newer)
    session.flush()
    row = session.scalars(
        select(Transaction).where(Transaction.security_id == older.id).order_by(Transaction.id)
    ).all()[-1]
    row.security_id = newer.id
    session.flush()
    return older, newer


def test_no_notes_on_a_clean_database(built: Settings) -> None:
    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        assert file_notes(s, built, pid) == [] and same_symbol_notes(s, pid) == []
    db.close()


def test_a_same_symbol_pair_is_listed_and_the_rebuild_counts_the_merge(
    built: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        older, newer = with_split_symbol(s)
        assert same_symbol_pairs(s, pid) == [(older, newer)]
        (note,) = same_symbol_notes(s, pid)
        assert note.code == "same_symbol_merge"
        assert note.params == {"security_id": older.id, "security_name": older.name,
                               "other_id": newer.id, "other_name": newer.name,
                               "symbol": "ZZZ"}  # fmt: skip
        assert "merge them into one" in str(note)
        s.commit()
    db.close()
    result = run(built)
    assert result.securities_merged == 1
    db = open_database(built)
    with db.sessions() as s:
        assert same_symbol_pairs(s, pid) == []
    db.close()
    assert run(built).securities_merged == 0
    capsys.readouterr()
    db = open_database(built)
    with db.sessions() as s:
        with_split_symbol(s)
        s.commit()
    db.close()
    assert main(["rebuild", "--yes"]) == 0
    assert "1 security(ies) have no transactions or holdings of their own now" in (
        capsys.readouterr().out
    )


def test_pairs_the_import_would_not_merge_are_not_listed(built: Settings) -> None:
    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        older, newer = with_split_symbol(s)
        # A currency a report stated is never overridden: not merged.
        older.currency, older.currency_source = "ILS", CurrencySource.REPORT
        assert same_symbol_pairs(s, pid) == []
        older.currency_source = None
        newer.currency_source = CurrencySource.REPORT
        assert same_symbol_pairs(s, pid) == []
        # A coin and a stock are never one; two coins are.
        newer.currency_source = None
        older.price_unit = PriceUnit.CRYPTO
        assert same_symbol_pairs(s, pid) == []
        newer.price_unit = PriceUnit.CRYPTO
        assert same_symbol_pairs(s, pid) == [(older, newer)]
        older.price_unit = newer.price_unit = PriceUnit.MAJOR
        # The same currency, or one unknown, joins.
        newer.currency = "ILS"
        assert same_symbol_pairs(s, pid) == [(older, newer)]
        newer.currency = None
        assert same_symbol_pairs(s, pid) == [(older, newer)]
        # An account with both on one day keeps them apart: a day has one row of a security.
        row = s.scalars(select(Transaction).where(Transaction.security_id == newer.id)).one()
        with s.begin_nested() as both:
            for security in (older, newer):
                s.add(HoldingsSnapshot(account_id=row.account_id, import_id=row.import_id,
                                       as_of=row.value_date, security_id=security.id,
                                       quantity=D(1), price_unit=PriceUnit.MAJOR))  # fmt: skip
            s.flush()
            assert same_symbol_pairs(s, pid) == []
            both.rollback()
        assert same_symbol_pairs(s, pid) == [(older, newer)]
        # A security with no rows in the portfolio isn't listed, nor one with a number.
        other = Portfolio(name="Other")
        s.add(other)
        s.flush()
        assert same_symbol_pairs(s, other.id) == []
        newer.tase_number = "7777777"
        assert same_symbol_pairs(s, pid) == []
        s.rollback()
    db.close()


def test_missing_and_unreadable_price_files_name_the_security(built: Settings) -> None:
    key = f"{sha256_hex(ms.maya_prices_csv())}.csv"
    (built.raw_store / key).write_bytes(b"not maya")
    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        (note,) = file_notes(s, built, pid)
        assert note.code == "price_file_unreadable"
        assert note.params["security_name"]
        # A file only the migrate backfill recorded (no portfolio) shows for whoever holds it.
        for row in s.scalars(select(PriceFile)):
            row.portfolio_id = None
        s.flush()
        assert [n.code for n in file_notes(s, built, pid)] == ["price_file_unreadable"]
        other = Portfolio(name="Other")
        s.add(other)
        s.flush()
        assert file_notes(s, built, other.id) == []
        s.rollback()
    db.close()


def test_price_file_notes_stay_with_the_portfolio_that_can_act_on_them(built: Settings) -> None:
    key = f"{sha256_hex(ms.maya_prices_csv())}.csv"
    (built.raw_store / key).unlink()
    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        other = Portfolio(name="Other")
        s.add(other)
        s.flush()
        row = s.scalars(select(PriceFile)).one()
        assert [n.code for n in file_notes(s, built, pid)] == ["price_file_missing"]
        # Another portfolio's committed file is not listed for this one (its prices, which no
        # file of this portfolio's reproduces, are).
        row.portfolio_id = other.id
        s.flush()
        assert [n.code for n in file_notes(s, built, pid)] == ["price_file_not_recorded"]
        assert [n.code for n in file_notes(s, built, other.id)] == ["price_file_missing"]
        # A backfilled file (no portfolio) is listed only for a portfolio that holds the fund.
        row.portfolio_id = None
        s.flush()
        assert [n.code for n in file_notes(s, built, pid)] == ["price_file_missing"]
        assert file_notes(s, built, other.id) == []
        s.rollback()
    db.close()


def test_another_portfolios_missing_file_does_not_hide_this_ones_unrecorded_prices(
    built: Settings,
) -> None:
    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        other = Portfolio(name="Other")
        s.add(other)
        s.flush()
        fund = s.scalars(select(Security).where(Security.tase_number == ms.MAYA_FUND)).one()
        s.add(Price(security_id=fund.id, date=date(2023, 1, 2), source=PriceSource.MAYA_FILE,
                    close=D("5"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
        s.add(PriceFile(sha256="0" * 64, portfolio_id=other.id, security_id=fund.id,
                        committed_at=datetime(2025, 1, 1, tzinfo=UTC)))  # fmt: skip
        s.flush()
        assert [n.code for n in file_notes(s, built, pid)] == ["price_file_not_recorded"]
        # The other portfolio sees its own file's note, and the prices said once, by it.
        assert [n.code for n in file_notes(s, built, other.id)] == ["price_file_missing"]
        s.rollback()
    db.close()


def test_maya_prices_no_file_reproduces_are_a_note_of_their_own(built: Settings) -> None:
    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        fund = s.scalars(select(Security).where(Security.tase_number == ms.MAYA_FUND)).one()
        s.add(Price(security_id=fund.id, date=date(2023, 1, 2), source=PriceSource.MAYA_FILE,
                    close=D("5"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
        s.flush()
        (note,) = file_notes(s, built, pid)
        assert note.code == "price_file_not_recorded" and "doesn't have a record" in str(note)
        s.rollback()
    db.close()


def test_an_identical_upload_restores_a_missing_report_file_without_importing(
    built: Settings,
) -> None:
    db = open_database(built)
    with db.sessions() as s:
        imp = s.scalars(select(Import).where(Import.file_name == "e.xlsx")).one()
        path, pid = built.raw_store / imp.raw_path, imp.portfolio_id
        data = path.read_bytes()
        count = len(s.scalars(select(Import)).all())
        path.unlink()
        svc = ImportService(s, built, pid, today=date(2026, 11, 1))
        with pytest.raises(AlreadyImportedError, match="is back") as restored:
            svc.stage(ReportFile("e.xlsx", data))
        assert restored.value.restored
        assert path.read_bytes() == data
        assert len(s.scalars(select(Import)).all()) == count
        # With its copy there, the message is the plain one.
        with pytest.raises(AlreadyImportedError) as again:
            svc.stage(ReportFile("e.xlsx", data))
        assert "is back" not in str(again.value) and not again.value.restored
        # A file whose copy isn't named by its own hash is left alone.
        imp.raw_path = "elsewhere.xlsx"
        path.unlink()
        with pytest.raises(AlreadyImportedError) as odd:
            svc.stage(ReportFile("e.xlsx", data))
        assert "is back" not in str(odd.value) and not path.exists()
        s.rollback()
    db.close()


def test_an_account_unknown_to_a_missing_file_is_still_named(built: Settings) -> None:
    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        imp = s.scalars(select(Import).where(Import.file_name == "e.xlsx")).one()
        (built.raw_store / imp.raw_path).unlink()
        imp.account_id = None
        s.flush()
        (note,) = file_notes(s, built, pid)
        assert note.code == "raw_file_missing" and note.params["file"] == "e.xlsx"
        assert s.scalars(select(Account)).first() is not None
        s.rollback()
    db.close()


def test_manual_rows_that_joined_a_coin_are_listed_and_a_rebuild_moves_them(
    built: Settings,
) -> None:
    """A database from before coins were kept apart: the ZZZ rows of the manual files sit on a
    coin. The current import rule never joins them to it again, so the rebuild would split them
    off; the note says so beforehand."""
    from tik.db.enums import SecurityKind
    from tik.reconcile.rebuild_notes import manual_coin_notes

    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        assert manual_coin_notes(s, pid) == []
        coin = s.scalars(select(Security).where(Security.symbol == "ZZZ")).one()
        coin.price_unit, coin.kind = PriceUnit.CRYPTO, SecurityKind.CRYPTO
        s.commit()
        (note,) = manual_coin_notes(s, pid)
        assert note.code == "manual_row_on_coin"
        assert note.params == {"security_id": coin.id, "security_name": coin.name, "rows": 2}
        coin_id, held_before = coin.id, len(securities_with_rows(s))
        other = Portfolio(name="Other")
        s.add(other)
        s.commit()
        assert manual_coin_notes(s, other.id) == []  # another portfolio's coin isn't listed
    db.close()
    run(built)
    db = open_database(built)
    with db.sessions() as s:
        assert manual_coin_notes(s, pid) == []
        assert coin_id not in securities_with_rows(s)
        assert len(securities_with_rows(s)) == held_before  # moved to one of its own
    db.close()


def test_hosted_data_health_checks_presence_per_key_not_the_whole_bucket(
    built: Settings, bucket: FakeBucket
) -> None:
    """Hosted, a page view asks the bucket about the portfolio's own files with `has()` (a
    metadata request): no listing, no download, and the same notes as the local check."""
    hosted = dataclasses.replace(built, raw_bucket="test-bucket")
    local_files = sorted(p for p in built.raw_store.iterdir() if p.is_file())
    for path in local_files:  # another portfolio's files sit there too
        bucket.put("raw/" + path.name, path.read_bytes())
    bucket.put("raw/" + "0" * 64 + ".csv", b"someone else's")
    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        bucket.calls.clear()
        assert file_notes(s, hosted, pid) == file_notes(s, built, pid) == []
        assert bucket.calls and set(bucket.calls) == {"exists"}  # no "list", no "download"
        wanted = {i.raw_path for i in s.scalars(select(Import)) if i.raw_path}
        wanted |= {f"{r.sha256}.csv" for r in s.scalars(select(PriceFile))}
        assert len(bucket.calls) <= len(wanted)  # at most one request per file of the portfolio

        # A file gone from the bucket is named, as locally.
        gone = ms.maya_prices_csv()
        bucket.objects.pop(f"raw/{sha256_hex(gone)}.csv")
        (note,) = file_notes(s, hosted, pid)
        assert note.code == "price_file_missing"
        (built.raw_store / f"{sha256_hex(gone)}.csv").unlink()
        assert [n.code for n in file_notes(s, built, pid)] == ["price_file_missing"]
        bucket.calls.clear()
        file_notes(s, hosted, pid)
        assert set(bucket.calls) == {"exists"}
    db.close()


def test_hosted_notes_for_another_portfolios_only_missing_file(
    built: Settings, bucket: FakeBucket
) -> None:
    """The hosted check gives the local answers when the only recorded file of a held fund's
    Maya prices is another portfolio's and is gone: prices this portfolio holds nothing for are
    "not recorded" here, the file's own note is the other portfolio's."""
    hosted = dataclasses.replace(built, raw_bucket="test-bucket")
    key = f"{sha256_hex(ms.maya_prices_csv())}.csv"
    for path in built.raw_store.iterdir():
        if path.is_file() and path.name != key:
            bucket.put("raw/" + path.name, path.read_bytes())
    (built.raw_store / key).unlink()  # gone locally and (never uploaded) from the bucket
    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        other = Portfolio(name="Other")
        s.add(other)
        s.flush()
        row = s.scalars(select(PriceFile)).one()
        assert [n.code for n in file_notes(s, hosted, pid)] == ["price_file_missing"]
        row.portfolio_id = other.id
        s.flush()
        for settings in (built, hosted):
            assert [n.code for n in file_notes(s, settings, pid)] == ["price_file_not_recorded"]
            assert [n.code for n in file_notes(s, settings, other.id)] == ["price_file_missing"]
        row.portfolio_id = None
        s.flush()
        assert [n.code for n in file_notes(s, hosted, pid)] == ["price_file_missing"]
        assert file_notes(s, hosted, other.id) == []
        s.rollback()
    db.close()


def test_hosted_data_health_remembers_the_import_files_it_found(
    built: Settings, bucket: FakeBucket
) -> None:
    """old#556: after one page view, the portfolio's committed imports' files cost no request (their
    keys are the bytes' hash, and nothing deletes them while the import is listed); a missing one
    is asked about, and named, on every view."""
    from tik.reconcile.raw_audit import raw_audit

    hosted = dataclasses.replace(built, raw_bucket="test-bucket")
    for path in built.raw_store.iterdir():
        if path.is_file():
            bucket.put("raw/" + path.name, path.read_bytes())
    db = open_database(built)
    with db.sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        committed = select(Import).where(Import.status == ImportStatus.COMMITTED)
        keys = {i.raw_path for i in s.scalars(committed) if i.raw_path}
        assert len(keys) > 1
        bucket.calls.clear()
        assert raw_audit(s, hosted, pid) == []
        assert bucket.calls == ["exists"] * len(keys)
        first = file_notes(s, hosted, pid)
        bucket.calls.clear()
        assert raw_audit(s, hosted, pid) == []
        assert file_notes(s, hosted, pid) == first == []
        assert bucket.calls.count("exists") == len(  # only the Maya files are asked about
            {r.sha256 for r in s.scalars(select(PriceFile))}
        )

        lost = sorted(keys)[0]
        bucket.objects.pop("raw/" + lost)  # gone without tik deleting it: still remembered
        assert raw_audit(s, hosted, pid) == []
        from tik.ingest.raw_store import BucketRawStore, forget_found

        forget_found()  # a new instance: it asks again, and keeps asking about the missing one
        for view in range(2):
            bucket.calls.clear()
            missing = raw_audit(s, hosted, pid)
            assert missing and {s.get_one(Import, m.import_id).raw_path for m in missing} == {lost}
            assert bucket.calls == ["exists"] * (len(keys) if view == 0 else 1)

        restored = built.raw_store.joinpath(lost)
        assert BucketRawStore("test-bucket").put(restored.read_bytes(), restored.suffix) == lost
        kept = sorted(keys)[1]
        BucketRawStore("test-bucket").delete(kept)  # tik's own delete forgets it at once
        bucket.calls.clear()
        missing = raw_audit(s, hosted, pid)
        assert missing and {s.get_one(Import, m.import_id).raw_path for m in missing} == {kept}
        assert bucket.calls == ["exists", "exists"]  # the restored file and the deleted one
    db.close()
