"""A new report goes where the portfolio's reports that use the same names are (#242): the sequences
that went wrong while that was worked out from rows and files."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import delete, select

from tik import suggestions
from tik.api.routes.admin import answer_currency_question
from tik.api.schemas import CurrencyAnswerIn
from tik.db.enums import ClaimField, CurrencySource, SuggestionField, TransactionType
from tik.db.models import Import, ImportSecurity, Portfolio, Security, Transaction, User
from tik.importers.base import ParseResult, ReportFile, SecurityRef
from tik.ingest import claims
from tik.ingest.merge_securities import real_symbol
from tik.ingest.rebuild import rebuild
from tik.ingest.staging import AlreadyImportedError, ImportService, PreviewChangedError
from tik.ingest.stored_matches import UNMATCHED
from tik.reconcile.rebuild_notes import same_symbol_pairs

from .test_claims import (
    ABROAD,
    ALONE_FND,
    AUGUST,
    BOTH,
    BY_ISIN,
    BY_NUMBER,
    DIVIDEND,
    ISIN,
    JULY,
    LAST,
    NO_CURRENCY,
    RENAMED,
    SEPTEMBER,
    SHEKELS,
    Desk,
    codes,
    desk,
    listing_beside_dollars,
    merge_listings,
    rebuild_changes_nothing,
    securities_of,
    settle,
    take_back,
    third,
    where,
)
from .test_matching_random import Again, Load, Name, run

__all__ = ["desk"]  # the fixture

pytestmark = pytest.mark.postgres

UNNAMED = replace(SHEKELS, symbol=None, key=ISIN)


def unnamed_listing(desk: Desk) -> tuple[Portfolio, int]:
    """A third portfolio's shekel listing, whose report gives the ISIN and no symbol."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, ABROAD)
    settle(desk, "USD")
    other = third(desk)
    desk.load(other, UNNAMED)
    [own] = desk.held(other)
    assert own not in desk.held(desk.first)
    assert desk.session.get_one(Security, own).symbol == ISIN
    return other, own


def test_a_listing_takes_the_first_real_symbol(desk: Desk) -> None:
    """#206: the report that gave it went to a third security."""
    other, own = unnamed_listing(desk)
    assert real_symbol(desk.session.get_one(Security, own)) is None
    desk.load(other, SHEKELS, day=JULY)
    assert securities_of(desk, other) == {own}
    assert desk.session.get_one(Security, own).symbol == "FND"
    desk.load(other, UNNAMED, day=LAST)
    assert securities_of(desk, other) == {own}
    rebuild_changes_nothing(desk)


def test_a_listings_first_real_symbol_is_asked_about_where_others_hold_it(desk: Desk) -> None:
    _, own = unnamed_listing(desk)
    fourth = Portfolio(name="Fourth")
    desk.session.add(fourth)
    desk.session.commit()
    desk.load(fourth, UNNAMED)
    assert desk.held(fourth) == {own}
    preview = desk.load(fourth, SHEKELS, day=JULY)
    assert codes(preview) == ["security_checked"] and desk.held(fourth) == {own}
    assert desk.session.get_one(Security, own).symbol == ISIN
    assert desk.open(fourth) == [(ClaimField.SYMBOL, "FND")]
    [claim] = claims.open_claims(desk.session, fourth.id)
    claims.accept(desk.session, claim.id, None, None)
    desk.session.commit()
    assert desk.session.get_one(Security, own).symbol == "FND"
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("admin", [True, False])
def test_listings_that_one_file_holds_are_not_merged(desk: Desk, admin: bool) -> None:
    """They were never held on one day before, and either fits the one with the ISIN."""
    other, own, dollars = listing_beside_dollars(desk)
    desk.load(other, SHEKELS, RENAMED, day=JULY, trades=True, account="88")
    both = securities_of(desk, other)
    assert len(both) == 2 and own in both
    take_back(desk, dollars)
    preview = desk.load(other, SHEKELS, RENAMED, day=LAST, admin=admin)
    assert preview.conflicts == [] and desk.held(other) == both
    rebuild_changes_nothing(desk)


def test_a_listing_doesnt_take_the_symbol_of_another_one(desk: Desk) -> None:
    """Both would be found by it, and a rebuild merges such two (`same_symbol_pairs`)."""
    other, own = unnamed_listing(desk)
    desk.load(other, ALONE_FND, trades=True, account="88")
    [alone] = securities_of(desk, other) - {own}
    desk.load(other, SHEKELS, day=JULY)
    assert desk.held(other) == {own}
    assert desk.session.get_one(Security, own).symbol == ISIN
    assert desk.session.get_one(Security, alone).symbol == "FND"
    rebuild_changes_nothing(desk)


def test_a_symbol_isnt_asked_about_once_another_one_has_it(desk: Desk) -> None:
    """Accepting it would make the two a pair that a rebuild merges."""
    unnamed_listing(desk)
    fourth = Portfolio(name="Fourth")
    desk.session.add(fourth)
    desk.session.commit()
    desk.load(fourth, UNNAMED)
    desk.load(fourth, SHEKELS, day=JULY)
    [claim] = claims.open_claims(desk.session, fourth.id)
    desk.load(fourth, ALONE_FND, trades=True, account="88")
    assert len(securities_of(desk, fourth)) == 2
    assert desk.open(fourth) == []
    with pytest.raises(claims.ClaimClosedError):
        claims.accept(desk.session, claim.id, None, None)
    desk.session.rollback()
    assert same_symbol_pairs(desk.session, fourth.id) == []
    rebuild_changes_nothing(desk)


def test_two_currencies_of_an_isin_are_no_pair_to_merge(desk: Desk) -> None:
    """Only assumed, so by the symbol alone they would be: the dividends of two listings."""
    desk.load(desk.first, replace(BOTH, currency="EUR"))
    desk.load(desk.second, replace(ALONE_FND, currency="USD", currency_stated=False), trades=True)
    desk.load(desk.second, replace(DIVIDEND, currency="ILS"), trades=True, account="88")
    for s in desk.session.scalars(select(Security).where(Security.isin.is_(None))):
        s.currency_source = None
    desk.session.commit()
    assert len(securities_of(desk, desk.second)) == 2
    assert same_symbol_pairs(desk.session, desk.second.id) == []
    rebuild_changes_nothing(desk)


def test_two_real_symbols_in_one_file_are_two_listings(desk: Desk) -> None:
    """#206: nothing says which of them the listing without one is."""
    other, own = unnamed_listing(desk)
    desk.load(other, SHEKELS, RENAMED, day=JULY)
    assert len(desk.held(other) - {own}) == 2
    rebuild_changes_nothing(desk)


def test_the_same_file_again_leaves_its_rows(desk: Desk) -> None:
    """#210: a later file names both symbols, so the new one isn't the listing's any more."""
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    service, imp_id = desk.stage(other, RENAMED, day=JULY, trades=True)
    data = list(desk.reports)[-1]
    service.commit(imp_id)
    desk.session.commit()
    desk.load(other, SHEKELS, RENAMED, day=AUGUST, account="88")
    assert len(securities_of(desk, other)) == 2
    before = where(desk)
    assert (imp_id, own) in before
    with pytest.raises(AlreadyImportedError):
        desk.service(other).stage(ReportFile("r.xlsx", data))
    assert where(desk) == before
    rebuild_changes_nothing(desk)


def test_the_same_file_again_after_a_fix_moves_only_what_reads_differently(desk: Desk) -> None:
    """It is imported again, and the name that still reads the same stays where it was."""
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    number = replace(BY_NUMBER, key="2222222")
    service, imp_id = desk.stage(other, RENAMED, number, day=JULY, trades=True)
    data, said = list(desk.reports)[-1], desk.said
    service.commit(imp_id)
    desk.session.commit()
    desk.load(other, SHEKELS, RENAMED, day=AUGUST, account="88")
    said[1] = replace(number, key="3333333")
    service = desk.service(other)
    again = service.stage(ReportFile("r.xlsx", data))
    service.commit(again.id)
    desk.session.commit()
    assert [on for i, on in where(desk) if i == again.id] == [own, desk.number("3333333").id]
    rebuild_changes_nothing(desk)


def test_manual_history_again_leaves_its_trades(desk: Desk) -> None:
    """Seed 3581 of the random test, in short: an import by the symbol alone went to another
    security once the one it was on had an ISIN."""
    other, own, dollars = listing_beside_dollars(desk)
    service, imp_id = desk.stage(other, ALONE_FND, trades=True, account="88")
    data = list(desk.reports)[-1]
    service.commit(imp_id)
    desk.session.commit()
    take_back(desk, dollars)
    desk.load(other, SHEKELS, day=JULY)
    merge_listings(desk, other)
    desk.load(other, SHEKELS, ALONE_FND, day=AUGUST)
    with pytest.raises(AlreadyImportedError):
        desk.service(other).stage(ReportFile("r.xlsx", data))
    assert (imp_id, own) in where(desk)


def test_a_symbol_named_alone_only_between_other_files_is_followed(desk: Desk) -> None:
    """#218: only the newest and the oldest file of an account were read."""
    other, own, dollars = listing_beside_dollars(desk)
    desk.load(other, ALONE_FND, day=JULY)
    desk.load(other, SHEKELS, day=AUGUST)
    take_back(desk, dollars)
    desk.load(other, SHEKELS, day=SEPTEMBER)
    merge_listings(desk, other)
    desk.load(other, ALONE_FND, day=date(2025, 10, 31))
    assert securities_of(desk, other) == {own}
    rebuild_changes_nothing(desk)


def test_a_renamed_symbol_is_followed_whatever_currency_is_stored(desk: Desk) -> None:
    """The security with the ISIN is in dollars, and the portfolio has one shekel listing."""
    other, own, _ = listing_beside_dollars(desk)
    desk.load(other, RENAMED, day=JULY)
    assert securities_of(desk, other) == {own}
    rebuild_changes_nothing(desk)


def test_a_listing_for_a_stated_currency_takes_the_dividends_of_every_account(desk: Desk) -> None:
    """Also under another symbol. What the preview says moves is what moves."""
    desk.load(desk.first, replace(BOTH, currency="ILS"), account="1")
    for account, symbol in (("2", "FND"), ("3", "OLD")):
        desk.load(desk.first, replace(DIVIDEND, symbol=symbol), trades=True, account=account)
    fund = desk.number()
    assert {on for _, on in where(desk)} != {fund.id}
    # As an older version had them: on the security with the ISIN.
    for model in (Transaction, ImportSecurity):
        for row in desk.session.scalars(select(model)):
            row.security_id = fund.id
    desk.session.commit()
    preview = desk.load(desk.first, ABROAD, day=JULY, account="2")
    [note] = [w for w in preview.warnings if w.code == "dividends_move"]
    assert (note.params["security_id"], note.params["rows"]) == (fund.id, 2)
    [own] = desk.held(desk.first) - {fund.id}
    assert set(desk.session.scalars(select(Transaction.security_id))) == {own}
    rebuild_changes_nothing(desk)
    later = desk.load(desk.first, ABROAD, day=LAST, account="2")
    assert "dividends_move" not in codes(later)


def dividends_to_move(desk: Desk) -> None:
    """The second portfolio has a dollar dividend on the security, now in shekels."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, DIVIDEND, trades=True, account="1")
    desk.load(desk.first, SHEKELS, day=JULY, admin=True)


def test_dividends_leave_a_security_whose_currency_isnt_known(desk: Desk) -> None:
    """Else they would stay with the other currency's shares, which a question waits about."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, SHEKELS, DIVIDEND, trades=True, account="1")
    [shared] = desk.held(desk.first)
    preview = desk.load(desk.second, SHEKELS, ABROAD, day=LAST, account="2")
    assert desk.session.get_one(Security, shared).currency is None
    [note] = [w for w in preview.warnings if w.code == "dividends_move"]
    assert (note.params["security_id"], note.params["rows"]) == (shared, 1)
    [own] = desk.held(desk.second) - {shared}
    on = {t.currency: t.security_id for t in desk.session.scalars(select(Transaction))}
    assert on == {"ILS": shared, "USD": own}
    rebuild_changes_nothing(desk)


def test_a_move_that_the_approved_preview_didnt_say_isnt_saved(desk: Desk) -> None:
    dividends_to_move(desk)
    service, imp_id = desk.stage(desk.second, SHEKELS, ABROAD, day=LAST, account="2")
    preview = service.preview(imp_id)
    desk.session.commit()
    assert "dividends_move" in codes(preview)
    unseen = preview.token.split(".")[0]
    with pytest.raises(PreviewChangedError):
        service.commit(imp_id, seen=unseen)
    desk.session.rollback()
    service.commit(imp_id, seen=preview.token)


def test_a_preview_of_the_move_is_due_once_another_account_made_it(desk: Desk) -> None:
    dividends_to_move(desk)
    service, waiting = desk.stage(desk.second, SHEKELS, ABROAD, day=LAST, account="2")
    imp = desk.session.get_one(Import, waiting)
    imp.preview_json = {"warnings": [{"code": w} for w in codes(service.preview(waiting))]}
    imp.preview_due = None
    desk.session.commit()
    assert "dividends_move" in codes(desk.load(desk.second, SHEKELS, ABROAD, day=LAST, account="3"))
    assert desk.session.get_one(Import, waiting).preview_due is not None
    assert "dividends_move" not in codes(service.preview(waiting))


def test_a_dividend_that_the_file_has_in_another_currency_goes_by_the_file(desk: Desk) -> None:
    """It matches the saved one, so that row is rewritten: it isn't one of the earlier ones that
    move, and dollars would end up on the shekel listing."""
    isin = Name("ILS", "FND", isin=True)
    dollars = replace(isin, currency="USD")
    steps = [
        Load("first", "bank", "holdings", (Name(None, isin=True),)),
        Load("second", "broker", "transactions", (replace(isin, dividend=True),)),
        Load("first", "broker", "holdings", (dollars,), day=1, admin=True),
        Load("second", "broker", "transactions", (isin, replace(dollars, dividend=True))),
    ]
    done = run(desk, steps)
    assert done.broken == {} and not done.unrecorded, str(done)
    on = {
        t.currency: t.security_id
        for t in desk.session.scalars(select(Transaction))
        if t.type is TransactionType.DIVIDEND
    }
    [shared] = desk.held(desk.first)
    assert on == {"USD": shared}


def test_shares_that_a_report_stated_keep_the_dividends(desk: Desk) -> None:
    """Dollars that wait for an admin are on the security, so a file with both listings takes
    only its own rows to the new one."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, ABROAD, DIVIDEND, trades=True)
    desk.load(desk.first, BY_ISIN, day=JULY)
    settle(desk, "ILS")
    [shared] = desk.held(desk.first)
    preview = desk.load(desk.second, SHEKELS, ABROAD, day=LAST)
    assert "dividends_move" not in codes(preview)
    assert set(desk.session.scalars(select(Transaction.security_id))) == {shared}
    assert len(desk.held(desk.second)) == 2
    rebuild_changes_nothing(desk)


def reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The imports whose files are read from now on, once for each time."""
    read: list[int] = []
    parse = ImportService._parse

    def counted(self: ImportService, imp: Import, **kw: bool) -> ParseResult:
        read.append(imp.id)
        return parse(self, imp, **kw)

    monkeypatch.setattr(ImportService, "_parse", counted)
    return read


def test_files_from_before_the_matches_were_stored_are_read_once(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = replace(BY_NUMBER, key="2222222")
    old: list[SecurityRef] = [BY_NUMBER, other]
    desk.load(desk.first, *old)
    said = desk.said
    desk.load(desk.first, other, account="88")
    desk.session.execute(delete(ImportSecurity))
    desk.session.commit()
    said[1] = replace(other, key="3333333")  # since a fix: nothing pairs it with its rows
    with monkeypatch.context() as patch:
        read = reads(patch)
        desk.load(desk.first, BY_NUMBER, day=JULY)
        assert read.count(1) == read.count(2) == 1
    first = desk.session.get_one(Import, 1)
    assert first.summary_json[UNMATCHED] == [desk.number("2222222").id]
    with monkeypatch.context() as patch:
        read = reads(patch)
        desk.load(desk.first, BY_NUMBER, day=LAST)
        assert not {1, 2} & set(read)


def test_an_import_that_lost_some_rows_isnt_read_for_every_report(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = replace(BY_NUMBER, key="2222222")
    desk.load(desk.first, BY_NUMBER, trades=True)
    service, imp_id = desk.stage(desk.first, BY_NUMBER, other, day=JULY, trades=True)
    service.commit(imp_id)
    row = desk.session.scalars(
        select(Transaction).where(Transaction.security_id == desk.number("2222222").id)
    ).one()
    desk.session.delete(row)  # as a later report that replaces only its day
    desk.session.commit()
    read = reads(monkeypatch)
    desk.load(desk.first, BY_NUMBER, day=LAST, account="88")
    assert imp_id not in read


def test_a_dividend_file_then_both_currencies_in_a_random_sequence(desk: Desk) -> None:
    """The rules, with the steps of this file's cases."""
    isin = Name("ILS", "FND", isin=True)
    dollars = replace(isin, currency="USD")
    dividend = replace(dollars, dividend=True)
    steps = [
        Load("first", "bank", "holdings", (Name(None, isin=True),)),
        Load("second", "broker", "transactions", (dividend,)),
        Load("first", "broker", "holdings", (isin,), admin=True),
        Load("second", "broker", "holdings", (isin, dollars), day=1),
        Again(1),
        Load("second", "broker", "transactions", (dollars,), day=2),
    ]
    done = run(desk, steps)
    assert done.broken == {} and not done.unrecorded, str(done)


def picked_euros(desk: Desk, security: Security, how: str) -> Callable[[], None]:
    """An admin changes a security's currency to euros, by hand or as suggested: from dollars
    entered by hand, or ("unknown") from none. Returns what changes it back."""
    if how != "suggested, unknown":
        security.currency, security.currency_source = "USD", CurrencySource.MANUAL
    desk.session.commit()
    if how == "hand":

        def pick(currency: str, replaces: str) -> None:
            body = CurrencyAnswerIn(currency=currency, replaces=replaces)
            answer_currency_question(security.id, body, desk.session)

        pick("EUR", "USD")
        return lambda: pick("USD", "EUR")
    user = User(email="one@example.com", name="One")
    desk.session.add(user)
    desk.session.flush()
    now = datetime.now(UTC)
    suggestions.send(desk.session, user.id, desk.first.id, security, SuggestionField.CURRENCY,
                     "EUR", "https://fund.example.com", "", now)  # fmt: skip
    [asked] = suggestions.open_suggestions(desk.session)
    suggestions.answer(desk.session, asked.id, asked.token, True, now)
    desk.session.commit()
    return lambda: suggestions.undo(desk.session, asked.id)


@pytest.mark.parametrize("how", ["hand", "suggested", "suggested, unknown"])
@pytest.mark.parametrize("matched", [False, True])
def test_a_report_stays_when_the_picked_currency_that_found_it_is_changed_back(
    desk: Desk, how: str, matched: bool
) -> None:
    """#384. The security's currency goes back to what it was before another portfolio's report
    found it by its ISIN: that portfolio's next reports, also of another account or under another
    symbol, don't make a second one. `matched` False: the import is from before the stored
    matches."""
    euros = replace(ABROAD, currency="EUR")
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    security = desk.session.scalars(select(Security)).one()
    before = security.currency if how == "suggested, unknown" else "USD"
    change_back = picked_euros(desk, security, how)
    desk.load(desk.second, euros, trades=True)
    assert securities_of(desk, desk.second) == {security.id}
    change_back()
    desk.session.commit()
    desk.session.refresh(security)
    assert security.currency == before
    if not matched:
        desk.session.execute(delete(ImportSecurity))
        desk.session.commit()
    desk.load(desk.second, euros, day=JULY)
    desk.load(desk.second, replace(euros, symbol="NEW"), day=AUGUST, account="88")
    assert desk.session.scalars(select(Security)).one() is security
    # The report's currency is the admin's question now, and tik keeps theirs meanwhile.
    assert (ClaimField.CURRENCY, "EUR") in desk.open()
    assert security.currency == before
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("shared", [False, True])
def test_a_number_whose_currency_a_fix_reads_still_yields_or_asks_after_a_pick(
    desk: Desk, shared: bool
) -> None:
    """From before the stored matches: a currency picked by hand doesn't hide what the file states
    since a parser fix."""
    if shared:
        desk.load(desk.second, replace(BY_NUMBER, **NO_CURRENCY))
    desk.load(desk.first, replace(BY_NUMBER, **NO_CURRENCY))
    said, fund = desk.said, desk.number()
    fund.currency, fund.currency_source = "EUR", CurrencySource.MANUAL
    desk.session.execute(delete(ImportSecurity))
    desk.session.commit()
    said[0] = replace(BY_NUMBER, currency="USD")
    rebuild(desk.session, desk.settings)
    desk.session.refresh(fund)
    if shared:
        assert (fund.currency, desk.open()) == ("EUR", [(ClaimField.CURRENCY, "USD")])
    else:
        assert (fund.currency, fund.currency_source) == ("USD", CurrencySource.REPORT)
