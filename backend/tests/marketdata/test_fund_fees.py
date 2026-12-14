"""A fund's fee history from Maya files: parsing, run-length storage, overlaps, backfill."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.models import FundFee, Portfolio, Price, PriceFile
from tik.marketdata import maya
from tik.marketdata.maya import MayaError
from tik.marketdata.price_files import backfill_fund_fees

from ..synthetic import make_synthetic as ms
from .test_maya import file, fund, oid


def line(day: str, mgmt: str = "0.10", trustee: str = "0.05", load: str = "0") -> str:
    return f"07654321,{day},100.50,100.50,{mgmt},1,{trustee},{load}"


def june_july() -> bytes:
    days = [f"{d:02d}.06.2024" for d in (3, 4, 28, 30)] + [f"{d:02d}.07.2024" for d in (1, 2)]
    return file(*[line(d, "0.25" if d.endswith(".07.2024") else "0.10") for d in reversed(days)])


def rows(session: Session) -> list[tuple[date, date, D | None, D | None, D | None]]:
    return [
        (r.date_from, r.date_to, r.mgmt_fee_pct, r.trustee_fee_pct, r.load_pct)
        for r in session.scalars(select(FundFee).order_by(FundFee.date_from))
    ]


def test_parse_reads_fees_as_decimals_and_empty_as_unknown() -> None:
    parsed = maya.parse(file(line("03.06.2024", "0.25", "", "1.5")))
    assert parsed.fees == {date(2024, 6, 3): (D("0.25"), None, D("1.5"))}
    synthetic = maya.parse(ms.maya_prices_csv())
    assert synthetic.fees[ms.MAYA_DAYS[0]] == (D("0.25"), D("0.05"), D("0"))
    for placeholder in ("-", "\u2014", "\u2013", "n/a", "N/A", " - ", "--"):
        parsed = maya.parse(file(line("03.06.2024", placeholder, placeholder, placeholder)))
        assert parsed.fees == {date(2024, 6, 3): (None, None, None)}
        assert parsed.fee_error_line is None


def test_a_fee_that_is_not_a_number_skips_the_fees_not_the_prices(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)
    for bad in ("abc", "-1", "1e2", "0;5"):
        parsed = maya.parse(file(line("04.06.2024"), line("03.06.2024", bad)))
        assert parsed.fees == {} and parsed.fee_error_line == 3
        assert len(parsed.prices) == 2  # the file's prices are still read
    data = file(line("04.06.2024"), line("03.06.2024", "abc"))
    found = maya.preview(session, data, oid(session))
    (warning,) = found.warnings
    assert warning.code == "price_file_fees_skipped"
    assert warning.params == {"security_id": sec.id, "security_name": sec.name, "line": 3}
    maya.commit(session, settings, data, oid(session))
    assert rows(session) == []  # no fees stored
    assert len(session.scalars(select(Price)).all()) == 2  # the prices are
    # Fees stored before stay as they were.
    maya.commit(session, settings, june_july(), oid(session))
    stored = rows(session)
    again = file(line("05.07.2024", "x"), line("02.07.2024", "0.99"))
    maya.commit(session, settings, again, oid(session))
    assert rows(session) == stored


def test_a_blank_cell_is_no_disagreement_and_never_overwrites(
    session: Session, settings: Settings
) -> None:
    fund(session)
    maya.commit(session, settings, june_july(), oid(session))
    stored = rows(session)
    # The same days with the management fee blank, and one trustee cell blank: nothing differs.
    blank = file(line("02.07.2024", "", ""), line("01.07.2024", "", "0.05"), line("30.06.2024", ""))
    maya.preview(session, blank, oid(session))
    maya.commit(session, settings, blank, oid(session))
    assert rows(session) == stored
    # A figure that differs from a stored one still does.
    with pytest.raises(MayaError) as e:
        maya.commit(session, settings, file(line("02.07.2024", "", "0.06")), oid(session))
    assert e.value.reason == "fee_mismatch" and e.value.params["day"] == "2024-07-02"


def test_a_blank_stays_unknown_only_where_nothing_is_stored(
    session: Session, settings: Settings
) -> None:
    fund(session)
    maya.commit(
        session,
        settings,
        file(line("04.06.2024", "", "0.05"), line("03.06.2024", "", "0.05")),
        oid(session),
    )
    assert rows(session) == [(date(2024, 6, 3), date(2024, 6, 4), None, D("0.05"), D("0"))]
    # A later file fills the unknown management fee on an overlapping day; the blank neighbour
    # day is not filled from it.
    newer = file(line("06.06.2024", "0.2", "0.05"), line("04.06.2024", "0.2", "0.05"),
                 line("03.06.2024", "", "0.05"))  # fmt: skip
    maya.commit(session, settings, newer, oid(session))
    assert rows(session) == [
        (date(2024, 6, 3), date(2024, 6, 3), None, D("0.05"), D("0")),
        (date(2024, 6, 4), date(2024, 6, 6), D("0.2"), D("0.05"), D("0")),
    ]
    # Days only the new file covers, blank, stay unknown.
    maya.commit(session, settings, file(line("10.06.2024", "", "")), oid(session))
    assert rows(session)[-1] == (date(2024, 6, 10), date(2024, 6, 10), None, None, D("0"))


def test_a_fee_change_starts_a_new_run(session: Session, settings: Settings) -> None:
    fund(session)
    maya.commit(session, settings, june_july(), oid(session))
    assert rows(session) == [
        (date(2024, 6, 3), date(2024, 6, 30), D("0.10"), D("0.05"), D("0")),
        (date(2024, 7, 1), date(2024, 7, 2), D("0.25"), D("0.05"), D("0")),
    ]


def test_unknown_to_value_is_a_change(session: Session, settings: Settings) -> None:
    fund(session)
    data = file(line("05.06.2024", "0.2", ""), line("04.06.2024", "0.2", ""), line("03.06.2024"))
    maya.commit(session, settings, data, oid(session))
    assert rows(session) == [
        (date(2024, 6, 3), date(2024, 6, 3), D("0.1"), D("0.05"), D("0")),
        (date(2024, 6, 4), date(2024, 6, 5), D("0.2"), None, D("0")),
    ]


def test_preview_writes_nothing(session: Session) -> None:
    fund(session)
    maya.preview(session, june_july(), oid(session))
    assert rows(session) == []


def test_overlapping_files_that_agree_extend_and_fill(session: Session, settings: Settings) -> None:
    fund(session)
    maya.commit(session, settings, june_july(), oid(session))
    maya.commit(session, settings, june_july(), oid(session))  # again: nothing changes
    assert len(rows(session)) == 2
    newer = file(line("04.07.2024", "0.25"), line("02.07.2024", "0.25"))
    maya.commit(session, settings, newer, oid(session))
    assert rows(session)[1][:2] == (date(2024, 7, 1), date(2024, 7, 4))
    older = file(line("04.06.2024"), line("03.05.2024"))
    maya.commit(session, settings, older, oid(session))
    assert [r[:2] for r in rows(session)] == [
        (date(2024, 5, 3), date(2024, 6, 30)),  # the older file's run overlaps the first
        (date(2024, 7, 1), date(2024, 7, 4)),
    ]


def test_a_disagreeing_file_fails_and_stores_nothing(session: Session, settings: Settings) -> None:
    sec = fund(session)
    maya.commit(session, settings, june_july(), oid(session))
    before = rows(session)
    prices = session.scalars(select(Price)).all()
    bad = file(line("04.07.2024", "0.25"), line("02.07.2024", "0.30"))  # 02/07 disagrees
    with pytest.raises(MayaError) as e:
        maya.commit(session, settings, bad, oid(session))
    assert e.value.reason == "fee_mismatch"
    assert e.value.params == {"security_id": sec.id, "name": sec.name, "day": "2024-07-02"}
    assert rows(session) == before and session.scalars(select(Price)).all() == prices
    with pytest.raises(MayaError):  # the preview refuses it too
        maya.preview(session, bad, oid(session))


def test_backfill_is_idempotent_and_skips_what_it_cannot_use(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)
    pid = oid(session)
    maya.commit(session, settings, june_july(), pid)
    expected = rows(session)
    session.execute(delete(FundFee))
    assert backfill_fund_fees(session, settings) == 2
    assert rows(session) == expected
    assert backfill_fund_fees(session, settings) == 0
    # A record whose raw file is gone, or whose fund changed number, is skipped.
    stamp = session.scalars(select(PriceFile.committed_at)).first()
    assert stamp is not None
    session.add(
        PriceFile(sha256="0" * 64, portfolio_id=None, security_id=sec.id, committed_at=stamp)
    )
    session.flush()
    assert backfill_fund_fees(session, settings) == 0
    sec.tase_number = "1234"
    session.execute(delete(FundFee))
    assert backfill_fund_fees(session, settings) == 0
    assert rows(session) == []


def test_backfill_skips_a_file_whose_fees_disagree(session: Session, settings: Settings) -> None:
    sec = fund(session)
    pid = oid(session)
    maya.commit(session, settings, june_july(), pid)
    other = file(line("02.07.2024", "0.30"))
    from tik.ingest.raw_store import LocalRawStore, sha256_hex

    LocalRawStore(settings.raw_store).put(other, ".csv")
    maya.record_price_file(session, sha256_hex(other), None, sec.id)
    before = rows(session)
    assert backfill_fund_fees(session, settings) == 0
    assert rows(session) == before
    assert isinstance(session.get(Portfolio, pid), Portfolio)
