"""An account that ever had a value never leaves the total (old#393): it counts at its last known
value, plus the money moved since, and every page agrees and says so. All figures are invented."""

from __future__ import annotations

import json
import random
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy.orm import Session

from tik.analytics.allocation import allocation
from tik.analytics.costs import left_out_by, unknown_after
from tik.analytics.flows import AccountData, View
from tik.analytics.known import (
    checked,
    estimated_prices,
    holdings_by,
    outdated,
    settle,
    since,
    values_rest_on,
    without_history,
)
from tik.analytics.market import Market
from tik.analytics.periods import by_tag, by_year, change
from tik.analytics.report import PortfolioReport, allocation_lines, format_report, portfolio_report
from tik.analytics.series import Freq, Point, value_series
from tik.db.enums import (
    AccountKind,
    CashModel,
    CashSource,
    FxSource,
    ImportStatus,
    Institution,
    PortfolioGroup,
    PriceSource,
    PriceUnit,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    CashSnapshot,
    FxRate,
    HoldingsSnapshot,
    Import,
    Portfolio,
    Price,
    Security,
    Transaction,
)
from tik.marketdata.prices import PriceQuote, PriceTable
from tik.notes import Note
from tik.reconcile.health import SPARK_BALANCE, account_health
from tik.reconcile.last_state import stated

T = TransactionType
JAN_1 = date(2025, 1, 1)


def d(day: int, month: int, year: int = 2025) -> date:
    return date(year, month, day)


class World:
    """Accounts built row by row, each with its own imports."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.portfolio = Portfolio(name="Portfolio")
        session.add(self.portfolio)
        session.flush()
        self.clock = datetime(2025, 1, 1, tzinfo=UTC)
        self.count = 0

    def account(self, name: str, institution: Institution = Institution.EXCELLENCE,
                cash: CashModel = CashModel.INSIDE,
                group: PortfolioGroup | None = None) -> Account:  # fmt: skip
        account = Account(portfolio_id=self.portfolio.id, institution=institution,
                          display_name=name, account_kind=AccountKind.BANK_SECURITIES,
                          cash_model=cash, base_currency="ILS", portfolio_group=group)  # fmt: skip
        self.session.add(account)
        self.session.flush()
        return account

    def file(self, account: Account, kind: ReportKind = ReportKind.TRANSACTIONS,
             period: tuple[date, date] | None = None, **summary: Any) -> Import:  # fmt: skip
        self.count += 1
        self.clock += timedelta(days=1)
        imp = Import(portfolio_id=self.portfolio.id, account_id=account.id,
                     file_name=f"f{self.count}", file_sha256=f"{self.count:064}", raw_path="x",
                     imported_at=self.clock, status=ImportStatus.COMMITTED, report_kind=kind,
                     period_from=period and period[0], period_to=period and period[1],
                     summary_json=summary or None)  # fmt: skip
        self.session.add(imp)
        self.session.flush()
        return imp

    def row(self, imp: Import, day: date, kind: TransactionType, amount: str = "0",
            security: Security | None = None, quantity: str | None = None, currency: str = "ILS",
            ref: str | None = None, raw: dict[str, Any] | None = None) -> Transaction:  # fmt: skip
        self.count += 1
        assert imp.account_id is not None
        t = Transaction(account_id=imp.account_id, import_id=imp.id,
                        security_id=security.id if security else None,
                        fingerprint=f"r{self.count}", value_date=day, type=kind, raw_action="x",
                        quantity=D(quantity) if quantity else None, currency=currency,
                        amount_ccy=D(amount), transfer_ref=ref, raw_json=raw or {})  # fmt: skip
        self.session.add(t)
        self.session.flush()
        return t

    def holdings(self, account: Account, day: date, held: dict[Security, str],
                 cash: str | None = None, values: dict[Security, str] | None = None,
                 ) -> Import:  # fmt: skip
        imp = self.file(account, ReportKind.HOLDINGS)
        for security, quantity in held.items():
            value = (values or {}).get(security)
            self.session.add(HoldingsSnapshot(
                account_id=account.id, import_id=imp.id, as_of=day, security_id=security.id,
                quantity=D(quantity), value_ils=D(value) if value else None))  # fmt: skip
        if cash is not None:
            self.session.add(CashSnapshot(account_id=account.id, import_id=imp.id, as_of=day,
                                          currency="ILS", amount=D(cash),
                                          source=CashSource.REPORTED))  # fmt: skip
        self.session.flush()
        return imp

    def security(self, number: str, prices: dict[date, str], currency: str = "ILS") -> Security:
        found = Security(tase_number=number, name=f"S{number}", currency=currency,
                         price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
        self.session.add(found)
        self.session.flush()
        for day, close in prices.items():
            self.price(found, day, close, currency)
        return found

    def price(self, security: Security, day: date, close: str, currency: str = "ILS") -> None:
        self.session.add(Price(security_id=security.id, date=day, source=PriceSource.MANUAL,
                               close=D(close), currency=currency,
                               unit=PriceUnit.MAJOR))  # fmt: skip
        self.session.flush()

    def rate(self, currency: str, day: date, rate: str) -> None:
        self.session.add(FxRate(currency=currency, date=day, source=FxSource.BOI,
                                rate_to_ils=D(rate)))  # fmt: skip
        self.session.flush()

    # ---- What the pages show

    def market(self) -> Market:
        return Market(self.session, self.portfolio.id)

    def report(self, end: date, currency: str = "ILS",
               group: PortfolioGroup | None = None) -> PortfolioReport:  # fmt: skip
        return portfolio_report(self.session, self.market(), self.portfolio, end, currency,
                                View.NET, group)  # fmt: skip

    def settled(self, end: date, currency: str = "ILS", daily: bool = True) -> list[AccountData]:
        accounts = self.session.query(Account).order_by(Account.id).all()
        found = [settle(self.session, a, self.market(), end, currency, daily=daily)
                 for a in accounts]  # fmt: skip
        return [f for f in found if isinstance(f, AccountData)]

    def chart(self, end: date, start: date = date.min, currency: str = "ILS") -> dict[date, Point]:
        freq = Freq.MONTH if start == date.min else Freq.DAY
        points = value_series(self.settled(end, currency), self.market(), start, end, freq,
                              currency)  # fmt: skip
        return {p.day: p for p in points}


def agree(w: World, end: date, total: str, currency: str = "ILS") -> PortfolioReport:
    """Every page gives the same value for the same day: the summary (its lines and groups), the
    change this year, the chart's last point, Allocation and the CLI; per account too."""
    report = w.report(end, currency)
    assert report.total is not None
    near = D("0.000001")
    assert abs(report.total.value - D(total)) < near, report.total.value
    assert abs(sum((x.value for x in report.lines), D(0)) - D(total)) < near
    if report.group_totals:
        assert abs(sum((x.value for x in report.group_totals), D(0)) - D(total)) < near
    for g in {x.group for x in report.lines}:
        one = w.report(end, currency, g).total
        assert one is not None
        assert abs(one.value - sum(x.value for x in report.lines if x.group is g)) < near
    year = change(w.settled(end, currency), w.market(), date(end.year, 1, 1), end, currency)
    assert year is None or abs(year.closing - D(total)) < near
    loaded = w.settled(end, currency)
    assert abs(w.chart(end, currency=currency)[end].value - D(total)) < near
    assert abs(w.chart(end, end - timedelta(days=3), currency)[end].value - D(total)) < near
    assert abs(allocation(loaded, w.market(), end, currency).total - D(total)) < near
    for line in report.lines:
        mine = [x for x in loaded if x.account.id == line.account_id]
        assert abs(allocation(mine, w.market(), end, currency).total - line.value) < near
        [*_, last] = value_series(mine, w.market(), date.min, end, Freq.MONTH, currency)
        assert last.day == end and abs(last.value - line.value) < near
    text = format_report(report)
    assert any(x.startswith("Total") and f"value {D(total):,.2f}" in x for x in text)
    shown = allocation_lines(w.session, loaded, w.market(), end, currency)[0]
    assert shown.endswith(f"total {D(total):,.2f} {currency}")
    return report


# ---- Money moved from an outdated account


def moved_money(session: Session, ref: str | None) -> World:
    """A (cash inside) held 10 X and 1,000 on 30/06; X is 100, then 110 from 01/11 and 120 from
    20/11. A new report of 10/11 shows 12 X, which doesn't fit. A sends 500 to B on 12/11, which
    arrives on 14/11. B held 300 in cash."""
    w = World(session)
    x = w.security("1100001", {d(31, 12, 2024): "100", d(31, 10): "100", d(1, 11): "110",
                               d(20, 11): "120"})  # fmt: skip
    a, b = w.account("A"), w.account("B", group=PortfolioGroup.RETIREMENT)
    rows = w.file(a, period=(d(1, 12, 2024), d(31, 12)))
    w.row(rows, d(12, 11), T.CASH_WITHDRAWAL, "-500", ref=ref)
    w.holdings(a, d(30, 6), {x: "10"}, "1000")
    w.holdings(a, d(10, 11), {x: "12"}, "1000")
    other = w.file(b, period=(d(1, 12, 2024), d(31, 12)))
    w.row(other, d(14, 11), T.CASH_DEPOSIT, "500", ref=ref)
    cash = w.security("1100009", {d(1, 12, 2024): "1"})
    w.holdings(b, d(30, 6), {cash: "0"}, "300")
    return w


@pytest.mark.parametrize("ref", [None, "pair"])
def test_money_moved_from_an_outdated_account(session: Session, ref: str | None) -> None:
    w = moved_money(session, ref)
    agree(w, d(9, 11), "2400")  # A 10 x 110 + 1,000, B 300: nothing is outdated yet
    assert w.report(d(9, 11)).lines[0].outdated is None
    report = agree(w, d(11, 11), "2400")
    stale = report.lines[0].outdated
    assert stale is not None and (stale.as_of, stale.value) == (d(9, 11), D(2100))
    assert stale.reason.code == "holdings_differ" and not stale.without_report
    assert report.problems == [] and report.left_out == [] and report.lines[1].outdated is None
    assert any(t.startswith("  note: outdated, as of 09/11/2025: ") for t in format_report(report))
    assert [x.value for x in agree(w, d(13, 11), "1900").lines] == [D(1600), D(300)]  # on its way
    for end in (d(14, 11), d(19, 11), d(20, 11)):  # X moving to 120 isn't a gain of A's
        assert [x.value for x in agree(w, end, "2400").lines] == [D(1600), D(800)]
    year = change(w.settled(d(14, 11)), w.market(), JAN_1, d(14, 11))
    assert year is not None
    assert (year.opening, year.deposits, year.gain, year.closing) == (2300, 0, 100, 2400)
    # The chart: no day shows a gain or a loss for A turning outdated, or for the transfer.
    chart = w.chart(d(14, 11), d(1, 11))
    for day in (d(9, 11), d(10, 11), d(11, 11), d(12, 11), d(13, 11), d(14, 11)):
        # from 01/11, where X is worth 110 that day: 10 x 10 gained since 31/10
        assert chart[day].value - chart[day].contributions == 100, day
    between = 2400 if ref else 1900
    assert [chart[d(n, 11)].value for n in (12, 13)] == [between, between]
    assert chart[d(11, 11)].value == chart[d(14, 11)].value == 2400


def test_allocation_scales_the_last_known_holdings(session: Session) -> None:
    w = moved_money(session, None)
    a = w.settled(d(14, 11))[0]
    held = holdings_by(a, w.market(), d(14, 11), "ILS")
    assert sum(h.value for h in held) == D(1600)  # 2,100 less the 500 sent
    assert {h.security_id is None: round(h.value, 2) for h in held} == {
        False: D("838.10"), True: D("761.90"),  # 1,100 and 1,000, each x 1,600 / 2,100
    }  # fmt: skip
    assert all(h.quantity is None and h.price is None for h in held)
    untouched = holdings_by(a, w.market(), d(11, 11), "ILS")
    assert [(h.value, h.quantity, h.price) for h in untouched if h.security_id] == [
        (D(1100), D(10), D(110))
    ]


def test_a_loan_isnt_scaled_with_the_holdings(session: Session) -> None:
    """Money paid into an outdated account with a loan pays the loan; it buys nothing."""
    from tik.analytics.periods import TagGroup

    w = World(session)
    x = w.security("1100001", {d(1, 6): "100"})
    a = w.account("A")
    w.holdings(a, d(30, 6), {x: "200"}, "-10000")
    rows = w.file(a, period=(d(1, 7), d(31, 7)))
    w.row(rows, d(10, 7), T.CASH_DEPOSIT, "5000")
    w.row(rows, d(20, 7), T.CASH_WITHDRAWAL, "-15000")
    assert agree(w, d(12, 7), "15000").lines[0].outdated is not None
    [settled] = w.settled(d(12, 7))
    shown = {h.security_id: h.value for h in holdings_by(settled, w.market(), d(12, 7), "ILS")}
    assert shown == {x.id: 20000, None: -5000}
    tag = TagGroup(1, "Stocks", frozenset({x.id}))
    tagged = by_tag(session, [settled], w.market(), date.min, d(12, 7), [tag])
    assert [r.value for r in tagged] == [20000, -5000]
    # All of its own money taken out: the stocks and the loan against them are still there.
    agree(w, d(31, 7), "0")
    [settled] = w.settled(d(31, 7))
    shown = {h.security_id: h.value for h in holdings_by(settled, w.market(), d(31, 7), "ILS")}
    assert shown == {x.id: 20000, None: -20000}


def test_known_only_to_the_day_before_its_start(session: Session) -> None:
    w = World(session)
    x = w.security("1100001", {d(1, 12, 2024): "100"})
    a = w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(a, period=(JAN_1, d(30, 6)))
    w.row(rows, JAN_1, T.BUY, "-2000", x, "20")
    w.holdings(a, d(31, 12, 2024), {x: "10"})
    w.holdings(a, JAN_1, {x: "12"})
    report = agree(w, d(30, 6), "3000")  # 10 x 100, and the 2,000 bought since
    [line] = report.lines
    assert line.outdated is not None and line.outdated.as_of == d(31, 12, 2024)
    assert line.nominal.rate is None


def test_known_only_to_a_day_long_before_its_start(session: Session) -> None:
    w = World(session)
    x = w.security("1100001", {d(1, 12, 2024): "100"})
    a = w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    a.manual_start_date = d(1, 8)
    rows = w.file(a, period=(JAN_1, d(31, 12)))
    w.row(rows, d(15, 7), T.SELL, "1200", x, "-12")
    w.holdings(a, d(30, 6), {x: "20"})
    w.holdings(a, d(10, 7), {x: "10"})
    for end in (d(31, 7), d(1, 8), d(30, 9)):
        report = agree(w, end, "800")  # 20 x 100 less the 1,200 sold, taken off once
        assert report.lines[0].outdated is not None
        assert report.lines[0].outdated.as_of == d(9, 7)
    assert w.report(d(1, 7)).lines == [] and w.report(d(1, 7)).left_out == []


def test_one_account_unpriced_on_new_year_keeps_the_change_of_the_rest(session: Session) -> None:
    """Y came in an exchange in November and left on 01/03 with no price at all (nor a cost, so
    nothing estimates it: old#444): the account's change this year counts from then, and the other
    account's and the total's are still shown."""
    from tik.analytics.report import returns_by_year, settled_daily
    from tik.api.routes.analytics import summary

    w = World(session)
    x, y = w.security("1100001", {d(1, 1, 2024): "100"}), w.security("1100002", {})
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 2, 2024), T.BUY, "-1000", x, "10")
    w.row(rows, d(1, 11, 2024), T.INTERNAL_TRANSFER, "0", y, "2")
    w.row(rows, d(1, 3), T.INTERNAL_TRANSFER, "0", y, "-2")
    other = w.account("Other", Institution.OTSAR, CashModel.OUTSIDE)
    w.row(w.file(other, period=(d(1, 1, 2024), d(31, 12))), d(1, 2, 2024), T.BUY, "-500", x, "5")
    end = d(30, 6)
    agree_total = w.report(end).total
    assert agree_total is not None and agree_total.value == 1500
    out = summary(session, w.portfolio, end)
    assert out.total is not None and out.total.this_year is not None
    assert out.total.this_year.closing == out.total.value == 1500
    assert out.total.this_year.gain == 0
    assert [x.this_year is not None for x in out.lines] == [True, True]
    assert [[n.code for n in x.notes] for x in out.lines] == [["history_from_price"], []]
    market = w.market()
    report = portfolio_report(session, market, w.portfolio, end, "ILS", View.NET)
    text = returns_by_year(settled_daily(report, market), market, end, "ILS", View.NET)
    assert not any(x.startswith("skipped") for x in text)
    assert any(x.startswith("note: Bank: its history counts from ") for x in text)
    assert any(x.startswith("Total 2025") for x in text)


def test_a_contradiction_after_the_end_date_changes_nothing_before_it(session: Session) -> None:
    """Y has a price only from the end day itself (held back before it, old#444), and a later report
    doesn't fit: nothing before that report changes."""
    from tik.api.routes.analytics import summary

    w = World(session)
    x, y = w.security("1100001", {d(1, 1, 2024): "100"}), w.security("1100002", {d(30, 6): "50"})
    a = w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(a, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(2, 1, 2024), T.BUY, "-1000", x, "10")
    w.row(rows, d(1, 11, 2024), T.INTERNAL_TRANSFER, "0", y, "2")
    w.holdings(a, d(31, 8), {x: "10", y: "2"})
    w.holdings(a, d(30, 11), {x: "12", y: "2"})
    for end in (d(29, 6), d(30, 6), d(1, 7)):
        report = agree(w, end, "1100")
        assert report.lines[0].outdated is None
        out = summary(session, w.portfolio, end)
        assert out.total is not None and out.total.value == D(1100)
        assert out.total.this_year is not None and out.total.this_year.closing == D(1100)
    stale = agree(w, d(31, 12), "1100").lines[0].outdated
    assert stale is not None and stale.as_of == d(29, 11)


def test_a_cent_below_zero_isnt_a_loan(session: Session) -> None:
    w = World(session)
    x = w.security("1100001", {d(1, 5): "100"})
    a = w.account("A")
    w.holdings(a, d(30, 6), {x: "100"}, "-0.01")
    w.row(w.file(a, period=(d(1, 6), d(31, 7))), d(10, 7), T.CASH_WITHDRAWAL, "-9000")
    w.holdings(a, d(5, 7), {x: "120"}, "-0.01")  # doesn't fit
    assert agree(w, d(12, 7), "999.99").lines[0].outdated is not None
    [settled] = w.settled(d(12, 7))
    held = holdings_by(settled, w.market(), d(12, 7), "ILS")
    assert {h.security_id: round(h.value, 1) for h in held} == {x.id: 1000, None: 0}


def test_a_newer_report_with_only_cash(session: Session) -> None:
    w = World(session)
    x = w.security("1100001", {d(1, 3): "100"})
    a = w.account("A")
    w.holdings(a, d(31, 3), {x: "5"}, "50")
    w.holdings(a, d(30, 6), {}, "700")
    assert agree(w, d(31, 7), "700").lines[0].outdated is not None
    agree(w, d(30, 4), "550")


def test_the_returns_end_at_the_last_valued_day(session: Session) -> None:
    w = moved_money(session, "pair")
    a = w.settled(d(20, 11))[0]
    assert a.last_day(d(20, 11)) == d(9, 11)
    [*_, year] = by_year([a], w.market(), d(20, 11))
    assert year.end == d(9, 11)
    assert year.twr.rate == pytest.approx(0.05)  # 2,000 on 31/12 to 2,100: nothing after it


# ---- A price or a rate that was never there


def unpriced_arrival(session: Session) -> tuple[World, Account, Security, Security]:
    """Cash outside the account. 10 X at 117 since 01/03; 5 Y arrive on 10/07, with no price."""
    w = World(session)
    x = w.security("1100001", {d(1, 3): "100", d(30, 6): "117"})
    y = w.security("1100002", {})
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 3), T.BUY, "-1000", x, "10")
    w.row(rows, d(10, 7), T.SECURITY_TRANSFER_IN, "0", y, "5")
    w.row(rows, d(15, 7), T.BUY, "-117", x, "1")
    return w, bank, x, y


def test_an_unpriced_security_keeps_the_rest_at_its_last_value(session: Session) -> None:
    w, _, _, y = unpriced_arrival(session)
    agree(w, d(9, 7), "1170")
    report = agree(w, d(12, 7), "1170")
    stale = report.lines[0].outdated
    assert stale is not None and stale.as_of == d(9, 7)
    assert (stale.reason.code, stale.reason.params["security_id"]) == ("no_price", y.id)
    assert report.lines[0].valued_to == d(9, 7) and report.problems == []
    assert report.total is not None and report.total.name.startswith(
        "Total, some accounts outdated"
    )
    agree(w, d(15, 7), "1287")  # 117 paid for another X
    # Once Y has a price nothing is outdated, and its first price is held back to its arrival
    # (old#444): the history isn't cut, and Y arrives at what it is worth, so no gain is invented.
    w.price(y, d(25, 7), "40")
    after = agree(w, d(25, 7), "1487")  # 11 x 117 + 5 x 40
    assert after.lines[0].outdated is None
    year = change(after.settled, w.market(), JAN_1, d(25, 7))
    assert year is not None and (year.opening, year.deposits, year.gain) == (0, 1317, 170)
    later = agree(w, d(31, 7), "1487")
    assert not any("its history counts from" in n for n in later.lines[0].notes)


def test_an_opening_without_a_price_is_held_at_its_first_price(session: Session) -> None:
    """Nothing prices X before 10/04: its first price is held back (old#444), so the history keeps
    its start, and the page says strongly that its figures then rest on estimates."""
    w = World(session)
    x = w.security("1100001", {d(10, 4): "100", d(30, 6): "130"})
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    w.file(bank, period=(JAN_1, d(30, 6)))
    w.holdings(bank, d(30, 6), {x: "10"})  # held from before 01/01, first priced on 10/04
    report = agree(w, d(30, 6), "1300")
    assert report.left_out == [] and report.problems == [] and report.lines[0].outdated is None
    assert report.lines[0].since == JAN_1  # opened at the close of 10/04, held back
    [point, *_] = w.chart(d(30, 6)).values()
    assert point.day == d(31, 1)
    [note] = [n for n in report.lines[0].notes if n.code == "estimated_prices_large"]
    assert note.params == {"account": "Bank", "start": "2024-12-31", "end": "2025-06-29"}


def test_a_day_without_a_price_in_the_middle(session: Session) -> None:
    """X is bought on 01/02 without a price and first priced on 01/04: what was paid per unit
    stands in until then (old#444), so the chart and the yield both start at the purchase."""
    w = World(session)
    x = w.security("1100001", {d(1, 4): "100", d(30, 6): "130"})
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    w.row(w.file(bank, period=(JAN_1, d(30, 6))), d(1, 2), T.BUY, "-1000", x, "10")
    report = agree(w, d(30, 6), "1300")
    assert report.lines[0].since == JAN_1 and report.lines[0].nominal.rate is not None
    [first, *_] = w.settled(d(30, 6))
    assert first.start == JAN_1
    assert next(iter(w.chart(d(30, 6)).values())).day == d(31, 1)
    market = w.market()
    held = market.quote(x.id, d(15, 3))
    assert (held.price, held.day, held.held) == (D(100), d(1, 2), "cost")
    assert [v.kind for v in market.approximate_values()] == ["cost"]


def test_a_currency_without_any_rate(session: Session) -> None:
    w = World(session)
    a = w.account("A")
    rows = w.file(a, period=(JAN_1, d(31, 12)))
    w.row(rows, d(1, 2), T.CASH_DEPOSIT, "1000")
    w.row(rows, d(1, 5), T.CASH_DEPOSIT, "50", currency="EUR")
    w.row(rows, d(1, 6), T.CASH_DEPOSIT, "200")
    report = agree(w, d(30, 6), "1200")
    stale = report.lines[0].outdated
    assert stale is not None and stale.as_of == d(30, 4)
    assert (
        stale.reason.code == "no_rate_at_all" and report.problems == []
    )  # said once, as its reason


def test_another_move_that_cant_be_valued_is_said(session: Session) -> None:
    w = moved_money(session, None)
    z = w.security("1100007", {})
    imp = session.query(Import).order_by(Import.id).first()
    assert imp is not None
    w.row(imp, d(15, 11), T.SECURITY_TRANSFER_IN, "0", z, "3")
    w.row(imp, d(16, 11), T.SECURITY_TRANSFER_OUT, "0", z, "-1")
    report = w.report(d(20, 11))
    assert report.lines[0].value == D(1600)
    assert [(p.code, p.params["security_id"]) for p in report.problems] == [("no_price", z.id)]
    # Priced from the second move on: held back to the first (old#444), so both count.
    w.price(z, d(16, 11), "10")
    assert w.report(d(20, 11)).lines[0].value == D(1620)


def test_an_account_that_never_had_a_value_is_left_out(session: Session) -> None:
    w, _, _, y = unpriced_arrival(session)
    new = w.account("New", Institution.OTSAR, CashModel.OUTSIDE)
    w.row(w.file(new, period=(JAN_1, d(31, 12))), d(1, 2), T.SECURITY_TRANSFER_IN, "0", y, "1")
    empty = w.account("Empty")
    report = agree(w, d(15, 7), "1287")
    assert report.left_out == [new.id, empty.id]
    assert [p.code for p in report.problems] == ["no_price", "account_incomplete"]
    assert all(p.params["account"] for p in report.problems)
    assert report.total is not None and report.total.name.startswith("Total (without New, Empty)")


# ---- Data that fails a check


def test_an_older_report_imported_last_is_left_out(session: Session) -> None:
    """The file just added is the likely culprit, also when the good report is newer."""
    w = World(session)
    x = w.security("1100001", {d(1, 1): "100", d(30, 3): "100", d(30, 6): "110"})
    a = w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    w.file(a, period=(JAN_1, d(30, 6)))
    w.holdings(a, d(30, 6), {x: "10"})
    w.holdings(a, d(31, 3), {x: "7"})
    report = agree(w, d(30, 6), "1100")
    stale = report.lines[0].outdated
    assert stale is not None and stale.without_report and stale.as_of == d(30, 6)
    assert report.lines[0].valued_to is None
    assert agree(w, d(30, 3), "1000").lines[0].outdated is None  # before the report left out


def test_a_partial_report_doesnt_make_the_value_collapse(session: Session) -> None:
    w = World(session)
    held = {w.security(f"11000{n:02}", {JAN_1: "100"}): "1" for n in range(10)}
    a = w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    w.file(a, period=(JAN_1, d(31, 7)))
    w.holdings(a, d(30, 6), held)
    w.holdings(a, d(31, 7), dict([next(iter(held.items()))]))
    report = agree(w, d(31, 7), "1000")
    assert report.lines[0].outdated is not None
    assert report.lines[0].outdated.as_of == d(30, 7)


def test_only_a_holdings_report(session: Session) -> None:
    w = World(session)
    x, y = w.security("1100001", {d(1, 6): "100"}), w.security("1100002", {})
    a = w.account("A")
    w.holdings(a, d(30, 6), {x: "5", y: "2"}, "50", {x: "480", y: "70"})
    report = agree(w, d(31, 7), "620")  # 5 x 100 + the 70 its report says + 50
    [line] = report.lines
    assert line.outdated is not None and line.outdated.as_of == d(30, 6)
    assert line.outdated.reason.code == "no_transactions"
    assert line.nominal.rate is None and line.since == d(30, 6)
    points = w.chart(d(31, 7))
    assert all(p.value == p.contributions == 620 for p in points.values())  # no gain invented
    assert min(points) == d(30, 6)
    assert w.report(d(29, 6)).left_out == [a.id]  # nothing is stated by then
    same_day = w.report(d(30, 6)).lines[0].outdated
    assert same_day is not None and not same_day.without_report


def test_a_stated_value_beats_a_later_price_held_back(session: Session) -> None:
    """Y's first price comes after the report: what the report states it is worth still counts,
    not that price held back (old#444)."""
    w = World(session)
    x, y = w.security("1100001", {d(1, 6): "100"}), w.security("1100002", {d(20, 7): "1000"})
    a = w.account("A")
    w.holdings(a, d(30, 6), {x: "5", y: "2"}, "50", {x: "480", y: "70"})
    report = agree(w, d(31, 7), "620")  # 5 x 100 + the 70 its report says + 50
    assert not any("S1100002" in label for label in report.approximate)


def pension(w: World, *reports: tuple[date, date, str, str, list[tuple[date, str]]]) -> Account:
    account = w.account("Fund", Institution.PHOENIX)
    account.account_kind = AccountKind.PENSION
    for start, end, opening, closing, deposits in reports:
        imp = w.file(account, period=(start, end), statement={"opening": opening,
                                                              "closing": closing})  # fmt: skip
        for day, amount in deposits:
            w.row(imp, day, T.CASH_DEPOSIT, amount)
    w.session.flush()
    return account


GOOD = (JAN_1, d(30, 9), "9000", "10000", [(d(1, 5), "1000")])
BROKEN = (d(1, 10), d(31, 12), "10700", "11600",
          [(d(5, 10), "300"), (d(5, 11), "300"), (d(5, 12), "300")])  # fmt: skip


def test_a_pension_report_that_starts_elsewhere(session: Session) -> None:
    w = World(session)
    pension(w, GOOD, BROKEN)
    report = agree(w, d(31, 12), "10900")  # 10,000 and the three deposits
    stale = report.lines[0].outdated
    assert stale is not None
    assert (stale.as_of, stale.reason.code) == (d(30, 9), "report_starts_away")
    assert [y.end for y in by_year(report.settled, w.market(), d(31, 12))] == [d(30, 9)]
    year = change(report.settled, w.market(), JAN_1, d(31, 12))
    assert year is not None and (year.opening, year.deposits, year.gain) == (9000, 1900, 0)
    assert agree(w, d(30, 6), "10000").lines[0].outdated is None  # an end before the break
    # Next year it is in the opening and the closing: no gain.
    agree(w, d(31, 1, 2026), "10900")


def test_only_a_broken_pension_report(session: Session) -> None:
    w = World(session)
    start, end, opening, _, deposits = BROKEN
    pension(w, (start, end, opening, "12000", deposits))  # the rows reach 11,600
    report = agree(w, d(31, 12), "12000")
    stale = report.lines[0].outdated
    assert stale is not None and stale.reason.code == "rows_miss_balance"


def test_a_pensions_rows_after_its_latest_report_count_everywhere(session: Session) -> None:
    w = World(session)
    account = pension(w, GOOD)
    w.row(w.file(account), d(1, 12), T.CASH_DEPOSIT, "250")  # a correction: no period
    report = agree(w, d(31, 12), "10250")
    assert report.lines[0].outdated is None and report.lines[0].valued_to == d(30, 9)


def old_rate_pension(session: Session) -> World:
    """A pension whose latest report is of 30/06, worth 10,000, and the newest dollar rate, 4, is
    of 01/06 (#104)."""
    w = World(session)
    pension(w, (JAN_1, d(30, 6), "9000", "10000", [(d(1, 5), "1000")]))
    for day in (d(31, 12, 2024), d(1, 5), d(1, 6)):
        w.rate("USD", day, "4")
    return w


def test_an_old_rate_a_pensions_latest_report_rests_on_is_in_the_value(session: Session) -> None:
    """Shown in dollars at 31/10: its value uses that rate on 30/06, and nothing does at the end."""
    w = old_rate_pension(session)
    report = agree(w, d(31, 10), "2500", "USD")
    assert report.lines[0].outdated is None and report.lines[0].valued_to == d(30, 6)
    found = [(v.kind, v.name, v.as_of, v.last, v.in_value) for v in report.last_known]
    assert found == [("last_rate", "USD", d(1, 6), d(30, 6), True)]
    assert "last known USD exchange rate: from 01/06/2025" in format_report(report)
    assert w.report(d(31, 10)).last_known == []  # in shekels nothing rests on it


def test_an_account_that_starts_after_the_end_rests_on_no_rate(session: Session) -> None:
    w = old_rate_pension(session)
    found = checked(session, session.query(Account).one())
    assert found is not None
    assert values_rest_on([found], w.market(), d(1, 12, 2024), "USD") == set()
    assert values_rest_on([found], w.market(), d(31, 10), "USD") != set()


def test_an_emptied_pension_rests_on_no_rate(session: Session) -> None:
    """All of it left after its latest report: the total has nothing of it left."""
    w = old_rate_pension(session)
    account = session.query(Account).one()
    w.row(w.file(account), d(1, 8), T.CASH_WITHDRAWAL, "-10000")  # a correction: no period
    report = agree(w, d(31, 10), "0", "USD")
    assert report.rests_on == set()
    assert [(v.kind, v.in_value) for v in report.last_known] == [("last_rate", False)]


def test_two_outdated_accounts(session: Session) -> None:
    w = moved_money(session, "pair")
    b = session.query(Account).filter(Account.display_name == "B").one()
    cash = session.query(Security).filter(Security.tase_number == "1100009").one()
    w.holdings(b, d(8, 11), {cash: "4"}, "300")
    for end in (d(10, 11), d(11, 11), d(14, 11), d(30, 11)):
        report = agree(w, end, "2400")
        assert [x.outdated and x.outdated.as_of for x in report.lines] == [d(9, 11), d(7, 11)]
    chart = w.chart(d(14, 11), d(1, 11))
    assert {p.value for day, p in chart.items()} == {D(2400)}  # on its way: still the portfolio's


def test_units_moved_to_a_valued_account(session: Session) -> None:
    w = moved_money(session, None)
    x = session.query(Security).filter(Security.tase_number == "1100001").one()
    a, b = (session.query(Import).filter(Import.account_id == n,
                                         Import.report_kind == ReportKind.TRANSACTIONS).one()
            for n in (1, 2))  # fmt: skip
    w.row(a, d(18, 11), T.SECURITY_TRANSFER_OUT, "0", x, "-4")
    w.row(b, d(18, 11), T.SECURITY_TRANSFER_IN, "0", x, "4")
    w.price(x, d(18, 11), "110")
    report = agree(w, d(18, 11), "2400")
    assert [line.value for line in report.lines] == [D(1160), D(1240)]  # 4 x 110 moved


def test_everything_sold_since(session: Session) -> None:
    w = World(session)
    x = w.security("1100001", {d(31, 12, 2024): "100", d(1, 6): "110"})
    a = w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(a, period=(JAN_1, d(31, 12)))
    w.holdings(a, d(30, 6), {x: "10"})
    w.holdings(a, d(31, 7), {x: "12"})
    w.row(rows, d(1, 9), T.SELL, "1300", x, "-10")
    agree(w, d(31, 8), "1100")
    report = agree(w, d(30, 9), "0")  # not -200
    assert report.lines[0].outdated is None
    year = change(report.settled, w.market(), JAN_1, d(30, 9))
    assert year is not None and (year.opening, year.deposits, year.gain) == (1000, -1100, 100)
    assert holdings_by(report.settled[0], w.market(), d(30, 9), "ILS") == []


def test_a_partial_sale_for_more_than_it_was_worth(session: Session) -> None:
    w = World(session)
    x = w.security("1100001", {JAN_1: "100"})
    a = w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(a, period=(JAN_1, d(31, 12)))
    w.holdings(a, d(30, 6), {x: "10"})
    w.holdings(a, d(31, 7), {x: "12"})
    w.row(rows, d(1, 9), T.SELL, "1300", x, "-9")
    report = agree(w, d(30, 9), "0")  # never below zero, and still outdated: a unit is left
    assert report.lines[0].outdated is not None


def test_money_into_an_account_that_was_empty(session: Session) -> None:
    w = World(session)
    account = pension(w, (JAN_1, d(30, 6), "0", "0", []))
    w.row(w.file(account), d(1, 8), T.CASH_DEPOSIT, "400")
    agree(w, d(31, 8), "400")


def test_past_years_and_dollars(session: Session) -> None:
    """An account last valued in an earlier year is in the opening and the closing."""
    w = moved_money(session, "pair")
    for day in (d(1, 12, 2024), d(20, 11), d(1, 2, 2026)):
        w.rate("USD", day, "4")
    agree(w, d(14, 11), "600", "USD")
    w.file(w.session.query(Account).filter(Account.display_name == "B").one(),
           period=(d(1, 1, 2026), d(1, 3, 2026)))  # fmt: skip
    report = agree(w, d(1, 2, 2026), "2400")
    year = change(report.settled, w.market(), d(1, 1, 2026), d(1, 2, 2026))
    assert year is not None and (year.opening, year.deposits, year.gain) == (2400, 0, 0)
    chart = w.chart(d(1, 2, 2026), d(1, 1, 2026))
    assert all(p.value == p.contributions == 2400 for p in chart.values())


def test_tags_add_up_to_the_total(session: Session) -> None:
    from tik.analytics.periods import TagGroup

    w = moved_money(session, "pair")
    x = session.query(Security).filter(Security.tase_number == "1100001").one()
    w.price(x, d(30, 11, 2024), "100")
    loaded = [c for a in session.query(Account).order_by(Account.id) if (c := checked(session, a))]
    tag = TagGroup(1, "Stocks", frozenset({x.id}))
    for start in (date.min, d(12, 11)):  # also a period that starts after A's last valued day
        rows = by_tag(session, loaded, w.market(), start, d(20, 11), [tag])
        assert rows[0].kind == "tag" and rows[-1].kind == "cash"
        assert round(rows[0].value, 2) == D("838.10")
        assert round(sum(r.value for r in rows), 2) == 2400


# ---- Every check that can fail


def holdings_world(w: World, institution: Institution = Institution.OTSAR) -> tuple[Any, ...]:
    x = w.security("1100001", {date(2024, 1, 1): "100"})
    model = CashModel.OUTSIDE if institution is Institution.OTSAR else CashModel.INSIDE
    return x, w.account("A", institution, model)


def transactions_missing(w: World) -> str:
    x, a = holdings_world(w)
    w.file(a, period=(JAN_1, d(30, 6)))
    w.holdings(a, d(30, 6), {x: "10"})
    w.file(a, period=(d(1, 8), d(30, 11)))  # July is missing
    return "1000"


def holdings_after_the_transactions(w: World) -> str:
    x, a = holdings_world(w)
    w.file(a, period=(JAN_1, d(30, 6)))
    w.holdings(a, d(30, 6), {x: "10"})
    w.holdings(a, d(31, 10), {x: "15"})
    return "1000"


def before_opened(w: World) -> str:
    x, a = holdings_world(w, Institution.IBKR)
    a.opened_at = d(1, 3)
    rows = w.file(a, period=(JAN_1, d(30, 11)))
    w.row(rows, d(1, 2), T.CASH_DEPOSIT, "5")
    w.holdings(a, d(30, 6), {x: "10"}, "0")
    return "1000"


def negative_quantity(w: World) -> str:
    x, a = holdings_world(w)
    w.row(w.file(a, period=(JAN_1, d(30, 11))), d(1, 2), T.BUY, "-2000", x, "20")
    w.holdings(a, d(30, 6), {x: "10"})
    return "1000"


def negative_cash(w: World) -> str:
    x, a = holdings_world(w, Institution.EXCELLENCE)
    w.row(w.file(a, period=(JAN_1, d(30, 11))), d(1, 2), T.CASH_DEPOSIT, "900")
    w.holdings(a, d(30, 6), {x: "10"}, "50")
    return "1050"


def spark_chain(w: World) -> str:
    x, a = holdings_world(w, Institution.SPARK)
    rows = w.file(a, period=(JAN_1, d(30, 11)))
    for day, amount, balance in [(d(1, 2), "100", "100"), (d(1, 8), "50", "150"),
                                 (d(1, 10), "50", "999")]:  # fmt: skip
        w.row(rows, day, T.CASH_DEPOSIT, amount, raw={SPARK_BALANCE: balance})
    w.holdings(a, d(30, 6), {x: "10"})
    return "1200"  # to 30/09: 1,000 + 150; then the 50 that came in


def spark_chain_before_its_report(w: World) -> str:
    x, a = holdings_world(w, Institution.SPARK)
    rows = w.file(a, period=(JAN_1, d(30, 11)))
    w.row(rows, d(1, 2), T.CASH_DEPOSIT, "100", raw={SPARK_BALANCE: "100"})
    w.row(rows, d(1, 3), T.CASH_DEPOSIT, "50", raw={SPARK_BALANCE: "777"})
    w.holdings(a, d(30, 6), {x: "10"})
    return "1777"  # what the report and the running balance state


def ledger(w: World, rows: list[tuple[date, str, str, str, str | None]]) -> Account:
    """A Kraken account's rows: day, asset, wallet, amount, balance."""
    btc = Security(symbol="BTC", name="BTC", currency="USD", price_unit=PriceUnit.CRYPTO,
                   kind=SecurityKind.CRYPTO)  # fmt: skip
    w.session.add(btc)
    w.session.flush()
    w.session.add(Price(security_id=btc.id, date=JAN_1, source=PriceSource.MANUAL, close=D(100),
                        currency="ILS", unit=PriceUnit.CRYPTO))  # fmt: skip
    a = w.account("A", Institution.KRAKEN)
    imp = w.file(a, period=(JAN_1, d(30, 11)))
    for n, (day, asset, wallet, amount, balance) in enumerate(rows):
        raw = {"asset": asset, "wallet": wallet, "amount": amount, "fee": "0", "txid": f"L{n}",
               "balance": balance, "time": f"{day.isoformat()} 10:00:00"}  # fmt: skip
        w.row(imp, day, T.SECURITY_TRANSFER_IN, "0", btc, amount, "USD", raw=raw)
    return a


def ledger_chain(w: World) -> str:
    ledger(w, [(d(1, 2), "XXBT", "spot", "10", "10"), (d(1, 5), "XXBT", "spot", "2", "77")])
    return "1200"  # 10 coins to 30/04, then 2 more


def ledger_no_balance(w: World) -> str:
    ledger(w, [(d(1, 2), "XXBT", "spot", "10", "10"), (d(1, 5), "XXBT", "spot", "2", None)])
    return "1200"


def ledger_names(w: World) -> str:
    ledger(w, [(d(1, 2), "XXBT", "spot", "10", "10"), (d(1, 5), "XBT", "spot", "2", "12")])
    return "1200"


def ledger_breaks_at_once(w: World) -> str:
    ledger(w, [(d(1, 2), "XXBT", "spot", "10", "10"), (d(1, 2), "XBT", "spot", "2", "12")])
    return "1200"  # no earlier state: what the ledger itself says, the later name only


@pytest.mark.parametrize(
    ("build", "code"),
    [
        (transactions_missing, "transactions_missing"),
        (holdings_after_the_transactions, "transactions_missing"),
        (before_opened, "transactions_before_opened"),
        (negative_quantity, "negative_opening_quantity"),
        (negative_cash, "negative_opening_cash"),
        (spark_chain, "cash_chain_breaks"),
        (spark_chain_before_its_report, "cash_chain_breaks"),
        (ledger_chain, "ledger_chain_breaks"),
        (ledger_no_balance, "ledger_no_balance"),
        (ledger_names, "asset_several_names"),
        (ledger_breaks_at_once, "asset_several_names"),
    ],
)
def test_every_failing_check_keeps_the_account_in_the_total(
    session: Session, build: Any, code: str
) -> None:
    w = World(session)
    total = build(w)
    [account] = session.query(Account)
    assert account_health(session, account).status == "fail"
    end = d(30, 11)
    report = agree(w, end, total)
    stale = report.lines[0].outdated
    assert stale is not None and stale.reason.code == code
    assert stale.as_of < end and report.left_out == []
    json.dumps(stale.reason.params)  # plain values, for the API


def test_an_earlier_state_changes_nothing_by_default(session: Session) -> None:
    w = moved_money(session, None)
    a = session.query(Account).filter(Account.display_name == "A").one()
    assert account_health(session, a).status == "fail"
    then = account_health(session, a, until=d(9, 11))
    assert then.status == "ok" and then.anchor == d(30, 6) and then.transactions == []
    without = account_health(session, a, without=frozenset({d(10, 11)}))
    assert without.status == "ok" and len(without.transactions) == 1
    found = checked(session, a)
    assert found is not None and found.known_to == d(9, 11) and found.ignored == {d(10, 11)}
    assert isinstance(found.reason, Note)
    tail = since(found, w.market(), d(20, 11), "ILS")
    assert (tail.base, tail.steps, tail.emptied) == (D(2100), ((d(12, 11), D(-500)),), False)
    assert outdated(found, w.market(), d(9, 11), "ILS") is None


# ---- One security without a price never cuts the history (old#444)


def bought_late(session: Session, units: str) -> tuple[World, Security]:
    """X held since 2024, priced daily enough; Y bought on 01/03/2025 at 50 (the trade's own
    price) and next priced on 30/04, at 60: nothing prices it in between."""
    w = World(session)
    x = w.security("1100001", {d(2, 1, 2024) + timedelta(days=7 * n): "100" for n in range(80)})
    y = w.security("1100002", {d(30, 4): "60"})
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(30, 4)))
    w.row(rows, d(2, 1, 2024), T.BUY, "-1000", x, "10").price = D(100)
    w.row(rows, d(1, 3), T.BUY, str(-50 * int(units)), y, units).price = D(50)
    session.flush()
    return w, y


def test_a_purchase_is_the_price_point_before_the_gap(session: Session) -> None:
    w, y = bought_late(session, "1")
    report = agree(w, d(30, 4), "1060")
    line = report.lines[0]
    assert line.since == d(1, 1, 2024) and line.outdated is None  # 2024 isn't cut
    [found] = w.settled(d(30, 4))
    assert found.known_from is None and found.estimated_note is None  # Y is a small part
    market = w.market()
    between = market.quote(y.id, d(31, 3))  # from the purchase's price towards 30/04's
    assert between.estimated_between == (d(1, 3), d(30, 4)) and 50 < between.price < 60
    assert "estimated" in {v.kind for v in market.approximate_values()}
    assert next(p.day for p in w.chart(d(30, 4)).values()) == d(31, 1, 2024)


def test_estimated_prices_over_a_fifth_of_the_value_are_said_with_their_period(
    session: Session,
) -> None:
    w, _ = bought_late(session, "100")  # 5,000 of Y beside 1,000 of X
    report = agree(w, d(30, 4), "7000")
    assert report.lines[0].since == d(1, 1, 2024)
    [note] = [
        n for n in report.lines[0].notes if getattr(n, "code", "") == "estimated_prices_large"
    ]
    # A trade's price stands in for 7 days around it, so the estimate runs from the 8th day on,
    # up to the day before Y's next price.
    assert note.params == {"account": "Bank", "start": "2025-03-09", "end": "2025-04-29"}
    assert "from 09/03/2025 to 29/04/2025" in note


def held_at(session: Session, prices: dict[date, str], end: date,
            kind: SecurityKind = SecurityKind.ETF) -> dict[str, Any] | None:  # fmt: skip
    """The period `estimated_prices_large` names for an account that has held one fund, with these
    prices, since before 01/01; None without the warning."""
    w = World(session)
    x = w.security("1100001", prices)
    x.kind = kind
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    w.file(bank, period=(JAN_1, end))
    w.holdings(bank, end, {x: "10"})
    [found] = w.settled(end)
    note = found.estimated_note
    return None if note is None else {k: v for k, v in note.params.items() if k != "account"}


DEC_31 = d(31, 12, 2024)


def test_estimates_between_monthly_prices_are_not_warned_about(session: Session) -> None:
    ends = [JAN_1 + timedelta(days=n) for n in range(-1, 365)]
    prices = {day: "100" for day in ends if (day + timedelta(days=1)).day == 1}
    assert held_at(session, prices, d(31, 12)) is None


@pytest.mark.parametrize(
    ("gap", "said"),
    [
        (45, None),
        # A price stands in for the 10 days after it; the estimate runs to the day before the next.
        (46, {"start": "2025-01-11", "end": "2025-02-14"}),
    ],
)
def test_an_estimate_counts_over_a_gap_of_more_than_a_month_and_a_half(
    session: Session, gap: int, said: dict[str, str] | None
) -> None:
    assert held_at(session, {DEC_31: "100", DEC_31 + timedelta(days=gap): "110"}, d(28, 2)) == said


def test_only_the_long_gap_is_named_among_short_ones(session: Session) -> None:
    prices = {DEC_31: "100", d(31, 1): "101", d(28, 2): "102", d(31, 5): "105", d(30, 6): "106"}
    assert held_at(session, prices, d(30, 6)) == {"start": "2025-03-11", "end": "2025-05-30"}


def test_a_price_held_back_counts_however_short_the_time(session: Session) -> None:
    prices = {d(12, 1): "100", d(10, 2): "101"}
    assert held_at(session, prices, d(10, 2)) == {"start": "2024-12-31", "end": "2025-01-11"}


def test_a_price_held_from_a_cost_counts_however_short_the_time(session: Session) -> None:
    w = World(session)
    x = w.security("1100001", {d(20, 3): "101", d(31, 3): "102"})
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(JAN_1, d(31, 3)))
    w.row(rows, d(10, 3), T.BUY, "-1000", x, "10")  # no price: its cost is 100 a unit
    [found] = w.settled(d(31, 3))
    assert found.estimated_note is not None
    assert found.estimated_note.params == {
        "account": "Bank", "start": "2025-03-10", "end": "2025-03-19",
    }  # fmt: skip


def test_a_money_market_fund_may_have_a_gap_of_two_months(session: Session) -> None:
    prices = {DEC_31: "100", d(28, 2): "101"}  # 59 days
    assert held_at(session, prices, d(28, 2), SecurityKind.MONEY_MARKET) is None


def test_a_money_market_fund_over_a_longer_gap_is_warned_about(session: Session) -> None:
    prices = {DEC_31: "100", d(1, 3): "101"}  # a day over two calendar months
    said = held_at(session, prices, d(1, 3), SecurityKind.MONEY_MARKET)
    assert said == {"start": "2025-01-11", "end": "2025-02-28"}


def test_a_trade_inside_a_long_gap_splits_it_into_short_ones(session: Session) -> None:
    w = World(session)
    x = w.security("1100001", {DEC_31: "100", d(15, 3): "102"})  # 74 days apart
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(JAN_1, d(15, 3)))
    w.row(rows, d(5, 2), T.BUY, "-101", x, "1").price = D(101)
    w.holdings(bank, d(15, 3), {x: "11"})
    session.flush()
    [found] = w.settled(d(15, 3))
    assert found.estimated_note is None


@pytest.mark.parametrize(
    ("priced", "at_most"),
    [
        (slice(None), 0),  # nothing can be rough, so nothing is worked out
        # One fund of the twenty has a price a year: it is valued each week, with the few others
        # that show it is under a fifth.
        (slice(None, None, 12), 15 * 53 * 6),
        # It stops being priced for four months, in all these years: only those weeks are valued.
        (slice(60, 64), 20 * 6),
    ],
)
def test_the_estimated_share_of_a_long_history_costs_few_prices(
    session: Session, monkeypatch: pytest.MonkeyPatch, priced: slice, at_most: int
) -> None:
    """15 years of 20 funds priced monthly, the last time weeks before the end, and no day over a
    fifth: pricing every fund on every week looked at would be 15,000 estimates (#53)."""
    start, end = d(1, 1, 2010), d(20, 1)
    month_ends = [day - timedelta(days=1) for day in
                  (date(year, month, 1) for year in range(2010, 2026) for month in range(1, 13))
                  if day <= end]  # fmt: skip
    one = month_ends[priced]
    if priced.start:
        one = [day for day in month_ends if day not in one]
    w = World(session)
    funds = [
        w.security(f"11{n:05}", dict.fromkeys(month_ends if n else one, "100")) for n in range(20)
    ]
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    w.file(bank, period=(start, end))
    w.holdings(bank, end, dict.fromkeys(funds, "10"))
    held = checked(session, bank)
    assert held is not None
    computed = 0
    quote = PriceTable.quote

    def counted(table: PriceTable, day: date) -> PriceQuote:
        nonlocal computed
        computed += 1
        return quote(table, day)

    monkeypatch.setattr(PriceTable, "quote", counted)
    assert estimated_prices(held, w.market(), end, "ILS") is None
    assert computed <= at_most
    assert at_most == 0 or computed > 0


@pytest.mark.parametrize(
    ("rough", "other", "cash", "said"),
    [
        ("1", "0", "399", True),  # 100 of 499
        ("1", "0", "400", False),  # 100 of 500: exactly a fifth isn't more than one
        ("1", "2", "199", True),
        ("1", "2", "200", False),
        ("1", "5", "-300", False),  # a loan doesn't shrink the whole: 100 of 900, not of 300
        ("-1", "0", "300", True),  # a short position counts by its size
        ("1", "-5", "0", False),  # also among the rest: 100 of 600
    ],
)
def test_the_estimated_share_is_of_everything_held_counted_gross(
    session: Session, rough: str, other: str, cash: str, said: bool
) -> None:
    """X is first priced on 31/03, so its price before that is held back: rough. Y and the cash
    aren't. Every unit is worth 100."""
    end = d(31, 3)
    w = World(session)
    x = w.security("1100001", {end: "100"})
    y = w.security("1100002", {DEC_31 + timedelta(days=n): "100" for n in range(0, 91, 10)})
    bank = w.account("Broker")
    w.file(bank, period=(JAN_1, end))
    w.holdings(bank, end, {x: "1", y: "1"}, cash="1")
    data = checked(session, bank)
    assert data is not None and data.health.opening is not None
    # Set here: a loan or a short position comes from trades, never from a checked opening.
    opening = replace(data.health.opening, quantities={x.id: D(rough), y.id: D(other)},
                      cash={"ILS": D(cash)})  # fmt: skip
    data = replace(data, health=replace(data.health, opening=opening))
    assert (estimated_prices(data, w.market(), end, "ILS") is not None) is said


# ---- What an outdated account's later days and older reports say (#18)


def emptied_then_unpriced(session: Session) -> tuple[World, Account, Security]:
    """10 X bought at 100 on 01/02/2024 and sold at 120 on 01/10/2024; 5 Y, with no price, arrive
    on 10/03/2025."""
    w = World(session)
    x = w.security("1100001", {d(1, 1, 2024): "100", d(30, 9, 2024): "100", d(1, 10, 2024): "120"})
    y = w.security("1100002", {})
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 2, 2024), T.BUY, "-1000", x, "10")
    w.row(rows, d(1, 10, 2024), T.SELL, "1200", x, "-10")
    w.row(rows, d(10, 3), T.SECURITY_TRANSFER_IN, "0", y, "5")
    return w, bank, y


def test_an_emptied_account_keeps_its_years_when_something_unpriced_arrives(
    session: Session,
) -> None:
    w, _, y = emptied_then_unpriced(session)
    assert agree(w, d(9, 3), "0").lines[0].outdated is None
    report = agree(w, d(30, 6), "0")
    assert report.left_out == [] and report.problems == []
    stale = report.lines[0].outdated
    assert stale is not None and (stale.as_of, stale.value) == (d(9, 3), 0)
    assert (stale.reason.code, stale.reason.params["security_id"]) == ("no_price", y.id)
    chart = w.chart(d(30, 6))
    assert (chart[d(31, 10, 2024)].value, chart[d(31, 10, 2024)].contributions) == (0, -200)
    assert chart[d(30, 9, 2024)].value == 1000
    assert chart[d(30, 6)].value - chart[d(30, 6)].contributions == 200  # the gain of 2024 stays
    years = by_year(report.settled, w.market(), d(30, 6))
    assert years[0].start == d(1, 2, 2024) and years[0].twr.rate == pytest.approx(0.2)


def test_a_newer_report_that_states_its_worth_beats_nothing(session: Session) -> None:
    w, bank, y = emptied_then_unpriced(session)
    w.holdings(bank, d(31, 5), {y: "5"}, values={y: "700"})
    agree(w, d(30, 5), "0")
    stale = agree(w, d(30, 6), "700").lines[0].outdated
    assert stale is not None and (stale.as_of, stale.reason.code) == (d(31, 5), "no_price")


def test_an_emptied_account_that_only_held_unpriced_things_never_had_a_value(
    session: Session,
) -> None:
    w = World(session)
    y, z = w.security("1100002", {}), w.security("1100003", {})
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(JAN_1, d(31, 12)))
    w.row(rows, d(1, 2), T.SECURITY_TRANSFER_IN, "0", y, "5")
    w.row(rows, d(1, 3), T.SECURITY_TRANSFER_OUT, "0", y, "-5")
    w.row(rows, d(1, 4), T.SECURITY_TRANSFER_IN, "0", z, "5")
    assert w.report(d(30, 6)).left_out == [bank.id]


def test_a_report_from_before_it_was_emptied_doesnt_count(session: Session) -> None:
    w, bank, _ = emptied_then_unpriced(session)
    x = session.query(Security).filter(Security.tase_number == "1100001").one()
    w.holdings(bank, d(30, 6, 2024), {x: "10"})
    stale = agree(w, d(30, 6), "0").lines[0].outdated
    assert stale is not None and stale.as_of == d(9, 3)


def test_a_leftover_of_cash_doesnt_hide_a_newer_report(session: Session) -> None:
    w = World(session)
    y = w.security("1100002", {})
    a = w.account("A")
    rows = w.file(a, period=(JAN_1, d(31, 12)))
    w.row(rows, d(1, 2), T.CASH_DEPOSIT, "1000")
    w.row(rows, d(1, 3), T.CASH_WITHDRAWAL, "-999.50")
    w.row(rows, d(1, 4), T.SECURITY_TRANSFER_IN, "0", y, "5")
    agree(w, d(30, 5), "0.50")
    w.holdings(a, d(31, 5), {y: "5"}, "0.50", {y: "700"})
    agree(w, d(30, 6), "700.50")


@pytest.mark.parametrize("inside", [False, True])
def test_an_account_valued_only_by_what_moved_in_stays(session: Session, inside: bool) -> None:
    """Something unpriced is held all along, so no day can be valued in full: the account counts at
    what else came in. Emptied, and then sent something unpriced again, it counts at 0."""
    w = World(session)
    x, y = w.security("1100001", {JAN_1: "100"}), w.security("1100002", {})
    a = w.account("A") if inside else w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(a, period=(JAN_1, d(31, 12)))
    w.row(rows, d(1, 2), T.SECURITY_TRANSFER_IN, "0", y, "5")
    if inside:
        w.row(rows, d(1, 3), T.CASH_DEPOSIT, "1000")
        w.row(rows, d(1, 5), T.CASH_WITHDRAWAL, "-1000")
    else:
        w.row(rows, d(1, 3), T.SECURITY_TRANSFER_IN, "0", x, "10")
        w.row(rows, d(1, 5), T.SECURITY_TRANSFER_OUT, "0", x, "-10")
    w.row(rows, d(2, 5), T.SECURITY_TRANSFER_OUT, "0", y, "-5")
    w.row(rows, d(1, 7), T.SECURITY_TRANSFER_IN, "0", y, "5")
    agree(w, d(1, 4), "1000")
    agree(w, d(1, 6), "0")
    stale = agree(w, d(1, 8), "0").lines[0].outdated
    assert stale is not None and stale.as_of == d(30, 6)


def test_a_move_that_isnt_counted_isnt_a_skipped_account(session: Session) -> None:
    w = moved_money(session, None)
    z = w.security("1100007", {})
    imp = session.query(Import).order_by(Import.id).first()
    assert imp is not None
    w.row(imp, d(15, 11), T.SECURITY_TRANSFER_IN, "0", z, "3")
    new = w.account("New", Institution.OTSAR, CashModel.OUTSIDE)
    w.row(w.file(new, period=(JAN_1, d(31, 12))), d(1, 2), T.SECURITY_TRANSFER_IN, "0", z, "1")
    text = format_report(w.report(d(20, 11)))
    assert [x.split(":")[0] for x in text if x.startswith(("skipped", "a move"))] == [
        "a move that is not counted", "skipped New",
    ]  # fmt: skip
    assert any(x.startswith("a move that is not counted: A: ") for x in text)


@pytest.mark.parametrize("fee", [None, d(5, 2, 2026)])
def test_costs_dont_miss_an_account_that_ended_before_the_period(
    session: Session, fee: date | None
) -> None:
    """A report of 31/07 doesn't fit, and everything is sold on 01/09: the account is missing from
    2025, and from a later year only when it still has a row there."""
    w = World(session)
    x = w.security("1100001", {d(31, 12, 2024): "100"})
    a = w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(a, period=(JAN_1, d(31, 12, 2027)))
    w.holdings(a, d(30, 6), {x: "10"})
    w.holdings(a, d(31, 7), {x: "12"})
    sale = w.row(rows, d(1, 9), T.SELL, "1000", x, "-10")
    if fee is not None:
        w.row(rows, fee, T.FEE_OTHER, "-3")
    found = checked(session, a)
    assert found is not None and found.known_to == d(30, 7)

    def missing(year: int) -> bool:
        entry = unknown_after(session, found, d(31, 12, 2027))
        assert entry is not None
        return bool(left_out_by([entry], date(year, 1, 1), date(year, 12, 31)))

    assert [missing(y) for y in (2025, 2026, 2027)] == [True, fee is not None, False]
    assert unknown_after(session, found, d(31, 8)) == (a.id, d(31, 7), None)  # not sold yet
    session.delete(sale)
    session.flush()
    found = checked(session, a)
    assert found is not None and [missing(y) for y in (2025, 2026, 2027)] == [True] * 3


@pytest.mark.parametrize("cash", [False, True])
def test_costs_miss_an_account_that_later_reports_still_show(session: Session, cash: bool) -> None:
    """The rows sell everything, but the reports after it still show something: rows are missing,
    so it didn't end."""
    w = World(session)
    x = w.security("1100001", {d(31, 12, 2024): "100"})
    a = w.account("A") if cash else w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    nothing = "0" if cash else None
    rows = w.file(a, period=(JAN_1, d(31, 12, 2027)))
    w.holdings(a, d(30, 6), {x: "10"}, nothing)
    w.holdings(a, d(31, 7), {x: "12"}, nothing)
    w.row(rows, d(1, 9), T.SELL, "1000", x, "-10")
    if cash:
        w.row(rows, d(1, 9), T.CASH_WITHDRAWAL, "-1000")
    w.row(rows, d(5, 2, 2026), T.FEE_OTHER, "0")
    found = checked(session, a)
    assert found is not None
    entry = unknown_after(session, found, d(31, 12, 2027))
    assert entry is not None and entry[2] == d(5, 2, 2026)
    w.holdings(a, d(31, 12), {} if cash else {x: "2"}, "200" if cash else None)
    found = checked(session, a)
    assert found is not None and found.known_to == d(30, 7)
    assert unknown_after(session, found, d(31, 12, 2027)) == (a.id, d(31, 7), None)


def test_a_securitys_chart_has_no_gain_from_an_account_known_only_before_it(
    session: Session,
) -> None:
    w = World(session)
    x = w.security("1100001", {d(31, 12, 2024): "100", d(28, 2): "100", d(1, 3): "110"})
    a = w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(a, period=(JAN_1, d(30, 6)))
    w.row(rows, JAN_1, T.BUY, "-2000", x, "20")
    w.holdings(a, d(31, 12, 2024), {x: "10"})
    w.holdings(a, JAN_1, {x: "12"})
    found = checked(session, a)
    assert found is not None and not found.history and found.known_to == d(31, 12, 2024)

    def points(start: date, end: date) -> list[Point]:
        return value_series([found], w.market(), start, end, Freq.MONTH, security_id=x.id)

    shown = {p.day: (p.value, p.contributions) for p in points(date.min, d(31, 3))}
    assert shown == {d(31, 1): (1000, 1000), d(28, 2): (1000, 1000), d(31, 3): (1100, 1000)}
    assert points(date.min, d(31, 12, 2024)) == []  # it joins only after its last known day


def test_a_securitys_chart_before_the_first_rate(session: Session) -> None:
    """No rate on the day before it joins: what it brings is what its first point is worth."""
    w = World(session)
    x = w.security("1100001", {d(31, 12, 2024): "100"}, "USD")
    a = w.account("A", Institution.OTSAR, CashModel.OUTSIDE)
    w.row(w.file(a, period=(JAN_1, d(30, 6))), JAN_1, T.BUY, "-2000", x, "20")
    w.holdings(a, d(31, 12, 2024), {x: "10"})
    w.holdings(a, JAN_1, {x: "12"})
    w.rate("USD", d(20, 1), "4")
    found = checked(session, a)
    assert found is not None and found.known_to == d(31, 12, 2024)
    points = value_series([found], w.market(), date.min, d(28, 2), Freq.MONTH, security_id=x.id)
    assert [(p.value, p.contributions) for p in points] == [(4000, 4000)] * 2


def test_a_securitys_chart_from_after_an_accounts_last_valued_day(session: Session) -> None:
    w = moved_money(session, None)
    x = session.query(Security).filter(Security.tase_number == "1100001").one()
    a = checked(session, session.query(Account).filter(Account.display_name == "A").one())
    assert a is not None and a.history and a.known_to == d(9, 11)
    w.price(x, d(19, 11), "110")
    w.price(x, d(10, 11), "110")
    market = w.market()
    points = value_series([a], market, d(15, 11), d(20, 11), Freq.DAY, security_id=x.id)
    assert [(p.value, p.contributions) for p in points] == [(1100, 1100)] * 5 + [(1200, 1100)]
    within = value_series([a], market, d(5, 11), d(20, 11), Freq.DAY, security_id=x.id)
    assert (within[-1].value, within[-1].contributions) == (1200, 1100)


def test_an_older_report_stands_in_for_one_that_cant_be_valued(session: Session) -> None:
    w = World(session)
    x, y = w.security("1100001", {JAN_1: "100"}), w.security("1100002", {})
    a = w.account("A")
    w.holdings(a, d(31, 3), {x: "5"}, "50")
    w.holdings(a, d(30, 4), {x: "6", y: "1"}, "50", {y: "70"})
    w.holdings(a, d(31, 5), {x: "6", y: "2"}, "50")
    w.holdings(a, d(30, 6), {x: "6", y: "3"}, "50")
    assert agree(w, d(30, 4), "720").lines[0].outdated is not None
    stale = agree(w, d(31, 7), "720").lines[0].outdated  # 6 x 100 + the 70 stated + 50
    assert stale is not None and stale.as_of == d(30, 4)
    assert (stale.reason.code, stale.reason.params["security_id"]) == ("no_price", y.id)


def test_a_zero_in_a_currency_without_a_rate_needs_none(session: Session) -> None:
    w = World(session)
    x = w.security("1100001", {JAN_1: "100"})
    a = w.account("A")
    w.holdings(a, d(31, 3), {x: "1"}, "50")
    imp = w.holdings(a, d(30, 6), {x: "5"}, "50")
    session.add(CashSnapshot(account_id=a.id, import_id=imp.id, as_of=d(30, 6), currency="EUR",
                             amount=D(0), source=CashSource.REPORTED))  # fmt: skip
    session.flush()
    stale = agree(w, d(31, 7), "550").lines[0].outdated
    assert stale is not None and stale.as_of == d(30, 6)


def test_a_ledgers_earlier_day_stands_in_for_one_that_cant_be_valued(session: Session) -> None:
    w = World(session)
    a = ledger(w, [(d(1, 2), "XXBT", "spot", "10", "10"), (d(1, 2), "XBT", "spot", "2", "12")])
    new = Security(symbol="NEW", name="NEW", currency="USD", price_unit=PriceUnit.CRYPTO,
                   kind=SecurityKind.CRYPTO)  # fmt: skip
    session.add(new)
    session.flush()
    raw = {"asset": "NEW", "wallet": "spot", "amount": "3", "fee": "0", "txid": "N", "balance": "3",
           "time": "2025-05-01 10:00:00"}  # fmt: skip
    w.row(w.file(a), d(1, 5), T.SECURITY_TRANSFER_IN, "0", new, "3", "USD", raw=raw)
    assert checked(session, a) is None
    stale = agree(w, d(30, 6), "1200").lines[0].outdated
    assert stale is not None and (stale.as_of, stale.reason.code) == (d(1, 2), "no_price")


def test_the_reason_is_the_missing_price_that_sets_the_day(session: Session) -> None:
    """The report that doesn't match is of after the missing price, and even after the end."""
    w, bank, x, y = unpriced_arrival(session)
    w.holdings(bank, d(30, 6), {x: "10"})
    w.holdings(bank, d(31, 8), {x: "99", y: "5"})
    found = checked(session, bank)
    assert found is not None and found.reason is not None
    assert (found.known_to, found.reason.code) == (d(30, 8), "holdings_differ")
    for end in (d(12, 7), d(30, 9)):
        stale = w.report(end).lines[0].outdated
        assert stale is not None and (stale.as_of, stale.reason.code) == (d(9, 7), "no_price")
        assert stale.reason.params["security_id"] == y.id


def test_a_move_without_a_price_cuts_the_history_at_its_day(session: Session) -> None:
    """Y arrives and leaves on one day: every day can be valued, the two moves can't."""
    w = World(session)
    x, y = w.security("1100001", {JAN_1: "100"}), w.security("1100002", {})
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(JAN_1, d(31, 12)))
    w.row(rows, d(1, 2), T.BUY, "-1000", x, "10")
    w.row(rows, d(1, 3), T.SECURITY_TRANSFER_IN, "0", y, "5")
    w.row(rows, d(1, 3), T.SECURITY_TRANSFER_OUT, "0", y, "-5")
    report = agree(w, d(30, 6), "1000")
    [found] = report.settled
    assert report.lines[0].outdated is None and found.known_from == d(2, 3)
    assert found.cut_by is not None and found.cut_by.params["security_id"] == y.id
    assert [getattr(n, "code", "") for n in report.lines[0].notes] == ["history_from_price"]


def test_why_an_account_that_counts_has_no_returns(session: Session) -> None:
    w = World(session)
    a = w.account("A")
    w.row(w.file(a, period=(JAN_1, d(31, 12))), d(1, 2), T.CASH_DEPOSIT, "100", currency="EUR")
    w.rate("EUR", d(30, 6), "4")
    [found] = agree(w, d(30, 6), "400").settled  # valued on one day: nothing to compare it with
    assert not found.history and found.reason is None
    assert without_history(found).code == "history_from_rate"
    assert without_history(replace(found, known_from=None)).code == "account_incomplete"
    said = without_history(replace(found, reason=Note("no_price", "no price", security_id=1)))
    assert (said.code, said.params["account"]) == ("no_price", "A")


def test_nothing_stated_by_the_end(session: Session) -> None:
    """A pension and a Kraken account whose first report, or row, is after the end."""
    w = World(session)
    start, end, opening, _, deposits = BROKEN
    pension(w, (start, end, opening, "12000", deposits))
    ledger_breaks_at_once(w)
    for account in session.query(Account):
        health = account_health(session, account)
        assert list(stated(session, health, d(31, 1))) == []
        assert len(list(stated(session, health, d(31, 12)))) == 1
        assert isinstance(settle(session, account, w.market(), d(31, 1)), Note)


def test_an_account_with_a_value_never_leaves_the_total(session: Session) -> None:
    """Invented accounts at random (a fixed seed): one that has a value at some end date is in the
    total at every later one."""
    chance = random.Random(18)
    w = World(session)
    priced = w.security("1100001", {d(1, 1, 2024): "100"})
    later = w.security("1100002", {d(1, 6): "40"})
    never = w.security("1100003", {})
    for n in range(40):
        kind = chance.choice([Institution.OTSAR, Institution.EXCELLENCE])
        model = CashModel.OUTSIDE if kind is Institution.OTSAR else CashModel.INSIDE
        a = w.account(f"A{n}", kind, model)
        held: dict[Security, int] = {priced: 0, later: 0, never: 0}
        rows = w.file(a, period=(JAN_1, d(31, 12))) if chance.random() < 0.8 else None
        for month in range(1, 12):
            x = chance.choice([priced, priced, later, never])
            move = -held[x] if held[x] and chance.random() < 0.6 else chance.randint(1, 9)
            if rows is not None and chance.random() < 0.5:
                held[x] += move
                w.row(rows, d(5, month), T.SECURITY_TRANSFER_IN if move > 0 else
                      T.SECURITY_TRANSFER_OUT, "0", x, str(move))  # fmt: skip
            if chance.random() < 0.2:
                wrong = chance.choice([0, 0, 1])
                shown = {s: str(q + wrong) for s, q in held.items() if q + wrong}
                cash = "10" if model is CashModel.INSIDE else None
                if shown or cash:
                    w.holdings(a, d(20, month), shown, cash)
    valued: set[int] = set()
    for month in range(1, 13):
        report = w.report(d(28, month))
        assert not valued & set(report.left_out), month
        valued |= {x.account_id for x in report.lines if x.value and x.account_id is not None}
    assert len(valued) > 20
