"""The estimated stretch after a pension's latest report, from its linked track
(reconcile/track_estimate.py). Reports are built straight into the database with invented
numbers; the order tests and the rebuild go through the real import flow (synthetic Clal PDFs)."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.analytics.flows import AccountData, View, external_flows
from tik.analytics.market import Market
from tik.analytics.periods import period_return
from tik.analytics.report import portfolio_report
from tik.config import Settings, get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    ReportKind,
    TrackDataset,
    TransactionType,
)
from tik.db.migrate import migrate
from tik.db.models import (
    Account,
    Import,
    PensionTrack,
    PensionTrackMonth,
    Portfolio,
    Transaction,
)
from tik.db.session import open_database
from tik.importers.base import ReportFile
from tik.importers.manual import CORRECTION_ACTION, HISTORY_ACTION
from tik.importers.phoenix import CURRENT_DEPOSITS, YEARLY_DEPOSITS
from tik.ingest.rebuild import rebuild
from tik.ingest.staging import ImportService
from tik.reconcile.freshness import account_freshness
from tik.reconcile.health import account_health
from tik.reconcile.raw_audit import raw_audit
from tik.reconcile.report import describe
from tik.reconcile.track_estimate import (
    TRACK_DEPOSIT,
    TRACK_FEE,
    TRACK_INSURANCE,
    TRACK_PARSER,
    TRACK_RETURN,
    derive_all_track_estimates,
    derive_track_estimates,
    track_estimate,
)
from tik.reconcile.track_link import answer_track, undo_track_answer
from tik.reconcile.transfers import suggest_cash_pairs
from tik.reconcile.unreported import is_estimate

from .synthetic import make_synthetic as ms

T = TransactionType
TRACK = 5001
COMPANY = 'הפניקס פנסיה וגמל בע"מ'
TODAY = date(2026, 6, 1)
CLOSING_2023 = ms.clal_yearly_closing()


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tik.reconcile.freshness.local_today", lambda: TODAY)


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
    p = Portfolio(name="Test Portfolio")
    session.add(p)
    session.flush()
    return p


def add_track(
    session: Session,
    returns: dict[str, str | None],
    track_id: int = TRACK,
    company: str = COMPANY,
    name: str = "מסלול כללי לדוגמה",
) -> None:
    """A Pensia-net track with these monthly returns ("YYYY-MM": percent; None: unknown)."""
    if session.get(PensionTrack, track_id) is None:
        session.add(
            PensionTrack(
                track_id=track_id,
                dataset=TrackDataset.PENSIA,
                name=name,
                classification="קרנות חדשות",
                managing_corporation=company,
            )
        )
        session.flush()
    for month, pct in returns.items():
        day = date(int(month[:4]), int(month[5:]), 1)
        old = session.get(PensionTrackMonth, (track_id, day))
        if old is not None:
            old.monthly_return_pct = None if pct is None else D(pct)
        else:
            session.add(
                PensionTrackMonth(
                    track_id=track_id,
                    month=day,
                    monthly_return_pct=None if pct is None else D(pct),
                )
            )
    session.flush()


def pension_account(session: Session, portfolio: Portfolio, name: str = "Fund") -> Account:
    account = Account(
        portfolio_id=portfolio.id,
        institution=Institution.PHOENIX,
        display_name=name,
        account_kind=AccountKind.PENSION,
        cash_model=CashModel.INSIDE,
        base_currency="ILS",
    )
    session.add(account)
    session.flush()
    return account


def month_end(year: int, month: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    return date.fromordinal(nxt.toordinal() - 1)


_sha = itertools.count(1)


def report(
    session: Session,
    account: Account,
    start: date,
    end: date,
    closing: str,
    *,
    deposits: list[tuple[date, str]] | None = None,
    fee: str | None = None,
    insurance: str | None = None,
    opening: str = "0",
    rounded: bool = False,
    parser: str = "phoenix-yearly-1",
    track_name: str | None = None,
) -> Import:
    """A committed report whose rows add up to its balances: the deposits, a fee and an
    insurance row in every month of the period, and the gain that closes the balance."""
    action = CURRENT_DEPOSITS if parser.startswith("phoenix-current") else YEARLY_DEPOSITS
    imp = Import(
        portfolio_id=account.portfolio_id,
        account_id=account.id,
        institution=account.institution,
        report_kind=ReportKind.TRANSACTIONS,
        file_name=f"r{next(_sha)}.pdf",
        file_sha256=f"{next(_sha):064d}",
        raw_path="x",
        period_from=start,
        period_to=end,
        imported_at=datetime.now(UTC),
        parser_version=parser,
        status=ImportStatus.COMMITTED,
        summary_json={
            "statement": {"opening": opening, "closing": closing, "rounded": rounded},
            "account_name": "הפניקס פנסיה מקיפה",
            "track_name": track_name,
        },
    )
    session.add(imp)
    session.flush()
    rows: list[tuple[date, TransactionType, str, str]] = [
        (day, T.CASH_DEPOSIT, action, amount) for day, amount in (deposits or [])
    ]
    month = date(start.year, start.month, 1)
    while month <= end:
        day = min(month_end(month.year, month.month), end)
        if fee is not None:
            rows.append((day, T.FEE_MGMT, "דמי ניהול", fee))
        if insurance is not None:
            rows.append((day, T.INSURANCE, "ביטוח", insurance))
        month = month_end(month.year, month.month + 0).replace(day=1)
        month = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    flows = sum((D(r[3]) for r in rows), D(0))
    rows.append((end, T.FUND_RETURN, "רווחים", format(D(closing) - D(opening) - flows, "f")))
    for n, (day, kind, label, amount) in enumerate(rows):
        session.add(
            Transaction(
                account_id=account.id,
                import_id=imp.id,
                fingerprint=f"{imp.id}-{n}",
                value_date=day,
                type=kind,
                raw_action=label,
                currency="ILS",
                amount_ccy=D(amount),
                amount_ils=D(amount),
                raw_json={},
            )
        )
    session.flush()
    return imp


def base(session: Session, portfolio: Portfolio, **kwargs: object) -> Account:
    """The plan's base case: E 31/12/2025, closing 100,000.00, a deposit of 1,500.00 in each of
    12 months, fees of -1,200.00 and insurance of -600.00 over them."""
    account = pension_account(session, portfolio)
    report(
        session,
        account,
        date(2025, 1, 1),
        date(2025, 12, 31),
        "100000.00",
        deposits=[(date(2025, m, 10), "1500.00") for m in range(1, 13)],
        fee="-100.00",
        insurance="-50.00",
        **kwargs,  # type: ignore[arg-type]
    )
    return account


RETURNS: dict[str, str | None] = {
    "2026-01": "1.00",
    "2026-02": "-0.50",
    "2026-03": None,
    "2026-04": "2.00",
}


def link(session: Session, account: Account, track_id: int = TRACK) -> None:
    account.pension_track_id = track_id
    account.pension_track_answered_at = datetime.now(UTC)
    session.flush()


def rows_of(session: Session, account: Account) -> list[Transaction]:
    return [
        t
        for t in session.scalars(
            select(Transaction)
            .where(Transaction.account_id == account.id)
            .order_by(Transaction.value_date, Transaction.id)
        )
        if (t.raw_json or {}).get("estimate") == "track months"
    ]


def month_of(rows: list[Transaction], year: int, month: int) -> dict[str, D]:
    return {t.raw_action: t.amount_ccy for t in rows if t.value_date == month_end(year, month)}


def linked_base(session: Session, portfolio: Portfolio, today: date = TODAY) -> Account:
    add_track(session, RETURNS)
    account = base(session, portfolio)
    link(session, account)
    derive_track_estimates(session, portfolio.id, today)
    return account


# --- the months ---------------------------------------------------------------------------


def test_january_is_the_return_and_the_averages(session: Session, portfolio: Portfolio) -> None:
    account = linked_base(session, portfolio)
    jan = month_of(rows_of(session, account), 2026, 1)
    assert jan == {
        TRACK_RETURN: D("1000.00"),
        TRACK_DEPOSIT: D("1500.00"),
        TRACK_FEE: D("-100.00"),
        TRACK_INSURANCE: D("-50.00"),
    }


def test_the_stretch_stops_at_the_first_month_without_a_return(
    session: Session, portfolio: Portfolio
) -> None:
    account = linked_base(session, portfolio)
    rows = rows_of(session, account)
    assert month_of(rows, 2026, 2)[TRACK_RETURN] == D("-511.75")  # 102,350.00 x -0.5%
    assert month_of(rows, 2026, 3) == {} and month_of(rows, 2026, 4) == {}
    est = track_estimate(session, account.id)
    assert est is not None
    assert (est.after, est.start, est.to, est.track_id) == (
        date(2025, 12, 31),
        date(2026, 1, 1),
        date(2026, 2, 28),
        TRACK,
    )
    assert est.track_name == "מסלול כללי לדוגמה"
    # the balance after February: 102,350.00 - 511.75 + 1,500.00 - 100.00 - 50.00
    health = account_health(session, account)
    assert health.valued_to == date(2026, 2, 28) and health.estimate == est
    (imp,) = session.scalars(select(Import).where(Import.parser_version == TRACK_PARSER))
    assert imp.report_kind is None and imp.status is ImportStatus.COMMITTED


@pytest.mark.parametrize("prefix", [CORRECTION_ACTION, HISTORY_ACTION])
def test_a_row_the_owner_typed_replaces_that_months_deposit(
    session: Session, portfolio: Portfolio, prefix: str
) -> None:
    add_track(session, RETURNS)
    account = base(session, portfolio)
    link(session, account)
    owner = Import(
        portfolio_id=portfolio.id, account_id=account.id, institution=account.institution,
        report_kind=ReportKind.TRANSACTIONS, file_name="c.csv", file_sha256="c" * 64,
        raw_path="x", imported_at=datetime.now(UTC), parser_version="manual-correction-1",
        status=ImportStatus.COMMITTED, summary_json={},
    )  # fmt: skip
    session.add(owner)
    session.flush()
    session.add(
        Transaction(
            account_id=account.id,
            import_id=owner.id,
            fingerprint="own",
            value_date=date(2026, 1, 10),
            type=T.CASH_DEPOSIT,
            raw_action=f"{prefix}deposit",
            currency="ILS",
            amount_ccy=D("2000.00"),
            amount_ils=D("2000.00"),
            raw_json={},
        )
    )
    session.flush()
    derive_track_estimates(session, portfolio.id, TODAY)
    rows = rows_of(session, account)
    jan = month_of(rows, 2026, 1)
    assert TRACK_DEPOSIT not in jan and jan[TRACK_RETURN] == D("1000.00")
    # 100,000 + 1,000 + 2,000 - 100 - 50 = 102,850.00; February's gain on it
    assert month_of(rows, 2026, 2)[TRACK_RETURN] == D("-514.25")
    assert month_of(rows, 2026, 2)[TRACK_DEPOSIT] == D("1500.00")  # other months keep the average


def add_correction(
    session: Session, account: Account, day: date, kind: TransactionType, amount: str
) -> None:
    owner = Import(
        portfolio_id=account.portfolio_id, account_id=account.id, institution=account.institution,
        report_kind=ReportKind.TRANSACTIONS, file_name=f"c{next(_sha)}.csv",
        file_sha256=f"{next(_sha):064d}", raw_path="x", imported_at=datetime.now(UTC),
        parser_version="manual-correction-1", status=ImportStatus.COMMITTED, summary_json={},
    )  # fmt: skip
    session.add(owner)
    session.flush()
    session.add(
        Transaction(
            account_id=account.id,
            import_id=owner.id,
            fingerprint=f"own-{owner.id}",
            value_date=day,
            type=kind,
            raw_action=f"{CORRECTION_ACTION} {kind.value}",
            currency="ILS",
            amount_ccy=D(amount),
            amount_ils=D(amount),
            raw_json={},
        )
    )
    session.flush()


def test_a_correction_that_isnt_a_deposit_keeps_the_estimated_deposit(
    session: Session, portfolio: Portfolio
) -> None:
    add_track(session, RETURNS)
    account = base(session, portfolio)
    link(session, account)
    add_correction(session, account, date(2026, 1, 10), T.FEE_MGMT, "-30.00")
    derive_track_estimates(session, portfolio.id, TODAY)
    rows = rows_of(session, account)
    assert month_of(rows, 2026, 1)[TRACK_DEPOSIT] == D("1500.00")
    # 100,000 + 1,000 + 1,500 - 100 - 50 - 30 = 102,320.00; February's gain on it
    assert month_of(rows, 2026, 2)[TRACK_RETURN] == D("-511.60")


def test_a_later_report_without_rows_leaves_no_stretch_behind_it(
    session: Session, portfolio: Portfolio
) -> None:
    add_track(session, {**RETURNS, "2026-03": "1.00"})  # its month has a return
    account = base(session, portfolio)
    page = report(
        session, account, date(2026, 1, 1), date(2026, 3, 15), "100000.00",
        opening="100000.00", rounded=True, parser="phoenix-current-1",
    )  # fmt: skip
    session.execute(delete(Transaction).where(Transaction.import_id == page.id))
    session.flush()
    plain = account_health(session, account)
    link(session, account)
    derive_track_estimates(session, portfolio.id, TODAY)
    assert rows_of(session, account) == []
    health = account_health(session, account)
    assert health.status == plain.status and health.estimate is None
    assert health.valued_to == plain.valued_to == date(2026, 3, 15)


def test_a_report_ending_mid_month_gets_the_rest_of_it_pro_rata(
    session: Session, portfolio: Portfolio
) -> None:
    add_track(session, {"2026-06": "0.60", "2026-07": "1.00"})
    account = pension_account(session, portfolio)
    report(
        session, account, date(2026, 1, 1), date(2026, 6, 15), "50000.00",
        deposits=[(date(2026, 6, 10), "1000.00")], fee="-100.00", insurance="-50.00",
        parser="phoenix-current-1",
    )  # fmt: skip
    link(session, account)
    derive_track_estimates(session, portfolio.id, date(2026, 9, 1))
    rows = rows_of(session, account)
    # 15 of June's 30 days: no deposit (the report has one in June), fee or insurance
    assert month_of(rows, 2026, 6) == {TRACK_RETURN: D("150.00")}
    assert [t.raw_json["days"] for t in rows if t.value_date == date(2026, 6, 30)] == [15]
    july = month_of(rows, 2026, 7)
    assert july == {  # from 50,150.00
        TRACK_RETURN: D("501.50"),
        TRACK_DEPOSIT: D("1000.00"),
        TRACK_FEE: D("-100.00"),
        TRACK_INSURANCE: D("-50.00"),
    }
    est = track_estimate(session, account.id)
    assert est is not None and (est.start, est.to) == (date(2026, 6, 16), date(2026, 7, 31))


def test_a_partial_month_gets_a_deposit_when_the_report_has_none_in_it(
    session: Session, portfolio: Portfolio
) -> None:
    add_track(session, {"2026-06": "0.60"})
    account = pension_account(session, portfolio)
    report(
        session, account, date(2026, 1, 1), date(2026, 6, 15), "50000.00",
        deposits=[(date(2026, 5, 10), "1000.00")], parser="phoenix-current-1",
    )  # fmt: skip
    link(session, account)
    derive_track_estimates(session, portfolio.id, date(2026, 9, 1))
    assert month_of(rows_of(session, account), 2026, 6) == {
        TRACK_RETURN: D("150.00"),
        TRACK_DEPOSIT: D("1000.00"),
    }


def test_amounts_are_rounded_to_the_agora_half_even(session: Session, portfolio: Portfolio) -> None:
    add_track(session, {"2026-01": "0.0125"})
    account = pension_account(session, portfolio)
    report(
        session, account, date(2025, 1, 1), date(2025, 12, 31), "1000.00",
        deposits=[(date(2025, 1, 10), "1234.56"), (date(2025, 1, 20), "1234.57")],
    )  # fmt: skip
    link(session, account)
    derive_track_estimates(session, portfolio.id, TODAY)
    jan = month_of(rows_of(session, account), 2026, 1)
    assert jan[TRACK_RETURN] == D("0.12")  # 1,000.00 x 0.0125% = 0.125
    assert jan[TRACK_DEPOSIT] == D("2469.13")  # 2,469.13 in one month
    # an average of 1,234.565 (2 rows over 2 months)
    other = pension_account(session, portfolio, "Other")
    report(
        session, other, date(2025, 1, 1), date(2025, 12, 31), "1000.00",
        deposits=[(date(2025, 1, 10), "1234.56"), (date(2025, 2, 20), "1234.57")],
    )  # fmt: skip
    link(session, other)
    derive_track_estimates(session, portfolio.id, TODAY)
    assert month_of(rows_of(session, other), 2026, 1)[TRACK_DEPOSIT] == D("1234.56")


def test_a_report_without_deposits_gets_none(session: Session, portfolio: Portfolio) -> None:
    add_track(session, RETURNS)
    account = pension_account(session, portfolio)
    report(session, account, date(2025, 1, 1), date(2025, 12, 31), "100000.00")
    link(session, account)
    derive_track_estimates(session, portfolio.id, TODAY)
    assert set(month_of(rows_of(session, account), 2026, 1)) == {TRACK_RETURN}


def test_a_refund_isnt_a_fee_to_average(session: Session, portfolio: Portfolio) -> None:
    add_track(session, RETURNS)
    account = base(session, portfolio)
    (imp,) = session.scalars(select(Import).where(Import.account_id == account.id))
    session.add(
        Transaction(
            account_id=account.id, import_id=imp.id, fingerprint="refund",
            value_date=date(2025, 12, 31), type=T.FEE_MGMT, raw_action="החזר", currency="ILS",
            amount_ccy=D("40.00"), amount_ils=D("40.00"), raw_json={},
        )
    )  # fmt: skip
    link(session, account)
    derive_track_estimates(session, portfolio.id, TODAY)
    assert month_of(rows_of(session, account), 2026, 1)[TRACK_FEE] == D("-100.00")


def test_no_estimate_when_the_fund_closes_empty(session: Session, portfolio: Portfolio) -> None:
    add_track(session, RETURNS)
    account = pension_account(session, portfolio)
    report(session, account, date(2025, 1, 1), date(2025, 12, 31), "0.00")
    link(session, account)
    assert derive_track_estimates(session, portfolio.id, TODAY) == 0
    assert rows_of(session, account) == [] and track_estimate(session, account.id) is None


def test_a_month_that_hasnt_ended_isnt_estimated(session: Session, portfolio: Portfolio) -> None:
    add_track(session, RETURNS)
    account = base(session, portfolio)
    link(session, account)
    derive_track_estimates(session, portfolio.id, date(2026, 2, 15))
    rows = rows_of(session, account)
    assert month_of(rows, 2026, 1) and not month_of(rows, 2026, 2)
    derive_track_estimates(session, portfolio.id, date(2026, 1, 20))
    assert rows_of(session, account) == []  # not even January


def test_no_estimate_when_the_first_month_has_no_return(
    session: Session, portfolio: Portfolio
) -> None:
    add_track(session, {"2026-01": None, "2026-02": "1.0"})
    account = base(session, portfolio)
    link(session, account)
    derive_track_estimates(session, portfolio.id, TODAY)
    assert rows_of(session, account) == []
    line = one_line(session, portfolio, date(2026, 3, 31))
    assert "valued as of 31/12/2025, its latest report" in " ".join(line.notes)


def test_an_unlinked_account_has_no_estimate(session: Session, portfolio: Portfolio) -> None:
    add_track(session, RETURNS)
    account = base(session, portfolio)
    derive_track_estimates(session, portfolio.id, TODAY)
    assert rows_of(session, account) == []
    assert account_health(session, account).estimate is None


def test_a_non_pension_account_is_left_alone(session: Session, portfolio: Portfolio) -> None:
    other = Account(
        portfolio_id=portfolio.id, institution=Institution.OTSAR, display_name="Bank",
        account_kind=AccountKind.BANK_SECURITIES, cash_model=CashModel.OUTSIDE, base_currency="ILS",
    )  # fmt: skip
    session.add(other)
    session.flush()
    assert derive_track_estimates(session, portfolio.id, TODAY) == 0


# --- derived: a new report, any order, undo, other portfolios ----------------------------------


def snapshot(session: Session, account: Account) -> list[tuple[date, str, D]]:
    return [(t.value_date, t.raw_action, t.amount_ccy) for t in rows_of(session, account)]


def test_derive_keeps_what_is_right_and_replaces_the_rest(
    session: Session, portfolio: Portfolio
) -> None:
    account = linked_base(session, portfolio)
    first = [t.id for t in rows_of(session, account)]
    assert derive_track_estimates(session, portfolio.id, TODAY) == 0
    assert [t.id for t in rows_of(session, account)] == first
    add_track(session, {"2026-03": "1.0"})  # the stretch grows by a month
    assert derive_track_estimates(session, portfolio.id, TODAY) == 1
    est = track_estimate(session, account.id)
    assert est is not None and est.to == date(2026, 4, 30)  # March, then April's 2.00
    add_track(session, {"2026-01": "3.0"})  # a restated month replaces the rows
    derive_track_estimates(session, portfolio.id, TODAY)
    assert month_of(rows_of(session, account), 2026, 1)[TRACK_RETURN] == D("3000.00")


def test_a_later_report_replaces_the_stretch(session: Session, portfolio: Portfolio) -> None:
    add_track(session, RETURNS)
    account = base(session, portfolio)
    link(session, account)
    derive_track_estimates(session, portfolio.id, TODAY)
    assert rows_of(session, account)
    report(
        session, account, date(2026, 1, 1), date(2026, 2, 28), "105000.00", opening="100000.00",
        parser="phoenix-quarterly-1",
    )  # fmt: skip
    derive_track_estimates(session, portfolio.id, TODAY)
    # a quarterly report to 28/02 leaves March, which has no return: no stretch, no import
    assert rows_of(session, account) == []
    assert not list(session.scalars(select(Import).where(Import.parser_version == TRACK_PARSER)))
    add_track(session, {"2026-03": "1.00"})
    derive_track_estimates(session, portfolio.id, TODAY)
    (imp,) = session.scalars(select(Import).where(Import.parser_version == TRACK_PARSER))
    assert imp.summary_json is not None and imp.summary_json["after"] == "2026-02-28"
    assert month_of(rows_of(session, account), 2026, 3)[TRACK_RETURN] == D("1050.00")


def test_unlinking_removes_the_rows_and_the_report_line_is_unchanged(
    session: Session, portfolio: Portfolio, settings: Settings
) -> None:
    add_track(session, RETURNS)
    never = base(session, portfolio)
    never.display_name = "Fund"
    before = portfolio_report(
        session, Market(session, portfolio.id), portfolio, date(2026, 2, 28), "ILS", View.NET
    )
    plain = before.lines[0]
    link(session, never)
    derive_track_estimates(session, portfolio.id, TODAY)
    linked = portfolio_report(
        session, Market(session, portfolio.id), portfolio, date(2026, 2, 28), "ILS", View.NET
    )
    assert linked.lines[0].value != plain.value
    undo_track_answer(session, settings, portfolio.id, never.id)
    assert rows_of(session, never) == []
    after = portfolio_report(
        session, Market(session, portfolio.id), portfolio, date(2026, 2, 28), "ILS", View.NET
    )
    assert repr(after.lines[0]) == repr(plain) and repr(after.total) == repr(before.total)
    # "none of these" is the same
    add_track(session, {}, TRACK)
    answer_track(session, settings, portfolio.id, never.id, TRACK)
    assert rows_of(session, never)
    answer_track(session, settings, portfolio.id, never.id, None)
    assert rows_of(session, never) == []


def test_one_track_commit_derives_every_portfolio(session: Session, portfolio: Portfolio) -> None:
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    add_track(session, {})  # the track is known; its months arrive after the links
    accounts = []
    for p in (portfolio, other):
        a = base(session, p)
        link(session, a)
        accounts.append(a)
    assert derive_all_track_estimates(session, TODAY) == 0
    add_track(session, RETURNS)  # the track file's months
    assert derive_all_track_estimates(session, TODAY) == 2
    assert all(rows_of(session, a) for a in accounts)
    assert snapshot(session, accounts[0]) == snapshot(session, accounts[1])


def test_the_rows_are_never_a_transfer_side(session: Session, portfolio: Portfolio) -> None:
    account = linked_base(session, portfolio)
    assert all(is_estimate(t) for t in rows_of(session, account))
    # a withdrawal from another account of the same size would pair with a deposit if it could
    other = pension_account(session, portfolio, "Other")
    session.add(
        Transaction(
            account_id=other.id, import_id=rows_of(session, account)[0].import_id,
            fingerprint="w", value_date=date(2026, 1, 31), type=T.CASH_WITHDRAWAL,
            raw_action="withdrawal", currency="ILS", amount_ccy=D("-1500.00"),
            amount_ils=D("-1500.00"), raw_json={},
        )
    )  # fmt: skip
    session.flush()
    assert suggest_cash_pairs(session, portfolio.id) == []


# --- health, reports and returns -------------------------------------------------------------


def one_line(session: Session, portfolio: Portfolio, end: date):  # type: ignore[no-untyped-def]
    report_ = portfolio_report(
        session, Market(session, portfolio.id), portfolio, end, "ILS", View.NET
    )
    assert not report_.problems, report_.problems
    return report_.lines[0]


def test_health_is_unchanged_apart_from_the_estimate(
    session: Session, portfolio: Portfolio
) -> None:
    add_track(session, RETURNS)
    account = base(session, portfolio)
    plain = account_health(session, account)
    fresh_before = account_freshness(plain, date(2026, 3, 1))
    link(session, account)
    derive_track_estimates(session, portfolio.id, TODAY)
    health = account_health(session, account)
    assert health.status == plain.status == "ok"
    assert health.coverage == plain.coverage and health.opening == plain.opening
    assert account_freshness(health, date(2026, 3, 1)) == fresh_before
    assert fresh_before.data_as_of == date(2025, 12, 31)
    assert plain.valued_to == date(2025, 12, 31)
    assert health.estimate is not None and health.valued_to == date(2026, 2, 28)
    lines = describe(health, lambda s: str(s))
    assert any("estimated from 01/01/2026 to 02/2026 from track 5001" in x for x in lines)


def test_the_report_names_the_estimate_and_counts_it(
    session: Session, portfolio: Portfolio
) -> None:
    add_track(session, RETURNS)
    account = base(session, portfolio)
    plain = one_line(session, portfolio, date(2026, 3, 31))
    assert plain.value == D("100000.00")
    link(session, account)
    derive_track_estimates(session, portfolio.id, TODAY)
    line = one_line(session, portfolio, date(2026, 3, 31))
    # 102,350.00 after January, then -511.75 + 1,500 - 100 - 50 in February
    assert line.value == D("103188.25")
    assert (
        "estimated from 01/01/2026 to 02/2026 from its track's monthly returns (after its "
        "latest report): its returns end there" in line.notes
    )
    assert line.valued_to == date(2026, 2, 28) and line.estimate is not None
    report_ = portfolio_report(
        session, Market(session, portfolio.id), portfolio, date(2026, 3, 31), "ILS", View.NET
    )
    assert report_.total is not None
    assert "some pension values estimated from their track" in report_.total.name
    # a report to February 15: within the stretch, no "returns end there"
    mid = one_line(session, portfolio, date(2026, 2, 28))
    assert "returns end there" not in " ".join(mid.notes) and mid.valued_to is None


def test_returns_include_the_stretch(session: Session, portfolio: Portfolio) -> None:
    add_track(session, RETURNS)
    account = base(session, portfolio)
    link(session, account)
    derive_track_estimates(session, portfolio.id, TODAY)
    market = Market(session, portfolio.id)
    data = [AccountData.load(session, account)]
    whole = period_return(data, market, date(2026, 1, 1), date(2026, 2, 28), "ILS", View.NET)
    assert whole is not None and whole.twr.rate is not None and whole.mwr.rate is not None
    flows = external_flows(session, market, account, date.min, date(2026, 2, 28), "ILS", View.NET)
    assert sum((f.amount for f in flows if f.kind == "closing"), D(0)) == D("103188.25")
    # the two months' gains (+1.00%, -0.50%) less the fees, with the deposits as flows
    assert whole.twr.cumulative is not None and 0.001 < whole.twr.cumulative < 0.006


def test_costs_count_the_estimated_fees(session: Session, portfolio: Portfolio) -> None:
    from tik.analytics.costs import account_costs

    add_track(session, RETURNS)
    account = base(session, portfolio)
    plain = account_costs(
        AccountData.load(session, account), Market(session, portfolio.id), date(2026, 2, 28), "ILS"
    )
    link(session, account)
    derive_track_estimates(session, portfolio.id, TODAY)
    found = account_costs(
        AccountData.load(session, account), Market(session, portfolio.id), date(2026, 2, 28), "ILS"
    )
    fees = lambda ys: sum((y.account_fees for y in ys if y.year == 2026), D(0))  # noqa: E731
    assert fees(plain) == D(0)
    assert fees(found) == D("200.00")  # two months of the -100.00 management fee


# --- the real import flow: orders, a new report, a rebuild -----------------------------------


def yearly(year: int, opening: ms.Parts = (D(0), D(0), D(0))) -> ReportFile:
    return ReportFile(f"y{year}.pdf", ms.clal_yearly_pdf(year=year, opening=opening))


def service(session: Session, settings: Settings, portfolio: Portfolio) -> ImportService:
    return ImportService(session, settings, portfolio.id, today=TODAY)


CLAL = 'כלל פנסיה וגמל בע"מ'
CLAL_RETURNS: dict[str, str | None] = {"2025-01": "1.5", "2025-02": "0.5", "2025-03": "-1.0"}


def commit(svc: ImportService, file: ReportFile, account: Account | None = None) -> Account:
    imp = svc.stage(file)
    if account is None:
        account = svc.create_account(imp.id, ms.CLAL_FUND)
    else:
        svc.update(imp.id, account_id=account.id)
    svc.commit(imp.id)
    return account


def clal_rows(session: Session) -> list[tuple[date, str, D]]:
    return [
        (t.value_date, t.raw_action, t.amount_ccy)
        for t in session.scalars(
            select(Transaction).order_by(Transaction.value_date, Transaction.id)
        )
        if (t.raw_json or {}).get("estimate") == "track months"
    ]


def test_every_order_of_reports_track_file_and_link_ends_the_same(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    results = []
    for n, order in enumerate(itertools.permutations(["a", "b", "track", "link"])):
        if not (
            order.index("link") > order.index("a") and order.index("link") > order.index("track")
        ):
            continue  # the link needs a report to name the fund and a track to pick
        p = Portfolio(name=f"P{n}")
        session.add(p)
        session.flush()
        svc = service(session, settings, p)
        account: Account | None = None
        for step in order:
            if step == "a":
                account = commit(svc, yearly(2023), account)
            elif step == "b":
                account = commit(svc, yearly(2024, CLOSING_2023), account)
            elif step == "track":
                add_track(session, CLAL_RETURNS, 6001, CLAL)
                derive_all_track_estimates(session, TODAY)
            else:
                assert account is not None
                answer_track(session, settings, p.id, account.id, 6001)
        assert account is not None
        found = [(t.value_date, t.raw_action, t.amount_ccy) for t in rows_of(session, account)]
        results.append(found)
    assert len(results) >= 2 and results[0], "the orders should leave a stretch"
    assert all(r == results[0] for r in results)


def test_a_new_report_replaces_the_stretch_without_removed_rows(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    add_track(session, {"2024-01": "1.0", "2024-02": "1.0", **CLAL_RETURNS}, 6001, CLAL)
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    answer_track(session, settings, portfolio.id, account.id, 6001)
    old = clal_rows(session)
    assert old and old[0][0] == date(2024, 1, 31)
    imp = svc.stage(yearly(2024, CLOSING_2023))
    svc.update(imp.id, account_id=account.id)
    preview = svc.preview(imp.id)
    assert preview.diff is not None and not preview.diff.removed
    svc.commit(imp.id)
    (derived,) = session.scalars(select(Import).where(Import.parser_version == TRACK_PARSER))
    assert derived.summary_json is not None and derived.summary_json["after"] == "2024-12-31"
    new = clal_rows(session)
    assert new and new[0][0] == date(2025, 1, 31)
    # a report past the track's data: no stretch, no import
    commit(
        svc,
        ReportFile(
            "y2025.pdf",
            ms.clal_yearly_pdf(
                year=2025, opening=ms.clal_yearly_closing(year=2024, opening=CLOSING_2023)
            ),
        ),
        account,
    )
    assert clal_rows(session) == []
    assert not list(session.scalars(select(Import).where(Import.parser_version == TRACK_PARSER)))


def test_a_rebuild_ends_where_it_started(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    add_track(session, CLAL_RETURNS, 6001, CLAL)
    svc = service(session, settings, portfolio)
    account = commit(svc, yearly(2023))
    commit(svc, yearly(2024, CLOSING_2023), account)
    answer_track(session, settings, portfolio.id, account.id, 6001)
    # the reports' raw files stay in the raw store: put them there as the import flow does
    before = clal_rows(session)
    line_before = one_clal_line(session, portfolio)
    assert before and not raw_audit(session, settings)
    rebuild(session, settings)
    assert clal_rows(session) == before
    assert repr(one_clal_line(session, portfolio)) == repr(line_before)
    assert session.get(Account, account.id).pension_track_id == 6001  # type: ignore[union-attr]


def one_clal_line(session: Session, portfolio: Portfolio):  # type: ignore[no-untyped-def]
    return portfolio_report(
        session, Market(session, portfolio.id), portfolio, date(2025, 3, 31), "ILS", View.NET
    )


def test_an_estimate_of_an_account_that_stopped_being_a_pension_goes(
    session: Session, portfolio: Portfolio
) -> None:
    account = linked_base(session, portfolio)
    assert rows_of(session, account)
    account.institution = Institution.OTSAR
    session.flush()
    assert derive_track_estimates(session, portfolio.id, TODAY) == 1
    assert rows_of(session, account) == []
