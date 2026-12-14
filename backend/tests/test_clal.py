"""Clal pension funds: the PDF parsers (text in visual order, rounding, the fee refund), the import
flow, and the transfer between a Clal and a Phoenix fund that both report only their year.
Synthetic PDFs only."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.costs import Costs, _charge
from tik.analytics.market import Market
from tik.config import Settings, get_settings
from tik.db.enums import (
    AccountKind,
    Institution,
    PortfolioGroup,
    ReportCadence,
    TransactionType,
)
from tik.db.migrate import migrate
from tik.db.models import Account, Portfolio, Transaction
from tik.db.seed import SEED_MAPPINGS
from tik.db.session import open_database
from tik.importers.base import ParseError, ParseResult, ReportFile
from tik.importers.clal import ClalQuarterly, ClalYearly, logical
from tik.importers.detect import all_parsers, detect, parse_file
from tik.importers.mapping import MappingRule
from tik.importers.phoenix import RESTATED, PhoenixQuarterly, PhoenixYearly
from tik.ingest.assign import Decision, decide
from tik.ingest.staging import ImportError_, ImportService
from tik.reconcile.health import account_health
from tik.reconcile.transfers import suggest_cash_pairs

from .synthetic import make_synthetic as ms

RULES = [
    MappingRule(m.institution, m.raw_action, m.normalized_type, m.condition, m.description_regex)
    for m in SEED_MAPPINGS
]
TODAY = date(2026, 11, 1)
T = TransactionType
IN = "כספים שהעברת לחשבון"
OUT = "כספים שהעברת מהחשבון"
TITLE = "דוח שנתי מפורט לעמיתים בקרן פנסיה חדשה"


def yearly(**kwargs: object) -> ReportFile:
    return ReportFile("yearly.pdf", ms.clal_yearly_pdf(**kwargs))


def quarterly(**kwargs: object) -> ReportFile:
    return ReportFile("quarterly.pdf", ms.clal_quarterly_pdf(**kwargs))


def parse(file: ReportFile) -> ParseResult:
    return parse_file(file, RULES)


def damaged(mutate: Callable[[list[list[str]]], None], **kwargs: object) -> ReportFile:
    pages = ms.clal_yearly_pages(**kwargs)
    mutate(pages)
    return ReportFile("damaged.pdf", ms._pdf(pages))


# --- parsing ----------------------------------------------------------------------------------


def test_the_text_is_in_visual_order_and_logical_turns_it_back() -> None:
    lines = ReportFile("y.pdf", ms.clal_yearly_pdf()).pdf_lines
    assert not any(TITLE in line for line in lines)  # as stored: words and letters reversed
    assert TITLE in [logical(line) for line in lines]
    quarter = "הרבעון השלישי 2021"
    assert ms._vis(quarter).startswith("1202 ")  # the year's digits come out reversed too
    assert logical(ms._vis(quarter)) == quarter


def test_yearly_report() -> None:
    result = parse(yearly())
    assert (result.period_from, result.period_to) == (date(2023, 1, 1), date(2023, 12, 31))
    assert result.account_name == ms.CLAL_FUND and result.parser_version == "clal-yearly-1"
    assert result.institution is Institution.CLAL
    statement = result.statement
    assert statement is not None and not statement.rounded
    assert (statement.opening, statement.closing) == (D(0), D("94868.85"))
    deposits = [t for t in result.transactions if t.raw_action == "הפקדות כספים לחשבון"]
    assert [t.value_date for t in deposits] == [date(2023, m, 12) for m in range(3, 13)]
    assert {t.amount_ccy for t in deposits} == {D("3125.00")}  # the after-the-year row isn't here
    assert deposits[0].raw["salary_month"] == "02/2023" and deposits[0].raw["salary"] == "15000.00"
    assert (deposits[0].raw["member"], deposits[0].raw["severance"]) == ("900.00", "1250.00")
    # Fees and insurance: monthly from the month of the first deposit, to the cent in all.
    fees = [t for t in result.transactions if t.raw_action == "דמי ניהול שנגבו בשנה זו"]
    assert [t.value_date.month for t in fees] == list(range(3, 13))
    assert sum(t.amount_ccy for t in fees) == D("-410.00")
    survivors = [t for t in result.transactions if t.raw_action == "עלות הביטוח לשארים"]
    assert all(t.type is T.INSURANCE for t in survivors)
    assert sum(t.amount_ccy for t in survivors) == D("-70.00")
    # Gains and the actuarial adjustment at the year's end.
    returns = [t for t in result.transactions if t.type is T.FUND_RETURN]
    assert {t.value_date for t in returns} == {date(2023, 12, 31)}
    assert not [t for t in result.transactions if t.type is T.UNKNOWN]


def test_the_fee_refund_is_a_negative_management_fee_at_the_years_end() -> None:
    result = parse(yearly())
    (refund,) = [t for t in result.transactions if t.raw_action == ms.CLAL_FEE_REFUND]
    assert (refund.type, refund.amount_ccy) == (T.FEE_MGMT, D("22.00"))
    assert refund.value_date == date(2023, 12, 31) and refund.date_range is None
    assert "date_basis" not in refund.raw  # not an estimate: the report says it was for the year
    fees = [t for t in result.transactions if t.type is T.FEE_MGMT]
    assert sum(t.amount_ccy for t in fees) == D("-388.00")


def test_a_positive_management_fee_other_than_the_refund_fails() -> None:
    fee = ms.ClalMove("דמי ניהול שנגבו בשנה זו*", (D("150.00"), D("200.00"), D("60.00")))
    moves = [fee if "ניהול שנגבו" in m.label else m for m in ms.CLAL_MOVES]
    with pytest.raises(ParseError, match="unexpected sign for FEE_MGMT"):
        parse(yearly(moves=moves))


def test_rounding_is_booked_into_the_gains_with_a_warning() -> None:
    result = parse(yearly())
    (warning,) = result.warnings
    assert (warning.code, warning.params["amount"]) == ("rounding_booked", "-0.01")
    gains = next(t for t in result.transactions if t.raw_action.startswith("רווחים"))
    # The printed total is a cent over its parts' 4,300.85; the closing's parts have no such cent.
    assert (gains.amount_ccy, gains.raw["rounding"]) == (D("4300.85"), "-0.01")
    # The closing total's own cent makes the chain exact: nothing to book.
    exact = parse(yearly(closing_off=D("0.01")))
    assert not exact.warnings
    assert next(t for t in exact.transactions if t.raw_action.startswith("רווחים")).amount_ccy == (
        D("4300.86")
    )


def test_a_row_whose_total_misses_its_parts_by_more_than_two_agorot_fails() -> None:
    with pytest.raises(ParseError, match="three parts and their total"):
        parse(yearly(closing_off=D("0.03")))


def test_a_chain_that_misses_by_more_than_two_agorot_fails() -> None:
    gains = ms.CLAL_MOVES[1]
    moves = [ms.ClalMove(m.label, m.parts, D("0.02")) if m is gains else m for m in ms.CLAL_MOVES]
    moves += [ms.ClalMove("רווחים בניכוי הוצאות ניהול השקעות", gains.parts, D("0.02"))] * 2
    with pytest.raises(ParseError, match="movements don't add up"):
        parse(yearly(moves=moves))


def test_a_transfer_in_to_a_fund_that_opened_empty_comes_with_its_first_deposit() -> None:
    result = parse(yearly())
    (transfer,) = [t for t in result.transactions if t.raw_action == IN]
    assert (transfer.type, transfer.amount_ccy) == (T.CASH_DEPOSIT, D("60000.00"))
    assert transfer.value_date == date(2023, 3, 12)
    assert transfer.raw["date_basis"] == "first deposit"
    assert transfer.raw["date_within"] == "2023-01-01/2023-12-31"


def test_a_transfer_out_that_closes_the_fund_at_zero() -> None:
    opening = ms.clal_yearly_closing()
    result = parse(yearly(year=2024, opening=opening, moves=ms.CLAL_MOVES[1:], close_out=True))
    assert result.statement is not None
    assert (result.statement.opening, result.statement.closing) == (D("94868.85"), D(0))
    (transfer,) = [t for t in result.transactions if t.raw_action == OUT]
    assert (transfer.type, transfer.raw["date_basis"]) == (T.CASH_WITHDRAWAL, "mid-period")
    assert transfer.amount_ccy < 0
    # The fund's deposits run to December and the transfer takes everything, so the middle of the
    # year can't pay it: it waits for the last deposit that funds it.
    assert transfer.value_date == date(2024, 12, 12)


def test_a_transfer_out_the_opening_can_pay_stays_in_the_middle_of_the_year() -> None:
    result = parse(yearly(year=2024, opening=ms.clal_yearly_closing(), deposits=[], close_out=True))
    (transfer,) = [t for t in result.transactions if t.raw_action == OUT]
    assert transfer.value_date == date(2024, 7, 1)


def test_the_balance_rows_are_dated_the_day_before_the_year_and_its_end() -> None:
    def shift(pages: list[list[str]]) -> None:
        # The opening row's date, 31.12.2022 as the PDF stores it, becomes the 30th.
        pages[1] = [line.replace("2202.21.13", "2202.21.03") for line in pages[1]]

    with pytest.raises(ParseError, match="balance row isn't dated"):
        parse(damaged(shift))


def test_the_deposits_table_must_add_up() -> None:
    with pytest.raises(ParseError, match="deposits table doesn't add up"):
        parse(yearly(hide_deposits=1))


def test_a_deposit_row_whose_parts_miss_the_total_fails() -> None:
    def bump(pages: list[list[str]]) -> None:
        row = next(i for i, line in enumerate(pages[0]) if line.startswith("3,125.00 1,250.00"))
        pages[0][row] = pages[0][row].replace("3,125.00", "3,126.00", 1)

    with pytest.raises(ParseError, match="parts don't add up"):
        parse(damaged(bump))


def test_a_deposit_outside_the_year_fails() -> None:
    def move(pages: list[list[str]]) -> None:
        pages[0] = [line.replace("12/03/2023", "12/03/2024") for line in pages[0]]

    with pytest.raises(ParseError, match="outside the report's year"):
        parse(damaged(move))


def test_a_period_across_two_years_fails() -> None:
    def stretch(pages: list[list[str]]) -> None:
        # 01.01.2023 as the PDF stores it, becomes the start of 2022.
        pages[0] = [line.replace("3202.10.10", "2202.10.10") for line in pages[0]]

    with pytest.raises(ParseError, match="isn't one year"):
        parse(damaged(stretch))


def test_a_report_without_its_deposits_table_fails_the_deposits_check() -> None:
    def drop(pages: list[list[str]]) -> None:
        pages[0] = [line for line in pages[0] if "הפקדות כספים בקרן" not in logical(line)]

    with pytest.raises(ParseError, match="deposits table doesn't add up"):
        parse(damaged(drop))


def test_a_deposits_table_may_lack_its_total_row() -> None:
    def drop(pages: list[list[str]]) -> None:
        pages[0] = [
            line
            for line in pages[0]
            if not logical(line).startswith('סה"כ')
            and "2024" not in line  # the total, the late one
        ]

    assert len(parse(damaged(drop)).transactions) == 44


def test_an_adjustment_to_the_previous_year_isnt_supported_yet() -> None:
    def adjust(pages: list[list[str]]) -> None:
        pages[1].insert(4, "0.00 0.00 0.00 0.00 " + ms._vis("התאמות ליתרת סגירה לשנה קודמת"))

    with pytest.raises(ParseError, match="adjustment"):
        parse(damaged(adjust))


def test_a_row_that_isnt_four_amounts_fails() -> None:
    def cut(pages: list[list[str]]) -> None:
        pages[1][3] = pages[1][3].split(" ", 1)[1]  # the deposits row loses its total

    with pytest.raises(ParseError, match="three parts and their total"):
        parse(damaged(cut))


@pytest.mark.parametrize(
    ("message", "needle"),
    [
        ("opening and a closing", "יתרת"),  # no balance rows
        ("period was not found", "לתקופה"),
        ("section", "תנועות ויתרות"),
        ("fund name not found", "מקיפה"),
    ],
)
def test_a_damaged_yearly_report_fails(message: str, needle: str) -> None:
    flipped = ms._vis(needle)

    def cut(pages: list[list[str]]) -> None:
        for page in pages:
            page[:] = [line.replace(flipped, "xx") for line in page]

    with pytest.raises(ParseError, match=message):
        parse(damaged(cut))


def test_an_unseen_label_stays_unknown() -> None:
    moves = [*ms.CLAL_MOVES, ms.ClalMove("דמי משהו חדש", (D("-1.00"), D("0.00"), D("0.00")))]
    result = parse(yearly(moves=moves))
    (unknown,) = [t for t in result.transactions if t.type is T.UNKNOWN]
    assert unknown.raw_action == "דמי משהו חדש" and unknown.date_range is not None


def test_only_the_rows_the_report_gives_a_period_for_are_estimated() -> None:
    opening = ms.clal_yearly_closing()
    result = parse(yearly(year=2024, opening=opening, moves=ms.CLAL_MOVES[1:], close_out=True))
    assert [t.raw_action for t in result.transactions if "date_basis" in t.raw] == [OUT]


def test_quarterly_report() -> None:
    result = parse(quarterly())
    assert (result.period_from, result.period_to) == (date(2023, 1, 1), date(2023, 9, 30))
    assert result.account_name == ms.CLAL_FUND and result.parser_version == "clal-quarterly-1"
    statement = result.statement
    assert statement is not None and statement.rounded
    assert (statement.opening, statement.closing) == (D(0), D(23366))
    deposits = [t for t in result.transactions if t.raw_action == "כספים שהופקדו לקרן"]
    assert [t.value_date for t in deposits] == [date(2023, m, 12) for m in range(3, 10)]
    assert {t.amount_ccy for t in deposits} == {D(3125)}
    assert deposits[0].raw["salary_month"] == "02/2023"
    assert (deposits[0].raw["member"], deposits[0].raw["employer"]) == ("900", "975")
    fees = [t for t in result.transactions if t.type is T.FEE_MGMT]
    assert [t.value_date.month for t in fees] == list(range(3, 10))
    assert sum(t.amount_ccy for t in fees) == D(-300)
    assert sum(t.amount_ccy for t in result.transactions if t.type is T.INSURANCE) == D(-210)
    (gains,) = [t for t in result.transactions if t.type is T.FUND_RETURN]
    assert (gains.amount_ccy, gains.value_date) == (D(2001), date(2023, 9, 30))  # + the shekel
    (warning,) = result.warnings
    assert warning.code == "rounding_booked"


@pytest.mark.parametrize("quarter", [1, 2, 3, 4])
def test_quarters_end_on_their_last_day(quarter: int) -> None:
    result = parse(quarterly(quarter=quarter, year=2022, months=range(2, 3)))
    assert result.period_to == date(2022, quarter * 3, 31 if quarter in (1, 4) else 30)


def test_a_losing_quarter_and_an_actuarial_adjustment() -> None:
    moves = [
        ("הפסדים בניכוי הוצאות ניהול השקעות", D(-500)),
        ("עדכון יתרת הכספים בגין הפעלת מנגנון איזון אקטוארי", D(40)),
    ]
    result = parse(quarterly(moves=moves, rounding=D(0)))
    assert [t.raw_action for t in result.transactions if t.type is T.FUND_RETURN] == [
        moves[0][0],
        moves[1][0],
    ]
    assert sum(t.amount_ccy for t in result.transactions if t.type is T.FUND_RETURN) == D(-460)
    assert not result.warnings


def test_a_quarterly_row_of_zero_is_no_movement() -> None:
    moves = [*ms.CLAL_QUARTER_MOVES, ("עלות ביטוח לשארים", D(0))]
    assert len(parse(quarterly(moves=moves)).transactions) == 29


def test_a_quarterly_report_without_the_fund_name_fails() -> None:
    pages = ms.clal_quarterly_pages()
    pages = [[line.replace(ms._vis("כלל פנסיה"), ms._vis("פלונית פנסיה")) for line in pages[0]]]
    with pytest.raises(ParseError, match="fund name not found"):
        ClalQuarterly().parse(ReportFile("q.pdf", ms._pdf(pages)))


def test_quarterly_deposit_parts_are_rounded_so_they_may_miss_by_a_shekel() -> None:
    def round_up(pages: list[list[str]]) -> None:
        pages[0] = [
            line.replace("3,125 1,250 975 900", "3,125 1,251 975 900", 1) for line in pages[0]
        ]

    pages = ms.clal_quarterly_pages()
    round_up(pages)
    assert len(parse(ReportFile("q.pdf", ms._pdf(pages))).transactions) == 29
    pages = ms.clal_quarterly_pages()
    pages[0] = [line.replace("3,125 1,250 975 900", "3,125 1,252 975 900") for line in pages[0]]
    with pytest.raises(ParseError, match="parts don't add up"):
        parse(ReportFile("q.pdf", ms._pdf(pages)))


@pytest.mark.parametrize(
    ("message", "mutate"),
    [
        ("quarter was not found", lambda line: line.replace(ms._vis("הרבעון"), "xx")),
        ("year was not found", lambda line: line.replace(ms._vis("2023"), "xx")),
        ("start of the year", lambda line: line.replace(ms._vis("בתחילת השנה"), "xx")),
        ("quarter's end", lambda line: line.replace(ms._vis("בסוף הרבעון"), "xx")),
        ("don't add up to the deposits total", lambda line: line.replace("21,875 ", "21,876 ")),
        ("don't add up to the change", lambda line: line.replace("23,366", "23,396")),
    ],
)
def test_a_damaged_quarterly_report_fails(message: str, mutate: Callable[[str], str]) -> None:
    pages = ms.clal_quarterly_pages()
    pages[0] = [mutate(line) for line in pages[0]]
    with pytest.raises(ParseError, match=message):
        parse(ReportFile("q.pdf", ms._pdf(pages)))


def test_a_deposit_outside_the_quarter_fails() -> None:
    pages = ms.clal_quarterly_pages()
    pages[0] = [line.replace("12/09/2023", "12/10/2023") for line in pages[0]]
    with pytest.raises(ParseError, match="outside the report's period"):
        parse(ReportFile("q.pdf", ms._pdf(pages)))


# --- detection --------------------------------------------------------------------------------


def test_detection_is_exclusive() -> None:
    assert isinstance(detect(yearly()), ClalYearly)
    assert isinstance(detect(quarterly()), ClalQuarterly)
    phoenix = [
        ReportFile("a.pdf", ms.phoenix_yearly_pdf()),
        ReportFile("b.pdf", ms.phoenix_current_pdf()),
        ReportFile("c.pdf", ms.phoenix_quarterly_pdf()),
    ]
    for file in phoenix:
        assert ClalYearly().detect(file) == ClalQuarterly().detect(file) == 0
    for file in (yearly(), quarterly()):
        assert PhoenixYearly().detect(file) == PhoenixQuarterly().detect(file) == 0
        scores = sorted(p.detect(file) for p in all_parsers())
        assert scores[-1] > 0 and scores[-2] == 0  # one parser claims it


def test_a_clal_report_already_in_reading_order_is_nobodys() -> None:
    """Detection needs the visual order: a Clal title in reading order (a different PDF
    writer) isn't read as Phoenix's report either."""
    pages = ms.clal_yearly_pages()
    pages = [[logical(line) for line in page] for page in pages]
    file = ReportFile("reading.pdf", ms._pdf(pages))
    assert ClalYearly().detect(file) == 0
    assert PhoenixYearly().detect(file) == 0  # the fund's name keeps it out
    pages = ms.clal_quarterly_pages()
    file = ReportFile("reading.pdf", ms._pdf([[logical(line) for line in pages[0]]]))
    assert ClalQuarterly().detect(file) == 0


def test_a_title_without_the_fund_name_isnt_clal() -> None:
    pages = ms.clal_yearly_pages()
    pages = [
        [line.replace(ms._vis("כלל פנסיה"), ms._vis("פלונית פנסיה")) for line in p] for p in pages
    ]
    assert ClalYearly().detect(ReportFile("x.pdf", ms._pdf(pages))) == 0


def test_the_institution() -> None:
    assert Institution.CLAL.is_pension and Institution.PHOENIX.is_pension
    assert not Institution.SPARK.is_pension
    assert Institution.CLAL.default_cadence is ReportCadence.QUARTERLY


# --- costs ------------------------------------------------------------------------------------


def test_the_fee_refund_lowers_the_costs(session: Session) -> None:
    costs = Costs(date(2023, 1, 1), date(2023, 12, 31))
    market = Market(session, 1)
    fee = Transaction(type=T.FEE_MGMT, amount_ccy=D("-100"), currency="ILS", value_date=TODAY)
    refund = Transaction(type=T.FEE_MGMT, amount_ccy=D("22"), currency="ILS", value_date=TODAY)
    for row in (fee, refund):
        row.commission = row.custody_fee = D(0)
        _charge(costs, row, market, "ILS", False)
    assert costs.account_fees == D("78")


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


def service(session: Session, settings: Settings, portfolio: Portfolio) -> ImportService:
    return ImportService(session, settings, portfolio.id, today=TODAY)


def commit(svc: ImportService, file: ReportFile, account: Account | None = None) -> Account:
    """Import a file into the account it matches, else into a new one named after the fund."""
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


def test_an_account_from_a_clal_report(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly())
    assert account.institution is Institution.CLAL and account.display_name == ms.CLAL_FUND
    assert account.account_kind is AccountKind.PENSION and account.base_currency == "ILS"
    assert account.group is PortfolioGroup.RETIREMENT
    assert account.cash_model.value == "inside"
    assert account.report_cadence is None and account.institution.default_cadence.value == (
        "quarterly"
    )
    health = account_health(session, account)
    assert health.status == "ok", health.messages


def test_the_kind_follows_the_institution(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(yearly())
    with pytest.raises(ImportError_, match="a pension account comes from a pension fund"):
        svc.create_account(imp.id, "x", AccountKind.GEMEL)


def test_the_reports_chain_and_the_yearly_one_replaces_the_quarter(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    account = commit(svc, quarterly())
    assert [t.raw_action for t in session.scalars(select(Transaction)) if t.raw_action == IN] == []
    # The year's report covers the quarter's period: it replaces the quarter's rows.
    commit(svc, yearly(), account)
    rows = session.scalars(select(Transaction).where(Transaction.account_id == account.id)).all()
    assert len(rows) == 44
    # 2024 starts where 2023 ended.
    commit(
        svc, yearly(year=2024, opening=ms.clal_yearly_closing(), moves=ms.CLAL_MOVES[1:]), account
    )
    health = account_health(session, account)
    assert health.status == "ok", health.messages


def test_a_restated_opening_matches_the_fund_by_its_name(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """A quarter that starts ₪200 below the previous year's closing: the fund restated it (as a
    Phoenix fund may), found by Clal's fund name and booked as money out."""
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly())
    closing = ms.clal_yearly_closing()
    opening = (sum(closing) - D(200)).quantize(D(1))
    imp = svc.stage(quarterly(year=2024, quarter=1, opening=opening, months=range(2, 3)))
    preview = svc.preview(imp.id)
    assert [(m.method, m.confident) for m in preview.matches] == [("fund", True)]
    plan = decide(svc, imp.id, preview)
    assert plan.decision is Decision.CONFIRM and plan.match is not None
    assert plan.match.account_id == account.id
    svc.update(imp.id, account_id=account.id)
    svc.commit(imp.id)
    (restated,) = session.scalars(select(Transaction).where(Transaction.raw_action == RESTATED))
    assert (restated.value_date, restated.type) == (date(2024, 1, 1), T.CASH_WITHDRAWAL)
    # The year closed at 94,868.85 and the quarter opens at 94,669 (whole shekels): ₪199.85 less.
    assert restated.amount_ccy == D("-199.85")


SECOND_FUND = "כלל פנסיה משלימה"


def _second_fund(**kwargs: object) -> ReportFile:
    """A yearly report of Clal's other fund: the same pages, naming its type."""
    pages = ms.clal_yearly_pages(**kwargs)
    # The lines are in visual order: the type's letters are reversed.
    renamed = [[line.replace("מקיפה"[::-1], "משלימה"[::-1]) for line in page] for page in pages]
    return ReportFile("second.pdf", ms._pdf(renamed))


@pytest.mark.parametrize("second_fund_first", [False, True])
def test_a_second_funds_first_report_asks_which_account(
    session: Session, settings: Settings, portfolio: Portfolio, second_fund_first: bool
) -> None:
    """As for Phoenix: tik asks whose the second fund's first report is, then finds each fund's
    account by its balances."""
    svc = service(session, settings, portfolio)
    first = commit(svc, yearly()).id
    opening = (D("5000.00"), D("6000.00"), D("7000.00"))
    imp = svc.stage(_second_fund(opening=opening))
    preview = svc.preview(imp.id)
    assert preview.account_name == SECOND_FUND
    assert preview.matches == []
    plan = decide(svc, imp.id, preview)
    assert (plan.decision, plan.match) == (Decision.CHOOSE, None)
    assert [a.id for a in plan.candidates] == [first]
    assert imp.account_id is None  # nothing was chosen or made for the user
    assert [a.id for a in session.scalars(select(Account))] == [first]
    second = svc.create_account(imp.id, SECOND_FUND).id
    svc.commit(imp.id)

    moves = ms.CLAL_MOVES[1:]
    later = [
        (first, yearly(year=2024, opening=ms.clal_yearly_closing(), moves=moves)),
        (
            second,
            _second_fund(year=2024, opening=ms.clal_yearly_closing(opening=opening), moves=moves),
        ),
    ]
    for account_id, file in reversed(later) if second_fund_first else later:
        imp = svc.stage(file)
        preview = svc.preview(imp.id)
        plan = decide(svc, imp.id, preview)
        assert plan.decision is Decision.ASSIGN and plan.match is not None
        assert (plan.match.method, plan.match.account_id) == ("balances", account_id)
        svc.update(imp.id, account_id=account_id)
        svc.commit(imp.id)
    for account in session.scalars(select(Account)):
        health = account_health(session, account)
        assert health.status == "ok", health.messages


# --- both sides estimated ---------------------------------------------------------------------


def _clal_out() -> ReportFile:
    """2024 of the 2023 fund, with no deposits (so its opening pays the transfer whenever it is
    dated): everything moves out."""
    return yearly(
        year=2024,
        opening=ms.clal_yearly_closing(),
        moves=ms.CLAL_MOVES[1:],
        deposits=[],
        close_out=True,
    )


def _phoenix_in() -> ReportFile:
    """A Phoenix fund that opened its 2024 empty, with the money Clal's fund moved out (the same
    amount, in its three parts) as its transfer in."""
    result = parse(_clal_out())
    (out,) = [t for t in result.transactions if t.raw_action == OUT]
    parts = (-out.amount_ccy, D("0.00"), D("0.00"))  # one part carries the whole amount
    moves = [ms.PhxMove(IN, parts), *ms.PHX_MOVES[1:]]
    return ReportFile("phoenix.pdf", ms.phoenix_yearly_pdf(moves=moves, opening=(D(0), D(0), D(0))))


def _clal_account(session: Session) -> Account:
    return session.scalars(select(Account).where(Account.institution == Institution.CLAL)).one()


def _rows(session: Session, action: str) -> Transaction:
    row = session.scalar(
        select(Transaction).where(Transaction.raw_action == action).order_by(Transaction.id)
    )
    assert row is not None
    return row


@pytest.mark.parametrize("clal_first", [True, False])
def test_two_estimated_sides_of_a_move_take_the_first_deposit_date(
    session: Session, settings: Settings, portfolio: Portfolio, clal_first: bool
) -> None:
    svc = service(session, settings, portfolio)
    commit(svc, yearly())  # 2023: the opening the 2024 report continues
    clal = _clal_account(session)
    steps = [(_clal_out(), clal), (_phoenix_in(), None)]
    for file, account in steps if clal_first else steps[::-1]:
        commit(svc, file, account)
    clal_row = session.scalar(select(Transaction).where(Transaction.raw_action == OUT))
    phoenix_row = session.scalar(
        select(Transaction)
        .join(Account)
        .where(Account.institution == Institution.PHOENIX, Transaction.raw_action == IN)
    )
    assert clal_row is not None and phoenix_row is not None
    # The Phoenix fund's first deposit; its own row stays on its own estimate.
    assert phoenix_row.raw_json["date_basis"] == "first deposit"
    assert phoenix_row.value_date == date(2024, 1, 10)
    assert clal_row.value_date == date(2024, 1, 10)
    assert clal_row.raw_json["date_basis"] == "matched"
    assert clal_row.raw_json["date_matched_row"] == str(phoenix_row.id)
    assert clal_row.raw_json["estimated_date"] == "2024-07-01"
    # Both are dated, in time, so the move is suggested as a transfer between the accounts.
    (pair,) = suggest_cash_pairs(session, portfolio.id)
    assert (pair.out_id, pair.in_id) == (clal_row.id, phoenix_row.id)


def test_two_mid_period_sides_stay_on_their_estimates(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Neither date is anchored on a real deposit: nothing to take."""
    svc = service(session, settings, portfolio)
    commit(svc, yearly())
    clal = commit(svc, _clal_out(), _clal_account(session))
    result = parse(_clal_out())
    (out,) = [t for t in result.transactions if t.raw_action == OUT]
    moves = [ms.PhxMove(IN, (-out.amount_ccy, D("0.00"), D("0.00"))), *ms.PHX_MOVES[1:]]
    phoenix = ReportFile("p.pdf", ms.phoenix_yearly_pdf(moves=moves))  # opens with a balance
    other = commit(svc, phoenix)
    assert other.id != clal.id
    assert _rows(session, OUT).raw_json["date_basis"] == "mid-period"
    phoenix_row = session.scalar(
        select(Transaction).where(Transaction.account_id == other.id, Transaction.raw_action == IN)
    )
    assert phoenix_row is not None and phoenix_row.raw_json["date_basis"] == "mid-period"


def test_two_first_deposit_candidates_leave_the_estimate(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Never guess between candidates: a second fund's first-deposit transfer of the same size
    leaves the Clal row on its estimate."""
    svc = service(session, settings, portfolio)
    commit(svc, yearly())
    commit(svc, _clal_out(), _clal_account(session))
    commit(svc, _phoenix_in())
    assert _rows(session, OUT).raw_json["date_basis"] == "matched"
    imp = svc.stage(ReportFile("second.pdf", _phoenix_in().data + b"\n"))
    svc.create_account(imp.id, "הפניקס פנסיה משלימה")
    svc.commit(imp.id)
    assert _rows(session, OUT).raw_json["date_basis"] == "mid-period"


def test_a_first_deposit_row_never_moves_to_a_mid_period_one(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    commit(svc, yearly())
    commit(svc, _clal_out(), _clal_account(session))
    commit(svc, _phoenix_in())
    phoenix_row = session.scalar(
        select(Transaction).join(Account).where(Account.institution == Institution.PHOENIX)
        .where(Transaction.raw_action == IN)
    )  # fmt: skip
    assert phoenix_row is not None
    assert (phoenix_row.value_date, phoenix_row.raw_json["date_basis"]) == (
        date(2024, 1, 10),
        "first deposit",
    )


@pytest.mark.parametrize("clal_first", [True, False])
def test_a_fund_that_gets_deposits_after_the_receiving_funds_first_one_isnt_matched(
    session: Session, settings: Settings, portfolio: Portfolio, clal_first: bool
) -> None:
    """Its transfer out takes the whole year's money, deposits to December included: dated at
    the receiving fund's first deposit in January the balance would be deep below zero, so the
    row keeps its own, later estimate, whatever the import order."""
    out = yearly(
        year=2024, opening=ms.clal_yearly_closing(), moves=ms.CLAL_MOVES[1:], close_out=True
    )
    (row,) = [t for t in parse(out).transactions if t.raw_action == OUT]
    moves = [ms.PhxMove(IN, (-row.amount_ccy, D("0.00"), D("0.00"))), *ms.PHX_MOVES[1:]]
    phoenix = ReportFile("p.pdf", ms.phoenix_yearly_pdf(moves=moves, opening=(D(0), D(0), D(0))))
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly())
    steps = [(out, account), (phoenix, None)]
    for file, acct in steps if clal_first else steps[::-1]:
        commit(svc, file, acct)
    clal_row = session.scalar(
        select(Transaction).where(
            Transaction.account_id == account.id, Transaction.raw_action == OUT
        )
    )
    assert clal_row is not None
    assert clal_row.raw_json["date_basis"] == "mid-period"
    assert clal_row.value_date == date(2024, 12, 12)
    assert "balance_below_zero" not in [m.code for m in account_health(session, account).messages]


def test_the_balance_going_below_zero_is_a_warning(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """A transfer out the owner dates before the deposits that funded it."""
    svc = service(session, settings, portfolio)
    out = yearly(
        year=2024, opening=ms.clal_yearly_closing(), moves=ms.CLAL_MOVES[1:], close_out=True
    )
    imp = svc.stage(out)
    account = svc.create_account(imp.id, ms.CLAL_FUND)
    (est,) = [e for e in svc.preview(imp.id).estimated if e.raw_action == OUT]
    svc.update(imp.id, row_dates={est.file_row_index: date(2024, 1, 10)})
    svc.commit(imp.id)
    (note,) = [
        m for m in account_health(session, account).messages if m.code == "balance_below_zero"
    ]
    assert note.params["date"] == "2024-01-10"


# --- a period that closes at zero ends at its last transfer out ---------------------------------


def _own_rows(session: Session, account: Account) -> list[Transaction]:
    return [
        t
        for t in session.scalars(select(Transaction).where(Transaction.account_id == account.id))
        if (t.raw_json or {}).get("self")
    ]


def test_a_period_closing_at_zero_ends_at_its_transfer_out() -> None:
    result = parse(_clal_out())
    (out,) = [t for t in result.transactions if t.raw_action == OUT]
    own = [t for t in result.transactions if t.raw.get("self")]
    assert own and all(t.value_date <= out.value_date for t in own)
    assert all(t.raw["parsed_date"] == t.value_date.isoformat() for t in own)
    fees = [t for t in own if t.raw_action == "דמי ניהול שנגבו בשנה זו"]
    assert sum(t.amount_ccy for t in fees) == D("-410.00")  # the year's total, in all its parts
    # Gains and the actuarial adjustment fall on the transfer's day.
    assert {t.value_date for t in own if t.type is T.FUND_RETURN} == {out.value_date}


def test_a_period_that_doesnt_close_at_zero_keeps_its_spread() -> None:
    result = parse(yearly(year=2024, opening=ms.clal_yearly_closing()))
    fees = [t for t in result.transactions if t.type is T.FEE_MGMT and t.raw.get("part")]
    assert [t.value_date.month for t in fees] == list(range(1, 13))  # opened with a balance
    assert max(t.value_date for t in fees) == date(2024, 12, 31)


@pytest.mark.parametrize("clal_first", [True, False])
def test_a_fund_closing_at_zero_matches_the_first_deposit_and_follows_it_back(
    session: Session, settings: Settings, portfolio: Portfolio, clal_first: bool
) -> None:
    svc = service(session, settings, portfolio)
    clal = commit(svc, yearly())
    steps = [(_clal_out(), clal), (_phoenix_in(), None)]
    for file, account in steps if clal_first else steps[::-1]:
        commit(svc, file, account)
    out = _rows(session, OUT)
    assert (out.raw_json["date_basis"], out.value_date) == ("matched", date(2024, 1, 10))
    own = [t for t in _own_rows(session, clal) if t.value_date.year == 2024]
    assert own and all(t.value_date <= out.value_date for t in own)
    assert any(t.value_date != date.fromisoformat(t.raw_json["parsed_date"]) for t in own)
    health = account_health(session, clal)
    assert "balance_below_zero" not in [m.code for m in health.messages]
    # A second fund with the same first-deposit transfer makes it ambiguous: the estimate is
    # back, and so are the rows that followed it.
    imp = svc.stage(ReportFile("second.pdf", _phoenix_in().data + b"\n"))
    svc.create_account(imp.id, "הפניקס פנסיה משלימה")
    svc.commit(imp.id)
    out = _rows(session, OUT)
    assert out.raw_json["date_basis"] == "mid-period"
    own = [t for t in _own_rows(session, clal) if t.value_date.year == 2024]
    assert all(t.value_date == date.fromisoformat(t.raw_json["parsed_date"]) for t in own)
    assert all(t.value_date <= out.value_date for t in own)
    assert "balance_below_zero" not in [m.code for m in account_health(session, clal).messages]


def test_a_deposit_after_the_anchor_still_refuses_the_match(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """The report's own dated deposits never move: the transfer out takes them too, so it can't
    be dated before them."""
    out = yearly(
        year=2024, opening=ms.clal_yearly_closing(), moves=ms.CLAL_MOVES[1:], close_out=True
    )
    (row,) = [t for t in parse(out).transactions if t.raw_action == OUT]
    moves = [ms.PhxMove(IN, (-row.amount_ccy, D("0.00"), D("0.00"))), *ms.PHX_MOVES[1:]]
    phoenix = ReportFile("p.pdf", ms.phoenix_yearly_pdf(moves=moves, opening=(D(0), D(0), D(0))))
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly())
    commit(svc, out, account)
    commit(svc, phoenix)
    clal_out = _rows(session, OUT)
    assert clal_out.raw_json["date_basis"] == "mid-period"


def test_a_sign_is_never_stripped_from_a_rows_numbers() -> None:
    """Only the layout's own decoration goes (spaces, a footnote `*`, a dash standing alone):
    the sign of a negative part stays, whichever side the PDF prints it on."""
    from tik.importers.clal import _split

    label = "".join(reversed("דמי ניהול"))  # Hebrew in visual order is all `_split` needs here
    assert _split(f"-150.00 {label}")[0] == "-150.00"
    assert _split(f"1,000.00 -150.00 * {label}")[0] == "1,000.00 -150.00"
    assert _split(f"1,000.00 150.00- {label}")[0] == "1,000.00 150.00-"  # a trailing minus
    assert _split(f"1,000.00 -150.00 -{label}")[0] == "1,000.00 -150.00"  # the label's own dash
    assert _split(f"1,000.00 31.12.2023-{label}")[0] == "1,000.00 31.12.2023"  # a date's dash
    assert _split(f"1,000.00 - {label}")[0] == "1,000.00"
    assert _split(f"- {label}")[0] == ""  # a lone dash is the decoration: no numbers
    assert _split("-")[0] == ""  # nothing else on the line


def test_two_reports_going_below_zero_warn_for_each(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """The warning is given once per account's check but each report's period is checked: a
    second report with a transfer out dated before its deposits adds none after the first."""
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly())
    zero = (D(0), D(0), D(0))
    for year, opening in ((2024, ms.clal_yearly_closing()), (2025, zero)):
        imp = svc.stage(yearly(year=year, opening=opening, moves=ms.CLAL_MOVES[1:], close_out=True))
        svc.update(imp.id, account_id=account.id)
        (est,) = [e for e in svc.preview(imp.id).estimated if e.raw_action == OUT]
        svc.update(imp.id, row_dates={est.file_row_index: date(year, 1, 10)})
        svc.commit(imp.id)
    messages = account_health(session, account).messages
    assert [m.code for m in messages].count("balance_below_zero") == 1


def test_estimate_date_without_a_payable_day_is_the_periods_end() -> None:
    """An outflow nothing in its period can pay (not even its last day) is dated at the end."""
    from tik.importers.base import ParsedTransaction
    from tik.importers.phoenix import _estimate_date

    row = ParsedTransaction(
        file_row_index=1,
        value_date=date(2024, 1, 1),
        raw_action="x",
        currency="ILS",
        amount_ccy=D("-5000"),
        raw={},
        date_range=(date(2024, 1, 1), date(2024, 12, 31)),
    )
    funds = (D(100), lambda when: [(date(2024, 3, 1), D(200))], D(0))  # never reaches 5000
    _estimate_date(row, False, [], funds)
    assert row.value_date == date(2024, 12, 31)
    assert row.raw["date_basis"] == "mid-period"
