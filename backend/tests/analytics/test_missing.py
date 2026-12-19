"""What cuts an account's history, named with what would bring the days back (#39). All figures are
invented."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics.flows import AccountData, View
from tik.analytics.known import history_notes, settle
from tik.analytics.missing import Fix, Missing, missing_data
from tik.analytics.report import returns_by_year
from tik.analytics.series import Freq
from tik.api.routes.analytics import _compute_returns, _compute_value_series, summary
from tik.api.routes.datahealth import _prices
from tik.db.enums import CashModel, Institution, ReportKind, SecurityKind, TransactionType
from tik.db.models import Account, HoldingsSnapshot, Security, StatementChange
from tik.reconcile.price_gaps import price_gaps

from .helpers import flat_cpi
from .test_known import World, d

T = TransactionType
END = d(30, 6)


@pytest.fixture(autouse=True)
def _cpi(session: Session) -> None:
    flat_cpi(session)


def moved_through(w: World, *securities: Security, name: str = "Bank") -> Account:
    """Cash outside the account: X bought in February 2024, and the securities in from an exchange
    in November and out on 1 March, with no price or cost."""
    x = w.security(f"110000{w.count}", {d(1, 1, 2024): "100"})
    bank = w.account(name, Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 2, 2024), T.BUY, "-1000", x, "10")
    for n, y in enumerate(securities):
        w.row(rows, d(1 + n, 11, 2024), T.INTERNAL_TRANSFER, "0", y, "2")
        w.row(rows, d(1 + n, 3), T.INTERNAL_TRANSFER, "0", y, "-2")
    return bank


def share(w: World, number: str) -> Security:
    """Priced from Yahoo by its ticker, which has nothing for it."""
    y = w.security(number, {})
    y.ticker = "GONE.TA"
    return y


def found(w: World) -> list[Missing]:
    return missing_data(w.session, w.portfolio.id, END)


def codes(w: World) -> list[tuple[str, Fix | None]]:
    return [(m.note.code, m.fix) for m in found(w)]


def test_the_security_that_cuts_the_history_is_named(session: Session) -> None:
    w = World(session)
    y = share(w, "1200001")
    bank = moved_through(w, y)
    [m] = found(w)
    assert (m.account_id, m.note.code, m.fix) == (bank.id, "history_from_price", Fix.PRICE)
    settled = settle(session, bank, w.market(), END, daily=True)
    assert isinstance(settled, AccountData)
    assert m.note.params == {"account": "Bank", "date": settled.start.isoformat(),
                             "security_id": y.id, "security_name": y.name}  # fmt: skip
    # The account starts with its transactions once Y has a price.
    assert m.restores_from == d(1, 1, 2024)
    w.price(y, d(1, 12, 2024), "50")
    assert found(w) == []
    again = settle(session, bank, w.market(), END, daily=True)
    assert isinstance(again, AccountData) and again.start == m.restores_from


def test_returns_says_the_same_and_the_chart_where_it_starts(session: Session) -> None:
    w = World(session)
    moved_through(w, share(w, "1200001"))
    [m] = found(w)
    returns = _compute_returns(session, w.portfolio, "year", END, "ILS", View.NET, None, None, None,
                               False)  # fmt: skip
    assert [(n.code, n.params) for n in returns.problems] == [(m.note.code, m.note.params)]
    chart = _compute_value_series(session, w.portfolio, None, END, Freq.MONTH, "ILS", None, None,
                                  None)  # fmt: skip
    assert chart.since is not None
    assert chart.since.isoformat() == m.note.params["date"]
    # Home's return needs only its two ends: it reaches back to the first transaction's period.
    total = summary(session, w.portfolio, END).total
    assert total is not None and total.since == d(1, 1, 2024) < chart.since
    # A chosen start doesn't move it.
    later = _compute_value_series(session, w.portfolio, d(1, 6), END, Freq.DAY, "ILS", None, None,
                                  None)  # fmt: skip
    assert later.since == chart.since


def test_with_two_the_second_is_said_with_its_days_and_nothing_is_promised(
    session: Session,
) -> None:
    w = World(session)
    y, z = share(w, "1200001"), share(w, "1200002")
    moved_through(w, y, z)
    cut, other = found(w)
    assert (cut.note.code, cut.note.params["security_id"]) == ("history_from_price", z.id)
    assert cut.restores_from is None  # Y still cuts it
    assert other.note.code == "no_price_held"
    assert other.note.params == {"account": "Bank", "security_id": y.id, "security_name": y.name,
                                 "start": "2024-11-01", "end": "2025-02-28"}  # fmt: skip
    assert "S1200001 has no price at all" in other.note


def test_nothing_is_promised_where_a_rate_is_missing_too(session: Session) -> None:
    """With a price, the dollars bought in 2024 would still cut the history at the first rate."""
    w = World(session)
    bank = moved_through(w, share(w, "1200001"))
    usd = w.security("1100009", {d(1, 1, 2024): "10"}, "USD")
    w.row(w.file(bank, period=(d(1, 1, 2024), d(31, 12))), d(1, 2, 2024), T.BUY, "-10", usd, "1",
          currency="USD")  # fmt: skip
    w.rate("USD", d(1, 6, 2024), "3.5")
    cut, rate = found(w)
    assert (cut.note.code, cut.restores_from) == ("history_from_price", None)
    # Named as well, with the day of the first rate: the account has one start day, the price's.
    assert (rate.note.code, rate.fix) == ("no_rate_before", Fix.RATE)
    assert rate.note.params == {"account": "Bank", "currency": "USD", "date": "2024-06-01"}
    assert rate.note == "Bank: there is also no USD exchange rate before 01/06/2024"
    w.rate("USD", d(31, 12, 2023), "3.5")
    [cut] = found(w)
    assert cut.restores_from == d(1, 1, 2024)


def test_an_account_stopped_by_a_rate_names_the_account(session: Session) -> None:
    """A euro security came in with no rate ever stored: the account counts at its value before
    it, and the missing rate is said with the account's name."""
    w = World(session)
    x = w.security("1100001", {d(1, 1, 2024): "100"})
    y = w.security("1100002", {d(1, 1, 2024): "10"}, "EUR")
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 2, 2024), T.BUY, "-1000", x, "10")
    w.row(rows, d(1, 5), T.INTERNAL_TRANSFER, "0", y, "2")
    [m] = found(w)
    assert (m.note.code, m.fix) == ("no_rate_at_all", Fix.RATE)
    assert m.note.params == {"currency": "EUR", "account": "Bank"}
    assert m.note == "there is no EUR exchange rate at all"
    [home] = summary(session, w.portfolio, END).outdated
    assert home.reason.code == "no_rate_at_all"
    # One stored only for later days is another thing: the day matters.
    w.rate("EUR", END + timedelta(days=1), "4")
    [m] = found(w)
    assert m.note.code == "no_rate"


@pytest.mark.parametrize("unpriced", [False, True])
def test_one_held_throughout_in_a_currency_with_no_rate_says_so_everywhere(
    session: Session, unpriced: bool
) -> None:
    """Bought in February and still held: no later day of the account can be valued either."""
    w = World(session)
    eur = w.security("1100002", {d(1, 1, 2024): "10"}, "EUR")
    bank = moved_through(w, share(w, "1200001")) if unpriced else w.account("Bank")
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 2, 2024), T.BUY, "-10", eur, "1", currency="EUR")
    returns = _compute_returns(session, w.portfolio, "year", END, "ILS", View.NET, None, None, None,
                               False)  # fmt: skip
    stale = [o.reason for o in returns.outdated]
    for notes in ([*returns.problems, *stale], [m.note for m in found(w)]):
        assert [n.code for n in notes if n.params.get("currency") == "EUR"] == ["no_rate_at_all"]


def test_one_still_held_is_said_with_its_days(session: Session) -> None:
    """It came and stayed: the account counts at its value before it came, so its history isn't
    cut; the missing price is said once, with the days."""
    w = World(session)
    x, y = w.security("1100001", {d(1, 1, 2024): "100"}), share(w, "1200001")
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 2, 2024), T.BUY, "-1000", x, "10")
    w.row(rows, d(1, 5), T.INTERNAL_TRANSFER, "0", y, "2")
    [m] = found(w)
    assert (m.note.code, m.fix, m.restores_from) == ("no_price_held", Fix.PRICE, None)
    assert (m.note.params["start"], m.note.params["end"]) == ("2025-05-01", "2025-06-30")


def test_a_missing_rate(session: Session) -> None:
    w = World(session)
    x = w.security("1100001", {d(1, 1, 2024): "100"}, "USD")
    w.rate("USD", d(1, 3), "3.5")
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    w.row(w.file(bank, period=(JAN := d(1, 1), d(31, 12))), d(1, 2), T.BUY, "-100", x, "1",
          currency="USD")  # fmt: skip
    [m] = found(w)
    assert (m.note.code, m.fix) == ("history_from_rate", Fix.RATE)
    assert m.note.params["currency"] == "USD" and str(m.note.params["date"]) > JAN.isoformat()


def test_an_account_whose_checks_fail_is_said_elsewhere(session: Session) -> None:
    """Its own card on Data says what fails: here it would be said twice."""
    w = World(session)
    x = w.security("1100001", {d(1, 1): "100"})
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    w.row(w.file(bank, period=(d(1, 1), d(31, 12))), d(1, 2), T.BUY, "-100", x, "1")
    w.holdings(bank, d(31, 3), {x: "5"})
    w.account("Empty")
    assert found(w) == []


def fund(w: World) -> Security:
    y = w.security("7654321", {})
    y.kind = SecurityKind.MUTUAL_FUND
    return y


def test_a_fund_that_cuts_the_history_is_suggested_with_the_days_and_the_account(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = World(session)
    y = fund(w)
    bank = moved_through(w, y)
    [m] = found(w)
    assert m.fix is Fix.PRICE_FILE
    [g] = price_gaps(session, w.portfolio.id, [bank], END)
    first, last = d(1, 11, 2024), d(28, 2)
    assert (g.first, g.last) == (first, last)
    assert g.days == g.missing == (last - first).days + 1
    monkeypatch.setattr("tik.api.routes.datahealth.local_today", lambda: END)
    [out] = _prices(session, w.portfolio)
    assert (out.missing, out.range_start) == (g.missing, first - timedelta(days=7))
    [cut] = out.cuts
    assert (cut.account_id, cut.account) == (bank.id, "Bank")
    assert cut.history_from.isoformat() == m.note.params["date"]
    assert cut.restores_from == d(1, 1, 2024)
    # One price in the file is enough for the history; the days it doesn't reach stay estimated.
    w.price(y, d(1, 12, 2024), "50")
    [out] = _prices(session, w.portfolio)
    assert (out.missing, out.cuts) == (0, []) and out.days > 0


def test_only_the_days_with_no_price_are_said_to_have_none(session: Session) -> None:
    """Later it is bought at a cost: those days are estimated, the first ones have no price."""
    w = World(session)
    y = fund(w)
    bank = moved_through(w, y)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 4), T.BUY, "-100", y, "2")
    [g] = price_gaps(session, w.portfolio.id, [bank], END)
    assert (g.first, g.last) == (d(1, 11, 2024), END)
    assert (g.missing_first, g.missing_last) == (d(1, 11, 2024), d(28, 2))
    assert g.missing == 120 < g.days


def test_in_and_out_on_one_day_needs_no_price(session: Session) -> None:
    w = World(session)
    y = fund(w)
    bank = moved_through(w)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 11, 2024), T.INTERNAL_TRANSFER, "0", y, "2")
    w.row(rows, d(1, 11, 2024), T.INTERNAL_TRANSFER, "0", y, "-2")
    assert found(w) == []
    assert price_gaps(session, w.portfolio.id, [bank], END) == []


def test_transferred_in_and_out_on_one_day_needs_a_price(session: Session) -> None:
    """Each transfer is a flow at that day's price."""
    w = World(session)
    y = fund(w)
    bank = moved_through(w)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 11, 2024), T.SECURITY_TRANSFER_IN, "0", y, "2")
    w.row(rows, d(1, 11, 2024), T.SECURITY_TRANSFER_OUT, "0", y, "-2")
    [m] = found(w)
    assert (m.note.params["security_id"], m.restores_from) == (y.id, d(1, 1, 2024))
    [g] = price_gaps(session, w.portfolio.id, [bank], END)
    assert (g.missing, g.missing_first) == (1, d(1, 11, 2024))


def test_the_price_brings_the_monthly_statements_back_too(session: Session) -> None:
    """The opening holds Y, so the statements before the transactions count only once it has a
    price: the promised day is the first statement's."""
    w = World(session)
    x, y = w.security("1100001", {d(31, 12, 2023): "100"}), fund(w)
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 3, 2024), T.INTERNAL_TRANSFER, "0", y, "-2")
    for day, held, values in (
        (d(31, 10, 2023), {x: "10", y: "2"}, {x: "1000", y: "100"}),
        (d(30, 11, 2023), {x: "10", y: "2"}, {x: "1000", y: "100"}),
        (END, {x: "10"}, None),
    ):
        imp = w.holdings(bank, day, held, values=values)
        imp.as_of = day
    session.flush()
    [m] = found(w)
    assert m.note.code == "history_from_price"
    w.price(y, d(1, 2, 2024), "50")
    settled = settle(session, bank, w.market(), END, daily=True)
    assert isinstance(settled, AccountData)
    assert m.restores_from == settled.start == d(1, 11, 2023)


def test_a_rate_behind_a_price_is_dated_at_its_first_day(session: Session) -> None:
    """Also where the dollar security left before it, so nothing after needs a rate."""
    w = World(session)
    bank = moved_through(w, share(w, "1200001"))
    usd = w.security("1100009", {d(1, 1, 2024): "10"}, "USD")
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 2, 2024), T.BUY, "-10", usd, "1", currency="USD")
    w.row(rows, d(1, 5, 2024), T.INTERNAL_TRANSFER, "0", usd, "-1")
    w.rate("USD", d(1, 6, 2024), "3.5")
    _, rate = found(w)
    assert (rate.note.code, rate.note.params["date"]) == ("no_rate_before", "2024-06-01")


def test_a_rate_that_never_was_is_said_without_a_day(session: Session) -> None:
    w = World(session)
    bank = moved_through(w, share(w, "1200001"))
    usd = w.security("1100009", {d(1, 1, 2024): "10"}, "USD")
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 2, 2024), T.BUY, "-10", usd, "1", currency="USD")
    w.row(rows, d(1, 5, 2024), T.INTERNAL_TRANSFER, "0", usd, "-1")
    _, rate = found(w)
    assert (rate.note.code, rate.fix) == ("no_rate_at_all", Fix.RATE)
    assert rate.note.params == {"account": "Bank", "currency": "USD"}
    assert rate.note == "Bank: there is no USD exchange rate at all"


@pytest.mark.parametrize(
    ("stated", "value", "opening", "promised"),
    [
        ("10", "1000", "20", None),  # at 50 a unit it looks like a split: the statements wait
        ("10", "20", "20", None),  # at the supposed price of 1 it looks like one
        ("10", "1000", "10", d(1, 12, 2023)),
        ("10", "1000", "11", d(1, 12, 2023)),  # too small a change for a split
        (None, None, "20", d(1, 12, 2023)),  # it appears: never a split
    ],
)
def test_no_day_is_promised_where_the_units_changed(
    session: Session, stated: str | None, value: str | None, opening: str, promised: date | None
) -> None:
    """Y's units in the last statement and at the opening."""
    w = World(session)
    x, y = w.security("1100001", {d(31, 12, 2023): "100"}), fund(w)
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 3, 2024), T.INTERNAL_TRANSFER, "0", y, f"-{opening}")
    held, values = {x: "10"}, {x: "1000"}
    if stated is not None and value is not None:
        held[y], values[y] = stated, value
    w.holdings(bank, d(30, 11, 2023), held, values=values)
    w.holdings(bank, END, {x: "10"})
    [m] = found(w)
    assert (m.note.code, m.restores_from) == ("history_from_price", promised)
    w.price(y, d(1, 2, 2024), "50")
    settled = settle(session, bank, w.market(), END, daily=True)
    assert isinstance(settled, AccountData)
    waits = (stated, value, opening) == ("10", "1000", "20")
    assert settled.start == (d(1, 1, 2024) if waits else d(1, 12, 2023))


def test_a_rate_the_statements_lack_gives_no_second_start_day(session: Session) -> None:
    """Both causes are found at once here: Y cuts the history in March, and the dollar security
    in the statements has no rate before 15 November."""
    w = World(session)
    y = share(w, "1200001")
    bank = moved_through(w, y)
    usd = w.security("1100009", {d(31, 12, 2023): "10"}, "USD")
    w.rate("USD", d(15, 11, 2023), "3.5")
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 3, 2024), T.INTERNAL_TRANSFER, "0", usd, "-2")
    for day in (d(31, 10, 2023), d(30, 11, 2023)):
        w.holdings(bank, day, {usd: "2"})
    for h in session.query(HoldingsSnapshot):
        h.price = D(10)
    session.flush()
    [x] = session.query(Security).filter_by(tase_number="1100000")
    w.holdings(bank, END, {x: "10"})
    cut, rate = found(w)
    assert (cut.note.code, cut.restores_from) == ("history_from_price", d(16, 11, 2023))
    assert (rate.note.code, rate.fix) == ("no_rate_before", Fix.RATE)
    assert rate.note.params == {"account": "Bank", "currency": "USD", "date": "2023-11-15"}
    returns = _compute_returns(session, w.portfolio, "year", END, "ILS", View.NET, None, None, None,
                               False)  # fmt: skip
    assert [n.code for n in returns.problems] == ["history_from_price", "no_rate_before"]
    # With a price the rate is what the history starts at, and says so.
    w.price(y, d(1, 12, 2024), "50")
    [rate] = found(w)
    assert (rate.note.code, rate.note.params["date"]) == ("history_from_rate", "2023-11-16")


def test_a_rate_that_begins_after_the_opening_is_said_once_with_its_first_day(
    session: Session,
) -> None:
    """The dollar security is in the statements and at the opening, before any rate."""
    w = World(session)
    y = share(w, "1200001")
    bank = moved_through(w, y)
    [x] = session.query(Security).filter_by(tase_number="1100000")
    usd = w.security("1100009", {d(31, 12, 2023): "10"}, "USD")
    w.rate("USD", d(1, 2, 2024), "3.5")
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 3, 2024), T.INTERNAL_TRANSFER, "0", usd, "-2")
    w.holdings(bank, d(30, 11, 2023), {usd: "2"})
    for h in session.query(HoldingsSnapshot):
        h.price = D(10)
    w.holdings(bank, END, {x: "10"})
    _, rate = found(w)
    assert (rate.note.code, rate.note.params["date"]) == ("no_rate_before", "2024-02-01")
    w.price(y, d(1, 12, 2024), "50")
    settled = settle(session, bank, w.market(), END, daily=True)
    assert isinstance(settled, AccountData)
    [note] = history_notes(settled)
    assert (note.code, note.params["date"]) == ("history_from_rate", "2024-02-02")


@pytest.mark.parametrize("euros", [False, True])
@pytest.mark.parametrize("first_rate", [d(1, 2, 2024), d(1, 6, 2024)])
def test_returns_and_data_name_the_rates_first_day(
    session: Session, first_rate: date, euros: bool
) -> None:
    """The dollar security is in the statements and at the opening, and left in March: before the
    first rate or after it. With `euros`, a security in a currency with no rate at all came later
    and left, so that one cuts the history behind the missing price."""
    w = World(session)
    bank = moved_through(w, share(w, "1200001"))
    [x] = session.query(Security).filter_by(tase_number="1100000")
    usd = w.security("1100009", {d(31, 12, 2023): "10"}, "USD")
    w.rate("USD", first_rate, "3.5")
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 3, 2024), T.INTERNAL_TRANSFER, "0", usd, "-2")
    if euros:
        eur = w.security("1100008", {d(31, 12, 2023): "10"}, "EUR")
        w.row(rows, d(1, 7, 2024), T.INTERNAL_TRANSFER, "0", eur, "2")
        w.row(rows, d(1, 8, 2024), T.INTERNAL_TRANSFER, "0", eur, "-2")
    w.holdings(bank, d(30, 11, 2023), {usd: "2"})
    for h in session.query(HoldingsSnapshot):
        h.price = D(10)
    w.holdings(bank, END, {x: "10"})
    returns = _compute_returns(session, w.portfolio, "year", END, "ILS", View.NET, None, None, None,
                               False)  # fmt: skip
    for notes in (returns.problems, [m.note for m in found(w)]):
        [rate] = [n for n in notes if n.params.get("currency") == "USD"]
        assert (rate.code, rate.params["date"]) == ("no_rate_before", first_rate.isoformat())


@pytest.mark.parametrize("left", [d(1, 12, 2023), d(1, 4, 2024)])
def test_every_page_says_a_rate_that_never_was_without_a_day(session: Session, left: date) -> None:
    """The euro security is in the statements, and left before the transactions began or after,
    with no euro rate stored at all; another security has no price."""
    w = World(session)
    bank = moved_through(w, share(w, "1200001"))
    [x] = session.query(Security).filter_by(tase_number="1100000")
    eur = w.security("1100009", {d(31, 12, 2023): "10"}, "EUR")
    held = {eur: "2"}
    w.holdings(bank, d(31, 10, 2023), held)
    if left < d(1, 1, 2024):
        held = {x: "10"}
    else:
        rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
        w.row(rows, left, T.INTERNAL_TRANSFER, "0", eur, "-2")
    w.holdings(bank, d(30, 11, 2023), held)
    for h in session.query(HoldingsSnapshot):
        h.price = D(10)
    w.holdings(bank, END, {x: "10"})
    returns = _compute_returns(session, w.portfolio, "year", END, "ILS", View.NET, None, None, None,
                               False)  # fmt: skip
    data = found(w)
    home = [n for line in summary(session, w.portfolio, END).lines for n in line.notes]
    settled = settle(session, bank, w.market(), END, daily=True)
    assert isinstance(settled, AccountData)
    report = returns_by_year([settled], w.market(), END, "ILS", View.NET)
    said = {"account": "Bank", "currency": "EUR"}
    for notes in (returns.problems, [m.note for m in data]):
        [rate] = [n for n in notes if n.params.get("currency") == "EUR"]
        assert (rate.code, rate.params) == ("no_rate_at_all", said)
    [rate] = [n for n in home if n.params.get("currency") == "EUR"]
    if left < d(1, 1, 2024):
        # Home's return needs only its two ends, so the rate is what its history starts at.
        assert (rate.code, rate.params) == ("history_from_no_rate", {**said, "date": "2023-12-01"})
        assert rate.text == ("Bank: its history counts from 01/12/2023: before then it needed an "
                             "exchange rate for EUR, and there is none at all")  # fmt: skip
    else:
        assert (rate.code, rate.params) == ("no_rate_at_all", said)
    assert [m.fix for m in data if m.note.code == "no_rate_at_all"] == [Fix.RATE]
    assert "note: Bank: there is no EUR exchange rate at all" in report


@pytest.mark.parametrize("unpriced", [False, True])
@pytest.mark.parametrize("left", [d(1, 3, 2024), d(1, 4, 2025)])
def test_statements_in_shekels_of_a_currency_with_no_rate_say_it_once(
    session: Session, left: date, unpriced: bool
) -> None:
    """The statements give two euro securities only a shekel value, and nothing can compare it
    with the opening's euro price. With `unpriced`, Y has no price (until March 2025)."""
    w = World(session)
    bank = moved_through(w, *([share(w, "1200001")] if unpriced else []))
    [x] = session.query(Security).filter_by(tase_number="1100000")
    euros = [w.security(f"120000{n}", {d(31, 12, 2023): "10"}, "EUR") for n in (8, 9)]
    rows = w.file(bank, period=(d(1, 1, 2024), d(30, 4)))
    for e in euros:
        w.row(rows, left, T.INTERNAL_TRANSFER, "0", e, "-2")
    for day in (d(31, 10, 2023), d(30, 11, 2023)):
        w.holdings(bank, day, dict.fromkeys(euros, "2"), values=dict.fromkeys(euros, "80"))
    w.holdings(bank, END, {x: "10"})
    settled = settle(session, bank, w.market(), END, daily=True)
    assert isinstance(settled, AccountData) and settled.early_note is not None
    note = settled.early_note
    assert (note.code, note.params) == (
        "statement_no_rate_at_all",
        {"account": "Bank", "date": "2023-11-30", "currency": "EUR"},
    )
    assert note == ("Bank: its statements up to 30/11/2023 don't count: there is no EUR exchange "
                    "rate at all")  # fmt: skip
    returns = _compute_returns(session, w.portfolio, "year", END, "ILS", View.NET, None, None, None,
                               False)  # fmt: skip
    data = [m.note for m in found(w)]
    assert [(n.code, n.params) for n in returns.problems] == [
        (n.code, n.params)
        for n in data
        if n.code != "no_price_held"  # only Data lists the days
    ]
    cut_by_price = unpriced and left < d(1, 3)
    assert [n.code for n in data] == (
        ["history_from_price", "statement_no_rate_at_all"] if cut_by_price
        # The euros cut the history later than the statements: one line, with that day.
        else ["history_from_no_rate", "no_price_held"] if unpriced
        else ["history_from_no_rate"]
    )  # fmt: skip
    report = returns_by_year([settled], w.market(), END, "ILS", View.NET)
    assert sum("EUR" in line for line in report if line.startswith("note:")) == 1


@pytest.mark.parametrize("unpriced", [False, True])
def test_statements_only_never_hide_the_rate_that_stops_the_account(
    session: Session, unpriced: bool
) -> None:
    """The old euro security left between the statements, so only they need its rate."""
    w = World(session)
    bank = moved_through(w, *([share(w, "1200001")] if unpriced else []))
    [x] = session.query(Security).filter_by(tase_number="1100000")
    old, new = (w.security(f"120000{n}", {d(31, 12, 2023): "10"}, "EUR") for n in (8, 9))
    rows = w.file(bank, period=(d(1, 1, 2024), END))
    w.row(rows, d(1, 5), T.BUY, "-10", new, "1", currency="EUR")
    w.holdings(bank, d(30, 9, 2023), {old: "2"})
    for h in session.query(HoldingsSnapshot):
        h.price = D(10)
    w.holdings(bank, d(31, 10, 2023), {old: "2"}, values={old: "80"})
    w.holdings(bank, d(30, 11, 2023), {})
    w.holdings(bank, END, {x: "10", new: "1"})
    settled = settle(session, bank, w.market(), END, daily=True)
    assert isinstance(settled, AccountData) and settled.early_note is not None
    assert settled.early_note.code == "statement_no_rate_at_all"
    data = [n.code for n in (m.note for m in found(w)) if n.params.get("currency") == "EUR"]
    assert data == ["no_rate_at_all"]


def test_a_rate_that_stops_the_account_is_said_before_its_statements(session: Session) -> None:
    """Statements need a euro rate, and so does what was bought in May and is still held: Data's
    one line about the euro isn't only about the statements."""
    w = World(session)
    bank = moved_through(w, share(w, "1200001"))
    [x] = session.query(Security).filter_by(tase_number="1100000")
    old, new = (w.security(f"120000{n}", {d(31, 12, 2023): "10"}, "EUR") for n in (8, 9))
    rows = w.file(bank, period=(d(1, 1, 2024), END))
    w.row(rows, d(1, 3, 2024), T.INTERNAL_TRANSFER, "0", old, "-2")
    w.row(rows, d(1, 5), T.BUY, "-10", new, "1", currency="EUR")
    w.holdings(bank, d(30, 11, 2023), {old: "2"}, values={old: "80"})
    w.holdings(bank, END, {x: "10", new: "1"})
    settled = settle(session, bank, w.market(), END, daily=True)
    assert isinstance(settled, AccountData) and settled.reason is not None
    assert settled.reason.code == "no_rate_at_all"
    assert settled.early_note is not None
    assert settled.early_note.code == "statement_no_rate_at_all"
    assert codes(w) == [("history_from_price", Fix.PRICE), ("no_rate_at_all", Fix.RATE)]


def test_a_history_cut_by_a_rate_that_never_was_says_there_is_none(session: Session) -> None:
    """Nothing else is missing: the euro security came and left, with no euro rate stored."""
    w = World(session)
    bank = moved_through(w)
    eur = w.security("1100009", {d(31, 12, 2023): "10"}, "EUR")
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 7, 2024), T.INTERNAL_TRANSFER, "0", eur, "2")
    w.row(rows, d(1, 8, 2024), T.INTERNAL_TRANSFER, "0", eur, "-2")
    [m] = found(w)
    assert (m.note.code, m.fix) == ("history_from_no_rate", Fix.RATE)
    returns = _compute_returns(session, w.portfolio, "year", END, "ILS", View.NET, None, None, None,
                               False)  # fmt: skip
    assert [(n.code, n.params) for n in returns.problems] == [(m.note.code, m.note.params)]
    w.rate("EUR", d(1, 9, 2024), "4")
    [m] = found(w)
    assert m.note.code == "history_from_rate"


def test_two_currencies_with_no_rate_at_all_give_one_start_day(session: Session) -> None:
    """The euros are in the statements; the pounds came later and left, so they cut the history."""
    w = World(session)
    bank = moved_through(w)
    [x] = session.query(Security).filter_by(tase_number="1100000")
    eur = w.security("1100008", {d(31, 12, 2023): "10"}, "EUR")
    gbp = w.security("1100009", {d(31, 12, 2023): "10"}, "GBP")
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 3, 2024), T.INTERNAL_TRANSFER, "0", eur, "-2")
    w.row(rows, d(1, 7, 2024), T.INTERNAL_TRANSFER, "0", gbp, "2")
    w.row(rows, d(1, 8, 2024), T.INTERNAL_TRANSFER, "0", gbp, "-2")
    w.holdings(bank, d(30, 11, 2023), {eur: "2"})
    for h in session.query(HoldingsSnapshot):
        h.price = D(10)
    w.holdings(bank, END, {x: "10"})
    returns = _compute_returns(session, w.portfolio, "year", END, "ILS", View.NET, None, None, None,
                               False)  # fmt: skip
    for notes in (returns.problems, [m.note for m in found(w)]):
        assert [(n.code, n.params["currency"]) for n in notes] == [
            ("history_from_no_rate", "GBP"),
            ("no_rate_at_all", "EUR"),
        ]


def test_a_question_between_older_statements_leaves_a_shares_day(session: Session) -> None:
    """It rests on the statements' own prices, which a price for a share doesn't change."""
    w = World(session)
    x, y = w.security("1100001", {d(31, 12, 2023): "100"}), share(w, "1200001")
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 3, 2024), T.INTERNAL_TRANSFER, "0", y, "-20")
    for day, units in ((d(31, 10, 2023), "10"), (d(30, 11, 2023), "20")):
        w.holdings(bank, day, {x: "10", y: units}, values={x: "1000", y: "1000"})
    w.holdings(bank, END, {x: "10"})
    [m] = [m for m in found(w) if m.note.code == "history_from_price"]
    assert m.restores_from == d(1, 12, 2023)


def test_a_fund_whose_file_may_change_the_statements_prices(session: Session) -> None:
    """The units doubled between two statements: at their own prices a purchase, at Maya's maybe a
    split. A share's price changes nothing there, so its day is promised."""
    w = World(session)
    x, y = w.security("1100001", {d(31, 12, 2023): "100"}), fund(w)
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 3, 2024), T.INTERNAL_TRANSFER, "0", y, "-20")
    for day, units, value in ((d(31, 10, 2023), "10", "1000"), (d(30, 11, 2023), "20", "2000")):
        w.holdings(bank, day, {x: "10", y: units}, values={x: "1000", y: value})
    w.holdings(bank, END, {x: "10"})
    [m] = found(w)
    assert (m.fix, m.restores_from) == (Fix.PRICE_FILE, None)
    y.kind, y.ticker = SecurityKind.STOCK, "GONE.TA"
    session.flush()
    [m] = found(w)
    assert (m.fix, m.restores_from) == (Fix.PRICE, d(1, 11, 2023))


def test_an_answered_change_leaves_the_day_certain(session: Session) -> None:
    w = World(session)
    x, y = w.security("1100001", {d(31, 12, 2023): "100"}), fund(w)
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 3, 2024), T.INTERNAL_TRANSFER, "0", y, "-20")
    w.holdings(bank, d(30, 11, 2023), {x: "10", y: "10"}, values={x: "1000", y: "1000"})
    w.holdings(bank, END, {x: "10"})
    [m] = found(w)
    assert m.restores_from is None
    session.add(StatementChange(account_id=bank.id, security_id=y.id, start=d(30, 11, 2023),
                                end=d(31, 12, 2023), split=True, answered_at=w.clock))  # fmt: skip
    session.flush()
    [m] = found(w)
    assert m.restores_from == d(1, 12, 2023)


def test_the_day_stands_where_the_statements_dont_reach_the_opening(session: Session) -> None:
    """The units differ, but the last statement is too old to count whatever the price."""
    w = World(session)
    x, y = w.security("1100001", {d(31, 12, 2023): "100"}), fund(w)
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 3, 2024), T.INTERNAL_TRANSFER, "0", y, "-20")
    w.holdings(bank, d(31, 7, 2023), {x: "10", y: "10"}, values={x: "1000", y: "1000"})
    w.holdings(bank, END, {x: "10"})
    cut, gap = found(w)
    assert (cut.restores_from, gap.note.code) == (d(1, 1, 2024), "statements_gap")


def test_another_cause_leaves_nothing_promised(session: Session) -> None:
    w = World(session)
    bank = moved_through(w, share(w, "1200001"))
    rows = w.file(bank, period=(d(1, 1, 2024), d(31, 12)))
    w.row(rows, d(1, 6, 2024), T.SECURITY_TRANSFER_IN, "0")
    [cut] = found(w)
    assert cut.restores_from is None


def test_the_fund_is_suggested_while_the_newest_report_fails(session: Session) -> None:
    """The figures count the data before that report, so the suggestion covers it as well."""
    w = World(session)
    y = fund(w)
    bank = moved_through(w, y)
    [x] = [s for s in session.query(Security) if s.id != y.id]
    w.holdings(bank, d(31, 3), {x: "10"})
    w.holdings(bank, d(31, 5), {x: "12"})
    assert AccountData.load(session, bank).health.status == "fail"
    assert Fix.PRICE_FILE in [m.fix for m in found(w)]
    assert [g.security_id for g in price_gaps(session, w.portfolio.id, [bank], END)] == [y.id]


def test_one_account_failing_leaves_the_others(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = World(session)
    moved_through(w, share(w, "1200001"), name="Bad")
    good = moved_through(w, share(w, "1200002"), name="Good")

    def failing(session: Session, account: Account, *a: object, **k: object) -> object:
        if account.display_name == "Bad":
            raise RuntimeError("unexpected")
        return settle(session, account, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr("tik.analytics.missing.settle", failing)
    assert [m.account_id for m in found(w)] == [good.id]


def test_what_the_monthly_statements_lack(session: Session) -> None:
    w = World(session)
    a = w.security("1100001", {d(31, 3): "120"})
    b = w.security("1100002", {d(31, 3): "7"})
    bank = w.account("Bank", Institution.OTSAR, CashModel.OUTSIDE)
    w.file(bank, period=(d(1, 4), END))
    w.holdings(bank, END, {a: "10", b: "1"})
    imp = w.file(bank, ReportKind.HOLDINGS)
    for s, value in ((a, "900"), (b, "")):
        session.add(HoldingsSnapshot(account_id=bank.id, import_id=imp.id, as_of=d(28, 2),
                                     security_id=s.id, quantity=D(1),
                                     value_ils=D(value) if value else None))  # fmt: skip
    session.flush()
    [m] = found(w)
    assert (m.note.code, m.fix) == ("statement_unpriced", Fix.STATEMENT)
    assert m.note.params["security_id"] == b.id
    w.holdings(bank, d(30, 9, 2024), {a: "10"}, values={a: "900"})
    session.query(HoldingsSnapshot).filter_by(as_of=d(28, 2)).delete()
    imp.as_of = d(1, 10, 2024)
    session.flush()
    assert codes(w) == [("statements_gap", Fix.STATEMENT)]
