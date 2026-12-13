"""Phoenix pension funds: the PDF parsers, the import flow (dates of transfers, matching by stated
balances) and health from the stated balances. Synthetic PDFs only."""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.api.main import create_app
from tik.api.routes import analytics as analytics_routes
from tik.config import Settings, get_settings
from tik.db.enums import AccountKind, CashModel, Institution, PortfolioGroup, TransactionType
from tik.db.migrate import migrate
from tik.db.models import Account, Import, Portfolio, Transaction
from tik.db.seed import SEED_MAPPINGS
from tik.db.session import open_database
from tik.importers.base import ParseError, ParseResult, ReportFile
from tik.importers.detect import detect, parse_file
from tik.importers.mapping import MappingRule
from tik.importers.phoenix import RESTATED, PhoenixCurrent, PhoenixQuarterly, PhoenixYearly
from tik.ingest.assign import Decision, decide
from tik.ingest.cli_import import Options, run
from tik.ingest.staging import ImportError_, ImportService
from tik.reconcile.health import account_health

from .api.uploads import settled as settled_uploads
from .synthetic import make_synthetic as ms

RULES = [
    MappingRule(m.institution, m.raw_action, m.normalized_type, m.condition, m.description_regex)
    for m in SEED_MAPPINGS
]
TODAY = date(2026, 11, 1)
TRANSFER = "כספים שהעברת לחשבון"


def yearly(**kwargs: object) -> ReportFile:
    return ReportFile("yearly.pdf", ms.phoenix_yearly_pdf(**kwargs))  # type: ignore[arg-type]


def current(**kwargs: object) -> ReportFile:
    return ReportFile("current.pdf", ms.phoenix_current_pdf(**kwargs))  # type: ignore[arg-type]


def quarterly(**kwargs: object) -> ReportFile:
    return ReportFile("quarterly.pdf", ms.phoenix_quarterly_pdf(**kwargs))  # type: ignore[arg-type]


def parse(file: ReportFile) -> ParseResult:
    return parse_file(file, RULES)


# --- parsing ----------------------------------------------------------------------------------


def test_yearly_report_rows_in_time() -> None:
    result = parse(yearly())
    assert result.statement is not None and not result.statement.rounded
    deposits = [t for t in result.transactions if t.raw_action == "הפקדות כספים לחשבון"]
    assert [t.value_date for t in deposits] == [date(2024, m, 10) for m in range(1, 13)]
    assert {t.amount_ccy for t in deposits} == {D("4166.00")}
    assert deposits[0].raw["salary_month"] == "12/2023"
    assert deposits[0].raw["severance"] == "1666.00"
    # Fees and insurance: monthly, at each month's end; the year's total exactly.
    fees = [t for t in result.transactions if t.type is TransactionType.FEE_MGMT]
    assert [t.value_date.month for t in fees] == list(range(1, 13))
    assert fees[0].value_date == date(2024, 1, 31) and fees[-1].value_date == date(2024, 12, 31)
    assert {t.amount_ccy for t in fees} == {D("-100.00")} and fees[0].raw["months"] == "12"
    survivors = [t for t in result.transactions if t.raw_action == "עלות הביטוח לשאירים"]
    assert sum(t.amount_ccy for t in survivors) == D("-240.00")
    # Gains and the actuarial adjustment at the year's end.
    returns = [t for t in result.transactions if t.type is TransactionType.FUND_RETURN]
    assert {t.value_date for t in returns} == {date(2024, 12, 31)}
    # The transfer: only its year is known. The fund didn't open empty, so the year's middle.
    (transfer,) = [t for t in result.transactions if t.date_range is not None]
    assert transfer.raw_action == TRANSFER and transfer.type is TransactionType.CASH_DEPOSIT
    assert transfer.date_range == (date(2024, 1, 1), date(2024, 12, 31))
    assert transfer.value_date == date(2024, 7, 1)
    assert transfer.raw["date_basis"] == "mid-period"
    assert transfer.raw["date_within"] == "2024-01-01/2024-12-31"
    assert all(t.currency == "ILS" and t.security is None for t in result.transactions)


def test_current_page() -> None:
    result = parse(current())
    assert result.statement is not None and result.statement.rounded
    deposits = [t for t in result.transactions if t.type is TransactionType.CASH_DEPOSIT]
    # Last year's row is left out; the row wrapped across the page break is read.
    assert [t.value_date for t in deposits] == [date(2025, m, 10) for m in range(1, 7)]
    fees = [t for t in result.transactions if t.type is TransactionType.FEE_MGMT]
    assert [t.value_date for t in fees][-2:] == [date(2025, 5, 31), date(2025, 6, 15)]
    assert sum(t.amount_ccy for t in fees) == D(-500)
    assert [t.amount_ccy for t in fees] == [D("-83.33")] * 5 + [D("-83.35")]
    gains = next(t for t in result.transactions if t.raw_action.startswith("רווחים"))
    assert gains.amount_ccy == D(5001) and gains.raw["rounding"] == "1"
    assert result.warnings == ["₪1 of rounding booked into the gains"]


def test_quarterly_report() -> None:
    result = parse(quarterly())
    assert (result.period_from, result.period_to) == (date(2025, 1, 1), date(2025, 3, 31))
    assert result.account_name == ms.PHX_FUND
    assert result.statement is not None and result.statement.rounded
    assert (result.statement.opening, result.statement.closing) == (D(184832), D(195442))
    deposits = [t for t in result.transactions if t.type is TransactionType.CASH_DEPOSIT]
    assert [(t.value_date, t.amount_ccy) for t in deposits] == [
        (date(2025, 1, 10), D(4166)),
        (date(2025, 2, 10), D(1042)),
        (date(2025, 3, 10), D(4166)),
    ]
    assert deposits[1].raw == {
        "label": "כספים שהופקדו לקרן",
        "salary_month": "01/2025",
        "salary": "5000",
        "member": "300",
        "employer": "325",
        "severance": "417",
    }
    # The quarterly report's insurance labels, spread monthly like the others.
    death = [t for t in result.transactions if t.raw_action == "עלות ביטוח למקרה מוות"]
    assert [(t.value_date, t.type) for t in death] == [
        (date(2025, m, d), TransactionType.INSURANCE) for m, d in ((1, 31), (2, 28), (3, 31))
    ]
    # A label wrapped onto a second line is read whole; returns at the quarter's end.
    returns = [t for t in result.transactions if t.type is TransactionType.FUND_RETURN]
    assert [(t.raw_action, t.amount_ccy, t.value_date) for t in returns] == [
        ("רווחים בניכוי הוצאות ניהול השקעות", D(1501), date(2025, 3, 31)),
        ("עדכון יתרת הכספים בגין הפעלת מנגנון איזון אקטוארי", D(-15), date(2025, 3, 31)),
    ]
    assert result.warnings == ["₪1 of rounding booked into the gains"]
    assert parse(quarterly(fund="משלימה")).account_name == "הפניקס פנסיה משלימה"


def test_a_losing_quarter() -> None:
    moves = [("הפסדים בניכוי הוצאות ניהול השקעות", D(-700)), *ms.PHX_QUARTER_MOVES[1:]]
    result = parse(quarterly(moves=moves, rounding=D(-1)))
    (losses,) = [t for t in result.transactions if t.raw_action.startswith("הפסדים")]
    assert (losses.type, losses.amount_ccy) == (TransactionType.FUND_RETURN, D(-701))


def test_detection() -> None:
    assert isinstance(detect(yearly()), PhoenixYearly)
    assert isinstance(detect(current()), PhoenixCurrent)
    assert isinstance(detect(quarterly()), PhoenixQuarterly)
    other = ReportFile("x.pdf", ms._pdf([["דוח אחר לגמרי"]]))
    assert PhoenixYearly().detect(other) == PhoenixCurrent().detect(other) == 0
    assert PhoenixQuarterly().detect(other) == PhoenixQuarterly().detect(yearly()) == 0
    assert ReportFile("x.pdf", b"%PDF-1.4 not really").pdf_lines == []
    assert ReportFile("x.xlsx", ms.phoenix_yearly_pdf()).pdf_lines == []  # PDFs by suffix only


def test_spreading_starts_with_the_first_deposit_when_the_fund_was_empty() -> None:
    def build(opening: tuple[D, D, D]) -> ParseResult:
        return parse(yearly(deposits=ms.PHX_DEPOSITS[3:], opening=opening))

    empty = build((D(0), D(0), D(0)))
    (transfer,) = [t for t in empty.transactions if t.date_range is not None]
    assert (transfer.value_date, transfer.raw["date_basis"]) == (date(2024, 4, 10), "first deposit")
    fees = [t for t in empty.transactions if t.type is TransactionType.FEE_MGMT]
    assert fees[0].value_date == date(2024, 4, 30) and len(fees) == 9
    full = build(ms.PHX_OPENING)
    assert len([t for t in full.transactions if t.type is TransactionType.FEE_MGMT]) == 12


@pytest.mark.parametrize(
    ("file", "message"),
    [
        (lambda: yearly(closing_shift=D("0.01")), "doesn't make the closing balance"),
        (
            lambda: yearly(
                moves=[
                    *ms.PHX_MOVES,
                    ms.PhxMove("התאמות ליתרת סגירה לשנה קודמת", (D(1), D(0), D(0))),
                ]
            ),
            "an adjustment row where none is expected",
        ),
        (
            lambda: yearly(moves=[ms.PhxMove(TRANSFER, (D("-1.00"), D(0), D(0)))]),
            "unexpected sign",
        ),
        (lambda: yearly(hide_deposits=1), "doesn't add up to the deposits total"),
        (lambda: current(rounding=D(9)), "don't add up to the change in balance"),
        (
            lambda: current(moves=[("דמי ניהול שנגבו בשנה זו", D(-500))], rounding=D(1)),
            "no gains row",
        ),
    ],
)
def test_misreads_fail_loudly(file: object, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        parse(file())  # type: ignore[operator]


Pages = list[list[str]]


def _edit(pages: Pages, find: str, replace: str | None) -> Pages:
    """The pages with the first line containing `find` replaced (or dropped when None)."""
    out = [list(page) for page in pages]
    for page in out:
        for i, line in enumerate(page):
            if find in line:
                if replace is None:
                    del page[i]
                else:
                    page[i] = line.replace(find, replace)
                return out
    raise AssertionError(f"no line with {find!r}")


def _dup(pages: Pages, find: str) -> Pages:
    """The pages with the first line containing `find` repeated."""
    out = [list(page) for page in pages]
    for page in out:
        for i, line in enumerate(page):
            if find in line:
                page.insert(i, line)
                return out
    raise AssertionError(f"no line with {find!r}")


def _drop_all(pages: Pages, find: str) -> Pages:
    return [[line for line in page if find not in line] for page in pages]


YEARLY_DAMAGE = [
    ("unreadable amounts", lambda p: _edit(p, "12,000.00", "12,000.0")),
    ("invalid date", lambda p: _edit(p, "10/02/2024", "31/02/2024")),
    ("fund name not found", lambda p: _edit(p, "שם הקרן", "שם")),
    ("section 'תנועות ויתרות", lambda p: _edit(p, "תנועות ויתרות", "טבלה")),
    ("end of section", lambda p: _drop_all(p, "דמי ניהול שנגבו בפועל")),
    ("expected three parts", lambda p: _edit(p, "3,000.004,000.005,000.0012,000.00",
                                             "3,000.004,000.005,000.0012,000.01")),
    ("an opening and a closing", lambda p: _edit(p, "31.12.2024 -יתרת", None)),
    ("isn't one year", lambda p: _edit(p, "- 1.1.2024", "- 1.1.2023")),
    ("period was not found", lambda p: _edit(p, "דוח שנתי לתקופה", "דוח")),
    ("expected salary, three parts", lambda p: _edit(p, "1,666.004,166.00", "1,666.004,166.01")),
    ("outside the report's year", lambda p: _edit(p, "10/03/2024", "10/03/2025")),
]  # fmt: skip
CURRENT_DAMAGE = [
    ("start of the year was not found", lambda p: _edit(p, "בתחילת השנה₪", "₪")),
    ("deposits don't add up", lambda p: _edit(p, "כספים שהופקדו לקרן₪24,996",
                                              "כספים שהופקדו לקרן₪24,997")),
    ("current balance was not found", lambda p: _edit(p, "15.06.25-יתרת הכספים בקרן נכון ל₪",
                                                      "₪")),
]  # fmt: skip


QUARTERLY_DAMAGE = [
    ("fund name not found", lambda p: _edit(p, "פנסיה מקיפה", "פנסיה אחרת")),
    ("start of the year was not found", lambda p: _edit(p, "בתחילת השנה", "בתחילת")),
    ("quarter's end was not found", lambda p: _edit(p, "31/03/2025 יתרת", None)),
    ("deposits don't add up", lambda p: _edit(p, "כספים שהופקדו לקרן9,374",
                                              "כספים שהופקדו לקרן9,375")),
    ("the parts don't add up", lambda p: _edit(p, "\t417\t1,042", "\t417\t1,043")),
    ("expected salary, three parts", lambda p: _edit(p, "\t417\t1,042", "\t1,042")),
    ("outside the report's period", lambda p: _edit(p, "10/02/2025", "10/02/2024")),
]  # fmt: skip


@pytest.mark.parametrize(("message", "damage"), QUARTERLY_DAMAGE)
def test_damaged_quarterly_report_fails(message: str, damage: object) -> None:
    pages = damage(ms.phoenix_quarterly_pages())  # type: ignore[operator]
    with pytest.raises(ParseError, match=message):
        PhoenixQuarterly().parse(ReportFile("q.pdf", ms._pdf(pages)))


@pytest.mark.parametrize(("message", "damage"), YEARLY_DAMAGE)
def test_damaged_yearly_report_fails(message: str, damage: object) -> None:
    pages = damage(ms.phoenix_yearly_pages())  # type: ignore[operator]
    with pytest.raises(ParseError, match=message):
        PhoenixYearly().parse(ReportFile("y.pdf", ms._pdf(pages)))


@pytest.mark.parametrize(("message", "damage"), CURRENT_DAMAGE)
def test_damaged_current_page_fails(message: str, damage: object) -> None:
    pages = damage(ms.phoenix_current_pages())  # type: ignore[operator]
    with pytest.raises(ParseError, match=message):
        PhoenixCurrent().parse(ReportFile("c.pdf", ms._pdf(pages)))


def test_current_page_details_it_tolerates() -> None:
    # Exact figures need no rounding; the balance printed with its date among the movements is
    # skipped.
    pages = ms.phoenix_current_pages(rounding=D(0))
    pages = _edit(pages, "15.06.25-יתרת הכספים בקרן נכון ל", "15.06.25-יתרת הכספים בקרן נכון ל₪1")
    result = PhoenixCurrent().parse(ReportFile("c.pdf", ms._pdf(pages)))
    assert result.warnings == [] and result.statement is not None
    assert result.statement.closing == D(213878)


def test_unknown_label_stays_unknown_and_undated() -> None:
    moves = [*ms.PHX_MOVES, ms.PhxMove("סעיף חדש", (D("1.00"), D(0), D(0)))]
    result = parse(yearly(moves=moves, closing_shift=D(0)))
    (row,) = [t for t in result.transactions if t.raw_action == "סעיף חדש"]
    assert row.type is TransactionType.UNKNOWN and row.date_range is not None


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


def commit_yearly(
    svc: ImportService, file: ReportFile, transfer_day: date | None, new: bool = False
) -> Import:
    imp = svc.stage(file)
    preview = svc.preview(imp.id)
    plan = decide(svc, imp.id, preview)
    if plan.decision is Decision.CREATE or new:
        svc.create_account(imp.id, preview.account_name or "Phoenix")
    else:
        assert plan.match is not None
        svc.update(imp.id, account_id=plan.match.account_id)
    if transfer_day is not None:
        (estimated,) = svc.preview(imp.id).estimated
        svc.update(imp.id, row_dates={estimated.file_row_index: transfer_day})
    svc.commit(imp.id)
    return imp


def test_transfer_dates_are_estimated_and_may_be_given(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(yearly())
    preview = svc.preview(imp.id)
    assert preview.account_name == ms.PHX_FUND
    account = svc.create_account(imp.id, preview.account_name)
    assert (account.account_kind, account.cash_model) == (AccountKind.PENSION, CashModel.INSIDE)
    assert account.group is PortfolioGroup.RETIREMENT
    preview = svc.preview(imp.id)
    (estimated,) = preview.estimated
    assert (estimated.raw_action, estimated.amount) == (TRANSFER, D("25000.00"))
    assert estimated.within == (date(2024, 1, 1), date(2024, 12, 31))
    assert (estimated.day, estimated.basis) == (date(2024, 7, 1), "mid-period")
    assert preview.blockers == []  # an estimate doesn't hold the import up
    with pytest.raises(ImportError_, match="the report's period"):
        svc.update(imp.id, row_dates={estimated.file_row_index: date(2025, 1, 1)})
    with pytest.raises(ImportError_, match="doesn't need a date"):
        svc.update(imp.id, row_dates={estimated.file_row_index + 1: date(2024, 5, 1)})
    svc.update(imp.id, row_dates={estimated.file_row_index: date(2024, 3, 1)})
    svc.update(imp.id, row_dates={estimated.file_row_index: date(2024, 5, 1)})  # changed mind
    assert svc.preview(imp.id).estimated == []
    svc.commit(imp.id)
    stored = session.scalar(select(Transaction).where(Transaction.raw_action == TRANSFER))
    assert stored is not None and stored.value_date == date(2024, 5, 1)
    assert stored.raw_json["date_basis"] == "owner"
    health = account_health(session, account)
    assert health.status == "ok", health.messages
    assert health.opening is not None and health.opening.cash == {"ILS": D("100000.00")}


def test_later_reports_match_by_stated_balances(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    commit_yearly(svc, yearly(), date(2024, 5, 1))
    other_file = ReportFile("other.pdf", ms.phoenix_yearly_pdf(year=2022))
    other = commit_yearly(svc, other_file, date(2022, 5, 1), new=True)
    assert other.account_id is not None
    # The current page starts 2025 at the 2024 closing (rounded): the first account.
    imp = svc.stage(current())
    preview = svc.preview(imp.id)
    assert [(m.method, m.confident) for m in preview.matches] == [("balances", True)]
    plan = decide(svc, imp.id, preview)
    assert plan.decision is Decision.ASSIGN and plan.match is not None
    svc.update(imp.id, account_id=plan.match.account_id)
    svc.commit(imp.id)
    account = session.get(Account, plan.match.account_id)
    assert account is not None and account.id != other.account_id
    health = account_health(session, account)
    assert health.status == "ok", health.messages


SECOND_FUND = "הפניקס פנסיה משלימה"
SECOND_OPENING = (D("15000.00"), D("20000.00"), D("15000.00"))
SECOND_CLOSING = D("134832")  # the same year as the first fund's, from 50,000 instead of 100,000


@pytest.mark.parametrize("second_fund_first", [False, True])
def test_a_second_funds_first_report_asks_which_account(
    session: Session, settings: Settings, portfolio: Portfolio, second_fund_first: bool
) -> None:
    """Two funds at one company: nothing in the second one's first report says whose it is, so tik
    asks. Once each has its account, their next reports find them by balance."""
    svc = service(session, settings, portfolio)
    first = commit_yearly(svc, yearly(), date(2024, 5, 1)).account_id
    pages = _edit(ms.phoenix_yearly_pages(opening=SECOND_OPENING), ms.PHX_FUND, SECOND_FUND)
    imp = svc.stage(ReportFile("second.pdf", ms._pdf(pages)))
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

    later = [
        (first, quarterly()),
        (second, quarterly(fund="משלימה", opening=SECOND_CLOSING)),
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


def test_health_names_a_jump_between_reports(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    # A restated opening right after a report is booked on import (see below); a report that
    # still starts elsewhere (stated so by hand here) is named.
    svc = service(session, settings, portfolio)
    imp = commit_yearly(svc, yearly(), date(2024, 5, 1))
    account = session.get(Account, imp.account_id)
    assert account is not None
    page = svc.stage(current())
    svc.update(page.id, account_id=account.id)
    svc.commit(page.id)
    assert page.summary_json is not None
    page.summary_json = {
        **page.summary_json,
        "statement": {**page.summary_json["statement"], "opening": "181832"},
    }
    session.flush()
    health = account_health(session, account)
    assert [m.text for m in health.messages] == [
        "the report from 01/01/2025 starts ₪-3000.00 away from the balance the previous report "
        "ended with (is a report missing in between?)"
    ]


def test_health_finds_rows_missing_from_a_report(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = commit_yearly(svc, yearly(), date(2024, 5, 1))
    account = session.get(Account, imp.account_id)
    assert account is not None
    session.delete(session.scalars(select(Transaction).where(
        Transaction.type == TransactionType.FEE_MGMT)).first())  # fmt: skip
    session.flush()
    health = account_health(session, account)
    assert [m.text for m in health.messages] == [
        "the rows miss the balance the report states for 31/12/2024 by ₪100.00: transactions are "
        "missing or misread"
    ]
    # Without a report starting where the rows do, the opening is assumed.
    summary = dict(imp.summary_json or {})
    summary["statement"] = None
    imp.summary_json = summary
    session.flush()
    health = account_health(session, account)
    assert health.messages[0].text.startswith("no report states the balance")


def test_negative_opening_fails(session: Session, settings: Settings, portfolio: Portfolio) -> None:
    svc = service(session, settings, portfolio)
    imp = commit_yearly(svc, yearly(), date(2024, 5, 1))
    account = session.get(Account, imp.account_id)
    assert account is not None
    account.manual_start_date = date(2024, 6, 1)
    summary = dict(imp.summary_json or {})
    summary["statement"] = {**summary["statement"], "opening": "-200000"}
    imp.summary_json = summary
    session.flush()
    texts = [m.text for m in account_health(session, account).messages]
    assert "negative opening ILS cash: transactions or a balance are missing" in texts


def test_cli_estimates_the_transfer_date(tmp_path: Path) -> None:
    path = tmp_path / "phoenix_yearly.pdf"
    path.write_bytes(ms.phoenix_yearly_pdf())
    out: list[str] = []
    answers = iter(["y", "y"])  # create the portfolio, commit: nothing about the date
    assert (
        run([path], Options("Portfolio"), get_settings(), lambda q: next(answers), out.append) == 1
    )
    assert any(line.startswith(f"new account: {ms.PHX_FUND} (phoenix, pension") for line in out)
    assert (
        f"estimated date: '{TRANSFER}' ₪25000.00 on 01/07/2024, the middle of the period; the "
        "report gives only 01/01/2024-31/12/2024 (a matching movement in another account "
        "replaces it)"
    ) in out


def test_api_lists_estimated_rows_and_takes_dates() -> None:
    with TestClient(create_app()) as client:
        client.post("/api/portfolios", json={"name": "Dana"})
        files = [("files", ("yearly.pdf", ms.phoenix_yearly_pdf()))]
        (staged,) = settled_uploads(
            client, client.post("/api/imports", files=files).json()
        ).values()
        imp = staged["staged"]
        account = client.get("/api/accounts").json()[0]
        assert account["display_name"] == ms.PHX_FUND and account["group"] == "retirement"
        assert imp["preview"]["blockers"] == []
        (row,) = imp["preview"]["estimated_rows"]
        assert row == {"file_row_index": row["file_row_index"], "raw_action": TRANSFER,
                       "amount": "25000.00", "within_from": "2024-01-01",
                       "within_to": "2024-12-31", "estimated_date": "2024-07-01",
                       "basis": "mid-period"}  # fmt: skip
        url = f"/api/imports/{imp['id']}"
        bad = client.patch(url, json={"row_dates": [{"file_row_index": row["file_row_index"],
                                                      "date": "2023-12-31"}]})  # fmt: skip
        assert bad.status_code == 422 and bad.json()["code"] == "import_error"
        body = {"row_dates": [{"file_row_index": row["file_row_index"], "date": "2024-05-01"}]}
        settled = client.patch(url, json=body).json()
        assert settled["preview"]["estimated_rows"] == []
        assert client.post(f"{url}/commit").json()["status"] == "committed"


def test_insurance_is_money_leaving() -> None:
    from tik.analytics.flows import is_external

    assert is_external(Transaction(type=TransactionType.INSURANCE), CashModel.INSIDE)
    assert not is_external(Transaction(type=TransactionType.FUND_RETURN), CashModel.INSIDE)
    assert Institution.PHOENIX.value == "phoenix"


# --- review fixes -----------------------------------------------------------------------------

CLOSING_2024 = (D("51790.00"), D("69160.00"), D("63882.00"))  # the synthetic 2024's, by part


def _yearly_2025() -> ReportFile:
    """2025, continuing the synthetic 2024 report, with no transfer."""
    pages = ms.phoenix_yearly_pages(moves=ms.PHX_MOVES[1:], year=2025, opening=CLOSING_2024)
    return ReportFile("yearly_2025.pdf", ms._pdf(pages))


def test_a_pension_is_valued_only_up_to_its_latest_report(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    from tik.analytics.flows import View, external_flows, load_scope
    from tik.analytics.market import Market
    from tik.analytics.periods import by_year
    from tik.analytics.report import portfolio_report

    svc = service(session, settings, portfolio)
    imp = commit_yearly(svc, yearly(), date(2024, 5, 1))
    account = session.get(Account, imp.account_id)
    assert account is not None
    market = Market(session, portfolio.id)
    flows = external_flows(session, market, account, date.min, date(2026, 3, 1))
    closing = [f for f in flows if f.kind == "closing"]
    assert [(f.day, f.amount) for f in closing] == [(date(2024, 12, 31), D("184832.00"))]
    years = by_year(load_scope(session, account), market, date(2026, 3, 1))
    assert [p.start.year for p in years] == [2024]  # nothing is known of 2025 or 2026
    report = portfolio_report(session, market, portfolio, date(2026, 3, 1), "ILS", View.NET)
    assert report.lines[0].notes == [
        "valued as of 31/12/2024, its latest report: its returns end there"
    ]
    assert report.lines[0].valued_to == date(2024, 12, 31)
    assert report.lines[0].group is PortfolioGroup.RETIREMENT
    # Over the API: the account's line and its returns say how far they go.
    out = analytics_routes.summary(session, portfolio, end=date(2026, 3, 1))
    assert out.lines[0].valued_to == date(2024, 12, 31)
    years = analytics_routes.returns(session, portfolio, end=date(2026, 3, 1))
    assert [(r.start.year, r.valued_to) for r in years.rows] == [(2024, date(2024, 12, 31))]
    assert [r.valued_to for r in years.all_time] == [date(2024, 12, 31)]
    # Its costs: 2024 only, and nothing of this year or the same days last year.
    costs = analytics_routes.costs(session, portfolio, end=date(2026, 3, 1))
    assert [t.year for t in costs.totals] == [2024]
    assert costs.to_date is None and costs.same_period_last_year is None
    assert costs.all_time is not None and costs.all_time.end == date(2024, 12, 31)
    assert report.total is not None
    assert report.total.name == "Total, some accounts as of their latest report"


def test_an_older_page_cannot_replace_the_yearly_report(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = commit_yearly(svc, yearly(), date(2024, 5, 1))
    commit_yearly(svc, _yearly_2025(), None)
    page = svc.stage(current())
    svc.update(page.id, account_id=imp.account_id)
    assert svc.preview(page.id).conflicts == [
        "yearly_2025.pdf already covers this file's period with exact figures or later ones; "
        "importing this file would replace its rows"
    ]
    with pytest.raises(ImportError_, match="can't commit yet"):
        svc.commit(page.id)


def test_the_yearly_report_replaces_the_page(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = commit_yearly(svc, yearly(), date(2024, 5, 1))
    page = svc.stage(current())
    svc.update(page.id, account_id=imp.account_id)
    svc.commit(page.id)
    later = commit_yearly(svc, _yearly_2025(), None)  # matched by its opening balance
    assert later.account_id == imp.account_id
    account = session.get(Account, imp.account_id)
    assert account is not None
    health = account_health(session, account)
    assert health.status == "ok", health.messages
    assert health.valued_to == date(2025, 12, 31)


def test_a_pension_account_only_for_pension_reports(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(yearly())
    with pytest.raises(ImportError_, match="pension account"):
        svc.create_account(imp.id, "x", AccountKind.GEMEL)
    spark = svc.stage(ReportFile("s.xlsx", ms.spark_transactions_xlsx()))
    with pytest.raises(ImportError_, match="pension account"):
        svc.create_account(spark.id, "x", AccountKind.PENSION)


def test_api_reports_a_mapping_the_file_contradicts() -> None:
    moves = [*ms.PHX_MOVES, ms.PhxMove("סעיף חדש", (D("1.00"), D(0), D(0)))]
    with TestClient(create_app()) as client:
        client.post("/api/portfolios", json={"name": "Dana"})
        files = [("files", ("y.pdf", ms.phoenix_yearly_pdf(moves=moves)))]
        (staged,) = settled_uploads(
            client, client.post("/api/imports", files=files).json()
        ).values()
        url = f"/api/imports/{staged['staged']['id']}"
        body = {"mappings": [{"raw_action": "סעיף חדש", "type": "FEE_MGMT"}]}
        resp = client.patch(url, json=body)
        assert resp.status_code == 422 and resp.json()["code"] == "parse_error"
        assert "unexpected sign" in resp.json()["message"]
        # Nothing was remembered: the label is still unknown.
        preview = client.get(url).json()["preview"]
        assert preview["unknown_actions"] == [{"raw_action": "סעיף חדש", "description": None}]


def test_password_protected_pdf_is_named() -> None:
    import io

    import pypdf

    from tik.importers.detect import UnrecognizedFormatError

    writer = pypdf.PdfWriter(clone_from=io.BytesIO(ms.phoenix_yearly_pdf()))
    writer.encrypt("secret")
    data = io.BytesIO()
    writer.write(data)
    with pytest.raises(UnrecognizedFormatError, match="password-protected"):
        detect(ReportFile("locked.pdf", data.getvalue()))
    with pytest.raises(UnrecognizedFormatError, match="can't be read"):
        detect(ReportFile("broken.pdf", b"%PDF-1.4 not really"))


def test_an_account_valued_to_an_earlier_day_leaves_the_twr_then(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Two funds: one known to 15/06/2025, the other only to 31/12/2024. After its report the
    second leaves the scope (its closing is money out), so its frozen balance doesn't dilute
    the total's TWR."""
    from tik.analytics.costs import account_costs
    from tik.analytics.flows import load_scope, scope_value
    from tik.analytics.market import Market
    from tik.analytics.periods import period_return
    from tik.analytics.returns import DAYS_PER_YEAR

    svc = service(session, settings, portfolio)
    first = commit_yearly(svc, yearly(), date(2024, 5, 1))
    page = svc.stage(current())
    svc.update(page.id, account_id=first.account_id)
    svc.commit(page.id)
    half = (D("15000.00"), D("20000.00"), D("15000.00"))
    second = commit_yearly(
        svc, ReportFile("b.pdf", ms.phoenix_yearly_pdf(opening=half)), date(2024, 5, 1), new=True
    )
    a = session.get(Account, first.account_id)
    b = session.get(Account, second.account_id)
    assert a is not None and b is not None and a.id != b.id
    market = Market(session, portfolio.id)
    both = load_scope(session, [a, b])
    joined = {a.id: date(2024, 1, 1), b.id: date(2024, 1, 1)}
    end = date(2026, 1, 1)
    alone = load_scope(session, [a])
    day = date(2025, 3, 1)
    assert scope_value(both, market, day, "ILS", joined, end=end) == scope_value(
        alone, market, day, "ILS", {a.id: date(2024, 1, 1)}, end=end
    )
    # On B's last day it still counts until that day's end, when it leaves as money out.
    assert scope_value(both, market, date(2024, 12, 30), "ILS", joined, end=end) > scope_value(
        alone, market, date(2024, 12, 30), "ILS", {a.id: date(2024, 1, 1)}, end=end
    )
    total = period_return(both, market, date(2024, 1, 1), end)
    parts = [period_return(load_scope(session, [x]), market, date(2024, 1, 1), end) for x in (a, b)]
    assert total is not None and all(p is not None for p in parts)
    assert total.end == date(2025, 6, 15)  # nothing is known after the latest report
    # The total's 2024 TWR (both funds), chained with 2025 to 15/06 (A alone), annualized over
    # the days from 01/01/2024.
    y2024 = period_return(both, market, date(2024, 1, 1), date(2024, 12, 31), year=True)
    y2025 = period_return(alone, market, date(2025, 1, 1), end, year=True)
    assert y2024 is not None and y2025 is not None
    assert y2024.twr.rate is not None and y2025.twr.rate is not None
    chained = (1 + y2024.twr.rate) * (1 + y2025.twr.rate)
    days = (date(2025, 6, 15) - date(2024, 1, 1)).days  # the opening joins on 01/01
    assert total.twr.days == days
    assert total.twr.rate == pytest.approx(chained ** (DAYS_PER_YEAR / days) - 1, abs=1e-12)
    assert parts[1] is not None and parts[1].twr.rate != pytest.approx(total.twr.rate)
    # Costs stop at the latest report too.
    (data,) = load_scope(session, [b])
    assert [c.year for c in account_costs(data, market, end)] == [2024]


def test_a_pdf_that_only_restricts_permissions_is_read() -> None:
    import io

    import pypdf

    writer = pypdf.PdfWriter(clone_from=io.BytesIO(ms.phoenix_yearly_pdf()))
    writer.encrypt(user_password="", owner_password="owner")
    data = io.BytesIO()
    writer.write(data)
    assert isinstance(detect(ReportFile("restricted.pdf", data.getvalue())), PhoenixYearly)


def test_a_reprinted_page_for_the_same_day_may_replace_the_first(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = commit_yearly(svc, yearly(), date(2024, 5, 1))
    for file in (current(), ReportFile("again.pdf", ms.phoenix_current_pdf(rounding=D(0)))):
        page = svc.stage(file)
        svc.update(page.id, account_id=imp.account_id)
        assert svc.preview(page.id).conflicts == []
        svc.commit(page.id)


# --- estimated dates matched to the other side ---------------------------------------------------

OUT = "כספים שהעברת מהחשבון"


def _moved_out() -> ReportFile:
    """The synthetic 2024 report with the transfer going out (₪25,000) instead of in."""
    out = ms.PhxMove(OUT, (D("-5000.00"), D("-10000.00"), D("-10000.00")))
    return ReportFile("out.pdf", ms.phoenix_yearly_pdf(moves=[out, *ms.PHX_MOVES[1:]]))


def _gemel(
    svc: ImportService,
    arrivals: list[date],
    account: Account | None = None,
    others: list[tuple[date, D]] = [(date(2024, 1, 5), D("100.00"))],  # noqa: B006 - read only
) -> tuple[Account, int]:
    """A gemel's 2024 export: the arrivals of ₪25,000 and other deposits. Returns the account and
    how many rows the commit re-dated."""
    txs = [ms.SparkTx(day, "העברה מזומן בשח", "ישראל ישראלי", D("25000.00")) for day in arrivals]
    txs += [ms.SparkTx(day, "העברה מזומן בשח", "ישראל ישראלי", amount) for day, amount in others]
    txs.sort(key=lambda t: t.day)  # in time; the generator writes them newest first
    imp = svc.stage(ReportFile("gemel.xlsx", ms.spark_transactions_xlsx(txs)))
    if account is None:
        account = svc.create_account(imp.id, "Gemel", AccountKind.GEMEL)
    else:
        svc.update(imp.id, account_id=account.id)
    svc.update(imp.id, period=(date(2024, 1, 1), date(2024, 12, 31)))
    return account, svc.commit(imp.id).redated


def _transfer(session: Session) -> Transaction:
    row = session.scalar(select(Transaction).where(Transaction.raw_action == OUT))
    assert row is not None
    return row


@pytest.mark.parametrize("gemel_first", [True, False])
def test_an_estimated_date_takes_the_other_sides(
    session: Session, settings: Settings, portfolio: Portfolio, gemel_first: bool
) -> None:
    svc = service(session, settings, portfolio)
    if gemel_first:
        gemel, _ = _gemel(svc, [date(2024, 3, 15)])
    commit_yearly(svc, _moved_out(), None)
    if not gemel_first:
        assert _transfer(session).value_date == date(2024, 7, 1)  # mid-period, until then
        gemel, redated = _gemel(svc, [date(2024, 3, 15)])
        assert redated == 1  # the pension's transfer, moved by the gemel's commit
    row = _transfer(session)
    assert row.value_date == date(2024, 3, 15)
    assert row.raw_json["date_basis"] == "matched"
    arrival = session.scalar(
        select(Transaction).where(
            Transaction.account_id == gemel.id, Transaction.value_date == date(2024, 3, 15)
        )
    )
    assert arrival is not None and row.raw_json["date_matched_row"] == str(arrival.id)


def test_two_candidates_leave_the_estimate(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    _gemel(svc, [date(2024, 3, 15), date(2024, 9, 15)])
    commit_yearly(svc, _moved_out(), None)
    row = _transfer(session)
    assert (row.value_date, row.raw_json["date_basis"]) == (date(2024, 7, 1), "mid-period")


def test_reports_label_estimated_dates(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    from tik.analytics.flows import View
    from tik.analytics.market import Market
    from tik.analytics.report import portfolio_report

    svc = service(session, settings, portfolio)
    commit_yearly(svc, yearly(), None)
    report = portfolio_report(
        session, Market(session, portfolio.id), portfolio, date(2024, 12, 31), "ILS", View.NET
    )
    assert report.lines[0].notes == ["includes 1 transfer(s) on an estimated date (01/07/2024)"]
    assert report.total is not None
    assert report.total.name == "Total, some transfer dates estimated"


def test_a_matched_row_is_nobodys_other_side(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Fund A's transfer out matches the gemel's arrival; fund B's transfer in of the same amount
    must not take A's (now matched) row as its other side."""
    svc = service(session, settings, portfolio)
    _gemel(svc, [date(2024, 3, 15)])
    commit_yearly(svc, _moved_out(), None)
    half = (D("15000.00"), D("20000.00"), D("15000.00"))
    commit_yearly(svc, ReportFile("b.pdf", ms.phoenix_yearly_pdf(opening=half)), None, new=True)
    into = session.scalar(select(Transaction).where(Transaction.raw_action == TRANSFER))
    assert into is not None
    assert (into.value_date, into.raw_json["date_basis"]) == (date(2024, 7, 1), "mid-period")
    assert _transfer(session).raw_json["date_basis"] == "matched"


def test_a_match_follows_its_other_side(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    gemel, _ = _gemel(svc, [date(2024, 3, 15)])
    commit_yearly(svc, _moved_out(), None)
    # The gemel's export again, the arrival a few days later: the transfer follows it.
    _, redated = _gemel(svc, [date(2024, 3, 18)], gemel, others=[(date(2024, 1, 6), D("100"))])
    assert _transfer(session).value_date == date(2024, 3, 18) and redated == 1
    # Without the arrival: the transfer goes back to its estimate.
    _, redated = _gemel(svc, [], gemel, others=[(date(2024, 1, 7), D("100"))])
    row = _transfer(session)
    assert (row.value_date, row.raw_json["date_basis"]) == (date(2024, 7, 1), "mid-period")
    assert "date_matched_row" not in row.raw_json and redated == 1


def test_reimporting_a_matched_report_changes_nothing(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    _gemel(svc, [date(2024, 3, 15)])
    first = commit_yearly(svc, _moved_out(), None)
    again = svc.stage(ReportFile("out2.pdf", _moved_out().data + b"\n"))  # other bytes
    svc.update(again.id, account_id=first.account_id)
    preview = svc.preview(again.id)
    assert preview.diff is not None and preview.diff.is_noop
    assert not preview.diff.refreshed and svc.commit(again.id).redated == 0
    assert _transfer(session).value_date == date(2024, 3, 15)


def test_money_out_of_a_fund_that_opened_empty_waits_for_its_first_deposit() -> None:
    out = ms.PhxMove(OUT, (D("-500.00"), D("-500.00"), D("-500.00")))
    pages = ms.phoenix_yearly_pages(
        moves=[out], deposits=ms.PHX_DEPOSITS[6:], opening=(D(0), D(0), D(0))
    )
    result = parse(ReportFile("y.pdf", ms._pdf(pages)))
    (row,) = [t for t in result.transactions if t.date_range is not None]
    # The middle of [10/07/2024, 31/12/2024], not of the year (before any money came in).
    assert (row.value_date, row.raw["date_basis"]) == (date(2024, 10, 5), "mid-period")


def test_a_match_follows_its_other_side_moved_in_place(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    from tik.ingest.estimates import match_estimated_dates

    svc = service(session, settings, portfolio)
    gemel, _ = _gemel(svc, [date(2024, 3, 15)])
    commit_yearly(svc, _moved_out(), None)
    arrival = session.scalar(
        select(Transaction).where(
            Transaction.account_id == gemel.id, Transaction.value_date == date(2024, 3, 15)
        )
    )
    assert arrival is not None
    arrival.value_date = date(2024, 4, 2)  # the same row, dated again
    assert match_estimated_dates(session, portfolio.id) == 1
    assert _transfer(session).value_date == date(2024, 4, 2)
    assert match_estimated_dates(session, portfolio.id) == 0


def test_cli_says_when_a_commit_redates_a_transfer(tmp_path: Path) -> None:
    pension, gemel = tmp_path / "out.pdf", tmp_path / "gemel.xlsx"
    pension.write_bytes(_moved_out().data)
    txs = [ms.SparkTx(date(2024, 3, 15), "העברה מזומן בשח", "ישראל ישראלי", D("25000.00"))]
    gemel.write_bytes(ms.spark_transactions_xlsx(txs))
    answers = iter(["y", "y", "y"])  # create the portfolio; commit; a new account for the gemel
    out: list[str] = []
    assert run([pension], Options("Portfolio"), get_settings(), lambda q: next(answers), out.append)
    answers = iter(["1", "", "y"])  # gemel kind; accept the suggested period; commit
    assert run([gemel], Options("Portfolio"), get_settings(), lambda q: next(answers), out.append)
    assert (
        "1 transfer date(s) re-dated: estimates replaced by a matching movement in another "
        "account, or put back (see `tik report`)"
    ) in out


def test_a_second_candidate_undoes_a_match_whatever_the_order(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Matched to one gemel's arrival, then another account shows an official movement of the
    same size in the period: two candidates, so the estimate is back (and a re-import of the
    pension report keeps it there)."""
    svc = service(session, settings, portfolio)
    _gemel(svc, [date(2024, 3, 15)])
    first = commit_yearly(svc, _moved_out(), None)
    assert _transfer(session).raw_json["date_basis"] == "matched"
    txs = [ms.SparkTx(date(2024, 9, 1), "העברה מזומן בשח", "ישראל ישראלי", D("25000.00"))]
    imp = svc.stage(ReportFile("other.xlsx", ms.spark_transactions_xlsx(txs)))
    svc.create_account(imp.id, "Other", AccountKind.HISHTALMUT)
    svc.update(imp.id, period=(date(2024, 1, 1), date(2024, 12, 31)))
    assert svc.commit(imp.id).redated == 1
    row = _transfer(session)
    assert (row.value_date, row.raw_json["date_basis"]) == (date(2024, 7, 1), "mid-period")
    again = svc.stage(ReportFile("out2.pdf", _moved_out().data + b"\n"))
    svc.update(again.id, account_id=first.account_id)
    assert svc.commit(again.id).redated == 0
    assert _transfer(session).raw_json["date_basis"] == "mid-period"


# --- a restated opening -------------------------------------------------------------------------


def _restated(**kwargs: object) -> ReportFile:
    """2025's first quarter, starting ₪500 below the 2024 report's closing: a restated
    opening, as after a correction of that year's deposits."""
    return ReportFile("q1.pdf", ms.phoenix_quarterly_pdf(opening=D(184332), **kwargs))  # type: ignore[arg-type]


def _commit_confirmed(svc: ImportService, file: ReportFile) -> Import:
    """Stage a file that matches its account only by its fund's name, and confirm it."""
    imp = svc.stage(file)
    preview = svc.preview(imp.id)
    assert [(m.method, m.confident) for m in preview.matches] == [("fund", True)]
    plan = decide(svc, imp.id, preview)
    assert plan.decision is Decision.CONFIRM and plan.match is not None
    svc.update(imp.id, account_id=plan.match.account_id)
    svc.commit(imp.id)
    return imp


def test_a_restated_opening_is_money_out(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    from tik.analytics.flows import View
    from tik.analytics.market import Market
    from tik.analytics.report import portfolio_report

    svc = service(session, settings, portfolio)
    first = commit_yearly(svc, yearly(), date(2024, 5, 1))
    imp = svc.stage(_restated())
    # Its balances meet none of the account's: matched by the fund, for the portfolio to confirm.
    preview = svc.preview(imp.id)
    assert [(m.method, m.confident) for m in preview.matches] == [("fund", True)]
    assert decide(svc, imp.id, preview).decision is Decision.CONFIRM
    svc.update(imp.id, account_id=first.account_id)
    preview = svc.preview(imp.id)
    assert (
        "starts 01/01/2025 ₪500.00 below the previous report's closing: the fund restated it (an "
        "overpaid deposit refunded, say); booked as money out on that day"
    ) in preview.warnings
    assert preview.diff is not None
    added = [k.item for k in preview.diff.added if k.item.raw_action == RESTATED]
    assert [(t.value_date, t.amount_ccy, t.type) for t in added] == [
        (date(2025, 1, 1), D("-500.00"), TransactionType.CASH_WITHDRAWAL)
    ]
    svc.commit(imp.id)
    assert imp.summary_json is not None
    assert imp.summary_json["statement"] == {
        "opening": "184832.00",
        "closing": "194942",
        "rounded": True,
        "stated_opening": "184332",
    }
    account = session.get(Account, first.account_id)
    assert account is not None
    health = account_health(session, account)
    assert health.status == "ok", health.messages
    report = portfolio_report(
        session, Market(session, portfolio.id), portfolio, date(2025, 3, 31), "ILS", View.NET
    )
    assert (
        "the fund restated its balance: booked as money in or out, not as return, on "
        "01/01/2025 (₪500 out)"
    ) in report.lines[0].notes
    # A later report of the same year, restated alike, matches by its stated opening.
    later = svc.stage(ReportFile("current.pdf", ms.phoenix_current_pdf(opening=D(184332))))
    assert [m.method for m in svc.preview(later.id).matches] == ["balances"]


@pytest.mark.parametrize("opening", [D(184832), D(184833)])
def test_no_restatement_within_a_shekel(
    session: Session, settings: Settings, portfolio: Portfolio, opening: D
) -> None:
    svc = service(session, settings, portfolio)
    first = commit_yearly(svc, yearly(), date(2024, 5, 1))
    imp = svc.stage(quarterly(opening=opening))
    svc.update(imp.id, account_id=first.account_id)
    svc.commit(imp.id)
    assert session.scalar(select(Transaction).where(Transaction.raw_action == RESTATED)) is None


def test_a_restated_opening_whatever_the_order(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(_restated())
    account = svc.create_account(imp.id, ms.PHX_FUND)
    svc.commit(imp.id)
    assert session.scalar(select(Transaction).where(Transaction.raw_action == RESTATED)) is None
    # The 2024 report comes later: the quarter is committed again, now with the restated row.
    yearly_imp = _commit_confirmed(svc, yearly())
    rows = session.scalars(select(Transaction).where(Transaction.raw_action == RESTATED)).all()
    assert [(t.value_date, t.amount_ccy, t.import_id) for t in rows] == [
        (date(2025, 1, 1), D("-500.00"), imp.id)
    ]
    health = account_health(session, account)
    assert health.status == "ok", health.messages
    # Nothing to redo when the row is already right.
    before = imp.summary_json
    svc._restate_next(yearly_imp)
    assert imp.summary_json == before


def test_cli_asks_to_confirm_a_restated_report(tmp_path: Path) -> None:
    first, second = tmp_path / "a_yearly.pdf", tmp_path / "b_quarterly.pdf"
    first.write_bytes(ms.phoenix_yearly_pdf())
    second.write_bytes(_restated().data)
    out: list[str] = []
    asked: list[str] = []

    def ask(question: str) -> str:
        asked.append(question)
        return "y"  # create the portfolio, commit; the same fund's account, commit

    assert run([first, second], Options("Portfolio"), get_settings(), ask, out.append) == 2
    (confirm,) = [q for q in asked if q.startswith("Is this file from")]
    assert confirm.startswith(f"Is this file from {ms.PHX_FUND}")
    assert confirm.endswith(
        "? It's for the same fund, but starts at a balance none of its reports ended at. [y/N] "
    )
    assert any("booked as money out on that day" in line for line in out)


def _restated_rows(session: Session) -> list[tuple[date, D]]:
    rows = session.scalars(select(Transaction).where(Transaction.raw_action == RESTATED))
    return [(t.value_date, t.amount_ccy) for t in rows]


@pytest.mark.parametrize("order", list(itertools.permutations(["yearly", "q1", "page"])))
def test_every_import_order_ends_the_same(
    session: Session, settings: Settings, portfolio: Portfolio, order: tuple[str, ...]
) -> None:
    files = {
        "yearly": yearly(),
        "q1": quarterly(),  # starts at the 2024 closing: the restatement came after it
        "page": ReportFile("page.pdf", ms.phoenix_current_pdf(opening=D(184332))),
    }
    svc = service(session, settings, portfolio)
    account: Account | None = None
    for name in order:
        imp = svc.stage(files[name])
        if account is None:
            account = svc.create_account(imp.id, ms.PHX_FUND)
        else:
            svc.update(imp.id, account_id=account.id)
        if svc.preview(imp.id).conflicts:  # the first quarter, after the later page
            svc.discard(imp.id)
        else:
            svc.commit(imp.id)
    assert account is not None
    assert _restated_rows(session) == [(date(2025, 1, 1), D("-500.00"))]
    health = account_health(session, account)
    assert health.status == "ok", health.messages


def _reissued_2024(gains: D) -> ReportFile:
    """The 2024 yearly report issued again, its gains (and closing) changed."""
    moves = [
        ms.PhxMove(m.label, (D("3000.00"), D("4000.00"), gains)) if m.label.startswith("רווחים")
        else m
        for m in ms.PHX_MOVES
    ]  # fmt: skip
    return ReportFile(f"yearly_{gains}.pdf", ms._pdf(ms.phoenix_yearly_pages(moves=moves)))


def test_a_replaced_report_doesnt_count_as_the_previous_one(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    # The 2024 report reissued ₪500 lower, then a quarter starting where the reissue ends: no
    # restatement (the first issue's closing no longer holds).
    svc = service(session, settings, portfolio)
    first = commit_yearly(svc, yearly(), date(2024, 5, 1))
    reissue = svc.stage(_reissued_2024(D("4500.00")))
    svc.update(reissue.id, account_id=first.account_id)
    (estimated,) = svc.preview(reissue.id).estimated
    svc.update(reissue.id, row_dates={estimated.file_row_index: date(2024, 5, 1)})
    svc.commit(reissue.id)
    imp = svc.stage(_restated())
    svc.update(imp.id, account_id=first.account_id)
    assert not any("restated" in w for w in svc.preview(imp.id).warnings)
    svc.commit(imp.id)
    assert _restated_rows(session) == []
    account = session.get(Account, first.account_id)
    assert account is not None
    health = account_health(session, account)
    assert health.status == "ok", health.messages


def test_an_earlier_report_that_changes_the_restatement_says_so(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(_restated())
    account = svc.create_account(imp.id, ms.PHX_FUND)
    svc.commit(imp.id)
    # The 2024 report, committed after: its preview says what it does to the quarter.
    first = svc.stage(yearly())
    svc.update(first.id, account_id=account.id)
    (estimated,) = svc.preview(first.id).estimated
    svc.update(first.id, row_dates={estimated.file_row_index: date(2024, 5, 1)})
    assert (
        "q1.pdf starts ₪500.00 below this file's closing: the fund restated it; booked as money "
        "out on 01/01/2025"
    ) in svc.preview(first.id).warnings
    svc.commit(first.id)
    assert _restated_rows(session) == [(date(2025, 1, 1), D("-500.00"))]
    # Reissued to end where the quarter starts: the restated row goes.
    reissue = svc.stage(_reissued_2024(D("4500.00")))
    svc.update(reissue.id, account_id=account.id)
    (estimated,) = svc.preview(reissue.id).estimated
    svc.update(reissue.id, row_dates={estimated.file_row_index: date(2024, 5, 1)})
    assert (
        "q1.pdf then starts where this file ends: its restated row on 01/01/2025 goes"
    ) in svc.preview(reissue.id).warnings
    svc.commit(reissue.id)
    assert _restated_rows(session) == []
    health = account_health(session, account)
    assert health.status == "ok", health.messages


def test_the_report_holding_the_rows_is_the_next_one(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    # A rounded report for 2024, staged after the yearly report but committed before it, which
    # then replaces it; an earlier year imported after both still commits.
    def year_end(year: int, opening: D) -> ReportFile:
        pages = ms.phoenix_quarterly_pages(opening=opening)
        pages = [[line.replace("2025", str(year)) for line in page] for page in pages]
        pages = [
            [line.replace(f"31/03/{year}", f"31/12/{year}") for line in page] for page in pages
        ]
        return ReportFile(f"q4_{year}.pdf", ms._pdf(pages))

    svc = service(session, settings, portfolio)
    exact = svc.stage(yearly())
    account = svc.create_account(exact.id, ms.PHX_FUND)
    (estimated,) = svc.preview(exact.id).estimated
    svc.update(exact.id, row_dates={estimated.file_row_index: date(2024, 5, 1)})
    rounded = svc.stage(year_end(2024, D(100000)))
    svc.update(rounded.id, account_id=account.id)
    svc.commit(rounded.id)
    svc.commit(exact.id)
    earlier = svc.stage(year_end(2023, D(50000)))
    svc.update(earlier.id, account_id=account.id)
    svc.commit(earlier.id)  # the 2024 yearly report is the one recommitted, if any
    assert session.get(Import, earlier.id) is not None


# --- the older yearly reports: a restated opening, the employer's name, a day and two figures --


def _closing(
    opening: tuple[D, D, D], year: int, moves: list[ms.PhxMove], **kwargs: object
) -> tuple[D, D, D]:
    """The closing parts the generator's report states (read back from its closing row)."""
    pages = ms.phoenix_yearly_pages(opening=opening, year=year, moves=moves, **kwargs)  # type: ignore[arg-type]
    (row,) = [line for page in pages for line in page if line.startswith(f"31.12.{year} -יתרת")]
    figures = [
        D(x.replace(",", ""))
        for x in re.findall(r"-?\d{1,3}(?:,\d{3})*\.\d\d", row.split("המצטבר ל", 1)[1])
    ]
    return (figures[0], figures[1], figures[2])


ADJUSTMENT = (D("1000.00"), D("0.00"), D("500.00"))
NAME = 'חברה לדוגמה בע"מ'


def test_a_restated_year_opens_at_the_updated_balance() -> None:
    plain = parse(yearly())
    result = parse(yearly(adjustment=ADJUSTMENT))
    assert result.statement is not None and plain.statement is not None
    # The updated opening, 100,000 + 1,500; the adjustment is no row of its own, so the movements
    # are the same and the closing moves by the adjustment alone.
    assert (result.statement.opening, result.statement.closing) == (D("101500.00"), D("186332.00"))
    assert result.statement.printed_opening == D("100000.00")
    assert plain.statement.printed_opening is None
    assert [(t.raw_action, t.amount_ccy) for t in result.transactions] == [
        (t.raw_action, t.amount_ccy) for t in plain.transactions
    ]
    assert not any(t.raw_action == RESTATED for t in result.transactions)


def test_a_restated_year_alone_and_after_its_previous_report(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    first = _closing(ms.PHX_OPENING, 2023, ms.PHX_MOVES)
    svc = service(session, settings, portfolio)
    previous = commit_yearly(svc, yearly(year=2023), None)
    nxt = commit_yearly(svc, yearly(year=2024, opening=first, adjustment=ADJUSTMENT), None)
    rows = session.scalars(select(Transaction).where(Transaction.raw_action == RESTATED)).all()
    # Staging books the difference, money in, on the report's first day; the statement keeps the
    # previous closing as its opening so the reports chain.
    assert [(t.value_date, t.amount_ccy, t.type, t.import_id) for t in rows] == [
        (date(2024, 1, 1), D("1500.00"), TransactionType.CASH_DEPOSIT, nxt.id)
    ]
    assert nxt.summary_json["statement"]["opening"] == str(sum(first))  # type: ignore[index]
    assert previous.account_id == nxt.account_id
    account = session.get(Account, nxt.account_id)
    assert account is not None
    assert account_health(session, account).status == "ok"


def test_a_restated_year_alone_imports(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = commit_yearly(svc, yearly(adjustment=ADJUSTMENT), None)
    assert session.scalar(select(Transaction).where(Transaction.raw_action == RESTATED)) is None
    account = session.get(Account, imp.account_id)
    assert account is not None and account_health(session, account).status == "ok"


def test_the_employers_name_is_dropped() -> None:
    plain = parse(yearly())
    for kwargs in ({"employer": NAME}, {"employer": "חברה לדוגמה", "employer_wrap": 'בע"מ'}):
        named = parse(yearly(**kwargs))
        assert [(t.value_date, t.amount_ccy, t.raw) for t in named.transactions] == [
            (t.value_date, t.amount_ccy, t.raw) for t in plain.transactions
        ]
        assert "חברה" not in str([t.raw for t in named.transactions])


def test_deposits_of_a_day_and_two_figures() -> None:
    result = parse(yearly(short_deposits=True))
    deposits = [t for t in result.transactions if t.raw_action == "הפקדות כספים לחשבון"]
    assert [t.value_date for t in deposits] == [date(2024, m, 10) for m in range(1, 13)]
    # The total and the member's part, which is all of it: no salary month in the raw row.
    assert {t.amount_ccy for t in deposits} == {D("4166.00")}
    assert deposits[0].raw == {"label": "הפקדות כספים לחשבון", "member": "4166.00"}
    assert result.statement is not None and result.statement.closing == D("184832.00")


@pytest.mark.parametrize(
    ("file", "message"),
    [
        (lambda: yearly(adjustment=ADJUSTMENT, hide_deposits=1), "doesn't add up to the deposits"),
        (lambda: yearly(employer=NAME, hide_deposits=2), "doesn't add up to the deposits"),
        (lambda: yearly(short_deposits=True, hide_deposits=1), "columns don't match"),
    ],
)
def test_the_new_layouts_keep_the_deposit_checks(file: object, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        parse(file())  # type: ignore[operator]


NEW_DAMAGE = [
    (
        "doesn't lead to the updated",
        {"adjustment": ADJUSTMENT},
        lambda p: _edit(p, "1,000.000.00500.001,500.00", "1,000.000.00501.001,501.00"),
    ),
    ("without an updated", {"adjustment": ADJUSTMENT}, lambda p: _edit(p, "מעודכנת", None)),
    (
        "without an adjustment row",
        {"adjustment": ADJUSTMENT},
        lambda p: _edit(p, "התאמות ליתרת סגירה לשנה קודמת1,000", None),
    ),
    (
        "a layout not seen yet",
        {"short_deposits": True},
        lambda p: _edit(p, "10/02/2024", f"{NAME}10/02/2024"),
    ),
    (
        "expected a total and a part",
        {"short_deposits": True},
        lambda p: _edit(p, "10/02/20244,166.004,166.00", "10/02/20244,166.00"),
    ),
    (
        "expected a total and a part",
        {"short_deposits": True},
        lambda p: _edit(p, "10/02/20244,166.004,166.00", "10/02/20244,166.004,167.00"),
    ),
    (
        "columns don't match",
        {"short_deposits": True},
        lambda p: _edit(p, "10/02/20244,166.004,166.00", "10/02/20244,166.004,165.00"),
    ),
    (
        "expected salary, three parts",
        {"employer": NAME},
        lambda p: _edit(p, "1,666.004,166.00", "1,666.004,166.01"),
    ),
]


@pytest.mark.parametrize(("message", "kwargs", "damage"), NEW_DAMAGE)
def test_damaged_new_layouts_fail(message: str, kwargs: dict[str, object], damage: object) -> None:
    pages = damage(ms.phoenix_yearly_pages(**kwargs))  # type: ignore[operator, arg-type]
    with pytest.raises(ParseError, match=message):
        PhoenixYearly().parse(ReportFile("y.pdf", ms._pdf(pages)))


@pytest.mark.parametrize("order", ["forward", "backward"])
def test_the_older_reports_chain_and_the_empty_gap_is_bridged(
    session: Session, settings: Settings, portfolio: Portfolio, order: str
) -> None:
    """Three years in the three layouts (the employer's name, a restated opening with a day and
    two figures, then a transfer out that empties the fund), then a report that opens at zero
    more than a year later: one account, one covered stretch, the older history counted."""
    zero = (D(0), D(0), D(0))
    rest = ms.PHX_MOVES[1:]
    c1 = _closing(ms.PHX_OPENING, 2020, ms.PHX_MOVES, employer=NAME)
    o2 = tuple(a + b for a, b in zip(c1, (D("100.00"), D(0), D(0)), strict=True))
    c2 = _closing(o2, 2021, rest, short_deposits=True)  # type: ignore[arg-type]
    member = sum(d[3] + d[4] + d[5] for d in ms.PHX_DEPOSITS)
    out = ms.PhxMove(
        "כספים שהעברת מהחשבון",
        (
            -(c2[0] + member + sum(m.parts[0] for m in rest)),
            -(c2[1] + sum(m.parts[1] for m in rest)),
            -(c2[2] + sum(m.parts[2] for m in rest)),
        ),
    )
    files = [
        yearly(year=2020, employer=NAME),
        yearly(
            year=2021,
            opening=c1,
            adjustment=(D("100.00"), D(0), D(0)),
            moves=rest,
            short_deposits=True,
        ),
        yearly(year=2022, opening=c2, moves=[out, *rest], short_deposits=True),
        yearly(year=2025, opening=zero),
    ]
    svc = service(session, settings, portfolio)
    for file in files if order == "forward" else files[::-1]:
        imp = svc.stage(file)
        preview = svc.preview(imp.id)
        plan = decide(svc, imp.id, preview)
        if plan.decision is Decision.CREATE:
            svc.create_account(imp.id, preview.account_name or "Phoenix")
        else:
            assert plan.match is not None
            svc.update(imp.id, account_id=plan.match.account_id)
        svc.commit(imp.id)
    (account,) = session.scalars(select(Account)).all()
    assert _restated_rows(session) == [(date(2021, 1, 1), D("100.00"))]
    assert not session.scalars(
        select(Transaction).where(Transaction.type == TransactionType.UNKNOWN)
    ).all()
    health = account_health(session, account)
    assert [m.code for m in health.messages] == ["account_empty_between"], health.messages
    assert len(health.coverage.segments) == 1 and health.coverage.start == date(2020, 1, 1)


# --- review fixes: page headers, balance rows, names in errors, a part below the total -----------

SPLIT_LAYOUTS = [
    {},
    {"employer": NAME},
    {"short_deposits": True},
    {"short_deposits": True, "short_split": True},
]


@pytest.mark.parametrize("header", ["תאריך הדוח: 15/03/2025", "15/03/2025", "15/03/2025 עמוד"])
@pytest.mark.parametrize("layout", SPLIT_LAYOUTS)
def test_a_page_header_inside_the_deposits_table_is_no_row(
    layout: dict[str, object], header: str
) -> None:
    pages = ms.phoenix_yearly_pages(**layout)  # type: ignore[arg-type]
    first = pages[0]
    cut = next(i for i, line in enumerate(first) if "10/06/2024" in line)
    split = [first[:cut], [header, *first[cut:]], *pages[1:]]  # the table runs over two pages
    plain = PhoenixYearly().parse(ReportFile("y.pdf", ms._pdf(pages)))
    result = PhoenixYearly().parse(ReportFile("y.pdf", ms._pdf(split)))
    deposits = [t for t in result.transactions if t.raw_action == "הפקדות כספים לחשבון"]
    assert [t.value_date for t in deposits] == [date(2024, m, 10) for m in range(1, 13)]
    assert [(t.value_date, t.amount_ccy, t.raw) for t in result.transactions] == [
        (t.value_date, t.amount_ccy, t.raw) for t in plain.transactions
    ]
    assert sum(t.amount_ccy for t in deposits) == D("49992.00")


def test_a_row_with_figures_that_fits_no_layout_still_fails() -> None:
    pages = _edit(ms.phoenix_yearly_pages(), "10/02/2024", "15/03/2025 99.99 10/02/2024")
    with pytest.raises(ParseError, match="deposit row"):
        PhoenixYearly().parse(ReportFile("y.pdf", ms._pdf(pages)))


@pytest.mark.parametrize(
    ("kwargs", "damage"),
    [
        # an adjustment row, but its next balance row isn't the updated one
        ({"adjustment": ADJUSTMENT}, lambda p: _edit(p, "מעודכנת", "")),
        # three balance rows and no adjustment: the opening row twice
        ({}, lambda p: _dup(p, "31.12.2023 -יתרת")),
    ],
)
def test_three_balance_rows_only_with_the_checked_updated_opening(
    kwargs: dict[str, object], damage: object
) -> None:
    pages = damage(ms.phoenix_yearly_pages(**kwargs))  # type: ignore[operator, arg-type]
    with pytest.raises(ParseError, match=r"adjustment row without an updated|expected an opening"):
        PhoenixYearly().parse(ReportFile("y.pdf", ms._pdf(pages)))


@pytest.mark.parametrize(
    ("kwargs", "find"),
    [
        ({}, "10/02/2024"),  # after the day
        ({"employer": NAME}, "01/2024"),  # after the salary month
        ({"short_deposits": True}, "10/02/2024"),
    ],
)
def test_an_employers_name_is_in_no_part_of_an_error(kwargs: dict[str, object], find: str) -> None:
    pages = _edit(ms.phoenix_yearly_pages(**kwargs), find, find + "חברה")  # type: ignore[arg-type]
    with pytest.raises(ParseError) as caught:
        PhoenixYearly().parse(ReportFile("y.pdf", ms._pdf(pages)))
    error: BaseException | None = caught.value
    seen = 0
    while error is not None:  # the error, its cause and context, however deep
        seen += 1
        assert "חברה" not in str(error) + repr(error) + repr(error.args)
        error = error.__cause__ or error.__context__
    assert seen >= 1 and "deposit row" in str(caught.value)


def test_a_member_part_below_the_total() -> None:
    result = parse(yearly(short_deposits=True, short_split=True))
    deposits = [t for t in result.transactions if t.raw_action == "הפקדות כספים לחשבון"]
    assert {t.amount_ccy for t in deposits} == {D("4166.00")}
    assert {t.raw["member"] for t in deposits} == {"1200.00"}
    assert result.statement is not None and result.statement.closing == D("184832.00")


def test_the_remainder_must_match_the_movements_row() -> None:
    pages = _edit(
        ms.phoenix_yearly_pages(short_deposits=True, short_split=True),
        "14,400.0015,600.0019,992.0049,992.00",
        "14,400.0015,601.0019,992.0049,993.00",
    )
    with pytest.raises(ParseError, match="columns don't match"):
        PhoenixYearly().parse(ReportFile("y.pdf", ms._pdf(pages)))
