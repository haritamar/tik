"""Manual prices: the guard against a price in the wrong unit, and the dates allowed, and which
prices setting a ticker drops, in the module the CLI and the API share."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import Settings
from tik.db.enums import PriceSource, PriceUnit, SecurityKind, SplitSource
from tik.db.models import HoldingsSnapshot, Price, Security, SecuritySplit
from tik.db.session import open_database
from tik.ingest.merge_securities import merge_security
from tik.marketdata import catalog, edit, prices
from tik.marketdata.edit import (
    PriceDateError,
    UnitMismatchError,
    nearest_price,
    set_manual_price,
    set_ticker,
)
from tik.marketdata.refresh import Quotes, RefreshReport, refresh_prices
from tik.marketdata.report_tickers import default_ticker

from .test_prices import History, holding, no_page, security, stored

DAY = date(2025, 3, 6)


def price(session: Session, sec_id: int, day: date, source: PriceSource, close: str,
          unit: PriceUnit = PriceUnit.AGOROT, currency: str = "ILS") -> None:  # fmt: skip
    session.add(Price(security_id=sec_id, date=day, source=source, close=D(close),
                      currency=currency, unit=unit))  # fmt: skip
    session.flush()


def test_the_nearest_price_is_the_one_that_counts(session: Session) -> None:
    fund = security()
    holding(session, fund, DAY, None)
    assert nearest_price(session, fund, DAY) is None
    price(session, fund.id, date(2025, 3, 1), PriceSource.YFINANCE, "9000")
    price(session, fund.id, DAY, PriceSource.HOLDINGS_REPORT, "10000")
    price(session, fund.id, DAY, PriceSource.YFINANCE, "10010")
    on_day = nearest_price(session, fund, DAY)
    assert on_day is not None and (on_day.source, on_day.close) == (PriceSource.YFINANCE, 10010)
    # Between two stored days, the one before; before them all, the earliest after.
    before = nearest_price(session, fund, date(2025, 3, 4))
    assert before is not None and before.close == 9000
    first = nearest_price(session, fund, date(2025, 2, 1))
    assert first is not None and first.close == 9000
    price(session, fund.id, DAY, PriceSource.MANUAL, "10100")
    manual = nearest_price(session, fund, DAY)
    assert manual is not None and manual.source is PriceSource.MANUAL
    # Leaving out the row a new manual price replaces.
    other = nearest_price(session, fund, DAY, besides=(DAY, PriceSource.MANUAL))
    assert other is not None and other.close == 10010


def test_old_prices_of_a_fund_that_grew_are_not_flagged(session: Session) -> None:
    fund = security(price_unit=PriceUnit.MAJOR)
    holding(session, fund, DAY, None)
    price(session, fund.id, date(2010, 1, 4), PriceSource.YFINANCE, "4", PriceUnit.MAJOR)
    price(session, fund.id, date(2025, 3, 3), PriceSource.YFINANCE, "100", PriceUnit.MAJOR)
    # 2011, 25x below today's price but close to 2010's: fine.
    assert set_manual_price(session, fund, date(2011, 6, 1), D("4.5")).close == D("4.5")
    # Before any stored price, compared with the earliest one.
    assert set_manual_price(session, fund, date(2009, 6, 1), D("3.9")).close == D("3.9")
    with pytest.raises(UnitMismatchError) as caught:
        set_manual_price(session, fund, date(2009, 7, 1), D("390"))
    assert caught.value.nearest.date == date(2009, 6, 1)
    # Neither unit is agorot: the question is about the price, not agorot.
    assert not caught.value.agorot and "check the price and its unit" in str(caught.value)


def test_a_wrong_price_confirmed_only_sways_its_own_days(session: Session) -> None:
    fund = security()  # agorot
    holding(session, fund, DAY, None)
    price(session, fund.id, date(2025, 1, 2), PriceSource.YFINANCE, "10000")
    price(session, fund.id, date(2025, 3, 3), PriceSource.YFINANCE, "10100")
    set_manual_price(session, fund, date(2025, 1, 10), D("100"), confirm=True)  # a slip
    # Weeks later, next to a fetched price, the guard still reads agorot correctly.
    assert set_manual_price(session, fund, date(2025, 3, 4), D("10150")).close == 10150
    with pytest.raises(UnitMismatchError):
        set_manual_price(session, fund, date(2025, 3, 5), D("101.5"))


def test_a_price_in_the_wrong_unit_needs_confirming(session: Session) -> None:
    fund = security()  # quoted in agorot
    holding(session, fund, DAY, None)
    price(session, fund.id, DAY, PriceSource.YFINANCE, "10125")  # ₪101.25
    later = date(2025, 3, 9)
    # Shekels typed where agorot are expected: 100x too small.
    with pytest.raises(UnitMismatchError) as caught:
        set_manual_price(session, fund, later, D("101.3"))
    assert caught.value.nearest.close == 10125
    assert caught.value.agorot and "agorot or shekels" in str(caught.value)
    # The same figure, said to be in shekels, is fine; so is one close in agorot.
    assert (
        set_manual_price(session, fund, later, D("101.3"), PriceUnit.MAJOR).unit is PriceUnit.MAJOR
    )
    assert set_manual_price(session, fund, later, D("10200")).close == 10200
    # 100x too large, the other way round.
    with pytest.raises(UnitMismatchError):
        set_manual_price(session, fund, later, D("10200"), PriceUnit.MAJOR)
    # Confirmed: stored as given.
    stored = set_manual_price(session, fund, later, D("101.3"), confirm=True)
    assert (stored.close, stored.unit) == (D("101.3"), PriceUnit.AGOROT)


def test_the_guard_needs_a_comparable_price(session: Session) -> None:
    fund = security()
    holding(session, fund, DAY, None)
    set_manual_price(session, fund, DAY, D("1"))  # nothing stored yet: nothing to compare
    # Its own earlier manual price for the day doesn't count against a correction of it.
    assert set_manual_price(session, fund, DAY, D("10000")).close == 10000


def test_dates(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    fund = security()
    holding(session, fund, DAY, None)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Clock:  # type: ignore[override]
            # 01:30 on 10 March in Israel, still 9 March in UTC: Israel's day counts.
            return cls(2025, 3, 10, 1, 30, tzinfo=edit.ISRAEL)

    monkeypatch.setattr(edit, "datetime", Clock)
    assert set_manual_price(session, fund, date(2025, 3, 10), D("1")).date == date(2025, 3, 10)
    with pytest.raises(PriceDateError) as future:
        set_manual_price(session, fund, date(2025, 3, 11), D("1"))
    assert future.value.future
    with pytest.raises(PriceDateError) as early:
        set_manual_price(session, fund, date(1969, 12, 31), D("1"))
    assert not early.value.future


def test_the_price_command_asks(
    settings: Settings, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        fund = security()
        holding(s, fund, DAY, None)
        price(s, fund.id, DAY, PriceSource.YFINANCE, "10125")
        s.commit()
    db.close()
    answers: list[str] = []

    def answer(prompt: str) -> str:
        if not answers:
            raise EOFError
        return answers.pop(0)

    monkeypatch.setattr("builtins.input", answer)
    assert main(["price", "1158989", "09/03/2025", "101.3"]) == 1  # no terminal: a no
    assert "wrong unit" in capsys.readouterr().out
    answers.append("n")
    assert main(["price", "1158989", "09/03/2025", "101.3"]) == 1
    assert "not stored" in capsys.readouterr().out
    answers.append("y")
    assert main(["price", "1158989", "09/03/2025", "101.3"]) == 0
    # --yes stores one that would be asked about (100x below the fetched price after it) without
    # asking: no answer is scripted, so a question would be a no and the command would fail.
    assert main(["price", "1158989", "05/03/2025", "101.3", "--yes"]) == 0
    db = open_database(settings)
    with db.sessions() as s:
        manual = s.scalars(select(Price).where(Price.source == PriceSource.MANUAL)).all()
        assert len(manual) == 2
    db.close()


def test_the_unit_check_looks_past_a_price_in_another_currency(session: Session) -> None:
    fund = security()  # ILS, agorot
    holding(session, fund, DAY, None)
    price(session, fund.id, date(2025, 3, 1), PriceSource.YFINANCE, "10000")  # ILS
    price(session, fund.id, date(2025, 3, 5), PriceSource.YFINANCE, "30", PriceUnit.MAJOR, "USD")
    later = date(2025, 3, 9)
    # The nearest price is in dollars: the check compares with the shekel one before it.
    nearest = nearest_price(session, fund, later, currency="ILS")
    assert nearest is not None and nearest.date == date(2025, 3, 1)
    with pytest.raises(UnitMismatchError) as caught:
        set_manual_price(session, fund, later, D("101"))  # shekels where agorot are expected
    assert caught.value.nearest.date == date(2025, 3, 1)
    # A price near the shekel one passes.
    assert set_manual_price(session, fund, later, D("10050")).close == 10050


def test_the_unit_check_is_skipped_with_no_price_in_the_currency(session: Session) -> None:
    fund = security()
    holding(session, fund, DAY, None)
    price(session, fund.id, date(2025, 3, 5), PriceSource.YFINANCE, "30", PriceUnit.MAJOR, "USD")
    assert nearest_price(session, fund, DAY, currency="ILS") is None
    assert set_manual_price(session, fund, DAY, D("5")).close == 5


# --- Setting the ticker already in use (#271) ---

MARCH_4, MARCH_5, MARCH_7 = date(2025, 3, 4), date(2025, 3, 5), date(2025, 3, 7)
BOND, SHARE, FUND = "1000001", "1000002", "1000003"
OLD_DAYS = {MARCH_4: D(9990), MARCH_5: D(10000)}


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A catalog with one bond and one share."""
    tickers = {BOND: "BND-B1.TA", SHARE: "SHR.TA"}
    monkeypatch.setattr(prices, "catalog", lambda: tickers)
    monkeypatch.setattr(edit, "catalog", lambda: tickers)
    monkeypatch.setattr(catalog, "_lists", lambda: {BOND: catalog.BOND, SHARE: catalog.SHARE})


def priced(session: Session, number: str, kind: SecurityKind, ticker: str | None = None,
           source: PriceSource = PriceSource.YFINANCE) -> Security:  # fmt: skip
    """A held security with a close on each of two old days."""
    sec = security(tase_number=number, kind=kind, ticker=ticker)
    holding(session, sec, DAY, None)
    for day, close in OLD_DAYS.items():
        price(session, sec.id, day, source, str(close))
    sec.priced_ticker = default_ticker(session, sec)
    return sec


def refreshed(session: Session, history: History) -> RefreshReport:
    report = RefreshReport()
    refresh_prices(session, history, MARCH_7, report, no_page)
    session.flush()
    return report


class LatestDay(History):
    """Yahoo for a bond: its latest day only, and no split list."""

    def __call__(self, symbol: str, start: date, end: date) -> Quotes:
        quotes = super().__call__(symbol, start, end)
        return Quotes(quotes.closes, quotes.currency, splits_known=False)


@pytest.mark.usefixtures("listed")
@pytest.mark.parametrize("typed", ["BND-B1.TA", "bnd-b1.ta", "TLV:BND.B1"])
def test_a_bonds_closes_stay_when_its_own_ticker_is_typed(session: Session, typed: str) -> None:
    bond = priced(session, BOND, SecurityKind.BOND)
    session.add(SecuritySplit(security_id=bond.id, date=MARCH_5, ratio=D(2),
                              source=SplitSource.YFINANCE))  # fmt: skip
    assert set_ticker(session, bond, typed) == "BND-B1.TA"
    assert bond.ticker == "BND-B1.TA"
    assert stored(session) == OLD_DAYS
    assert session.get(SecuritySplit, (bond.id, MARCH_5)) is not None  # its closes are adjusted
    # The next refresh adds its day to them.
    assert not refreshed(session, LatestDay({MARCH_7: D(10010)})).failed
    assert stored(session) == OLD_DAYS | {MARCH_7: D(10010)}
    set_ticker(session, bond, None)  # clearing it falls back to the catalog's: the same symbol
    assert len(stored(session)) == 3


@pytest.mark.usefixtures("listed")
def test_a_bonds_closes_go_with_another_symbol(session: Session) -> None:
    bond = priced(session, BOND, SecurityKind.BOND)
    set_ticker(session, bond, "OTHER.TA")
    assert stored(session) == {}


@pytest.mark.usefixtures("listed")
def test_a_shares_closes_stay_too(session: Session) -> None:
    """Yahoo may no longer have them: the share was delisted."""
    share = priced(session, SHARE, SecurityKind.STOCK)
    set_ticker(session, share, "SHR.TA")
    assert stored(session) == OLD_DAYS


@pytest.mark.usefixtures("listed")
def test_a_funders_old_prices_stay(session: Session) -> None:
    """Funder has about a year of prices: the ones gathered before that can't be fetched again."""
    fund = priced(session, FUND, SecurityKind.MUTUAL_FUND, source=PriceSource.FUNDER)
    assert edit.ticker_origin(session, fund) == ("FUNDER", "default")
    set_ticker(session, fund, "funder")
    assert fund.ticker == "FUNDER"
    assert stored(session) == OLD_DAYS


@pytest.mark.usefixtures("listed")
@pytest.mark.parametrize("own", [None, "BND-B1.TA"])
def test_typing_the_ticker_again_resets_a_bond_whose_unit_changed(
    session: Session, own: str | None
) -> None:
    bond = priced(session, BOND, SecurityKind.BOND, ticker=own)
    in_shekels = LatestDay({MARCH_7: D(100)}, "ILS")
    failed = refreshed(session, in_shekels)
    assert failed.failed and "unit changed to major; reset its ticker" in failed.lines[0]
    refreshed(session, LatestDay(TimeoutError("timed out")))  # a later failure of another kind
    assert stored(session) == OLD_DAYS
    set_ticker(session, bond, "BND-B1.TA")
    assert stored(session) == {}
    assert not refreshed(session, in_shekels).failed
    assert stored(session) == {MARCH_7: D(100)}
    set_ticker(session, bond, None)  # the reset is over: the symbol's new closes stay
    assert stored(session) == {MARCH_7: D(100)}


@pytest.mark.usefixtures("listed")
def test_a_bonds_closes_stay_after_another_failure(session: Session) -> None:
    bond = priced(session, BOND, SecurityKind.BOND)
    assert refreshed(session, LatestDay(TimeoutError("timed out"))).failed
    set_ticker(session, bond, "BND-B1.TA")
    assert stored(session) == OLD_DAYS


def units_of(session: Session, sec: Security) -> list[PriceUnit]:
    return list(session.scalars(select(Price.unit).where(Price.security_id == sec.id).distinct()))


IN_SHEKELS = LatestDay({MARCH_7: D(100)}, "ILS")


def test_two_securities_of_one_ticker_are_each_reset(session: Session) -> None:
    """The one reset first is fetched again, which says nothing about the other's prices."""
    one = priced(session, "2000001", SecurityKind.BOND, ticker="X.TA")
    other = priced(session, "2000002", SecurityKind.BOND, ticker="X.TA")
    refreshed(session, IN_SHEKELS)
    assert one.unit_changed and other.unit_changed
    set_ticker(session, other, "X.TA")
    assert not other.unit_changed and units_of(session, other) == []
    refreshed(session, IN_SHEKELS)  # `one` fails again, then `other` is stored in shekels
    assert one.unit_changed and not other.unit_changed
    set_ticker(session, other, "X.TA")  # its prices are fine: they stay
    assert units_of(session, other) == [PriceUnit.MAJOR]
    set_ticker(session, one, "X.TA")  # though the ticker's latest fetch succeeded
    assert units_of(session, one) == []
    assert not refreshed(session, IN_SHEKELS).failed
    assert units_of(session, one) == [PriceUnit.MAJOR]


@pytest.mark.usefixtures("listed")
def test_an_empty_answer_doesnt_end_a_unit_change(session: Session) -> None:
    bond = priced(session, BOND, SecurityKind.BOND)
    refreshed(session, IN_SHEKELS)
    assert not refreshed(session, LatestDay({}, None)).failed  # no closes and no currency
    assert bond.unit_changed and stored(session) == OLD_DAYS
    set_ticker(session, bond, "BND-B1.TA")
    assert stored(session) == {}
    assert not refreshed(session, IN_SHEKELS).failed
    # Nor does one begin with it: an undeclared currency of a .TA ticker is read as agorot.
    assert not refreshed(session, LatestDay({}, None)).failed
    assert not bond.unit_changed and stored(session) == {MARCH_7: D(100)}


@pytest.mark.usefixtures("listed")
def test_the_old_unit_coming_back_ends_it(session: Session) -> None:
    bond = priced(session, BOND, SecurityKind.BOND)
    refreshed(session, IN_SHEKELS)
    assert not refreshed(session, LatestDay({MARCH_7: D(10010)})).failed
    assert not bond.unit_changed
    set_ticker(session, bond, "BND-B1.TA")
    assert stored(session) == OLD_DAYS | {MARCH_7: D(10010)}


@pytest.mark.usefixtures("listed")
def test_clearing_an_unset_ticker_resets_it_and_keeps_the_default(session: Session) -> None:
    bond = priced(session, BOND, SecurityKind.BOND)
    set_ticker(session, bond, None)
    assert stored(session) == OLD_DAYS  # nothing to reset
    refreshed(session, IN_SHEKELS)
    set_ticker(session, bond, None)
    assert stored(session) == {} and not bond.unit_changed
    assert edit.ticker_origin(session, bond) == ("BND-B1.TA", "catalog")


def test_a_changed_split_refetches_all_in_the_new_unit(session: Session) -> None:
    """Every close is replaced, so there is nothing left to reset."""
    share = priced(session, "2000001", SecurityKind.STOCK, ticker="X.TA")
    refreshed(session, IN_SHEKELS)
    assert share.unit_changed

    def split(symbol: str, start: date, end: date) -> Quotes:
        return Quotes({MARCH_5: D(100), MARCH_7: D(100)}, "ILS", {date(2020, 1, 1): D(2)})

    report = RefreshReport()
    refresh_prices(session, split, MARCH_7, report)
    session.flush()
    assert not report.failed
    assert units_of(session, share) == [PriceUnit.MAJOR] and not share.unit_changed


@pytest.mark.parametrize("changed", ["duplicate", "survivor"])
@pytest.mark.parametrize("ticker", ["X.TA", "Y.TA"])
def test_a_merge_keeps_a_unit_change_with_its_closes(
    session: Session, changed: str, ticker: str
) -> None:
    survivor = priced(session, "2000001", SecurityKind.BOND, ticker="X.TA")
    duplicate = priced(session, "2000002", SecurityKind.BOND, ticker=ticker)
    for row in session.scalars(
        select(HoldingsSnapshot).where(HoldingsSnapshot.security_id == duplicate.id)
    ):
        row.as_of = MARCH_7  # both held on one day can't be merged
    (duplicate if changed == "duplicate" else survivor).unit_changed = True
    merge_security(session, duplicate, survivor)
    # Another ticker's closes go, and their flag with them.
    assert survivor.unit_changed is (changed == "survivor" or ticker == "X.TA")
