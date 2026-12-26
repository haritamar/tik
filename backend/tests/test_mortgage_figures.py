"""A property's mortgage (#30) in the figures, worked out by hand. Everything here is invented."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from tik.analytics.loans import LoanOfYear, Mortgage, mortgage_of
from tik.analytics.property_value import PropertyEstimate, load_home
from tik.analytics.report import mortgage_lines
from tik.api.main import create_app
from tik.cli import main
from tik.config import get_settings
from tik.db.enums import (
    ImportStatus,
    Institution,
    PropertyItem,
    ReportKind,
    TransactionType,
)
from tik.db.migrate import alembic_config
from tik.db.models import Account, Import, LoanYear, Transaction
from tik.db.session import make_engine
from tik.db.types import Money

from .api.test_properties import add, get
from .api.test_routes import database
from .test_property_rows import BOUGHT, rate, save, value

ZERO = D(0)

# --- the balance -----------------------------------------------------------------------------


def loan(
    year: int, owed: str, repaid: str, months: Sequence[int] = range(1, 13), *,
    number: str = "1", interest: str = "0", linked: str = "0", paid_linked: str = "0",
) -> LoanOfYear:  # fmt: skip
    """A loan whose months pay the same. `linked`: the indexation in what is owed."""
    whole = D(repaid) + D(paid_linked) + D(interest)
    return LoanOfYear(
        number=number, year=year, repaid=D(repaid), repaid_indexation=D(paid_linked),
        interest=D(interest), interest_indexation=ZERO, fees=ZERO,
        owed_principal=D(owed) - D(linked), owed=D(owed),
        linked=bool(D(linked) or D(paid_linked)),
        payments={date(year, m, 15): whole / len(months) for m in months} if whole else {},
    )  # fmt: skip


def known(*loans: LoanOfYear, start: str = "2020-06-01", bought: bool = True) -> Mortgage:
    found = mortgage_of(loans, date.fromisoformat(start), bought)
    assert found is not None
    return found


def owed(m: Mortgage, *days: str) -> list[D]:
    return [m.owed(date.fromisoformat(day)) for day in days]


def test_no_statement_is_no_mortgage() -> None:
    assert mortgage_of([], date(2020, 1, 1), True) is None


def test_the_balance_falls_with_each_payment_and_ends_at_the_statements() -> None:
    """12,000 repaid in 12 equal payments: 1,000 a month, whatever the interest in them."""
    m = known(loan(2022, "88000", "12000", interest="2400"), loan(2023, "76000", "12000"))
    assert owed(m, "2021-12-31", "2022-01-14", "2022-01-15", "2022-06-30", "2022-12-31") == [
        100000, 100000, 99000, 94000, 88000]  # fmt: skip
    assert owed(m, "2023-01-15", "2023-12-31", "2026-01-01") == [87000, 76000, 76000]
    assert (m.known_from, m.as_of, m.moves) == (date(2022, 1, 1), date(2023, 12, 31), ())


def test_uneven_payments_and_rounding_end_exactly() -> None:
    m = known(loan(2022, "90000", "10000", interest="1"))
    assert owed(m, "2022-01-15", "2022-12-31") == [D("99166.67"), 90000]
    assert sum(m.lowered.values()) == 10000


def test_a_loan_for_the_purchase_is_owed_from_that_day() -> None:
    m = known(loan(2020, "95000", "5000", range(8, 13)))
    assert owed(m, "2020-06-01", "2020-08-15", "2020-12-31") == [100000, 99000, 95000]
    assert (m.known_from, m.moves) == (date(2020, 6, 1), ())
    # Also when the first payment is in the next year, whose statement is the first.
    late = known(loan(2021, "89000", "11000", range(2, 13)), start="2020-12-10")
    assert owed(late, "2020-12-10", "2021-02-15") == [100000, 99000]
    assert (late.known_from, late.moves) == (date(2020, 12, 10), ())
    # And when none was paid yet.
    unpaid = known(loan(2020, "100000", "0"))
    assert owed(unpaid, "2020-06-01", "2020-12-31") == [100000, 100000]


def test_a_linked_loan_already_running_is_known_from_its_first_balance() -> None:
    first = loan(2022, "105000", "10000", linked="5000", paid_linked="400")
    m = known(first, loan(2023, "93000", "12000", linked="5000", paid_linked="700"))
    assert m.known_from == date(2023, 1, 1)
    # 105,000 to 93,000 over 12 payments, the indexation added in the year included.
    assert owed(m, "2022-12-31", "2023-06-30", "2023-12-31") == [105000, 99000, 93000]
    # Taken for the purchase there was no indexation yet, so it is exact from the start.
    taken = known(loan(2020, "96000", "6000", range(7, 13), linked="2000", paid_linked="50"))
    assert (taken.known_from, owed(taken, "2020-06-01")) == (date(2020, 6, 1), [100000])


def test_a_loan_begun_in_the_first_statements_year_is_known_from_its_end() -> None:
    """Nothing says whether it replaced another one, so nothing before its first balance counts."""
    m = known(loan(2023, "92000", "8000", range(5, 13)))
    assert (m.known_from, m.moves, owed(m, "2023-12-31")) == (date(2024, 1, 1), (), [92000])


def test_a_loan_not_paid_yet_on_the_first_statement_may_have_just_begun() -> None:
    m = known(loan(2023, "200000", "0"), loan(2024, "188000", "12000"))
    assert (m.known_from, m.moves) == (date(2024, 1, 1), ())
    assert owed(m, "2023-12-31", "2024-12-31") == [200000, 188000]


def test_a_loan_that_ended_in_the_first_statements_year_says_nothing_before() -> None:
    old, new = (
        loan(2023, "0", "4000", range(1, 5)),
        loan(2023, "490000", "10000", range(5, 13), number="2"),
    )
    for m in (known(old, new), known(old, new, start="2023-01-01")):  # also for the purchase
        assert (m.known_from, m.moves, m.owed(date(2023, 12, 31))) == (
            date(2024, 1, 1), (), 490000)  # fmt: skip
    early = replace(loan(2023, "88000", "12000"), repaid_early=True)
    assert known(early).known_from == date(2024, 1, 1)


def test_a_loan_taken_later_is_money_to_the_owner() -> None:
    """First paid in May, so paid out about the middle of April."""
    running = loan(2022, "60000", "12000")
    m = known(
        running, loan(2023, "48000", "12000"), loan(2023, "92000", "8000", range(5, 13), number="2")
    )
    assert m.moves == ((date(2023, 4, 15), D(100000)),)
    assert owed(m, "2023-04-14", "2023-04-15", "2023-12-31") == [57000, 156000, 140000]


def test_two_new_loans_are_each_dated_by_their_own_payments() -> None:
    """The first repays what was owed, the second is all the owner's."""
    m = known(
        loan(2022, "60000", "12000"),
        loan(2023, "90000", "10000", range(3, 13), number="2"),
        loan(2023, "198000", "2000", (11, 12), number="3"),
    )
    assert m.moves == ((date(2023, 2, 15), D(40000)), (date(2023, 10, 15), D(200000)))
    assert owed(m, "2023-03-01", "2023-10-14", "2023-10-15") == [100000, 93000, 292000]


def test_a_new_loan_replaces_one_that_was_paid_until_then() -> None:
    """The old loan is paid until October: March's new loan went to the owner."""
    m = known(
        loan(2022, "510000", "12000"),
        loan(2023, "0", "10000", range(1, 11)),
        loan(2023, "90000", "10000", range(3, 13), number="2"),
        loan(2023, "498000", "2000", (11, 12), number="3"),
    )
    assert m.moves == ((date(2023, 2, 15), D(100000)),)
    assert owed(m, "2023-02-15", "2023-12-31") == [608000, 588000]


def test_a_loan_the_owner_paid_off_ends_on_its_last_payment() -> None:
    running, ended = loan(2022, "510000", "12000"), loan(2023, "0", "10000", range(1, 11))
    m = known(running, ended)
    assert m.moves == ((date(2023, 10, 15), D(-500000)),)
    assert owed(m, "2023-06-30", "2023-10-14", "2023-10-15") == [504000, 501000, 0]
    # A new loan of months before has nothing to do with it.
    m = known(running, ended, loan(2023, "90000", "10000", range(3, 13), number="2"))
    assert m.moves == ((date(2023, 2, 15), D(100000)), (date(2023, 10, 15), D(-500000)))
    assert owed(m, "2023-02-28", "2023-12-31") == [608000, 90000]
    # Nor has one of long after.
    ended = loan(2023, "0", "1000", [1])
    m = known(loan(2022, "501000", "12000"), ended, loan(2023, "499000", "1000", [12], number="2"))
    assert m.moves == ((date(2023, 1, 15), D(-500000)), (date(2023, 11, 15), D(500000)))


def test_a_loan_replaced_around_its_last_payment_is_no_move() -> None:
    running = loan(2022, "510000", "12000")
    for first in (10, 11, 12):  # paid out in September, October or November
        m = known(running, loan(2023, "0", "10000", range(1, 11)),
                  loan(2023, "499000", "1000", [first], number="2"))  # fmt: skip
        assert m.moves == () and owed(m, "2023-12-31") == [499000]


def test_a_loan_replaced_in_the_next_january_is_owed_nothing_at_the_years_end() -> None:
    m = known(loan(2022, "512000", "12000"), loan(2023, "0", "12000"),
              loan(2024, "488000", "12000", number="2"))  # fmt: skip
    assert m.moves == ((date(2023, 12, 31), D(-500000)), (date(2024, 1, 1), D(500000)))


def test_a_part_of_a_linked_loan_repaid_takes_the_same_part_of_its_indexation() -> None:
    """488,000 of principal and 100,000 of indexation, half of it repaid: 300,000 with the 12,000
    the payments repaid, and nothing left that looks like a gain."""
    old, new = loan(2022, "588000", "12000", linked="100000"), loan(
        2023, "288000", "12000", linked="50000")  # fmt: skip
    m = known(old, new)
    assert m.moves == ((date(2023, 6, 30), D(-288000)),)
    assert sum(m.lowered[k] for k in m.lowered if k[1].year == 2023) == 12000
    # Replaced by a new loan of as much, it is no move.
    m = known(old, new, loan(2023, "287000", "1000", (6, 7), number="2"))
    assert m.moves == () and owed(m, "2023-12-31") == [575000]
    # Indexation added that year is a cost, not a repayment.
    m = known(old, loan(2023, "300000", "12000", linked="62000"))
    [(_, moved)] = m.moves
    assert moved == (D(-238000) * 588 / 488).quantize(D("0.01"))


def test_a_like_for_like_refinance_moves_nothing() -> None:
    """60,000 owed; 1,000 repaid on the old loan, then a new loan of 59,000 repays the rest."""
    old = loan(2022, "60000", "12000")
    m = known(
        old,
        loan(2023, "0", "1000", (1,)),
        loan(2023, "49000", "10000", range(3, 13), number="2"),
    )
    assert (m.moves, owed(m, "2023-01-15", "2023-03-01", "2023-12-31")) == (
        (), [59000, 59000, 49000])  # fmt: skip
    # The old loan may no longer be listed at all.
    gone = known(old, loan(2023, "50000", "10000", range(3, 13), number="2"))
    assert (gone.moves, owed(gone, "2023-01-31", "2023-12-31")) == ((), [60000, 50000])


def test_a_bigger_new_loan_pays_the_owner_the_difference() -> None:
    m = known(loan(2022, "60000", "12000"), loan(2023, "90000", "10000", range(3, 13), number="2"))
    assert m.moves == ((date(2023, 2, 15), D(40000)),)
    assert owed(m, "2023-02-14", "2023-02-15") == [60000, 100000]


def test_principal_repaid_besides_the_payments_came_from_the_owner() -> None:
    m = known(loan(2022, "60000", "12000"), loan(2023, "38000", "12000"))
    assert m.moves == ((date(2023, 6, 30), D(-10000)),)
    assert owed(m, "2023-06-29", "2023-06-30", "2023-12-31") == [54000, 44000, 38000]


def test_a_linked_loan_paid_off_takes_its_indexation_along() -> None:
    m = known(
        loan(2022, "66000", "12000", linked="6000"),
        loan(2023, "0", "1000", (1,), paid_linked="100"),
    )
    assert m.moves == ((date(2023, 1, 15), D(-64900)),)
    assert owed(m, "2023-01-14", "2023-01-15") == [66000, 0]


def test_a_few_shekels_between_statements_are_no_flow() -> None:
    m = known(loan(2022, "60000", "12000"), loan(2023, "48005", "12000"))
    assert m.moves == ()
    assert owed(m, "2023-12-31") == [48005]


def without_numbers(m: Mortgage) -> tuple[Mortgage, list[tuple[date, D]]]:
    """A mortgage, and what each day's payments lowered it by, however its loans are written."""
    return replace(m, lowered={}), sorted((day, part) for (_, day), part in m.lowered.items())


def test_a_loan_written_in_two_ways_is_one() -> None:
    """600,000 of principal and 660,000 owed, then 588,000 and 646,800: no money moved."""

    def years(*numbers: str) -> Mortgage:
        first, second, third = numbers
        return known(
            loan(2022, "660000", "12000", linked="60000", number=first),
            loan(2023, "646800", "12000", linked="58800", number=second),
            loan(2024, "633600", "12000", linked="57600", number=third),
        )

    one = years("12-345-6", "12-345-6", "12-345-6")
    assert one.moves == () and owed(one, "2022-12-31", "2023-12-31") == [660000, 646800]
    for numbers in (("12-345-6", "12-3456", "12-3456"), ("12-345-6", "12 3456", "12-345-6")):
        two = years(*numbers)
        assert without_numbers(two) == without_numbers(one)
        # Each payment is found by its own statement's spelling.
        assert {(number, day.year) for number, day in two.lowered} == {
            (number, 2022 + n) for n, number in enumerate(numbers)}  # fmt: skip


def test_a_loan_written_otherwise_the_next_year_did_not_begin_then() -> None:
    """One loan is paid off in December. The other goes on, so it didn't replace it."""

    def years(number: str) -> Mortgage:
        return known(
            loan(2022, "512000", "12000"), loan(2022, "60000", "12000", number="2-1"),
            loan(2023, "0", "12000"), loan(2023, "48000", "12000", number="2-1"),
            loan(2024, "36000", "12000", number=number),
        )  # fmt: skip

    assert years("2-1").moves == ((date(2023, 12, 15), D(-500000)),)
    assert without_numbers(years("21")) == without_numbers(years("2-1"))


def test_two_loans_on_one_statement_are_two_however_alike_their_numbers() -> None:
    """Their numbers differ only in where the dash is. The second is new in 2023."""
    first = loan(2022, "60000", "12000", number="12-3")
    second = loan(2023, "92000", "8000", range(5, 13), number="1-23")
    m = known(first, second, loan(2023, "48000", "12000", number="12-3"))
    assert m.moves == ((date(2023, 4, 15), D(100000)),)
    assert owed(m, "2022-12-31", "2023-12-31") == [60000, 140000]
    # Both go on, and then one is no longer listed.
    m = known(
        first, loan(2022, "100000", "8000", number="1-23"),
        loan(2023, "92000", "8000", number="1-23"), loan(2023, "48000", "12000", number="12-3"),
        loan(2024, "84000", "8000", number="1-23"),
    )  # fmt: skip
    assert m.moves == ((date(2024, 6, 30), D(-48000)),)
    # Nothing says which of the two a third spelling is: none of them is taken for it.
    m = known(first, loan(2022, "60000", "8000", number="1-23"),
              loan(2023, "48000", "12000", number="123"))  # fmt: skip
    assert m.moves == ((date(2023, 1, 1), D(-60000)),)


def test_loans_whose_numbers_differ_are_two() -> None:
    m = known(loan(2022, "60000", "12000", number="12-3"),
              loan(2023, "90000", "10000", range(3, 13), number="12-4"))  # fmt: skip
    assert m.moves == ((date(2023, 2, 15), D(40000)),)


def test_a_year_without_a_statement_starts_the_figures_after_it() -> None:
    m = known(loan(2020, "95000", "5000", range(8, 13)), loan(2022, "75000", "10000"))
    assert (m.known_from, m.missing) == (date(2022, 1, 1), (2021,))
    assert owed(m, "2022-01-01", "2022-12-31") == [85000, 75000]


# --- the figures -----------------------------------------------------------------------------


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def statement(
    client: TestClient, home: int, year: int, owed: str, payments: dict[str, str], *,
    principal: str = "0", interest: str = "0", fees: str = "0", number: str = "12-1",
    linked: str = "0",
) -> None:  # fmt: skip
    """A year's statement as it is stored."""
    with database(client).sessions() as session:
        sha = f"{session.scalar(select(func.count(Import.id))):064}"
        portfolio = session.scalars(select(Account.portfolio_id)).one()
        imp = Import(
            portfolio_id=portfolio, account_id=home, file_name="m.pdf", file_sha256=sha,
            raw_path="m.pdf", institution=Institution.OTSAR, report_kind=ReportKind.TRANSACTIONS,
            parser_version="otsar-mortgage-yearly-1", status=ImportStatus.COMMITTED,
            imported_at=datetime(2026, 1, 1, tzinfo=UTC),
        )  # fmt: skip
        session.add(imp)
        session.flush()
        named = dict.fromkeys(
            ("principal_indexation", "interest_indexation", "early_repayment_fees",
             "late_interest", "owed_indexation", "owed_arrears", "owed_late_interest"), ZERO,
        )  # fmt: skip
        session.add(LoanYear(
            account_id=home, import_id=imp.id, number=number, year=year, principal=D(principal),
            interest=D(interest), other_payments=D(fees), owed_principal=D(owed),
            **named | {"owed_indexation": D(linked)},
        ))  # fmt: skip
        for n, (day, amount) in enumerate(payments.items(), 1):
            session.add(Transaction(
                account_id=home, import_id=imp.id, file_row_index=n,
                value_date=date.fromisoformat(day), type=TransactionType.CASH_DEPOSIT,
                property_item=PropertyItem.MORTGAGE_PAYMENT, raw_action="payment", currency="ILS",
                fingerprint=f"{n:064}",
                amount_ccy=D(amount), amount_ils=D(amount), commission=ZERO, custody_fee=ZERO,
                tax_il=ZERO, tax_foreign=ZERO, raw_json={"loan": number},
            ))  # fmt: skip
        session.commit()


@pytest.mark.postgres
def test_a_property_is_deleted_with_its_mortgage(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    statement(client, home, 2023, "500000", {"2023-02-01": "5000", "2023-03-01": "5000"})
    statement(client, home, 2022, "510000", {})  # taken late in the year: nothing paid yet
    assert client.delete(f"/api/properties/{home}?rows=2").status_code == 409
    gone = client.delete(f"/api/properties/{home}?rows=4")
    assert gone.status_code == 204, gone.text
    with database(client).sessions() as session:
        for left in (LoanYear, Transaction, Import, Account):
            assert session.scalar(select(func.count()).select_from(left)) == 0


def test_the_owners_return_counts_the_loan(client: TestClient) -> None:
    """1,000,000 bought with 600,000 borrowed. The owner puts 400,000 in on 01/01/2023, pays
    132,000 over two years and receives 100,000 of rent on 01/01/2024. At the end it is worth
    1,100,000 with 500,000 owed. The rate solves that, checked here by its definition."""
    home = add(client, first_value=BOUGHT)["account_id"]
    value(client, home, "2024-12-31", "1100000")
    save(client, "01/01/2024,rent,owner,ILS,100000,,")
    statement(client, home, 2023, "550000", {"2023-07-15": "66000"},
              principal="50000", interest="16000")  # fmt: skip
    statement(client, home, 2024, "500000", {"2024-07-15": "66000"},
              principal="50000", interest="15000", fees="1000")  # fmt: skip
    r = rate(client)
    start, end = date(2023, 1, 1), date(2024, 12, 31)
    flows = [(start, -400000), (date(2023, 7, 15), -66000), (date(2024, 1, 1), 100000),
             (date(2024, 7, 15), -66000), (end, 600000)]  # fmt: skip
    assert sum(a / (1 + r) ** ((d - start).days / 365) for d, a in flows) == pytest.approx(0, abs=1)

    total = get(client, "summary", end="2024-12-31")["total"]
    assert (D(total["value"]), total["since"]) == (600000, "2023-01-01")
    year = total["this_year"]  # opened with 1,000,000 x ... less 550,000
    opening = D(get(client, "allocation", day="2023-12-31")["total"])
    assert D(year["opening"]) == opening
    assert D(year["deposits"]) == 66000 - 100000
    assert D(year["gain"]) == 600000 - opening + 34000


@pytest.mark.postgres
def test_net_worth_is_the_equity_and_the_loan_is_no_exposure(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT, has_mortgage=True)["account_id"]
    [before] = get(client, "allocation", day="2023-12-31")["properties"]
    assert before["before_mortgage"] is True and D(before["equity"]) == 1000000
    statement(client, home, 2023, "550000", {"2023-07-15": "66000"},
              principal="50000", interest="16000")  # fmt: skip
    found = get(client, "allocation", day="2023-12-31")
    assert (D(found["total"]), D(found["exposure"]), D(found["margin"]), D(found["mortgages"])) == (
        450000, 1000000, -550000, -550000)  # fmt: skip
    assert {(h["is_property"], h["is_mortgage"], D(h["value"])) for h in found["holdings"]} == {
        (True, False, D(1000000)), (False, True, D(-550000))}  # fmt: skip
    assert {c["key"]: D(c["value"]) for c in found["by_class"]} == {"real_estate": 1000000}
    [own] = found["properties"]
    assert (D(own["owed"]), D(own["equity"]), own["mortgage_as_of"], own["before_mortgage"]) == (
        550000, 450000, "2023-12-31", False)  # fmt: skip
    assert D(get(client, "allocation", day="2023-07-14")["total"]) == 400000
    [listed] = client.get("/api/properties").json()
    assert D(listed["estimate"]["owed"]) == 550000


def test_a_linked_loan_written_in_two_ways_returns_the_same(client: TestClient) -> None:
    """Of two equal properties, the second one's loan loses a dash in its second year."""
    found = []
    for second in ("12-34-5", "12-345"):
        home = add(client, first_value=BOUGHT)["account_id"]
        value(client, home, "2024-12-31", "1100000")
        statement(client, home, 2023, "600000", {"2023-07-15": "30000"}, linked="60000",
                  principal="12000", interest="18000", number="12-34-5")  # fmt: skip
        statement(client, home, 2024, "588000", {"2024-07-15": "30000"}, linked="58800",
                  principal="12000", interest="18000", number=second)  # fmt: skip
        total = get(client, "summary", end="2024-12-31")["total"]
        found.append((total["value"], total["this_year"], rate(client)))
        assert client.delete(f"/api/properties/{home}?rows=4").status_code == 204
    assert found[0] == found[1]
    value_, year, _ = found[0]
    # The payment is all the money put in: 660,000 owed fell to 646,800 with it.
    assert (D(value_), D(year["deposits"])) == (1100000 - 646800, 30000)


def test_paying_the_loan_off_is_no_gain(client: TestClient) -> None:
    """A payment of principal alone only moves the owner's money into the property."""
    home = add(client, first_value=BOUGHT)["account_id"]
    statement(client, home, 2023, "550000", {"2023-02-15": "20000", "2023-07-15": "30000"},
              principal="50000")  # fmt: skip
    assert rate(client) == pytest.approx(0, abs=1e-9)
    year = get(client, "summary", end="2023-12-31")["total"]["this_year"]
    assert (D(year["deposits"]), D(year["gain"])) == (450000, 0)


def test_a_loan_already_running_starts_the_returns_at_its_first_statement(
    client: TestClient,
) -> None:
    home = add(client, first_value=BOUGHT | {"date": "2021-03-01"})["account_id"]
    save(client, "01/06/2022,insurance,owner,ILS,900,,", covers="01/01/2022,31/12/2024")
    months = {f"2023-{m:02}-15": "1000" for m in range(1, 13)}
    statement(client, home, 2023, "488000", months, principal="12000")
    total = get(client, "summary", end="2023-12-31")["total"]
    assert total["since"] == "2023-01-01"
    assert (D(total["this_year"]["opening"]), D(total["this_year"]["gain"])) == (500000, 0)
    # What it cost before that is known, and counts.
    years = {t["year"]: t for t in get(client, "costs", end="2023-12-31")["totals"]}
    assert D(years[2022]["property_costs"]) == 900
    # A share of the owner's part needs the balance, which isn't known then.
    assert (years[2022]["share"], years[2023]["share"]) == (None, 0)


def test_borrowing_more_is_paid_to_the_owner(client: TestClient) -> None:
    """A second loan, first paid in May 2024: 100,000 out in April, 10,000 of it paid back."""
    home = add(client, first_value=BOUGHT | {"date": "2021-01-01"})["account_id"]
    statement(client, home, 2023, "500000", {"2023-01-15": "1000"}, principal="1000")
    statement(client, home, 2024, "500000", {})
    statement(client, home, 2024, "90000", {"2024-05-15": "10000"}, principal="10000", number="2")
    year = get(client, "summary", end="2024-12-31")["total"]["this_year"]
    assert [D(year[k]) for k in ("opening", "deposits", "gain")] == [500000, -90000, 0]


def test_interest_from_before_the_property_counts_is_left_out(client: TestClient) -> None:
    """Known from November, with 12 payments of 3,000 that held 24,000 of interest: two count."""
    known_on = BOUGHT | {"date": "2023-11-01", "kind": "known_value"}
    home = add(client, first_value=known_on)["account_id"]
    months = {f"2023-{m:02}-15": "3000" for m in range(1, 13)}
    statement(client, home, 2023, "500000", months, principal="12000", interest="24000")
    [year] = get(client, "costs", end="2023-12-31")["totals"]
    assert D(year["mortgage_interest"]) == 4000
    assert D(get(client, "summary", end="2023-12-31")["total"]["this_year"]["gain"]) == -4000


@pytest.mark.parametrize(
    ("day", "put_in"), [("2023-07-14", 506000), ("2023-07-15", 506000), ("2023-07-16", 505000)]
)
def test_a_payment_of_the_first_day_counts_once(client: TestClient, day: str, put_in: int) -> None:
    """9,000 of principal and 1,000 of interest a month, 500,000 owed at the year's end. The
    first value is the owner's part before that day's payment."""
    home = add(client, first_value=BOUGHT | {"date": day, "kind": "known_value"})["account_id"]
    months = {f"2023-{m:02}-15": "10000" for m in range(1, 13)}
    statement(client, home, 2023, "500000", months, principal="108000", interest="12000")
    year = get(client, "summary", end="2023-12-31")["total"]["this_year"]
    assert (D(year["deposits"]), D(year["gain"])) == (put_in, 500000 - put_in)


def test_the_propertys_own_return_is_before_its_mortgage(client: TestClient) -> None:
    """The yearly figures are the same with a mortgage; the XIRR is the owner's, so it isn't."""
    home = add(client, first_value=BOUGHT, costs=[{"amount": "50000"}])["account_id"]
    save(client, "01/03/2023,rent,owner,ILS,50000,,")
    value(client, home, "2023-12-31", "1100000")
    [before] = get(client, "properties")["properties"]
    statement(client, home, 2023, "550000", {"2023-07-15": "66000"},
              principal="50000", interest="16000")  # fmt: skip
    [after] = get(client, "properties")["properties"]
    for key in ("periods", "put_in", "change", "net_rent", "purchase_costs"):
        assert after[key] == before[key], key
    assert after["xirr"]["rate"] != before["xirr"]["rate"]


def test_the_page_shows_what_is_owed_and_the_cash_left(client: TestClient) -> None:
    """1,000,000 and 50,000 of costs, 600,000 of it borrowed: 450,000 of the owner's own. In 2023,
    100,000 of rent less 10,000 of insurance and 66,000 of payments leaves 24,000: 5.33%."""
    home = add(client, first_value=BOUGHT, costs=[{"amount": "50000"}])["account_id"]
    value(client, home, "2024-12-31", "1100000")
    rows = ["01/03/2023,rent,owner,ILS,100000,,", "02/03/2023,insurance,owner,ILS,10000,,"]
    save(client, *rows)
    before = get(client, "properties")
    [p] = before["properties"]
    assert (D(before["owed"]), D(before["equity"])) == (0, D(before["value"]))
    assert (D(p["owed_ils"]), p["equity_ils"], p["cash_on_cash"]) == (0, p["value_ils"], None)

    statement(client, home, 2023, "550000", {"2023-07-15": "66000"},
              principal="50000", interest="16000")  # fmt: skip
    found = get(client, "properties")
    [p] = found["properties"]
    assert (D(found["owed"]), D(p["owed_ils"])) == (550000, 550000)
    assert D(found["equity"]) == D(p["equity_ils"]) == D(found["value"]) - 550000
    cash = p["cash_on_cash"]
    assert (cash["start"], cash["end"]) == ("2023-01-01", "2023-12-31")
    assert [D(cash[k]) for k in ("net_rent", "paid", "left", "own_money")] == [
        90000, 66000, 24000, 450000]  # fmt: skip
    assert cash["rate"] == pytest.approx(24000 / 450000)

    # A statement that is in before its year's rent changes nothing: the last year with both counts.
    statement(client, home, 2024, "500000", {"2024-07-15": "66000"},
              principal="50000", interest="16000")  # fmt: skip
    [p] = get(client, "properties")["properties"]
    assert (p["cash_on_cash"], D(p["owed_ils"])) == (cash, 500000)

    # A renovation is the owner's money too; the principal
    # repaid by then changes nothing.
    save(client, *rows, "01/02/2024,improvement,owner,ILS,30000,,",
         "01/03/2024,rent,owner,ILS,60000,,")  # fmt: skip
    [p] = get(client, "properties")["properties"]
    cash = p["cash_on_cash"]
    assert (cash["end"], D(cash["left"]), D(cash["own_money"])) == ("2024-12-31", -6000, 480000)
    assert cash["rate"] == pytest.approx(-6000 / 480000)


def test_a_property_whose_balance_or_rate_is_unknown_is_in_no_total(client: TestClient) -> None:
    """A loan that began this year, not for the purchase, is known from its first balance on."""
    home = add(client, first_value=BOUGHT)["account_id"]
    year = date.today().year
    statement(client, home, year, "300000", {})
    found = get(client, "properties")
    [p] = found["properties"]
    assert (p["owed_ils"], p["equity_ils"]) == (None, None)
    assert (D(found["value"]), D(found["owed"]), D(found["equity"])) == (1000000, 0, 0)
    add(client, name="Abroad", country="US", first_value=BOUGHT | {"amount": "200000"})
    found = get(client, "properties")
    abroad = found["properties"][1]
    assert found["left_out"] == [abroad["account_id"]]
    assert (abroad["owed_ils"], abroad["equity_ils"]) == (None, None)
    assert (D(found["owed"]), D(found["equity"])) == (0, 0)


def test_cash_on_cash_needs_rent_and_what_was_borrowed(client: TestClient) -> None:
    """No line without rent, and no rate where the loan already ran before the first statement:
    what was borrowed at the purchase isn't known."""
    home = add(client, first_value=BOUGHT | {"date": "2021-06-01"})["account_id"]
    statement(client, home, 2023, "550000", {"2023-01-15": "66000"}, principal="50000",
              interest="16000")  # fmt: skip
    [p] = get(client, "properties")["properties"]
    assert p["cash_on_cash"] is None
    save(client, "01/03/2023,rent,owner,ILS,90000,,")
    [p] = get(client, "properties")["properties"]
    cash = p["cash_on_cash"]
    assert (D(cash["left"]), cash["own_money"], cash["rate"]) == (24000, None, None)


def test_cash_on_cash_of_a_part_year_and_of_no_own_money(client: TestClient) -> None:
    """Bought in July wholly with a loan: only the year from then on, and no rate. A mortgage
    that was paid off leaves no line."""
    home = add(client, first_value=BOUGHT | {"date": "2023-07-01"})["account_id"]
    save(client, "01/08/2023,rent,owner,ILS,20000,,")
    payments = {"2023-08-15": "5000", "2023-09-15": "5000"}
    statement(client, home, 2023, "994000", payments, principal="6000", interest="4000")
    [p] = get(client, "properties")["properties"]
    cash = p["cash_on_cash"]
    assert cash["start"] == "2023-07-01"
    assert [D(cash[k]) for k in ("net_rent", "paid", "left", "own_money")] == [
        20000, 10000, 10000, 0]  # fmt: skip
    assert cash["rate"] is None
    statement(client, home, 2024, "0", {"2024-01-15": "994000"}, principal="994000")
    [p] = get(client, "properties")["properties"]
    assert (p["cash_on_cash"], D(p["owed_ils"])) == (None, 0)


def test_what_was_owed_before_it_is_known_is_never_shown(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT | {"date": "2021-01-01"})["account_id"]
    statement(client, home, 2023, "490000", {"2023-05-15": "10000"}, principal="10000")
    for day, is_known in (("2023-06-30", False), ("2024-01-01", True)):
        [p] = get(client, "allocation", day=day)["properties"]
        if not is_known:
            assert (p["owed"], p["equity"]) == (None, None)
        else:
            assert (D(p["owed"]), D(p["equity"])) == (490000, 510000)
    with database(client).sessions() as session:
        found = load_home(session, session.get_one(Account, home))
    assert found is not None
    estimate = PropertyEstimate.of(home, found, date(2023, 6, 30))
    assert estimate is not None
    [said] = mortgage_lines(estimate)
    assert "isn't known, so it counts from 01/01/2024" in said


def test_negative_equity_and_nothing_put_in_have_no_rate(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    value(client, home, "2023-12-31", "900000")
    statement(client, home, 2023, "1000000", {})
    total = get(client, "summary", end="2023-12-31")["total"]
    assert D(total["value"]) == -100000
    [row] = get(client, "returns", end="2023-12-31")["all_time"]
    assert row["mwr"]["rate"] is None
    assert D(get(client, "allocation", day="2023-12-31")["total"]) == -100000


def test_interest_is_a_cost_and_so_are_the_fees(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    save(client, "01/03/2023,insurance,owner,ILS,900,,")
    statement(client, home, 2023, "550000", {"2023-07-15": "66000"},
              principal="50000", interest="15500", fees="500")  # fmt: skip
    [year] = get(client, "costs", end="2023-12-31")["totals"]
    assert (D(year["mortgage_interest"]), D(year["mortgage_fees"])) == (15500, 500)
    assert (D(year["property_costs"]), D(year["total"])) == (900, 16900)
    assert year["mortgage_partial"] is year["total_is_minimum"] is False
    # Its one payment holds all the interest; the fees' month isn't known.
    [part] = get(client, "costs", end="2023-12-30")["totals"]
    assert (D(part["mortgage_interest"]), D(part["mortgage_fees"])) == (15500, 0)
    assert part["mortgage_partial"] is part["total_is_minimum"] is True
    # Like a margin loan's interest, it stays in the return before costs; the insurance doesn't.
    gross = rate(client, view="gross_of_fees")
    assert 0 > gross > rate(client)

    assert main(["report", "--portfolio", "Dana", "--costs", "--end", "31/12/2023"]) == 0
    out = capsys.readouterr().out
    assert "mortgage interest 15,500.00 + mortgage fees 500.00" in out
    assert "550,000 ILS owed on its mortgage (its last statement is of 31/12/2023)" in out


def test_a_home_lived_in_has_equity_and_no_return(client: TestClient) -> None:
    home = add(client, occupancy="lived_in", first_value=BOUGHT)["account_id"]
    statement(client, home, 2023, "550000", {"2023-07-15": "66000"}, principal="50000",
              interest="16000")  # fmt: skip
    total: dict[str, Any] = get(client, "summary", end="2023-12-31")["total"]
    assert D(total["value"]) == 450000 and total["nominal"]["rate"] is None
    [cost] = get(client, "costs", end="2023-12-31")["totals"]
    assert D(cost["mortgage_interest"]) == 16000


def test_the_command_line_says_what_is_owed(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    home = add(client, first_value=BOUGHT, has_mortgage=True)["account_id"]
    assert main(["property", "--portfolio", "Dana", "list"]) == 0
    assert "before mortgage" in capsys.readouterr().out
    statement(client, home, 2023, "550000", {"2023-07-15": "66000"}, principal="50000",
              interest="16000")  # fmt: skip
    statement(client, home, 2025, "450000", {"2025-07-15": "66000"}, principal="50000",
              interest="16000")  # fmt: skip
    assert main(["property", "--portfolio", "Dana", "list"]) == 0
    out = capsys.readouterr().out
    assert "450,000 ILS owed on its mortgage" in out
    assert "no mortgage statement of 2024" in out


@pytest.mark.real_migrations
def test_the_migration_keeps_every_row_and_goes_back() -> None:
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "c4d9a7e2b618")
    engine = make_engine(settings.db_url)
    row = text(
        "INSERT INTO transactions (account_id, import_id, fingerprint, value_date, type,"
        " raw_action, currency, amount_ccy, commission, custody_fee, tax_il, tax_foreign,"
        " raw_json, property_item, outside_cash) SELECT account_id, id, :item, '2023-01-02',"
        " 'CASH_DEPOSIT', 'x', 'ILS', '10.5', '0', '0', '0', '0', '{}', :item, false FROM imports"
    )

    def items() -> list[str]:
        with engine.connect() as conn:
            return list(conn.scalars(text("SELECT property_item FROM transactions ORDER BY id")))

    def write(item: str) -> None:
        with engine.begin() as conn:
            conn.execute(row, {"item": item})

    with engine.begin() as conn:
        for said in (
            "INSERT INTO portfolios (name, locale) VALUES ('p', 'he')",
            "INSERT INTO accounts (portfolio_id, institution, display_name, account_kind,"
            " cash_model, base_currency) SELECT id, 'manual', 'home', 'property', 'inside', 'ILS'"
            " FROM portfolios",
            "INSERT INTO properties (account_id, country, occupancy) SELECT id, 'IL', 'rented'"
            " FROM accounts",
            "INSERT INTO imports (portfolio_id, account_id, institution, file_name, file_sha256,"
            " raw_path, imported_at, status) SELECT portfolio_id, id, 'manual', 'f', 's', 'r',"
            " '2026-01-01 00:00:00', 'committed' FROM accounts",
        ):
            conn.execute(text(said))
    write("rent")
    with pytest.raises(IntegrityError):
        write("mortgage_payment")

    command.upgrade(cfg, "d7b3e1f5a942")
    write("mortgage_payment")
    with pytest.raises(IntegrityError):
        write("other")
    assert items() == ["rent", "mortgage_payment"]
    amounts = [c.name for c in LoanYear.__table__.columns if isinstance(c.type, Money)]
    names, ones = ", ".join(amounts), ", ".join("1" for _ in amounts)
    with engine.begin() as conn:
        conn.execute(text(f"INSERT INTO loan_years (account_id, import_id, number, year, {names})"
                          f" SELECT account_id, id, '1', 2023, {ones} FROM imports"))  # fmt: skip

    command.upgrade(cfg, "e2a6c8d4f015")
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO loan_notices (account_id, import_id, bank_account, month,"
                          " interest, fees) SELECT account_id, id, '123456', '2023-05-01',"
                          " 1, 1 FROM imports"))  # fmt: skip
        conn.execute(text("UPDATE properties SET notices_dismissed_to = '2023-05-01'"))

    command.downgrade(cfg, "c4d9a7e2b618")
    assert items() == ["rent"]
    engine.dispose()
