"""Otsar's yearly mortgage statement (#30), in both layouts. Every value is invented."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from tik.db.enums import PropertyItem, TransactionType
from tik.demo.writers.pdf import placed_pdf
from tik.importers.base import ParseError, ParseResult, ReportFile
from tik.importers.detect import all_parsers
from tik.importers.otsar_mortgage import OtsarMortgageYearly

from .synthetic import make_synthetic as ms

HERE = Path(__file__).parent / "synthetic"
PARSER = OtsarMortgageYearly()
ONE, TWO = ms.MORTGAGE_UNLINKED, ms.MORTGAGE_LINKED


def parsed(data: bytes) -> ParseResult:
    file = ReportFile("m.pdf", data)
    assert PARSER.detect(file) > 0.9
    return PARSER.parse(file)


@pytest.mark.parametrize(
    ("name", "year"), [("otsar_mortgage.pdf", 2031), ("otsar_mortgage_older.pdf", 2030)]
)
def test_both_layouts(name: str, year: int) -> None:
    result = parsed((HERE / name).read_bytes())
    assert (result.period_from, result.period_to) == (date(year, 1, 1), date(year, 12, 31))
    plain, linked = result.loans
    assert (plain.number, plain.year) == ("12-3456789-01", year)
    assert (plain.principal, plain.interest, plain.other_payments) == (
        D("18000.00"), D("11940.50"), D("59.50"))  # fmt: skip
    assert plain.principal_indexation == plain.interest_indexation == plain.owed_indexation == 0
    assert plain.owed_principal == D("582000.00")
    # Its indexation is in its own column, though no other loan has one.
    assert linked.number == "12-3456789-02-03"
    assert (linked.principal_indexation, linked.interest_indexation) == (D("210.25"), D("189.75"))
    assert (linked.owed_principal, linked.owed_indexation) == (D("195000.00"), D("8200.75"))
    assert linked.other_payments == 0

    rows = result.transactions
    assert len(rows) == 12 + 9
    assert {(t.type, t.property_item, t.outside_cash, t.currency) for t in rows} == {
        (TransactionType.CASH_DEPOSIT, PropertyItem.MORTGAGE_PAYMENT, False, "ILS")
    }
    first = next(t for t in rows if t.raw["loan"] == linked.number)
    assert (first.value_date, first.amount_ccy) == (date(year, 4, 15), D("1010.10"))
    assert sum(t.amount_ccy for t in rows) == D("39100.00")
    assert [t.file_row_index for t in rows] == list(range(1, 22))


def test_a_statement_of_one_loan() -> None:
    [loan] = parsed(ms.mortgage_pdf(ONE)).loans
    assert loan.owed_principal == D("582000.00")


MINE = ("otsar_mortgage.pdf", "otsar_mortgage_2024.pdf", "otsar_mortgage_older.pdf")


def test_no_other_parser_takes_it_and_it_takes_no_other_file() -> None:
    file = ReportFile("m.pdf", ms.mortgage_pdf())
    assert max(p.detect(file) for p in all_parsers() if p.version != PARSER.version) < 0.5
    for path in sorted(HERE.glob("*.pdf")):
        if path.name not in MINE:
            assert PARSER.detect(ReportFile.from_path(path)) == 0, path.name


@pytest.mark.parametrize("older", [False, True])
@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda loan: replace(loan, principal=loan.principal + 1), "different totals"),
        (lambda loan: replace(loan, number="12-3456789-"), "isn't whole"),
        (lambda loan: replace(loan, number="no number"), "no loan number found"),
    ],
)
def test_what_does_not_add_up_fails(
    change: Callable[[ms.Loan], ms.Loan], said: str, older: bool
) -> None:
    with pytest.raises(ParseError, match=said):
        parsed(ms.mortgage_pdf(change(ONE), older=older))


def test_a_loan_listed_twice_fails() -> None:
    with pytest.raises(ParseError, match="listed twice"):
        parsed(ms.mortgage_pdf(ONE, ONE))


def edited(old: str | None, *new: tuple[float, float, str]) -> bytes:
    """The statement with the pieces of one text taken out and others put in."""
    [page] = ReportFile("m.pdf", ms.mortgage_pdf()).pdf_pieces
    assert old is None or old in {p.text for p in page}
    return placed_pdf([[*((p.x, p.y, p.text) for p in page if p.text != old), *new]])


def height(label: str) -> float:
    [page] = ReportFile("m.pdf", ms.mortgage_pdf()).pdf_pieces
    return next(p.y for p in page if p.text == label)


@pytest.mark.parametrize(
    ("label", "said"),
    [
        ("שינויים כספיים", "doesn't read a number"),
        ("יתרת מענקים מותנים ו/או הלוואות עומדות", "doesn't read a number"),
    ],
)
def test_a_number_with_no_known_meaning_fails(label: str, said: str) -> None:
    with pytest.raises(ParseError, match=said):
        parsed(edited(None, (326, height(label), "120.00")))


def test_a_number_under_no_loan_fails() -> None:
    with pytest.raises(ParseError, match="under no loan") as e:
        parsed(edited(None, (60, height("ריבית"), "120.00")))
    assert e.value.location is not None


def test_a_balance_of_another_day_fails() -> None:
    with pytest.raises(ParseError, match="end of the payments' year"):
        parsed(edited("31.12.2031", (425, height("יתרה ליום"), "30.06.2031")))


def test_a_missing_year_fails() -> None:
    with pytest.raises(ParseError, match="year isn't there"):
        parsed(edited("2031"))


def test_a_missing_or_repeated_row_fails() -> None:
    with pytest.raises(ParseError, match=r"not found: interest"):
        parsed(edited("ריבית"))
    with pytest.raises(ParseError, match="there twice"):
        parsed(edited(None, (440, 30, "ריבית")))


@pytest.mark.parametrize(
    ("was", "now", "said"),
    [
        ("2,500.00", "2,501.00", "months don't add up"),
        ("11,940.50", "11,941.50", "parts don't add up"),
        ("582,000.00", "582,001.00", "balance isn't the sum"),
    ],
)
def test_each_total_is_checked(was: str, now: str, said: str) -> None:
    [page] = ReportFile("m.pdf", ms.mortgage_pdf(ONE)).pdf_pieces
    pieces = [(p.x, p.y, p.text) for p in page]
    at = next(n for n, p in enumerate(pieces) if p[2] == was)
    pieces[at] = (*pieces[at][:2], now)
    with pytest.raises(ParseError, match=said):
        parsed(placed_pdf([pieces]))


@pytest.mark.parametrize(("was", "balance"), [("2,500.00", "2,500.00"), ("59.50", "18,000.00")])
def test_a_negative_amount_fails(was: str, balance: str) -> None:
    """Also where the totals still add up: what a negative month or part means isn't known."""
    [page] = ReportFile("m.pdf", ms.mortgage_pdf(ONE)).pdf_pieces
    pieces = [(p.x, p.y, p.text) for p in page]
    at = next(n for n, p in enumerate(pieces) if p[2] == was)
    other = next(n for n, p in enumerate(pieces) if n != at and p[2] == balance)
    moved = D(was.replace(",", "")) + 100
    for n, change in ((at, -moved), (other, moved)):
        value = D(pieces[n][2].replace(",", "")) + change
        pieces[n] = (*pieces[n][:2], f"{value:,.2f}")
    with pytest.raises(ParseError, match="negative amount"):
        parsed(placed_pdf([pieces]))
