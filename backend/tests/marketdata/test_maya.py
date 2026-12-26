"""Maya price files: parsing, the checks against stored prices, the commit, the priority over
interpolation, the CLI, and the Data Health suggestion. Invented values."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import Settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    CurrencySource,
    ImportStatus,
    Institution,
    PriceSource,
    PriceUnit,
    SecurityKind,
    TransactionType,
)
from tik.db.models import Account, HoldingsSnapshot, Import, Portfolio, Price, Security
from tik.ingest.raw_store import LocalRawStore, sha256_hex
from tik.marketdata import maya
from tik.marketdata.kinds import derived_kind, reclassify
from tik.marketdata.maya import AssumedCurrency, MayaError, UnknownFund
from tik.marketdata.prices import load_table
from tik.reconcile.price_gaps import price_gaps

from ..analytics.helpers import Book
from ..synthetic import make_synthetic as ms
from .test_prices import holding, security

FILE = ms.maya_prices_csv()
FIRST, LAST = ms.MAYA_DAYS[0], ms.MAYA_DAYS[-1]
TODAY = date(2026, 11, 15)


def oid(session: Session) -> int:
    """The portfolio (the first, made when none exists) whose holdings the tests use."""
    portfolio = session.scalars(select(Portfolio)).first()
    if portfolio is None:
        portfolio = Portfolio(name="Portfolio")
        session.add(portfolio)
        session.flush()
    return portfolio.id


def fund(session: Session, held: bool = True, **kw: object) -> Security:
    """A fund the portfolio holds (an empty holdings row: no price of its own)."""
    sec = security(tase_number=ms.MAYA_FUND, kind=SecurityKind.MUTUAL_FUND, name="Maya fund", **kw)
    session.add(sec)
    session.flush()
    if held:
        holding(session, sec, date(2024, 1, 1), None)
    return sec


def stored(session: Session, sec: Security, day: date, source: PriceSource, close: str,
           unit: PriceUnit = PriceUnit.AGOROT, currency: str = "ILS") -> None:  # fmt: skip
    session.add(Price(security_id=sec.id, date=day, source=source, close=D(close),
                      currency=currency, unit=unit))  # fmt: skip
    session.flush()


def maya_rows(session: Session, sec: Security) -> dict[date, D]:
    rows = session.scalars(
        select(Price).where(Price.security_id == sec.id, Price.source == PriceSource.MAYA_FILE)
    )
    return {p.date: p.close for p in rows}


# --- parsing -----------------------------------------------------------------------------------


def test_parse_the_synthetic_file() -> None:
    assert FILE.startswith(b"\xef\xbb\xbf") and b"\r\n" in FILE
    parsed = maya.parse(FILE)
    assert parsed.fund_number == ms.MAYA_FUND  # the file's 8 digits, without the zero
    assert parsed.prices == ms.MAYA_PRICES and all(isinstance(p, D) for p in parsed.prices.values())
    assert maya.looks_like_maya(FILE)
    assert not maya.looks_like_maya(b"a,b\n1,2\n")
    assert not maya.looks_like_maya(b"\xff\xfe")
    assert not maya.looks_like_maya(b"")


def test_parse_thousands_separators_and_blank_lines() -> None:
    text = FILE.decode("utf-8-sig").splitlines()
    text[1] = f'0{ms.MAYA_FUND},14.03.2024,"1,234.50","1,234.50",0.25,1,0.05,0'
    parsed = maya.parse(("\r\n".join(text) + "\r\n\r\n").encode())  # no BOM, a blank last line
    assert parsed.prices[date(2024, 3, 14)] == D("1234.50")


def test_the_file_may_list_oldest_first_and_extra_columns_are_ignored() -> None:
    lines = FILE.decode("utf-8-sig").splitlines()
    ordered = [lines[0], *reversed(lines[1:])]
    assert maya.parse("\n".join(ordered).encode()).prices == ms.MAYA_PRICES


def row(day: str = "14.03.2024", price: str = "100.50", number: str = "07654321") -> str:
    return f"{number},{day},{price},{price},0.25,1,0.05,0"


def file(*rows: str, header: str = ms.MAYA_HEADER) -> bytes:
    return ("\r\n".join([header, *rows]) + "\r\n").encode("utf-8-sig")


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"\xff\xfe\x00", "isn't UTF-8"),
        (b"", "unknown header"),
        (file(row(), header="a,b,c"), "unknown header"),
        (file(row(), header=ms.MAYA_HEADER.replace("מחיר פדיון", "מחיר")), "unknown header"),
        (file(), "no prices"),
        (file("1,2,3"), "3 columns, expected 8"),
        (file(row(day="2024-03-14")), "line 2: bad date"),
        (file(row(day="31.02.2024")), "line 2: bad date"),
        (file(row(day="14.03.2999")), "in the future"),
        (file(row(price="abc")), "bad price"),
        (file(row(price="1e3")), "bad price"),
        (file(row(price="-5")), "bad price"),
        (file(row(price="0")), "isn't positive"),
        (file(row(price="0.0000000000001")), "doesn't fit"),
        (file(row(price="9" * 20)), "doesn't fit"),
        (file(row(number="abc")), "bad fund number"),
        (file(row(number="00000000")), "bad fund number"),
        (file(row(), row(price="101")), "second price for 14/03/2024"),
        (file(row(), row(day="13.03.2024", number="01234567")), "more than one fund number"),
    ],
)
def test_parse_fails_loudly(data: bytes, message: str) -> None:
    with pytest.raises(MayaError, match=message):
        maya.parse(data)


# --- checks against what's stored and the commit ------------------------------------------------


def test_an_unknown_fund_and_a_foreign_security_with_its_number(
    session: Session, settings: Settings
) -> None:
    with pytest.raises(UnknownFund, match="no security with number 7654321") as unknown:
        maya.preview(session, FILE, oid(session))
    # A dollar security's number is its broker's own: equal to the fund's, it isn't the fund.
    dollars = security(tase_number="0" + ms.MAYA_FUND, currency="USD", name="Dollar fund",
                       currency_source=CurrencySource.REPORT)  # fmt: skip
    session.add(dollars)
    session.flush()
    holding(session, dollars, date(2024, 1, 1), None)
    for source in (CurrencySource.REPORT, CurrencySource.MANUAL):
        dollars.currency_source = source
        with pytest.raises(UnknownFund) as foreign:
            maya.preview(session, FILE, oid(session))
        assert str(foreign.value) == str(unknown.value)
        assert (foreign.value.reason, foreign.value.params) == ("unknown_fund", {})
    with pytest.raises(UnknownFund):
        maya.commit(session, settings, FILE, oid(session))
    assert maya_rows(session, dollars) == {}
    for currency in ("ILS", None):  # a leading zero in the DB still matches the number
        dollars.currency = currency
        assert maya.preview(session, FILE, oid(session)).security_id == dollars.id


def test_a_held_security_whose_foreign_currency_was_assumed_is_named(
    session: Session, settings: Settings
) -> None:
    sec = security(tase_number="0" + ms.MAYA_FUND, currency="USD", name="Assumed fund")
    session.add(sec)
    session.flush()
    with pytest.raises(UnknownFund):  # not the portfolio's: not named
        maya.preview(session, FILE, oid(session))
    holding(session, sec, date(2024, 1, 1), None)
    with pytest.raises(AssumedCurrency, match=r"Assumed fund has number 7654321.* in USD") as e:
        maya.preview(session, FILE, oid(session))
    assert (e.value.reason, e.value.params) == (
        "assumed_currency",
        {"security_id": sec.id, "name": "Assumed fund", "currency": "USD"},
    )
    with pytest.raises(AssumedCurrency):
        maya.commit(session, settings, FILE, oid(session))
    assert maya_rows(session, sec) == {}
    with pytest.raises(UnknownFund):  # another number
        maya.find_security(session, "1234567", oid(session))
    shekels = fund(session)  # the same number without the zero: the fund itself comes first
    assert maya.preview(session, FILE, oid(session)).security_id == shekels.id


def test_commit_stores_the_days_and_keeps_the_file(session: Session, settings: Settings) -> None:
    sec = fund(session)
    found = maya.preview(session, FILE, oid(session))
    assert (found.security_id, found.tase_number, found.rows) == (sec.id, ms.MAYA_FUND, 10)
    assert (found.first, found.last, found.new_days, found.already_stored) == (FIRST, LAST, 10, 0)
    assert found.agreeing_days == 0 and found.errors == [] and found.sha256 == sha256_hex(FILE)
    assert maya_rows(session, sec) == {}  # a preview writes nothing
    maya.commit(session, settings, FILE, oid(session))
    assert maya_rows(session, sec) == ms.MAYA_PRICES
    price = session.get(Price, (sec.id, FIRST, PriceSource.MAYA_FILE))
    assert price is not None and (price.currency, price.unit) == ("ILS", PriceUnit.AGOROT)
    assert LocalRawStore(settings.raw_store).get(found.sha256 + ".csv") == FILE  # kept


def test_a_price_file_makes_an_unlisted_security_a_mutual_fund(
    session: Session, settings: Settings
) -> None:
    """No catalog has its number, so it got the default kind: Maya prices only mutual funds, and
    the rule of `tik migrate` agrees (#130)."""
    sec = fund(session)
    sec.kind = SecurityKind.ETF
    assert derived_kind(session, sec) is SecurityKind.ETF
    maya.preview(session, FILE, oid(session))
    assert sec.kind is SecurityKind.ETF  # a preview writes nothing
    maya.commit(session, settings, FILE, oid(session))
    assert sec.kind is SecurityKind.MUTUAL_FUND
    assert reclassify(session, sec) is None


def test_reimport_is_idempotent_and_a_newer_file_adds_the_new_days(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)
    maya.commit(session, settings, FILE, oid(session))
    again = maya.commit(session, settings, FILE, oid(session))
    assert (again.new_days, again.already_stored) == (0, 10) and len(maya_rows(session, sec)) == 10
    newer = maya.parse(ms.maya_prices_csv(prices={**ms.MAYA_PRICES, date(2024, 3, 15): D("10020")}))
    assert newer.prices[date(2024, 3, 15)] == D("10020")
    data = ms.maya_prices_csv(prices={**ms.MAYA_PRICES, date(2024, 3, 15): D("10020")})
    found = maya.commit(session, settings, data, oid(session))
    assert (found.new_days, found.already_stored) == (1, 10)
    assert (
        maya_rows(session, sec)[date(2024, 3, 15)] == D("10020")
        and len(maya_rows(session, sec)) == 11
    )


def test_a_different_price_for_a_stored_maya_day_rejects_the_file(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)
    maya.commit(session, settings, FILE, oid(session))
    changed = ms.maya_prices_csv(prices={**ms.MAYA_PRICES, FIRST: D("10000.01")})
    found = maya.preview(session, changed, oid(session))
    assert len(found.mismatches) == 1 and found.mismatches[0].source == "maya_file"
    assert "1 day(s) disagree" in found.errors[0] and "01/03/2024" in found.errors[0]
    with pytest.raises(MayaError, match="disagree"):
        maya.commit(session, settings, changed, oid(session))
    assert maya_rows(session, sec) == ms.MAYA_PRICES  # untouched


def test_other_sources_must_agree_within_a_tenth_of_a_percent(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)
    day = date(2024, 3, 5)  # the file has 10002.74 agorot
    stored(session, sec, day, PriceSource.FUNDER, "10002.74")
    stored(session, sec, date(2024, 3, 6), PriceSource.YFINANCE, "10010")  # 0.06% off: fine
    stored(session, sec, date(2024, 3, 7), PriceSource.FUNDER, "100.0548", PriceUnit.MAJOR)
    holding(session, sec, date(2024, 3, 8), "10009")  # a report price, agorot (the fund's unit)
    stored(session, sec, date(2024, 3, 11), PriceSource.MANUAL, "1")  # not compared
    stored(session, sec, date(2024, 3, 12), PriceSource.FUNDER, "10000", currency="USD")  # skipped
    found = maya.preview(session, FILE, oid(session))
    assert found.mismatches == [] and found.agreeing_days == 4 and found.new_days == 10
    stored(session, sec, date(2024, 3, 13), PriceSource.FUNDER, "10040")  # 10,010.96: 0.3% off
    stored(session, sec, date(2024, 3, 14), PriceSource.YFINANCE, "99999")
    found = maya.preview(session, FILE, oid(session))
    assert [m.day for m in found.mismatches] == [date(2024, 3, 13), date(2024, 3, 14)]
    m = found.mismatches[0]
    assert (m.file_price, m.stored_price, m.source) == (D("10010.96"), D("10040"), "funder")
    assert "2 day(s) disagree" in found.errors[0] and "13/03/2024" in found.errors[0]
    with pytest.raises(MayaError):
        maya.commit(session, settings, FILE, oid(session))
    assert maya_rows(session, sec) == {}


# A fund moving a whole percent a day, so a price a few days old is clearly another day's.
STEEP = {day: D("10000.00") + D("100") * i for i, day in enumerate(ms.MAYA_DAYS)}
STEEP_FILE = ms.maya_prices_csv(prices=STEEP)
MONDAY = date(2024, 3, 11)  # 10600 agorot


@pytest.mark.parametrize(
    ("printed", "accepted"),
    [
        (date(2024, 3, 11), True),  # the statement's own day
        (date(2024, 3, 8), True),  # the Friday before: 3 days old
        (date(2024, 3, 4), True),  # 7 days old: the oldest still accepted
        (date(2024, 3, 1), False),  # 10 days old
    ],
)
def test_a_statement_may_print_a_price_up_to_a_week_old(
    session: Session, settings: Settings, printed: date, accepted: bool
) -> None:
    """The bank prints the last price it had, sometimes days old: Maya's price on the statement's
    day or any of the 7 days before it agrees (decided with the maintainer, 11/12/2026)."""
    sec = fund(session)
    holding(session, sec, MONDAY, str(STEEP[printed]))
    found = maya.preview(session, STEEP_FILE, oid(session))
    if accepted:
        assert found.mismatches == [] and found.agreeing_days == 1
        maya.commit(session, settings, STEEP_FILE, oid(session))
        assert maya_rows(session, sec) == STEEP
    else:
        assert [(m.day, m.source) for m in found.mismatches] == [(MONDAY, "holdings_report")]
        with pytest.raises(MayaError):
            maya.commit(session, settings, STEEP_FILE, oid(session))


def test_a_statement_matching_no_day_of_the_week_refuses_the_file(session: Session) -> None:
    sec = fund(session)
    holding(session, sec, MONDAY, "10650")  # between two days' prices: neither
    found = maya.preview(session, STEEP_FILE, oid(session))
    assert [m.day for m in found.mismatches] == [MONDAY]


def test_the_week_before_counts_maya_days_stored_from_an_earlier_file(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)
    earlier = {d: p for d, p in STEEP.items() if d < MONDAY}
    maya.commit(session, settings, ms.maya_prices_csv(prices=earlier), oid(session))
    holding(session, sec, MONDAY, str(STEEP[date(2024, 3, 8)]))
    later = ms.maya_prices_csv(prices={d: p for d, p in STEEP.items() if d >= MONDAY})
    assert maya.preview(session, later, oid(session)).mismatches == []


def test_a_fetched_close_must_still_agree_on_its_own_day(session: Session) -> None:
    sec = fund(session)
    stored(session, sec, MONDAY, PriceSource.FUNDER, str(STEEP[date(2024, 3, 8)]))
    found = maya.preview(session, STEEP_FILE, oid(session))
    assert [(m.day, m.source) for m in found.mismatches] == [(MONDAY, "funder")]


def test_a_stored_maya_price_ranks_right_after_funder(session: Session) -> None:
    sec = fund(session)
    day = date(2024, 3, 6)
    stored(session, sec, day, PriceSource.HOLDINGS_REPORT, "1")
    stored(session, sec, day, PriceSource.MAYA_FILE, "12345.67")
    assert load_table(session, sec, oid(session)).best[day].source is PriceSource.MAYA_FILE
    stored(session, sec, day, PriceSource.FUNDER, "12345.67")
    assert load_table(session, sec, oid(session)).best[day].source is PriceSource.FUNDER
    quote = load_table(session, sec, oid(session)).quote(day)
    assert not quote.approximate


def test_a_price_from_tases_site_ranks_after_the_fetched_ones(session: Session) -> None:
    """A bond's file (#37) fills the days no source gave, and wins over a report's price."""
    sec, day = fund(session), date(2024, 3, 6)
    holding(session, sec, day, "12300")
    stored(session, sec, day, PriceSource.TASE_FILE, "12345.67")
    assert load_table(session, sec, oid(session)).best[day].source is PriceSource.TASE_FILE
    stored(session, sec, day, PriceSource.YFINANCE, "12340")
    assert load_table(session, sec, oid(session)).best[day].source is PriceSource.YFINANCE


def test_a_previously_interpolated_day_is_now_exact(session: Session, settings: Settings) -> None:
    sec = fund(session)
    day = date(2024, 3, 8)
    stored(session, sec, date(2024, 1, 2), PriceSource.FUNDER, "9000")
    stored(session, sec, date(2024, 6, 3), PriceSource.FUNDER, "11000")
    before = load_table(session, sec, oid(session)).quote(day)
    assert before.interpolated and before.approximate
    found = maya.commit(session, settings, FILE, oid(session))
    assert found.new_days == 10
    after = load_table(session, sec, oid(session)).quote(day)
    assert not after.approximate and after.source is PriceSource.MAYA_FILE
    assert after.price == D("10006.85") / 100  # in shekels


def test_a_security_only_another_portfolio_holds_is_unknown(session: Session) -> None:
    mine, theirs = oid(session), Portfolio(name="Theirs")
    session.add(theirs)
    session.flush()
    sec = fund(session)  # held by `mine`
    with pytest.raises(UnknownFund) as unknown:
        maya.preview(session, FILE, theirs.id)  # same answer as a number nobody holds
    nothing = pytest.raises(UnknownFund)
    with nothing as nobody:
        maya.preview(session, ms.maya_prices_csv(fund="1234567"), mine)
    assert unknown.value.reason == nobody.value.reason == "unknown_fund"
    assert str(unknown.value).replace("7654321", "N") == str(nobody.value).replace("1234567", "N")
    assert maya.preview(session, FILE, mine).security_id == sec.id


def held_by_another(session: Session, sec: Security, as_of: date) -> int:
    """Another portfolio that holds the fund since `as_of`; its id."""
    other = Portfolio(name="Theirs")
    session.add(other)
    session.flush()
    account = Account(portfolio_id=other.id, institution=Institution.SPARK, display_name="T",
                      account_kind=AccountKind.HISHTALMUT, cash_model=CashModel.INSIDE,
                      base_currency="ILS")  # fmt: skip
    session.add(account)
    session.flush()
    imp = Import(portfolio_id=other.id, account_id=account.id, file_name="x", file_sha256="1" * 64,
                 raw_path="x", imported_at=datetime(2025, 1, 1, tzinfo=UTC),
                 status=ImportStatus.COMMITTED)  # fmt: skip
    session.add(imp)
    session.flush()
    session.add(HoldingsSnapshot(account_id=account.id, import_id=imp.id, as_of=as_of,
                                 security_id=sec.id, quantity=D(1)))  # fmt: skip
    session.flush()
    return other.id


def test_an_portfolios_holdings_report_prices_stay_private(session: Session) -> None:
    mine = oid(session)
    sec = fund(session)
    holding(session, sec, date(2024, 3, 5), "5")  # a report of the first portfolio's: far off
    other = held_by_another(session, sec, date(2024, 3, 5))
    assert len(maya.preview(session, FILE, mine).mismatches) == 1  # the portfolio's own report
    # The other portfolio holds it too, but never sees the first portfolio's report or its price.
    assert maya.preview(session, FILE, other).mismatches == []


LATE_HOLDER = date(2024, 3, 18)  # needs the file's days from 08/03 on: 5 of its 10
NEEDED = [d for d in ms.MAYA_DAYS if d >= date(2024, 3, 8)]


def test_the_preview_never_shows_how_far_back_another_holders_prices_go(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)  # `first` holds it since 01/01/2024
    first, late = oid(session), held_by_another(session, sec, LATE_HOLDER)
    assert len(NEEDED) == 5
    nothing_stored = maya.preview(session, FILE, late)
    assert (nothing_stored.rows, nothing_stored.first, nothing_stored.last) == (10, FIRST, LAST)
    assert (nothing_stored.new_days, nothing_stored.already_stored) == (5, 0)
    # The first holder's earlier prices, from any source, agreeing or not: the same answer.
    early = [d for d in ms.MAYA_DAYS if d not in NEEDED]
    for day in early:
        stored(session, sec, day, PriceSource.MAYA_FILE, str(ms.MAYA_PRICES[day]))
        stored(session, sec, day, PriceSource.FUNDER, str(ms.MAYA_PRICES[day]))
    assert maya.preview(session, FILE, late) == nothing_stored
    stored(session, sec, early[0], PriceSource.YFINANCE, "5")
    assert maya.preview(session, FILE, late) == nothing_stored
    assert len(maya.preview(session, FILE, first).mismatches) == 1  # the first holder needs it
    # The days it needs do count.
    stored(session, sec, NEEDED[0], PriceSource.MAYA_FILE, str(ms.MAYA_PRICES[NEEDED[0]]))
    stored(session, sec, NEEDED[1], PriceSource.FUNDER, str(ms.MAYA_PRICES[NEEDED[1]]))
    seen = maya.preview(session, FILE, late)
    assert (seen.new_days, seen.already_stored, seen.agreeing_days) == (4, 1, 1)
    # Saving still checks the whole file: a wrong price for an earlier day is never hidden away.
    with pytest.raises(MayaError, match="1 day"):
        maya.commit(session, settings, FILE, late)
    assert len(maya_rows(session, sec)) == 6  # only what was stored above


def test_a_late_holders_file_stores_its_earlier_days_too(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)
    late = held_by_another(session, sec, LATE_HOLDER)
    assert maya.commit(session, settings, FILE, late).new_days == 5
    assert maya_rows(session, sec) == ms.MAYA_PRICES
    again = maya.preview(session, FILE, late)
    assert (again.new_days, again.already_stored) == (0, 5)


def test_the_preview_never_compares_another_holders_earlier_fees(
    session: Session, settings: Settings
) -> None:
    sec = fund(session)
    first, late = oid(session), held_by_another(session, sec, LATE_HOLDER)
    early = {d: p for d, p in ms.MAYA_PRICES.items() if d not in NEEDED}
    maya.commit(session, settings, ms.maya_prices_csv(prices=early), first)
    other_fees = FILE.replace(b",0.25,", b",0.99,")
    assert other_fees != FILE
    assert maya.preview(session, other_fees, late).new_days == 5
    with pytest.raises(MayaError, match="fees") as e:
        maya.commit(session, settings, other_fees, late)
    assert e.value.reason == "fee_mismatch"
    assert set(maya_rows(session, sec)) == set(early)


def test_an_unreadable_file_is_a_maya_error_not_a_crash() -> None:
    huge = ms.MAYA_HEADER + "\r\n" + "x" * 200_000 + "\r\n"
    with pytest.raises(MayaError) as e:
        maya.parse(huge.encode("utf-8-sig"))
    assert e.value.reason == "unreadable"
    assert not maya.looks_like_maya(("x" * 200_000).encode())


def test_errors_carry_a_reason_and_the_line() -> None:
    with pytest.raises(MayaError) as e:
        maya.parse(file(row(), row(day="xx")))
    assert (e.value.reason, e.value.params) == ("date", {"line": 3})
    with pytest.raises(MayaError) as dup:
        maya.parse(file(row(), row()))
    assert (dup.value.reason, dup.value.params) == ("duplicate", {"line": 3, "day": "2024-03-14"})


# --- the CLI ---------------------------------------------------------------------------------


def write(tmp_path: Path, data: bytes = FILE) -> Path:
    path = tmp_path / "prices.csv"
    path.write_bytes(data)
    return path


def with_fund(settings: Settings) -> int:
    from tik.access import create_portfolio, local_user
    from tik.db.session import open_database

    db = open_database(settings)
    with db.sessions() as s:
        create_portfolio(s, local_user(s), Portfolio(name="Portfolio"))
        sec = fund(s)
        s.commit()
        sec_id = sec.id
    db.close()
    return sec_id


def count(settings: Settings, sec_id: int) -> int:
    from tik.db.session import open_database

    db = open_database(settings)
    with db.sessions() as s:
        n = len(maya_rows(s, s.get_one(Security, sec_id)))
    db.close()
    return n


def test_cli_asks_then_stores_without_an_portfolio(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    sec_id = with_fund(settings)
    path = write(tmp_path)
    answers = iter(["n", "y"])
    monkeypatch.setattr("builtins.input", lambda _q: next(answers))
    assert main(["import", str(path), "--portfolio", "Portfolio"]) == 1  # declined
    out = capsys.readouterr().out
    assert "price history of Maya fund (7654321)" in out
    assert "10 day(s), 01/03/2024 - 14/03/2024: of the days this portfolio needs, 10 new, 0 " in out
    assert "skipped: not approved" in out and count(settings, sec_id) == 0
    assert main(["import", str(path), "--portfolio", "Portfolio"]) == 0
    assert "committed" in capsys.readouterr().out and count(settings, sec_id) == 10
    assert LocalRawStore(settings.raw_store).list() == [sha256_hex(FILE) + ".csv"]
    assert (
        main(["import", str(path), "--portfolio", "Portfolio", "--yes"]) == 0
    )  # again: nothing new
    assert "no changes" in capsys.readouterr().out


def test_cli_refuses_what_it_cant_use(
    tmp_path: Path, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    from tik.db.session import open_database

    sec_id = with_fund(settings)
    broken = FILE.replace(b"14.03.2024", b"99.03.2024")
    assert main(["import", str(write(tmp_path, broken)), "--portfolio", "Portfolio", "--yes"]) == 1
    assert "skipped: line" in capsys.readouterr().out
    db = open_database(settings)
    with db.sessions() as session:
        session.get_one(Security, sec_id).currency = "USD"  # assumed: no source
        session.commit()
    db.close()
    assert main(["import", str(write(tmp_path)), "--portfolio", "Portfolio", "--yes"]) == 1
    assert "tik assumed it is traded in USD" in capsys.readouterr().out
    assert count(settings, sec_id) == 0


def test_cli_mismatch_skips_the_file(tmp_path: Path, settings: Settings,
                                     capsys: pytest.CaptureFixture[str]) -> None:  # fmt: skip
    from tik.access import create_portfolio, local_user
    from tik.db.session import open_database

    db = open_database(settings)
    with db.sessions() as s:
        create_portfolio(s, local_user(s), Portfolio(name="Portfolio"))
        stored(s, fund(s), date(2024, 3, 4), PriceSource.FUNDER, "5")
        s.commit()
    db.close()
    assert main(["import", str(write(tmp_path)), "--portfolio", "Portfolio", "--yes"]) == 1
    assert "skipped: 1 day(s) disagree" in capsys.readouterr().out


def test_cli_the_fund_must_be_the_portfolios(
    tmp_path: Path, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    from tik.access import create_portfolio, local_user
    from tik.db.session import open_database

    sec_id = with_fund(settings)  # held by "Portfolio"
    db = open_database(settings)
    with db.sessions() as s:
        create_portfolio(s, local_user(s), Portfolio(name="Other"))
        s.commit()
    db.close()
    path = write(tmp_path)
    assert main(["import", str(path), "--portfolio", "Other", "--yes"]) == 1
    assert "skipped: no security with number 7654321" in capsys.readouterr().out
    assert count(settings, sec_id) == 0
    with pytest.raises(SystemExit, match="no portfolio named 'Nobody'"):
        main(["import", str(path), "--portfolio", "Nobody", "--yes"])


# --- Data Health: funds priced between known prices -----------------------------------------


def gap_book(session: Session, **kw: object) -> tuple[Book, Security]:
    book = Book(session)
    sec = fund(session, held=False, **kw)
    stored(session, sec, date(2024, 1, 5), PriceSource.FUNDER, "10000")
    stored(session, sec, date(2024, 6, 5), PriceSource.FUNDER, "11000")
    book.add(book.account, sec, date(2024, 1, 10), TransactionType.BUY, "10", "-1000")
    book.add(book.account, sec, date(2024, 3, 20), TransactionType.SELL, "-10", "1050")
    return book, sec


def test_a_fund_held_over_estimated_days_is_suggested(session: Session) -> None:
    book, sec = gap_book(session)
    found = price_gaps(session, oid(session), [book.account], TODAY)
    assert len(found) == 1
    g = found[0]
    assert (g.security_id, g.name, g.tase_number) == (sec.id, "Maya fund", ms.MAYA_FUND)
    # Held 10/01 to 20/03; real prices (5/01 and 5/06) reach 10 days only: 16/01 on is estimated.
    assert (g.first, g.last, g.days) == (date(2024, 1, 16), date(2024, 3, 20), 65)
    assert price_gaps(session, oid(session), [], TODAY) == []


def test_a_foreign_funds_number_is_not_a_maya_suggestion(session: Session) -> None:
    """A dollar fund's number is its broker's own (old#567): Maya has no file for it, even when it
    equals a TASE fund's number."""
    book, _ = gap_book(session, currency="USD", price_unit=PriceUnit.MAJOR)
    assert price_gaps(session, oid(session), [book.account], TODAY) == []


def test_exact_prices_over_those_days_end_the_suggestion(
    session: Session, settings: Settings
) -> None:
    book, _ = gap_book(session)
    start, days = date(2024, 1, 10), (date(2024, 3, 20) - date(2024, 1, 10)).days
    exact = {start + timedelta(days=i): D("10100") + i for i in range(days + 2)}
    data = ms.maya_prices_csv(prices=exact)
    maya.commit(session, settings, data, oid(session))
    assert price_gaps(session, oid(session), [book.account], TODAY) == []


def test_a_held_fund_with_no_price_at_all_is_a_suggestion_too(session: Session) -> None:
    """No price and no cost: those days cut the account's history (#39), and the file prices
    them."""
    book = Book(session)
    sec = fund(session, held=False)
    book.add(book.account, sec, date(2024, 1, 10), TransactionType.SECURITY_TRANSFER_IN, "10", "0")
    [g] = price_gaps(session, oid(session), [book.account], TODAY)
    assert (g.first, g.last, g.missing) == (date(2024, 1, 10), TODAY, g.days)


def test_a_fund_valued_at_what_was_paid_is_suggested(session: Session) -> None:
    """Its purchase is its only price: every held day is estimated from it (old#444), and a price
    file would replace them."""
    book = Book(session)
    sec = fund(session, held=False)
    book.add(book.account, sec, date(2024, 1, 10), TransactionType.BUY, "10", "-1000")
    book.add(book.account, sec, date(2024, 3, 20), TransactionType.SELL, "-10", "1050")
    [g] = price_gaps(session, oid(session), [book.account], TODAY)
    assert (g.first, g.last) == (date(2024, 1, 10), date(2024, 3, 20))


def test_a_fund_stored_as_an_etf_is_found_by_how_it_is_priced(session: Session) -> None:
    book, sec = gap_book(session)
    sec.kind = SecurityKind.ETF  # staging's default for a TASE number
    assert (
        len(price_gaps(session, oid(session), [book.account], TODAY)) == 1
    )  # Funder prices are stored
    session.query(Price).filter(Price.source == PriceSource.FUNDER).update(
        {Price.source: PriceSource.MANUAL}
    )
    sec.ticker = "FUNDER"  # no stored Funder prices, but Funder is its source
    assert len(price_gaps(session, oid(session), [book.account], TODAY)) == 1
    sec.ticker = "IS-FF201.TA"  # priced from Yahoo: an ETF, not offered
    assert price_gaps(session, oid(session), [book.account], TODAY) == []


def test_a_bond_is_offered_tases_file_never_mayas(session: Session) -> None:
    """Maya has fund pages only: a bond's file is on TASE's site (#37), even with Funder prices
    stored or the FUNDER ticker."""
    book, sec = gap_book(session)
    assert [g.site for g in price_gaps(session, oid(session), [book.account], TODAY)] == ["maya"]
    sec.kind = SecurityKind.BOND
    sec.ticker = "FUNDER"
    assert [g.site for g in price_gaps(session, oid(session), [book.account], TODAY)] == ["tase"]
    sec.currency = "USD"  # its number is then a broker's own
    assert price_gaps(session, oid(session), [book.account], TODAY) == []


def test_only_funds_with_a_number_are_suggested(session: Session) -> None:
    book, sec = gap_book(session)
    sec.kind = SecurityKind.MONEY_MARKET
    assert len(price_gaps(session, oid(session), [book.account], TODAY)) == 1
    sec.tase_number = None
    assert price_gaps(session, oid(session), [book.account], TODAY) == []


def test_a_fund_still_held_is_checked_through_today(session: Session) -> None:
    book = Book(session)
    sec = fund(session, held=False)
    stored(session, sec, date(2024, 1, 5), PriceSource.FUNDER, "10000")
    stored(session, sec, date(2024, 2, 20), PriceSource.FUNDER, "10100")
    book.add(book.account, sec, date(2024, 1, 10), TransactionType.BUY, "10", "-1000")
    found = price_gaps(session, oid(session), [book.account], date(2024, 3, 1))
    assert [(g.first, g.last) for g in found] == [(date(2024, 1, 16), date(2024, 2, 19))]
    # Past its last price nothing is estimated (no later point): that's a missing price instead.
    assert price_gaps(session, oid(session), [book.account], date(2024, 1, 15)) == []


def test_health_command_names_the_fund_and_the_link(
    session: Session, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    from tik.db.session import open_database

    book, _ = gap_book(session)
    session.commit()
    assert main(["health", "--portfolio", "Portfolio"]) in (0, 1)
    out = capsys.readouterr().out
    assert "to improve: Maya fund (7654321) is priced between known prices on 65 day(s)" in out
    assert "https://maya.tase.co.il/he/funds/mutual-funds/7654321" in out
    assert "tik import FILE" in out
    assert "money-market" not in out
    _.kind = SecurityKind.MONEY_MARKET
    session.commit()
    main(["health", "--portfolio", "Portfolio"])
    assert "a money-market fund: the effect of the estimates is small" in capsys.readouterr().out
    del open_database, book


def test_history_url_uses_israel_midnight_in_utc_for_summer_and_winter() -> None:
    # Summer time (UTC+3) and winter time (UTC+2), the format the portfolio's browser produced.
    assert maya.maya_history_url("7654321", date(2026, 5, 20), date(2026, 11, 20)) == (
        "https://maya.tase.co.il/he/funds/mutual-funds/7654321/historical-data?period=4"
        "&fromDate=2026-05-19T21:00:00.000Z&toDate=2026-11-19T22:00:00.000Z"
    )


def test_history_range_is_a_week_either_side_capped_at_today() -> None:
    assert maya.history_range(date(2024, 1, 16), date(2024, 3, 20), date(2026, 1, 1)) == (
        date(2024, 1, 9),
        date(2024, 3, 27),
    )
    assert maya.history_range(date(2024, 1, 16), date(2024, 3, 20), date(2024, 3, 22)) == (
        date(2024, 1, 9),
        date(2024, 3, 22),
    )


def test_a_money_market_fund_is_marked_so_the_card_says_it_is_not_urgent(
    session: Session,
) -> None:
    book, sec = gap_book(session)
    assert price_gaps(session, oid(session), [book.account], TODAY)[0].money_market is False
    sec.kind = SecurityKind.MONEY_MARKET
    # Its estimated days are still suggested: the file makes them exact, only it isn't urgent.
    found = price_gaps(session, oid(session), [book.account], TODAY)
    assert (found[0].money_market, found[0].days) == (True, 65)
