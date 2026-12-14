"""The history before an account's transactions, estimated from its monthly statements (old#285,
analytics/early.py). Every figure is invented and worked out by hand."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.access import securities_without_currency
from tik.analytics.allocation import allocation
from tik.analytics.early import (
    answer_split,
    answered_splits,
    early_history,
    split_questions,
    undo_split,
    with_early,
)
from tik.analytics.flows import AccountData, View, scope_flows
from tik.analytics.known import checked, history_notes, settle
from tik.analytics.periods import by_year, change, period_return
from tik.analytics.report import (
    checked_accounts,
    format_report,
    returns_by_security,
    returns_by_year,
    settled_daily,
)
from tik.db.enums import (
    CashModel,
    ClaimField,
    ClaimStatus,
    Institution,
    PriceSource,
    PriceUnit,
    ReportKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    FxRate,
    HoldingsSnapshot,
    Import,
    Price,
    Security,
    SecurityClaim,
    SecurityClaimSource,
    StatementChange,
)
from tik.ingest.merge_securities import merge_security
from tik.marketdata.prices import load_table
from tik.marketdata.refresh import (
    _own_prices,
    _reference_price,
    first_needed_day,
    held_securities,
    holding_portfolios,
)
from tik.reconcile.early_reports import early_cuts
from tik.reconcile.health import account_health

from .test_known import World, agree, d

T = TransactionType
NEAR = D("0.0000001")
START = d(1, 4)  # the transactions' first day
END = d(30, 6)


@pytest.fixture
def w(session: Session) -> World:
    return World(session)


Lines = dict[Security, tuple[str, str | None, str | None]]  # units, price, value in shekels


def statement(w: World, account: Account, day: date, lines: Lines) -> Import:
    imp = w.file(account, ReportKind.HOLDINGS)
    imp.as_of = day
    for security, (units, price, value) in lines.items():
        w.session.add(HoldingsSnapshot(
            account_id=account.id, import_id=imp.id, as_of=day, security_id=security.id,
            quantity=D(units), price=D(price) if price else None,
            value_ils=D(value) if value else None))  # fmt: skip
    w.session.flush()
    return imp


def otsar(w: World, held: dict[Security, str], name: str = "Bank", start: date = START) -> Account:
    """An account whose transactions (none) cover `start` to the end, holding `held` throughout."""
    account = w.account(name, Institution.OTSAR, CashModel.OUTSIDE)
    w.file(account, period=(start, END))
    imp = statement(w, account, END, {s: (q, None, None) for s, q in held.items()})
    assert imp.as_of == END
    return account


def data(w: World, account: Account, end: date = END, currency: str = "ILS") -> AccountData:
    found = settle(w.session, account, w.market(), end, currency, daily=True)
    assert isinstance(found, AccountData)
    return found


def flows(w: World, found: AccountData, currency: str = "ILS", start: date = date.min,
          end: date = END) -> list[tuple[date, str, D]]:  # fmt: skip
    return [(f.day, f.kind, f.amount)
            for f in scope_flows([found], w.market(), start, end, currency)]  # fmt: skip


def worked(w: World) -> tuple[Account, Security, Security]:
    """The example the expected figures below are worked out from: 10 units of A become 15 in
    February; 20 of B are there only in February's statement."""
    a = w.security("1", {d(31, 3): "120", END: "130"})
    b = w.security("2", {})
    account = otsar(w, {a: "15"})
    statement(w, account, d(31, 1), {a: ("10", "100", "1000")})
    statement(w, account, d(28, 2), {a: ("15", "110", "1650"), b: ("20", "50", "1000")})
    return account, a, b


def test_the_trades_between_the_statements(w: World) -> None:
    account, a, b = worked(w)
    found = data(w, account)
    assert found.early is not None
    assert (found.start, found.early.exact_from) == (d(1, 2), START)
    # 28 days from 31/01 to 28/02: the middle is 14/02; 31 to 31/03 (the opening): 16/03.
    assert [(t.security_id, t.value_date, t.type, t.quantity, t.amount_ccy)
            for t in found.early.trades] == [
        (a.id, d(14, 2), T.BUY, D(5), D(-525)),  # at the midpoint of 100 and 110
        (b.id, d(14, 2), T.BUY, D(20), D(-1000)),  # at its first price
        (b.id, d(16, 3), T.SELL, D(-20), D(1000)),  # at its last
    ]  # fmt: skip
    assert flows(w, found) == [
        (d(1, 2), "opening", D(-1000)),
        (d(14, 2), "BUY", D(-525)),
        (d(14, 2), "BUY", D(-1000)),
        (d(16, 3), "SELL", D(1000)),
        (END, "closing", D(1950)),
    ]
    assert not w.session.new and not w.session.dirty  # the trades are never stored


def test_the_values_between_the_statements_dont_jump(w: World) -> None:
    worked(w)
    chart = w.chart(END, d(1, 2))
    assert chart[d(28, 2)].value == D(2650)  # what the statement says
    # The day before the trades A is 13/14 of the way from 100 to 105, and on their day at 105.
    assert abs(chart[d(13, 2)].value - 10 * (100 + D(5) * 13 / 14)) < NEAR
    assert chart[d(14, 2)].value == 15 * D(105) + 20 * D(50)
    gain = {day: p.value - p.contributions for day, p in chart.items()}
    assert abs(gain[d(14, 2)] - gain[d(13, 2)] - 10 * D(5) / 14) < NEAR  # a day's move, no more
    # B never gains: sold on 16/03 at what it was worth, and A went on from 110 towards 120.
    assert abs(gain[d(16, 3)] - gain[d(15, 3)] - 15 * D(10) / 31) < NEAR
    assert chart[d(31, 3)].value == 15 * D(120)  # the opening position, as valued without them
    assert gain[END] == D(425)  # 10 x 10 + 5 x 5 to February, then 15 x 10 twice


def maya(w: World, security: Security, day: date, agorot: str) -> None:
    w.session.add(Price(security_id=security.id, date=day, source=PriceSource.MAYA_FILE,
                        close=D(agorot), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    w.session.flush()


def test_mayas_price_wins_on_a_statement_day(w: World) -> None:
    """The bank's statement may print a fund's price days old: where Maya has the fund's own price
    for the statement's day, the day is valued at the statement's units times it (old#575)."""
    account, a, b = worked(w)
    maya(w, a, d(28, 2), "11200")  # 112 shekels; the statement printed 110
    maya(w, a, d(27, 2), "1")  # another day's: not a statement's, changes nothing
    found = data(w, account)
    assert found.early is not None
    assert [(t.security_id, t.value_date, t.quantity, t.amount_ccy)
            for t in found.early.trades] == [
        (a.id, d(14, 2), D(5), D(-530)),  # at the midpoint of 100 and Maya's 112
        (b.id, d(14, 2), D(20), D(-1000)),  # no Maya price: the statement's
        (b.id, d(16, 3), D(-20), D(1000)),
    ]  # fmt: skip
    chart = w.chart(END, d(1, 2))
    assert chart[d(28, 2)].value == 15 * D(112) + 1000  # not the statement's 2650
    # The prices between run to Maya's, so nothing jumps on the statement's day.
    assert abs(chart[d(13, 2)].value - 10 * (100 + D(6) * 13 / 14)) < NEAR
    assert chart[d(14, 2)].value == 15 * D(106) + 1000
    gain = {day: p.value - p.contributions for day, p in chart.items()}
    assert abs(gain[d(28, 2)] - gain[d(27, 2)] - 15 * D(6) / 14) < NEAR  # a day's move, no more
    assert abs(gain[d(1, 3)] - gain[d(28, 2)] - 15 * D(8) / 31) < NEAR  # 112 on to 120 by 31/03


def own_xirr(flows: list[tuple[date, D]]) -> float:
    """The yearly rate that makes the flows worth nothing, by bisection."""
    low, high = -0.99, 100.0
    for _ in range(200):
        rate = (low + high) / 2
        npv = sum(float(a) / (1 + rate) ** ((day - flows[0][0]).days / 365) for day, a in flows)
        low, high = (rate, high) if npv > 0 else (low, rate)
    return low


def test_the_accounts_return_by_hand(w: World) -> None:
    account, a, _ = worked(w)
    found = period_return([data(w, account)], w.market(), date.min, END)
    assert found is not None and found.start == d(1, 2) and found.exact_from == START
    # Time-weighted: each step from the end of one day to the end of another.
    before = 10 * (100 + D(5) * 13 / 14)  # 13/02
    bought = 15 * D(105) + 1000  # 14/02
    sold = 15 * (110 + D(10) * 16 / 31)  # 16/03, after B's sale; 15/03 cancels out
    expected = (
        before / 1000 * bought / (before + 1525) * (sold + 1000) / bought * D(1950) / sold
    )  # fmt: skip
    assert found.twr.rate == pytest.approx(float(expected) - 1)
    rate = own_xirr([(d(1, 2), D(-1000)), (d(14, 2), D(-1525)), (d(16, 3), D(1000)),
                     (END, D(1950))])  # fmt: skip
    days = (END - d(1, 2)).days
    assert found.mwr.rate == pytest.approx((1 + rate) ** (days / 365) - 1, abs=1e-6)
    # And A's alone: B isn't in it, and neither is its label after the transactions begin.
    alone = period_return([data(w, account)], w.market(), date.min, END, security_id=a.id)
    assert alone is not None and alone.exact_from == START
    rate = own_xirr([(d(1, 2), D(-1000)), (d(14, 2), D(-525)), (END, D(1950))])
    assert alone.mwr.rate == pytest.approx((1 + rate) ** (days / 365) - 1, abs=1e-6)
    later = period_return([data(w, account)], w.market(), START, END)
    assert later is not None and later.exact_from is None
    assert later.mwr.rate == pytest.approx(1950 / 1800 - 1)


def test_every_page_agrees_before_and_after_the_start(w: World) -> None:
    account, _, _ = worked(w)
    other = w.security("9", {d(1, 1): "10"})
    second = w.account("Other", Institution.OTSAR, CashModel.OUTSIDE)
    w.file(second, period=(d(1, 2), END))
    w.holdings(second, END, {other: "7"})
    assert account.id < second.id
    agree(w, d(28, 2), "2720")  # the statement's 2650 and 70
    agree(w, d(14, 2), "2645")
    agree(w, d(31, 3), "1870")
    report = agree(w, END, "2020")
    assert report.lines[0].exact_from == START and report.lines[1].exact_from is None
    assert report.total is not None and report.total.exact_from == START
    text = "\n".join(format_report(report))
    assert "note: includes history estimated from its monthly statements (01/02/2025 to" in text
    assert "dividends and interest of that time are missing" in text
    assert "history before 01/04/2025 partly estimated from statements" in text
    held = allocation([data(w, account, d(28, 2))], w.market(), d(28, 2), "ILS").holdings
    assert sorted((h.quantity, h.price, h.value) for h in held) == [
        (D(15), D(110), D(1650)), (D(20), D(50), D(1000))]  # fmt: skip


def exact_figures(w: World, account: Account) -> list[object]:
    """Everything from the transactions' first day on, in both currencies."""
    out: list[object] = []
    for currency in ("ILS", "USD"):
        found = data(w, account, currency=currency)
        out.append(flows(w, found, currency, START))
        r = period_return([found], w.market(), START, END, currency)
        assert r is not None
        out += [r.mwr, r.twr, r.real_mwr, r.start, r.exact_from]
        out.append(change([found], w.market(), START, END, currency))
        out.append(w.chart(END, START, currency))
    return out


def test_the_figures_from_the_start_on_dont_change_by_older_statements(w: World) -> None:
    """Also where an old statement has a nearer price than the one used without it, and for a
    security another account of the portfolio holds."""
    w.rate("USD", d(1, 1, 2024), "3.5")
    w.rate("USD", d(20, 4), "3.7")
    a = w.security("1", {d(1, 1): "90", d(1, 5): "125", END: "130"})  # the opening is in between
    usd = w.security("2", {d(1, 2): "40", d(25, 4): "44"}, "USD")
    account = otsar(w, {a: "15", usd: "3"})
    second = otsar(w, {a: "4"}, "Other", d(1, 2))
    before = exact_figures(w, account), w.chart(END, d(1, 2))
    plain = [p.value for day, p in before[1].items() if day >= START]
    other = exact_figures(w, second)
    for day, price in ((d(31, 1), "100"), (d(28, 2), "111"), (d(30, 3), "777"), (d(31, 3), "888")):
        statement(w, account, day, {a: ("15", price, None), usd: ("3", "41", None)})
    assert early_history(w.market(), data(w, account)).early is not None
    assert exact_figures(w, account) == before[0]
    assert exact_figures(w, second) == other
    assert [p.value for day, p in w.chart(END, d(1, 2)).items() if day >= START] == plain


def test_an_old_statements_price_is_used_where_there_is_no_other(w: World) -> None:
    """A security in the opening position with no price before a later report of the account."""
    a = w.security("1", {d(1, 5): "125"})
    account = otsar(w, {a: "15"})
    # Its opening is held at its first price (old#444), so the history starts at T...
    assert data(w, account).start == START
    assert (
        load_table(w.session, a, w.portfolio.id).quote(START - timedelta(days=1)).held
        == "first_price"
    )
    # ... and a statement from before it, the nearer price, is used instead.
    statement(w, account, d(28, 2), {a: ("15", "110", "1650")})
    assert data(w, account).start == d(1, 3)
    quote = load_table(w.session, a, w.portfolio.id).quote(d(31, 3))
    assert quote.source is PriceSource.HOLDINGS_REPORT and 110 < quote.price < 125


def test_a_dollar_security(w: World) -> None:
    """Its trade is priced in dollars, at its day's rate; a statement's shekel value is its own."""
    w.rate("USD", d(31, 1), "3.6")
    w.rate("USD", d(14, 2), "3.5")
    w.rate("USD", d(28, 2), "3.4")
    w.rate("USD", d(31, 3), "3.7")
    a = w.security("1", {d(31, 3): "12", END: "13"}, "USD")
    account = otsar(w, {a: "150"})
    statement(w, account, d(31, 1), {a: ("100", "10", "3605")})  # the bank's own rate, 3.605
    statement(w, account, d(28, 2), {a: ("150", "11", "5600")})
    found = data(w, account)
    assert flows(w, found)[:2] == [
        (d(1, 2), "opening", D(-3605)), (d(14, 2), "BUY", D("-525") * D("3.5"))]  # fmt: skip
    chart = w.chart(END, d(1, 2))
    assert chart[d(14, 2)].value == 150 * D("10.5") * D("3.5")
    assert chart[d(28, 2)].value == D(5600)
    assert flows(w, data(w, account, currency="USD"), "USD") == [
        (d(1, 2), "opening", D(-1000)), (d(14, 2), "BUY", D(-525)),
        (END, "closing", D(1950))]  # fmt: skip
    # A shekel security's statement value, in dollars, at the day's rate.
    b = w.security("2", {d(31, 3): "5", END: "5"})
    second = otsar(w, {b: "10"}, "Other")
    statement(w, second, d(28, 2), {b: ("10", "5", "51")})
    assert flows(w, data(w, second, currency="USD"), "USD")[0][2] == -D(51) / D("3.4")


def test_without_a_rate_the_history_starts_where_there_is_one(w: World) -> None:
    w.rate("USD", d(10, 3), "3.5")
    a = w.security("1", {d(31, 3): "12"}, "USD")
    account = otsar(w, {a: "10"})
    statement(w, account, d(31, 1), {a: ("10", "10", "360")})
    statement(w, account, d(28, 2), {a: ("10", "11", "390")})
    found = data(w, account)
    assert found.start == d(11, 3)
    assert [n.code for n in history_notes(found)] == ["history_from_rate"]
    assert found.exact_from(date.min, END) == START


def test_statements_too_far_apart(w: World) -> None:
    """About a quarter is estimated; over a longer gap the history starts after it."""
    a = w.security("1", {d(31, 3): "120"})
    account = otsar(w, {a: "15"})
    statement(w, account, d(31, 12, 2023), {a: ("5", "80", "400")})
    statement(w, account, d(22, 9, 2024), {a: ("8", "90", "720")})
    late = statement(w, account, d(31, 12, 2024), {a: ("10", "100", "1000")})  # 100 days later
    found = data(w, account)
    assert found.start == d(23, 9, 2024)
    note = history_notes(found)[0]
    assert (note.code, note.params["start"], note.params["end"]) == (
        "statements_gap", "2023-12-31", "2024-09-22")  # fmt: skip
    assert found.early is not None and [t.value_date for t in found.early.trades] == [
        d(11, 11, 2024), d(14, 2)]  # fmt: skip
    # The last of them taken away: nothing reaches the transactions.
    w.session.execute(delete(HoldingsSnapshot).where(HoldingsSnapshot.import_id == late.id))
    w.session.delete(late)
    w.session.flush()
    found = data(w, account)
    assert found.early is None and found.start == START
    assert [n.code for n in history_notes(found)] == ["statements_gap"]
    assert "its statements up to 22/09/2024 don't count" in "\n".join(format_report(w.report(END)))


def test_a_statement_added_between_replaced_and_transactions_reaching_back(w: World) -> None:
    account, a, _ = worked(w)
    middle = statement(w, account, d(14, 2), {a: ("10", "104", "1040")})
    found = data(w, account)
    assert found.early is not None
    assert next((t.value_date, t.quantity, t.price) for t in found.early.trades) == (
        d(21, 2), D(5), D(107))  # fmt: skip
    # An empty one: everything was sold and bought again.
    w.session.execute(delete(HoldingsSnapshot).where(HoldingsSnapshot.import_id == middle.id))
    found = data(w, account)
    assert found.early is not None
    assert [(t.value_date, t.quantity, t.price) for t in found.early.trades][:2] == [
        (d(7, 2), D(-10), D(100)), (d(21, 2), D(15), D(110))]  # fmt: skip
    chart = w.chart(END, d(1, 2))
    assert (chart[d(14, 2)].value, chart[d(14, 2)].contributions) == (D(0), D(0))
    # Transactions that begin in February: exact from there, with the old statement before them.
    w.price(a, d(15, 2), "105")
    w.file(account, period=(d(16, 2), d(31, 3)))
    w.session.query(HoldingsSnapshot).filter(
        HoldingsSnapshot.as_of == d(28, 2), HoldingsSnapshot.security_id != a.id
    ).delete()
    found = data(w, account)
    assert found.health.opening is not None and found.health.opening.start == d(16, 2)
    assert found.early is not None and found.early.exact_from == d(16, 2)
    assert all(t.value_date < d(16, 2) for t in found.early.trades)


def test_a_statement_on_the_openings_day_or_the_day_before_it(w: World) -> None:
    a = w.security("1", {d(31, 3): "120"})
    account = otsar(w, {a: "15"})
    statement(w, account, d(31, 3), {a: ("15", "119", "1785")})
    assert data(w, account).early is None  # nothing the opening doesn't say
    statement(w, account, d(30, 3), {a: ("10", "118", "1180")})
    found = data(w, account)
    assert found.early is not None and found.start == d(31, 3)
    assert flows(w, found)[:2] == [
        (d(31, 3), "opening", D(-1180)), (d(31, 3), "BUY", D(-595))]  # fmt: skip
    agree(w, d(31, 3), "1800")


def test_a_change_that_looks_like_a_split_is_asked_about(w: World) -> None:
    a = w.security("1", {d(31, 3): "12"})
    account = otsar(w, {a: "100"})
    statement(w, account, d(31, 1), {a: ("10", "100", "1000")})
    statement(w, account, d(28, 2), {a: ("100", "11", "1100")})
    [q] = split_questions(w.session, w.portfolio.id)
    assert (q.account_id, q.security_id, q.start, q.end) == (
        account.id, a.id, d(31, 1), d(28, 2))  # fmt: skip
    assert (q.units_before, q.units_after) == (D(10), D(100))
    # Until it is answered, nothing before it counts, and the page says so.
    found = data(w, account)
    assert found.start == d(1, 3)
    assert [n.code for n in history_notes(found)] == ["statements_wait_for_answer"]

    def answer(split: bool, end: date = date(2025, 2, 28)) -> None:
        answer_split(w.session, w.portfolio.id, account.id, a.id, d(31, 1), end, split)

    with pytest.raises(ValueError, match="not a change"):
        answer(True, d(27, 2))
    answer(True)
    found = data(w, account)
    assert found.start == d(1, 2) and not history_notes(found)
    assert flows(w, found)[:2] == [(d(1, 2), "opening", D(-1000)), (d(14, 2), "BUY", D(0))]
    chart = w.chart(END, d(1, 2))
    # In today's units the price goes from 10 to 11: no jump on the day the units change.
    assert abs(chart[d(13, 2)].value - 100 * (10 + D(13) / 28)) < NEAR
    assert abs(chart[d(14, 2)].value - 100 * D("10.5")) < NEAR
    one = period_return([found], w.market(), date.min, END, security_id=a.id)
    assert one is not None and one.mwr.rate == pytest.approx(0.2)  # 1000 to 1200
    with pytest.raises(ValueError, match="not a change"):
        answer(False)  # answered already

    [given] = answered_splits(w.session, w.portfolio.id)
    with pytest.raises(ValueError, match="no answer"):
        undo_split(w.session, w.portfolio.id + 1, given.id)
    undo_split(w.session, w.portfolio.id, given.id)
    assert split_questions(w.session, w.portfolio.id) == [q]
    answer(False)  # a purchase: 90 units at the midpoint
    assert flows(w, data(w, account))[1] == (d(14, 2), "BUY", D("-4995"))
    # Another statement in between makes it another question.
    statement(w, account, d(10, 2), {a: ("10", "101", "1010")})
    assert [(x.start, x.end) for x in split_questions(w.session, w.portfolio.id)] == [
        (d(10, 2), d(28, 2))]  # fmt: skip


@pytest.mark.parametrize(
    ("units", "price", "asked"),
    [("12", "84", False), ("12.5", "80", True), ("8", "125", True), ("8.1", "125", False),
     # A split in a month the price also moved (#19): down or up, units up or down.
     ("20", "44", True), ("20", "56", True), ("20", "65", True), ("5", "240", True),
     ("5", "160", True), ("100", "7", True), ("100", "14", True),
     # The line between them is the square root of the units' change.
     ("20", "70", True), ("20", "71", False), ("5", "142", True), ("5", "141", False),
     ("15", "81", True), ("15", "82", False),
     ("40", "50", False),  # as far from one as from the other
     # Ordinary purchases and sales, also in a month the price moved with or against them.
     ("20", "100", False), ("20", "130", False), ("20", "85", False), ("15", "85", False),
     ("5", "100", False), ("5", "70", False), ("5", "125", False), ("100", "60", False)],
)  # fmt: skip
def test_what_looks_like_a_split(w: World, units: str, price: str, asked: bool) -> None:
    """10 units at 100 become `units` at `price`."""
    a = w.security("1", {d(31, 3): price})
    account = otsar(w, {a: units})
    statement(w, account, d(28, 2), {a: ("10", "100", "1000")})  # against the opening
    assert bool(split_questions(w.session, w.portfolio.id)) is asked


def test_a_split_in_a_month_the_price_fell(w: World) -> None:
    """100 units at 10 become 200 at 4.4 (#19): down 12% as a split, about 55% as a trade."""
    a = w.security("1", {d(31, 3): "4.4"})
    account = otsar(w, {a: "200"})
    statement(w, account, d(31, 1), {a: ("100", "10", "1000")})
    statement(w, account, d(28, 2), {a: ("200", "4.4", "880")})
    [q] = split_questions(w.session, w.portfolio.id)
    assert (q.units_before, q.units_after) == (D(100), D(200))
    answer_split(w.session, w.portfolio.id, account.id, a.id, q.start, q.end, True)
    found = data(w, account)
    assert found.start == d(1, 2)
    assert flows(w, found)[:2] == [(d(1, 2), "opening", D(-1000)), (d(14, 2), "BUY", D(0))]
    one = period_return([found], w.market(), date.min, d(31, 3), security_id=a.id)
    assert one is not None and one.twr.rate == pytest.approx(-0.12)  # 1000 to 880


def test_a_security_without_a_price_or_a_currency(w: World) -> None:
    a = w.security("1", {d(31, 3): "120"})
    b = w.security("2", {})
    c = w.security("3", {d(31, 3): "7"})
    b.currency = None
    account = otsar(w, {a: "10", c: "1"})
    old = {a: ("10", "90", "900"), c: ("1", None, None)}
    statement(w, account, d(31, 12, 2024), old)
    # One with no currency counts at what the statement says it is worth.
    lines: Lines = {a: ("10", "100", "1000"), b: ("4", "33", "400"), c: ("1", None, "6")}
    statement(w, account, d(31, 1), lines)
    found = data(w, account)
    assert found.start == d(1, 2)
    assert flows(w, found)[0] == (d(1, 2), "opening", D(-1406))
    assert flows(w, found)[1] == (d(2, 3), "SELL", D(400))
    note = history_notes(found)[0]
    assert (note.code, note.params["security_name"]) == ("statement_unpriced", "S3")
    assert note.params["security_id"] == c.id


def test_two_currencies_for_one_security(w: World) -> None:
    """The statement has only a shekel value, the opening a dollar price: both in shekels, and
    without a rate for the dollar price the statement doesn't count."""
    a = w.security("1", {d(31, 3): "12", END: "12"}, "USD")
    account = otsar(w, {a: "10"})
    statement(w, account, d(28, 2), {a: ("8", None, "400")})
    w.rate("USD", d(30, 3), "5")
    found = data(w, account)
    assert flows(w, found)[1] == (d(16, 3), "BUY", D(-110))  # 2 at the midpoint of 50 and 60
    w.session.execute(delete(Price))
    w.price(a, d(31, 3), "12", "EUR")
    raw = checked(w.session, account)
    assert raw is not None
    [note] = history_notes(with_early(w.market(), raw, "ILS"))
    assert (note.code, note.params["currency"]) == ("statement_no_rate_at_all", "EUR")
    w.rate("EUR", d(1, 4), "4")  # after the opening's day
    [note] = history_notes(with_early(w.market(), raw, "ILS"))
    assert (note.code, note.params["security_id"]) == ("statement_no_rate", a.id)


def test_units_that_moved_to_another_account(w: World) -> None:
    """A sale here and what came in there: neither account sees a gain, and nor does the total."""
    a = w.security("1", {d(1, 1): "100", d(31, 3): "100", END: "100"})
    keep = w.security("2", {d(1, 1): "10", d(31, 3): "10", END: "10"})
    account = otsar(w, {keep: "1"})
    statement(w, account, d(31, 1), {a: ("10", "100", "1000"), keep: ("1", "10", "10")})
    statement(w, account, d(28, 2), {keep: ("1", "10", "10")})
    second = w.account("Broker")
    moved = w.file(second, period=(d(1, 1), END))
    w.row(moved, d(10, 2), T.SECURITY_TRANSFER_IN, security=a, quantity="10")
    w.holdings(second, END, {a: "10"}, cash="0")
    both = [data(w, account), data(w, second)]
    found = change(both, w.market(), date(2025, 1, 1), END)
    assert found is not None
    assert (found.closing, found.deposits, found.gain) == (D(1010), D(1010), D(0))
    assert found.exact_from == START


def test_years_chain_and_say_what_is_estimated(w: World) -> None:
    a = w.security("1", {d(31, 3): "120", END: "130"})
    account = otsar(w, {a: "10"})
    for n, days in enumerate((0, 31, 62, 90)):
        day = d(30, 11, 2024) + timedelta(days=days)
        statement(w, account, day, {a: ("10", str(100 + n), str(1000 + 10 * n))})
    years = by_year([data(w, account)], w.market(), END)
    assert [(y.start, y.end, y.exact_from) for y in years] == [
        (d(1, 12, 2024), d(31, 12, 2024), START), (d(1, 1), END, START)]  # fmt: skip
    assert [y.mwr.rate for y in years] == pytest.approx([0.01, 1300 / 1010 - 1])
    market = w.market()
    report = w.report(END)
    lines = returns_by_year(settled_daily(report, market), market, END, "ILS", View.NET)
    assert all("estimated from statements before 01/04/2025" in x for x in lines)
    loaded, _ = checked_accounts(w.session, w.portfolio)
    lines = returns_by_security(w.session, loaded, market, END, "ILS", View.NET)
    assert "S1 01/12/2024" in lines[1] and "estimated from statements before" in lines[1]


def test_accounts_without_such_a_history(w: World) -> None:
    a = w.security("1", {d(1, 1): "100"})
    inside = w.account("Broker")
    w.file(inside, period=(START, END))
    w.holdings(inside, END, {a: "1"}, cash="5")
    statement(w, inside, d(28, 2), {a: ("2", "100", "200")})
    assert data(w, inside).start == START
    chosen = otsar(w, {a: "1"}, "Chosen")
    statement(w, chosen, d(28, 2), {a: ("2", "100", "200")})
    chosen.manual_start_date = d(1, 5)  # the user's own start
    assert data(w, chosen).start == d(1, 5)
    unpriced = otsar(w, {a: "1", w.security("7", {}): "1"}, "Unpriced")
    statement(w, unpriced, d(28, 2), {a: ("2", "100", "200")})
    raw = checked(w.session, unpriced)
    assert raw is not None and early_history(w.market(), raw).early is None
    assert data(w, chosen, d(28, 2)).exact_from(date.min, END) is None


def test_market_data_is_neither_fetched_nor_checked_for_them(w: World) -> None:
    account, a, b = worked(w)
    assert early_cuts(w.session).keys() == {account.id}
    assert [s.id for s in held_securities(w.session)] == [a.id]
    assert first_needed_day(w.session, a) == d(31, 3)
    assert first_needed_day(w.session, b) is None
    assert holding_portfolios(w.session, b) == []
    assert _own_prices(w.session, a, w.portfolio.id) == []
    assert _reference_price(w.session, a, w.portfolio.id, "A.TA") is None


def test_merging_securities_keeps_the_answers(w: World) -> None:
    account, a, b = worked(w)
    old = w.security("5", {})
    for s, day in ((old, d(1, 1)), (old, d(2, 1)), (a, d(2, 1))):
        w.session.add(StatementChange(account_id=account.id, security_id=s.id, start=day, end=END,
                                      split=s is a, answered_at=w.clock))  # fmt: skip
    merge_security(w.session, old, a)
    w.session.expire_all()
    assert [(c.security_id, c.start, c.split) for c in answered_splits(w.session, w.portfolio.id)
            ] == [(a.id, d(1, 1), False), (a.id, d(2, 1), True)]  # fmt: skip
    assert b.id


def test_a_report_that_doesnt_fit_leaves_the_old_statements_in(w: World) -> None:
    """The old statements were imported last, but only a report the transactions reach is left
    out: the history before them stays."""
    account, a, _ = worked(w)
    w.price(a, d(15, 5), "125")
    wrong = statement(w, account, d(15, 5), {a: ("99", None, None)})
    wrong.imported_at = w.clock.replace(year=2024)
    latest = w.session.query(HoldingsSnapshot).filter_by(as_of=END).one()
    w.session.get_one(Import, latest.import_id).imported_at = w.clock.replace(year=2023)
    w.session.flush()
    found = data(w, account)
    assert found.ignored == {d(15, 5)}
    assert found.start == d(1, 2) and found.early is not None
    assert flows(w, found)[0] == (d(1, 2), "opening", D(-1000))


def test_a_missing_rate_takes_no_figure_away(w: World) -> None:
    """Rates reach back only to a day between the statement and the trade's day: every path
    (account, security) starts there, and before any rate the exact history stays alone."""
    a = w.security("1", {d(31, 3): "12", END: "13"}, "USD")
    b = w.security("2", {d(31, 3): "12", END: "13"})
    w.rate("USD", d(5, 3), "3.5")
    account = otsar(w, {a: "10", b: "5"})
    statement(w, account, d(28, 2), {a: ("8", "10", "360"), b: ("5", "11", "55")})
    raw = checked(w.session, account)
    assert raw is not None
    for currency in ("ILS", "USD"):
        found = with_early(w.market(), raw, currency)
        assert found.start == data(w, account, currency=currency).start == d(6, 3)
        assert [n.code for n in history_notes(found)] == ["history_from_rate"]
        for security in (a, b):
            one = period_return([found], w.market(), date.min, END, currency, View.NET, security.id)
            assert one is not None and one.start == d(6, 3)
    assert len(w.chart(END, d(1, 1))) > 0
    w.session.execute(delete(FxRate))
    w.rate("USD", d(31, 3), "3.5")
    found = with_early(w.market(), raw, "ILS")
    assert (found.early, found.start) == (None, START)
    assert [n.params["date"] for n in history_notes(found)] == [START.isoformat()]


@pytest.mark.parametrize("old_last", [True, False])
def test_an_old_statement_is_no_state_to_fall_back_to(w: World, old_last: bool) -> None:
    """The newest report doesn't fit the transactions: the account counts at what it states,
    whether or not a statement from an older, separate transactions file was imported."""
    a = w.security("1", {d(1, 1, 2015): "100", d(31, 12, 2019): "100", END: "200"})
    account = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    w.file(account, period=(d(1, 1, 2015), d(31, 12, 2015)))
    w.row(w.file(account, period=(d(1, 1, 2020), END)), d(1, 2, 2020), T.BUY, "-900", a, "9")
    reports = [(END, {a: ("5", "200", "1000")}), (d(31, 12, 2015), {a: ("3", "100", "300")})]
    for day, lines in reports if old_last else reversed(reports):
        statement(w, account, day, lines)
    total = w.report(END).total
    assert total is not None and total.value == 1000


def test_a_report_of_the_day_before_the_transactions_imported_last(w: World) -> None:
    """It is left out first, like any report just added: the total stays."""
    a = w.security("1", {d(31, 12, 2019): "100", END: "200"})
    account = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    w.row(w.file(account, period=(d(1, 1, 2020), END)), d(1, 2, 2020), T.BUY, "-900", a, "9")
    statement(w, account, END, {a: ("5", "200", "1000")})
    statement(w, account, d(31, 12, 2019), {a: ("3", "100", "300")})
    total = w.report(END).total
    assert total is not None and total.value == 1000


def test_a_split_answer_counts_only_while_it_looks_like_one(w: World) -> None:
    a = w.security("1", {d(31, 3): "12"})
    account = otsar(w, {a: "100"})
    first = statement(w, account, d(31, 1), {a: ("10", "100", "1000")})
    statement(w, account, d(28, 2), {a: ("100", "11", "1100")})
    answer_split(w.session, w.portfolio.id, account.id, a.id, d(31, 1), d(28, 2), True)
    w.session.execute(delete(HoldingsSnapshot).where(HoldingsSnapshot.import_id == first.id))
    statement(w, account, d(31, 1), {a: ("50", "10.5", "525")})  # replaced: it was a purchase
    assert flows(w, data(w, account))[1] == (d(14, 2), "BUY", D("-537.5"))


def test_an_old_security_without_a_currency_is_no_warning(w: World) -> None:
    a, b = w.security("1", {d(31, 3): "12"}), w.security("2", {})
    b.currency = None
    account = otsar(w, {a: "10"})
    statement(w, account, d(28, 2), {a: ("10", "12", "120"), b: ("1", "5", "5")})
    assert account_health(w.session, account).messages == []


def test_a_security_is_marked_only_for_days_it_was_there(w: World) -> None:
    a, b = w.security("1", {d(31, 3): "12"}), w.security("2", {})
    account = otsar(w, {a: "10"})
    statement(w, account, d(31, 12, 2024), {a: ("10", "12", "120"), b: ("1", "5", "5")})
    statement(w, account, d(31, 1), {a: ("10", "12", "120")})
    statement(w, account, d(28, 2), {a: ("10", "12", "120")})
    found = data(w, account)
    assert found.exact_from(date.min, END, b.id) == START
    assert found.exact_from(d(5, 3), END, b.id) is None
    assert found.exact_from(d(5, 3), END, a.id) == START


def test_a_checked_currency_marks_the_estimated_days_that_rest_on_it(w: World) -> None:
    """While an admin is asked about a security's currency (old#335), the days priced in it are
    marked also before the transactions; a statement's own shekel value doesn't rest on it."""
    for day in (d(31, 1), d(14, 2), d(28, 2), d(31, 3)):
        w.rate("USD", day, "3.5")
    a = w.security("1", {d(31, 3): "12", END: "13"}, "USD")
    account = otsar(w, {a: "10"})
    statement(w, account, d(31, 1), {a: ("10", "10", "350")})
    says = statement(w, account, d(28, 2), {a: ("10", "11", "385")})
    claim = SecurityClaim(
        security_id=a.id, field=ClaimField.CURRENCY, value="EUR", status=ClaimStatus.PENDING,
        created_at=datetime.now(UTC))  # fmt: skip
    w.session.add(claim)
    w.session.flush()
    w.session.add(SecurityClaimSource(claim_id=claim.id, import_id=says.id))
    w.session.flush()
    found, market = data(w, account), w.market()
    for day in (d(14, 2), d(28, 2)):
        found.position(day).value(market, a.id, D(10), day, "ILS")
    assert [(v.kind, v.security_id, v.first, v.last) for v in market.approximate_values()] == [
        ("currency_checked", a.id, d(14, 2), d(14, 2))]  # fmt: skip


def test_an_estimated_trade_in_a_checked_currency_is_marked_by_itself(w: World) -> None:
    """A security only in one old statement, gone before the transactions: its estimated purchase
    and sale are priced in its currency, so the flows alone mark it while that is checked
    (old#493)."""
    for day in (d(31, 1), d(14, 2), d(28, 2), d(16, 3), d(31, 3)):
        w.rate("USD", day, "3.5")
    a = w.security("1", {d(31, 3): "12", END: "13"})
    b = w.security("2", {}, "USD")
    account = otsar(w, {a: "10"})
    statement(w, account, d(31, 1), {a: ("10", "12", "120")})
    says = statement(w, account, d(28, 2), {a: ("10", "12", "120"), b: ("5", "20", "350")})
    statement(w, account, d(31, 3), {a: ("10", "12", "120")})
    claim = SecurityClaim(
        security_id=b.id, field=ClaimField.CURRENCY, value="EUR", status=ClaimStatus.PENDING,
        created_at=datetime.now(UTC))  # fmt: skip
    w.session.add(claim)
    w.session.flush()
    w.session.add(SecurityClaimSource(claim_id=claim.id, import_id=says.id))
    w.session.flush()
    found, market = data(w, account), w.market()
    got = [(f.day, f.kind, f.amount) for f in scope_flows([found], market, date.min, END)]
    assert got == [(d(1, 2), "opening", D(-120)), (d(14, 2), "BUY", D(-350)),
                   (d(16, 3), "SELL", D(350)), (END, "closing", D(130))]  # fmt: skip
    assert [(v.kind, v.security_id, v.first, v.last, v.days)
            for v in market.approximate_values()] == [
        ("currency_checked", b.id, d(14, 2), d(16, 3), 2)]  # fmt: skip
    # The same for the security's own flows, in each view.
    for view in View:
        market = w.market()
        scope_flows([found], market, date.min, END, "ILS", view, b.id)
        assert [(v.security_id, v.days) for v in market.approximate_values()] == [(b.id, 2)]


def test_an_opening_first_priced_after_t_keeps_the_statements_before_it(w: World) -> None:
    """A fund bought just before the transactions begin has no price on the day before T: its
    first price, held back (old#444), values the opening, so the older statements still count
    (they were all dropped before, and the history began only at its first price)."""
    a = w.security("1", {d(31, 12, 2024): "100", d(1, 4): "100", END: "100"})
    fund = w.security("2", {d(20, 4): "50", END: "50"})
    account = otsar(w, {a: "10", fund: "4"})
    statement(w, account, d(31, 1), {a: ("10", "100", None)})
    statement(w, account, d(28, 2), {a: ("10", "100", None)})
    found = data(w, account)
    assert found.early is not None and found.start == d(1, 2)
    assert history_notes(found) == []
    opening = w.market().quote(fund.id, START - timedelta(days=1))
    assert (opening.held, opening.day, opening.price) == ("first_price", d(20, 4), D(50))


def test_a_currency_only_the_early_statements_lack_is_not_asked_about(w: World) -> None:
    account, a, b = worked(w)
    a.currency = b.currency = None  # `b` is only in a statement from before the transactions
    w.session.flush()
    assert securities_without_currency(w.session) == [a]
    before = data(w, account)
    assert flows(w, before)[0] == (d(1, 2), "opening", D(-1000))  # at its shekel value
    # A line without a shekel value counts only once its currency is known.
    [line] = w.session.scalars(
        select(HoldingsSnapshot).where(HoldingsSnapshot.security_id == b.id)
    ).all()
    line.value_ils = None
    assert securities_without_currency(w.session) == [a, b]
    line.value_ils = D(1000)
    assert securities_without_currency(w.session) == [a]
    # The positions may roll forward from a report of the day before the transactions.
    line.as_of = d(31, 3)
    assert securities_without_currency(w.session) == [a, b]
    line.as_of = d(28, 2)
    # With no later report, this one is what the positions are worked out from.
    w.session.execute(delete(HoldingsSnapshot).where(HoldingsSnapshot.as_of == END))
    w.session.flush()
    assert securities_without_currency(w.session) == [a, b]
