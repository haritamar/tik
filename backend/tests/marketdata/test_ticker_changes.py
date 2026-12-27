"""A default ticker that changes by itself (#275): a report names a listing that outranks a found
ticker, or the catalog has a new symbol. The closes and splits of the two are never mixed."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import FetchStatus, PriceSource, PriceUnit, SecurityKind, SplitSource
from tik.db.models import MarketdataFetch, Price, Security, SecuritySplit
from tik.ingest.merge_securities import merge_security
from tik.marketdata import catalog, edit, prices
from tik.marketdata.edit import set_ticker
from tik.marketdata.refresh import History, Quotes, RefreshReport, refresh_prices

from .test_prices import holding, no_page, security

REPORT_DAY = date(2025, 3, 6)
# First needed ten days before the report; the old ticker's closes are from all of it.
OLD_DAYS = [date(2025, 2, 25), date(2025, 3, 3), date(2025, 3, 5)]
TODAY = date(2025, 3, 7)
BOND = "1000001"


class Yahoo:
    """Closes per symbol, in the range asked for; an exception is raised."""

    def __init__(self, **symbols: Quotes | Exception) -> None:
        self.symbols = {k.replace("_", "."): v for k, v in symbols.items()}
        self.calls: list[tuple[str, date]] = []

    def __call__(self, symbol: str, start: date, end: date) -> Quotes:
        self.calls.append((symbol, start))
        found = self.symbols[symbol]
        if isinstance(found, Exception):
            raise found
        days = {d: c for d, c in found.closes.items() if start <= d <= end}
        return Quotes(days, found.currency, found.splits, found.splits_known, found.unfinished)


def closes(price: str, days: list[date], currency: str = "USD", **kw: object) -> Quotes:
    return Quotes({d: D(price) for d in days}, currency, **kw)  # type: ignore[arg-type]


OLD = closes("100", OLD_DAYS, splits={date(2024, 5, 1): D(2)})
NEW = closes("101", [*OLD_DAYS, TODAY])


def found(session: Session) -> Security:
    """A foreign fund priced by a found ticker for a while."""
    fund = security(tase_number=None, symbol="F", name="Fund", currency="USD",
                    price_unit=PriceUnit.MAJOR, found_ticker="OLD.L")  # fmt: skip
    holding(session, fund, REPORT_DAY, "100").price_unit = PriceUnit.MAJOR
    assert not refresh(session, Yahoo(OLD_L=OLD), REPORT_DAY).failed
    assert stored(session, fund) == dict.fromkeys(OLD_DAYS, D(100))
    assert fund.priced_ticker == "OLD.L"
    return fund


def refresh(session: Session, history: History, today: date = TODAY) -> RefreshReport:
    report = RefreshReport()
    refresh_prices(session, history, today, report, no_page)
    session.flush()
    return report


def stored(session: Session, s: Security) -> dict[date, D]:
    rows = session.scalars(select(Price).where(Price.security_id == s.id).order_by(Price.date))
    return {p.date: p.close for p in rows}


def split_days(session: Session, s: Security) -> list[date]:
    of = SecuritySplit.security_id == s.id
    return list(session.scalars(select(SecuritySplit.date).where(of).order_by(SecuritySplit.date)))


def codes(report: RefreshReport) -> list[str]:
    return [note.code for _, _, note in report.results]


def test_a_report_outranks_a_found_ticker(session: Session) -> None:
    fund = found(session)
    assert split_days(session, fund) == [date(2024, 5, 1)]
    mine = SecuritySplit(security_id=fund.id, date=date(2023, 1, 2), ratio=D(3),
                         source=SplitSource.MANUAL)  # fmt: skip
    session.add(mine)
    session.add(Price(security_id=fund.id, date=date(2025, 2, 26), source=PriceSource.MANUAL,
                      close=D(99), currency="USD", unit=PriceUnit.MAJOR))  # fmt: skip
    fund.name = "NEWX LN"
    yahoo = Yahoo(NEWX_L=NEW)
    report = refresh(session, yahoo)
    assert not report.failed
    assert yahoo.calls == [("NEWX.L", date(2025, 2, 24))]  # all of it, not only the days since
    # Every fetched close is the new symbol's; the portfolio's own price and split stay.
    expected = dict.fromkeys([*OLD_DAYS, TODAY], D(101)) | {date(2025, 2, 26): D(99)}
    assert stored(session, fund) == expected
    assert split_days(session, fund) == [mine.date]
    assert fund.priced_ticker == "NEWX.L"
    assert codes(report) == ["ticker_changed", "prices_new"]
    # The next refresh only adds to them.
    assert codes(refresh(session, yahoo)) == ["prices_new"]
    assert yahoo.calls[-1] == ("NEWX.L", TODAY)


def test_a_split_both_symbols_list_stays(session: Session) -> None:
    fund = found(session)
    fund.name = "NEWX LN"
    listed = {date(2024, 5, 1): D(4)}
    report = refresh(session, Yahoo(NEWX_L=closes("101", OLD_DAYS, splits=listed)))
    assert codes(report) == ["ticker_changed", "prices_new"]
    [split] = session.scalars(select(SecuritySplit)).all()
    assert (split.date, split.ratio) == (date(2024, 5, 1), D(4))


@pytest.mark.parametrize(
    "answer",
    [TimeoutError("timed out"), Quotes({}, "USD"), closes("250", OLD_DAYS)],
    ids=["no answer", "no prices", "refused by the report"],
)
def test_the_old_closes_stay_until_the_new_symbols_are_accepted(
    session: Session, answer: Quotes | Exception
) -> None:
    fund = found(session)
    fund.name = "NEWX LN"
    refresh(session, Yahoo(NEWX_L=answer))
    assert stored(session, fund) == dict.fromkeys(OLD_DAYS, D(100))
    assert split_days(session, fund) == [date(2024, 5, 1)]
    assert fund.priced_ticker == "OLD.L"
    refresh(session, Yahoo(NEWX_L=NEW))
    assert set(stored(session, fund).values()) == {D(101)}


def test_typing_the_new_symbol_drops_the_old_closes(session: Session) -> None:
    fund = found(session)
    fund.name = "NEWX LN"  # already the symbol in use, but the closes are the old one's
    set_ticker(session, fund, "NEWX.L")
    assert stored(session, fund) == {} and split_days(session, fund) == []
    assert fund.priced_ticker is None


def test_typing_the_old_symbol_keeps_its_closes(session: Session) -> None:
    fund = found(session)
    fund.name = "NEWX LN"
    set_ticker(session, fund, "OLD.L")
    assert stored(session, fund) == dict.fromkeys(OLD_DAYS, D(100))


def catalog_has(monkeypatch: pytest.MonkeyPatch, ticker: str) -> None:
    monkeypatch.setattr(prices, "catalog", lambda: {BOND: ticker})
    monkeypatch.setattr(edit, "catalog", lambda: {BOND: ticker})
    monkeypatch.setattr(catalog, "_lists", lambda: {BOND: catalog.BOND})


def latest(day: date, price: str, **kw: object) -> Quotes:
    """Yahoo for a bond: one day, and no split list."""
    return closes(price, [day], "ILA", splits_known=False, **kw)


@pytest.fixture
def bond(session: Session, monkeypatch: pytest.MonkeyPatch) -> Security:
    """A bond with a close from each of two refreshes: Yahoo has only its latest day."""
    catalog_has(monkeypatch, "BND.TA")
    s = security(tase_number=BOND, kind=SecurityKind.BOND)
    holding(session, s, REPORT_DAY, "10000")
    for day in OLD_DAYS[1:]:
        assert not refresh(session, Yahoo(BND_TA=latest(day, "10000")), day).failed
    assert list(stored(session, s)) == OLD_DAYS[1:]
    return s


def test_a_bond_whose_symbol_stays_keeps_its_closes(session: Session, bond: Security) -> None:
    refresh(session, Yahoo(BND_TA=latest(TODAY, "10010")))
    assert list(stored(session, bond)) == [*OLD_DAYS[1:], TODAY]


def test_a_rebuilt_catalog_has_a_new_symbol(
    session: Session, bond: Security, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_has(monkeypatch, "BND2.TA")
    # During trading there is nothing to keep yet, so the old closes stay: for both, also when
    # they are from before tik recorded their ticker.
    trading = Yahoo(BND2_TA=latest(TODAY, "10010", unfinished=TODAY))
    for known in ("BND.TA", None):
        bond.priced_ticker = known
        report = refresh(session, trading)
        assert not report.failed and codes(report) == ["prices_new", "funder_no_bond"]
        assert list(stored(session, bond)) == OLD_DAYS[1:]
    report = refresh(session, Yahoo(BND2_TA=latest(TODAY, "10010")))
    assert codes(report) == ["ticker_changed", "prices_new", "funder_no_bond"]
    assert stored(session, bond) == {TODAY: D(10010)}


@pytest.mark.parametrize("recorded", [True, False])
def test_a_unit_change_is_about_the_ticker_that_brought_the_closes(
    session: Session, bond: Security, monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    """The new default ticker gave nothing yet: it has no unit to reset, and the closes stay."""
    if not recorded:
        bond.priced_ticker = None
    in_shekels = closes("100", [TODAY], "ILS", splits_known=False)
    assert refresh(session, Yahoo(BND_TA=in_shekels)).failed
    assert edit.needs_reset(bond, "BND.TA")
    catalog_has(monkeypatch, "BND2.TA")
    assert refresh(session, Yahoo(BND2_TA=TimeoutError("timed out"))).failed
    assert not edit.needs_reset(bond, "BND2.TA")
    set_ticker(session, bond, None)
    set_ticker(session, bond, "BND.TA")  # back to the old one: its closes, still to reset
    assert list(stored(session, bond)) == OLD_DAYS[1:]
    assert edit.needs_reset(bond, "BND.TA")
    set_ticker(session, bond, "BND.TA")
    assert stored(session, bond) == {} and not bond.unit_changed


def test_closes_from_before_their_ticker_was_recorded(session: Session) -> None:
    """Judged by the fetch log: the new symbol was asked for, but only from the old one's last
    day on, so the closes before it aren't its own."""
    fund = found(session)
    fund.priced_ticker = None
    yahoo = Yahoo(OLD_L=OLD)
    assert codes(refresh(session, yahoo)) == ["prices_new"]  # its own: they stay
    assert fund.priced_ticker == "OLD.L"
    # What a refresh of an earlier release left: the new symbol's closes after the old one's.
    fund.name, fund.priced_ticker = "NEWX LN", None
    session.add(Price(security_id=fund.id, date=REPORT_DAY, source=PriceSource.YFINANCE,
                      close=D(101), currency="USD", unit=PriceUnit.MAJOR))  # fmt: skip
    session.add(MarketdataFetch(source="yfinance", key="NEWX.L", range_from=OLD_DAYS[-1],
                                range_to=REPORT_DAY, rows_received=1, status=FetchStatus.OK,
                                fetched_at=datetime.now(UTC)))  # fmt: skip
    assert codes(refresh(session, Yahoo(NEWX_L=NEW))) == ["ticker_changed", "prices_new"]
    assert set(stored(session, fund).values()) == {D(101)}


def pair(session: Session, mine: str | None, theirs: str | None) -> tuple[Security, Security]:
    """Two securities with closes of these tickers (None: no closes), on different days."""
    out = []
    for i, (ticker, day) in enumerate(((mine, OLD_DAYS[0]), (theirs, OLD_DAYS[1]))):
        s = security(tase_number=None, symbol=f"F{i}", currency="USD", priced_ticker=ticker)
        session.add(s)
        session.flush()
        if ticker is not None:
            session.add(Price(security_id=s.id, date=day, source=PriceSource.YFINANCE,
                              close=D(100 + i), currency="USD", unit=PriceUnit.MAJOR))  # fmt: skip
        out.append(s)
    session.flush()
    return out[0], out[1]


@pytest.mark.parametrize(
    ("mine", "theirs", "kept", "ticker"),
    [
        ("A.L", "B.L", {OLD_DAYS[0]: D(100)}, "A.L"),
        ("A.L", "A.L", {OLD_DAYS[0]: D(100), OLD_DAYS[1]: D(101)}, "A.L"),
        ("A.L", None, {OLD_DAYS[0]: D(100)}, "A.L"),
        (None, "B.L", {OLD_DAYS[1]: D(101)}, "B.L"),
    ],
)
def test_merging_two_securities_never_mixes_two_tickers(
    session: Session, mine: str | None, theirs: str | None, kept: dict[date, D], ticker: str
) -> None:
    survivor, duplicate = pair(session, mine, theirs)
    merge_security(session, duplicate, survivor)
    assert stored(session, survivor) == kept
    assert survivor.priced_ticker == ticker


@pytest.mark.parametrize("recorded", [True, False])
def test_a_merge_keeps_the_closes_of_the_ticker_in_use_after_it(
    session: Session, recorded: bool
) -> None:
    """The duplicate's ticker was set by the user, so it outranks the survivor's found one."""
    survivor, duplicate = pair(session, "X.L", "Y.L")
    survivor.found_ticker, duplicate.ticker = "X.L", "Y.L"
    if not recorded:  # closes from before the ticker was recorded: their defaults stand in
        survivor.priced_ticker = duplicate.priced_ticker = None
    merge_security(session, duplicate, survivor)
    assert survivor.ticker == "Y.L"
    assert stored(session, survivor) == {OLD_DAYS[1]: D(101)}
    assert survivor.priced_ticker == ("Y.L" if recorded else None)


def test_a_merge_doesnt_mix_in_closes_of_an_unknown_ticker(session: Session) -> None:
    survivor, duplicate = pair(session, "A.L", "B.L")
    survivor.priced_ticker = None  # from before it was recorded, and it has no ticker now
    merge_security(session, duplicate, survivor)
    assert stored(session, survivor) == {OLD_DAYS[0]: D(100)}
    assert survivor.priced_ticker is None


def test_a_merge_doesnt_vouch_for_unrecorded_closes(session: Session) -> None:
    """The survivor's default is the duplicate's ticker now, but its closes may be older than that:
    left for the next refresh to judge."""
    survivor, duplicate = pair(session, "X.L", "NEWX.L")
    survivor.name, survivor.priced_ticker = "NEWX LN", None
    merge_security(session, duplicate, survivor)
    assert len(stored(session, survivor)) == 2 and survivor.priced_ticker is None


def test_a_refused_found_ticker_leaves_another_tickers_closes(session: Session) -> None:
    fund = found(session)
    fund.name = "NEWX LN"
    refresh(session, Yahoo(NEWX_L=NEW))
    before = stored(session, fund)
    fund.name = "Fund"  # no report names a ticker now: the found one is in use again
    report = refresh(session, Yahoo(OLD_L=closes("250", OLD_DAYS)))
    assert codes(report) == ["found_ticker_dropped"] and fund.found_ticker is None
    assert stored(session, fund) == before


def test_no_note_when_there_was_nothing_to_replace(session: Session) -> None:
    fund = security(tase_number=None, symbol="F", name="NEWX LN", currency="USD",
                    price_unit=PriceUnit.MAJOR, priced_ticker="OLD.L")  # fmt: skip
    holding(session, fund, REPORT_DAY, "100").price_unit = PriceUnit.MAJOR
    assert codes(refresh(session, Yahoo(NEWX_L=NEW))) == ["prices_new"]
    assert fund.priced_ticker == "NEWX.L"
