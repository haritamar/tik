"""Merging two securities that are one fund: fees, exposure days and Maya files move with them,
figures entered by hand fill the ones the survivor lacks, and a Yahoo fee's log row doesn't outlive
its security."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import FeeSource, FetchStatus, KindSource, PriceUnit, SecurityKind
from tik.db.models import (
    FundExposure,
    FundFee,
    FundMetadata,
    MarketdataFetch,
    PriceFile,
    Security,
)
from tik.ingest.claims import merged_kind
from tik.ingest.merge_securities import merge_security
from tik.marketdata.kinds import reclassify_all
from tik.marketdata.yahoo_ter import MARK

DAY = date(2025, 6, 10)


def pair(session: Session) -> tuple[Security, Security]:
    out = []
    for i in (1, 2):
        s = Security(name=f"Fund {i}", symbol=f"F{i}", currency="USD", price_unit=PriceUnit.MAJOR,
                     kind=SecurityKind.ETF)  # fmt: skip
        session.add(s)
        out.append(s)
    session.flush()
    return out[0], out[1]


def fee(session: Session, s: Security, pct: str, source: FeeSource = FeeSource.YAHOO) -> None:
    session.add(FundFee(security_id=s.id, date_from=DAY, date_to=DAY, source=source,
                        mgmt_fee_pct=D(pct)))  # fmt: skip
    session.add(
        MarketdataFetch(
            source=MARK,
            key=f"VUSD.L|{s.id}",
            range_from=DAY,
            range_to=DAY,
            rows_received=1,
            status=FetchStatus.OK,
            fetched_at=datetime.now(UTC),
        )
    )
    session.flush()


def fees(session: Session) -> list[tuple[int, FeeSource, D | None]]:
    return [(f.security_id, f.source, f.mgmt_fee_pct) for f in session.scalars(select(FundFee))]


def marks(session: Session) -> list[str]:
    return sorted(
        session.scalars(select(MarketdataFetch.key).where(MarketdataFetch.source == MARK))
    )


def test_both_have_fees_the_survivors_stay_and_the_others_go(session: Session) -> None:
    keep, dupe = pair(session)
    fee(session, keep, "0.07")
    fee(session, dupe, "0.09")
    fee(session, dupe, "0.5", FeeSource.MAYA_FILE)  # a source the survivor lacks moves
    merge_security(session, dupe, keep)
    got = sorted(fees(session), key=lambda t: t[1].value)
    assert got == [(keep.id, FeeSource.MAYA_FILE, D("0.5")), (keep.id, FeeSource.YAHOO, D("0.07"))]
    assert marks(session) == [f"VUSD.L|{keep.id}"]


def test_only_the_duplicate_has_fees_they_move_with_their_log_row(session: Session) -> None:
    keep, dupe = pair(session)
    fee(session, dupe, "0.09")
    old = dupe.id
    merge_security(session, dupe, keep)
    assert fees(session) == [(keep.id, FeeSource.YAHOO, D("0.09"))]
    assert marks(session) == [f"VUSD.L|{keep.id}"]
    assert old not in {s.id for s in session.scalars(select(Security))}


def test_exposure_days_and_price_files_move_and_the_survivors_win(session: Session) -> None:
    keep, dupe = pair(session)
    for s, pct, day in ((keep, "50", 10), (dupe, "60", 10), (dupe, "70", 11)):
        session.add(FundExposure(security_id=s.id, date=date(2025, 6, day),
                                 equity_exposure_pct=D(pct)))  # fmt: skip
    session.add(
        PriceFile(
            sha256="a" * 64, portfolio_id=None, security_id=dupe.id, committed_at=datetime.now(UTC)
        )
    )
    session.flush()
    merge_security(session, dupe, keep)
    assert {(e.security_id, e.date.day, e.equity_exposure_pct)
            for e in session.scalars(select(FundExposure))} == {
        (keep.id, 10, D("50")), (keep.id, 11, D("70"))}  # fmt: skip
    assert [p.security_id for p in session.scalars(select(PriceFile))] == [keep.id]


def test_a_fee_entered_by_hand_is_never_lost(session: Session) -> None:
    keep, dupe = pair(session)
    session.add(FundMetadata(security_id=dupe.id, ter_pct=D("0.3"), is_manual=True))
    session.add(FundMetadata(security_id=keep.id, equity_exposure_pct=D(100), is_manual=True))
    session.flush()
    merge_security(session, dupe, keep)
    [row] = session.scalars(select(FundMetadata))
    assert (row.security_id, row.ter_pct, row.equity_exposure_pct) == (keep.id, D("0.3"), D(100))


def test_the_survivors_own_hand_fee_wins_and_a_fetched_row_gives_way(session: Session) -> None:
    keep, dupe = pair(session)
    session.add(FundMetadata(security_id=dupe.id, ter_pct=D("0.3"), is_manual=True))
    session.add(FundMetadata(security_id=keep.id, ter_pct=D("0.4"), is_manual=True))
    session.flush()
    merge_security(session, dupe, keep)
    [row] = session.scalars(select(FundMetadata))
    assert row.ter_pct == D("0.4")
    other, gone = pair(session)
    session.add(FundMetadata(security_id=gone.id, ter_pct=D("0.3"), is_manual=True))
    session.add(FundMetadata(security_id=other.id, equity_exposure_pct=D(5), is_manual=False))
    session.flush()
    merge_security(session, gone, other)
    kept = session.get(FundMetadata, other.id)
    assert kept is not None and kept.ter_pct == D("0.3") and kept.is_manual


def merged(session: Session, mine: dict[str, object], theirs: dict[str, object]) -> FundMetadata:
    """The one row left after merging a security with `theirs` into one with `mine`."""
    keep, dupe = pair(session)
    session.add(FundMetadata(security_id=keep.id, **{"is_manual": True, **mine}))
    session.add(FundMetadata(security_id=dupe.id, **{"is_manual": True, **theirs}))
    session.flush()
    merge_security(session, dupe, keep)
    session.expire_all()
    [row] = session.scalars(select(FundMetadata))
    assert row.security_id == keep.id
    return row


MINE = {"as_of": date(2025, 1, 1), "source": "a", "source_url": "https://example.com/a"}
THEIRS = {"as_of": date(2025, 2, 2), "source": "b", "source_url": "https://example.com/b"}


def label(row: FundMetadata) -> dict[str, object]:
    return {"as_of": row.as_of, "source": row.source, "source_url": row.source_url}


def test_exposures_entered_by_hand_fill_the_survivors_empty_ones(session: Session) -> None:
    row = merged(
        session,
        {"ter_pct": D("0.4"), **MINE},
        {"ter_pct": D("0.3"), "equity_exposure_pct": D(60), "fx_exposure_pct": D(80), **THEIRS},
    )
    assert (row.ter_pct, row.equity_exposure_pct, row.fx_exposure_pct) == (D("0.4"), D(60), D(80))
    assert label(row) == MINE  # the survivor's fee keeps its own date and link


def test_the_survivors_own_exposure_wins_also_when_it_is_zero(session: Session) -> None:
    row = merged(
        session,
        {"equity_exposure_pct": D(0), **MINE},
        {"equity_exposure_pct": D(60), "fx_exposure_pct": D(80), **THEIRS},
    )
    assert (row.ter_pct, row.equity_exposure_pct, row.fx_exposure_pct) == (None, D(0), D(80))
    assert label(row) == MINE


def test_a_manual_bond_figure_fills_the_survivors_empty_one_and_its_own_wins(
    session: Session,
) -> None:
    """#280: as the other manual figures (old#407)."""
    row = merged(session, {"ter_pct": D("0.4"), **MINE}, {"bond_exposure_pct": D(70), **THEIRS})
    assert (row.ter_pct, row.bond_exposure_pct) == (D("0.4"), D(70)) and label(row) == MINE
    session.query(FundMetadata).delete()
    row = merged(session, {"bond_exposure_pct": D(0), **MINE}, {"bond_exposure_pct": D(70)})
    assert row.bond_exposure_pct == D(0) and label(row) == MINE


def test_a_bond_figure_alone_keeps_the_survivors_date_and_link(session: Session) -> None:
    """A survivor whose entry is only a bond figure is not empty: its date and link stay."""
    row = merged(session, {"bond_exposure_pct": D(70), **MINE}, {"equity_exposure_pct": D(30),
                                                                 **THEIRS})  # fmt: skip
    assert (row.equity_exposure_pct, row.bond_exposure_pct) == (D(30), D(70))
    assert label(row) == MINE


def test_a_fee_moves_with_its_date_and_link(session: Session) -> None:
    row = merged(session, {"equity_exposure_pct": D(100), **MINE}, {"ter_pct": D("0.3"), **THEIRS})
    assert (row.ter_pct, row.equity_exposure_pct) == (D("0.3"), D(100))
    assert label(row) == THEIRS


def test_a_fee_without_a_date_and_link_takes_none_from_the_survivor(session: Session) -> None:
    row = merged(session, {"equity_exposure_pct": D(100), **MINE}, {"ter_pct": D(0)})
    assert row.ter_pct == D(0)
    assert label(row) == dict.fromkeys(MINE)


def test_a_fee_in_the_older_column_is_not_mixed_with_the_others(session: Session) -> None:
    row = merged(session, {"mgmt_fee_pct": D("0.4"), **MINE}, {"ter_pct": D("0.3"), **THEIRS})
    assert (row.ter_pct, row.mgmt_fee_pct) == (None, D("0.4"))
    assert label(row) == MINE


def test_a_fee_in_the_older_column_moves_too(session: Session) -> None:
    row = merged(
        session, {"equity_exposure_pct": D(100), **MINE}, {"mgmt_fee_pct": D("0.3"), **THEIRS}
    )
    assert (row.ter_pct, row.mgmt_fee_pct) == (None, D("0.3"))
    assert label(row) == THEIRS


def test_an_entry_with_no_figure_takes_the_exposures_with_their_date(session: Session) -> None:
    row = merged(session, MINE, {"equity_exposure_pct": D(60), **THEIRS})
    assert row.equity_exposure_pct == D(60)
    assert label(row) == THEIRS


def test_exposures_entered_by_hand_replace_a_fetched_row_but_not_the_reverse(
    session: Session,
) -> None:
    hand = {"equity_exposure_pct": D(60), **THEIRS}
    fetched = {"ter_pct": D("0.4"), "fx_exposure_pct": D(5), "is_manual": False, **MINE}
    row = merged(session, fetched, hand)
    assert (row.is_manual, row.ter_pct, row.equity_exposure_pct) == (True, None, D(60))
    session.delete(row)
    row = merged(session, hand, fetched)
    assert (row.is_manual, row.ter_pct, row.fx_exposure_pct) == (True, None, None)
    assert label(row) == THEIRS


def test_a_found_ticker_moves_to_the_survivor_that_lacks_one(session: Session) -> None:
    keep, dupe = pair(session)
    dupe.found_ticker = "VUSD.L"
    merge_security(session, dupe, keep)
    assert keep.found_ticker == "VUSD.L"


def test_a_no_ticker_answer_moves_to_the_survivor(session: Session) -> None:
    keep, dupe = pair(session)
    dupe.no_ticker = True
    merge_security(session, dupe, keep)
    assert keep.no_ticker is True


def test_a_no_ticker_answer_is_dropped_when_the_survivor_gets_a_ticker(session: Session) -> None:
    keep, dupe = pair(session)
    keep.no_ticker = True
    dupe.ticker = "VOO"
    merge_security(session, dupe, keep)
    assert keep.ticker == "VOO" and keep.no_ticker is False


def test_a_bond_that_was_looked_up_stays_one(session: Session) -> None:
    keep, dupe = pair(session)
    dupe.found_bond, dupe.cusip = True, "912797ZZ9"
    merge_security(session, dupe, keep)
    assert (keep.found_bond, keep.cusip) == (True, "912797ZZ9")


@pytest.mark.parametrize("currency", ["USD", None])
@pytest.mark.parametrize("found", [True, False])
def test_a_merge_gives_the_kind_it_says_also_of_a_corrected_bond(
    session: Session, found: bool, currency: str | None
) -> None:
    """#494: the survivor keeps its kind, and the kind rule doesn't change it afterwards."""
    keep, dupe = pair(session)
    keep.tase_number, keep.currency = "12345678", currency
    if found:
        keep.found_bond, keep.kind, keep.kind_source = True, SecurityKind.BOND, KindSource.CATALOG
    dupe.found_bond = True
    dupe.kind, dupe.kind_source = SecurityKind.STOCK, KindSource.MANUAL
    said = merged_kind(keep, dupe)
    merge_security(session, dupe, keep)
    assert not reclassify_all(session)
    assert keep.kind is said is (SecurityKind.BOND if found else SecurityKind.ETF)


def test_a_bond_that_was_confirmed_stays_one(session: Session) -> None:
    keep, dupe = pair(session)
    dupe.found_bond = True
    dupe.kind, dupe.kind_source = SecurityKind.BOND, KindSource.MANUAL
    merge_security(session, dupe, keep)
    reclassify_all(session)
    assert keep.kind is SecurityKind.BOND
