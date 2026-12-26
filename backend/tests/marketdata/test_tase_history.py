"""A bond's price history from TASE's site: parsing, which bond it is for, the checks against stored
prices, the commit and the CLI. Invented values."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import Settings
from tik.db.enums import PriceSource, PriceUnit, SecurityKind
from tik.db.models import Portfolio, Price, PriceFile, Security
from tik.ingest.merge_securities import merge_security
from tik.ingest.raw_store import LocalRawStore, RawStore, sha256_hex
from tik.marketdata import price_files, tase_history
from tik.marketdata.prices import load_table
from tik.marketdata.tase_history import NoBond, TaseFileError, UnknownChoice, WhichBond

from ..synthetic import make_synthetic as ms
from .test_maya import fund, held_by_another, oid, stored
from .test_prices import holding, security

FILE = ms.tase_history_csv()
FIRST, LAST = ms.TASE_DAYS[0], ms.TASE_DAYS[-1]
THURSDAY, SATURDAY = date(2024, 3, 7), date(2024, 3, 9)


def bond(session: Session, number: str = ms.TASE_BOND, name: str = "Bond", held: bool = True,
         **kw: object) -> Security:  # fmt: skip
    sec = security(tase_number=number, name=name, **({"kind": SecurityKind.BOND} | kw))
    session.add(sec)
    session.flush()
    if held:
        holding(session, sec, date(2024, 1, 1), None)
    return sec


def tase_rows(session: Session, sec: Security) -> dict[date, D]:
    rows = session.scalars(
        select(Price).where(Price.security_id == sec.id, Price.source == PriceSource.TASE_FILE)
    )
    return {p.date: p.close for p in rows}


def edited(old: str, new: str) -> bytes:
    text = FILE.decode("utf-8-sig")
    assert old in text
    return text.replace(old, new).encode("utf-8-sig")


# --- parsing -------------------------------------------------------------------------------------


def test_the_raw_close_is_read_never_the_adjusted_one() -> None:
    parsed = tase_history.parse(FILE)
    assert parsed.name == ms.TASE_BOND_NAME
    assert parsed.prices == ms.TASE_PRICES
    assert tase_history.parse(FILE + b"\r\n").prices == ms.TASE_PRICES  # a blank last line
    assert (Path(ms.__file__).parent / "tase_bond_prices.csv").read_bytes() == FILE


def test_a_row_may_leave_out_the_last_five_columns() -> None:
    rows = FILE.decode("utf-8-sig").split("\r\n")[3:-1]
    assert [len(r.split(",")) for r in rows] == [19] * 7 + [14] * 3
    assert tase_history.parse(FILE).prices == ms.TASE_PRICES
    for short in (0, len(ms.TASE_DAYS)):
        assert tase_history.parse(ms.tase_history_csv(short=short)).prices == ms.TASE_PRICES


@pytest.mark.parametrize("count", [13, 15, 18, 20])
@pytest.mark.parametrize("line", [4, 13])  # a full row, and a short one
def test_a_row_of_any_other_length_is_refused(count: int, line: int) -> None:
    lines = FILE.decode("utf-8-sig").split("\r\n")
    cells = [*lines[line - 1].split(","), *[""] * 6][:count]
    lines[line - 1] = ",".join(cells)
    with pytest.raises(TaseFileError) as e:
        tase_history.parse("\r\n".join(lines).encode("utf-8-sig"))
    assert e.value.reason == "columns"
    assert e.value.params == {"line": line, "count": count, "expected": 19}


def test_a_name_with_a_comma_and_a_quoted_or_missing_title_name() -> None:
    title = f"{tase_history.TITLE} {ms.TASE_BOND_NAME}"
    assert tase_history.parse(edited(title, f"{title}, ב")).name == f"{ms.TASE_BOND_NAME}, ב"
    quoted = edited(title, f'"{title}"')
    assert tase_history.looks_like_tase_history(quoted)
    assert tase_history.parse(quoted).name == ms.TASE_BOND_NAME
    assert tase_history.parse(edited(title, tase_history.TITLE)).name == ""


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"\xff\xfe\xfa", "encoding"),
        (b"", "title"),
        (b"a,b\r\n", "title"),
        (FILE + b"x" * 200_000, "unreadable"),
        (edited("מתאריך", "עד"), "range"),
        (edited("מתאריך 03/03", "מתאריך 33/03"), "range"),
        (edited("סוג האקס", "סוג"), "tase_header"),
        (edited("14/03/2024,", "14.03.2024,"), "date"),
        (edited("14/03/2024,", "14/03/2999,"), "future"),
        (edited("14/03/2024,", "15/03/2024,"), "outside_range"),
        (edited("14/03/2024,", "13/03/2024,"), "duplicate"),
        (edited("99.2051,", ""), "columns"),
        (edited("99.2051,שער נעילה,", "99.2051,שער בסיס,"), "price_type"),
        (edited("שער נעילה,102.2733", "שער נעילה,abc"), "price"),
        (edited("שער נעילה,102.2733", "שער נעילה,"), "price"),
        (edited("שער נעילה,102.2733", "שער נעילה,0.0000"), "not_positive"),
        (edited("שער נעילה,102.2733", "שער נעילה,1" + "0" * 20), "too_large"),
        ("\r\n".join(FILE.decode("utf-8-sig").split("\r\n")[:3]).encode(), "no_prices"),
    ],
)  # fmt: skip
def test_anything_unexpected_is_refused(data: bytes, reason: str) -> None:
    with pytest.raises(TaseFileError) as e:
        tase_history.parse(data)
    assert e.value.reason == reason


# --- which bond ----------------------------------------------------------------------------------


def test_the_name_in_the_title_tells_the_bond(session: Session) -> None:
    bond(session, "1199974", "Another")
    named = bond(session, name=ms.TASE_BOND_NAME)
    found = tase_history.preview(session, FILE, oid(session))
    assert (found.security_id, found.title) == (named.id, ms.TASE_BOND_NAME)
    assert [w.code for w in found.warnings] == [
        "price_file_unchecked"
    ]  # no report's price to check


def test_the_price_a_report_states_tells_the_bond(session: Session) -> None:
    """To the digit: one that is only near it (many bonds trade near each other) isn't enough."""
    near, right = bond(session, "1199974", "Another"), bond(session)
    holding(session, near, THURSDAY, "101.75")  # the file has 101.7048: within a tenth of a percent
    with pytest.raises(WhichBond) as e:
        tase_history.preview(session, FILE, oid(session))
    assert [c.security_id for c in e.value.candidates] == [near.id, right.id]
    holding(session, right, THURSDAY, "101.70")
    found = tase_history.preview(session, FILE, oid(session))
    assert found.security_id == right.id and found.warnings == []
    holding(session, near, THURSDAY + timedelta(days=3), "101.82")  # that day's price: both now
    with pytest.raises(WhichBond):
        tase_history.preview(session, FILE, oid(session))


def test_a_name_another_bonds_prices_deny_is_asked_about(session: Session) -> None:
    """Names are cut short, so two bonds can share one."""
    named, stated = bond(session, name=ms.TASE_BOND_NAME), bond(session, "1199974", "Another")
    holding(session, stated, THURSDAY, "101.70")
    with pytest.raises(WhichBond) as e:
        tase_history.preview(session, FILE, oid(session))
    assert [c.security_id for c in e.value.candidates] == [named.id, stated.id]
    assert tase_history.preview(session, FILE, oid(session), named.id).security_id == named.id


def test_only_a_bond_of_the_portfolios_own_with_a_tase_number_is_a_candidate(
    session: Session,
) -> None:
    fund = bond(session, "1199974", ms.TASE_BOND_NAME, kind=SecurityKind.MUTUAL_FUND)
    bond(session, "1199966", ms.TASE_BOND_NAME, currency="USD")  # a broker's own number
    bond(session, "1199941", ms.TASE_BOND_NAME, currency=None)  # and this one's may be
    unheld = bond(session, "1199958", ms.TASE_BOND_NAME, held=False)
    with pytest.raises(NoBond):
        tase_history.preview(session, FILE, oid(session))
    bond(session)
    for other in (fund, unheld):
        with pytest.raises(UnknownChoice):
            tase_history.preview(session, FILE, oid(session), other.id)


def test_a_file_none_of_the_bonds_agrees_with_is_refused(session: Session) -> None:
    first = bond(session)
    holding(session, first, THURSDAY, "98.5")
    [wrong] = tase_history.preview(session, FILE, oid(session)).mismatches
    assert (wrong.day, wrong.file_price, wrong.source) == (
        THURSDAY, ms.TASE_PRICES[THURSDAY], "holdings_report")  # fmt: skip
    holding(session, bond(session, "1199974", "Another"), THURSDAY, "97")
    with pytest.raises(TaseFileError) as e:
        tase_history.preview(session, FILE, oid(session))
    assert e.value.reason == "no_match"


# --- the checks ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "price", "unit", "agrees"),
    [
        (THURSDAY, "101.70", PriceUnit.AGOROT, True),
        (THURSDAY, "1.0170", PriceUnit.MAJOR, True),
        (THURSDAY, "101.70", PriceUnit.MAJOR, False),  # the wrong unit
        (SATURDAY, "101.70", PriceUnit.AGOROT, True),  # no trading: Thursday's price
        (SATURDAY, "98.5", PriceUnit.AGOROT, False),
        (THURSDAY, "101.36", PriceUnit.AGOROT, True),  # the bank's price is from Monday
        (THURSDAY, "102.27", PriceUnit.AGOROT, False),  # a later day's price
    ],
)
def test_a_reports_price_is_the_closing_price_of_its_week(
    session: Session, day: date, price: str, unit: PriceUnit, agrees: bool
) -> None:
    sec = bond(session)
    holding(session, sec, day, price).price_unit = unit
    session.flush()
    found = tase_history.preview(session, FILE, oid(session), sec.id)
    assert ([m.day for m in found.mismatches], found.agreeing_days) == (
        ([], 1) if agrees else ([THURSDAY], 0)
    )


def test_a_report_from_outside_the_files_days_says_nothing(session: Session) -> None:
    sec = bond(session)
    holding(session, sec, FIRST - timedelta(days=1), "98")
    holding(session, sec, LAST + timedelta(days=1), "98")
    found = tase_history.preview(session, FILE, oid(session), sec.id)
    assert found.mismatches == [] and [w.code for w in found.warnings] == ["price_file_unchecked"]


def test_yahoos_last_trade_may_differ_but_not_by_much(session: Session) -> None:
    """Yahoo's close of a bond is its last trade, several percent off for a thin one."""
    sec = bond(session)
    stored(session, sec, THURSDAY, PriceSource.YFINANCE, "105")
    found = tase_history.preview(session, FILE, oid(session), sec.id)
    assert found.mismatches == [] and (found.new_days, found.agreeing_days) == (10, 0)
    stored(session, sec, FIRST, PriceSource.YFINANCE, "140")
    found = tase_history.preview(session, FILE, oid(session), sec.id)
    assert [(m.day, m.source) for m in found.mismatches] == [(FIRST, "yfinance")]


def test_the_preview_never_shows_how_far_back_another_holders_prices_go(
    session: Session, settings: Settings
) -> None:
    sec = bond(session)  # held here since January
    late = held_by_another(session, sec, date(2024, 3, 20))  # needs the days from 10/03 on
    before = tase_history.preview(session, FILE, late, sec.id)
    assert (before.rows, before.new_days, before.already_stored) == (10, 5, 0)
    stored(session, sec, FIRST, PriceSource.TASE_FILE, "50")
    assert tase_history.preview(session, FILE, late, sec.id) == before
    with pytest.raises(TaseFileError) as e:  # saving checks every day
        tase_history.commit(session, settings, FILE, late, sec.id)
    assert (e.value.reason, e.value.params["day"]) == ("mismatch", FIRST.isoformat())


# --- saving --------------------------------------------------------------------------------------


def test_commit_stores_the_days_and_keeps_the_file(session: Session, settings: Settings) -> None:
    sec = bond(session, name=ms.TASE_BOND_NAME)
    found = price_files.commit(session, settings, FILE, oid(session))
    assert found.new_days == 10 and tase_rows(session, sec) == ms.TASE_PRICES
    assert LocalRawStore(settings.raw_store).list() == [sha256_hex(FILE) + ".csv"]
    assert [r.security_id for r in session.scalars(select(PriceFile))] == [sec.id]
    assert sec.kind is SecurityKind.BOND  # not a fund because a file prices it
    quote = load_table(session, sec, oid(session)).quote(THURSDAY)
    assert quote.price == ms.TASE_PRICES[THURSDAY] / 100 and not quote.approximate
    again = tase_history.commit(session, settings, FILE, oid(session))
    assert (again.new_days, again.already_stored, again.warnings) == (0, 10, [])


def test_a_newer_file_adds_its_days_and_a_changed_day_refuses_it(
    session: Session, settings: Settings
) -> None:
    sec = bond(session, name=ms.TASE_BOND_NAME)
    tase_history.commit(session, settings, FILE, oid(session))
    more = ms.TASE_PRICES | {date(2024, 3, 17): D("102.4")}
    found = tase_history.commit(session, settings, ms.tase_history_csv(prices=more), oid(session))
    assert (found.new_days, found.already_stored) == (1, 10)
    changed = ms.tase_history_csv(prices=more | {LAST: D("102.2734")})
    assert [m.source for m in tase_history.preview(session, changed, oid(session)).mismatches] == [
        "tase_file"
    ]
    with pytest.raises(TaseFileError):
        tase_history.commit(session, settings, changed, oid(session))
    assert tase_rows(session, sec) == more


def test_a_file_saved_for_one_bond_isnt_saved_for_another(
    session: Session, settings: Settings
) -> None:
    first, second = bond(session), bond(session, "1199974", "Another")
    tase_history.commit(session, settings, FILE, oid(session), first.id)
    assert tase_history.preview(session, FILE, oid(session)).security_id == first.id
    with pytest.raises(TaseFileError) as e:
        tase_history.commit(session, settings, FILE, oid(session), second.id)
    assert e.value.reason == "other_security" and tase_rows(session, second) == {}


def test_an_earlier_files_days_are_no_evidence_for_the_next_file(
    session: Session, settings: Settings
) -> None:
    """A Sunday report prints Thursday's price, which the first file stored: that says nothing of a
    second file from Sunday on, which may be another bond's."""
    first = bond(session, name=ms.TASE_BOND_NAME)
    week = {d: p for d, p in ms.TASE_PRICES.items() if d <= THURSDAY}
    tase_history.commit(session, settings, ms.tase_history_csv(prices=week), oid(session))
    sunday = date(2024, 3, 10)
    holding(session, first, sunday, "101.70")
    wrong = {d: D("151") for d in ms.TASE_PRICES if d >= sunday}
    file = ms.tase_history_csv("אחר", wrong)
    alone = tase_history.preview(session, file, oid(session), first.id)
    assert (alone.mismatches, alone.agreeing_days) == ([], 0)
    assert [w.code for w in alone.warnings] == ["price_file_unchecked"]
    bond(session, "1199974", "Another")
    with pytest.raises(WhichBond):
        tase_history.preview(session, file, oid(session))


def test_a_file_saved_for_a_bond_no_longer_held_isnt_another_ones(
    session: Session, settings: Settings
) -> None:
    first, second = bond(session), bond(session, "1199974", "Another")
    tase_history.commit(session, settings, FILE, oid(session), first.id)
    first.kind = SecurityKind.ETF  # no candidate any more, but its prices are stored
    for chosen in (None, second.id):
        with pytest.raises(TaseFileError) as e:
            tase_history.commit(session, settings, FILE, oid(session), chosen)
        assert (e.value.reason, e.value.params["security_id"]) == ("other_security", first.id)
    assert tase_rows(session, second) == {}


def test_two_portfolios_cant_save_one_file_for_two_bonds(
    session: Session, settings: Settings
) -> None:
    first = bond(session)
    tase_history.commit(session, settings, FILE, oid(session), first.id)
    second = bond(session, "1199974", "Another", held=False)
    late = held_by_another(session, second, date(2024, 3, 20))
    with pytest.raises(TaseFileError) as e:
        tase_history.commit(session, settings, FILE, late, second.id)
    assert (e.value.reason, e.value.params) == ("saved_elsewhere", {})  # not whose, nor which
    assert tase_rows(session, second) == {}


@pytest.mark.postgres
def test_two_requests_for_two_bonds_never_store_unrecorded_days(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other request saves the file for another bond while this one, its checks done, keeps the
    file."""
    first, second = bond(session).id, bond(session, "1199974", "Another").id
    pid = oid(session)
    session.commit()
    real = tase_history.raw_store

    def other_first(settings: Settings) -> RawStore:
        monkeypatch.setattr(tase_history, "raw_store", real)
        with Session(session.get_bind()) as other:
            tase_history.commit(other, settings, FILE, pid, first, backup=False)
            other.commit()
        return real(settings)

    monkeypatch.setattr(tase_history, "raw_store", other_first)
    with pytest.raises(TaseFileError) as e:
        tase_history.commit(session, settings, FILE, pid, second, backup=False)
    session.rollback()
    assert (e.value.reason, e.value.params["security_id"]) == ("other_security", first)
    assert len(tase_rows(session, session.get_one(Security, first))) == 10
    assert tase_rows(session, session.get_one(Security, second)) == {}
    assert price_files.price_file_problems(session, settings) == []


# --- another bond, and taking a file back ---------------------------------------------------------


def possible(session: Session, file: bytes = FILE) -> list[int]:
    found = tase_history.preview(session, file, oid(session))
    listed = tase_history.possible_securities(session, file, oid(session), found)
    return [c.security_id for c in listed]


def test_a_matched_file_lists_the_bonds_it_could_be_for(
    session: Session, settings: Settings
) -> None:
    named = bond(session, name=ms.TASE_BOND_NAME)
    assert possible(session) == []  # there is no other
    denied = bond(session, "1199966", "Denied")
    holding(session, denied, THURSDAY, "98.5")
    assert possible(session) == []
    other = bond(session, "1199974", "Another")
    assert possible(session) == [named.id, other.id]
    holding(session, named, THURSDAY, "98.5")  # named, but its report disagrees: only the other
    assert possible(session) == [other.id]
    tase_history.commit(session, settings, FILE, oid(session), other.id)
    assert possible(session) == []  # saved: to be taken back first


def test_a_file_taken_back_can_be_saved_for_the_right_bond(
    session: Session, settings: Settings
) -> None:
    wrong, right = bond(session, name=ms.TASE_BOND_NAME), bond(session, "1199974", "Right")
    stored(session, wrong, FIRST, PriceSource.MANUAL, "5")
    tase_history.commit(session, settings, FILE, oid(session))
    key = sha256_hex(FILE)
    (saved,) = price_files.saved_files(session, oid(session))
    assert (saved.sha256, saved.security.id) == (key, wrong.id)
    price_files.take_back(session, settings, key, oid(session))
    assert tase_rows(session, wrong) == {}
    assert len(session.scalars(select(Price)).all()) == 1  # the manual price stays
    assert price_files.saved_files(session, oid(session)) == []
    assert price_files.price_file_problems(session, settings) == []
    assert price_files.replay_price_files(session, settings) == 0
    with pytest.raises(price_files.NotSavedError):
        price_files.take_back(session, settings, key, oid(session))
    tase_history.commit(session, settings, FILE, oid(session), right.id)
    assert tase_rows(session, right) == ms.TASE_PRICES


def test_days_another_saved_file_has_stay(session: Session, settings: Settings) -> None:
    """What stays is what a rebuild stores again: nothing is unrecorded, and nothing is missing."""
    sec = bond(session, name=ms.TASE_BOND_NAME)
    week = {d: p for d, p in ms.TASE_PRICES.items() if d <= THURSDAY}
    early = ms.tase_history_csv(prices=week)
    tase_history.commit(session, settings, FILE, oid(session))
    tase_history.commit(session, settings, early, oid(session))  # it stores no day of its own
    price_files.take_back(session, settings, sha256_hex(FILE), oid(session))
    assert tase_rows(session, sec) == week
    assert price_files.price_file_problems(session, settings) == []
    price_files.replay_price_files(session, settings)
    assert tase_rows(session, sec) == week


def test_the_same_file_saved_by_another_portfolio_keeps_every_day(
    session: Session, settings: Settings
) -> None:
    sec = bond(session, name=ms.TASE_BOND_NAME)
    theirs = held_by_another(session, sec, date(2024, 1, 1))
    for portfolio in (oid(session), theirs):
        tase_history.commit(session, settings, FILE, portfolio)
    price_files.take_back(session, settings, sha256_hex(FILE), oid(session))
    assert tase_rows(session, sec) == ms.TASE_PRICES
    assert [r.portfolio_id for r in session.scalars(select(PriceFile))] == [theirs]
    with pytest.raises(price_files.NotSavedError):  # never another portfolio's
        price_files.take_back(session, settings, sha256_hex(FILE), oid(session))


def test_nothing_goes_while_another_of_the_bonds_files_cant_be_read(
    session: Session, settings: Settings
) -> None:
    sec = bond(session, name=ms.TASE_BOND_NAME)
    more = ms.tase_history_csv(prices=ms.TASE_PRICES | {date(2024, 3, 17): D("102.4")})
    for file in (FILE, more):
        tase_history.commit(session, settings, file, oid(session))
    LocalRawStore(settings.raw_store).delete(sha256_hex(more) + ".csv")
    for file in (FILE, more):
        with pytest.raises(price_files.PriceFileError):
            price_files.take_back(session, settings, sha256_hex(file), oid(session))
    assert len(tase_rows(session, sec)) == 11
    assert len(session.scalars(select(PriceFile)).all()) == 2


def test_a_funds_file_isnt_taken_back(session: Session, settings: Settings) -> None:
    """Its file says the fund's number, so it is never another's."""
    sec = fund(session)
    price_files.commit(session, settings, ms.maya_prices_csv(), oid(session))
    assert price_files.saved_files(session, oid(session)) == []
    with pytest.raises(price_files.NotSavedError):
        price_files.take_back(session, settings, sha256_hex(ms.maya_prices_csv()), oid(session))
    assert session.scalars(select(Price).where(Price.security_id == sec.id)).first() is not None


@pytest.mark.postgres
def test_a_file_saved_while_another_is_taken_back_keeps_its_days(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first file is taken back while the second, its checks done, is being saved."""
    sec_id, pid = bond(session, name=ms.TASE_BOND_NAME).id, oid(session)
    tase_history.commit(session, settings, FILE, pid, backup=False)
    session.commit()
    real = tase_history.raw_store
    more = ms.TASE_PRICES | {date(2024, 3, 17): D("102.4")}

    def taken_back_first(settings: Settings) -> RawStore:
        monkeypatch.setattr(tase_history, "raw_store", real)
        with Session(session.get_bind()) as other:
            price_files.take_back(other, settings, sha256_hex(FILE), pid)
            other.commit()
        return real(settings)

    monkeypatch.setattr(tase_history, "raw_store", taken_back_first)
    file = ms.tase_history_csv(prices=more)
    tase_history.commit(session, settings, file, pid, backup=False)
    session.commit()
    assert tase_rows(session, session.get_one(Security, sec_id)) == more
    assert price_files.price_file_problems(session, settings) == []


@pytest.mark.postgres
def test_two_files_that_disagree_are_never_both_saved(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another file of the bond is saved while this one, its checks done, is being saved."""
    sec_id, pid = bond(session, name=ms.TASE_BOND_NAME).id, oid(session)
    session.commit()
    real = tase_history.raw_store

    def other_first(settings: Settings) -> RawStore:
        monkeypatch.setattr(tase_history, "raw_store", real)
        with Session(session.get_bind()) as other:
            tase_history.commit(other, settings, FILE, pid, backup=False)
            other.commit()
        return real(settings)

    monkeypatch.setattr(tase_history, "raw_store", other_first)
    wrong = {day: D("999") for day in [*ms.TASE_PRICES, date(2024, 3, 17)]}
    with pytest.raises(TaseFileError) as e:
        tase_history.commit(session, settings, ms.tase_history_csv(prices=wrong), pid, backup=False)
    session.rollback()
    assert (e.value.reason, e.value.params["count"]) == ("mismatch", 10)
    assert tase_rows(session, session.get_one(Security, sec_id)) == ms.TASE_PRICES
    assert len(session.scalars(select(PriceFile)).all()) == 1


@pytest.mark.postgres
def test_a_bond_merged_away_while_its_file_is_saved_is_unknown(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    survivor, gone = bond(session).id, bond(session, "1199974", "Another", held=False).id
    holding(session, session.get_one(Security, gone), date(2024, 1, 2), None)
    pid = oid(session)
    session.commit()
    real = tase_history.raw_store

    def merged_first(settings: Settings) -> RawStore:
        monkeypatch.setattr(tase_history, "raw_store", real)
        with Session(session.get_bind()) as other:
            merge_security(other, other.get_one(Security, gone), other.get_one(Security, survivor))
            other.commit()
        return real(settings)

    monkeypatch.setattr(tase_history, "raw_store", merged_first)
    with pytest.raises(UnknownChoice):
        tase_history.commit(session, settings, FILE, pid, gone, backup=False)
    session.rollback()
    assert session.scalars(select(PriceFile)).all() == []


def test_after_a_merge_the_days_that_stay_get_the_other_files_prices(
    session: Session, settings: Settings
) -> None:
    survivor, duplicate = bond(session), bond(session, "1199974", "Another", held=False)
    holding(session, duplicate, date(2024, 1, 2), None)
    wrong = ms.tase_history_csv(prices={d: D("151") for d in [*ms.TASE_PRICES, date(2024, 3, 17)]})
    tase_history.commit(session, settings, wrong, oid(session), survivor.id)
    tase_history.commit(session, settings, FILE, oid(session), duplicate.id)
    merge_security(session, duplicate, survivor)
    session.flush()
    session.expire_all()
    assert set(tase_rows(session, survivor).values()) == {D("151")}
    price_files.take_back(session, settings, sha256_hex(wrong), oid(session))
    assert tase_rows(session, survivor) == ms.TASE_PRICES
    assert price_files.price_file_problems(session, settings) == []


def test_two_requests_take_a_file_back_once(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    bond(session, name=ms.TASE_BOND_NAME)
    pid, key = oid(session), sha256_hex(FILE)
    tase_history.commit(session, settings, FILE, pid, backup=False)
    session.commit()

    def other_first(*_: object) -> None:
        monkeypatch.setattr(price_files, "backup_database", lambda *_: None)
        with Session(session.get_bind()) as other:
            price_files.take_back(other, settings, key, pid)
            other.commit()

    monkeypatch.setattr(price_files, "backup_database", other_first)
    with pytest.raises(price_files.NotSavedError):
        price_files.take_back(session, settings, key, pid)


# --- the CLI -------------------------------------------------------------------------------------


def test_cli_asks_which_bond_when_it_cant_tell(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    from tik.access import create_portfolio, local_user
    from tik.db.session import open_database

    db = open_database(settings)
    with db.sessions() as s:
        create_portfolio(s, local_user(s), Portfolio(name="Portfolio"))
        bond(s)
        second = bond(s, "1199974", "Another").id
        s.commit()
    path = tmp_path / "bond.csv"
    path.write_bytes(FILE)
    command = ["import", str(path), "--portfolio", "Portfolio"]
    assert main([*command, "--yes"]) == 1  # nobody to ask
    assert "which of these is it?" in capsys.readouterr().out
    answers = iter(["", "3", "2", "y"])
    monkeypatch.setattr("builtins.input", lambda _q: next(answers))
    assert main(command) == 1 and main(command) == 1
    assert main(command) == 0
    out = capsys.readouterr().out
    assert "2. Another (1199974)" in out and "Another (1199974), TASE file" in out
    assert f"the file's title: {ms.TASE_BOND_NAME}" in out and "committed" in out
    with db.sessions() as s:
        assert len(tase_rows(s, s.get_one(Security, second))) == 10
    db.close()
