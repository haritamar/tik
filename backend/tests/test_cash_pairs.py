"""Cash moved between two of the portfolio's accounts: detection, answers (yes, no, change), the
routes and the CLI. Analytics on a confirmed pair are in analytics/test_cash_pairs.py."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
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
from tik.db.models import Account, Import, Portfolio, Transaction
from tik.db.session import open_database, sqlite_path
from tik.reconcile.followups import cash_pair_question
from tik.reconcile.transfers import (
    answers,
    confirm_pair,
    set_outcome,
    suggest_cash_pairs,
    transfer_questions,
    undo,
)

from .analytics.helpers import Book
from .api.test_routes import client, database, error
from .marketdata.conftest import settings

pytestmark = pytest.mark.stored_figures  # checked on Postgres (old#541, old#557)

__all__ = ["client", "settings"]  # the fixture, imported for pytest

W, D_ = TransactionType.CASH_WITHDRAWAL, TransactionType.CASH_DEPOSIT
MON = date(2025, 3, 3)


def inside(
    session: Session, portfolio: Portfolio, name: str, model: CashModel = CashModel.INSIDE
) -> Account:
    a = Account(portfolio_id=portfolio.id, institution=Institution.SPARK, display_name=name,
                account_kind=AccountKind.GEMEL, cash_model=model, base_currency="ILS")  # fmt: skip
    session.add(a)
    session.flush()
    session.add(Import(portfolio_id=portfolio.id, account_id=a.id, file_name=name,
                       file_sha256="0" * 64,
                       raw_path="x", imported_at=datetime(2025, 1, 1, tzinfo=UTC),
                       status=ImportStatus.COMMITTED, report_kind=ReportKind.TRANSACTIONS,
                       period_from=date(2025, 1, 1), period_to=date(2025, 12, 31)))  # fmt: skip
    session.flush()
    return a


_count = 0


def cash(session: Session, acct: Account, kind: TransactionType, day: date, amount: str,
         currency: str = "ILS", raw_action: str = "x") -> Transaction:  # fmt: skip
    global _count
    _count += 1
    imp = session.query(Import.id).filter(Import.account_id == acct.id).scalar()
    sign = D(amount) if kind is D_ else -D(amount)
    t = Transaction(account_id=acct.id, import_id=imp, fingerprint=f"c{_count}", value_date=day,
                    type=kind, raw_action=raw_action, currency=currency, amount_ccy=sign,
                    raw_json={})  # fmt: skip
    session.add(t)
    session.flush()
    return t


@pytest.fixture
def two(session: Session) -> tuple[Portfolio, Account, Account]:
    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    return portfolio, inside(session, portfolio, "A"), inside(session, portfolio, "B")


def pairs(session: Session, portfolio: Portfolio) -> list[tuple[int, int]]:
    return [(p.out_id, p.in_id) for p in suggest_cash_pairs(session, portfolio.id)]


def test_amounts_within_one_percent(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    for amount, fits in [("1000", True), ("990.10", True), ("990", True), ("989.99", False),
                         ("1010.10", True), ("1010.11", False), ("0", False)]:  # fmt: skip
        inn = cash(session, b, D_, MON, amount)
        assert (pairs(session, portfolio) == [(out.id, inn.id)]) is fits, amount
        session.delete(inn)
        session.flush()
    # The larger side is the base: 1% of 1,000 either way.
    s = suggest_cash_pairs(session, portfolio.id)
    assert s == []


def test_suggestion_carries_both_sides(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    inn = cash(session, b, D_, date(2025, 3, 4), "995")
    (s,) = suggest_cash_pairs(session, portfolio.id)
    assert (s.out_id, s.in_id, s.sender_id, s.account_id) == (out.id, inn.id, a.id, b.id)
    assert (s.currency, s.out_amount, s.in_amount, s.business_days) == ("ILS", "1000", "995", 1)
    assert (s.out_date, s.in_date) == (MON, date(2025, 3, 4))
    assert "ILS 1000 (arrived: 995) left A" in cash_pair_question(session, s)
    assert cash_pair_question(session, s).endswith("Was it one move between your accounts?")
    inn.amount_ccy = D(1000)
    assert "ILS 1000 left A" in cash_pair_question(
        session, suggest_cash_pairs(session, portfolio.id)[0]
    )


def test_window_and_order(session: Session, two: tuple[Portfolio, Account, Account]) -> None:
    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    before = cash(session, b, D_, date(2025, 2, 28), "1000")  # the day before: not a pair
    assert pairs(session, portfolio) == []
    session.delete(before)
    same = cash(session, b, D_, MON, "1000")
    assert pairs(session, portfolio) == [(out.id, same.id)]  # the same day is fine
    same.value_date = date(2025, 3, 12)  # 7 business days (Mon 3 -> Wed 12)
    assert pairs(session, portfolio) == [(out.id, same.id)]
    same.value_date = date(2025, 3, 13)  # 8
    assert pairs(session, portfolio) == []


def test_currency_account_and_cash_model(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    cash(session, b, D_, MON, "1000", currency="USD")  # another currency
    cash(session, a, D_, MON, "1000")  # the same account
    assert pairs(session, portfolio) == []
    outside = inside(session, portfolio, "Checking-linked", CashModel.OUTSIDE)
    cash(session, outside, D_, MON, "1000")  # not an external flow of its account
    assert pairs(session, portfolio) == []
    cash(session, outside, W, MON, "1000")  # nor is this one a withdrawal to suggest
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    theirs = inside(session, other, "Theirs")
    cash(session, theirs, D_, MON, "1000")  # another portfolio's account
    assert pairs(session, portfolio) == []
    ok = cash(session, b, D_, date(2025, 3, 5), "1000")
    assert pairs(session, portfolio) == [(out.id, ok.id)]


def test_restated_opening_is_no_side(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    from tik.importers.phoenix import RESTATED

    portfolio, a, b = two
    cash(session, a, W, MON, "1000", raw_action=RESTATED)
    cash(session, b, D_, MON, "1000")
    assert pairs(session, portfolio) == []


def test_greedy_nearest_and_one_deposit_each(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    portfolio, a, b = two
    out1 = cash(session, a, W, MON, "1000")
    out2 = cash(session, a, W, date(2025, 3, 4), "1000")
    late = cash(session, b, D_, date(2025, 3, 5), "1000")
    near = cash(session, b, D_, date(2025, 3, 3), "1000")
    # out1 takes the nearest (the same day); out2 takes the only one left.
    assert pairs(session, portfolio) == [(out1.id, near.id), (out2.id, late.id)]
    tie_a = cash(session, b, D_, date(2025, 3, 3), "1000")  # a tie: the lower id wins
    assert pairs(session, portfolio)[0] == (out1.id, near.id)
    assert tie_a.id > near.id
    # Three withdrawals, one deposit: the deposit fits only one.
    session.query(Transaction).filter(Transaction.type == D_).delete()
    only = cash(session, b, D_, date(2025, 3, 4), "1000")
    out3 = cash(session, a, W, date(2025, 3, 4), "1000")
    assert pairs(session, portfolio) == [(out1.id, only.id)]
    assert out3.id not in [p[0] for p in pairs(session, portfolio)]


def test_confirm_checks_and_undo(session: Session, two: tuple[Portfolio, Account, Account]) -> None:
    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    inn = cash(session, b, D_, date(2025, 3, 4), "995")
    for bad_in, message in [
        (cash(session, a, D_, MON, "1000"), "same account"),
        (cash(session, b, D_, MON, "1000", currency="USD"), "different currencies"),
        (cash(session, b, D_, MON, "900"), "differ by more than 1%"),
        (cash(session, b, D_, date(2025, 3, 20), "1000"), "within 7 business days"),
        (cash(session, b, D_, date(2025, 2, 28), "1000"), "within 7 business days"),
    ]:
        with pytest.raises(ValueError, match=message):
            confirm_pair(session, portfolio.id, out.id, bad_in.id)
    outside = inside(session, portfolio, "Linked", CashModel.OUTSIDE)
    with pytest.raises(ValueError, match="crossing its account's boundary"):
        confirm_pair(session, portfolio.id, out.id, cash(session, outside, D_, MON, "1000").id)
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    with pytest.raises(ValueError, match="not found"):
        confirm_pair(session, other.id, out.id, inn.id)
    out.transfer_outcome = TransferOutcome.NOT_A_TRANSFER  # an earlier "no" is replaced
    ref = confirm_pair(session, portfolio.id, out.id, inn.id)
    assert ref == f"cash-{out.id}-{inn.id}" == out.transfer_ref == inn.transfer_ref
    assert out.transfer_outcome is None
    assert pairs(session, portfolio) == []
    with pytest.raises(ValueError, match="already paired"):
        confirm_pair(session, portfolio.id, out.id, inn.id)
    (answer,) = answers(session, portfolio.id)
    assert (answer.kind, answer.out_id, answer.in_id, answer.account_id) == (
        "pair", out.id, inn.id, b.id)  # fmt: skip
    assert (answer.amount, answer.currency, answer.quantity, answer.security_id) == (
        "1000", "ILS", None, None)  # fmt: skip
    assert undo(session, portfolio.id, out.id) == "pair"
    assert out.transfer_ref is None and inn.transfer_ref is None
    assert pairs(session, portfolio) == [(out.id, inn.id)]  # the suggestion returns
    with pytest.raises(ValueError, match="no answer"):
        undo(session, portfolio.id, out.id)
    with pytest.raises(ValueError, match="not a transfer out"):
        undo(session, portfolio.id, inn.id)


def test_not_a_transfer_stops_the_question(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    inn = cash(session, b, D_, MON, "1000")
    with pytest.raises(ValueError, match="only be answered"):
        set_outcome(session, portfolio.id, out.id, TransferOutcome.SOLD)
    set_outcome(session, portfolio.id, out.id, TransferOutcome.NOT_A_TRANSFER)
    assert out.transfer_outcome is TransferOutcome.NOT_A_TRANSFER and out.transfer_outcome_at
    assert pairs(session, portfolio) == []
    assert transfer_questions(session, portfolio.id).cash_pairs == []
    (answer,) = answers(session, portfolio.id)
    assert (answer.kind, answer.outcome, answer.amount) == (
        "outcome", TransferOutcome.NOT_A_TRANSFER, "1000")  # fmt: skip
    assert undo(session, portfolio.id, out.id) == "outcome"
    assert pairs(session, portfolio) == [(out.id, inn.id)]
    confirm_pair(session, portfolio.id, out.id, inn.id)
    with pytest.raises(ValueError, match="paired"):
        set_outcome(session, portfolio.id, out.id, TransferOutcome.NOT_A_TRANSFER)


def test_no_covers_only_the_deposit_it_was_given_for(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    d1 = cash(session, b, D_, MON, "1000")
    set_outcome(session, portfolio.id, out.id, TransferOutcome.NOT_A_TRANSFER, d1.id)
    assert out.transfer_outcome_in_key == f"{b.id}:{d1.fingerprint}"
    assert pairs(session, portfolio) == []
    # A later, different deposit that fits is suggested for the same withdrawal; D1 never is.
    d2 = cash(session, b, D_, date(2025, 3, 4), "998")
    assert pairs(session, portfolio) == [(out.id, d2.id)]
    assert transfer_questions(session, portfolio.id).cash_pairs[0].in_id == d2.id
    confirm_pair(session, portfolio.id, out.id, d2.id)
    assert out.transfer_outcome is None and out.transfer_outcome_in_key is None
    # Undo clears the answer and its deposit; D1 is suggested again.
    assert undo(session, portfolio.id, out.id) == "pair"
    set_outcome(session, portfolio.id, out.id, TransferOutcome.NOT_A_TRANSFER, d1.id)
    assert undo(session, portfolio.id, out.id) == "outcome"
    assert out.transfer_outcome_in_key is None
    assert pairs(session, portfolio) == [(out.id, d1.id)]


def test_a_no_without_a_deposit_still_covers_every_deposit(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    cash(session, b, D_, MON, "1000")
    set_outcome(session, portfolio.id, out.id, TransferOutcome.NOT_A_TRANSFER)  # legacy
    assert out.transfer_outcome_in_key is None
    cash(session, b, D_, date(2025, 3, 4), "998")
    assert pairs(session, portfolio) == []


def test_a_no_for_a_deposit_checks_the_deposit(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    portfolio, a, _b = two
    out = cash(session, a, W, MON, "1000")
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    foreign = cash(session, inside(session, other, "X"), D_, MON, "1000")
    with pytest.raises(ValueError, match="not found"):
        set_outcome(session, portfolio.id, out.id, TransferOutcome.NOT_A_TRANSFER, foreign.id)
    with pytest.raises(ValueError, match="doesn't fit"):
        set_outcome(session, portfolio.id, out.id, TransferOutcome.NOT_A_TRANSFER, out.id)


def test_a_stale_key_without_an_answer_hides_nothing(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    d = cash(session, b, D_, MON, "1000")
    out.transfer_outcome_in_key = f"{b.id}:{d.fingerprint}"  # the answer itself is gone
    assert pairs(session, portfolio) == [(out.id, d.id)]


def test_a_deposit_must_fit_and_belong_to_a_withdrawal_answer(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    from tik.reconcile.transfers import DepositError

    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    far = cash(session, b, D_, date(2025, 4, 28), "1000")  # too late
    with pytest.raises(DepositError) as e:
        set_outcome(session, portfolio.id, out.id, TransferOutcome.NOT_A_TRANSFER, far.id)
    assert e.value.code == "deposit_does_not_fit"
    sec_out = cash(session, a, W, MON, "5")
    sec_out.type = TransactionType.SECURITY_TRANSFER_OUT
    with pytest.raises(DepositError) as e:
        set_outcome(session, portfolio.id, sec_out.id, TransferOutcome.SOLD, far.id)
    assert e.value.code == "deposit_not_for_units"
    with pytest.raises(DepositError) as e:
        set_outcome(session, portfolio.id, sec_out.id, TransferOutcome.SOLD, in_key="1:x")
    assert e.value.code == "deposit_not_for_units"


def test_the_answers_list_names_the_deposit(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    d = cash(session, b, D_, date(2025, 3, 4), "995")
    set_outcome(session, portfolio.id, out.id, TransferOutcome.NOT_A_TRANSFER, d.id)
    (answer,) = answers(session, portfolio.id)
    assert (answer.deposit_account_id, answer.deposit_date, answer.deposit_amount) == (
        b.id, date(2025, 3, 4), "995")  # fmt: skip
    undo(session, portfolio.id, out.id)
    set_outcome(session, portfolio.id, out.id, TransferOutcome.NOT_A_TRANSFER)  # legacy
    assert answers(session, portfolio.id)[0].deposit_date is None


def test_units_cannot_be_answered_not_a_transfer(session: Session) -> None:
    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    a = inside(session, portfolio, "A")
    dep = cash(session, a, D_, MON, "5")
    with pytest.raises(ValueError, match="not a transfer out"):
        set_outcome(session, portfolio.id, dep.id, TransferOutcome.NOT_A_TRANSFER)


# --- routes ------------------------------------------------------------------------------------


@pytest.fixture
def api(client: TestClient) -> Iterator[tuple[TestClient, int, int, int, int]]:
    with database(client).sessions() as session:
        b = Book(session)
        a1, a2 = b.add_account("A"), b.add_account("B")
        for acct in (a1, a2):
            acct.cash_model = CashModel.INSIDE
        out = cash(session, a1, W, MON, "1000")
        inn = cash(session, a2, D_, date(2025, 3, 4), "995")
        session.commit()
        yield client, out.id, inn.id, a1.id, a2.id


@pytest.mark.postgres
def test_routes_question_confirm_change_answer(
    api: tuple[TestClient, int, int, int, int],
) -> None:
    client, out, inn, a1, a2 = api
    body = client.get("/api/health/transfers").json()
    assert body["pairs"] == []
    assert body["cash_pairs"] == [{
        "out_id": out, "in_id": inn, "sender_id": a1, "account_id": a2, "currency": "ILS",
        "out_amount": "1000", "in_amount": "995", "out_date": "2025-03-03",
        "in_date": "2025-03-04", "business_days": 1,
    }]  # fmt: skip
    pair = {"out_id": out, "in_id": inn}
    error(client.post("/api/health/transfers/pairs", json={"out_id": inn, "in_id": out}), 409,
          "not_suggested")  # fmt: skip
    file_db = sqlite_path(get_settings().db_url) is not None  # only a SQLite file is backed up
    if file_db:
        assert not list(get_settings().backups_dir.glob("tik-answer-*.db"))  # a refusal: none
    assert client.post("/api/health/transfers/pairs", json=pair).status_code == 204
    if file_db:
        assert len(list(get_settings().backups_dir.glob("tik-answer-*.db"))) == 1
    body = client.get("/api/health/transfers").json()
    assert body["cash_pairs"] == []
    (answered,) = body["answered"]
    assert answered["kind"] == "pair" and answered["amount"] == "1000"
    assert (answered["currency"], answered["security_id"], answered["quantity"]) == (
        "ILS",
        None,
        None,
    )
    error(client.post("/api/health/transfers/pairs", json=pair), 409, "not_suggested")
    assert client.delete(f"/api/health/transfers/answers/{out}").status_code == 204
    assert len(client.get("/api/health/transfers").json()["cash_pairs"]) == 1


def test_routes_no_answer(api: tuple[TestClient, int, int, int, int]) -> None:
    client, out, _inn, _, _ = api
    no = {"out_id": out, "outcome": "not_a_transfer"}
    error(client.post("/api/health/transfers/outcomes", json=no | {"outcome": "sold"}), 409,
          "not_an_open_transfer")  # fmt: skip
    assert client.post("/api/health/transfers/outcomes", json=no).status_code == 204
    body = client.get("/api/health/transfers").json()
    assert body["cash_pairs"] == []
    assert [(a["kind"], a["outcome"], a["amount"]) for a in body["answered"]] == [
        ("outcome", "not_a_transfer", "1000")]  # fmt: skip
    assert client.delete(f"/api/health/transfers/answers/{out}").status_code == 204
    assert client.get("/api/health/transfers").json()["answered"] == []
    assert len(client.get("/api/health/transfers").json()["cash_pairs"]) == 1


def test_route_deposit_errors(api: tuple[TestClient, int, int, int, int]) -> None:
    client, out, inn, _, _ = api
    no = {"out_id": out, "outcome": "not_a_transfer"}
    error(client.post("/api/health/transfers/outcomes", json=no | {"in_id": out}), 409,
          "deposit_does_not_fit")  # fmt: skip
    assert (
        client.post("/api/health/transfers/outcomes", json=no | {"in_id": inn}).status_code == 204
    )
    listed = client.get("/api/health/transfers").json()["answered"][0]
    assert (listed["deposit_date"], listed["deposit_amount"]) == ("2025-03-04", "995")


def test_routes_no_answer_for_a_deposit(api: tuple[TestClient, int, int, int, int]) -> None:
    client, out, inn, _, a2 = api
    with database(client).sessions() as session:
        later = cash(session, session.get(Account, a2), D_, date(2025, 3, 5), "999")  # type: ignore[arg-type]
        session.commit()
        later_id = later.id
    no = {"out_id": out, "outcome": "not_a_transfer", "in_id": inn}
    assert client.post("/api/health/transfers/outcomes", json=no).status_code == 204
    suggested = client.get("/api/health/transfers").json()["cash_pairs"]
    assert [(p["out_id"], p["in_id"]) for p in suggested] == [(out, later_id)]


# --- the command line --------------------------------------------------------------------------


def test_cli_confirm_no_undo_and_health(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        portfolio = Portfolio(name="Portfolio")
        s.add(portfolio)
        s.flush()
        a, b = inside(s, portfolio, "A"), inside(s, portfolio, "B")
        out = cash(s, a, W, MON, "1000")
        inn = cash(s, b, D_, date(2025, 3, 4), "995")
        s.commit()
        ids = (str(out.id), str(inn.id))
    db.close()
    capsys.readouterr()
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    listed = capsys.readouterr().out
    assert "ILS 1000 (arrived: 995) left" in listed
    assert (
        f"--confirm {ids[0]} {ids[1]}" in listed and f"--outcome {ids[0]} not_a_transfer" in listed
    )
    assert main(["health", "--portfolio", "Portfolio"]) in (0, 1)
    assert f"--confirm {ids[0]} {ids[1]}" in capsys.readouterr().out
    assert (
        main(["transfers", "--portfolio", "Portfolio", "--outcome", ids[0], "not_a_transfer"]) == 0
    )
    capsys.readouterr()
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    assert "no transfers to confirm" in capsys.readouterr().out.splitlines()[0]
    assert main(["transfers", "--portfolio", "Portfolio", "--undo", ids[0]]) == 0
    capsys.readouterr()
    assert main(["transfers", "--portfolio", "Portfolio", "--outcome", ids[0], "not_a_transfer",
                 "--deposit", ids[1]]) == 0  # fmt: skip
    capsys.readouterr()
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    assert "no transfers to confirm" in capsys.readouterr().out.splitlines()[0]
    assert main(["transfers", "--portfolio", "Portfolio", "--undo", ids[0]]) == 0
    capsys.readouterr()
    assert main(["transfers", "--portfolio", "Portfolio", "--confirm", *ids]) == 0
    assert f"paired as cash-{ids[0]}-{ids[1]}" in capsys.readouterr().out
    assert main(["transfers", "--portfolio", "Portfolio"]) == 0
    shown = capsys.readouterr().out
    assert "no transfers to confirm" in shown and f"--undo {ids[0]}" in shown
    assert f"pair with in {ids[1]}" in shown
    assert main(["transfers", "--portfolio", "Portfolio", "--undo", ids[0]]) == 0


def test_rebuild_keeps_a_deposit_answer_only_while_its_deposit_is_there(
    session: Session, two: tuple[Portfolio, Account, Account]
) -> None:
    from tik.ingest.rebuild import _capture, _reapply
    from tik.reconcile.transfers import clear_outcome

    portfolio, a, b = two
    out = cash(session, a, W, MON, "1000")
    d = cash(session, b, D_, MON, "1000")
    legacy = cash(session, a, W, date(2025, 3, 10), "500")
    set_outcome(session, portfolio.id, out.id, TransferOutcome.NOT_A_TRANSFER, d.id)
    set_outcome(session, portfolio.id, legacy.id, TransferOutcome.NOT_A_TRANSFER)
    key = out.transfer_outcome_in_key
    captured = _capture(session)
    for t in (out, legacy):
        clear_outcome(t)
    assert _reapply(session, captured) == (2, 0)  # both back; the key too
    assert out.transfer_outcome_in_key == key and legacy.transfer_outcome_in_key is None
    clear_outcome(out)
    clear_outcome(legacy)
    session.delete(d)
    session.flush()
    kept, dropped = _reapply(session, captured)
    assert (kept, dropped) == (1, 1)  # the legacy answer survives, the deposit's doesn't
    assert legacy.transfer_outcome is TransferOutcome.NOT_A_TRANSFER
    assert out.transfer_outcome is None
