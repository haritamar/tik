"""An unreported period: a pension account with no report between two reports gets the gap
estimated and labelled (reconcile/unreported.py). Synthetic Clal PDFs."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.analytics.flows import View
from tik.analytics.market import Market
from tik.analytics.report import portfolio_report
from tik.config import Settings, get_settings
from tik.db.enums import ImportStatus, ReportKind, TransactionType
from tik.db.migrate import migrate
from tik.db.models import Account, Import, Portfolio, Transaction
from tik.db.session import open_database
from tik.importers.base import ReportFile
from tik.importers.manual import CORRECTION_ACTION, CORRECTION_VERSION, HISTORY_ACTION
from tik.importers.phoenix import RESTATED
from tik.ingest.estimates import _official
from tik.ingest.staging import ImportService
from tik.reconcile.health import account_health
from tik.reconcile.transfers import suggest_cash_pairs
from tik.reconcile.unreported import (
    ESTIMATE,
    OWNER,
    UNREPORTED_DEPOSIT,
    UNREPORTED_PARSER,
    UNREPORTED_RETURN,
    Gap,
    _rows,
    derive_unreported,
    derived_gaps,
    find_gaps,
    live_reports,
)

from .synthetic import make_synthetic as ms

T = TransactionType
TODAY = date(2026, 11, 1)
CLOSING_2023 = ms.clal_yearly_closing()  # parts; their sum is the report's closing, 94,868.85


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


def yearly(year: int, opening: ms.Parts = (D(0), D(0), D(0)), **kwargs: object) -> ReportFile:
    return ReportFile(f"y{year}.pdf", ms.clal_yearly_pdf(year=year, opening=opening, **kwargs))


def raised(by: D) -> ms.Parts:
    """The 2023 closing with `by` more (or less) in the member's part: where a later report
    opens when the balance jumped by that in between."""
    return (CLOSING_2023[0] + by, CLOSING_2023[1], CLOSING_2023[2])


def commit(svc: ImportService, file: ReportFile, account: Account | None = None) -> Account:
    imp = svc.stage(file)
    if account is None:
        account = svc.create_account(imp.id, ms.CLAL_FUND)
    else:
        svc.update(imp.id, account_id=account.id)
    svc.commit(imp.id)
    return account


def service(session: Session, settings: Settings, portfolio: Portfolio) -> ImportService:
    return ImportService(session, settings, portfolio.id, today=TODAY)


def estimated(session: Session) -> list[Transaction]:
    return [
        t
        for t in session.scalars(
            select(Transaction).order_by(Transaction.value_date, Transaction.id)
        )
        if (t.raw_json or {}).get("estimate") == ESTIMATE
    ]


def correction(*rows: str, institution: str = "clal") -> ReportFile:
    head = ["tik manual history,1", f"institution,{institution}", "kind,correction"]
    cols = "date,action,security,name,quantity,price,currency,amount,fee,tax,note"
    return ReportFile("c.csv", ("\n".join([*head, "", cols, *rows]) + "\n").encode("utf-8-sig"))


def two_reports(
    session: Session, settings: Settings, portfolio: Portfolio, by: D = D("40000")
) -> tuple[ImportService, Account]:
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    commit(svc, yearly(2025, raised(by)), account)
    return svc, account


# --- the estimate -----------------------------------------------------------------------------


def test_the_gap_is_booked_as_average_deposits_and_the_rest_as_return(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    _, account = two_reports(session, settings, portfolio)
    rows = estimated(session)
    deposits = [t for t in rows if t.raw_action == UNREPORTED_DEPOSIT]
    # 2023's ten deposits of 3,125 fall in ten months; 2024 has twelve months.
    assert [t.value_date for t in deposits] == [
        date(2024, m, 1).replace(day=d)
        for m, d in zip(range(1, 13), (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31), strict=True)
    ]
    assert {t.amount_ccy for t in deposits} == {D("3125.00")} and {t.type for t in deposits} == {
        T.CASH_DEPOSIT
    }
    (gain,) = [t for t in rows if t.raw_action == UNREPORTED_RETURN]
    assert (gain.type, gain.value_date, gain.amount_ccy) == (
        T.FUND_RETURN,
        date(2024, 12, 31),
        D("2500.00"),  # the 40,000 jump less 12 x 3,125
    )
    assert gain.raw_json["basis"] == "average deposits"
    assert gain.raw_json["date_within"] == "2024-01-01/2024-12-31"
    assert gain.account_id == account.id
    (imp,) = session.scalars(select(Import).where(Import.parser_version == UNREPORTED_PARSER))
    assert imp.report_kind is None and imp.status is ImportStatus.COMMITTED


def test_a_fall_in_the_balance_is_a_negative_return(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    two_reports(session, settings, portfolio, by=D("-1000"))
    (gain,) = [t for t in estimated(session) if t.raw_action == UNREPORTED_RETURN]
    assert gain.amount_ccy == D("-38500.00")  # -1,000 less 37,500 of deposits


def test_no_deposits_in_the_previous_report_means_all_return(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023, deposits=[]))
    closing = ms.clal_yearly_closing(deposits=[])
    commit(svc, yearly(2025, (closing[0] + D(900), closing[1], closing[2])), account)
    rows = estimated(session)
    assert [t.raw_action for t in rows] == [UNREPORTED_RETURN]
    assert rows[0].amount_ccy == D("900.00")


def test_a_gap_over_twelve_months_is_not_estimated(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    commit(svc, yearly(2026, raised(D(1))), account)  # 2024 and 2025 are missing
    assert estimated(session) == []
    assert derived_gaps(session, account.id) == []
    codes = [m.code for m in account_health(session, account).messages]
    assert not any(c.startswith("unreported_period") for c in codes)
    (left_out,) = [
        m
        for m in account_health(session, account).messages
        if m.code == "reports_left_out_of_coverage"
    ]
    assert (left_out.params["start"], left_out.params["end"]) == ("2023-01-01", "2023-12-31")
    assert (left_out.params["gap_start"], left_out.params["gap_end"]) == (
        "2024-01-01",
        "2025-12-31",
    )


def test_the_months_split_to_the_agora() -> None:
    gap = Gap(1, date(2024, 2, 10), date(2024, 4, 20), "average deposits", D("500"), D("100.00"))
    rows = _rows(gap, D(0))
    assert [(r[2], r[3]) for r in rows[:3]] == [
        (date(2024, 2, 29), D("33.33")),
        (date(2024, 3, 31), D("33.33")),
        (date(2024, 4, 20), D("33.34")),  # the remainder, at the gap's last day
    ]
    assert rows[3] == (UNREPORTED_RETURN, T.FUND_RETURN, date(2024, 4, 20), D("400.00"))


def test_the_rows_are_nobodys_transfer_side(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    two_reports(session, settings, portfolio)
    assert all(not _official(t) for t in estimated(session))
    assert suggest_cash_pairs(session, portfolio.id) == []


# --- health and reports -----------------------------------------------------------------------


def test_health_warns_and_the_account_is_covered_from_the_first_report(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    _, account = two_reports(session, settings, portfolio)
    health = account_health(session, account)
    assert health.status == "warning", [m.text for m in health.messages]
    (note,) = health.messages
    assert note.code == "unreported_period_estimated"
    assert (note.params["start"], note.params["end"]) == ("2024-01-01", "2024-12-31")
    assert len(health.coverage.segments) == 1 and health.coverage.start == date(2023, 1, 1)


def test_the_report_labels_the_estimate_and_includes_the_account(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    two_reports(session, settings, portfolio)
    report = portfolio_report(
        session, Market(session, portfolio.id), portfolio, date(2025, 12, 31), "ILS", View.NET
    )
    assert not report.problems
    (line,) = report.lines
    assert "includes an estimated unreported period (01/01/2024-31/12/2024)" in line.notes
    assert report.total is not None and "an unreported period estimated" in report.total.name


# --- derived: any order, and gone with a covering report --------------------------------------


def snapshot(session: Session) -> list[tuple[date, str, D]]:
    return [(t.value_date, t.raw_action, t.amount_ccy) for t in estimated(session)]


def test_either_import_order_ends_the_same(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    two_reports(session, settings, portfolio)
    first = snapshot(session)
    assert len(first) == 13
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    svc = service(session, settings, other)
    account = commit(svc, yearly(2025, raised(D("40000"))))
    assert estimated_for(session, account) == []  # nothing before it to bridge from yet
    commit(svc, yearly(2023), account)
    assert [
        (t.value_date, t.raw_action, t.amount_ccy) for t in estimated_for(session, account)
    ] == first


def estimated_for(session: Session, account: Account) -> list[Transaction]:
    return [t for t in estimated(session) if t.account_id == account.id]


@pytest.mark.parametrize("order", list(itertools.permutations([2023, 2024, 2025])))
def test_a_report_covering_the_gap_removes_the_estimate(
    session: Session, settings: Settings, portfolio: Portfolio, order: tuple[int, ...]
) -> None:
    """2023 and 2025 leave 2024 to estimate; the missing yearly report, whenever it comes,
    takes the derived import and its rows away and leaves no unreported-period warning."""
    closing_2024 = ms.clal_yearly_closing(year=2024, opening=CLOSING_2023)
    files = {
        2023: yearly(2023),
        2024: yearly(2024, CLOSING_2023),
        2025: yearly(2025, closing_2024),
    }
    svc = service(session, settings, portfolio)
    account: Account | None = None
    for n, year in enumerate(order):
        account = commit(svc, files[year], account)
        have = {2023, 2025} <= set(order[: n + 1]) and 2024 not in order[: n + 1]
        assert bool(estimated(session)) is have
    assert account is not None
    assert estimated(session) == []
    imports = session.scalars(select(Import).where(Import.parser_version == UNREPORTED_PARSER))
    assert imports.all() == []
    codes = [m.code for m in account_health(session, account).messages]
    assert not any(c.startswith("unreported_period") for c in codes)
    assert "reports_left_out_of_coverage" not in codes


def test_an_estimate_follows_a_reimported_neighbour(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc, account = two_reports(session, settings, portfolio)
    later = svc.stage(yearly(2025, raised(D("42000"))))
    svc.update(later.id, account_id=account.id)
    svc.commit(later.id)
    (gain,) = [t for t in estimated(session) if t.raw_action == UNREPORTED_RETURN]
    assert gain.amount_ccy == D("4500.00")
    assert (
        len(session.scalars(select(Import).where(Import.parser_version == UNREPORTED_PARSER)).all())
        == 1
    )


# --- the owner's deposits ---------------------------------------------------------------------

PAYSLIPS = ("15/03/2024,deposit,,,,,ILS,3000,,,", "15/06/2024,deposit,,,,,ILS,3500,,,")


@pytest.mark.parametrize("corrections_first", [True, False])
def test_the_owners_deposits_replace_the_estimated_ones(
    session: Session, settings: Settings, portfolio: Portfolio, corrections_first: bool
) -> None:
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    if corrections_first:
        commit(svc, correction(*PAYSLIPS), account)
    commit(svc, yearly(2025, raised(D("40000"))), account)
    if not corrections_first:
        assert len([t for t in estimated(session) if t.raw_action == UNREPORTED_DEPOSIT]) == 12
        commit(svc, correction(*PAYSLIPS), account)
    rows = estimated(session)
    assert [t.raw_action for t in rows] == [UNREPORTED_RETURN]
    assert rows[0].amount_ccy == D("33500.00")  # 40,000 less 3,000 and 3,500
    assert rows[0].raw_json["basis"] == OWNER
    (gap,) = derived_gaps(session, account.id)
    assert gap.basis == OWNER
    health = account_health(session, account)
    assert [m.code for m in health.messages] == ["unreported_period_gain_estimated"]
    assert health.status == "warning"
    # Replacing the corrections file re-derives it.
    commit(svc, correction("15/03/2024,deposit,,,,,ILS,1000,,,"), account)
    (gain,) = estimated(session)
    assert gain.amount_ccy == D("39000.00")


def history(covers: str, *rows: str) -> ReportFile:
    head = ["tik manual history,1", "institution,clal", f"covers,{covers}"]
    cols = "date,action,security,name,quantity,price,currency,amount,fee,tax,note"
    return ReportFile("h.csv", ("\n".join([*head, "", cols, *rows]) + "\n").encode("utf-8-sig"))


@pytest.mark.parametrize(
    "order", [("history", 2023, 2025), ("history", 2025, 2023), (2025, "history", 2023)]
)
def test_manual_history_left_in_a_gap_is_the_owners_deposits(
    session: Session, settings: Settings, portfolio: Portfolio, order: tuple[str | int, ...]
) -> None:
    """The 2023 report arrives after a history file that runs over 2023 and 2024: it replaces the
    2023 rows, and those of 2024 are the gap's own deposits, not money on top of the estimate."""
    from tik.ingest.rebuild import rebuild

    opening = raised(D("40000"))
    files: dict[str | int, ReportFile] = {
        2023: yearly(2023),
        2025: yearly(2025, opening),
        "history": history("01/01/2023,31/12/2024", "15/05/2023,deposit,,,,,ILS,700,,,",
                           "15/03/2024,deposit,,,,,ILS,5000,,,"),
    }  # fmt: skip
    account = commit_all(service(session, settings, portfolio), [files[name] for name in order])

    def check() -> None:
        (typed,) = [r for r in balance_rows(session) if r[1].startswith(HISTORY_ACTION)]
        assert (typed[0], typed[2]) == (date(2024, 3, 15), D(5000))
        (gain,) = estimated(session)  # no estimated deposits beside the typed one
        assert (gain.raw_action, gain.amount_ccy) == (UNREPORTED_RETURN, D("35000.00"))
        # The rows before 2025 add up to what its report opens with.
        before = [amount for day, _, amount in balance_rows(session) if day < date(2025, 1, 1)]
        assert sum(before, D(0)) == sum(opening, D(0))
        health = account_health(session, account)
        assert [m.code for m in health.messages] == ["unreported_period_gain_estimated"]

    check()
    session.commit()
    rebuild(session, settings)
    session.expire_all()
    check()


@pytest.mark.parametrize("kind", ["history", "correction"])
def test_a_typed_row_in_another_currency_fails_health(
    session: Session, settings: Settings, portfolio: Portfolio, kind: str
) -> None:
    """Dollars can't be taken off a jump in shekels: said, rather than valued wrong."""
    row = "15/03/2024,deposit,,,,,USD,1000,,,"
    later = yearly(2025, raised(D("40000")))
    files = (
        [history("01/01/2023,31/12/2024", row), yearly(2023), later]
        if kind == "history"
        else [yearly(2023), later, correction(row)]
    )
    account = commit_all(service(session, settings, portfolio), files)
    assert sum(t.amount_ccy for t in estimated(session)) == D(40000)  # as with nothing typed
    health = account_health(session, account)
    assert health.status == "fail"
    assert "report_starts_away" in [m.code for m in health.messages]


@pytest.mark.parametrize("prefix", [HISTORY_ACTION, CORRECTION_ACTION])
def test_typed_rows_count_by_their_action_whatever_file_holds_them(
    session: Session, settings: Settings, portfolio: Portfolio, prefix: str
) -> None:
    """A batch of added rows can hold both kinds, and has no period of its own."""
    _, account = two_reports(session, settings, portfolio)
    batch = Import(
        portfolio_id=portfolio.id, account_id=account.id, institution=account.institution,
        report_kind=ReportKind.TRANSACTIONS, file_name="added.json", file_sha256="a" * 64,
        raw_path="x", imported_at=datetime.now(UTC), parser_version="manual-added-1",
        status=ImportStatus.COMMITTED, summary_json={},
    )  # fmt: skip
    session.add(batch)
    session.flush()
    session.add(
        Transaction(
            account_id=account.id, import_id=batch.id, fingerprint="added",
            value_date=date(2024, 3, 15), type=T.CASH_DEPOSIT, raw_action=f"{prefix}deposit",
            currency="ILS", amount_ccy=D(5000), amount_ils=D(5000), raw_json={},
        )
    )  # fmt: skip
    session.flush()
    derive_unreported(session, portfolio.id)
    assert [(t.raw_action, t.amount_ccy) for t in estimated(session)] == [
        (UNREPORTED_RETURN, D("35000.00"))
    ]


def test_a_rebuild_derives_the_estimate_again(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    from tik.ingest.rebuild import rebuild

    two_reports(session, settings, portfolio)
    session.commit()
    before = snapshot(session)
    assert len(before) == 13
    rebuild(session, settings)
    session.expire_all()
    assert snapshot(session) == before
    imports = session.scalars(select(Import).where(Import.parser_version == UNREPORTED_PARSER))
    assert len(imports.all()) == 1


# --- a fund that was empty -----------------------------------------------------------------------


def empty_between(
    session: Session, settings: Settings, portfolio: Portfolio, order: str
) -> Account:
    """A fund that moved everything out in 2020 and had money again from 2023, more than twelve
    months later: its reports close and open at zero."""
    files = [yearly(2020, close_out=True), yearly(2023)]
    svc = service(session, settings, portfolio)
    account: Account | None = None
    for file in files if order == "forward" else files[::-1]:
        account = commit(svc, file, account)
    assert account is not None
    return account


@pytest.mark.parametrize("order", ["forward", "backward"])
def test_a_gap_between_two_zero_balances_is_bridged_without_rows(
    session: Session, settings: Settings, portfolio: Portfolio, order: str
) -> None:
    account = empty_between(session, settings, portfolio, order)
    assert estimated(session) == []  # nothing happened, so nothing is booked
    health = account_health(session, account)
    assert health.status == "warning", [m.text for m in health.messages]
    (note,) = [m for m in health.messages if m.code == "account_empty_between"]
    assert (note.params["start"], note.params["end"]) == ("2021-01-01", "2022-12-31")
    assert len(health.coverage.segments) == 1 and health.coverage.start == date(2020, 1, 1)
    report = portfolio_report(
        session, Market(session, portfolio.id), portfolio, date(2023, 12, 31), "ILS", View.NET
    )
    assert not report.problems and len(report.lines) == 1
    assert not any("unreported" in n for n in report.lines[0].notes)  # no estimate to label


@pytest.mark.parametrize(
    ("typed", "gain", "code"),
    [
        (["deposit,,,,,ILS,100"], ["-100.00"], "unreported_period_gain_estimated"),
        (["deposit,,,,,ILS,100", "withdrawal,,,,,ILS,100"], [], "account_empty_between"),
    ],
)
def test_rows_typed_between_two_zero_balances_end_at_zero(
    session: Session, settings: Settings, portfolio: Portfolio,
    typed: list[str], gain: list[str], code: str,
) -> None:  # fmt: skip
    """The balances on both sides agree with the reports, whatever was typed between them."""
    rows = [f"{n + 1}/03/2022,{row},,," for n, row in enumerate(typed)]
    account = commit_all(
        service(session, settings, portfolio),
        [yearly(2021, close_out=True), yearly(2023), correction(*rows)],
    )
    assert [t.amount_ccy for t in estimated(session)] == [D(x) for x in gain]
    assert [m.code for m in account_health(session, account).messages] == [code]


def test_a_row_typed_in_a_long_gap_between_zero_balances_fails_health(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Too long to estimate: the history before it isn't dropped, and health says what is off."""
    files = [yearly(2020, close_out=True), yearly(2023)]
    typed = correction("01/03/2021,deposit,,,,,ILS,100,,,")
    account = commit_all(service(session, settings, portfolio), [*files, typed])
    assert estimated(session) == []
    health = account_health(session, account)
    assert health.status == "fail" and health.coverage.start == date(2020, 1, 1)
    (off,) = [m for m in health.messages if m.code == "report_starts_away"]
    assert off.params["amount"] == "100.00"


def test_a_phoenix_fund_emptied_and_refilled_is_bridged_too(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    opening = ms.PHX_OPENING
    deposits = tuple(sum(d[i] for d in ms.PHX_DEPOSITS) for i in (3, 4, 5))
    rest = ms.PHX_MOVES[1:]
    out = ms.PhxMove(
        "כספים שהעברת מהחשבון",
        tuple(-(opening[i] + deposits[i] + sum(m.parts[i] for m in rest)) for i in range(3)),  # type: ignore[arg-type]
    )
    svc = service(session, settings, portfolio)
    first = svc.stage(ReportFile("p20.pdf", ms.phoenix_yearly_pdf(year=2020, moves=[out, *rest])))
    account = svc.create_account(first.id, ms.PHX_FUND)
    svc.commit(first.id)
    again = svc.stage(
        ReportFile("p23.pdf", ms.phoenix_yearly_pdf(year=2023, opening=(D(0), D(0), D(0))))
    )
    svc.update(again.id, account_id=account.id)
    svc.commit(again.id)
    health = account_health(session, account)
    assert [m.code for m in health.messages] == ["account_empty_between"]
    assert health.coverage.start == date(2020, 1, 1) and len(health.coverage.segments) == 1


# --- a year that restates its opening, after a missing one ------------------------------------

# Without the transfer in, whose date would be estimated: the year's deposits, costs and gains.
MOVES = [m for m in ms.PHX_MOVES if "שהעברת" not in m.label]
PHX_ADDED = sum(ms.PHX_ADJUSTMENT)  # 1,500


def phoenix(year: int, opening: ms.Parts, adjustment: ms.Parts | None = None) -> ReportFile:
    return ReportFile(
        f"p{year}.pdf",
        ms.phoenix_yearly_pdf(year=year, opening=opening, adjustment=adjustment, moves=MOVES),
    )


def phoenix_closing() -> ms.Parts:
    deposits = [sum((d[i] for d in ms.PHX_DEPOSITS), D(0)) for i in (3, 4, 5)]
    a, b, c = (
        ms.PHX_OPENING[i] + deposits[i] + sum((m.parts[i] for m in MOVES), D(0)) for i in range(3)
    )
    return a, b, c


def commit_all(svc: ImportService, files: list[ReportFile]) -> Account:
    account: Account | None = None
    for file in files:
        account = commit(svc, file, account)
    assert account is not None
    return account


def restated(session: Session) -> list[tuple[date, T, D]]:
    rows = session.scalars(select(Transaction).where(Transaction.raw_action == RESTATED))
    return [(t.value_date, t.type, t.amount_ccy) for t in rows]


@pytest.mark.parametrize("order", ["forward", "backward"])
@pytest.mark.parametrize("sign", [1, -1])
def test_an_adjustment_after_a_missing_year_is_money_moved_not_return(
    session: Session, settings: Settings, portfolio: Portfolio, sign: int, order: str
) -> None:
    closing = phoenix_closing()
    printed = (closing[0] + D(90000), closing[1], closing[2])
    adjustment = tuple(sign * p for p in ms.PHX_ADJUSTMENT)
    files = [phoenix(2023, ms.PHX_OPENING), phoenix(2025, printed, adjustment)]  # type: ignore[arg-type]
    account = commit_all(
        service(session, settings, portfolio), files if order == "forward" else files[::-1]
    )
    # The estimate covers the jump to the opening as printed, the same with any adjustment.
    assert sum(t.amount_ccy for t in estimated(session)) == D(90000)
    kind = T.CASH_DEPOSIT if sign > 0 else T.CASH_WITHDRAWAL
    assert restated(session) == [(date(2024, 12, 31), kind, sign * PHX_ADDED)]
    health = account_health(session, account)
    assert [m.code for m in health.messages] == ["unreported_period_estimated"]
    report = portfolio_report(
        session, Market(session, portfolio.id), portfolio, date(2025, 12, 31), "ILS", View.NET
    )
    (note,) = [n for n in report.lines[0].notes if n.code == "fund_restated"]
    assert note.params["direction"] == ("in" if sign > 0 else "out")


def test_the_missing_year_takes_over_the_adjustment(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    from tik.ingest.rebuild import rebuild

    svc = service(session, settings, portfolio)
    closing = phoenix_closing()
    second = tuple(2 * c - o for c, o in zip(closing, ms.PHX_OPENING, strict=True))
    account = commit_all(
        svc,
        [phoenix(2023, ms.PHX_OPENING), phoenix(2025, second, ms.PHX_ADJUSTMENT)],  # type: ignore[arg-type]
    )
    assert restated(session) == [(date(2024, 12, 31), T.CASH_DEPOSIT, PHX_ADDED)]
    session.commit()
    before = balance_rows(session)
    rebuild(session, settings)
    session.expire_all()
    assert balance_rows(session) == before

    missing = svc.stage(phoenix(2024, closing))
    svc.update(missing.id, account_id=account.id)
    diff = svc.preview(missing.id).diff
    assert diff is not None and not (diff.removed or diff.changed)  # tik's own rows aren't listed
    svc.commit(missing.id)
    assert estimated(session) == []
    # Booked once, where any restated opening is: on the first day of the year that restates.
    assert restated(session) == [(date(2025, 1, 1), T.CASH_DEPOSIT, PHX_ADDED)]
    assert account_health(session, account).status == "ok"


def test_the_owners_deposits_and_an_adjustment_are_booked_apart() -> None:
    day = date(2024, 12, 31)
    gap = Gap(1, date(2024, 1, 1), day, OWNER, D("500"), D(0), D("-70"))
    assert _rows(gap, D("300")) == [
        (RESTATED, T.CASH_WITHDRAWAL, day, D("-70")),
        (UNREPORTED_RETURN, T.FUND_RETURN, day, D("200")),
    ]


def balance_rows(session: Session) -> list[tuple[date, str, D]]:
    rows = session.scalars(select(Transaction))
    return sorted((t.value_date, t.raw_action, t.amount_ccy) for t in rows)


def emptied_then_adjusted(missing: int = 1) -> list[ReportFile]:
    """A policy that closes at zero, then (2025) opens at zero and is adjusted by 200.70."""
    return [
        ReportFile("a.pdf", ms.policy_yearly_pdf(
            year=2024 - missing, opening=ms.policy_yearly_closing(), deposits=[], close_out=True,
            moves=[ms.POLICY_MOVES[1], ms.POLICY_MOVES[2], ms.POLICY_MOVES[4]])),
        ReportFile("b.pdf", ms._policy_third_year()),
    ]  # fmt: skip


ADJUSTED_2025 = (date(2024, 12, 31), T.CASH_DEPOSIT, D("200.70"))


@pytest.mark.parametrize("last", ["corrections", "report"])
@pytest.mark.parametrize(
    ("typed", "booked", "gain"),
    [
        (["200.70"], [], None),  # the adjustment, typed by hand: not booked again
        (["100"], [ADJUSTED_2025], "-100.00"),
        (["200.70", "100"], [], "-100.00"),
        # Regular deposits that happen to equal it: none is the adjustment.
        (["200.70", "200.70"], [ADJUSTED_2025], "-401.40"),
        (["200", "0.70"], [ADJUSTED_2025], "-200.70"),  # split in two: booked beside them
    ],
)
def test_deposits_typed_in_a_gap_that_ends_with_an_adjustment(
    session: Session, settings: Settings, portfolio: Portfolio,
    typed: list[str], booked: list[tuple[date, T, D]], gain: str | None, last: str,
) -> None:  # fmt: skip
    first, second = emptied_then_adjusted()
    mine = correction(
        *(f"{30 - n}/12/2024,deposit,,,,,ILS,{amount},,," for n, amount in enumerate(typed))
    )
    svc = service(session, settings, portfolio)
    account = commit_all(
        svc, [first, second, mine] if last == "corrections" else [first, mine, second]
    )
    assert restated(session) == booked
    assert [(t.raw_action, t.amount_ccy) for t in estimated(session)] == (
        [(UNREPORTED_RETURN, D(gain))] if gain else []
    )
    health = account_health(session, account)
    gap, told = health.messages
    assert gap.code == ("unreported_period_gain_estimated" if gain else "account_empty_between")
    # What tik took the rows for is said, so the user can correct them.
    if booked:
        assert (told.code, told.params) == ("adjustment_beside_typed", {
            "start": "2024-01-01", "end": "2024-12-31", "amount": "200.70", "direction": "in",
        })  # fmt: skip
    else:
        assert (told.code, told.params) == (
            "adjustment_typed", {"date": "2024-12-30", "amount": "200.70", "direction": "in"},
        )  # fmt: skip
    assert {m.level for m in health.messages} == {"warning"}


def test_a_typed_adjustment_in_a_fund_with_money_is_booked_once(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Typed alone, the adjustment leaves the estimate as it is with nothing typed."""
    a, b, c = phoenix_closing()
    svc = service(session, settings, portfolio)
    account = commit_all(
        svc,
        [phoenix(2023, ms.PHX_OPENING), phoenix(2025, (a + D(90000), b, c), ms.PHX_ADJUSTMENT)],
    )
    untyped = [(t.raw_action, t.value_date, t.amount_ccy) for t in estimated(session)]
    assert len(untyped) == 13 and sum(amount for *_, amount in untyped) == D(90000)
    assert len(restated(session)) == 1
    codes = [m.code for m in account_health(session, account).messages]
    assert codes == ["unreported_period_estimated"]  # nothing typed: nothing to settle

    typed = correction(f"30/12/2024,deposit,,,,,ILS,{PHX_ADDED},,,", institution="phoenix")
    commit(svc, typed, account)
    assert restated(session) == []
    assert [(t.raw_action, t.value_date, t.amount_ccy) for t in estimated(session)] == untyped
    health = account_health(session, account)
    assert health.status == "warning"
    assert [m.code for m in health.messages] == ["unreported_period_estimated", "adjustment_typed"]


@pytest.mark.parametrize("wrong", [["1501"], ["1000", "500"]])
def test_an_adjustment_typed_rounded_or_split_is_fixed_by_one_exact_row(
    session: Session, settings: Settings, portfolio: Portfolio, wrong: list[str]
) -> None:
    """What `adjustment_beside_typed` advises ends with the figures of nothing typed."""
    a, b, c = phoenix_closing()
    svc = service(session, settings, portfolio)
    account = commit_all(
        svc,
        [phoenix(2023, ms.PHX_OPENING), phoenix(2025, (a + D(90000), b, c), ms.PHX_ADJUSTMENT)],
    )
    untyped = [(t.raw_action, t.value_date, t.amount_ccy) for t in estimated(session)]

    def type_in(amounts: list[str]) -> list[str]:
        rows = (f"{30 - n}/12/2024,deposit,,,,,ILS,{x},,," for n, x in enumerate(amounts))
        commit(svc, correction(*rows, institution="phoenix"), account)
        return [m.code for m in account_health(session, account).messages]

    assert type_in(wrong) == ["unreported_period_gain_estimated", "adjustment_beside_typed"]
    assert len(restated(session)) == 1
    assert type_in([str(PHX_ADDED)]) == ["unreported_period_estimated", "adjustment_typed"]
    assert restated(session) == []
    assert [(t.raw_action, t.value_date, t.amount_ccy) for t in estimated(session)] == untyped


def adjusted_back_to_zero(missing: int = 1) -> list[ReportFile]:
    """A policy that closes at zero, then (2025) prints an opening of 200 and takes it back."""
    printed = ms._policy_parts(100, 0, 50, 50, 0, 0, 0)
    back = ms._policy_parts(-100, 0, -50, -50, 0, 0, 0)
    return [
        emptied_then_adjusted(missing)[0],
        ReportFile("b.pdf", ms.policy_yearly_pdf(
            year=2025, opening=printed, adjustment=back, deposits=[],
            moves=[ms.PolicyMove(ms.POLICY_GAINS, ms._policy_parts(3, 0, 2, 1, 0, 0, 0))])),
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("typed", "booked", "gain"),
    [
        ("deposit,,,,,ILS,200", [(date(2024, 12, 31), T.CASH_WITHDRAWAL, D(-200))], "0.00"),
        ("deposit,,,,,ILS,50", [(date(2024, 12, 31), T.CASH_WITHDRAWAL, D(-200))], "150.00"),
        ("withdrawal,,,,,ILS,200", [], "200.00"),
    ],
)
def test_rows_typed_before_an_adjustment_back_to_zero(
    session: Session, settings: Settings, portfolio: Portfolio,
    typed: str, booked: list[tuple[date, T, D]], gain: str,
) -> None:  # fmt: skip
    files = [*adjusted_back_to_zero(), correction(f"30/12/2024,{typed},,,")]
    account = commit_all(service(session, settings, portfolio), files)
    assert restated(session) == booked
    assert [t.amount_ccy for t in estimated(session)] == [D(gain)]
    gap, told = account_health(session, account).messages
    assert gap.code == "unreported_period_gain_estimated"
    assert told.code == ("adjustment_beside_typed" if booked else "adjustment_typed")
    assert D(str(told.params["amount"])) == D(200) and told.params["direction"] == "out"


def test_an_adjustment_back_to_zero_typed_alone_estimates_no_deposits(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """With nothing typed the gap is empty, so the typed row doesn't start an average of the
    deposits from before the fund was emptied."""
    _, second = adjusted_back_to_zero()
    emptied = ReportFile("a.pdf", ms.policy_yearly_pdf(
        year=2023, opening=ms.policy_yearly_closing(), close_out=True,
        moves=[ms.POLICY_MOVES[1], ms.POLICY_MOVES[2], ms.POLICY_MOVES[4]]))  # fmt: skip
    files = [emptied, second, correction("30/12/2024,withdrawal,,,,,ILS,200,,,")]
    commit_all(service(session, settings, portfolio), files)
    assert [(t.raw_action, t.amount_ccy) for t in estimated(session)] == [
        (UNREPORTED_RETURN, D(200))
    ]


def test_the_adjustment_typed_after_a_long_empty_gap_keeps_the_history(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    files = [*emptied_then_adjusted(3), correction("30/12/2024,deposit,,,,,ILS,200.70,,,")]
    account = commit_all(service(session, settings, portfolio), files)
    assert restated(session) == []
    health = account_health(session, account)
    assert [m.code for m in health.messages] == ["account_empty_between", "adjustment_typed"]
    assert len(health.coverage.segments) == 1


@pytest.mark.parametrize("missing", [1, 3])
def test_an_adjustment_back_to_zero_leaves_the_gap_empty(
    session: Session, settings: Settings, portfolio: Portfolio, missing: int
) -> None:
    account = commit_all(service(session, settings, portfolio), adjusted_back_to_zero(missing))
    assert estimated(session) == [] and restated(session) == []
    health = account_health(session, account)
    assert [m.code for m in health.messages] == ["account_empty_between"]


def test_a_rebuild_books_the_adjustment_of_a_report_committed_before(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Reports committed before tik kept the printed opening: as they were until a rebuild."""
    from tik.ingest.rebuild import rebuild

    commit_all(service(session, settings, portfolio), emptied_then_adjusted())
    for imp in session.scalars(select(Import)):
        stated = (imp.summary_json or {}).get("statement")
        if stated:
            kept = {k: v for k, v in stated.items() if k != "printed_opening"}
            imp.summary_json = {**(imp.summary_json or {}), "statement": kept}
    derive_unreported(session, portfolio.id)
    assert restated(session) == []
    assert sum(t.amount_ccy for t in estimated(session)) == D("200.70")
    session.commit()
    rebuild(session, settings)
    session.expire_all()
    assert estimated(session) == []
    assert restated(session) == [(date(2024, 12, 31), T.CASH_DEPOSIT, D("200.70"))]


@pytest.mark.parametrize("order", ["forward", "backward"])
@pytest.mark.parametrize("missing", [1, 3])
def test_a_policy_emptied_then_adjusted_is_bridged_as_empty(
    session: Session, settings: Settings, portfolio: Portfolio, order: str, missing: int
) -> None:
    """Closed at zero, then, after years with no report, opens at zero with an adjustment: the
    gap is empty at any length, and only the adjustment is booked."""
    files = emptied_then_adjusted(missing)
    account = commit_all(
        service(session, settings, portfolio), files if order == "forward" else files[::-1]
    )
    assert estimated(session) == []
    assert restated(session) == [(date(2024, 12, 31), T.CASH_DEPOSIT, D("200.70"))]
    health = account_health(session, account)
    assert [m.code for m in health.messages] == ["account_empty_between"]
    assert len(health.coverage.segments) == 1


# --- a report with no movements ---------------------------------------------------------------


def still_year(year: int = 2024) -> ReportFile:
    """A policy's yearly report that states 0 at both ends and has no movements."""
    return ReportFile(f"still{year}.pdf", ms.policy_yearly_pdf(year=year, deposits=[], moves=[]))


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
def test_a_year_with_no_movements_is_the_report_of_its_period(
    session: Session, settings: Settings, portfolio: Portfolio, order: tuple[int, ...]
) -> None:
    """Closed at zero, a year at zero with no rows, then a year that opens with an adjustment:
    no gap is left, and the adjustment is booked on the last one's first day."""
    from tik.ingest.rebuild import rebuild

    first, last = emptied_then_adjusted()
    files = [first, still_year(), last]
    account = commit_all(service(session, settings, portfolio), [files[n] for n in order])

    def check() -> None:
        assert find_gaps(session, account) == [] and derived_gaps(session, account.id) == []
        assert estimated(session) == []
        assert restated(session) == [(date(2025, 1, 1), T.CASH_DEPOSIT, D("200.70"))]
        health = account_health(session, account)
        assert health.status == "ok" and health.messages == []
        assert len(health.coverage.segments) == 1

    check()
    before = balance_rows(session)
    session.commit()
    rebuild(session, settings)
    session.expire_all()
    check()
    assert balance_rows(session) == before


def test_corrections_inside_a_year_with_no_movements_are_blocked(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    account = commit_all(svc, [emptied_then_adjusted()[0], still_year()])
    imp = svc.stage(correction("30/12/2024,deposit,,,,,ILS,200.70,,,"))
    svc.update(imp.id, account_id=account.id)
    assert "corrections_inside_report" in [c.code for c in svc.preview(imp.id).conflicts]


def stored(
    session: Session, account: Account, start: date, end: date, seq: int | None, *,
    parser: str = "x", statement: bool = True,
) -> Import:  # fmt: skip
    """A committed import without rows, the `seq`-th committed (None: before tik kept it)."""
    summary: dict[str, object] = {} if seq is None else {"committed_seq": seq}
    if statement:
        summary["statement"] = {"opening": "0", "closing": "0", "rounded": False}
    imp = Import(
        portfolio_id=account.portfolio_id, account_id=account.id, institution=account.institution,
        report_kind=ReportKind.TRANSACTIONS, file_name="x.pdf", raw_path="x",
        file_sha256=f"{start}{end}{seq}", imported_at=datetime(2026, 1, 1, tzinfo=UTC),
        period_from=start, period_to=end, status=ImportStatus.COMMITTED, parser_version=parser,
        summary_json=summary,
    )  # fmt: skip
    session.add(imp)
    session.flush()
    return imp


def test_a_report_without_rows_counts_unless_later_files_took_over_its_period(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    def day(month: int, d: int, year: int = 2030) -> date:
        return date(year, month, d)

    account = commit_all(service(session, settings, portfolio), [still_year(2020)])
    (kept,) = live_reports(session, account.id)

    page = stored(session, account, day(1, 1), day(3, 31), 10)
    assert live_reports(session, account.id) == [kept, page]
    # An earlier commit with the same days doesn't replace it, whatever its id.
    older = stored(session, account, day(1, 1), day(3, 31), 9)
    oldest = stored(session, account, day(1, 1), day(3, 31), None)
    assert live_reports(session, account.id) == [kept, page]
    for imp in (older, oldest):
        session.delete(imp)

    # Corrections never take a period over, and part of it isn't enough.
    stored(session, account, day(1, 1), day(12, 31), 11, parser=CORRECTION_VERSION, statement=False)
    half = stored(session, account, day(1, 1), day(2, 15), 12)
    assert live_reports(session, account.id) == [kept, half, page]
    # Two later files that leave a day between them don't replace it either; together, they do.
    rest = stored(session, account, day(2, 17), day(6, 30), 13)
    assert page in live_reports(session, account.id)
    rest.period_from = day(2, 16)
    assert live_reports(session, account.id) == [kept, half, rest]


def test_a_replaced_report_with_movements_does_not_count(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """The same year read from another file: the first one's rows went to the second."""
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    again = ReportFile("again.pdf", ms.clal_yearly_pdf(year=2023) + b"\n")
    commit(svc, again, account)
    assert [i.file_name for i in live_reports(session, account.id)] == ["again.pdf"]


def test_a_replaced_report_is_known_without_commit_numbers(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Committed before tik numbered commits, in another order than they were staged: the ids
    say nothing, but a report that was read with rows and holds none was replaced."""
    svc = service(session, settings, portfolio)
    second = svc.stage(yearly(2023))
    first = svc.stage(ReportFile("first.pdf", ms.clal_yearly_pdf(year=2023) + b"\n"))
    account = svc.create_account(first.id, ms.CLAL_FUND)
    svc.commit(first.id)
    svc.update(second.id, account_id=account.id)
    svc.commit(second.id)
    for imp in (first, second):
        kept = {k: v for k, v in (imp.summary_json or {}).items() if k != "committed_seq"}
        imp.summary_json = kept
    session.flush()
    assert live_reports(session, account.id) == [second]


def test_the_count_of_rows_is_the_one_committed(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Staged right after a report that closes with money, a year with no movements gets a
    restated row; by its commit one that closes at zero replaced that report, so it has none."""
    svc = service(session, settings, portfolio)
    moves = [ms.POLICY_MOVES[1], ms.POLICY_MOVES[2], ms.POLICY_MOVES[4]]
    with_money = ReportFile("m.pdf", ms.policy_yearly_pdf(
        year=2023, opening=ms.policy_yearly_closing(), deposits=[], moves=moves[:2]))  # fmt: skip
    account = commit(svc, with_money)
    still = svc.stage(still_year())
    svc.update(still.id, account_id=account.id)
    assert (still.summary_json or {})["rows"] == 1
    commit(svc, emptied_then_adjusted()[0], account)
    svc.commit(still.id)
    assert (still.summary_json or {})["rows"] == 0
    assert still in live_reports(session, account.id)


# --- the owner's deposits and a report that later covers them ---------------------------------


def corrections_left(session: Session, account: Account) -> list[Transaction]:
    return [
        t
        for t in session.scalars(select(Transaction).where(Transaction.account_id == account.id))
        if t.raw_action.startswith(CORRECTION_ACTION)
    ]


def test_a_report_replaces_the_owners_deposits_inside_it(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    closing_2024 = ms.clal_yearly_closing(year=2024, opening=CLOSING_2023)
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    commit(svc, yearly(2025, closing_2024), account)
    commit(svc, correction(*PAYSLIPS), account)
    assert len(corrections_left(session, account)) == 2
    imp = svc.stage(yearly(2024, CLOSING_2023))
    svc.update(imp.id, account_id=account.id)
    preview = svc.preview(imp.id)
    (note,) = [w for w in preview.warnings if w.code == "corrections_replaced_by_report"]
    assert note.params == {"count": 2, "first": "2024-03-15", "last": "2024-06-15"}
    svc.commit(imp.id)
    assert corrections_left(session, account) == []
    assert estimated(session) == []
    assert (
        session.scalars(select(Import).where(Import.parser_version == UNREPORTED_PARSER)).all()
        == []
    )
    health = account_health(session, account)
    assert health.status != "fail"
    assert not any(m.code.startswith("unreported_period") for m in health.messages)
    # The same corrections file again is not offered as a re-add: it is blocked.
    again = svc.stage(correction(*PAYSLIPS))
    svc.update(again.id, account_id=account.id)
    assert [c.code for c in svc.preview(again.id).conflicts] == ["corrections_inside_report"]
    # A rebuild replays the commits in order and ends in the same state.
    from tik.ingest.rebuild import rebuild

    session.commit()
    before = session.scalars(select(func.count(Transaction.id))).one()
    rebuild(session, settings)
    session.expire_all()
    assert corrections_left(session, account) == []
    assert session.scalars(select(func.count(Transaction.id))).one() == before
    assert not any(
        m.code.startswith("unreported_period") for m in account_health(session, account).messages
    )


def test_a_typed_deposit_on_the_reports_own_day_counts_as_replaced(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Typed on the fund's usual deposit day, a row pairs with the report's deposit of that
    day and is overwritten in place: the preview still says it is replaced."""
    closing_2024 = ms.clal_yearly_closing(year=2024, opening=CLOSING_2023)
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    commit(svc, yearly(2025, closing_2024), account)
    commit(
        svc,
        correction("12/03/2024,deposit,,,,,ILS,3000,,,", "15/06/2024,deposit,,,,,ILS,3500,,,"),
        account,
    )
    imp = svc.stage(yearly(2024, CLOSING_2023))
    svc.update(imp.id, account_id=account.id)
    preview = svc.preview(imp.id)
    assert preview.diff is not None and len(preview.diff.changed) == 1
    (note,) = [w for w in preview.warnings if w.code == "corrections_replaced_by_report"]
    assert note.params == {"count": 2, "first": "2024-03-12", "last": "2024-06-15"}
    svc.commit(imp.id)
    assert corrections_left(session, account) == []
    assert account_health(session, account).status != "fail"


def test_corrections_inside_an_imported_report_are_blocked(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    closing_2024 = ms.clal_yearly_closing(year=2024, opening=CLOSING_2023)
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    commit(svc, yearly(2025, closing_2024), account)
    commit(svc, yearly(2024, CLOSING_2023), account)
    mixed = correction("15/03/2024,deposit,,,,,ILS,3000,,,", "15/03/2026,deposit,,,,,ILS,100,,,")
    imp = svc.stage(mixed)
    svc.update(imp.id, account_id=account.id)
    preview = svc.preview(imp.id)
    (conflict,) = [c for c in preview.conflicts if c.code == "corrections_inside_report"]
    assert conflict.params["file_name"] == "y2024.pdf"
    assert conflict.params["first"] == "2024-01-01" and conflict.params["last"] == "2024-12-31"
    assert conflict.params["rows"] == "6"  # the file row (line) number
    assert preview.blockers
    before = session.scalars(select(func.count(Transaction.id))).one()
    with pytest.raises(Exception):  # noqa: B017 - the blocked preview refuses to commit
        svc.commit(imp.id)
    assert session.scalars(select(func.count(Transaction.id))).one() == before
    assert corrections_left(session, account) == []


def commit_unchecked(
    svc: ImportService, file: ReportFile, account: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commit corrections as before `corrections_inside_report`: the account's reports unseen."""
    with monkeypatch.context() as m:
        m.setattr("tik.ingest.staging.live_reports", lambda *_: [])
        commit(svc, file, account)


def forget_order(session: Session) -> None:
    """The imports as from before tik kept the order of commits: replayed by id."""
    for imp in session.scalars(select(Import)):
        summary = {k: v for k, v in (imp.summary_json or {}).items() if k != "committed_seq"}
        imp.summary_json = summary


@pytest.mark.parametrize("numbered", [True, False])
def test_a_rebuild_leaves_out_corrections_inside_a_report(
    session: Session,
    settings: Settings,
    portfolio: Portfolio,
    monkeypatch: pytest.MonkeyPatch,
    numbered: bool,
) -> None:
    """Saved before they were refused, inside a report with movements (one of them on the day of
    the report's own deposit): the rebuild drops them, and keeps the file's row after it."""
    from tik.ingest.rebuild import rebuild

    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    reported = balance_rows(session)
    kept = "15/03/2024,deposit,,,,,ILS,100,,,"
    inside = ["12/03/2023,deposit,,,,,ILS,3000,,,", "15/06/2023,deposit,,,,,ILS,3500,,,"]
    commit_unchecked(svc, correction(*inside, kept), account, monkeypatch)
    assert len(corrections_left(session, account)) == 3
    assert account_health(session, account).status == "fail"  # they count twice
    if not numbered:
        forget_order(session)
    session.commit()

    assert rebuild(session, settings).corrections_left_out == 2
    session.expire_all()
    (row,) = corrections_left(session, account)
    assert (row.value_date, row.amount_ccy) == (date(2024, 3, 15), D("100"))
    assert [r for r in balance_rows(session) if r[0].year == 2023] == reported
    assert account_health(session, account).status != "fail"
    # Nothing is left to leave out, so the next one doesn't say it again.
    assert rebuild(session, settings).corrections_left_out == 0
    # A file with rows inside the report is still refused when it is imported.
    again = service(session, settings, portfolio).stage(correction(inside[0]))
    svc.update(again.id, account_id=account.id)
    assert [c.code for c in svc.preview(again.id).conflicts] == ["corrections_inside_report"]


def test_a_rebuild_leaves_out_corrections_inside_a_year_with_no_movements(
    session: Session,
    settings: Settings,
    portfolio: Portfolio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All of the file's rows are inside: nothing of it stays, and the year keeps its zero."""
    from tik.ingest.rebuild import rebuild

    svc = service(session, settings, portfolio)
    account = commit_all(svc, [emptied_then_adjusted()[0], still_year()])
    reported = balance_rows(session)
    typed = correction("30/12/2024,deposit,,,,,ILS,200.70,,,")
    commit_unchecked(svc, typed, account, monkeypatch)
    assert account_health(session, account).status == "fail"
    session.commit()

    assert rebuild(session, settings).corrections_left_out == 1
    session.expire_all()
    assert corrections_left(session, account) == []
    assert balance_rows(session) == reported
    health = account_health(session, account)
    assert health.status == "ok" and health.messages == []


@pytest.mark.parametrize("earlier_report", [True, False])
def test_a_rebuild_drops_corrections_staged_before_the_report_they_are_inside(
    session: Session,
    settings: Settings,
    portfolio: Portfolio,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    earlier_report: bool,
) -> None:
    """Replayed by id, the corrections come first. With an earlier report they are committed and
    the later report replaces their row; without one they wait for it and the row is left out."""
    from tik.cli import main

    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023)) if earlier_report else None
    typed = svc.stage(correction("15/06/2024,deposit,,,,,ILS,3500,,,"))
    account = commit(svc, yearly(2024, CLOSING_2023 if earlier_report else (D(0),) * 3), account)
    reported = balance_rows(session)
    svc.update(typed.id, account_id=account.id)
    with monkeypatch.context() as m:
        m.setattr("tik.ingest.staging.live_reports", lambda *_: [])
        svc.commit(typed.id)
    assert account_health(session, account).status == "fail"
    forget_order(session)
    session.commit()

    assert main(["rebuild", "--yes"]) == 0
    assert "1 row(s) entered by hand fall inside a report's period" in capsys.readouterr().out
    session.expire_all()
    assert balance_rows(session) == reported
    assert account_health(session, account).status != "fail"


def test_a_rebuild_after_the_corrections_were_imported_again_without_those_rows(
    session: Session,
    settings: Settings,
    portfolio: Portfolio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old file is replayed too: it no longer fails, and nothing that counted is left out."""
    from tik.ingest.rebuild import rebuild

    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    inside, after = "15/06/2023,deposit,,,,,ILS,3500,,,", "15/03/2024,deposit,,,,,ILS,100,,,"
    commit_unchecked(svc, correction(inside, after), account, monkeypatch)
    commit(svc, correction(after), account)
    before = balance_rows(session)
    session.commit()
    assert rebuild(session, settings).corrections_left_out == 0
    session.expire_all()
    assert balance_rows(session) == before
    assert len(corrections_left(session, account)) == 1


def test_derived_imports_are_not_listed_as_uploaded_files(settings: Settings) -> None:
    """The derived import of a gap has no file and a new id on every re-derive: it is not in
    `GET /imports` (Data's lists are of what the user uploaded)."""
    from fastapi.testclient import TestClient

    from tik.api.main import create_app

    with TestClient(create_app()) as client:
        created = client.post("/api/portfolios", json={"name": "Dana"}).json()
        db = open_database(settings)
        with db.sessions() as session:
            portfolio = session.get(Portfolio, created["id"])
            assert portfolio is not None
            two_reports(session, settings, portfolio)
            parsers = {i.parser_version for i in session.scalars(select(Import))}
            assert UNREPORTED_PARSER in parsers  # the gap was derived
            session.commit()
        db.close()
        listed = client.get("/api/imports", headers={"X-Tik-Portfolio": str(created["id"])}).json()
        assert [i["file_name"] for i in listed] == ["y2023.pdf", "y2025.pdf"][::-1]


def test_an_estimated_gap_before_the_covered_stretch_is_not_warned_about(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Reports of 2019 and 2021 (a gap of 2020, estimated), then 2024 (a gap of two years: too
    long to estimate, so coverage starts at 2024): the 2020 estimate precedes the covered
    stretch and health says nothing about it, only that the earlier reports are left out."""
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2019))
    open21 = (ms.clal_yearly_closing(year=2019)[0] + D("40000"), D(0), D(0))
    commit(svc, yearly(2021, open21), account)
    closing21 = ms.clal_yearly_closing(year=2021, opening=open21)
    commit(svc, yearly(2024, (closing21[0] + D("40000"), closing21[1], closing21[2])), account)
    assert [g.start.year for g in find_gaps(session, account)] == [2020]
    codes = [m.code for m in account_health(session, account).messages]
    assert "reports_left_out_of_coverage" in codes
    assert "unreported_period_estimated" not in codes


def test_a_report_inside_an_earlier_one_does_not_move_the_gap_search_back(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """A later-listed report that ends before the previous one's end (it lies inside it) leaves
    the previous report as the one the next gap starts after."""
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    commit(svc, yearly(2025, raised(D("40000"))), account)
    inner = Import(
        portfolio_id=portfolio.id, account_id=account.id, institution=account.institution,
        report_kind=ReportKind.TRANSACTIONS, file_name="inner.pdf", file_sha256="1" * 64,
        raw_path="x", imported_at=datetime(2026, 1, 1, tzinfo=UTC),
        period_from=date(2023, 3, 1), period_to=date(2023, 6, 30),
        status=ImportStatus.COMMITTED,
        summary_json={"statement": {"opening": "1", "closing": "1"}},
    )  # fmt: skip
    session.add(inner)
    session.flush()
    session.add(Transaction(account_id=account.id, import_id=inner.id, fingerprint="inner",
                            value_date=date(2023, 4, 1), type=T.CASH_DEPOSIT, raw_action="x",
                            currency="ILS", amount_ccy=D(1), raw_json={}))  # fmt: skip
    session.flush()
    gaps = find_gaps(session, account)
    assert [(g.start, g.end) for g in gaps] == [(date(2024, 1, 1), date(2024, 12, 31))]
