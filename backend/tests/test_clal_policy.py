"""Clal managers' insurance policies: the yearly report parser (eight columns, wrapped labels,
dates on the next line and reversed, a restated opening, the redemption-value row), the quarterly
report that is found but not read, detection against the pension parsers, and the import flow of
the policy's years. Synthetic PDFs only."""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.api.routes.portfolios import account_out
from tik.cli import _account_settings
from tik.config import Settings, get_settings
from tik.db.enums import (
    AccountKind,
    ImportStatus,
    Institution,
    PortfolioGroup,
    ReportCadence,
    TransactionType,
)
from tik.db.migrate import migrate
from tik.db.models import Account, Import, Portfolio, Transaction
from tik.db.seed import SEED_MAPPINGS
from tik.db.session import open_database
from tik.importers.base import ParseError, ParseResult, ReportFile, UnreadReportError
from tik.importers.clal import ClalQuarterly, ClalYearly, logical
from tik.importers.clal_policy import (
    ACCOUNT_NAME,
    VOCABULARY,
    ClalPolicyQuarterly,
    ClalPolicyYearly,
)
from tik.importers.detect import UnrecognizedFormatError, all_parsers, detect, parse_file
from tik.importers.mapping import MappingRule
from tik.importers.phoenix import RESTATED, PhoenixQuarterly, PhoenixYearly
from tik.ingest.assign import Decision, decide
from tik.ingest.staging import ImportService
from tik.reconcile.cadence import expected_cadence
from tik.reconcile.freshness import account_freshness
from tik.reconcile.health import account_health
from tik.reconcile.transfers import suggest_cash_pairs
from tik.reconcile.unreported import UNREPORTED_PARSER, derive_unreported

from .synthetic import make_synthetic as ms

RULES = [
    MappingRule(m.institution, m.raw_action, m.normalized_type, m.condition, m.description_regex)
    for m in SEED_MAPPINGS
]
TODAY = date(2026, 11, 1)
T = TransactionType
FEE = "דמי ניהול שניגבו בשנה זו"


def yearly(**kwargs: object) -> ReportFile:
    return ReportFile("policy.pdf", ms.policy_yearly_pdf(**kwargs))


def second_year() -> ReportFile:
    return ReportFile("policy-2024.pdf", ms._policy_second_year())


def third_year() -> ReportFile:
    return ReportFile("policy-2025.pdf", ms._policy_third_year())


def parse(file: ReportFile) -> ParseResult:
    return parse_file(file, RULES)


def damaged(mutate: Callable[[list[list[str]]], None], **kwargs: object) -> ReportFile:
    pages = ms.policy_yearly_pages(**kwargs)
    mutate(pages)
    return ReportFile("damaged.pdf", ms._pdf(pages))


def replace_in(pages: list[list[str]], old: str, new: str, page: int = 1, count: int = 1) -> None:
    """Replace `old` in the first `count` lines of a page holding it."""
    done = 0
    for i, line in enumerate(pages[page]):
        if old in line and done < count:
            pages[page][i] = line.replace(old, new, 1)
            done += 1
    assert done == count, f"{old!r} not found"


# --- the first year ---------------------------------------------------------------------------


def test_first_year() -> None:
    result = parse(yearly())
    assert (result.period_from, result.period_to) == (date(2023, 1, 1), date(2023, 12, 31))
    assert result.account_name == ACCOUNT_NAME and result.parser_version == "clal-policy-yearly-1"
    assert result.institution is Institution.CLAL and result.track_name == ms.POLICY_TRACK
    statement = result.statement
    assert statement is not None and not statement.rounded
    assert (statement.opening, statement.closing) == (D(0), D("79920.85"))
    deposits = [t for t in result.transactions if t.raw_action == ms.POLICY_DEPOSITS]
    assert [t.value_date for t in deposits] == [date(2023, m, 10) for m in range(3, 13)]
    assert {t.amount_ccy for t in deposits} == {D("1800.00")}  # the after-the-year row isn't here
    assert deposits[0].raw["salary_month"] == "02/2023"
    assert deposits[0].raw["parts"] == "400.00,0.00,700.00,600.00,0.00,0.00,100.00"
    assert all(t.type is T.CASH_DEPOSIT for t in deposits)
    assert not [t for t in result.transactions if t.type is T.UNKNOWN]


def test_the_payers_name_is_never_kept() -> None:
    result = parse(yearly())
    assert "חברה לדוגמה" not in str([(t.raw, t.raw_action) for t in result.transactions])


def test_fees_and_insurance_are_monthly_from_the_first_deposit() -> None:
    result = parse(yearly())
    fees = [t for t in result.transactions if t.raw_action == FEE]
    assert [t.value_date.month for t in fees] == list(range(3, 13))
    assert sum(t.amount_ccy for t in fees) == D("-260.00")
    # The wrapped labels are completed from the known ones; a cost keeps its first line.
    assert {t.type for t in fees} == {T.FEE_MGMT}
    costs = [t for t in result.transactions if t.type is T.INSURANCE]
    assert {t.raw_action for t in costs} == {ms.POLICY_COST_PAID, ms.POLICY_COST_SAVINGS}
    assert sum(t.amount_ccy for t in costs) == D("-120.00")
    paid = [t for t in costs if t.raw_action == ms.POLICY_COST_PAID]
    assert len(paid) == 20 and sum(t.amount_ccy for t in paid) == D("-100.00")


def test_the_gains_row_is_completed_and_dated_at_the_years_end() -> None:
    result = parse(yearly())
    (gains,) = [t for t in result.transactions if t.type is T.FUND_RETURN]
    assert gains.raw_action == ms.POLICY_GAINS and gains.value_date == date(2023, 12, 31)
    # The printed total is a cent over its parts; the closing's parts have no such cent.
    assert gains.amount_ccy == D("2300.85") and gains.raw["rounding"] == "-0.01"
    (warning,) = result.warnings
    assert warning.code == "rounding_booked"


def test_a_transfer_in_to_a_policy_that_opened_empty_comes_with_its_first_deposit() -> None:
    result = parse(yearly())
    (transfer,) = [t for t in result.transactions if t.raw_action == ms.POLICY_IN]
    assert (transfer.type, transfer.amount_ccy) == (T.CASH_DEPOSIT, D("60000.00"))
    assert transfer.value_date == date(2023, 3, 10)
    assert transfer.raw["date_basis"] == "first deposit"
    assert transfer.raw["date_within"] == "2023-01-01/2023-12-31"


def test_the_deposit_funded_column_and_the_savings_both_book_from_the_total() -> None:
    """The cover paid from the dedicated column and the one paid from the savings are both
    insurance rows at their total; the parts only check it."""
    result = parse(yearly())
    moved = sum((t.amount_ccy for t in result.transactions), D(0))
    assert result.statement is not None
    assert result.statement.opening + moved == result.statement.closing


def test_a_report_without_a_track_line_has_no_track() -> None:
    assert parse(yearly(track=None)).track_name is None


def test_a_zero_total_row_is_no_movement() -> None:
    moves = [*ms.POLICY_MOVES, ms.PolicyMove(ms.POLICY_COST_PAID, ms.POLICY_ZERO)]
    assert len(parse(yearly(moves=moves)).transactions) == 52


def test_an_unseen_label_stays_unknown() -> None:
    moves = [
        *ms.POLICY_MOVES,
        ms.PolicyMove("דמי משהו חדש", ms._policy_parts(-1, 0, 0, 0, 0, 0, 0)),
    ]
    result = parse(yearly(moves=moves))
    (unknown,) = [t for t in result.transactions if t.type is T.UNKNOWN]
    assert unknown.raw_action == "דמי משהו חדש" and unknown.date_range is not None


def test_a_label_completes_only_when_the_next_line_holds_its_rest() -> None:
    """A first line shared with a known label, followed by other words, is its own label."""

    def other(pages: list[list[str]]) -> None:
        row = next(i for i, line in enumerate(pages[1]) if ms._vis("ניהול שניגבו") in line)
        pages[1][row] = pages[1][row].replace(ms._vis(FEE + "*"), ms._vis("דמי ניהול"))
        pages[1].insert(row + 1, ms._vis("מהפקדה"))

    result = parse(damaged(other))
    unknown = [t for t in result.transactions if t.type is T.UNKNOWN]
    assert {t.raw_action for t in unknown} == {"דמי ניהול"}

    # The same first line with its real continuation is the known label.
    def real(pages: list[list[str]]) -> None:
        row = next(i for i, line in enumerate(pages[1]) if ms._vis("ניהול שניגבו") in line)
        pages[1][row] = pages[1][row].replace(ms._vis(FEE + "*"), ms._vis("דמי ניהול"))
        pages[1].insert(row + 1, ms._vis("שניגבו בשנה זו"))

    assert not [t for t in parse(damaged(real)).transactions if t.type is T.UNKNOWN]


def test_a_second_movements_table_fails() -> None:
    def twice(pages: list[list[str]]) -> None:
        pages[1].extend(pages[1][:3])

    with pytest.raises(ParseError, match="more than one policy"):
        parse(damaged(twice))


def test_a_row_after_the_closing_other_than_the_redemption_value_fails() -> None:
    def extra(pages: list[list[str]]) -> None:
        after = pages[1].index("3202.21.13") + 1
        pages[1].insert(after, ms._policy_amounts(ms.POLICY_ZERO) + " " + ms._vis(FEE))

    with pytest.raises(ParseError, match="a row after the closing balance"):
        parse(damaged(extra, redemption=False))


def test_a_positive_management_fee_fails() -> None:
    fee = ms.PolicyMove("דמי ניהול שניגבו בשנה זו*", ms._policy_parts(120, 0, 80, 60, 0, 0, 0))
    moves = [fee if "ניהול שניגבו" in m.label else m for m in ms.POLICY_MOVES]
    with pytest.raises(ParseError, match="unexpected sign for FEE_MGMT"):
        parse(yearly(moves=moves))


def test_the_fee_refund_is_a_negative_management_fee() -> None:
    refund = ms.PolicyMove(
        'החזר דמי ניהול בגין תשלום דמי סליקה ע"י המעסיק', ms._policy_parts(5, 0, 3, 2, 0, 0, 0)
    )
    result = parse(yearly(moves=[*ms.POLICY_MOVES, refund]))
    (row,) = [t for t in result.transactions if t.raw_action.startswith("החזר")]
    assert (row.type, row.amount_ccy, row.value_date) == (
        T.FEE_MGMT,
        D("10.00"),
        date(2023, 12, 31),
    )


# --- a transfer out, then a residual -----------------------------------------------------------


def test_a_transfer_out_that_closes_the_policy_at_zero() -> None:
    result = parse(second_year())
    assert result.statement is not None
    assert (result.statement.opening, result.statement.closing) == (D("79920.85"), D(0))
    (transfer,) = [t for t in result.transactions if t.raw_action == ms.POLICY_OUT]
    assert (transfer.type, transfer.amount_ccy) == (T.CASH_WITHDRAWAL, D("-81941.70"))
    assert (transfer.value_date, transfer.raw["date_basis"]) == (date(2024, 7, 1), "mid-period")
    assert [t.raw_action for t in result.transactions if "date_basis" in t.raw] == [ms.POLICY_OUT]
    assert len([t for t in result.transactions if t.raw_action == FEE]) == 12


def test_a_year_that_restates_its_opening_states_the_adjusted_one() -> None:
    result = parse(third_year())
    assert result.statement is not None
    # Opens at zero, the adjustment brings back 200.70: the statement opens there (staging books
    # the difference from the previous closing), and the adjustment row isn't a movement.
    assert (result.statement.opening, result.statement.closing) == (D("200.70"), D("192.70"))
    assert result.statement.printed_opening == 0
    first = parse(yearly()).statement
    assert first is not None and first.printed_opening is None
    assert RESTATED not in {t.raw_action for t in result.transactions}
    assert {t.type for t in result.transactions} == {T.FEE_MGMT, T.FUND_RETURN}
    assert not result.warnings


def test_the_adjustment_must_lead_to_the_adjusted_opening() -> None:
    def bump(pages: list[list[str]]) -> None:
        rows = [i for i, line in enumerate(pages[1]) if line.startswith("200.70 120.40")]
        assert len(rows) == 2  # the adjustment, then the adjusted opening
        pages[1][rows[1]] = pages[1][rows[1]].replace("200.70 120.40", "200.80 120.50", 1)

    with pytest.raises(ParseError, match="adjustments don't lead to the opening"):
        parse(damaged(bump, **third_year_arguments()))


def third_year_arguments() -> dict[str, object]:
    return {
        "year": 2025,
        "adjustment": ms._policy_parts("120.40", 0, "50.20", "30.10", 0, 0, 0),
        "moves": [ms.PolicyMove(ms.POLICY_LOSSES, ms._policy_parts(-3, 0, -2, -1, 0, 0, 0))],
        "deposits": [],
    }


def test_an_adjustment_after_the_movements_began_fails() -> None:
    def late(pages: list[list[str]]) -> None:
        deposits = next(i for i, line in enumerate(pages[1]) if ms._vis(ms.POLICY_DEPOSITS) in line)
        row = "0.00 0.00 0.00 0.00 0.00 0.00 0.00 0.00 " + ms._vis("התאמות ליתרת סגירה לשנה")
        pages[1][deposits + 1 : deposits + 1] = [row, ms._vis("קודמת")]

    with pytest.raises(ParseError, match="adjustment row after the movements"):
        parse(damaged(late))


# --- checks that fail loudly -------------------------------------------------------------------


def test_a_row_whose_parts_miss_its_total_fails() -> None:
    def bump(pages: list[list[str]]) -> None:
        replace_in(pages, "-260.00", "-261.00")

    with pytest.raises(ParseError, match="parts don't add up to the total") as e:
        parse(damaged(bump))
    assert e.value.gap is not None and e.value.gap.amount == D("1.00")


def test_a_column_that_doesnt_chain_fails() -> None:
    """A part and the total both move by the same amount: every row still adds up, but the
    column (and then the closing's) doesn't chain."""

    def shift(pages: list[list[str]]) -> None:
        replace_in(pages, "-60.00 -120.00", "-70.00 -130.00")  # no such text: guards the helper

    pages = ms.policy_yearly_pages()
    row = next(i for i, line in enumerate(pages[1]) if line.startswith("-260.00"))
    parts = pages[1][row].split(" ")[:8]
    parts[0], parts[1] = "-270.00", "-130.00"  # the fee's total and its first part, 10 more
    pages[1][row] = " ".join([*parts, *pages[1][row].split(" ")[8:]])
    with pytest.raises(ParseError, match="column 1 doesn't chain"):
        parse(ReportFile("damaged.pdf", ms._pdf(pages)))
    with pytest.raises(AssertionError):
        damaged(shift)


def test_the_redemption_value_must_be_the_closing() -> None:
    def bump(pages: list[list[str]]) -> None:
        last = max(i for i, line in enumerate(pages[1]) if "79,920.85" in line)
        off = list(ms.policy_yearly_closing())
        off[0] += D(1)  # a consistent row (its total follows its parts), one shekel away
        pages[1][last] = ms._policy_amounts(tuple(off)) + " " + ms._vis("יתרת החיסכון המצטבר")  # type: ignore[arg-type]

    with pytest.raises(ParseError, match="redemption value isn't the closing"):
        parse(damaged(bump))

    def broken(pages: list[list[str]]) -> None:  # a redemption row that doesn't add up
        last = max(i for i, line in enumerate(pages[1]) if "79,920.85" in line)
        pages[1][last] = pages[1][last].replace("79,920.85", "79,921.85")

    with pytest.raises(ParseError, match="parts don't add up"):
        parse(damaged(broken))


def test_the_redemption_row_is_not_a_second_closing() -> None:
    with_row, without = parse(yearly()), parse(yearly(redemption=False))
    assert with_row.statement == without.statement
    assert len(with_row.transactions) == len(without.transactions)


def test_a_balance_row_far_after_the_closing_is_another_tables() -> None:
    def later(pages: list[list[str]]) -> None:
        after = pages[1].index("3202.21.13") + 1  # the closing's date
        far = ms._policy_amounts(ms.POLICY_ZERO) + " " + ms._vis("יתרת החיסכון המצטבר")
        pages[1][after:after] = ["xx"] * 8 + [
            far
        ]  # lines of text, then a row that isn't the closing's

    assert parse(damaged(later, redemption=False)).statement == parse(yearly()).statement


def test_a_row_with_the_wrong_number_of_amounts_fails() -> None:
    def cut(pages: list[list[str]]) -> None:
        row = next(i for i, line in enumerate(pages[1]) if line.startswith("-260.00"))
        pages[1][row] = pages[1][row].split(" ", 1)[1]

    with pytest.raises(ParseError, match="expected 8 amounts, found 7"):
        parse(damaged(cut))


def test_a_table_row_in_reading_order_fails_instead_of_being_skipped() -> None:
    def flip(pages: list[list[str]]) -> None:
        row = next(i for i, line in enumerate(pages[1]) if line.startswith("-260.00"))
        label = pages[1][row]
        numbers = " ".join(label.split(" ")[:8])
        pages[1][row] = logical(label[len(numbers) + 1 :]) + " " + numbers  # label first

    with pytest.raises(ParseError, match="reading order"):
        parse(damaged(flip))


def test_a_row_before_the_opening_balance_fails() -> None:
    def early(pages: list[list[str]]) -> None:
        pages[1].insert(1, ms._policy_amounts(ms.POLICY_ZERO) + " " + ms._vis(FEE))

    with pytest.raises(ParseError, match="a row before the opening balance"):
        parse(damaged(early))


def test_a_report_without_balances_or_a_table_fails() -> None:
    def drop(pages: list[list[str]]) -> None:
        pages[1][:] = [line for line in pages[1] if ms._vis("יתרת") not in line]

    with pytest.raises(ParseError, match="a row before the opening balance"):
        parse(damaged(drop))

    def no_closing(pages: list[list[str]]) -> None:
        first = next(i for i, line in enumerate(pages[1]) if ms._vis("יתרת") in line)
        pages[1][first + 2 :] = [
            line
            for line in pages[1][first + 2 :]
            if ms._vis("יתרת") not in line and "%" not in line
        ]

    with pytest.raises(ParseError, match="opening and a closing"):
        parse(damaged(no_closing))

    def no_table(pages: list[list[str]]) -> None:
        pages[1][0] = "xx"

    with pytest.raises(ParseError, match="not found"):
        ClalPolicyYearly().parse(damaged(no_table))


def test_the_balance_dates_are_checked() -> None:
    def wrong_day(pages: list[list[str]]) -> None:
        replace_in(pages, "2202.21.13", "2202.21.03")  # the opening's date, 31.12.2022 -> 30th

    with pytest.raises(ParseError, match="year's last day"):
        parse(damaged(wrong_day))

    def stretch(pages: list[list[str]]) -> None:
        replace_in(pages, "2202.21.13", "1202.21.13")  # 31.12.2021: two years

    with pytest.raises(ParseError, match="isn't one year"):
        parse(damaged(stretch))

    def undated(pages: list[list[str]]) -> None:
        pages[1][:] = [line for line in pages[1] if line not in ("2202.21.13", "3202.21.13")]

    with pytest.raises(ParseError, match="isn't dated"):
        parse(damaged(undated))


def test_a_date_in_a_balance_rows_own_label_is_read() -> None:
    def inline(pages: list[list[str]]) -> None:
        for day in ("2202.21.13", "3202.21.13"):
            row = next(i for i, line in enumerate(pages[1]) if line == day)
            pages[1][row - 1] += " " + ms._vis(day[::-1])
            del pages[1][row]

    result = parse(damaged(inline))
    assert result.period_to == date(2023, 12, 31)


def test_a_date_in_reading_order_is_read_too() -> None:
    def reading(pages: list[list[str]]) -> None:
        pages[1][:] = ["31.12.2022" if line == "2202.21.13" else line for line in pages[1]]

    assert parse(damaged(reading)).period_from == date(2023, 1, 1)


def test_the_deposits_table_must_add_up() -> None:
    with pytest.raises(ParseError, match="deposits table doesn't add up"):
        parse(yearly(hide_deposits=1))


def test_a_deposit_row_whose_parts_miss_the_total_fails() -> None:
    def bump(pages: list[list[str]]) -> None:
        replace_in(pages, "1,800.00", "1,801.00", page=0)

    with pytest.raises(ParseError, match=r"deposit row .*parts don't add up"):
        parse(damaged(bump))


def test_a_deposit_outside_the_year_fails() -> None:
    def move(pages: list[list[str]]) -> None:
        replace_in(pages, ms._rev("10/03/23"), ms._rev("10/03/24"), page=0)

    with pytest.raises(ParseError, match="outside the report's year"):
        parse(damaged(move))


def test_a_report_without_its_deposits_table_fails_the_deposits_check() -> None:
    def drop(pages: list[list[str]]) -> None:
        pages[0][:] = [line for line in pages[0] if "פירוט הפקדות" not in logical(line)]

    with pytest.raises(ParseError, match="deposits table doesn't add up"):
        parse(damaged(drop))


def test_a_deposits_table_may_lack_its_total_row() -> None:
    def drop(pages: list[list[str]]) -> None:
        pages[0][:] = [
            line
            for line in pages[0]
            if not logical(line).startswith('סה"כ') and ms._rev("10/01/24") not in line
        ]

    assert len(parse(damaged(drop)).transactions) == 52


# --- detection --------------------------------------------------------------------------------


def test_detection_is_exclusive_in_both_directions() -> None:
    assert isinstance(detect(yearly()), ClalPolicyYearly)
    for file in (yearly(), second_year(), third_year()):
        scores = sorted(p.detect(file) for p in all_parsers())
        assert scores[-1] > 0 and scores[-2] == 0  # one parser claims it
        assert ClalYearly().detect(file) == ClalQuarterly().detect(file) == 0
        assert PhoenixYearly().detect(file) == PhoenixQuarterly().detect(file) == 0
        assert ClalPolicyQuarterly().detect(file) == 0
    pension = [
        ReportFile("a.pdf", ms.clal_yearly_pdf()),
        ReportFile("b.pdf", ms.clal_quarterly_pdf()),
        ReportFile("c.pdf", ms.phoenix_yearly_pdf()),
        ReportFile("d.pdf", ms.phoenix_current_pdf()),
        ReportFile("e.pdf", ms.phoenix_quarterly_pdf()),
    ]
    for file in pension:
        assert ClalPolicyYearly().detect(file) == ClalPolicyQuarterly().detect(file) == 0


def test_a_policy_title_in_reading_order_is_nobodys() -> None:
    pages = [[logical(line) for line in page] for page in ms.policy_yearly_pages()]
    file = ReportFile("reading.pdf", ms._pdf(pages))
    assert all(p.detect(file) == 0 for p in all_parsers())
    with pytest.raises(UnrecognizedFormatError):
        detect(file)


def test_a_title_without_the_movements_table_isnt_claimed() -> None:
    def rename(pages: list[list[str]]) -> None:
        pages[1][0] = ms._vis("תנועות אחרות")

    assert ClalPolicyYearly().detect(damaged(rename)) == 0


# --- the quarterly report ----------------------------------------------------------------------


def test_a_quarterly_report_is_found_and_says_to_upload_the_yearly_one() -> None:
    file = ReportFile("quarter.pdf", ms.policy_quarterly_pdf())
    assert isinstance(detect(file), ClalPolicyQuarterly)
    assert ClalPolicyYearly().detect(file) == ClalQuarterly().detect(file) == 0
    scores = sorted(p.detect(file) for p in all_parsers())
    assert scores[-1] > 0 and scores[-2] == 0
    with pytest.raises(UnreadReportError, match="isn't read yet") as e:
        parse(file)
    assert e.value.code == "policy_quarterly_not_read"


def test_a_pension_quarterly_report_isnt_the_policys() -> None:
    file = ReportFile("quarter.pdf", ms.clal_quarterly_pdf())
    assert ClalPolicyQuarterly().detect(file) == 0
    assert isinstance(detect(file), ClalQuarterly)


# --- diagnostics ------------------------------------------------------------------------------


def test_the_vocabulary_names_the_labels() -> None:
    assert "תנועות ויתרות כספים בפוליסה" in VOCABULARY
    assert logical("תנועות ויתרות כספים בפוליסה") in VOCABULARY  # as the PDF stores it
    assert not any(any(c.isdigit() for c in word) for word in VOCABULARY)


# --- import flow ------------------------------------------------------------------------------


@pytest.fixture
def settings() -> Settings:
    s = get_settings()
    migrate(s)
    return s


@pytest.fixture
def session(settings: Settings) -> Iterator[Session]:
    db = open_database(settings)
    with db.sessions() as s:
        yield s
    db.close()


@pytest.fixture
def portfolio(session: Session) -> Portfolio:
    o = Portfolio(name="Test Portfolio")
    session.add(o)
    session.flush()
    return o


def commit(svc: ImportService, file: ReportFile, account: Account | None = None) -> Account:
    imp = svc.stage(file)
    if account is not None:
        svc.update(imp.id, account_id=account.id)
    else:
        preview = svc.preview(imp.id)
        plan = decide(svc, imp.id, preview)
        if plan.decision is Decision.CREATE:
            account = svc.create_account(imp.id, preview.account_name or "Clal")
        else:
            assert plan.match is not None
            svc.update(imp.id, account_id=plan.match.account_id)
    svc.commit(imp.id)
    assert imp.account_id is not None
    stored = svc.session.get(Account, imp.account_id)
    assert stored is not None
    return stored


def balance(session: Session, account: Account) -> D:
    return sum(
        (t.amount_ccy for t in session.scalars(
            select(Transaction).where(Transaction.account_id == account.id)
        )),
        D(0),
    )  # fmt: skip


def test_an_account_from_a_policy_report(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = ImportService(session, settings, portfolio.id, today=TODAY)
    account = commit(svc, yearly())
    assert account.institution is Institution.CLAL and account.display_name == ACCOUNT_NAME
    assert account.account_kind is AccountKind.PENSION and account.base_currency == "ILS"
    assert account.group is PortfolioGroup.RETIREMENT
    assert balance(session, account) == D("79920.85")
    assert account_health(session, account).status == "ok"


def test_a_policy_expects_a_yearly_report(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Told from the reports it holds, with nothing stored: only the yearly one is read."""
    svc = ImportService(session, settings, portfolio.id, today=TODAY)
    account = commit(svc, yearly())
    assert account.report_cadence is None
    health = account_health(session, account)
    end = health.coverage.segments[-1].end
    assert (end.month, end.day) == (12, 31)
    due = date(end.year + 2, 4, 15)
    f = account_freshness(health, due)
    assert (f.cadence, f.due_through, f.due_by, f.stale) == (
        ReportCadence.YEARLY, date(end.year + 1, 12, 31), due, False)  # fmt: skip
    assert account_freshness(health, due + timedelta(days=1)).stale
    # Settings and the command line say the same as Data.
    listed = account_out(session, account)
    assert listed.cadence is ReportCadence.YEARLY and listed.cadence_is_default
    assert _account_settings(session, account).endswith("report yearly (detected)")

    account.report_cadence = ReportCadence.QUARTERLY  # the user's choice wins
    assert expected_cadence(session, account) is ReportCadence.QUARTERLY
    assert account_health(session, account).cadence is ReportCadence.QUARTERLY


def test_only_a_policys_reports_make_the_account_yearly(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = ImportService(session, settings, portfolio.id, today=TODAY)
    account = commit(svc, yearly())
    policy = session.scalars(select(Import).where(Import.account_id == account.id)).one()

    def another(version: str, status: ImportStatus) -> Import:
        imp = Import(portfolio_id=portfolio.id, account_id=account.id, parser_version=version,
                     institution=Institution.CLAL, report_kind=policy.report_kind, file_name="x",
                     file_sha256="0", raw_path="x", imported_at=policy.imported_at,
                     status=status)  # fmt: skip
        session.add(imp)
        session.flush()
        return imp

    # A manual file says nothing about the source, nor does a report that isn't committed.
    another("manual-1", ImportStatus.COMMITTED)
    pension = another("clal-quarterly-1", ImportStatus.STAGED)
    assert expected_cadence(session, account) is ReportCadence.YEARLY
    # A pension fund's report in the same account: its quarterly one can be added.
    pension.status = ImportStatus.COMMITTED
    session.flush()
    assert expected_cadence(session, account) is ReportCadence.QUARTERLY
    # With no official report left, the institution's.
    pension.status = policy.status = ImportStatus.DISCARDED
    session.flush()
    assert expected_cadence(session, account) is ReportCadence.QUARTERLY


def test_a_policy_with_a_year_tik_estimated_is_still_yearly(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """A skipped year is filled by an import of tik's own, which is no report."""
    svc = ImportService(session, settings, portfolio.id, today=TODAY)
    account = commit(svc, yearly())
    commit(svc, third_year(), account)
    derive_unreported(session, portfolio.id)
    versions = session.scalars(
        select(Import.parser_version).where(Import.account_id == account.id)
    ).all()
    assert UNREPORTED_PARSER in versions
    assert expected_cadence(session, account) is ReportCadence.YEARLY


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
def test_the_three_years_end_at_the_right_balance_in_any_order(
    session: Session, settings: Settings, portfolio: Portfolio, order: tuple[int, ...]
) -> None:
    """Each file finds its account through `decide()`, as the real flow does."""
    files = [yearly(), second_year(), third_year()]
    svc = ImportService(session, settings, portfolio.id, today=TODAY)
    for n in order:
        account = commit(svc, files[n])
    accounts = session.scalars(select(Account)).all()
    assert [a.id for a in accounts] == [account.id]  # one policy, one account
    # The first year's rows, the transfer out that empties the policy, and the adjustment that
    # brings 200.70 back, then the last year's return and fee: the closing of the last report.
    assert balance(session, account) == D("192.70")
    (restated,) = session.scalars(select(Transaction).where(Transaction.raw_action == RESTATED))
    assert (restated.value_date, restated.type) == (date(2025, 1, 1), T.CASH_DEPOSIT)
    assert restated.amount_ccy == D("200.70")
    health = account_health(session, account)
    assert health.status == "ok", health.messages


def test_the_transfer_out_is_not_paired_on_its_own(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """The transfer out stays a normal transfer out that Data suggests under the existing rule
    (a single side here, so nothing to pair); the restated row is no transfer."""
    svc = ImportService(session, settings, portfolio.id, today=TODAY)
    account = commit(svc, yearly())
    commit(svc, second_year(), account)
    commit(svc, third_year(), account)
    (out,) = [
        t
        for t in session.scalars(select(Transaction).where(Transaction.account_id == account.id))
        if t.type is T.CASH_WITHDRAWAL
    ]
    assert out.raw_json["date_basis"] == "mid-period"
    assert suggest_cash_pairs(session, portfolio.id) == []
