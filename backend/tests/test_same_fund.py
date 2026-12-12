"""Two entries of one fund bought abroad (old#495): when Data asks whether they are one, what yes
and no do, and who is asked when another portfolio holds them too. Rows are built here, invented."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal as D
from itertools import count

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    PriceSource,
    PriceUnit,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    Portfolio,
    Price,
    Security,
    SecurityPairAnswer,
    Transaction,
)
from tik.ingest import same_fund
from tik.ingest.merge_securities import MergeConflictError

ISIN = "IE00B0000001"
DAY = date(2025, 3, 3)
_n = count(1)


@dataclass
class Fund:
    """One portfolio with two accounts: a broker whose report gives its own
    number and a short name, and Interactive Brokers, which gives the ISIN and the symbol."""

    portfolio: Portfolio
    s: Security  # the entry with no ISIN
    d: Security  # the entry with the ISIN
    first: Account
    second: Account


def account(session: Session, portfolio: Portfolio, institution: Institution) -> Account:
    a = Account(
        portfolio_id=portfolio.id, institution=institution, display_name=institution.value,
        account_kind=AccountKind.BROKERAGE, cash_model=CashModel.OUTSIDE, base_currency="USD",
    )  # fmt: skip
    session.add(a)
    session.flush()
    return a


def source(session: Session, a: Account) -> Import:
    imp = Import(
        portfolio_id=a.portfolio_id, account_id=a.id, institution=a.institution,
        file_name=f"f{next(_n)}.xml", file_sha256=f"{next(_n):064d}", raw_path="x",
        imported_at=datetime.now(UTC), status=ImportStatus.COMMITTED,
        report_kind=ReportKind.TRANSACTIONS, period_from=date(2024, 1, 1),
        period_to=date(2025, 12, 31),
    )  # fmt: skip
    session.add(imp)
    session.flush()
    return imp


def buy(session: Session, a: Account, sec: Security, raw: dict[str, str] | None = None) -> None:
    session.add(Transaction(
        account_id=a.id, import_id=source(session, a).id, security_id=sec.id,
        fingerprint=f"b{next(_n)}", value_date=DAY, type=TransactionType.BUY, raw_action="buy",
        quantity=D(10), currency="USD", amount_ccy=D(-1000), raw_json=raw or {},
    ))  # fmt: skip
    session.flush()


def hold(session: Session, a: Account, sec: Security, day: date = DAY) -> None:
    session.add(HoldingsSnapshot(account_id=a.id, import_id=source(session, a).id, as_of=day,
                                 security_id=sec.id, quantity=D(10)))  # fmt: skip
    session.flush()


def security(session: Session, **fields: object) -> Security:
    values: dict[str, object] = {
        "name": f"Fund {next(_n)}", "currency": "USD", "price_unit": PriceUnit.MAJOR,
        "kind": SecurityKind.ETF,
    }  # fmt: skip
    sec = Security(**{**values, **fields})
    session.add(sec)
    session.flush()
    return sec


def build(session: Session, name: str = "Dana") -> Fund:
    portfolio = Portfolio(name=name)
    session.add(portfolio)
    session.flush()
    # The broker's own number (no TASE listing) and a name Bloomberg-style: ticker ABCD.L.
    s = security(session, tase_number=f"90{next(_n):05d}", name="ABCD LN")
    d = security(session, isin=ISIN, symbol="ABCD", name="Example Index ETF")
    first = account(session, portfolio, Institution.EXCELLENCE)
    second = account(session, portfolio, Institution.IBKR)
    buy(session, first, s)
    buy(session, second, d, {"symbol": "ABCD", "listingExchange": "LSEETF"})
    return Fund(portfolio, s, d, first, second)


def asked(session: Session, fund: Fund, admin: bool = False) -> list[tuple[int, int]]:
    return [
        (c.survivor_id, c.duplicate_id) for c in same_fund.asked(session, fund.portfolio.id, admin)
    ]


# --- when it asks ----------------------------------------------------------------------------


def test_the_real_case_is_asked_once_with_the_entry_without_an_isin_as_survivor(
    session: Session,
) -> None:
    fund = build(session)
    assert asked(session, fund) == [(fund.s.id, fund.d.id)]
    (c,) = same_fund.asked(session, fund.portfolio.id, False)
    assert not c.shared
    note = same_fund.note(session, c, fund.portfolio.id)
    assert note.code == "same_fund"
    assert note.params == {
        "security_id": fund.s.id, "security_name": "ABCD LN", "broker": "excellence",
        "other_id": fund.d.id, "other_name": "Example Index ETF", "other_broker": "ibkr",
    }  # fmt: skip


def test_holdings_reports_count_as_rows_too(session: Session) -> None:
    portfolio = Portfolio(name="Dana")
    session.add(portfolio)
    session.flush()
    s = security(session, tase_number="9000001", name="ABCD LN")
    d = security(session, isin=ISIN, ticker="ABCD.L")
    hold(session, account(session, portfolio, Institution.EXCELLENCE), s)
    hold(session, account(session, portfolio, Institution.IBKR), d)
    assert [
        (c.survivor_id, c.duplicate_id) for c in same_fund.candidates(session, portfolio.id)
    ] == [(s.id, d.id)]


def test_the_ticker_can_be_the_duplicates_own_or_come_from_the_fee_row(session: Session) -> None:
    fund = build(session)
    fund.d.ticker = "ABCD.L"  # set by hand: the same ticker as the one derived from the name
    assert asked(session, fund) == [(fund.s.id, fund.d.id)]
    fund.d.ticker = "OTHER.L"
    assert asked(session, fund) == []


def test_a_security_in_two_pairs_is_asked_about_twice_and_its_ticker_read_once(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    fund = build(session)
    other = security(session, tase_number=f"90{next(_n):05d}", name="ABCD LN")  # a second entry
    buy(session, fund.first, other)
    calls: list[int] = []
    real = same_fund.foreign_etf_ticker

    def counted(session: Session, security: Security) -> str | None:
        calls.append(security.id)
        return real(session, security)

    monkeypatch.setattr(same_fund, "foreign_etf_ticker", counted)
    assert sorted(asked(session, fund)) == sorted([(fund.s.id, fund.d.id), (other.id, fund.d.id)])
    assert sorted(calls) == sorted([fund.s.id, fund.d.id, other.id])  # d's second read is the memo


def test_each_exclusion(session: Session) -> None:
    fund = build(session)
    assert asked(session, fund)
    # Both have an ISIN: tik joins them only by ISIN, which differ.
    fund.s.isin = "IE00B0000002"
    assert asked(session, fund) == []
    fund.s.isin = None
    # Both have TASE numbers.
    fund.d.tase_number = "9099999"
    assert asked(session, fund) == []
    fund.d.tase_number = None
    # Not both ETFs.
    fund.s.kind = SecurityKind.MUTUAL_FUND
    assert asked(session, fund) == []
    fund.s.kind = SecurityKind.ETF
    # A shekel listing, or an unknown currency.
    fund.d.currency = "ILS"
    assert asked(session, fund) == []
    fund.d.currency = None
    assert asked(session, fund) == []
    fund.d.currency = "USD"
    # Another currency or unit is another listing: priced apart.
    fund.d.currency = "GBP"
    assert asked(session, fund) == []
    fund.d.currency = "USD"
    fund.d.price_unit = PriceUnit.AGOROT
    assert asked(session, fund) == []
    fund.d.price_unit = PriceUnit.MAJOR
    assert asked(session, fund)


def test_a_tase_listing_is_not_asked_about(session: Session) -> None:
    fund = build(session)
    fund.s.tase_number = "1159250"  # a number TASE's catalog knows: a fund bought in Tel Aviv
    fund.s.currency = "ILS"
    assert asked(session, fund) == []


def test_two_entries_held_on_the_same_day_by_one_account_are_not_asked(session: Session) -> None:
    fund = build(session)
    hold(session, fund.first, fund.s)
    assert asked(session, fund)
    hold(session, fund.first, fund.d)  # one account holds both on one day: they are two funds
    assert asked(session, fund) == []


def test_only_securities_the_portfolio_has_rows_of(session: Session) -> None:
    fund = build(session)
    other = Portfolio(name="Noa")
    session.add(other)
    session.flush()
    assert same_fund.candidates(session, other.id) == []
    session.query(Transaction).filter(Transaction.security_id == fund.d.id).delete()
    assert asked(session, fund) == []  # the portfolio has no rows of one of them


# --- no ----------------------------------------------------------------------------------------


def test_no_is_remembered_per_pair_with_the_smaller_id_first(session: Session) -> None:
    fund = build(session)
    same_fund.answer(session, fund.portfolio.id, False, True, fund.s.id, fund.d.id, False)
    (row,) = session.scalars(select(SecurityPairAnswer))
    assert (row.security_a_id, row.security_b_id) == (
        min(fund.s.id, fund.d.id), max(fund.s.id, fund.d.id))  # fmt: skip
    assert row.portfolio_id == fund.portfolio.id
    assert asked(session, fund) == []
    assert session.get(Security, fund.d.id) is not None  # nothing moved
    assert session.get_one(Security, fund.s.id).isin is None


def test_a_closed_question_cannot_be_answered(session: Session) -> None:
    fund = build(session)
    same_fund.answer(session, fund.portfolio.id, False, True, fund.s.id, fund.d.id, False)
    for yes in (False, True):
        with pytest.raises(same_fund.QuestionClosedError):
            same_fund.answer(session, fund.portfolio.id, False, True, fund.s.id, fund.d.id, yes)
    with pytest.raises(same_fund.QuestionClosedError):  # a pair that was never asked
        same_fund.answer(session, fund.portfolio.id, False, True, fund.d.id, fund.s.id, True)


# --- yes ---------------------------------------------------------------------------------------


def test_yes_moves_everything_and_the_survivor_takes_the_isin(session: Session) -> None:
    fund = build(session)
    hold(session, fund.second, fund.d, date(2025, 3, 31))
    session.add(Price(security_id=fund.d.id, date=DAY, source=PriceSource.MANUAL, close=D(5),
                      currency="USD", unit=PriceUnit.MAJOR))  # fmt: skip
    session.flush()
    same_fund.answer(session, fund.portfolio.id, False, True, fund.s.id, fund.d.id, True)
    assert session.get(Security, fund.d.id) is None
    survivor = session.get_one(Security, fund.s.id)
    assert survivor.isin == ISIN and survivor.tase_number is not None
    assert survivor.symbol == "ABCD"  # what the survivor lacked is filled in
    assert {t.security_id for t in session.scalars(select(Transaction))} == {fund.s.id}
    assert {h.security_id for h in session.scalars(select(HoldingsSnapshot))} == {fund.s.id}
    assert [p.security_id for p in session.scalars(select(Price))] == [fund.s.id]
    assert same_fund.candidates(session, fund.portfolio.id) == []
    assert session.scalars(select(SecurityPairAnswer)).all() == []  # nothing to remember


def test_yes_is_refused_when_an_account_holds_both_on_a_day(session: Session) -> None:
    fund = build(session)
    hold(session, fund.first, fund.s, date(2025, 4, 1))
    assert asked(session, fund)
    hold(session, fund.second, fund.d, date(2025, 4, 1))  # another account: not the same day
    hold(session, fund.second, fund.s, date(2025, 4, 1))  # but this one holds both
    with pytest.raises(same_fund.QuestionClosedError):  # no longer asked
        same_fund.answer(session, fund.portfolio.id, False, True, fund.s.id, fund.d.id, True)
    # merge_security itself still refuses it.
    with pytest.raises(MergeConflictError):
        from tik.ingest.merge_securities import merge_security

        merge_security(session, fund.d, fund.s)


# --- shared securities -------------------------------------------------------------------------


def share(session: Session, fund: Fund, which: str = "s") -> Portfolio:
    """Another portfolio with rows of one of the two securities."""
    other = Portfolio(name="Noa")
    session.add(other)
    session.flush()
    buy(
        session, account(session, other, Institution.EXCELLENCE), fund.s if which == "s" else fund.d
    )
    return other


@pytest.mark.parametrize("which", ["s", "d"])
def test_when_another_portfolio_holds_either_only_an_admin_is_asked(
    session: Session, which: str
) -> None:
    fund = build(session)
    share(session, fund, which)
    assert asked(session, fund) == []  # the portfolio's own user decides nothing for everyone
    (c,) = same_fund.asked(session, fund.portfolio.id, True)
    assert c.shared and (c.survivor_id, c.duplicate_id) == (fund.s.id, fund.d.id)
    with pytest.raises(same_fund.QuestionClosedError):
        same_fund.answer(session, fund.portfolio.id, False, True, fund.s.id, fund.d.id, True)
    assert session.get(Security, fund.d.id) is not None


def test_an_admin_in_another_portfolio_is_asked_once_and_yes_merges_for_everyone(
    session: Session,
) -> None:
    fund = build(session)
    other = share(session, fund)
    elsewhere = Portfolio(name="Admin's own")
    session.add(elsewhere)
    session.flush()
    assert [
        (c.survivor_id, c.duplicate_id) for c in same_fund.asked(session, elsewhere.id, True)
    ] == [(fund.s.id, fund.d.id)]  # not "whose": the question is the same from any portfolio
    assert same_fund.asked(session, elsewhere.id, False) == []
    same_fund.answer(session, elsewhere.id, True, False, fund.s.id, fund.d.id, True)
    assert session.get(Security, fund.d.id) is None
    assert session.get_one(Security, fund.s.id).isin == ISIN
    # Every portfolio's rows moved.
    assert {t.security_id for t in session.scalars(select(Transaction))} == {fund.s.id}
    assert other.id != fund.portfolio.id


def test_a_portfolios_no_does_not_silence_an_admin_once_the_pair_is_shared(
    session: Session,
) -> None:
    fund = build(session)
    same_fund.answer(session, fund.portfolio.id, False, True, fund.s.id, fund.d.id, False)
    assert asked(session, fund) == []
    share(session, fund)  # another portfolio now holds one of them
    assert asked(session, fund, admin=False) == []
    assert asked(session, fund, admin=True) == [(fund.s.id, fund.d.id)]


def test_an_admins_no_for_a_shared_pair_silences_it_for_everyone(session: Session) -> None:
    fund = build(session)
    share(session, fund)
    same_fund.answer(session, fund.portfolio.id, True, True, fund.s.id, fund.d.id, False)
    (row,) = session.scalars(select(SecurityPairAnswer))
    assert row.portfolio_id is None
    assert asked(session, fund, admin=True) == []
    assert asked(session, fund, admin=False) == []


def test_an_admin_in_a_portfolio_without_the_pair_gets_names_only(session: Session) -> None:
    fund = build(session)
    share(session, fund)
    elsewhere = Portfolio(name="Admin's own")
    session.add(elsewhere)
    session.flush()
    (c,) = same_fund.asked(session, elsewhere.id, True)
    note = same_fund.note(session, c, elsewhere.id)
    assert note.params == {
        "security_name": "ABCD LN",
        "broker": "",
        "other_name": "Example Index ETF",
        "other_broker": "",
    }  # fmt: skip  (no ids: no drawer to open; no brokers: not whose or where)
    assert str(note) == "Are ABCD LN and Example Index ETF the same fund?"
    # Where the portfolio holds only one of them, only that one is named with its broker and linked.
    mine = Portfolio(name="Holds one")
    session.add(mine)
    session.flush()
    buy(session, account(session, mine, Institution.SPARK), fund.s)
    note = same_fund.note(session, c, mine.id)
    assert note.params["security_id"] == fund.s.id and note.params["broker"] == "spark"
    assert "other_id" not in note.params and note.params["other_broker"] == ""


def test_a_non_manager_may_not_answer_the_portfolios_own_pair_but_an_admin_answers_a_shared_one(
    session: Session,
) -> None:
    fund = build(session)
    with pytest.raises(same_fund.NotAManagerError):
        same_fund.answer(session, fund.portfolio.id, False, False, fund.s.id, fund.d.id, True)
    assert session.get(Security, fund.d.id) is not None
    share(session, fund)
    ran: list[int] = []
    same_fund.answer(
        session, fund.portfolio.id, True, False, fund.s.id, fund.d.id, True,
        before_merge=lambda: ran.append(1),
    )  # fmt: skip
    assert ran == [1] and session.get(Security, fund.d.id) is None


def test_the_backup_is_taken_only_after_the_pair_is_checked(session: Session) -> None:
    fund = build(session)
    ran: list[int] = []
    with pytest.raises(same_fund.QuestionClosedError):
        same_fund.answer(session, fund.portfolio.id, False, True, fund.d.id, fund.s.id, True,
                         before_merge=lambda: ran.append(1))  # fmt: skip
    assert ran == []
