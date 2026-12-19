"""After an import, tik asks about quiet days and transfers whose arrival an export leaves out."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import Settings, get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    ReportKind,
    TransactionType,
    TransferOutcome,
)
from tik.db.migrate import migrate
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    Portfolio,
    QuietPeriod,
    Security,
    Transaction,
)
from tik.db.session import open_database
from tik.importers.base import ReportFile
from tik.ingest.rebuild import rebuild
from tik.ingest.staging import ImportService
from tik.marketdata.names import DisplayNames, display_names, shown_as
from tik.reconcile.followups import arrival_question, ask_followups, unmatched_question
from tik.reconcile.health import account_health
from tik.reconcile.quiet import confirm_quiet, confirmed_quiet, suggest_quiet, undo_quiet
from tik.reconcile.report import run as report
from tik.reconcile.transfers import (
    DERIVED_ARRIVAL,
    Answer,
    answers,
    confirm_arrival,
    confirm_pair,
    set_outcome,
    suggest_arrivals,
    suggest_pairs,
    undo,
    unmatched_outs,
)

from .synthetic import make_synthetic as ms

SELL = [("מכירה", None, TransactionType.SELL)]
ETF_LINE = (ms.ETF[1], ms.ETF[0], D(40), D(1500), D(1550), D("620.00"))  # Otsar sends 40 units
# Realistic cash (as in test_health), plus the units that arrived from Otsar.
EOD_LINES = [
    *[(*line[:2], D(10000), *line[3:5], D(10000)) if line[1] == "-" else line
      for line in ms.EXC_EOD_LINES],
    ETF_LINE,
]  # fmt: skip
TRANSFER_DAY = date(2025, 4, 15)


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
def svc(session: Session, settings: Settings) -> ImportService:
    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    return ImportService(session, settings, portfolio.id, today=date(2026, 11, 1))


def load(svc: ImportService, name: str, data: bytes, account: Account | None = None,
         **update: object) -> Account:  # fmt: skip
    imp = svc.stage(ReportFile(name, data))
    if account is not None:
        svc.update(imp.id, account_id=account.id)
    elif svc.preview(imp.id).account_id is None:
        svc.create_account(imp.id, name)
    if update:
        svc.update(imp.id, **update)  # type: ignore[arg-type]
    account_id = imp.account_id
    svc.commit(imp.id)
    found = svc.session.get(Account, account_id)
    assert found is not None
    return found


def two_accounts(svc: ImportService, eod_as_of: str = "30/06/2025") -> tuple[Account, Account]:
    otsar = load(svc, "o.xls", ms.otsar_transactions_xls())
    exc = load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=SELL)
    load(svc, "eod.xlsx", ms.excellence_end_of_day_xlsx(EOD_LINES, as_of=eod_as_of), account=exc)
    return otsar, exc


def test_arrival_suggested_confirmed_and_kept(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    otsar, exc = two_accounts(svc)
    etf = ms.ETF[0]
    h = account_health(session, exc)
    assert h.opening is not None and D(40) in h.opening.quantities.values()  # held from T

    (s,) = suggest_arrivals(session, svc.portfolio_id)
    out = session.get(Transaction, s.out_id)
    assert out is not None and out.account_id == otsar.id
    assert (s.sender_id, s.account_id, s.quantity, s.value_date) == (
        otsar.id, exc.id, "40", TRANSFER_DAY
    )  # fmt: skip

    ref = confirm_arrival(session, svc.portfolio_id, s.out_id, exc.id)
    arrival = session.scalar(select(Transaction).where(Transaction.raw_action == DERIVED_ARRIVAL))
    assert arrival is not None and arrival.transfer_ref == out.transfer_ref == ref
    assert (arrival.account_id, arrival.type, arrival.quantity, arrival.amount_ccy) == (
        exc.id, TransactionType.SECURITY_TRANSFER_IN, D(40), D(0)
    )  # fmt: skip
    assert arrival.value_date == TRANSFER_DAY
    for security in session.scalars(select(Security).where(Security.currency.is_(None))):
        security.currency = "USD"  # the foreign fund's holdings report doesn't name it
    session.flush()
    h = account_health(session, exc)
    etf_id = session.scalar(select(Security.id).where(Security.tase_number == etf))
    assert h.opening is not None and h.opening.quantities.get(etf_id, D(0)) == 0
    assert h.status == "ok", h.messages
    assert suggest_arrivals(session, svc.portfolio_id) == []
    with pytest.raises(ValueError, match="already paired"):
        confirm_arrival(session, svc.portfolio_id, s.out_id, exc.id)

    # Re-importing the receiving account's file (a changed copy) leaves the arrival alone.
    extra = ms.ExcTx(date(2025, 6, 20), "העברה", ("-", "העברה"), D(5), D(1), D("5.00"))
    again = svc.stage(ReportFile("e2.xlsx", ms.excellence_transactions_xlsx([*ms.EXC_TXS, extra])))
    svc.update(again.id, account_id=exc.id, mappings=SELL)
    svc.commit(again.id)
    assert session.scalar(select(Transaction.id).where(Transaction.raw_action == DERIVED_ARRIVAL))

    # A re-import of the sender's file without the transfer removes the arrival with it.
    shorter = [t for t in ms.OTSAR_TXS if t.security != ms.ETF or t.quantity >= 0]
    imp = svc.stage(ReportFile("o2.xls", ms.otsar_transactions_xls(shorter)))
    svc.update(imp.id, account_id=otsar.id)
    svc.commit(imp.id)
    assert (
        session.scalar(select(Transaction.id).where(Transaction.raw_action == DERIVED_ARRIVAL))
        is None
    )
    assert session.scalars(select(Import).where(Import.account_id == exc.id)).all()  # files stay
    assert not [i for i in session.scalars(select(Import)) if i.file_name.startswith("derived")]


def test_confirm_arrival_errors(svc: ImportService, session: Session) -> None:
    otsar, exc = two_accounts(svc)
    (s,) = suggest_arrivals(session, svc.portfolio_id)
    with pytest.raises(ValueError, match="another account"):
        confirm_arrival(session, svc.portfolio_id, s.out_id, otsar.id)
    deposit = session.scalars(
        select(Transaction).where(Transaction.type == TransactionType.CASH_DEPOSIT)
    ).first()
    assert deposit is not None
    with pytest.raises(ValueError, match="not a transfer out"):
        confirm_arrival(session, svc.portfolio_id, deposit.id, otsar.id)
    with pytest.raises(ValueError, match="not found"):
        confirm_arrival(session, svc.portfolio_id, 99999, exc.id)
    stranger = Portfolio(name="Stranger")
    session.add(stranger)
    session.flush()
    with pytest.raises(ValueError, match="not found"):
        confirm_arrival(session, stranger.id, s.out_id, exc.id)
    assert suggest_arrivals(session, stranger.id) == []


def test_no_arrival_when_the_units_are_explained(svc: ImportService, session: Session) -> None:
    """The receiving account doesn't hold the units at T: nothing to suggest."""
    load(svc, "o.xls", ms.otsar_transactions_xls())
    exc = load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=SELL)
    lines = [line for line in EOD_LINES if line is not ETF_LINE]
    load(svc, "eod.xlsx", ms.excellence_end_of_day_xlsx(lines), account=exc)
    assert suggest_arrivals(session, svc.portfolio_id) == []


def test_quiet_days_suggested_with_a_hint_and_confirmed(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    _, exc = two_accounts(svc, eod_as_of="10/07/2025")
    h = account_health(session, exc)
    assert h.status == "fail"
    assert "transactions missing from 01/07/2025 to 10/07/2025" in [m.text for m in h.messages]
    # The gap hides the opening, so no arrival can be matched yet, and Excellence may hold them:
    # not asked what happened to them either.
    assert suggest_arrivals(session, svc.portfolio_id) == []
    assert unmatched_outs(session, svc.portfolio_id) == []

    (q,) = suggest_quiet(session, settings, svc.portfolio_id)
    assert (q.account_id, q.start, q.end, q.last_trade) == (
        exc.id, date(2025, 7, 1), date(2025, 7, 10), date(2025, 6, 30)
    )  # fmt: skip
    with pytest.raises(ValueError, match="can confirm as quiet"):
        confirm_quiet(
            session, settings, svc.portfolio_id, exc.id, date(2025, 7, 2), date(2025, 7, 10)
        )
    confirm_quiet(session, settings, svc.portfolio_id, exc.id, q.start, q.end)
    h = account_health(session, exc)
    assert not [m for m in h.messages if "missing" in m.text]
    assert suggest_quiet(session, settings, svc.portfolio_id) == []
    assert len(suggest_arrivals(session, svc.portfolio_id)) == 1  # now it can

    # A later file with a transaction in those days: the data is complete, but it's flagged.
    late = ms.ExcTx(date(2025, 7, 5), "העברה", ("-", "העברה"), D(5), D(1), D("5.00"))
    load(svc, "e3.xlsx", ms.excellence_transactions_xlsx([late]), account=exc,
         period=(date(2025, 7, 1), date(2025, 7, 10)))  # fmt: skip
    texts = [m.text for m in account_health(session, exc).messages]
    assert (
        "1 transaction(s) between 01/07/2025 and 10/07/2025, which were confirmed as quiet" in texts
    )


def test_long_gaps_are_not_quiet(svc: ImportService, session: Session, settings: Settings) -> None:
    two_accounts(svc, eod_as_of="15/08/2025")  # 46 days after the export: a missing file
    assert suggest_quiet(session, settings, svc.portfolio_id) == []


def test_ask_followups(svc: ImportService, session: Session, settings: Settings) -> None:
    two_accounts(svc, eod_as_of="10/07/2025")
    printed: list[str] = []
    ask_followups(
        session, settings, svc.portfolio_id, lambda q: "y", printed.append, assume_yes=True
    )
    assert len(printed) == 1 and printed[0].startswith("to confirm: ")
    assert "no trade after 30/06/2025" in printed[0]
    assert session.scalar(select(QuietPeriod.id)) is None  # --yes never confirms

    questions: list[str] = []

    def no(q: str) -> str:
        questions.append(q)
        return "n"

    ask_followups(session, settings, svc.portfolio_id, no, printed.append, assume_yes=False)
    assert len(questions) == 1 and session.scalar(select(QuietPeriod.id)) is None

    printed.clear()
    ask_followups(
        session, settings, svc.portfolio_id, lambda q: "y", printed.append, assume_yes=False
    )
    assert printed == ["recorded as quiet", "recorded the arrival"]
    assert session.scalar(select(Transaction.id).where(Transaction.raw_action == DERIVED_ARRIVAL))


def test_commands(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        portfolio = Portfolio(name="Portfolio")
        s.add(portfolio)
        s.flush()
        svc = ImportService(s, settings, portfolio.id, today=date(2026, 11, 1))
        otsar, exc = two_accounts(svc, eod_as_of="10/07/2025")
        s.commit()
        exc_id = exc.id
    db.close()
    capsys.readouterr()
    assert main(["quiet", "--portfolio", "Nobody"]) == 1
    assert main(["quiet", "--portfolio", "Portfolio"]) == 0
    assert f"tik quiet --portfolio Portfolio --confirm {exc_id}" in capsys.readouterr().out
    assert main(["health", "--portfolio", "Portfolio"]) == 1
    assert "to confirm:" in capsys.readouterr().out
    assert main(["quiet", "--portfolio", "Portfolio", "--confirm", "999"]) == 1
    assert main(["quiet", "--portfolio", "Portfolio", "--confirm", str(exc_id)]) == 0
    assert "recorded 01/07/2025-10/07/2025 as quiet" in capsys.readouterr().out
    assert main(["quiet", "--portfolio", "Portfolio"]) == 0
    assert "no gaps to confirm" in capsys.readouterr().out

    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    listed = capsys.readouterr().out
    hint = next(line for line in listed.splitlines() if "--arrival" in line)
    out_id, account_id = hint.split()[-2:]
    assert account_id == str(exc_id)
    assert main(["transfers", "--portfolio", "Portfolio", "--arrival", out_id, str(otsar.id)]) == 1
    assert "can't add the arrival" in capsys.readouterr().out
    assert main(["transfers", "--portfolio", "Portfolio", "--arrival", out_id, account_id]) == 0
    assert "added the arrival" in capsys.readouterr().out
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    listed = capsys.readouterr().out
    assert "no transfers to confirm" in listed
    assert f"answered: transfer {out_id} on 15/04/2025: arrival with in" in listed
    assert f"to change: tik transfers --portfolio Portfolio --undo {out_id}" in listed
    # Change the answer: undo it, then say the units were sold.
    assert main(["transfers", "--portfolio", "Portfolio", "--undo", out_id]) == 0
    assert f"undid the arrival of transfer {out_id}" in capsys.readouterr().out
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    assert "--arrival" in capsys.readouterr().out  # asked again
    assert main(["transfers", "--portfolio", "Portfolio", "--outcome", out_id, "lost"]) == 1
    assert "can't record it" in capsys.readouterr().out
    assert main(["transfers", "--portfolio", "Portfolio", "--outcome", out_id, "sold"]) == 0
    assert f"recorded transfer {out_id} as sold" in capsys.readouterr().out
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    assert f"transfer {out_id} on 15/04/2025: sold;" in capsys.readouterr().out
    assert main(["transfers", "--portfolio", "Portfolio", "--undo", out_id]) == 0
    assert main(["transfers", "--portfolio", "Portfolio", "--undo", "99999"]) == 1
    assert "can't undo: transaction not found" in capsys.readouterr().out
    # Quiet days too.
    assert main(["quiet", "--portfolio", "Portfolio"]) == 0
    hint = next(line for line in capsys.readouterr().out.splitlines() if "--undo" in line)
    assert hint.startswith(f"confirmed: account {exc_id}, 01/07/2025-10/07/2025; to undo:")
    assert main(["quiet", "--portfolio", "Portfolio", "--undo", "999"]) == 1
    assert "no confirmed quiet period 999" in capsys.readouterr().out
    assert main(["quiet", "--portfolio", "Portfolio", "--undo", hint.split()[-1]]) == 0
    assert "01/07/2025-10/07/2025 is no longer quiet" in capsys.readouterr().out
    assert main(["quiet", "--portfolio", "Portfolio"]) == 0
    assert f"--confirm {exc_id}" in capsys.readouterr().out  # suggested again


def test_commands_ask_what_happened(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        portfolio = Portfolio(name="Portfolio")
        s.add(portfolio)
        s.flush()
        load(ImportService(s, settings, portfolio.id, today=date(2026, 11, 1)), "o.xls",
             ms.otsar_transactions_xls())  # fmt: skip
        s.commit()
        out_id = transfer_out(s).id
    db.close()
    capsys.readouterr()
    main(["health", "--portfolio", "Portfolio"])
    printed = capsys.readouterr().out
    assert "to answer: 40 units of" in printed and "What happened to them" in printed
    assert f"tik transfers --portfolio Portfolio --outcome {out_id} sold|given|elsewhere" in printed
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    assert f"--outcome {out_id} sold|given|elsewhere" in capsys.readouterr().out


def test_one_gap_listed_twice_is_suggested_once(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    """An empty month between two exports, with the holdings report at its end."""
    _, exc = two_accounts(svc, eod_as_of="31/07/2025")
    august = ms.ExcTx(date(2025, 8, 5), "העברה", ("-", "העברה"), D(5), D(1), D("5.00"))
    # The next export runs to the end of September, so June's segment is the closer one and
    # July is both "after the segment" and "before the next".
    load(svc, "e8.xlsx", ms.excellence_transactions_xlsx([august]), account=exc,
         period=(date(2025, 8, 1), date(2025, 9, 30)))  # fmt: skip
    gap = (date(2025, 7, 1), date(2025, 7, 31))
    assert [(w.start, w.end) for w in account_health(session, exc).coverage.missing] == [gap, gap]
    (q,) = suggest_quiet(session, settings, svc.portfolio_id)
    assert (q.start, q.end) == gap
    printed: list[str] = []
    ask_followups(session, settings, svc.portfolio_id, lambda _: "y", printed.append, False)
    assert printed[0] == "recorded as quiet"


def test_arrival_only_between_start_and_holdings_date(svc: ImportService, session: Session) -> None:
    load(svc, "o.xls", ms.otsar_transactions_xls())
    exc = load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=SELL)
    # Holdings dated before the transfer: the transfer can't explain the opening position.
    load(svc, "eod.xlsx", ms.excellence_end_of_day_xlsx(EOD_LINES, as_of="10/04/2025"),
         account=exc)  # fmt: skip
    assert suggest_arrivals(session, svc.portfolio_id) == []
    out = session.scalar(
        select(Transaction).where(Transaction.type == TransactionType.SECURITY_TRANSFER_OUT)
    )
    assert out is not None
    with pytest.raises(ValueError, match="start date and holdings date"):
        confirm_arrival(session, svc.portfolio_id, out.id, exc.id)


def test_a_real_arrival_elsewhere_wins(svc: ImportService, session: Session) -> None:
    otsar, _ = two_accounts(svc)
    third = Account(portfolio_id=otsar.portfolio_id, institution=otsar.institution,
                    display_name="C",
                    account_kind=otsar.account_kind, cash_model=otsar.cash_model,
                    base_currency="ILS")  # fmt: skip
    session.add(third)
    session.flush()
    out = session.scalar(
        select(Transaction).where(Transaction.type == TransactionType.SECURITY_TRANSFER_OUT)
    )
    assert out is not None
    arrival = Transaction(account_id=third.id, import_id=out.import_id,
                          security_id=out.security_id, fingerprint="in", value_date=TRANSFER_DAY,
                          type=TransactionType.SECURITY_TRANSFER_IN, raw_action="x",
                          quantity=D(40), currency="ILS", amount_ccy=D(0), raw_json={})  # fmt: skip
    session.add(arrival)
    session.flush()
    assert suggest_arrivals(session, svc.portfolio_id) == []  # it's a pair to confirm instead


def test_a_moved_sender_row_drops_the_arrival(svc: ImportService, session: Session) -> None:
    otsar, exc = two_accounts(svc)
    (s,) = suggest_arrivals(session, svc.portfolio_id)
    confirm_arrival(session, svc.portfolio_id, s.out_id, exc.id)
    # The date is part of a row's identity, so the old row goes and a new one comes in.
    changed = [
        t
        if t.security != ms.ETF or t.quantity >= 0
        else dataclasses.replace(t, day=date(2025, 4, 16))
        for t in ms.OTSAR_TXS
    ]
    imp = svc.stage(ReportFile("o2.xls", ms.otsar_transactions_xls(changed)))
    svc.update(imp.id, account_id=otsar.id)
    svc.commit(imp.id)
    assert (
        session.scalar(select(Transaction.id).where(Transaction.raw_action == DERIVED_ARRIVAL))
        is None
    )
    assert len(suggest_arrivals(session, svc.portfolio_id)) == 1  # suggested again, on the new date


def test_hint_from_an_unreadable_file_is_none(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    two_accounts(svc, eod_as_of="10/07/2025")
    for f in settings.raw_store.iterdir():
        f.unlink()
    (q,) = suggest_quiet(session, settings, svc.portfolio_id)
    assert q.last_trade is None


def test_ask_followups_lists_arrivals_with_yes(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    two_accounts(svc)
    printed: list[str] = []
    ask_followups(session, settings, svc.portfolio_id, lambda _: "y", printed.append, True)
    assert len(printed) == 1 and "Did they move there?" in printed[0]


def test_derived_arrival_in_a_spark_account_keeps_its_running_balance(
    svc: ImportService, session: Session
) -> None:
    otsar = load(svc, "o.xls", ms.otsar_transactions_xls())
    year = (date(2025, 1, 1), date(2025, 12, 31))
    remap = [("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)]
    imp = svc.stage(ReportFile("s.xlsx", ms.spark_transactions_xlsx()))
    spark = svc.create_account(imp.id, "S", AccountKind.HISHTALMUT)
    svc.update(imp.id, period=year, mappings=remap)
    svc.commit(imp.id)
    load(svc, "sh.xlsx", ms.spark_holdings_xlsx(), account=spark, as_of=date(2025, 6, 30))
    out = session.scalar(
        select(Transaction).where(Transaction.type == TransactionType.SECURITY_TRANSFER_OUT)
    )
    assert out is not None and otsar.id == out.account_id
    confirm_arrival(session, svc.portfolio_id, out.id, spark.id)
    texts = [m.text for m in account_health(session, spark).messages]
    assert not [t for t in texts if "running balance" in t]
    from tik.ingest.account_match import _stored_steps

    assert _stored_steps(session, spark.id)  # the chain is still there


def test_a_sender_row_with_other_units_drops_the_arrival(
    svc: ImportService, session: Session
) -> None:
    """Same day, security and type: matched in place, so the derived arrival must go."""
    otsar, exc = two_accounts(svc)
    (s,) = suggest_arrivals(session, svc.portfolio_id)
    confirm_arrival(session, svc.portfolio_id, s.out_id, exc.id)
    changed = [
        t if t.security != ms.ETF or t.quantity >= 0 else dataclasses.replace(t, quantity=D(-35))
        for t in ms.OTSAR_TXS
    ]
    imp = svc.stage(ReportFile("o2.xls", ms.otsar_transactions_xls(changed)))
    svc.update(imp.id, account_id=otsar.id)
    svc.commit(imp.id)
    out = session.get(Transaction, s.out_id)
    assert out is not None and out.quantity == D(-35) and out.transfer_ref is None  # same row
    derived = select(Transaction.id).where(Transaction.raw_action == DERIVED_ARRIVAL)
    assert session.scalar(derived) is None


# --- several fitting accounts, outcomes and undoing answers ------------------------------------


def holder(session: Session, portfolio_id: int, security_id: int, name: str = "Third",
           start: date = date(2025, 1, 1), end: date = date(2025, 6, 30)) -> Account:  # fmt: skip
    """An account holding the transferred units from its start (01/01/2025) with no
    transaction bringing them in: transactions covered to 30/06/2025, holdings that day. With
    another `start` or `end`, its transactions cover that period instead (an `end` before the
    holdings date leaves a gap, and its opening can't be worked out)."""
    account = Account(portfolio_id=portfolio_id, institution=Institution.OTSAR, display_name=name,
                      account_kind=AccountKind.BANK_SECURITIES, cash_model=CashModel.OUTSIDE,
                      base_currency="ILS")  # fmt: skip
    session.add(account)
    session.flush()
    for kind in (ReportKind.TRANSACTIONS, ReportKind.HOLDINGS):
        imp = Import(portfolio_id=portfolio_id, account_id=account.id,
                     institution=Institution.OTSAR,
                     report_kind=kind, file_name=f"{name}-{kind}", file_sha256=f"{name}{kind}",
                     raw_path="", imported_at=datetime.now(UTC), status=ImportStatus.COMMITTED,
                     period_from=start, period_to=end, as_of=date(2025, 6, 30))  # fmt: skip
        session.add(imp)
        session.flush()
    session.add(HoldingsSnapshot(account_id=account.id, import_id=imp.id, as_of=date(2025, 6, 30),
                                 security_id=security_id, quantity=D(40)))  # fmt: skip
    session.flush()
    return account


def transfer_out(session: Session) -> Transaction:
    out = session.scalar(
        select(Transaction).where(Transaction.type == TransactionType.SECURITY_TRANSFER_OUT)
    )
    assert out is not None and out.security_id is not None
    return out


def test_every_fitting_account_is_suggested(
    svc: ImportService, session: Session, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    _, exc = two_accounts(svc)
    out = transfer_out(session)
    third = holder(session, svc.portfolio_id, out.security_id)  # type: ignore[arg-type]
    found = suggest_arrivals(session, svc.portfolio_id)
    assert [(s.out_id, s.account_id, s.accounts) for s in found] == [
        (out.id, exc.id, (exc.id, third.id)), (out.id, third.id, (exc.id, third.id))]  # fmt: skip
    assert unmatched_outs(session, svc.portfolio_id) == []
    question = arrival_question(session, found[1])
    assert question == arrival_question(session, found[0])  # one question for the transfer
    assert question.endswith("each hold them with no record of them arriving. Which one "
                             "received them?")  # fmt: skip
    session.commit()
    printed: list[str] = []
    report("Portfolio", settings, printed.append)
    assert sum("Which one received them?" in line for line in printed) == 1
    for account in (exc, third):
        assert (f"  if account {account.id}: tik transfers --portfolio Portfolio --arrival "
                f"{out.id} {account.id}") in printed  # fmt: skip
    capsys.readouterr()
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    assert f"if account {third.id}: tik transfers" in capsys.readouterr().out
    asked: list[str] = []

    def none(q: str) -> str:
        asked.append(q)
        return ""

    ask_followups(session, settings, svc.portfolio_id, none, asked.append, assume_yes=False)
    assert len(asked) == 1 and "1 = Third" not in asked[0] and "2 = Third" in asked[0]
    assert len(suggest_arrivals(session, svc.portfolio_id)) == 2  # nothing recorded
    printed.clear()
    ask_followups(session, settings, svc.portfolio_id, lambda _: "2", printed.append, False)
    assert printed == ["recorded the arrival"]
    assert session.scalar(select(Transaction.account_id).where(
        Transaction.raw_action == DERIVED_ARRIVAL)) == third.id  # fmt: skip
    assert suggest_arrivals(session, svc.portfolio_id) == []


def test_a_transfer_no_account_fits_is_asked_about(svc: ImportService, session: Session) -> None:
    otsar = load(svc, "o.xls", ms.otsar_transactions_xls())  # Excellence isn't in tik
    out = transfer_out(session)
    (u,) = unmatched_outs(session, svc.portfolio_id)
    assert (u.out_id, u.sender_id, u.quantity, u.value_date) == (
        out.id, otsar.id, "40", TRANSFER_DAY)  # fmt: skip
    assert unmatched_question(session, u).endswith("What happened to them: sold, given to someone "
                                                   "else, or moved to an account that isn't in "
                                                   "tik?")  # fmt: skip
    set_outcome(session, svc.portfolio_id, out.id, TransferOutcome.ELSEWHERE)
    assert unmatched_outs(session, svc.portfolio_id) == []
    assert answers(session, svc.portfolio_id) == [
        Answer(out.id, "outcome", None, None, TransferOutcome.ELSEWHERE, out.security_id, "40",
               TRANSFER_DAY)]  # fmt: skip
    set_outcome(session, svc.portfolio_id, out.id, TransferOutcome.SOLD)  # changed
    assert out.transfer_outcome is TransferOutcome.SOLD
    assert undo(session, svc.portfolio_id, out.id) == "outcome"
    assert [x.out_id for x in unmatched_outs(session, svc.portfolio_id)] == [out.id]  # asked again
    with pytest.raises(ValueError, match="no answer to undo"):
        undo(session, svc.portfolio_id, out.id)
    buy = session.scalars(
        select(Transaction).where(Transaction.type == TransactionType.BUY)
    ).first()
    assert buy is not None
    with pytest.raises(ValueError, match="not a transfer out"):
        set_outcome(session, svc.portfolio_id, buy.id, TransferOutcome.GIVEN)
    with pytest.raises(ValueError, match="not a transfer out"):
        undo(session, svc.portfolio_id, buy.id)
    stranger = Portfolio(name="Stranger")
    session.add(stranger)
    session.flush()
    with pytest.raises(ValueError, match="not found"):
        set_outcome(session, stranger.id, out.id, TransferOutcome.GIVEN)
    with pytest.raises(ValueError, match="not found"):
        undo(session, stranger.id, 99999)


def test_an_outcome_answers_an_arrival_question_and_a_confirmation_clears_it(
    svc: ImportService, session: Session
) -> None:
    _, exc = two_accounts(svc)
    (s,) = suggest_arrivals(session, svc.portfolio_id)
    set_outcome(session, svc.portfolio_id, s.out_id, TransferOutcome.GIVEN)  # "no": given away
    assert suggest_arrivals(session, svc.portfolio_id) == []
    assert unmatched_outs(session, svc.portfolio_id) == []
    confirm_arrival(session, svc.portfolio_id, s.out_id, exc.id)  # changed their mind (CLI)
    out = session.get(Transaction, s.out_id)
    assert out is not None and out.transfer_outcome is None and out.transfer_ref is not None
    with pytest.raises(ValueError, match="paired"):
        set_outcome(session, svc.portfolio_id, s.out_id, TransferOutcome.SOLD)
    (answer,) = answers(session, svc.portfolio_id)
    arrival = session.scalar(select(Transaction).where(Transaction.raw_action == DERIVED_ARRIVAL))
    assert arrival is not None
    assert (answer.kind, answer.in_id, answer.account_id) == ("arrival", arrival.id, exc.id)
    with pytest.raises(ValueError, match="not a transfer out"):
        undo(session, svc.portfolio_id, arrival.id)  # by the row the units left
    assert undo(session, svc.portfolio_id, s.out_id) == "arrival"
    assert session.scalar(select(Transaction.id).where(Transaction.raw_action == DERIVED_ARRIVAL)
                          ) is None  # fmt: skip
    assert not [i for i in session.scalars(select(Import)) if i.file_name.startswith("derived")]
    assert out.transfer_ref is None
    assert len(suggest_arrivals(session, svc.portfolio_id)) == 1  # suggested again


def test_undoing_a_pair(svc: ImportService, session: Session) -> None:
    two_accounts(svc)
    out = transfer_out(session)
    third = holder(session, svc.portfolio_id, out.security_id, "Third")  # type: ignore[arg-type]
    arrival = Transaction(account_id=third.id, import_id=out.import_id,
                          security_id=out.security_id, fingerprint="in", value_date=TRANSFER_DAY,
                          type=TransactionType.SECURITY_TRANSFER_IN, raw_action="x",
                          quantity=D(40), currency="ILS", amount_ccy=D(0), raw_json={})  # fmt: skip
    session.add(arrival)
    session.flush()
    set_outcome(session, svc.portfolio_id, out.id, TransferOutcome.SOLD)
    (pair,) = suggest_pairs(session, svc.portfolio_id)  # new evidence: both sides reported
    confirm_pair(session, svc.portfolio_id, pair.out_id, pair.in_id)
    assert out.transfer_outcome is None
    (answer,) = answers(session, svc.portfolio_id)
    assert (answer.kind, answer.in_id, answer.account_id) == ("pair", arrival.id, third.id)
    assert undo(session, svc.portfolio_id, out.id) == "pair"
    assert out.transfer_ref is None and arrival.transfer_ref is None
    assert session.get(Transaction, arrival.id) is not None  # a reported row stays
    assert [(p.out_id, p.in_id) for p in suggest_pairs(session, svc.portfolio_id)] == [
        (out.id, arrival.id)]  # fmt: skip


def test_a_changed_sender_row_drops_the_outcome(svc: ImportService, session: Session) -> None:
    otsar = load(svc, "o.xls", ms.otsar_transactions_xls())
    out = transfer_out(session)
    set_outcome(session, svc.portfolio_id, out.id, TransferOutcome.SOLD)
    # A copy where only another row changed (a fee): the transfer row and its answer stay.
    fee = [dataclasses.replace(t, fee=D("-8.00"), custody=D("-8.00")) if t is ms.OTSAR_TXS[-1]
           else t for t in ms.OTSAR_TXS]  # fmt: skip
    imp = svc.stage(ReportFile("o-fee.xls", ms.otsar_transactions_xls(fee)))
    svc.update(imp.id, account_id=otsar.id)
    svc.commit(imp.id)
    assert out.transfer_outcome is TransferOutcome.SOLD
    out.transfer_outcome_in_key = "1:stale"  # a key left over must go with the answer
    changed = [
        t if t.security != ms.ETF or t.quantity >= 0 else dataclasses.replace(t, quantity=D(-35))
        for t in ms.OTSAR_TXS
    ]
    imp = svc.stage(ReportFile("o2.xls", ms.otsar_transactions_xls(changed)))
    svc.update(imp.id, account_id=otsar.id)
    svc.commit(imp.id)
    assert out.quantity == D(-35) and out.transfer_outcome is None  # the same row, asked again
    assert out.transfer_outcome_in_key is None
    assert [u.out_id for u in unmatched_outs(session, svc.portfolio_id)] == [out.id]


def test_undoing_a_quiet_period(svc: ImportService, session: Session, settings: Settings) -> None:
    _, exc = two_accounts(svc, eod_as_of="10/07/2025")
    (q,) = suggest_quiet(session, settings, svc.portfolio_id)
    confirm_quiet(session, settings, svc.portfolio_id, exc.id, q.start, q.end)
    (period,) = confirmed_quiet(session, svc.portfolio_id)
    assert (period.account_id, period.start, period.end) == (exc.id, q.start, q.end)
    stranger = Portfolio(name="Stranger")
    session.add(stranger)
    session.flush()
    assert confirmed_quiet(session, stranger.id) == []
    with pytest.raises(ValueError, match="no confirmed quiet period"):
        undo_quiet(session, stranger.id, period.id)
    assert undo_quiet(session, svc.portfolio_id, period.id) is period
    assert confirmed_quiet(session, svc.portfolio_id) == []
    assert suggest_quiet(session, settings, svc.portfolio_id) == [q]  # suggested again
    assert account_health(session, exc).status == "fail"


def second_transfer(session: Session, out: Transaction) -> Transaction:
    """Another 40 units out of the sender, a month after the first."""
    again = Transaction(account_id=out.account_id, import_id=out.import_id,
                        security_id=out.security_id, fingerprint="out-2",
                        value_date=date(2025, 5, 15), type=TransactionType.SECURITY_TRANSFER_OUT,
                        raw_action="x", quantity=D(-40), currency="ILS", amount_ccy=D(0),
                        raw_json={})  # fmt: skip
    session.add(again)
    session.flush()
    return again


def test_an_account_fitting_two_transfers_receives_only_one(
    svc: ImportService, session: Session, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    """Excellence and a third account each hold 40 units; 40 left twice. Both fit both
    transfers, but giving both to one account would leave its opening at -40."""
    _, exc = two_accounts(svc)
    first = transfer_out(session)
    second = second_transfer(session, first)
    third = holder(session, svc.portfolio_id, first.security_id)  # type: ignore[arg-type]
    found = suggest_arrivals(session, svc.portfolio_id)
    assert {(a.out_id, a.accounts) for a in found} == {
        (first.id, (exc.id, third.id)), (second.id, (exc.id, third.id))}  # fmt: skip
    asked: list[str] = []

    def always_the_first(q: str) -> str:
        asked.append(q)
        return "1"  # Excellence, whenever it's offered

    printed: list[str] = []
    ask_followups(session, settings, svc.portfolio_id, always_the_first, printed.append, False)
    # The second question is asked afresh: only the third account still fits, as a yes/no.
    assert len(asked) == 2 and asked[1].endswith("Did they move there? [y/N] ")
    assert printed == ["recorded the arrival"]  # "1" isn't a yes
    arrivals = session.scalars(select(Transaction).where(Transaction.raw_action == DERIVED_ARRIVAL))
    assert [(a.account_id, a.value_date) for a in arrivals] == [(exc.id, TRANSFER_DAY)]
    h = account_health(session, exc)
    assert h.opening is not None and min(h.opening.quantities.values(), default=D(0)) >= 0
    # The command refuses the same over-claim; the third account is still offered.
    session.commit()
    capsys.readouterr()
    assert (
        main(["transfers", "--portfolio", "Portfolio", "--arrival", str(second.id), str(exc.id)])
        == 1
    )
    assert "isn't one tik suggests now" in capsys.readouterr().out
    assert (
        main(["transfers", "--portfolio", "Portfolio", "--arrival", str(second.id), str(third.id)])
        == 0
    )


def test_an_answered_transfer_is_asked_again_for_an_account_reported_since(
    svc: ImportService, session: Session
) -> None:
    _, exc = two_accounts(svc)
    out = transfer_out(session)
    set_outcome(session, svc.portfolio_id, out.id, TransferOutcome.ELSEWHERE)
    assert out.transfer_outcome_at is not None
    assert suggest_arrivals(session, svc.portfolio_id) == []  # Excellence was in tik: answered

    def exported(start: date, end: date) -> Import:
        """An Excellence transactions file for the period, imported now (no rows)."""
        imp = Import(portfolio_id=svc.portfolio_id, account_id=exc.id, institution=exc.institution,
                     report_kind=ReportKind.TRANSACTIONS, file_name=f"e-{start}",
                     file_sha256=f"e-{start}", raw_path="", imported_at=datetime.now(UTC),
                     status=ImportStatus.COMMITTED, period_from=start, period_to=end)  # fmt: skip
        session.add(imp)
        session.flush()
        return imp

    # Next month's routine file: new, but it doesn't reach back to the transfer (15/04).
    july = exported(date(2025, 7, 1), date(2025, 7, 31))
    assert suggest_arrivals(session, svc.portfolio_id) == []
    session.delete(july)
    session.flush()
    later = holder(session, svc.portfolio_id, out.security_id, "Later")  # type: ignore[arg-type]
    (again,) = suggest_arrivals(session, svc.portfolio_id)
    assert (again.out_id, again.account_id, again.accounts) == (out.id, later.id, (later.id,))
    assert unmatched_outs(session, svc.portfolio_id) == []  # answered: not "what happened" again
    confirm_arrival(session, svc.portfolio_id, out.id, later.id)
    assert out.transfer_outcome is None and out.transfer_outcome_at is None
    undo(session, svc.portfolio_id, out.id)
    set_outcome(session, svc.portfolio_id, out.id, TransferOutcome.SOLD)
    assert undo(session, svc.portfolio_id, out.id) == "outcome"
    assert out.transfer_outcome_at is None
    # Every fetch of an API source exports from the account's first day: the same evidence the
    # portfolio answered with, so it doesn't ask again, nor does an older period re-exported.
    set_outcome(session, svc.portfolio_id, out.id, TransferOutcome.GIVEN)
    assert suggest_arrivals(session, svc.portfolio_id) == []

    def imported(account: Account, start: date, end: date) -> None:
        session.add(Import(portfolio_id=svc.portfolio_id, account_id=account.id,
                           institution=account.institution, report_kind=ReportKind.TRANSACTIONS,
                           file_name=f"{account.id}-{start}", file_sha256=f"{account.id}-{start}",
                           raw_path="", imported_at=datetime.now(UTC),
                           status=ImportStatus.COMMITTED, period_from=start,
                           period_to=end))  # fmt: skip
        session.flush()

    imported(later, date(2025, 1, 1), date(2025, 6, 30))  # a fetch, from the first day
    imported(exc, date(2025, 4, 1), date(2025, 6, 30))  # Excellence's period again
    assert suggest_arrivals(session, svc.portfolio_id) == []
    # An account whose history began after the transfer, extended back over it since the answer:
    # new evidence, asked again (for that account only).
    back = holder(session, svc.portfolio_id, out.security_id, "Back", start=date(2025, 5, 1))  # type: ignore[arg-type]
    assert suggest_arrivals(session, svc.portfolio_id) == []  # 15/04 is before its history
    imported(back, date(2025, 3, 1), date(2025, 4, 30))
    assert [a.account_id for a in suggest_arrivals(session, svc.portfolio_id)] == [back.id]


def test_what_happened_waits_only_for_a_gap_around_its_date(
    svc: ImportService, session: Session
) -> None:
    load(svc, "o.xls", ms.otsar_transactions_xls())
    out = transfer_out(session)
    # A gap from 21/06 in an account whose history starts 01/05: the transfer (15/04) is before
    # it, so that account can't hold them; the question is asked.
    holder(session, svc.portfolio_id, out.security_id, "Gap", start=date(2025, 5, 1),  # type: ignore[arg-type]
           end=date(2025, 6, 20))  # fmt: skip
    assert [u.out_id for u in unmatched_outs(session, svc.portfolio_id)] == [out.id]
    # Another, whose history (from 01/04) covers the transfer: it waits for that data.
    holder(session, svc.portfolio_id, out.security_id, "Covers", start=date(2025, 4, 1),  # type: ignore[arg-type]
           end=date(2025, 6, 20))  # fmt: skip
    assert unmatched_outs(session, svc.portfolio_id) == []


def test_a_name_stored_with_an_html_entity_shows_its_character(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    """New imports store the character; a row stored before reads right everywhere, before and
    after a rebuild, which updates no names (#282)."""
    shown = "SYNTH R&D WORLD UCITS ETF LN"
    load(svc, "h.xlsx", ms.excellence_holdings_xlsx())
    number = Security.tase_number == ms.EXC_FOREIGN

    def stored() -> str | None:
        return session.scalar(select(Security.name).where(number))

    def read() -> Security:
        session.expire_all()
        return session.scalars(select(Security).where(number)).one()

    assert stored() == shown

    old = shown.replace("&", "&amp;")
    session.execute(update(Security).where(number).values(name=old))
    session.commit()
    assert stored() == old
    security = read()  # an expired row, refreshed
    assert security.name == shown
    assert display_names(security) == DisplayNames(shown, shown)
    assert shown_as([security], "r&d world") == {security.id}
    assert not session.dirty
    security.name = "A &amp; B"
    with session.no_autoflush:
        session.refresh(security, ["symbol"])
        assert security.name == "A &amp; B"  # a change of it not saved yet is kept
    session.rollback()
    session.expunge_all()
    assert read().name == shown  # a row loaded anew

    rebuild(session, settings)
    assert read().name == shown
