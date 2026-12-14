"""A rebuild puts each row back on the security its import was matched to (#241): the sequences in
which one failed or moved rows before, and what it does with a file that reads differently now."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select

from tik.db.enums import ClaimField, CurrencySource, PriceUnit, SecurityKind
from tik.db.models import ImportSecurity, Portfolio, Security, Transaction
from tik.demo.delete import delete_portfolio
from tik.importers.base import ParseResult, SecurityRef
from tik.ingest import claims
from tik.ingest.rebuild import rebuild

from .test_claims import (
    ABROAD,
    ALONE_FND,
    BOTH,
    BY_ISIN,
    BY_NUMBER,
    DOLLARS_BY_ISIN,
    IN_DOLLARS,
    ISIN,
    JULY,
    LAST,
    NEXT,
    NO_CURRENCY,
    OTHER_ISIN,
    RENAMED,
    SHEKELS,
    Desk,
    desk,
    listing_beside_dollars,
    merge_listings,
    rebuild_changes_nothing,
    securities_of,
    settle,
    take_back,
    where,
)

__all__ = ["desk"]  # the fixture

pytestmark = pytest.mark.postgres


def gone(desk: Desk, *portfolios: Portfolio) -> None:
    """The portfolio with its imports."""
    for portfolio in portfolios:
        portfolio.hidden_since = datetime.now(UTC)
        desk.session.commit()
        delete_portfolio(desk.session, desk.settings, portfolio.id)


def test_two_listings_of_one_day_whose_only_holder_is_left(desk: Desk) -> None:
    """#200: no currency is stored, so the shekel row could be either one."""
    other, _, dollars = listing_beside_dollars(desk)
    desk.load(other, SHEKELS, ABROAD)
    assert len(desk.held(other)) == 2
    take_back(desk, dollars)
    gone(desk, desk.first, desk.second)
    rebuild_changes_nothing(desk)
    assert len(desk.held(other)) == 2


def test_a_renamed_symbol_whose_file_states_the_currency_on_some_rows(desk: Desk) -> None:
    """#208: its other row names the security with no currency, so it is on the one with the
    ISIN."""
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    desk.load(other, replace(RENAMED, **NO_CURRENCY), RENAMED, trades=True)
    [shared] = desk.held(desk.first)
    assert securities_of(desk, other) == {own, shared}
    settle(desk, "USD")
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("symbol", ["FND", "FNDX"])
def test_a_file_with_dollars_and_a_renamed_symbol_after_two_more_answers(
    desk: Desk, symbol: str
) -> None:
    """#211: the second rebuild, and every later one, stopped on the holdings."""
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    desk.load(other, ABROAD, replace(SHEKELS, symbol=symbol), day=JULY)
    desk.load(other, SHEKELS, RENAMED, day=JULY, trades=True)
    desk.load(desk.first, BY_ISIN, day=JULY)
    settle(desk, "ILS")
    settle(desk, "USD")
    assert own in desk.held(other)
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("recorded", [True, False])
def test_a_replaced_file_by_the_symbol_alone_leaves_no_empty_security(
    desk: Desk, recorded: bool
) -> None:
    """#218: no row says any more where the symbol was. A file saved before tik stored what it was
    matched to gets a security, which the rebuild takes away again."""
    other, own, dollars = listing_beside_dollars(desk)
    desk.load(other, ALONE_FND, trades=True, account="88")
    [replaced] = desk.session.scalars(select(Transaction.import_id))
    take_back(desk, dollars)
    desk.load(other, SHEKELS, day=JULY)
    merge_listings(desk, other)
    desk.load(other, BY_NUMBER, trades=True, account="88")
    matches = select(ImportSecurity.security_id).where(ImportSecurity.import_id == replaced)
    assert desk.session.scalars(matches).all() == [own]
    if not recorded:
        desk.session.execute(delete(ImportSecurity).where(ImportSecurity.import_id == replaced))
        desk.session.commit()
    rebuild_changes_nothing(desk)
    assert desk.session.scalars(matches).all() == ([own] if recorded else [])


def test_two_stated_currencies_without_any_answer(desk: Desk) -> None:
    """#218: every rebuild stopped on the bank's file, which states dollars."""

    def typed(symbol: str, currency: str = "ILS") -> SecurityRef:  # manual history
        return replace(BY_ISIN, key=symbol, isin=None, currency=currency, currency_stated=False)

    numbered = replace(BY_NUMBER, **NO_CURRENCY), replace(BOTH, symbol="FND", currency="USD")
    desk.load(desk.first, typed("FNDX"), typed("FNDX", "USD"), trades=True, day=LAST, account="3")
    desk.load(desk.first, typed("FNDX"), typed("FND"), trades=True, account="3")
    desk.load(desk.second, typed("FNDX"), trades=True, day=LAST, account="3")
    desk.load(desk.first, SHEKELS, ABROAD, day=JULY, account="2", admin=True)
    desk.load(desk.first, *numbered, trades=True, account="1")
    desk.load(desk.first, DOLLARS_BY_ISIN, day=JULY, account="2")
    desk.load(desk.second, ABROAD, day=JULY, account="2")
    rebuild_changes_nothing(desk)


def test_a_question_only_one_portfolio_is_left_with_stays(desk: Desk) -> None:
    """#218: a rebuild answered it without the admin."""
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(BY_NUMBER, symbol="FND", kind=SecurityKind.BOND))
    desk.load(desk.first, replace(BY_NUMBER, key="2222222"))
    assert set(desk.open()) == {(ClaimField.SYMBOL, "FND"), (ClaimField.KIND, "bond")}
    rebuild_changes_nothing(desk)


def test_rows_that_another_release_moved_stay(desk: Desk) -> None:
    """Between two securities that the file names, so only the file tells."""
    desk.load(desk.first, SHEKELS, ABROAD, trades=True)
    rows = desk.session.scalars(select(Transaction)).all()
    one, other = (row.security_id for row in rows)
    assert one != other
    rows[0].security_id, rows[1].security_id = other, one
    desk.session.commit()
    rebuild_changes_nothing(desk)


# --- a file that reads differently after a parser fix -------------------------------------------


def test_another_currency_of_the_only_holder_is_asked_about(desk: Desk) -> None:
    desk.load(desk.first, IN_DOLLARS)
    said = desk.said
    desk.load(desk.first, IN_DOLLARS, day=NEXT)
    before = desk.facts(), where(desk)
    said[0] = BY_NUMBER
    rebuild(desk.session, desk.settings)
    assert (desk.facts(), where(desk)) == before
    assert desk.open(desk.first) == [(ClaimField.CURRENCY, "ILS")]
    rebuild_changes_nothing(desk)
    desk.answer()
    assert desk.number().currency == "ILS"


def test_two_that_turn_out_to_be_one_are_asked_about(desk: Desk) -> None:
    """Also where one portfolio alone holds them: its next such report would merge them."""
    desk.load(desk.first, BY_ISIN, account="1")
    desk.load(desk.first, BY_NUMBER, account="2")
    desk.said[0] = replace(BOTH, symbol="FND")
    before = where(desk)
    rebuild(desk.session, desk.settings)
    assert where(desk) == before and desk.open(desk.first) == [(ClaimField.ISIN, ISIN)]
    assert desk.number().symbol == "FND"  # nobody else's, and nothing said otherwise
    rebuild_changes_nothing(desk)
    desk.answer()
    [only] = desk.session.scalars(select(Security))
    assert (only.isin, only.symbol) == (ISIN, "FND") and len(where(desk)) == 2


def test_what_a_file_doesnt_say_any_more_isnt_asked(desk: Desk) -> None:
    """The question about its other security stays."""
    other = replace(BY_NUMBER, key="2222222")
    desk.load(desk.first, BY_NUMBER, other)
    desk.load(desk.second, IN_DOLLARS, replace(other, symbol="OTH"))
    assert set(desk.open()) == {(ClaimField.CURRENCY, "USD"), (ClaimField.SYMBOL, "OTH")}
    desk.said[0] = BY_NUMBER
    rebuild(desk.session, desk.settings)
    assert desk.open() == [(ClaimField.SYMBOL, "OTH")]
    rebuild_changes_nothing(desk)


def test_a_missing_fact_is_filled_in_for_the_only_holder(desk: Desk) -> None:
    desk.load(desk.first, replace(BY_NUMBER, **NO_CURRENCY))
    desk.said[0] = replace(BOTH, symbol="FND", kind=SecurityKind.BOND)
    rebuild(desk.session, desk.settings)
    fund = desk.number()
    assert (fund.isin, fund.symbol, fund.currency) == (ISIN, "FND", "ILS")
    assert fund.currency_source is CurrencySource.REPORT and fund.kind is SecurityKind.BOND
    assert desk.open() == []
    rebuild_changes_nothing(desk)


def test_another_kind_is_still_about_the_same_security(desk: Desk) -> None:
    """Also where nothing else would tell its two listings apart (as in #200)."""
    other, _, dollars = listing_beside_dollars(desk)
    desk.load(other, SHEKELS, ABROAD)
    take_back(desk, dollars)
    gone(desk, desk.first, desk.second)
    before = where(desk)
    desk.said[:] = [replace(said, kind=SecurityKind.BOND) for said in desk.said]
    rebuild(desk.session, desk.settings)
    assert where(desk) == before
    kinds = {s.kind for s in desk.session.scalars(select(Security)) if s.id in desk.held(other)}
    assert kinds == {SecurityKind.BOND}
    rebuild_changes_nothing(desk)


def test_a_row_that_now_reads_as_another_rows_listing_is_one_of_its_own(desk: Desk) -> None:
    """A day holds one row of a security, and the other row is matched to the one with the ISIN."""
    desk.load(desk.first, replace(BOTH, currency="USD"), account="1")
    desk.load(desk.first, RENAMED, ABROAD, account="2", day=JULY)
    [own] = desk.held(desk.first) - {desk.number().id}
    desk.said[0] = replace(RENAMED, currency="USD")
    rebuild(desk.session, desk.settings)
    [renamed] = desk.held(desk.first) - {desk.number().id}
    assert renamed != own
    fund = desk.session.get_one(Security, renamed)
    assert (fund.symbol, fund.currency, fund.isin) == ("FNDX", "USD", None)
    rebuild_changes_nothing(desk)


def without_matches(desk: Desk) -> None:
    """As if every report was saved before tik stored what it was matched to."""
    desk.session.execute(delete(ImportSecurity))
    desk.session.commit()


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("trades", [True, False])
@pytest.mark.parametrize(
    ("was", "now"),
    [
        (replace(BY_NUMBER, key="2222222"), BY_NUMBER),
        (replace(BY_ISIN, isin=OTHER_ISIN, key=OTHER_ISIN), BY_ISIN),
        (SHEKELS, ABROAD),
        (SHEKELS, replace(SHEKELS, price_unit=PriceUnit.AGOROT)),
        (replace(ALONE_FND, key="OLD", symbol="OLD"), ALONE_FND),
    ],
)
def test_a_row_that_was_misread_moves_to_what_its_file_names(
    desk: Desk, was: SecurityRef, now: SecurityRef, trades: bool, stored: bool
) -> None:
    """Also where only the row itself, by its figures or its id, says what it was matched to."""
    service, imp_id = desk.stage(desk.first, was, trades=trades)
    [*_, (data, read)] = desk.reports.items()

    def with_ids() -> ParseResult:
        result = read()
        for t in result.transactions:
            t.external_id = "T1"
        return result

    desk.reports[data] = with_ids
    service.commit(imp_id)
    desk.session.commit()
    [(_, before)] = where(desk)
    if not stored:
        without_matches(desk)
    desk.said[0] = now
    rebuild(desk.session, desk.settings)
    [(_, after)] = where(desk)
    assert after != before
    security = desk.session.get_one(Security, after)
    assert security.currency == now.currency and security.price_unit is now.price_unit
    assert now.key.isdigit() == (security.tase_number is not None)
    rebuild_changes_nothing(desk)


def test_facts_that_a_fix_reads_come_to_a_security_matched_by_its_rows(desk: Desk) -> None:
    desk.load(desk.first, replace(BY_NUMBER, **NO_CURRENCY))
    without_matches(desk)
    desk.said[0] = replace(BOTH, currency="USD", symbol="FND")
    rebuild(desk.session, desk.settings)
    fund = desk.number()
    assert (fund.isin, fund.symbol, fund.currency) == (ISIN, "FND", "USD")
    rebuild_changes_nothing(desk)


def test_a_currency_that_was_only_assumed_before_is_asked_about(desk: Desk) -> None:
    """Where the stored matches don't say that the report was saved on the security."""
    desk.load(desk.first, IN_DOLLARS)
    desk.load(desk.second, replace(BY_NUMBER, currency_stated=False))
    assert desk.open() == []
    without_matches(desk)
    before = desk.facts(), where(desk)
    desk.said[0] = BY_NUMBER
    rebuild(desk.session, desk.settings)
    assert (desk.facts(), where(desk)) == before
    assert desk.open(desk.second) == [(ClaimField.CURRENCY, "ILS")]
    rebuild_changes_nothing(desk)


def test_two_rows_that_both_read_differently_stay_two_listings(desk: Desk) -> None:
    desk.load(desk.second, SHEKELS)
    unnamed = replace(ABROAD, symbol=None, key=ISIN)
    desk.load(desk.first, unnamed, ABROAD)
    assert len(desk.held(desk.first)) == 2
    desk.said[:] = [replace(ref, currency="ILS") for ref in desk.said]
    rebuild(desk.session, desk.settings)
    assert len(desk.held(desk.first)) == 2
    rebuild_changes_nothing(desk)


def test_a_listing_moves_when_its_isin_was_misread(desk: Desk) -> None:
    """The listing has no ISIN of its own to say so."""
    desk.load(desk.second, SHEKELS)
    desk.load(desk.first, ABROAD)
    [listing] = desk.held(desk.first)
    without_matches(desk)
    desk.said[0] = replace(ABROAD, isin=OTHER_ISIN)
    rebuild(desk.session, desk.settings)
    [after] = desk.held(desk.first)
    assert after != listing
    assert desk.session.get_one(Security, after).isin == OTHER_ISIN
    rebuild_changes_nothing(desk)


def test_a_kind_that_only_a_fix_reads_comes_to_a_security_matched_by_its_rows(desk: Desk) -> None:
    desk.load(desk.first, replace(BY_NUMBER, kind=None))
    number = desk.number()
    number.kind = SecurityKind.STOCK  # (what tik derives)
    desk.session.commit()
    without_matches(desk)
    desk.said[0] = replace(BY_NUMBER, kind=SecurityKind.BOND)
    rebuild(desk.session, desk.settings)
    assert desk.number().kind is SecurityKind.BOND
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("ref", [BY_NUMBER, BY_ISIN])
def test_a_match_stands_against_rows_on_another_number(desk: Desk, ref: SecurityRef) -> None:
    """A release without the table, after a rollback, read the file as it did before the fix."""
    desk.load(desk.first, ref, trades=True)
    desk.load(desk.second, replace(ref, key="2222222", isin=OTHER_ISIN))
    row = desk.session.scalars(select(Transaction)).one()
    right, [wrong] = row.security_id, desk.held(desk.second)
    assert right != wrong
    row.security_id = wrong
    desk.session.commit()
    rebuild(desk.session, desk.settings)
    assert desk.session.scalars(select(Transaction.security_id)).all() == [right]
    rebuild_changes_nothing(desk)


# --- answers ------------------------------------------------------------------------------------


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize(
    ("says", "field"),
    [
        (BOTH, ClaimField.ISIN),
        (replace(BY_NUMBER, symbol="FND"), ClaimField.SYMBOL),
        (replace(IN_DOLLARS, price_unit=PriceUnit.AGOROT), ClaimField.CURRENCY),
        (replace(BY_NUMBER, kind=SecurityKind.BOND), ClaimField.KIND),
    ],
)
def test_an_answer_taken_back_after_a_rebuild_asks_again(
    desk: Desk, says: SecurityRef, field: ClaimField, again: bool
) -> None:
    """#152: the report still says it; also one saved since (`again`)."""
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, says)
    asked, facts = desk.open(), desk.facts()
    assert [f for f, _ in asked] == [field]
    claim = desk.answer()
    if again:
        desk.load(desk.second, says)
    rebuild_changes_nothing(desk)
    claims.undo(desk.session, claim)
    desk.session.commit()
    assert desk.open() == asked and desk.facts() == facts
    rebuild_changes_nothing(desk)
