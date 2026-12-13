"""The last known price or rate is kept (old#393): a holding is never left out of a value for want
of a fresh price, and every page says which price (or rate) and from which day."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics.allocation import allocation
from tik.analytics.flows import View
from tik.analytics.market import Market
from tik.analytics.periods import by_year
from tik.analytics.report import (
    allocation_lines,
    costs_lines,
    format_report,
    last_known_values,
    portfolio_report,
    returns_by_year,
)
from tik.analytics.series import Freq, value_series
from tik.db.enums import (
    ClaimField,
    ClaimStatus,
    FxSource,
    PriceSource,
    PriceUnit,
    TransactionType,
)
from tik.db.models import FxRate, Import, Price, Security, SecurityClaim, SecurityClaimSource

from .helpers import Book

LAST_PRICE = date(2025, 6, 30)
# 11 days and 100 days after the last price.
OLD_ENDS = [date(2025, 7, 11), date(2025, 10, 8)]


def held(session: Session, currency: str = "ILS") -> tuple[Book, Security]:
    """10 units bought for 1,000 on 01/03/2025; a close of 100 that day and 117 on 30/06/2025."""
    book = Book(session)
    sec = book.security("1100001", {date(2025, 3, 1): D(100), LAST_PRICE: D(117)})
    if currency != "ILS":
        sec.currency = currency
        for p in session.query(Price).filter(Price.security_id == sec.id):
            p.currency = currency
    book.add(book.account, sec, date(2025, 3, 1), TransactionType.BUY, "10", "-1000")
    session.flush()
    return book, sec


@pytest.mark.parametrize("end", OLD_ENDS)
def test_an_old_price_keeps_the_account_in_every_number(session: Session, end: date) -> None:
    book, sec = held(session)
    market = Market(session, book.portfolio.id)
    report = portfolio_report(session, market, book.portfolio, end, "ILS", View.NET)
    assert report.problems == [] and report.left_out == []
    assert report.total is not None and report.total.value == D("1170.00")
    assert [line.value for line in report.lines] == [D("1170.00")]
    loaded = book.loaded()
    points = value_series(loaded, market, date(2025, 3, 1), end, Freq.MONTH)
    assert points[-1].day == end and points[-1].value == D("1170.00")
    assert allocation(loaded, market, end).total == D("1170.00")
    assert not any(x.startswith("skipped") for x in returns_by_year(loaded, market, end, "ILS",
                                                                    View.NET))  # fmt: skip
    assert by_year(loaded, market, end, "ILS", View.NET)
    assert not any(x.startswith("skipped") for x in costs_lines(loaded, market, end, "ILS"))
    assert "total 1,170.00" in allocation_lines(session, loaded, market, end, "ILS")[0]
    # Each is labelled with the day of the price it rests on.
    [value] = [v for v in market.approximate_values() if v.kind == "last_price"]
    assert (value.what, value.security_id, value.as_of) == ("price", sec.id, LAST_PRICE)
    assert value.name == "S1100001 (1100001)"
    # The CLI names it, outside the capped list.
    report.last_known = [value]
    assert "last known price of S1100001 (1100001): from 30/06/2025" in format_report(report)


def test_the_last_known_price_ends_the_label_when_a_newer_one_arrives(session: Session) -> None:
    book, sec = held(session)
    end = OLD_ENDS[0]
    market = Market(session, book.portfolio.id)
    assert market.value(sec.id, D(10), end, "ILS") == D("1170")
    assert [v.kind for v in market.approximate_values()] == ["last_price"]
    session.add(Price(security_id=sec.id, date=end, source=PriceSource.MANUAL, close=D(120),
                      currency="ILS", unit=PriceUnit.MAJOR))  # fmt: skip
    session.flush()
    fresh = Market(session, book.portfolio.id)
    assert fresh.value(sec.id, D(10), end, "ILS") == D("1200")
    assert fresh.approximate_values() == []


def test_only_the_old_security_is_named(session: Session) -> None:
    book, old = held(session)
    end = OLD_ENDS[1]
    today = book.security("1100002", {date(2025, 3, 1): D(50), end: D(55)})
    book.add(book.account, today, date(2025, 3, 1), TransactionType.BUY, "2", "-100")
    market = Market(session, book.portfolio.id)
    report = portfolio_report(session, market, book.portfolio, end, "ILS", View.NET)
    assert report.total is not None and report.total.value == D("1170.00") + D("110.00")
    assert [(v.security_id, v.as_of) for v in report.last_known] == [(old.id, LAST_PRICE)]


def test_other_sources_are_labelled_too(session: Session) -> None:
    for number, source in [("1100004", PriceSource.OTHER_LISTING), ("1100005", PriceSource.MANUAL)]:
        book = Book(session)
        sec = book.security(number, {})
        session.add(Price(security_id=sec.id, date=LAST_PRICE, source=source, close=D(117),
                          currency="ILS", unit=PriceUnit.MAJOR))  # fmt: skip
        session.flush()
        market = Market(session, book.portfolio.id)
        market.quote(sec.id, OLD_ENDS[0])
        [value] = market.approximate_values()
        assert value.kind == "last_price" and value.as_of == LAST_PRICE, source  # not "verified"
    # A money-market fund's exemption needs a gap between two prices, never a last known price.
    from tik.db.enums import SecurityKind

    book = Book(session)
    fund = book.security("1100009", {LAST_PRICE: D(117)})
    fund.kind = SecurityKind.MONEY_MARKET
    session.flush()
    market = Market(session, book.portfolio.id)
    market.quote(fund.id, OLD_ENDS[1])
    assert [v.kind for v in market.approximate_values()] == ["last_price"]


@pytest.mark.parametrize("end", OLD_ENDS)
def test_an_old_rate_keeps_the_account_in_the_total(session: Session, end: date) -> None:
    book, _ = held(session, "USD")
    day = date(2025, 2, 20)
    while day <= LAST_PRICE:  # rates every day until the 30th; the price is current too
        session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=D(4)))
        day += timedelta(days=1)
    session.add(Price(security_id=session.query(Security).one().id, date=end,
                      source=PriceSource.MANUAL, close=D(117), currency="USD",
                      unit=PriceUnit.MAJOR))  # fmt: skip
    session.flush()
    market = Market(session, book.portfolio.id)
    report = portfolio_report(session, market, book.portfolio, end, "ILS", View.NET)
    assert report.problems == [] and report.left_out == []
    assert report.total is not None and report.total.value == D("4680.00")  # 10 x 117 x 4
    [rate] = [v for v in market.approximate_values() if v.kind == "last_rate"]
    assert (rate.what, rate.name, rate.as_of, rate.security_id) == ("rate", "USD", LAST_PRICE, None)
    assert "last known USD exchange rate: from 30/06/2025" in format_report(report)
    loaded = book.loaded()
    assert value_series(loaded, market, date(2025, 3, 1), end, Freq.MONTH)[-1].value == D("4680.00")
    assert allocation(loaded, market, end).total == D("4680.00")


def test_no_price_at_all_still_fails(session: Session) -> None:
    book, sec = held(session)
    market = Market(session, book.portfolio.id)
    from tik.analytics.market import MarketError

    # Before the first price: held back, as its own kind (old#444), never as a last known price.
    back = market.quote(sec.id, date(2025, 2, 28))
    assert (back.held, back.last_known, back.day) == ("first_price", False, date(2025, 3, 1))
    nothing = book.security("1100003", {})
    with pytest.raises(MarketError) as e:
        market.quote(nothing.id, LAST_PRICE)
    assert e.value.note.code == "no_price"
    # An account that starts after the end isn't "left out".
    report = portfolio_report(session, market, book.portfolio, date(2023, 12, 31), "ILS", View.NET)
    assert report.left_out == [] and [p.code for p in report.problems] == ["starts_after_end"]


def test_the_report_names_each_last_known_value_and_never_cuts_them(session: Session) -> None:
    import dataclasses

    book, _ = held(session)
    market = Market(session, book.portfolio.id)
    report = portfolio_report(session, market, book.portfolio, OLD_ENDS[0], "ILS", View.NET)
    [one] = report.last_known
    many = dataclasses.replace(
        report,
        approximate={f"USD rate on {d:02d}/01/2025" for d in range(1, 13)},
        last_known=[dataclasses.replace(one, name=f"S{n}") for n in range(12)],
    )
    text = format_report(many)
    named = [t for t in text if t.startswith("last known price of ")]
    assert len(named) == 12 and all(t.endswith(": from 30/06/2025") for t in named)
    assert "  ... and 2 more" in text  # the other approximate values stay capped


def test_the_report_command_says_so(session: Session, capsys: pytest.CaptureFixture[str]) -> None:
    from tik.cli import main

    held(session)
    session.commit()
    args = ["report", "--portfolio", "Portfolio", "--end", "08/10/2025"]
    assert main([*args, "--costs", "--allocation"]) == 0  # old prices alone don't make it fail
    out = capsys.readouterr().out
    assert "value 1,170.00" in out
    assert out.count("last known price of S1100001 (1100001): from 30/06/2025") == 1
    assert "(last known " not in out  # the day-by-day strings stay out of the capped list
    assert "Allocation on 08/10/2025, total 1,170.00 ILS" in out


def test_a_cost_on_the_end_day_is_named_like_an_old_price(
    session: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    """Y, bought for 5,000 without a price and never priced, counts at what was paid: the report
    says so beside the total (#52). X's cost, used only before its first price, isn't named."""
    from tik.cli import main

    end = date(2026, 3, 1)
    book = Book(session)
    x = book.security("1100001", {date(2025, 6, 2): D(100), end: D(120)})
    y = book.security("1100002", {})
    for sec, amount in ((x, "-1000"), (y, "-5000")):
        book.add(book.account, sec, date(2025, 3, 2), TransactionType.BUY, "100", amount)
        session.flush()
    market = Market(session, book.portfolio.id)
    value_series(book.loaded(), market, date(2025, 3, 2), end, Freq.MONTH)  # X's cost is used
    report = portfolio_report(session, market, book.portfolio, end, "ILS", View.NET)
    assert report.total is not None and report.total.value == D("17000.00")
    assert {v.security_id for v in market.approximate_values() if v.kind == "cost"} == {x.id, y.id}
    assert [(v.kind, v.security_id, v.as_of, v.last) for v in report.last_known] == [
        ("cost", y.id, date(2025, 3, 2), end)
    ]
    session.commit()
    assert main(["report", "--portfolio", "Portfolio", "--end", "01/03/2026", "--costs"]) == 0
    out = capsys.readouterr().out.splitlines()
    said = "price of S1100002 (1100002): estimated from what was paid on 02/03/2025"
    assert out.count(said) == 1
    assert not any(line.startswith("price of S1100001") for line in out)
    assert sum("S1100002 (1100002)" in line and "estimated from" in line for line in out) == 1
    # X's days, named nowhere else, stay in the day-by-day list.
    report.approximate = set(market.approximate)
    listed = [line for line in format_report(report) if line.startswith("  price of ")]
    assert listed and all(line.startswith("  price of S1100001 (1100001) on ") for line in listed)


def _dispute_currency(session: Session, book: Book, sec: Security) -> None:
    """A report of the account says dollars, and no admin has answered yet."""
    claim = SecurityClaim(
        security_id=sec.id,
        field=ClaimField.CURRENCY,
        value="USD",
        status=ClaimStatus.PENDING,
        created_at=datetime.now(UTC),
    )
    session.add(claim)
    session.flush()
    imp_id = session.query(Import.id).filter(Import.account_id == book.account.id).scalar()
    session.add(SecurityClaimSource(claim_id=claim.id, import_id=imp_id))
    session.flush()


def test_a_checked_currency_is_named_past_the_capped_list(
    session: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    """X's stored currency is disputed, and ten estimated prices sort before its label: the report
    still says that its value is uncertain (#105)."""
    from tik.cli import main

    start, end, later = date(2025, 3, 2), date(2025, 5, 1), date(2025, 7, 1)
    book = Book(session)
    for n in range(10):
        other = book.security(f"110000{n}", {start: D(100), later: D(100)})
        book.add(book.account, other, start, TransactionType.BUY, "1", "-100")
    x = book.security("1100019", {start: D(100), end: D(120)})
    book.add(book.account, x, start, TransactionType.BUY, "10", "-1000")
    _dispute_currency(session, book, x)
    session.commit()
    assert main(["report", "--portfolio", "Portfolio", "--end", "01/05/2025", "--costs"]) == 0
    out = capsys.readouterr().out.splitlines()
    said = "value of S1100019 (1100019) is uncertain: its currency is being checked"
    assert out.count(said) == 1
    assert sum("S1100019 (1100019)" in line and "uncertain" in line for line in out) == 1
    # The list is cut before X, whose checked days aren't counted in it: 3 days of each of the
    # others, and the 2 on which X's own price is estimated.
    assert any(line.startswith("approximate values used: 32 ") for line in out)
    assert "  ... and 22 more" in out


def test_a_checked_currency_the_value_does_not_rest_on_stays_in_the_list(
    session: Session,
) -> None:
    """X was sold before the end: only its days in the history are uncertain."""
    start, end = date(2025, 3, 2), date(2025, 5, 1)
    book = Book(session)
    x = book.security("1100001", {start: D(100), date(2025, 4, 1): D(100)})
    y = book.security("1100002", {start: D(100), end: D(120)})
    for sec in (x, y):
        book.add(book.account, sec, start, TransactionType.BUY, "10", "-1000")
    book.add(book.account, x, date(2025, 4, 1), TransactionType.SELL, "-10", "1000")
    _dispute_currency(session, book, x)
    market = Market(session, book.portfolio.id)
    value_series(book.loaded(), market, start, end, Freq.DAY)
    report = portfolio_report(session, market, book.portfolio, end, "ILS", View.NET)
    assert report.last_known == []
    text = format_report(report)
    assert not any("being checked" in line for line in text)
    assert any(line.startswith("  price of S1100001 (1100001) on 02/03/2025 (its currency is")
               for line in text)  # fmt: skip


def test_a_checked_currency_an_outdated_account_rests_on_is_named(session: Session) -> None:
    """Bank is counted at an earlier day's value, where X's currency is in doubt."""
    book, x = _outdated_with_a_later_use(session)
    _dispute_currency(session, book, x)
    market = Market(session, book.portfolio.id)
    report = portfolio_report(session, market, book.portfolio, OLD_ENDS[1], "ILS", View.NET)
    assert report.lines[0].outdated is not None
    text = format_report(report)
    assert text.count(
        "value of S1100001 (1100001) is uncertain: its currency is being checked") == 1  # fmt: skip
    assert "price of S1100001 (1100001): estimated from what was paid on 02/03/2025" in text


def test_a_first_price_held_back_on_the_end_day_is_named(session: Session) -> None:
    """X arrived without a price and is first priced after the report's end."""
    book = Book(session)
    x = book.security("1100001", {date(2025, 6, 2): D(100)})
    book.add(book.account, x, date(2025, 3, 2), TransactionType.SECURITY_TRANSFER_IN, "10", "0")
    market = Market(session, book.portfolio.id)
    report = portfolio_report(session, market, book.portfolio, date(2025, 4, 1), "ILS", View.NET)
    assert report.total is not None and report.total.value == D("1000.00")
    assert [(v.kind, v.security_id) for v in report.last_known] == [("first_price", x.id)]
    said = "price of S1100001 (1100001): estimated from its first known price, of 02/06/2025"
    assert said in format_report(report)


def test_a_cost_on_an_outdated_accounts_day_is_named(session: Session) -> None:
    """Bank is counted at its value of 02/03/2025, where X counts at what was paid: the total
    rests on that cost, though the day isn't the report's end."""
    book = Book(session)
    day = date(2025, 3, 2)
    x, y = book.security("1100001", {}), book.security("1100002", {})
    book.add(book.account, x, day, TransactionType.BUY, "10", "-1000")
    book.add(book.account, y, date(2025, 3, 3), TransactionType.SECURITY_TRANSFER_IN, "1", "0")
    market = Market(session, book.portfolio.id)
    report = portfolio_report(session, market, book.portfolio, OLD_ENDS[1], "ILS", View.NET)
    stale = report.lines[0].outdated
    assert stale is not None and report.total is not None and report.total.value == D("1000.00")
    assert [(v.kind, v.security_id, v.last) for v in report.last_known] == [
        ("cost", x.id, stale.as_of)
    ]


def _outdated_with_a_later_use(session: Session) -> tuple[Book, Security]:
    """Bank buys 10 X for 1,000 on 02/03/2025, never priced; Y, which nothing can price, arrives
    the day after, so Bank is counted at its value of 02/03; 4 X leave on 10/04 (#89)."""
    book = Book(session)
    x, y = book.security("1100001", {}), book.security("1100002", {})
    book.add(book.account, x, date(2025, 3, 2), TransactionType.BUY, "10", "-1000")
    book.add(book.account, y, date(2025, 3, 3), TransactionType.SECURITY_TRANSFER_IN, "1", "0")
    book.add(book.account, x, date(2025, 4, 10), TransactionType.SECURITY_TRANSFER_OUT, "-4", "0")
    return book, x


def test_a_cost_an_outdated_account_rests_on_is_named_though_also_used_later(
    session: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    from tik.cli import main

    end = OLD_ENDS[1]
    book, x = _outdated_with_a_later_use(session)
    market = Market(session, book.portfolio.id)
    report = portfolio_report(session, market, book.portfolio, end, "ILS", View.NET)
    stale = report.lines[0].outdated
    assert stale is not None and stale.as_of == date(2025, 3, 2)
    assert report.total is not None and report.total.value == D("600.00")
    # Its last day is the transfer's, neither the end nor the day Bank is counted at.
    assert [(v.kind, v.security_id, v.last, v.in_value) for v in report.last_known] == [
        ("cost", x.id, date(2025, 4, 10), True)
    ]
    session.commit()
    assert main(["report", "--portfolio", "Portfolio", "--end", "08/10/2025"]) == 1  # outdated
    said = "price of S1100001 (1100001): estimated from what was paid on 02/03/2025"
    assert capsys.readouterr().out.splitlines().count(said) == 1


def test_an_old_price_rate_and_checked_currency_also_used_later_are_in_the_value(
    session: Session,
) -> None:
    """The same for X in dollars, priced and with a rate only on 01/03/2025, its currency checked:
    Bank is counted at its value of 02/04, and 4 X leave on 10/04."""
    day, end = date(2025, 3, 1), OLD_ENDS[1]
    book = Book(session)
    x, y = book.security("1100001", {day: D(100)}), book.security("1100002", {})
    x.currency = "USD"
    for p in session.query(Price).filter(Price.security_id == x.id):
        p.currency = "USD"
    session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=D(4)))
    book.add(book.account, x, day, TransactionType.BUY, "10", "-4000")
    book.add(book.account, y, date(2025, 4, 3), TransactionType.SECURITY_TRANSFER_IN, "1", "0")
    book.add(book.account, x, date(2025, 4, 10), TransactionType.SECURITY_TRANSFER_OUT, "-4", "0")
    market = Market(session, book.portfolio.id, _doubtful={x.id})
    report = portfolio_report(session, market, book.portfolio, end, "ILS", View.NET)
    stale = report.lines[0].outdated
    assert stale is not None and stale.as_of == date(2025, 4, 2)
    assert report.total is not None and report.total.value == D("2400.00")
    found = {v.kind: v for v in market.approximate_values(end, report.rests_on)}
    assert set(found) == {"last_price", "last_rate", "currency_checked"}
    assert all(v.in_value and v.last == date(2025, 4, 10) for v in found.values())
    # Without the account's own value, only the end day itself counts.
    assert not any(v.in_value for v in market.approximate_values(end))


def test_an_old_price_only_the_money_moved_since_rests_on_is_in_the_value(
    session: Session,
) -> None:
    """Bank is counted at its value of 02/03 and 100 W came in on 10/04, at W's price of 05/01:
    the total rests on that price, though Bank didn't hold W on the day it is counted at."""
    end = OLD_ENDS[1]
    book = Book(session)
    x = book.security("1100001", {date(2025, 3, 2): D(100)})
    y = book.security("1100002", {})
    w = book.security("1100003", {date(2025, 1, 5): D(50)})
    book.add(book.account, x, date(2025, 3, 2), TransactionType.BUY, "10", "-1000")
    book.add(book.account, y, date(2025, 3, 3), TransactionType.SECURITY_TRANSFER_IN, "1", "0")
    book.add(book.account, w, date(2025, 4, 10), TransactionType.SECURITY_TRANSFER_IN, "100", "0")
    market = Market(session, book.portfolio.id)
    report = portfolio_report(session, market, book.portfolio, end, "ILS", View.NET)
    assert report.total is not None and report.total.value == D("6000.00")
    stale = report.lines[0].outdated
    assert stale is not None and stale.as_of == date(2025, 3, 2)
    found = [(v.kind, v.security_id, v.in_value) for v in report.last_known]
    assert found == [("last_price", w.id, True)]


def test_what_another_account_used_on_the_outdated_accounts_day_is_not_in_the_value(
    session: Session,
) -> None:
    """Other held Z at its cost on the day Bank is counted at, and Z has a price at the end: the
    total rests on X's cost, not on Z's."""
    end = OLD_ENDS[1]
    book, x = _outdated_with_a_later_use(session)
    z = book.security("1100003", {date(2025, 6, 2): D(100), end: D(120)})
    other = book.add_account("Other")
    book.add(other, z, date(2025, 3, 1), TransactionType.BUY, "1", "-90")
    market = Market(session, book.portfolio.id)
    report = portfolio_report(session, market, book.portfolio, end, "ILS", View.NET)
    value_series(report.settled, market, date(2025, 3, 1), end, Freq.DAY)
    report.last_known = last_known_values(market, report)
    stale = report.lines[0].outdated
    assert stale is not None
    assert (
        date(2025, 3, 2)
        in market._approximate_days[("price", "S1100003 (1100003)", "cost", z.id, date(2025, 3, 1))]
    )  # used on Bank's day too
    assert [(v.kind, v.security_id) for v in report.last_known] == [("cost", x.id)]
    costs = [v for v in market.approximate_values(end, report.rests_on) if v.kind == "cost"]
    assert {v.security_id: v.in_value for v in costs} == {x.id: True, z.id: False}


def _two_accounts(session: Session) -> tuple[Book, Security, Security, Security]:
    """ "Bank" fails (it holds Y, which arrived with neither a price nor a cost, so nothing
    estimates it: old#444) after using Z's and W's old prices; "Other" is counted, with X's and W's
    old prices."""
    book = Book(session)
    prices = {date(2025, 3, 1): D(100), LAST_PRICE: D(117)}
    x, z, w = (book.security(n, prices) for n in ("1100001", "1100002", "1100003"))
    y = book.security("1100004", {})
    other = book.add_account("Other")
    book.add(book.account, z, date(2025, 3, 1), TransactionType.BUY, "1", "-100")
    book.add(book.account, w, date(2025, 3, 1), TransactionType.BUY, "1", "-100")
    book.add(book.account, y, date(2025, 3, 2), TransactionType.SECURITY_TRANSFER_IN, "1", "0")
    book.add(other, x, date(2025, 3, 1), TransactionType.BUY, "1", "-100")
    book.add(other, w, date(2025, 3, 1), TransactionType.BUY, "1", "-100")
    return book, x, z, w


def test_an_outdated_account_leaves_no_old_price_on_the_notice(session: Session) -> None:
    """Bank is valued on 01/03/2025, at that day's own prices (Y's arrival can't be valued, so it
    adds nothing): Z's old price isn't what the total rests on (W's is, through Other)."""
    book, x, _z, w = _two_accounts(session)
    end = OLD_ENDS[1]
    market = Market(session, book.portfolio.id)
    report = portfolio_report(session, market, book.portfolio, end, "ILS", View.NET)
    assert report.left_out == [] and [line.value for line in report.lines] == [D(200), D(234)]
    stale = report.lines[0].outdated
    assert stale is not None and stale.as_of == date(2025, 3, 1)
    assert {v.security_id for v in report.last_known} == {x.id, w.id}
    assert not any("S1100002" in label for label in market.approximate)


def test_a_securitys_chart_leaves_out_the_account_that_fails(session: Session) -> None:
    from tik.api.routes.analytics import _without_failures

    book, x, _, _ = _two_accounts(session)
    market = Market(session, book.portfolio.id)
    problems: list = []

    def compute(ds: list) -> list[str]:
        for d in ds:
            for security_id in d.position(OLD_ENDS[1]).quantities:
                market.quote(security_id, OLD_ENDS[1])
        return [d.account.display_name for d in ds]

    found, kept = _without_failures(book.loaded(), problems, compute, market)
    assert found == ["Other"] and [d.account.display_name for d in kept] == ["Other"]
    assert len(problems) == 1 and x.id in {v.security_id for v in market.approximate_values()}
    assert not any("S1100002" in label for label in market.approximate)
