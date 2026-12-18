"""Phoenix managers' insurance policies: the yearly report parser (seven parts and their total,
wrapped labels, the disability part outside the savings, an adjusted opening, years without
deposits), detection, matching against the Phoenix pension funds, and the import flow of the
policy's years. Synthetic PDFs only."""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.api.previews import auto_steps
from tik.api.previews import question as account_question
from tik.config import Settings, get_settings
from tik.db.enums import AccountKind, Institution, PortfolioGroup, ReportCadence, TransactionType
from tik.db.migrate import migrate
from tik.db.models import Account, Import, Portfolio, Transaction
from tik.db.seed import SEED_MAPPINGS
from tik.db.session import open_database
from tik.importers.base import ParseError, ParseResult, ReportFile
from tik.importers.clal import logical
from tik.importers.detect import all_parsers, detect, parse_file
from tik.importers.mapping import MappingRule
from tik.importers.phoenix import RESTATED
from tik.importers.phoenix_policy import ACCOUNT_NAME, VOCABULARY, PhoenixPolicyYearly
from tik.ingest.assign import Decision, decide
from tik.ingest.staging import ImportService
from tik.reconcile.cadence import expected_cadence
from tik.reconcile.health import account_health

from .synthetic import make_synthetic as ms

RULES = [
    MappingRule(m.institution, m.raw_action, m.normalized_type, m.condition, m.description_regex)
    for m in SEED_MAPPINGS
]
TODAY = date(2026, 11, 1)
T = TransactionType
YEARS: list[dict[str, Any]] = [
    {},
    ms.PHX_POLICY_ADJUSTED,
    ms.PHX_POLICY_WITHDRAWN,
    ms.PHX_POLICY_MOVED,
]


def report(**kwargs: Any) -> ReportFile:
    return ReportFile(f"policy-{kwargs.get('year', 2022)}.pdf", ms.phoenix_policy_pdf(**kwargs))


def parse(file: ReportFile) -> ParseResult:
    return parse_file(file, RULES)


def damaged(mutate: Callable[[list[list[str]]], None], **kwargs: Any) -> ReportFile:
    pages = ms.phoenix_policy_pages(**kwargs)
    mutate(pages)
    return ReportFile("damaged.pdf", ms._pdf(pages))


def swap(old: str, new: str, page: int = 1) -> Callable[[list[list[str]]], None]:
    """Replace `old` in the first line of the page holding it."""

    def mutate(pages: list[list[str]]) -> None:
        i = next(i for i, line in enumerate(pages[page]) if old in line)
        pages[page][i] = pages[page][i].replace(old, new, 1)

    return mutate


def moves(at: int, **changes: Any) -> list[ms.PhxPolicyMove]:
    out = list(ms.PHX_POLICY_MOVES)
    out[at] = replace(out[at], **changes)
    return out


def total(result: ParseResult, kind: TransactionType) -> D:
    return sum((t.amount_ccy for t in result.transactions if t.type is kind), D(0))


# --- what is read -----------------------------------------------------------------------------


def test_a_year_with_deposits() -> None:
    result = parse(report())
    assert (result.period_from, result.period_to) == (date(2022, 1, 1), date(2022, 12, 31))
    assert result.institution is Institution.PHOENIX and result.account_name == ACCOUNT_NAME
    assert result.external_account_no is None and result.track_name is None
    assert result.statement is not None and not result.statement.rounded
    assert (result.statement.opening, result.statement.closing) == (D(19000), D("43816.60"))
    deposits = [t for t in result.transactions if t.type is T.CASH_DEPOSIT]
    assert [t.value_date for t in deposits] == [date(2022, m, 10) for m in range(1, 13)]
    assert {t.amount_ccy for t in deposits} == {D("2103.00")}  # with the disability part
    assert deposits[0].raw["salary_month"] == "12/2021"
    assert deposits[0].raw["columns"] == "500.00,650.00,833.00,120.00"
    assert total(result, T.FEE_MGMT) == D("-194.42")
    assert total(result, T.INSURANCE) == D("-1420.01")
    assert not [t for t in result.transactions if t.type is T.UNKNOWN]


def test_every_row_keeps_its_columns() -> None:
    """Also the fees and costs spread over the months, whose `parts` is their number of months."""
    result = parse(report())
    fees = [t for t in result.transactions if t.type is T.FEE_MGMT]
    assert {t.raw["columns"] for t in fees} == {"-50.00,0.00,0.00,-60.00,-70.00,-14.40,0.00"}
    assert {t.raw["parts"] for t in fees} == {"12"}
    assert all("columns" in t.raw for t in result.transactions)


def test_gains_are_booked_at_the_printed_total_with_the_years_rounding() -> None:
    """The total (1,195.00) is the parts (1,200.60) less the unused disability deposits (5.60);
    the total column misses the closing by 3 agorot."""
    result = parse(report())
    (gains,) = [t for t in result.transactions if t.type is T.FUND_RETURN]
    assert gains.raw["total"] == "1195.00" and gains.raw["rounding"] == "0.03"
    assert gains.amount_ccy == D("1195.03") and gains.value_date == date(2022, 12, 31)
    assert [w.code for w in result.warnings] == ["rounding_booked"]
    assert result.statement is not None
    moved = sum((t.amount_ccy for t in result.transactions), D(0))
    assert result.statement.opening + moved == result.statement.closing


def test_the_policy_number_is_never_kept() -> None:
    result = parse(report())
    assert "0000000000" not in repr(result)


def test_an_adjusted_opening_is_the_statements_opening() -> None:
    result = parse(report(**ms.PHX_POLICY_ADJUSTED))  # its deposits' total row is split, too
    assert result.statement is not None
    assert result.statement.opening == D("43816.60") + D(1900)
    assert result.statement.printed_opening == D("43816.60")
    plain = parse(report()).statement
    assert plain is not None and plain.printed_opening is None
    assert RESTATED not in {t.raw_action for t in result.transactions}  # staging books it
    assert total(result, T.FUND_RETURN) == D("-901.90") and not result.warnings


def test_a_withdrawal_in_a_year_without_deposits() -> None:
    result = parse(report(**ms.PHX_POLICY_WITHDRAWN))
    (out,) = [t for t in result.transactions if t.type is T.CASH_WITHDRAWAL]
    assert (out.raw_action, out.amount_ccy) == (ms.PHX_POLICY_WITHDRAWAL, D(-12000))
    assert (out.value_date, out.raw["date_basis"]) == (date(2024, 7, 1), "mid-period")
    assert not [t for t in result.transactions if t.type is T.CASH_DEPOSIT]


def test_a_transfer_out_closes_at_zero_and_ends_the_years_rows() -> None:
    result = parse(report(**ms.PHX_POLICY_MOVED))
    (out,) = [t for t in result.transactions if t.type is T.CASH_WITHDRAWAL]
    assert (out.raw_action, out.amount_ccy) == (ms.PHX_POLICY_OUT, D("-39905.10"))
    assert result.statement is not None and result.statement.closing == 0
    assert max(t.value_date for t in result.transactions) == out.value_date


def test_an_unseen_label_stays_unknown() -> None:
    new = ms.PhxPolicyMove("שורה חדשה", ms._policy_parts(-1, 0, 0, 0, 0, 0, 0))
    result = parse(report(moves=[*ms.PHX_POLICY_MOVES, new]))
    (unknown,) = [t for t in result.transactions if t.type is T.UNKNOWN]
    assert unknown.raw_action == "שורה חדשה"


def test_a_known_first_line_with_another_rest_stays_unknown() -> None:
    result = parse(damaged(swap("*זו", "אחרת")))
    assert {t.raw_action for t in result.transactions if t.type is T.UNKNOWN} == {
        "דמי ניהול שנגבו בשנה"
    }


# --- what fails -------------------------------------------------------------------------------

FEE = ms.PHX_POLICY_MOVES[1]
ADJUSTED = ms.PHX_POLICY_ADJUSTED


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        # A row's parts against its total: 0.02.
        ({"moves": moves(1, off=D("-0.03"))}, "parts don't add up to the total"),
        # The covers' costs together: 0.02.
        ({"moves": moves(4, off=D("-0.33"))}, "parts don't add up to the totals"),
        # The gains' parts less their total is the unused disability money: 0.02.
        ({"moves": moves(0, off=D("-5.57"))}, "unused disability deposits"),
        ({"moves": moves(0, off=D(0))}, "unused disability deposits"),
        ({"moves": ms.PHX_POLICY_MOVES[1:]}, "unused disability deposits"),
        # More cover than the deposits paid.
        (
            {"moves": moves(3, parts=ms._policy_parts(0, 0, 0, 0, 0, -1000, 0))},
            "cost more than its deposits",
        ),
        # The total column: 0.05 (the fee and the costs 0.04, the gains 0.02).
        (
            {
                "moves": [
                    replace(ms.PHX_POLICY_MOVES[0], off=D("-5.62")),
                    *moves(4, off=D("-0.32"))[1:],
                ]
            },
            "don't add up to the change in balance",
        ),
        # Rounding and no gains row to book it into.
        (
            {
                "months": range(0),
                "late": None,
                "moves": [ms.PhxPolicyMove(FEE.label, ms._policy_parts(-5, 0, 0, 0, 0, 0, 0),
                                           D("0.01"))],
            },
            "no gains row",
        ),
        # Disability money in the savings balance.
        ({"opening": ms._policy_parts(5000, 0, 0, 6000, 8000, 7, 0)}, "holds disability cover"),
    ],
)  # fmt: skip
def test_the_tolerances(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ParseError, match=message):
        parse(report(**kwargs))


def test_rounding_at_the_limits_is_accepted() -> None:
    """The row and cost limits (0.02 each) together with the gains' own agora: 0.05."""
    limit = [
        replace(ms.PHX_POLICY_MOVES[0], off=D("-5.61")),
        *moves(4, off=D("-0.32"))[1:],
    ]
    result = parse(report(moves=limit))
    (gains,) = [t for t in result.transactions if t.type is T.FUND_RETURN]
    assert gains.raw["rounding"] == "0.05"


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        # A savings part off by an agora (and its total with it).
        (swap("11,250.1", "11,250.2"), "parts don't add up"),
        (swap("11,250.100.000.0014,140.20", "11,250.110.000.0014,140.19"), "column 1 doesn't"),
        (swap("5,000.000.00", "5,000.00"), "expected 7 parts"),
        (swap("31/12/21", "30/12/21"), "isn't dated at the period's start"),
        (swap("31/12/22", "31/12/23"), "isn't dated at the period's start"),
        (swap("31/12/22", ""), "isn't dated"),
        (swap("31.12.2022", "31.12.2023", page=0), "isn't one year"),
        (swap("10/01/2022", "10/01/2021", page=0), "outside the report's year"),
        (swap("120.00", "120.01", page=0), r"deposit row \d+: the parts"),
        (swap("10,000.00", "", page=0), "expected salary, 4 parts"),
        (swap("10/01/2022", "10/01/", page=0), "unknown layout"),
        (swap('סה"כ6,000.00', 'סה"כ6,000.01'), "its total row"),
        (swap('סה"כ6,000.00', "סך" + "6,000.00"), "unknown layout"),
        (lambda pages: pages[0].pop(-2), "its total row"),  # a deposit row is missing
        (lambda pages: pages[1].append(ms.POLICY_DEPOSITS), None),  # text after the table is fine
        (lambda pages: pages[1].append(". תנועות ויתרות כספים בפוליסה"), "more than one policy"),
    ],
)
def test_a_damaged_report(mutate: Callable[[list[list[str]]], None], message: str | None) -> None:
    if message is None:
        assert parse(damaged(mutate)).statement is not None
        return
    with pytest.raises(ParseError, match=message):
        parse(damaged(mutate))


def test_the_deposits_table_must_be_the_movements_deposits() -> None:
    def fewer(pages: list[list[str]]) -> None:
        """A table that adds up to its own total row, one deposit short of the movements."""
        pages[1][:] = [line for line in pages[1] if not line.startswith("10/12/2022")]
        sums = "".join(ms._money(11 * v) for v in (*ms.PHX_POLICY_DEPOSIT, D("2103.00")))
        at = next(i for i, line in enumerate(pages[1]) if line.startswith('סה"כ6'))
        pages[1][at] = 'סה"כ' + sums

    with pytest.raises(ParseError, match="add up to the deposits total"):
        parse(damaged(fewer))

    def other_part(pages: list[list[str]]) -> None:
        """The movements put the first part's deposits in another column."""
        at = next(i for i, line in enumerate(pages[1]) if line.startswith("הפקדות כספים"))
        pages[1][at] = pages[1][at].replace("6,000.000.00", "0.006,000.00", 1)
        at = len(pages[1]) - 3
        pages[1][at] = pages[1][at].replace("11,250.100.00", "5,250.106,000.00", 1)

    with pytest.raises(ParseError, match="parts aren't the movements table's"):
        parse(damaged(other_part))


def test_a_deposits_table_without_an_end_fails() -> None:
    none = ms.PHX_POLICY_WITHDRAWN
    with pytest.raises(ParseError, match="total row was not found"):
        parse(damaged(lambda pages: pages[0].pop(), **none))
    with pytest.raises(ParseError, match="unreadable amounts"):
        parse(damaged(lambda pages: pages[1].remove("01/20000.00") or pages[1].insert(
            pages[1].index('סה"כ') + 1, "01/20005.00"), **ADJUSTED))  # fmt: skip


def _at(page: list[str], start: str, nth: int = 0) -> int:
    return [i for i, line in enumerate(page) if line.startswith(start)][nth]


def test_rows_out_of_place_fail() -> None:
    def before_opening(pages: list[list[str]]) -> None:
        at = _at(pages[1], "יתרת החיסכון")
        pages[1].insert(at, pages[1][_at(pages[1], "הפקדות כספים")])

    def after_closing(pages: list[list[str]]) -> None:
        pages[1].insert(len(pages[1]) - 1, pages[1][_at(pages[1], "הפקדות כספים")])

    def no_closing(pages: list[list[str]]) -> None:
        at = _at(pages[1], "יתרת החיסכון", 1)
        del pages[1][at : at + 2]

    for mutate, message in (
        (before_opening, "before the opening"),
        (after_closing, "after the closing"),
        (no_closing, "an opening and a closing"),
    ):
        with pytest.raises(ParseError, match=message):
            parse(damaged(mutate))


def test_an_adjustment_must_lead_to_the_adjusted_opening() -> None:
    def off(pages: list[list[str]]) -> None:
        at = _at(pages[1], "התאמות ליתרת")
        pages[1][at] = pages[1][at].replace("480.00", "481.00").replace("1,900.00", "1,901.00")

    def not_updated(pages: list[list[str]]) -> None:
        at = _at(pages[1], "-המצטבר מעודכנת")
        pages[1][at] = "-המצטבר ל"

    def without_balance(pages: list[list[str]]) -> None:
        at = _at(pages[1], "יתרת החיסכון", 1)
        del pages[1][at : at + 3]

    def late(pages: list[list[str]]) -> None:
        at = _at(pages[1], "התאמות ליתרת")
        rows = pages[1][at : at + 2]
        pages[1][_at(pages[1], "דמי ניהול") : _at(pages[1], "דמי ניהול")] = rows

    for mutate, message in (
        (off, "don't lead to the adjusted"),
        (not_updated, "without its adjustment"),
        (without_balance, "without the adjusted opening"),
        (late, "after the movements has begun"),
    ):
        with pytest.raises(ParseError, match=message):
            parse(damaged(mutate, **ADJUSTED))


# --- detection --------------------------------------------------------------------------------


def test_detection_is_exclusive_in_both_directions() -> None:
    for year in YEARS:
        file = report(**year)
        assert isinstance(detect(file), PhoenixPolicyYearly)
        assert [type(p) for p in all_parsers() if p.detect(file) > 0] == [PhoenixPolicyYearly]
    others = [build for name, build in ms.FILES.items()
              if name.endswith(".pdf") and not name.startswith("phoenix_policy")]  # fmt: skip
    assert len(others) >= 9  # Phoenix's and Clal's pension reports, Clal's policy
    for build in others:
        assert PhoenixPolicyYearly().detect(ReportFile("other.pdf", build())) == 0


def test_another_insurers_policy_or_no_movements_isnt_claimed() -> None:
    def insurer(pages: list[list[str]]) -> None:
        pages[0][:] = [line.replace("הפניקס", "אחרת") for line in pages[0]]

    assert PhoenixPolicyYearly().detect(damaged(insurer)) == 0
    assert PhoenixPolicyYearly().detect(damaged(swap("תנועות ויתרות", "תנועות"))) == 0
    reading = [[logical(line) for line in page] for page in ms.policy_yearly_pages()]
    assert PhoenixPolicyYearly().detect(ReportFile("clal.pdf", ms._pdf(reading))) == 0


def test_the_vocabulary_names_the_labels() -> None:
    assert "תנועות ויתרות כספים בפוליסה" in VOCABULARY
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
def service(session: Session, settings: Settings) -> ImportService:
    portfolio = Portfolio(name="Test Portfolio")
    session.add(portfolio)
    session.flush()
    return ImportService(session, settings, portfolio.id, today=TODAY)


def commit(svc: ImportService, file: ReportFile) -> tuple[Decision, Account]:
    """Import a file into the account `decide()` gives, as the real flow does."""
    imp = svc.stage(file)
    preview = svc.preview(imp.id)
    plan = decide(svc, imp.id, preview)
    if plan.decision is Decision.CREATE:
        svc.create_account(imp.id, preview.account_name or "")
    else:
        assert plan.match is not None
        svc.update(imp.id, account_id=plan.match.account_id)
    svc.commit(imp.id)
    account = svc.session.get(Account, imp.account_id)
    assert account is not None
    return plan.decision, account


@pytest.mark.parametrize("order", list(itertools.permutations(range(4))))
def test_the_years_make_one_account_in_any_order(
    session: Session, service: ImportService, order: tuple[int, ...]
) -> None:
    for n in order:
        _, account = commit(service, report(**YEARS[n]))
    assert [a.id for a in session.scalars(select(Account))] == [account.id]
    assert account.account_kind is AccountKind.PENSION and account.display_name == ACCOUNT_NAME
    assert account.group is PortfolioGroup.RETIREMENT
    rows = session.scalars(select(Transaction).where(Transaction.account_id == account.id)).all()
    (restated,) = [t for t in rows if t.raw_action == RESTATED]
    assert (restated.value_date, restated.type) == (date(2023, 1, 1), T.CASH_DEPOSIT)
    assert restated.amount_ccy == D(1900)
    # The late deposit (dated inside the first year) is never a row: it came in the adjustment.
    assert date(2022, 12, 30) not in {t.value_date for t in rows}
    assert D(19000) + sum(t.amount_ccy for t in rows) == 0  # closes empty
    health = account_health(session, account)
    assert health.status == "ok", health.messages
    # Only its yearly report is read, so that is the report it expects (old#417), unlike the
    # company's pension fund.
    assert account.report_cadence is None
    assert expected_cadence(session, account) is ReportCadence.YEARLY
    assert health.cadence is ReportCadence.YEARLY


# --- a policy and a pension fund of one company -------------------------------------------------


def pdf(name: str, data: bytes) -> ReportFile:
    return ReportFile(name, data)


def phoenix_files() -> tuple[list[ReportFile], list[ReportFile]]:
    """The policy's years and two of the pension fund. The first file of each opens the same day
    at the same balance, the policy's second meets its first's balance, and its third doesn't."""
    policy = [report(**YEARS[n]) for n in (2, 3, 0, 1)]
    first = pdf(
        "fund-1.pdf", ms.phoenix_yearly_pdf(opening=(D("10000.00"), D("20000.00"), D("20615.10")))
    )
    closing = parse(first).statement
    assert closing is not None
    second = ms.phoenix_yearly_pdf(year=2025, opening=(closing.closing, D(0), D(0)))
    return policy, [first, pdf("fund-2.pdf", second)]


def clal_files() -> tuple[list[ReportFile], list[ReportFile]]:
    policy = [
        pdf("policy-2.pdf", ms._policy_second_year()),
        pdf("policy-1.pdf", ms.policy_yearly_pdf()),
        pdf("policy-3.pdf", ms._policy_third_year()),
    ]
    kwargs: dict[str, Any] = {"year": 2024, "opening": (D("79920.85"), D(0), D(0))}
    closing = ms.clal_yearly_closing(**kwargs)
    return policy, [
        pdf("fund-1.pdf", ms.clal_yearly_pdf(**kwargs)),
        pdf("fund-2.pdf", ms.clal_yearly_pdf(year=2025, opening=closing)),
    ]


COMPANIES = pytest.mark.parametrize("files", [phoenix_files, clal_files], ids=["phoenix", "clal"])
Files = Callable[[], tuple[list[ReportFile], list[ReportFile]]]


@COMPANIES
@pytest.mark.parametrize("policy_first", [True, False])
def test_a_policy_and_a_pension_fund_never_share_an_account(
    session: Session, service: ImportService, files: Files, policy_first: bool
) -> None:
    """Even when both state the same balance on the same day, whichever comes first."""
    policies, funds = files()
    policy, pension = policies[0], funds[0]
    a, b = parse(pension), parse(policy)
    assert a.statement is not None and b.statement is not None
    assert (a.period_from, a.statement.opening) == (b.period_from, b.statement.opening)
    first, second = (policy, pension) if policy_first else (pension, policy)
    _, one = commit(service, first)
    staged = service.preview(service.stage(second).id)
    assert staged.matches == []
    plan = decide(service, staged.import_id, staged)
    assert plan.decision is Decision.CREATE and plan.candidates == []
    other = service.create_account(staged.import_id, staged.account_name or "")
    service.commit(staged.import_id)
    policy_account, fund_account = (one, other) if policy_first else (other, one)
    # Each product's next files find their own account: by balance, then by name.
    assert commit(service, policies[1]) == (Decision.ASSIGN, policy_account)
    assert commit(service, policies[2]) == (Decision.CONFIRM, policy_account)
    # Only the policy expects a yearly report; the pension fund keeps its quarterly one.
    assert expected_cadence(session, policy_account) is ReportCadence.YEARLY
    assert expected_cadence(session, fund_account) is ReportCadence.QUARTERLY
    assert commit(service, funds[1]) == (Decision.ASSIGN, fund_account)


@COMPANIES
@pytest.mark.parametrize("order", ["policy first", "fund first", "mixed"])
def test_both_products_uploaded_together_make_two_accounts(
    session: Session, service: ImportService, files: Files, order: str
) -> None:
    """All staged before any is committed, as one upload does: the first file of each product
    makes its account, and the rest are only ever offered their own product's."""
    policies, funds = files()
    upload = {
        "policy first": [*policies, *funds],
        "fund first": [*funds, *policies],
        "mixed": [policies[0], funds[0], policies[1], funds[1], *policies[2:]],
    }[order]
    staged: list[Import] = []
    for file in upload:
        imp = service.stage(file)
        auto_steps(service, imp, file)
        staged.append(imp)

    def product(imp: Import) -> str:
        return str((imp.summary_json or {})["account_name"])

    made = {product(i): i.account_id for i in staged if i.account_id is not None}
    assert len(made) == len(set(made.values())) == 2
    # Committed one by one, with the question each still asks answered as the user would.
    for imp in staged:
        for other in staged:
            question = account_question(service, other, service.preview(other.id)) if (
                other.account_id is None) else None  # fmt: skip
            if question is not None:
                own = made[product(other)]
                assert [c.account_id for c in question.candidates] in ([], [own])
                assert question.suggested_account_id in (None, own)
                assert question.decision != "create"
        if imp.account_id is None:
            service.update(imp.id, account_id=made[product(imp)])
        service.commit(imp.id)
    accounts = session.scalars(select(Account)).all()
    assert {a.id for a in accounts} == set(made.values())
    assert all(i.account_id == made[product(i)] for i in staged)
    for account in accounts:
        health = account_health(session, account)
        assert health.status == "ok", health.messages
