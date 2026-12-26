"""What is asked about a batch of added rows while it waits, and removing one after it was saved
(#303): a movement that tik has, totals that don't agree, and that of a movement sent twice one
stays. Invented values."""

from __future__ import annotations

import random
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.report import manual_history_note
from tik.api.previews import build_preview, stored_preview
from tik.config import Settings, get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    Occupancy,
    PropertyValueKind,
    TransactionType,
)
from tik.db.migrate import migrate
from tik.db.models import (
    Account,
    Import,
    ImportSecurity,
    Portfolio,
    Property,
    StagedTransaction,
    Transaction,
)
from tik.db.session import open_database
from tik.importers.added import write
from tik.importers.base import ReportFile
from tik.ingest import added_answers
from tik.ingest.added_answers import Answer, answer, confirm_totals, removal, remove, saved_batches
from tik.ingest.added_checks import BatchCheck, Where
from tik.ingest.added_rows import ADDED, ENDED, is_removed
from tik.ingest.runs import not_ready
from tik.ingest.staging import (
    ADDED_STALE_AFTER,
    STALE_AFTER,
    AlreadyImportedError,
    ImportError_,
    ImportService,
    PreviewChangedError,
)
from tik.properties import Value, add_property, set_costs, set_payments
from tik.reconcile.coverage import Window
from tik.reconcile.health import account_health
from tik.reconcile.typed_rows import Cost, Payment

from .test_added import add, added, batch, deposit, keep_all, rebuilt, row, stored
from .test_manual import correction, manual, official_otsar

T = TransactionType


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


def broker(svc: ImportService, session: Session, name: str = "Broker") -> Account:
    """An account with no report: every day is history, so batches give `covers`."""
    account = Account(
        portfolio_id=svc.portfolio_id, institution=Institution.EXCELLENCE, display_name=name,
        account_kind=AccountKind.BROKERAGE, cash_model=CashModel.INSIDE, base_currency="ILS",
    )  # fmt: skip
    session.add(account)
    session.flush()
    return account


YEAR = ["2025-01-01", "2025-12-31"]


def send(svc: ImportService, account: Account, *rows: dict[str, Any], **top: Any) -> Import:
    top = {"covers": YEAR, "institution": account.institution.value, **top}
    return svc.stage(batch(account.id, *rows, **top), added=True)


def check(svc: ImportService, imp: Import) -> BatchCheck:
    found = svc.preview(imp.id).check
    assert found is not None
    return found


def asked(svc: ImportService, imp: Import) -> dict[int, list[tuple[str, int | None]]]:
    """The rows asked about, and what each looks like."""
    rows = check(svc, imp).rows
    return {n: [(a.where.value, a.number) for a in r.alike] for n, r in rows.items() if r.alike}


def conflicts(svc: ImportService, imp: Import) -> list[str]:
    return [c.code for c in svc.preview(imp.id).conflicts]


def key(svc: ImportService, imp: Import, number: int) -> str:
    [alike] = check(svc, imp).rows[number].alike
    return alike.key


def amounts(session: Session) -> list[D]:
    return sorted(t.amount_ccy for t in session.scalars(select(Transaction)))


# --- looking alike ---


def one(action: str, amount: str, day: str = "2025-03-10", **more: str) -> dict[str, Any]:
    return row(day, action=action, amount=amount, **{"currency": "ILS", **more})


@pytest.mark.parametrize(
    ("saved", "sent", "alike"),
    [
        (one("deposit", "100"), one("deposit", "100"), True),
        (one("deposit", "100"), one("deposit", "100.01"), False),
        (one("deposit", "100"), one("deposit", "100", "2025-03-20"), True),
        (one("deposit", "100"), one("deposit", "100", "2025-02-28"), True),
        (one("deposit", "100"), one("deposit", "100", "2025-03-21"), False),
        (one("deposit", "100"), one("withdrawal", "100"), False),  # the other direction
        (one("deposit", "100"), one("deposit", "100", currency="USD"), False),
        (one("deposit", "100"), one("interest", "100"), True),  # worded otherwise, the same money
        # Before and after its tax and its fee, whichever the document gives.
        (one("dividend", "100", tax="25"), one("dividend", "75"), True),
        (one("dividend", "75"), one("dividend", "100", tax="25"), True),
        (one("fee", "155"), row("2025-03-10", fee="5"), True),  # 10 units at 15, and 5 to pay
        (one("withdrawal", "150"), row("2025-03-10", fee="5"), True),
        # Units that moved with no money.
        (row("2025-03-10", action="transfer_in", security="2222222", quantity="7", currency="ILS"),
         row("2025-03-12", action="transfer_in", security="2222222", quantity="7", currency="ILS"),
         True),
        (row("2025-03-10", action="transfer_in", security="2222222", quantity="7", currency="ILS"),
         row("2025-03-12", action="transfer_in", security="2222222", quantity="8", currency="ILS"),
         False),
        (row("2025-03-10", action="transfer_in", security="2222222", quantity="7", currency="ILS"),
         row("2025-03-12", action="transfer_out", security="2222222", quantity="7",
             currency="ILS"), False),
    ],
)  # fmt: skip
def test_what_looks_like_the_same_movement(
    saved: dict[str, Any], sent: dict[str, Any], alike: bool, svc: ImportService, session: Session
) -> None:
    account = broker(svc, session)
    first = send(svc, account, saved)
    later = send(svc, account, sent, source="another document")
    assert asked(svc, first) == {}  # only the later one asks
    assert asked(svc, later) == ({1: [("waiting", 1)]} if alike else {})
    svc.commit(first.id)
    assert asked(svc, later) == ({1: [("saved", 1)]} if alike else {})
    svc.discard(later.id)
    # And as rows of one batch.
    both = send(svc, account, saved, sent, source="both", covers=None)
    inside = [a for n, found in asked(svc, both).items() if n == 2 for a in found]
    assert (("same_batch", 1) in inside) is alike


def test_what_a_row_looks_like_is_listed_saved_first_then_waiting_then_its_own_batch(
    svc: ImportService, session: Session
) -> None:
    """Whatever their days; and one too far from this row, though near another, isn't among them."""
    account = broker(svc, session)
    svc.commit(send(svc, account, deposit("2025-03-14"), source="saved").id)
    send(svc, account, deposit("2025-05-01"), deposit("2025-03-12"), source="waits")
    imp = send(svc, account, deposit("2025-03-08"), deposit("2025-03-10"), deposit("2025-05-05"),
               source="a letter")  # fmt: skip
    assert asked(svc, imp) == {
        1: [("saved", 1), ("waiting", 2)],
        2: [("saved", 1), ("waiting", 2), ("same_batch", 1)],
        3: [("waiting", 1)],
    }


@pytest.mark.parametrize(
    ("first", "later"), [("0001-01-01", "0001-01-06"), ("9999-12-31", "9999-12-26")]
)
def test_misread_days_at_the_ends_of_the_calendar_are_compared_too(
    first: str, later: str, svc: ImportService, session: Session
) -> None:
    account = broker(svc, session)
    one_ = send(svc, account, deposit(first), covers=None)
    two = send(svc, account, deposit(later), covers=None, source="another")
    assert one_.id < two.id and asked(svc, two) == {1: [("waiting", 1)]}


def test_rows_of_any_source_count_but_only_the_accounts_own(
    svc: ImportService, session: Session
) -> None:
    account = official_otsar(svc)
    official = session.scalars(select(Transaction).where(Transaction.type == T.BUY)).first()
    assert official is not None and official.quantity is not None and official.price is not None
    again = row(
        official.value_date.isoformat(), quantity=f"{official.quantity:f}",
        price=f"{abs(official.amount_ccy + official.commission) / official.quantity:f}",
    )  # fmt: skip
    imp = svc.stage(batch(account.id, again), added=True)
    [found] = check(svc, imp).rows[1].alike
    assert (found.key, found.where, found.source) == (official.fingerprint, Where.SAVED, "o.xls")
    assert found.number is None
    other = broker(svc, session)
    assert asked(svc, send(svc, other, again)) == {}  # another account's rows say nothing
    typed = svc.stage(correction(["10/06/2025,buy,2222222,ETF,3,15,ILS,,,,"]))
    svc.update(typed.id, account_id=account.id)
    svc.commit(typed.id)
    later = svc.stage(batch(account.id, row("2025-06-11", quantity="3")), added=True)
    assert [a.where for a in check(svc, later).rows[1].alike] == [Where.SAVED]


# --- the answers ---


def test_each_row_is_answered_before_it_is_saved(svc: ImportService, session: Session) -> None:
    account = broker(svc, session)
    add(svc, batch(account.id, deposit("2025-03-01"), institution="excellence", covers=YEAR))
    imp = send(svc, account, deposit("2025-03-02"), deposit("2025-03-03"), source="second")
    assert asked(svc, imp) == {1: [("saved", 1)], 2: [("saved", 1), ("same_batch", 1)]}
    assert conflicts(svc, imp) == ["added_rows_alike"]
    assert not_ready(imp, svc.preview(imp.id)) is not None
    with pytest.raises(ImportError_, match="can't commit yet"):
        svc.commit(imp.id)
    answer(svc, imp, [1], Answer.DIFFERENT, key(svc, imp, 1))
    assert check(svc, imp).rows[1].different and 1 not in asked(svc, imp)
    first, second = check(svc, imp).rows[2].alike
    answer(svc, imp, [2], Answer.DIFFERENT, first.key)
    assert asked(svc, imp) == {2: [("same_batch", 1)]}
    answer(svc, imp, [2], Answer.SAME, second.key)
    assert conflicts(svc, imp) == []
    assert not_ready(imp, svc.preview(imp.id)) is None
    out = build_preview(svc, imp).added
    assert out is not None and (out.rows_sent, out.rows_left_out) == (2, 1)
    assert out.rows[1].left_out and out.rows[1].same_as is not None
    assert out.rows[1].same_as.number == 1 and out.rows[1].counts_as is None
    assert out.rows[0].counts_as == "history" and out.rows[0].amount == "100"
    svc.commit(imp.id)
    assert amounts(session) == [100, 100]


def test_an_answer_can_be_taken_back(svc: ImportService, session: Session) -> None:
    account = broker(svc, session)
    imp = send(svc, account, deposit("2025-03-01"), deposit("2025-03-02"))
    same = key(svc, imp, 2)
    for said in (Answer.SAME, Answer.DIFFERENT):
        answer(svc, imp, [2], said, same)
        assert asked(svc, imp) == {}
        answer(svc, imp, [2], Answer.RESET)
        assert asked(svc, imp) == {2: [("same_batch", 1)]}
    answer(svc, imp, [2], Answer.SAME, same)
    answer(svc, imp, [1, 2], Answer.LEAVE_OUT)
    assert conflicts(svc, imp) == ["added_nothing_left"]
    answer(svc, imp, [1, 2], Answer.RESET)
    assert (imp.summary_json or {})[ADDED] == {}
    with pytest.raises(ImportError_, match="no row 9"):
        answer(svc, imp, [9], Answer.LEAVE_OUT)
    with pytest.raises(ImportError_, match="one row"):
        answer(svc, imp, [1, 2], Answer.SAME, same)
    with pytest.raises(PreviewChangedError):
        answer(svc, imp, [2], Answer.SAME, "another")
    with pytest.raises(PreviewChangedError):  # the earlier row isn't asked about
        answer(svc, imp, [1], Answer.SAME, same)


def test_the_batch_it_is_the_same_as_is_saved_first(svc: ImportService, session: Session) -> None:
    account = broker(svc, session)
    first = send(svc, account, deposit("2025-03-01"), source="an email")
    second = send(svc, account, deposit("2025-03-02"), deposit("2025-05-02"), source="a letter")
    answer(svc, second, [1], Answer.SAME, key(svc, second, 1))
    [waits] = svc.preview(second.id).conflicts
    assert waits.code == "added_rows_same_waiting" and waits.params["rows"] == "1"
    svc.commit(first.id)
    assert conflicts(svc, second) == []
    svc.commit(second.id)
    assert amounts(session) == [100, 100]


def test_a_pair_is_asked_about_once(svc: ImportService, session: Session) -> None:
    """Also when the batch sent later, which was asked, is saved first."""
    account = broker(svc, session)
    first = send(svc, account, deposit("2025-03-01"), source="an email")
    second = send(svc, account, deposit("2025-03-02"), source="a letter")
    answer(svc, second, [1], Answer.DIFFERENT, key(svc, second, 1))
    svc.commit(second.id)
    assert asked(svc, first) == {}
    svc.commit(first.id)
    assert asked(svc, send(svc, account, deposit("2025-03-03"), source="third")) == {
        1: [("saved", 1), ("saved", 1)]
    }


@pytest.mark.parametrize("how", ["left out", "discarded", "removed"])
def test_a_yes_holds_only_while_the_other_row_is_there(
    how: str, svc: ImportService, session: Session
) -> None:
    account = broker(svc, session)
    first = send(svc, account, deposit("2025-03-01"), deposit("2025-08-01"), source="an email")
    second = send(svc, account, deposit("2025-03-02"), source="a letter")
    second.preview_due = None
    answer(svc, second, [1], Answer.SAME, key(svc, second, 1))
    if how == "left out":
        answer(svc, first, [1], Answer.LEAVE_OUT)
        assert second.preview_due is not None  # what it says has changed
    elif how == "discarded":
        svc.discard(first.id)
    else:
        svc.commit(first.id)
        assert conflicts(svc, second) == ["added_nothing_left"]
        remove(svc, first, removal(svc, first).token)
    assert conflicts(svc, second) == ["added_rows_same_gone"]
    out = build_preview(svc, second).added
    assert out is not None and out.rows[0].same_gone and out.rows[0].left_out
    with pytest.raises(ImportError_, match="can't commit yet"):
        svc.commit(second.id)
    answer(svc, second, [1], Answer.RESET)
    assert conflicts(svc, second) == []
    svc.commit(second.id)
    assert D(100) in amounts(session)


@pytest.mark.parametrize("seed", range(40))
def test_of_a_movement_sent_in_several_batches_one_is_saved(
    seed: int, svc: ImportService, session: Session, settings: Settings
) -> None:
    """Whatever the order of answers, saving, discarding and removing, while a person says the truth
    about the rows and settles what is asked: once the batches are done with, the movement is
    there once, unless every batch that has it was discarded, removed or left it out by hand."""
    r = random.Random(seed)
    account = broker(svc, session)
    # Dated apart by the documents.
    movement = [deposit("2025-03-01"), deposit("2025-03-04"), deposit("2025-03-02")]
    others = ["301", "302", "303"][: 2 + seed % 2]
    sent = [
        send(svc, account, movement[i], deposit("2025-06-01", others[i]), source=f"document {i}")
        for i in range(len(others))
    ]
    for _ in range(45):
        imp = r.choice(sent)
        if imp.status is ImportStatus.STAGED:
            rows = check(svc, imp).rows
            found = rows.get(1)
            step = r.choice(["answer", "answer", "save", "save", "discard", "reset", "rebuild"])
            if step == "answer" and found is not None and found.alike:
                answer(svc, imp, [1], Answer.SAME, found.alike[0].key)
            elif (step == "answer" and found is not None and found.same_gone) or step == "reset":
                answer(svc, imp, [1], Answer.RESET)
            elif step == "save":
                if svc.preview(imp.id).blockers:
                    with pytest.raises(ImportError_):
                        svc.commit(imp.id)
                else:
                    svc.commit(imp.id)
            elif step == "discard" and r.random() < 0.2:
                svc.discard(imp.id)
            elif step == "rebuild":
                rebuilt(session, settings)
        elif imp.status is ImportStatus.COMMITTED and r.random() < 0.15:
            shown = removal(svc, imp)
            assert all(x.may_add for x in shown.left_elsewhere)
            back = {x.same_as: (x.import_id, x.number) for x in shown.left_elsewhere}
            remove(svc, imp, shown.token, list(back.values()))
    for _ in range(3):  # settle what is left, the earlier one first
        for imp in sent:
            if imp.status is ImportStatus.STAGED:
                found = check(svc, imp).rows.get(1)
                if found is not None and found.same_gone:
                    answer(svc, imp, [1], Answer.RESET)
                found = check(svc, imp).rows.get(1)
                if found is not None and found.alike:
                    answer(svc, imp, [1], Answer.SAME, found.alike[0].key)
                if not svc.preview(imp.id).blockers:
                    svc.commit(imp.id)
    saved = [imp for imp in sent if imp.status is ImportStatus.COMMITTED and not is_removed(imp)]
    assert amounts(session).count(D(100)) == (1 if saved else 0)
    for imp, other in zip(sent, others, strict=True):
        assert amounts(session).count(D(other)) == (1 if imp in saved else 0)
    before = stored(session)
    rebuilt(session, settings)
    assert stored(session) == before


# --- the totals ---


def total(what: str, amount: str, currency: str = "ILS") -> dict[str, str]:
    return {"what": what, "currency": currency, "amount": amount}


def test_totals_are_compared_with_the_rows(svc: ImportService, session: Session) -> None:
    account = broker(svc, session)
    rows = [
        deposit("2025-02-01", "1000"),
        row("2025-03-01", fee="5"),  # 150 and 5
        one("dividend", "100", "2025-04-01", tax="25"),
        one("deposit", "7", "2025-04-02", currency="USD"),
    ]
    stated = [
        total("deposit", "1000"), total("buy", "150"), total("buy", "155"),
        total("dividend", "100"), total("dividend", "75"), total("money_in", "1075"),
        total("money_out", "155"), total("cash_start", "30"), total("cash_end", "950"),
        total("cash_start", "1", "USD"), total("sell", "0"), total("payout", "0"),
        total("deposit", "7", "USD"),
    ]  # fmt: skip
    imp = send(svc, account, *rows, totals=stated)
    found = check(svc, imp)
    assert found.differences == []
    assert [t.found for t in found.totals if t.what == "cash_start"] == [30, None]
    assert not found.totals_confirmed
    out = build_preview(svc, imp).added
    assert out is not None and out.totals_key is None and len(out.totals) == len(stated)
    svc.discard(imp.id)
    off = [total("deposit", "1000.02"), total("cash_start", "30"), total("cash_end", "949"),
           total("interest", "3"), total("deposit", "6.99", "USD")]  # fmt: skip
    imp = send(svc, account, *rows, totals=off)
    assert [(t.what, t.found) for t in check(svc, imp).differences] == [
        ("deposit", 1000), ("cash_end", 950), ("interest", 0),
    ]  # fmt: skip


def test_a_total_that_differs_is_confirmed_before_saving(
    svc: ImportService, session: Session
) -> None:
    account = broker(svc, session)
    imp = send(svc, account, deposit("2025-02-01", "40"), deposit("2025-03-01", "60"),
               totals=[total("deposit", "90")])  # fmt: skip
    [note] = svc.preview(imp.id).conflicts
    assert note.code == "added_totals_differ" and note.params == {"count": 1}
    with pytest.raises(PreviewChangedError):
        confirm_totals(svc, imp, "not these")
    confirm_totals(svc, imp, check(svc, imp).digest)
    preview = svc.preview(imp.id)
    assert preview.blockers == []
    # Never among the files approved together.
    left = not_ready(imp, preview)
    assert left is not None and left[0] == "needs_answer"
    # Another difference is confirmed anew; a row left out because it was wrong isn't counted.
    answer(svc, imp, [1], Answer.LEAVE_OUT)
    assert conflicts(svc, imp) == ["added_totals_differ"]
    answer(svc, imp, [1], Answer.RESET)
    assert conflicts(svc, imp) == []
    svc.commit(imp.id)
    assert amounts(session) == [40, 60]


def test_a_row_left_out_as_the_same_counts_in_the_documents_totals(
    svc: ImportService, session: Session
) -> None:
    account = broker(svc, session)
    svc.commit(send(svc, account, deposit("2025-02-01")).id)
    imp = send(svc, account, deposit("2025-02-02"), deposit("2025-03-03", "60"), source="a letter",
               totals=[total("deposit", "160")])  # fmt: skip
    answer(svc, imp, [1], Answer.SAME, key(svc, imp, 1))
    assert conflicts(svc, imp) == []


# --- a property ---


def flat(svc: ImportService, session: Session) -> Account:
    """Bought for 900,000 on 05/01/2025."""
    details = add_property(
        session, session.get_one(Portfolio, svc.portfolio_id), name="Flat", country="IL",
        city="Haifa", occupancy=Occupancy.RENTED, has_mortgage=False, area_sqm=D(60),
        today=date(2026, 11, 1), index_series=None,
        first=Value(date(2025, 1, 5), D(900_000), PropertyValueKind.PURCHASE),
    )  # fmt: skip
    return session.get_one(Account, details.account_id)


def home_row(action: str, amount: str, day: str, through: str = "") -> dict[str, Any]:
    more = {"through": through} if through else {}
    return row(day, action=action, currency="ILS", amount=amount, **more)


def of_home(svc: ImportService, home: Account, *rows: dict[str, Any], **top: Any) -> Import:
    return send(svc, home, *rows, **{"covers": None, **top})


REPAIR = home_row("repair", "500", "2025-03-10", "owner")


@pytest.mark.parametrize(
    ("saved", "sent", "alike"),
    [
        (REPAIR, home_row("repair", "500", "2025-04-24", "manager"), True),  # 45 days
        (REPAIR, home_row("repair", "500", "2025-04-25", "manager"), False),
        (REPAIR, home_row("repair", "500.01", "2025-03-10", "owner"), False),
        (REPAIR, home_row("accounting", "500", "2025-04-24", "manager"), True),
        (home_row("property_tax", "500", "2025-03-10", "owner"),
         home_row("property_tax", "500", "2025-04-24", "manager"), True),
        (home_row("deposit", "500", "2025-03-10"), home_row("deposit", "500", "2025-04-24"), True),
        (home_row("purchase_costs", "500", "2025-03-10"),
         home_row("purchase_costs", "500", "2025-04-24"), True),
        (home_row("purchase_payment", "500", "2025-03-10"),
         home_row("purchase_payment", "500", "2025-04-24"), True),
        # The owner's is stored above zero, the manager's below: money out both times.
        (REPAIR, home_row("improvement", "500", "2025-04-01", "owner"), True),
        (home_row("improvement", "500", "2025-03-10", "owner"),
         home_row("improvement", "500", "2025-04-01", "manager"), True),
        (REPAIR, home_row("rent", "500", "2025-03-10", "owner"), False),
        (REPAIR, home_row("deposit", "500", "2025-03-10"), False),
        # What often comes every month: only days apart, also beside a kind that doesn't.
        (home_row("rent", "4000", "2025-03-01", "owner"),
         home_row("rent", "4000", "2025-03-11", "manager"), True),
        (home_row("rent", "4000", "2025-03-01", "owner"),
         home_row("rent", "4000", "2025-04-01", "owner"), False),
        (home_row("withdrawal", "4000", "2025-03-01"),
         home_row("withdrawal", "4000", "2025-03-31"), False),
        (home_row("management_fee", "320", "2025-03-01", "manager"),
         home_row("management_fee", "320", "2025-03-11", "manager"), True),
        (home_row("management_fee", "320", "2025-03-01", "manager"),
         home_row("management_fee", "320", "2025-03-12", "manager"), False),
        (home_row("insurance", "200", "2025-03-01", "owner"),
         home_row("insurance", "200", "2025-03-11", "manager"), True),
        (home_row("insurance", "200", "2025-03-01", "owner"),
         home_row("insurance", "200", "2025-03-12", "owner"), False),
        (home_row("other_cost", "200", "2025-03-01", "owner"),
         home_row("other_cost", "200", "2025-03-11", "manager"), True),
        (home_row("other_cost", "200", "2025-03-01", "owner"),
         home_row("other_cost", "200", "2025-03-12", "owner"), False),
        (REPAIR, home_row("other_cost", "500", "2025-03-20", "manager"), True),
        (REPAIR, home_row("other_cost", "500", "2025-03-21", "manager"), False),
        (REPAIR, home_row("management_fee", "500", "2025-03-20", "manager"), True),
        (REPAIR, home_row("management_fee", "500", "2025-03-21", "manager"), False),
    ],
)  # fmt: skip
def test_what_looks_like_the_same_movement_of_a_property(
    saved: dict[str, Any], sent: dict[str, Any], alike: bool, svc: ImportService, session: Session
) -> None:
    home = flat(svc, session)
    first = of_home(svc, home, saved, source="a bill")
    later = of_home(svc, home, sent, source="a statement")
    assert asked(svc, later) == ({1: [("waiting", 1)]} if alike else {})
    svc.commit(first.id)
    assert asked(svc, later) == ({1: [("saved", 1)]} if alike else {})


@pytest.mark.parametrize("action", ["property_tax", "other_cost", "management_fee"])
def test_a_document_that_lists_a_cost_every_month_isnt_asked_about(
    action: str, svc: ImportService, session: Session
) -> None:
    months = [home_row(action, "200", f"2025-0{m}-01", "manager") for m in range(2, 7)]
    imp = of_home(svc, flat(svc, session), *months, months[-1])
    assert asked(svc, imp) == {6: [("same_batch", 5)]}


def test_a_propertys_payout_is_a_total_of_its_own(svc: ImportService, session: Session) -> None:
    rows = [
        home_row("rent", "4000", "2025-03-01", "manager"),
        home_row("management_fee", "320", "2025-03-01", "manager"),
        home_row("withdrawal", "3680", "2025-03-05"),
        home_row("repair", "90", "2025-03-07", "owner"),
    ]
    stated = [total("money_in", "4000"), total("money_out", "320"), total("payout", "3680"),
              total("cash_start", "0"), total("cash_end", "0"), total("repair", "90")]  # fmt: skip
    imp = of_home(svc, flat(svc, session), *rows, totals=stated)
    assert check(svc, imp).differences == []


def test_a_total_of_improvements_counts_both_who_paid(svc: ImportService, session: Session) -> None:
    rows = [home_row("improvement", "600", "2025-03-01", "owner"),
            home_row("improvement", "400", "2025-03-01", "manager")]  # fmt: skip
    imp = of_home(svc, flat(svc, session), *rows, totals=[total("improvement", "1000")])
    assert check(svc, imp).differences == []


@pytest.mark.parametrize("item", ["purchase_costs", "purchase_payment"])
def test_rows_that_count_instead_of_those_typed_say_so(
    item: str, svc: ImportService, session: Session
) -> None:
    """A typed one is never offered as the same: a row left out for it, with another saved, would
    count nowhere. They count again once the batch's rows are removed."""
    home, today = flat(svc, session), date(2026, 11, 1)
    details = session.get_one(Property, home.id)
    if item == "purchase_costs":
        set_costs(session, details, [Cost(D(31_000)), Cost(D(700))], today)
    else:
        typed = [Payment(date(2025, 1, 5), D(31_000)), Payment(date(2025, 1, 5), D(700))]
        set_payments(session, details, typed, today)
    rows = [home_row(item, "700", "2025-01-06"), home_row(item, "55", "2025-01-07")]
    imp = of_home(svc, home, *rows)
    assert asked(svc, imp) == {}
    [note] = svc.preview(imp.id).warnings
    code = "added_costs_replaced" if item == "purchase_costs" else "added_payments_replaced"
    assert note.code == code
    assert (note.params["amount"], note.params["typed_amount"]) == ("755", "31700")
    assert amounts(session) == [700, 31_000]
    svc.commit(imp.id)
    assert amounts(session) == [55, 700]
    assert svc.preview(of_home(svc, home, home_row(item, "8", "2025-05-01")).id).warnings == []
    remove(svc, imp, removal(svc, imp).token)
    assert amounts(session) == [700, 31_000]


def test_a_batch_can_have_what_was_paid_before_the_purchase(
    svc: ImportService, session: Session
) -> None:
    """It says that it counts on the purchase day (#458); any other early row is refused."""
    home = flat(svc, session)
    imp = of_home(svc, home, home_row("purchase_costs", "70", "2024-12-20"),
                  home_row("purchase_costs", "80", "2023-12-20"))  # fmt: skip
    preview = svc.preview(imp.id)
    assert preview.conflicts == []
    assert [(n.code, n.params["rows"]) for n in preview.warnings] == [
        ("property_paid_early", "1, 2"), ("property_paid_long_before", "2")]  # fmt: skip
    svc.commit(imp.id)
    assert amounts(session) == [70, 80]
    other = of_home(svc, home, home_row("repair", "9", "2024-12-20", "owner"))
    assert conflicts(svc, other) == ["property_rows_early"]


def test_payments_in_several_batches_stay_within_the_price(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    home = flat(svc, session)
    first = of_home(svc, home, home_row("purchase_payment", "600000", "2025-01-05"))
    later = of_home(svc, home, home_row("purchase_payment", "600000", "2025-06-01", "mortgage"))
    fits = of_home(svc, home, home_row("purchase_payment", "300000", "2025-06-01"))
    assert conflicts(svc, later) == []
    svc.commit(first.id)
    [note] = svc.preview(later.id).conflicts
    assert note.code == "property_payments_with_saved_above_price"
    assert [note.params[k] for k in ("amount", "total_amount", "price")] == [
        "600000", "1200000", "900000"]  # fmt: skip
    svc.commit(fits.id)
    svc.discard(later.id)
    before = stored(session)
    rebuilt(session, settings)
    assert stored(session) == before


# --- a rebuild ---


def test_a_rebuild_repeats_the_answers_and_asks_nothing(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    """Also once a saved batch looks like another, or its totals stop agreeing, and while other
    batches wait."""
    account = broker(svc, session)
    svc.commit(send(svc, account, deposit("2025-02-01")).id)
    imp = send(
        svc, account, deposit("2025-02-02"), deposit("2025-02-03"), deposit("2025-02-04", "5"),
        row("2025-02-05", unclear=["price"], price=""),
        source="a letter", totals=[total("deposit", "9")],
    )  # fmt: skip
    answer(svc, imp, [1], Answer.SAME, key(svc, imp, 1))
    keep_all(svc, imp)
    answer(svc, imp, [4], Answer.LEAVE_OUT)
    confirm_totals(svc, imp, check(svc, imp).digest)
    svc.commit(imp.id)
    saved = added(session)
    given = dict((imp.summary_json or {})[ADDED])
    assert given["left_out"] == [1, 4] and given["kinds"] == {"2": "history", "3": "history"}
    # What was confirmed and said no longer holds, and a batch that looks like it waits.
    imp.summary_json = {
        **(imp.summary_json or {}), ADDED: {**given, "totals_confirmed": "x", "different": {}}
    }  # fmt: skip
    waiting = send(svc, account, deposit("2025-02-03"), source="third")
    rebuilt(session, settings)
    assert added(session) == saved
    assert waiting.status is ImportStatus.STAGED
    assert len(asked(svc, waiting)[1]) == 2


def test_what_waits_keeps_its_answers_in_a_rebuild(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    account = broker(svc, session)
    svc.commit(send(svc, account, deposit("2025-02-01")).id)
    imp = send(svc, account, deposit("2025-02-02"), deposit("2025-05-01"), source="a letter")
    answer(svc, imp, [1], Answer.SAME, key(svc, imp, 1))
    given = (imp.summary_json or {})[ADDED]
    rebuilt(session, settings)
    assert (imp.summary_json or {})[ADDED] == given and conflicts(svc, imp) == []


# --- waiting ---


def test_a_batch_waits_thirty_days_from_the_last_answer(
    svc: ImportService, session: Session
) -> None:
    account = broker(svc, session)
    imp = send(svc, account, deposit("2025-02-01"))
    now = datetime.now(UTC)
    assert svc.discard_stale(now + STALE_AFTER + timedelta(days=1)) == []
    imp.imported_at = now - ADDED_STALE_AFTER - timedelta(days=1)
    answer(svc, imp, [1], Answer.LEAVE_OUT)
    assert svc.discard_stale(now) == []
    assert svc.discard_stale(now + ADDED_STALE_AFTER + timedelta(days=1)) == [imp.id]
    assert imp.status is ImportStatus.DISCARDED and (imp.summary_json or {})[ENDED] == "stale"


def test_the_pending_list_has_no_rows(svc: ImportService, session: Session) -> None:
    account = broker(svc, session)
    imp = send(svc, account, deposit("2025-02-01"), rows_seen=3, period=YEAR)
    imp.preview_json = build_preview(svc, imp).model_dump(mode="json")
    whole, short = stored_preview(imp), stored_preview(imp, rows=False)
    assert whole is not None and whole.added is not None and len(whole.added.rows) == 1
    assert short is not None and short.added is not None and short.added.rows == []
    assert (short.added.rows_sent, short.added.rows_seen) == (1, 3)
    assert short.added.document_to == date(2025, 12, 31)


# --- removing ---


def test_removing_a_batch_deletes_its_rows_and_frees_a_pair(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    from tik.reconcile.transfers import confirm_pair

    sender, receiver = broker(svc, session), broker(svc, session, "Second")
    out = send(svc, sender, one("withdrawal", "500", "2025-03-01"), row("2025-04-01"))
    into = send(svc, receiver, one("deposit", "500", "2025-03-02"))
    for imp in (out, into):
        svc.commit(imp.id)
    ids = {t.amount_ccy: t for t in session.scalars(select(Transaction))}
    confirm_pair(session, svc.portfolio_id, ids[D(-500)].id, ids[D(500)].id)
    assert ids[D(500)].transfer_ref is not None
    [second, first] = saved_batches(session, svc.portfolio_id)
    assert (first.imp.id, first.rows, first.source) == (out.id, 2, "added")
    assert (second.first, second.last) == (date(2025, 3, 2), date(2025, 3, 2))
    shown = removal(svc, out)
    assert (shown.rows, shown.needed_by, shown.left_elsewhere) == (2, (), ())
    with pytest.raises(PreviewChangedError):
        remove(svc, out, "something else")
    remove(svc, out, shown.token)
    assert amounts(session) == [500] and ids[D(500)].transfer_ref is None
    assert out.status is ImportStatus.DISCARDED and (out.summary_json or {})[ENDED] == "removed"
    assert session.scalars(select(ImportSecurity)).all() == []
    if session.get_bind().dialect.name == "sqlite":
        assert len(list((settings.data_dir / "backups").glob("*"))) >= 2
    rebuilt(session, settings)
    assert amounts(session) == [500]
    with pytest.raises(ImportError_, match="no rows to remove"):
        removal(svc, out)
    # It may be sent again.
    again = send(svc, sender, one("withdrawal", "500", "2025-03-01"), row("2025-04-01"))
    svc.commit(again.id)
    assert len(amounts(session)) == 3


def test_removing_drops_an_arrival_that_tik_made(svc: ImportService, session: Session) -> None:
    from tik.reconcile.transfers import confirm_arrival

    sender, receiver = broker(svc, session), official_otsar(svc)
    before = len(amounts(session))
    units = {"security": "2222222", "currency": "ILS", "quantity": "4"}
    svc.commit(send(svc, sender, row("2025-01-02"), source="bought").id)
    left = send(svc, sender, row("2025-03-01", action="transfer_out", **units), covers=None)
    svc.commit(left.id)
    out = session.scalars(select(Transaction).where(Transaction.import_id == left.id)).one()
    confirm_arrival(session, svc.portfolio_id, out.id, receiver.id)
    assert len(amounts(session)) == before + 3  # bought, sent and arrived
    remove(svc, left, removal(svc, left).token)
    assert len(amounts(session)) == before + 1


def test_the_period_stays_while_other_added_rows_need_it(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    account = broker(svc, session)
    base = send(svc, account, deposit("2025-02-01"))
    svc.commit(base.id)
    svc.commit(send(svc, account, deposit("2025-05-01", "7"), covers=None, source="a letter").id)
    shown = removal(svc, base)
    [needs] = shown.needed_by
    assert (needs.source, needs.rows) == ("added", 1) and shown.period is not None
    remove(svc, base, shown.token)
    assert base.status is ImportStatus.COMMITTED and is_removed(base)
    assert [b.source for b in saved_batches(session, svc.portfolio_id)] == ["added"]

    def covered() -> None:
        assert amounts(session) == [7]
        coverage = account_health(session, account).coverage
        assert coverage.segments == [Window(date(2025, 1, 1), date(2025, 12, 31))]

    covered()
    rebuilt(session, settings)
    covered()
    # Sent again it is a new batch, beside the days that stayed.
    again = send(svc, account, deposit("2025-02-01"))
    assert again.id != base.id and svc.preview(again.id).blockers == []
    svc.commit(again.id)
    rebuilt(session, settings)
    assert amounts(session) == [7, 100]
    with pytest.raises(AlreadyImportedError):
        send(svc, account, deposit("2025-02-01"))


def test_removing_offers_the_row_another_batch_left_out_as_the_same(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    account = broker(svc, session)
    first = send(svc, account, row("2025-02-01"))
    svc.commit(first.id)
    second = send(svc, account, row("2025-02-03"), deposit("2025-05-01", "7"), source="a letter")
    answer(svc, second, [1], Answer.SAME, key(svc, second, 1))
    svc.commit(second.id)
    shown = removal(svc, first)
    [left] = shown.left_elsewhere
    assert (left.import_id, left.number, left.day, left.action) == (
        second.id, 1, date(2025, 2, 3), "buy",
    )  # fmt: skip
    assert left.may_add and left.amount == -150 and shown.needed_by == ()
    with pytest.raises(ImportError_, match="can't be added"):
        remove(svc, first, shown.token, [(second.id, 2)])
    remove(svc, first, shown.token, [(second.id, 1)])
    assert amounts(session) == [-150, 7]
    given = (second.summary_json or {})[ADDED]
    assert given["left_out"] == [] and given["same"] == {}
    assert given["kinds"] == {"1": "history", "2": "history"}
    assert (second.summary_json or {})["rows"] == 2
    before = stored(session)
    rebuilt(session, settings)
    assert stored(session) == before


def test_a_row_whose_days_go_with_the_batch_cant_be_added_back(
    svc: ImportService, session: Session
) -> None:
    account = broker(svc, session)
    first = send(svc, account, deposit("2025-02-01"))
    svc.commit(first.id)
    # It gives no `covers`: its days are covered by the first batch only, and it has one other row
    # on a day that a manual history covers.
    typed = manual(
        ["05/05/2024,deposit,,,,,ILS,3,,,"], "excellence", covers="01/05/2024,31/05/2024"
    )
    imp = svc.stage(typed)
    svc.update(imp.id, account_id=account.id)
    svc.commit(imp.id)
    second = send(
        svc, account, deposit("2025-02-02"), deposit("2024-05-09", "8"), covers=None, source="other"
    )
    answer(svc, second, [1], Answer.SAME, key(svc, second, 1))
    svc.commit(second.id)
    shown = removal(svc, first)
    [left] = shown.left_elsewhere
    assert not left.may_add and shown.needed_by == ()
    with pytest.raises(ImportError_, match="can't be added"):
        remove(svc, first, shown.token, [(second.id, 1)])
    remove(svc, first, shown.token)
    assert amounts(session) == [3, 8]


def three_alike(svc: ImportService, session: Session) -> list[Import]:
    """One deposit in three batches, the later two having left theirs out as the first's."""
    account = broker(svc, session)
    made = [send(svc, account, deposit("2025-03-01"), source="A")]
    svc.commit(made[0].id)
    for source, other in (("B", "702"), ("C", "703")):
        imp = send(svc, account, deposit("2025-03-02"), deposit("2025-06-01", other), source=source)
        answer(svc, imp, [1], Answer.SAME, key(svc, imp, 1))
        svc.commit(imp.id)
        made.append(imp)
    return made


def test_of_rows_left_out_as_one_only_one_is_added_back(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    a, b, c = three_alike(svc, session)
    shown = removal(svc, a)
    assert [(r.import_id, r.same_as, r.may_add) for r in shown.left_elsewhere] == [
        (b.id, 1, True), (c.id, 1, True)
    ]  # fmt: skip
    with pytest.raises(ImportError_, match="same movement"):
        remove(svc, a, shown.token, [(b.id, 1), (c.id, 1)])
    remove(svc, a, shown.token, [(b.id, 1)])
    assert amounts(session) == [100, 702, 703]
    # Removing that one offers the third's, so the movement isn't lost unsaid.
    shown = removal(svc, b)
    assert [r.import_id for r in shown.left_elsewhere] == [c.id]
    remove(svc, b, shown.token, [(c.id, 1)])
    assert amounts(session) == [100, 703]
    before = stored(session)
    rebuilt(session, settings)
    assert stored(session) == before


def test_a_conversion_is_added_back_whole(svc: ImportService, session: Session) -> None:
    account = broker(svc, session)

    def legs(day: str) -> list[dict[str, Any]]:
        return [one("conversion_out", "370", day), one("conversion_in", "100", day, currency="USD")]

    first = send(svc, account, *legs("2025-03-01"))
    svc.commit(first.id)
    second = send(svc, account, *legs("2025-03-02"), deposit("2025-06-01", "7"), source="B")
    for n in (1, 2):
        answer(svc, second, [n], Answer.SAME, key(svc, second, n))
    svc.commit(second.id)
    shown = removal(svc, first)
    assert [r.may_add for r in shown.left_elsewhere] == [True, True]
    with pytest.raises(ImportError_, match="both its rows"):
        remove(svc, first, shown.token, [(second.id, 1)])
    remove(svc, first, shown.token, [(second.id, 1), (second.id, 2)])
    assert amounts(session) == [-370, 7, 100]


@pytest.mark.parametrize("how", ["removed", "replaced"])
def test_a_period_that_stayed_goes_with_the_last_row_that_needed_it(
    how: str, svc: ImportService, session: Session, settings: Settings
) -> None:
    account = broker(svc, session)
    first = send(svc, account, deposit("2025-02-01"))
    svc.commit(first.id)
    second = send(svc, account, deposit("2025-05-01", "7"), covers=None, source="B")
    svc.commit(second.id)
    remove(svc, first, removal(svc, first).token)
    assert first.status is ImportStatus.COMMITTED
    if how == "removed":
        remove(svc, second, removal(svc, second).token)
    else:  # a history file covers the days too
        imp = svc.stage(
            manual(
                ["05/05/2025,deposit,,,,,ILS,3,,,"], "excellence", covers="01/01/2025,31/12/2025"
            )
        )
        svc.update(imp.id, account_id=account.id)
        svc.commit(imp.id)
    assert first.status is ImportStatus.DISCARDED
    segments = [Window(date(2025, 1, 1), date(2025, 12, 31))] if how == "replaced" else []
    assert account_health(session, account).coverage.segments == segments
    rebuilt(session, settings)
    assert account_health(session, account).coverage.segments == segments


def test_discarding_a_batch_has_those_after_it_previewed_again(
    svc: ImportService, session: Session
) -> None:
    account = broker(svc, session)
    first = send(svc, account, deposit("2025-03-01"), source="A")
    second = send(svc, account, deposit("2025-03-02"), source="B")
    for discard in (
        lambda: svc.discard(first.id),
        lambda: svc.discard_stale(datetime.now(UTC) + timedelta(days=31)),
    ):
        first.status, second.status = ImportStatus.STAGED, ImportStatus.STAGED
        second.summary_json = {**(second.summary_json or {}), "answered_at": "2030-01-01T00:00:00Z"}
        second.preview_due = None
        session.flush()
        discard()
        session.refresh(second)
        assert first.status is ImportStatus.DISCARDED and second.preview_due is not None


def test_two_rows_left_out_as_one_movement_are_pointed_out(
    svc: ImportService, session: Session
) -> None:
    account = broker(svc, session)
    svc.commit(send(svc, account, deposit("2025-03-01"), source="A").id)
    imp = send(svc, account, deposit("2025-03-02"), deposit("2025-03-02"), source="B")
    saved = check(svc, imp).rows[1].alike[0].key
    answer(svc, imp, [1], Answer.SAME, saved)
    assert "added_rows_same_twice" not in [w.code for w in svc.preview(imp.id).warnings]
    answer(svc, imp, [2], Answer.SAME, saved)
    [note] = [w for w in svc.preview(imp.id).warnings if w.code == "added_rows_same_twice"]
    assert note.params == {"rows": "1, 2"}


def test_a_history_file_that_drops_what_a_row_was_the_same_as_says_so(
    svc: ImportService, session: Session
) -> None:
    account = broker(svc, session)

    def history(*lines: str) -> Import:
        covers = "01/01/2025,31/12/2025"
        imp = svc.stage(manual(list(lines), "excellence", covers=covers))
        svc.update(imp.id, account_id=account.id)
        return imp

    lines = ["01/03/2025,deposit,,,,,ILS,100,,,", "01/06/2025,deposit,,,,,ILS,9,,,"]
    svc.commit(history(*lines).id)
    imp = send(svc, account, deposit("2025-03-02"), deposit("2025-05-01", "7"), source="B")
    answer(svc, imp, [1], Answer.SAME, key(svc, imp, 1))
    svc.commit(imp.id)

    def said(*lines: str) -> list[dict[str, Any]]:
        warnings = svc.preview(history(*lines).id).warnings
        return [w.params for w in warnings if w.code == "added_same_removed"]

    assert said(lines[1]) == [{"rows": "1", "source": "added"}]
    assert said(*lines, "02/06/2025,deposit,,,,,ILS,9,,,") == []


def test_only_a_batch_is_answered_or_removed(svc: ImportService, session: Session) -> None:
    account = official_otsar(svc)
    report = session.scalars(select(Import).where(Import.file_name == "o.xls")).one()
    for refused in (
        lambda: answer(svc, report, [1], Answer.LEAVE_OUT),
        lambda: confirm_totals(svc, report, "x"),
        lambda: removal(svc, report),
    ):
        with pytest.raises(ImportError_, match="not a batch"):
            refused()
    assert manual_history_note(session, account, date(2025, 6, 30)) is None
    assert added_answers.saved_batches(session, svc.portfolio_id) == []
    assert session.scalars(select(StagedTransaction)).all() == []


def test_the_same_rows_always_make_the_same_file() -> None:
    def file(rows: list[dict[str, object]]) -> bytes:
        return write(
            account=3, institution=Institution.OTSAR, source="a letter", rows=rows,
            covers=(date(2025, 1, 1), date(2025, 1, 2)), totals=[total("buy", "1")],
        )  # fmt: skip

    one_, other = deposit("2025-01-01"), dict(reversed(deposit("2025-01-01").items()))
    assert file([one_]) == file([{**other, "note": "", "unclear": []}])
    assert ReportFile("x.json", file([one_])).data.startswith(b'{"format":"tik added rows"')
