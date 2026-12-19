"""The currency exposure on Allocation, against hand-computed values (invented figures). See
docs/plan/10-analytics.md ("Allocation")."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics.allocation import Allocation, CurrencySlice, Holding, currency_exposure
from tik.db.enums import PriceUnit, SecurityKind, TrackDataset
from tik.db.models import (
    FundExposure,
    FundMetadata,
    PensionTrack,
    PensionTrackMonth,
    Security,
)
from tik.marketdata import fund_catalog
from tik.marketdata.fund_catalog import FundEntry

DAY = date(2025, 6, 30)
PENSION = {5: 77}  # account 5 is linked to track 77
BALANCES = {5}


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> dict[str, FundEntry]:
    entries: dict[str, FundEntry] = {}
    monkeypatch.setattr(fund_catalog, "lookup", lambda n: entries.get(n.lstrip("0")))
    monkeypatch.setattr(fund_catalog, "as_of", lambda: {"mutual_fund": date(2026, 11, 20),
                                                        "etf": date(2026, 11, 21)})  # fmt: skip
    return entries


def sec(session: Session, number: str, kind: SecurityKind = SecurityKind.ETF,
        currency: str = "ILS") -> int:  # fmt: skip
    s = Security(tase_number=number, name=f"S{number}", currency=currency,
                 price_unit=PriceUnit.MAJOR, kind=kind)  # fmt: skip
    session.add(s)
    session.flush()
    return s.id


def manual(session: Session, sid: int, fx: str) -> None:
    session.add(FundMetadata(security_id=sid, fx_exposure_pct=D(fx)))
    session.flush()


def track(session: Session, months: dict[date, tuple[str | None, str | None]]) -> None:
    """Track 77 with (fx exposure, total assets) per month."""
    session.add(PensionTrack(track_id=77, dataset=TrackDataset.PENSIA, name="T"))
    session.flush()
    for month, (fx, assets) in months.items():
        session.add(PensionTrackMonth(
            track_id=77, month=month,
            fx_exposure_m=None if fx is None else D(fx),
            total_assets_m=None if assets is None else D(assets)))  # fmt: skip
    session.flush()


def run(session: Session, holdings: list[Holding]) -> tuple[Allocation, dict[str, CurrencySlice]]:
    found = Allocation(DAY, "ILS", holdings)
    out = currency_exposure(found, session, BALANCES, tracks=PENSION)
    assert sum((x.value for x in out), D(0)) == found.exposure  # exactly
    assert len({x.key for x in out}) == len(out)
    return found, {x.key: x for x in out}


def test_cash_and_non_fund_securities_count_in_their_own_currency(session: Session) -> None:
    usd_share = sec(session, "1", SecurityKind.STOCK, "USD")
    ils_bond = sec(session, "2", SecurityKind.BOND)
    _, got = run(session, [
        Holding(1, None, "USD", D(100)), Holding(1, None, "ILS", D(50)),
        Holding(1, usd_share, "USD", D(300)), Holding(1, ils_bond, "ILS", D(10)),
    ])  # fmt: skip
    assert {k: x.value for k, x in got.items()} == {"USD": D(400), "ILS": D(60)}
    assert not any(x.estimated for x in got.values())


def test_a_fund_by_a_manual_funder_or_band_figure(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    by_hand = sec(session, "10")
    by_funder = sec(session, "11", SecurityKind.MUTUAL_FUND)
    by_band = sec(session, "12", SecurityKind.MUTUAL_FUND)
    manual(session, by_hand, "25")
    session.add(FundExposure(security_id=by_funder, date=DAY, fx_exposure_pct=D("60")))
    catalog["12"] = FundEntry(number="12", kind="mutual_fund", fx_band="C")  # 40
    session.flush()
    _, got = run(session, [Holding(1, by_hand, "ILS", D(1000)),
                           Holding(1, by_funder, "ILS", D(500)),
                           Holding(1, by_band, "ILS", D(100))])  # fmt: skip
    assert got["foreign"].value == D(250) + D(300) + D(40)
    assert got["ILS"].value == D(750) + D(200) + D(60)
    assert got["foreign"].estimated and got["ILS"].estimated  # the band part


def test_firm_figures_are_not_estimated(session: Session) -> None:
    fund = sec(session, "10")
    manual(session, fund, "25")
    _, got = run(session, [Holding(1, fund, "ILS", D(1000))])
    assert not got["foreign"].estimated and not got["ILS"].estimated


def test_a_fund_with_no_figure(session: Session, catalog: dict[str, FundEntry]) -> None:
    shekel = sec(session, "20")
    dollar = sec(session, "21", currency="USD")
    _, got = run(session, [Holding(1, shekel, "ILS", D(100)), Holding(1, dollar, "USD", D(40))])
    assert got["unknown"].value == D(100) and not got["unknown"].estimated
    assert got["foreign"].value == D(40) and not got["foreign"].estimated
    assert "ILS" not in got and "USD" not in got
    assert list(got) == ["foreign", "unknown"]  # unknown last


def test_a_figure_above_100_puts_the_excess_on_a_leverage_line(session: Session) -> None:
    fund = sec(session, "30")
    manual(session, fund, "120")
    other = sec(session, "31")
    manual(session, other, "10")
    _, got = run(session, [Holding(1, fund, "ILS", D(1000)), Holding(1, other, "ILS", D(3000))])
    assert got["foreign"].value == D(1200) + D(300)
    assert got["ILS"].value == D(2700)  # no shekels from the leveraged fund
    assert got["leverage"].value == D(-200)
    assert list(got) == ["ILS", "foreign", "leverage"]


def test_a_negative_figure_counts_as_no_foreign_currency(session: Session) -> None:
    fund = sec(session, "40")
    manual(session, fund, "-15")
    _, got = run(session, [Holding(1, fund, "ILS", D(1000))])
    assert list(got) == ["ILS"] and got["ILS"].value == D(1000)


def test_slices_are_largest_first_with_unknown_then_leverage_last(session: Session) -> None:
    lev = sec(session, "50")
    manual(session, lev, "150")
    unknown = sec(session, "51")
    _, got = run(session, [
        Holding(1, lev, "ILS", D(100)), Holding(1, unknown, "ILS", D(900)),
        Holding(1, None, "USD", D(20)), Holding(1, None, "EUR", D(30)),
    ])  # fmt: skip
    assert list(got) == ["foreign", "EUR", "USD", "unknown", "leverage"]
    assert got["foreign"].value == D(150)


def test_a_loan_is_left_out(session: Session) -> None:
    found, got = run(session, [Holding(1, None, "USD", D(100)), Holding(2, None, "USD", D(-40))])
    assert found.exposure == D(100)
    assert {k: x.value for k, x in got.items()} == {"USD": D(100)}


def test_a_pension_balance_by_its_tracks_exposure(session: Session) -> None:
    track(session, {
        date(2025, 5, 1): ("30", "100"),      # the latest with both on or before the day
        date(2025, 6, 1): ("99", None),       # no assets: skipped
        date(2025, 7, 1): ("90", "100"),      # after the day: not used while one is before
    })  # fmt: skip
    _, got = run(session, [Holding(5, None, "ILS", D(1000))])
    assert got["foreign"].value == D(300) and got["ILS"].value == D(700)
    assert got["foreign"].estimated and got["ILS"].estimated


def test_a_pension_balance_takes_the_earliest_month_after_when_none_is_before(
    session: Session,
) -> None:
    track(session, {date(2025, 9, 1): ("50", "200"), date(2025, 8, 1): ("20", "100")})
    _, got = run(session, [Holding(5, None, "ILS", D(1000))])
    assert got["foreign"].value == D(200)


def test_a_pension_balance_without_track_fx_data_is_unknown(session: Session) -> None:
    _, got = run(session, [Holding(5, None, "ILS", D(1000))])  # no track rows at all
    assert list(got) == ["unknown"] and not got["unknown"].estimated
    track(session, {date(2025, 5, 1): (None, "100"), date(2025, 6, 1): ("5", "0")})
    _, got = run(session, [Holding(5, None, "ILS", D(1000))])
    assert list(got) == ["unknown"]
    unlinked = Allocation(DAY, "ILS", [Holding(5, None, "ILS", D(10))])
    assert currency_exposure(unlinked, session, BALANCES, tracks={5: None}) == [
        CurrencySlice("unknown", D(10), False)
    ]


def test_a_pension_balance_above_100_has_a_leverage_line(session: Session) -> None:
    track(session, {date(2025, 6, 1): ("110", "100")})
    _, got = run(session, [Holding(5, None, "ILS", D("1000"))])
    assert got["foreign"].value == D(1100) and got["leverage"].value == D(-100)
    assert "ILS" not in got


def test_cash_outside_a_fund_balance_account_is_its_currency(session: Session) -> None:
    track(session, {date(2025, 6, 1): ("50", "100")})
    _, got = run(session, [Holding(6, None, "ILS", D(100))])  # account 6 is no balance
    assert list(got) == ["ILS"]


def test_a_repeating_track_ratio_still_adds_up_exactly(session: Session) -> None:
    track(session, {date(2025, 6, 1): ("1", "3")})  # 33.333...%
    _, got = run(session, [Holding(5, None, "ILS", D("812261.66")), Holding(1, None, "ILS", D(1))])
    assert got["foreign"].value == D("270753.886666666667")  # at the Money scale
    assert got["foreign"].value + got["ILS"].value == D("812262.66")


def test_a_firm_and_an_estimated_part_that_cancel_leave_no_line(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    long_fund, short_fund = sec(session, "11"), sec(session, "12", SecurityKind.MUTUAL_FUND)
    manual(session, long_fund, "40")  # firm
    catalog["12"] = FundEntry(number="12", kind="mutual_fund", fx_band="C")  # 40, estimated
    session.flush()
    found = Allocation(DAY, "ILS", [Holding(1, long_fund, "ILS", D(100)),
                                    Holding(1, short_fund, "ILS", D(-100))])  # fmt: skip
    out = currency_exposure(found, session, BALANCES, tracks=PENSION)
    assert out == []


def test_a_short_fund_above_100_has_a_positive_leverage_line(session: Session) -> None:
    fund = sec(session, "13")
    manual(session, fund, "120")
    _, got = run(session, [Holding(1, fund, "ILS", D(-1000))])
    assert got["foreign"].value == D(-1200) and got["leverage"].value == D(200)
