"""The morning's summary of what waits for a person (#226): which questions and files it counts, who
gets it, once per item, and each device by its own switches. The hosted app, its stand-ins and the
clock of test_told; invented accounts and files."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik import notify, waiting
from tik.api.analytics_schemas import (
    ClosedOut,
    KindQuestionOut,
    PairOut,
    QuietOut,
    SameFundOut,
    SplitQuestionOut,
    SplitsOut,
    TrackLinkOut,
    TransfersOut,
    UnmatchedOut,
)
from tik.api.main import create_app
from tik.api.routes import datahealth
from tik.cli import main
from tik.config import get_settings
from tik.db.enums import (
    ImportStatus,
    Institution,
    NotificationKind,
    PriceUnit,
    Role,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    LOCAL_USER_EMAIL,
    Import,
    Membership,
    Notification,
    Portfolio,
    PushDevice,
    Security,
    StagedTransaction,
    Transaction,
)
from tik.waiting import QUESTION, Waiting

from ..test_same_fund import account as book
from ..test_same_fund import buy
from .test_analytics import build
from .test_auth import db as db_of
from .test_auth import fake, hosted  # noqa: F401 (fixtures)
from .test_notifications import (  # noqa: F401
    APPLE,
    DEVICE,
    FCM,
    Phone,
    Services,
    b,
    services,
    turn_on,
)
from .test_people import ADMIN, MANAGER, Browser
from .test_routes import database
from .test_same_fund import shared as shared_fund
from .test_told import (  # noqa: F401
    LATE,
    OTHER,
    TOMORROW,
    Clock,
    accept,
    account,
    always_on,
    clock,
    join,
    morning,
    report,
)

NEXT = TOMORROW + timedelta(days=1)
ALL = ["report_due", "questions", "files_waiting"]


def summaries(services: Services, *phones: Phone) -> list[tuple[str, int, int | None]]:  # noqa: F811
    """What each phone was told since the last look: how many things wait, and where a tap leads."""
    by = {p.address: p for p in phones}
    found = []
    for address, body, _ in services.sent:
        message = by[address].read(body)
        assert message.pop("code") == "summary" and message.pop("lang") in ("he", "en")
        found.append((address, message.pop("count"), message.pop("portfolio", None)))
        assert message == {}  # nothing that names anyone
    services.sent.clear()
    return sorted(found, key=lambda f: f[0])


type Asks = dict[int | None, list[str]]


@pytest.fixture
def asks(monkeypatch: pytest.MonkeyPatch) -> Asks:
    """The questions open in each portfolio; under None, those only an admin answers."""
    open_: Asks = {}

    def questions(_s: Any, settings: Any, portfolio_id: int) -> list[Waiting]:
        return [Waiting(QUESTION, k, None, portfolio_id) for k in open_.get(portfolio_id, [])]

    monkeypatch.setattr(waiting, "questions", questions)
    monkeypatch.setattr(
        waiting, "admin_questions", lambda _s: [Waiting(QUESTION, k) for k in open_.get(None, [])]
    )
    return open_


def file(
    b: Browser,  # noqa: F811
    portfolio_id: int,
    ready: datetime,
    status: ImportStatus = ImportStatus.STAGED,
    **fields: Any,
) -> int:
    with db_of(b.client).sessions() as s:
        imp = Import(
            portfolio_id=portfolio_id,
            file_name="invented.xls",
            file_sha256="invented",
            raw_path="invented",
            imported_at=ready,
            ready_at=ready,
            status=status,
            **fields,
        )
        s.add(imp)
        s.commit()
        return imp.id


def change(b: Browser, import_id: int, **fields: Any) -> None:  # noqa: F811
    with db_of(b.client).sessions() as s:
        imp = s.get_one(Import, import_id)
        for name, value in fields.items():
            setattr(imp, name, value)
        s.commit()


def at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour), notify.LOCAL_TZ).astimezone(UTC)


# ---------------------------------------------------------------------------------------------
# One summary, only when something is new


@pytest.mark.postgres
def test_one_summary_of_everything_that_waits(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
    asks: Asks,
) -> None:
    phone = Phone(FCM)
    turn_on(b, phone, as_=MANAGER, kinds=ALL)
    always_on(b)
    pid = b.portfolio()
    clock.at(8, day=LATE)
    morning()
    assert services.sent == []  # nothing waits
    account(b, pid, "1")  # a report due
    asks[pid] = ["quiet:1", "transfer:1"]
    file(b, pid, at(LATE - timedelta(days=2), 12))
    file(b, pid, at(LATE, 7), ImportStatus.FAILED)
    morning()
    assert summaries(services, phone) == [(FCM, 5, pid)]
    for day in range(1, 4):  # ignored: no second one
        clock.at(8, day=LATE + timedelta(days=day))
        morning()
    assert services.sent == []
    asks[pid] = ["transfer:1", "quiet:2"]  # one answered, one new
    morning()
    assert summaries(services, phone) == [(FCM, 5, pid)]  # all that waits, not only the new one
    asks[pid] = ["quiet:1", "quiet:2"]  # one that came back isn't new
    morning()
    assert services.sent == []


def test_viewers_and_strangers_get_nothing_and_each_manager_their_own(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
    asks: Asks,
) -> None:
    mine, theirs, boss = Phone(FCM), Phone(APPLE), Phone(APPLE + "-admin")
    turn_on(b, boss, kinds=ALL)  # an admin, with no part in any portfolio
    turn_on(b, theirs, as_=OTHER, kinds=ALL)
    turn_on(b, mine, as_=MANAGER, kinds=ALL)
    always_on(b)
    one, two = b.portfolio("One"), b.portfolio("Two")
    join(b, OTHER, one, Role.VIEW)
    asks |= {one: ["a"], two: ["b"], None: ["claim:1"]}
    file(b, one, at(TOMORROW, 0), ImportStatus.FAILED)
    clock.at(8)
    morning()
    assert summaries(services, mine) == [(FCM, 3, None)]
    with db_of(b.client).sessions() as s:
        other = s.scalars(select(PushDevice.user_id).where(PushDevice.address == APPLE)).one()
        row = s.scalars(select(Membership).where(Membership.user_id == other)).one()
        row.role = Role.MANAGE
        s.commit()
    morning()
    assert summaries(services, theirs) == [(APPLE, 2, one)]
    join(b, ADMIN, two, Role.VIEW)  # what only an admin answers is on any portfolio's Data
    morning()
    assert summaries(services, boss) == [(boss.address, 1, None)]


def test_a_pair_others_hold_too_is_an_admins_whatever_their_role(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
) -> None:
    """A question of the admin's in every portfolio: once, and not lost by joining another."""
    boss, other = Phone(FCM), Phone(APPLE)
    turn_on(b, boss, kinds=["questions"])
    turn_on(b, other, as_=OTHER, kinds=["questions"])
    b.enter(MANAGER)
    own = b.portfolio("Own")
    join(b, ADMIN, own, Role.VIEW)
    join(b, OTHER, own, Role.MANAGE)
    shared_fund(b.client)  # two other portfolios
    second = b.portfolio("Second")
    b.invite(second, ADMIN)
    accept(b, ADMIN)
    clock.at(8)
    morning()
    assert summaries(services, boss, other) == [(FCM, 1, None)]


@pytest.mark.parametrize("invited", [False, True])
def test_what_a_shared_security_is_waits_for_an_admin_who_has_it(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    invited: bool,
) -> None:
    """Only of the portfolios the admin manages, and once; a manager who isn't one isn't told."""
    boss, other = Phone(FCM), Phone(APPLE)
    turn_on(b, boss, kinds=["questions"])
    turn_on(b, other, as_=OTHER, kinds=["questions"])
    b.enter(MANAGER)
    pids = [b.portfolio("One"), b.portfolio("Two")]
    with db_of(b.client).sessions() as s:
        paper = Security(tase_number="1111111", name="Old paper", currency="ILS",
                         price_unit=PriceUnit.AGOROT, kind=SecurityKind.ETF)  # fmt: skip
        s.add(paper)
        s.flush()
        for pid in pids:
            holder = book(s, s.get_one(Portfolio, pid), Institution.OTSAR)
            buy(s, holder, paper)
        s.commit()
    join(b, OTHER, pids[0], Role.MANAGE)
    monkeypatch.setattr(
        waiting, "questions", lambda *_, **__: []
    )  # of the portfolio's own: not here
    clock.at(8)
    morning()
    assert summaries(services, boss, other) == []  # the admin has neither portfolio
    if invited:  # what was open when they began to manage it isn't news
        b.enter(MANAGER)
        b.invite(pids[0], ADMIN)
        accept(b, ADMIN)
    else:
        for pid in pids:
            join(b, ADMIN, pid, Role.MANAGE)
    morning()
    assert summaries(services, boss, other) == ([] if invited else [(FCM, 1, None)])


# ---------------------------------------------------------------------------------------------
# Switches


def test_each_device_by_its_own_switches(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
    asks: Asks,
) -> None:
    asking, filing, due, both = (Phone(f"{FCM}-{n}") for n in range(4))
    turn_on(b, asking, as_=MANAGER, kinds=["questions"])
    turn_on(b, filing, as_=MANAGER, kinds=["files_waiting"])
    turn_on(b, due, as_=MANAGER, kinds=["report_due", "invitations"])
    turn_on(b, both, as_=MANAGER, kinds=["questions", "files_waiting"])
    always_on(b)
    pid = b.portfolio()
    asks[pid] = ["a", "b"]
    clock.at(8)
    morning()
    phones = (asking, filing, due, both)
    assert summaries(services, *phones) == [(asking.address, 2, pid), (both.address, 2, pid)]
    file(b, pid, at(TOMORROW, 7), ImportStatus.FAILED)
    morning()
    assert summaries(services, *phones) == [(filing.address, 1, pid), (both.address, 3, pid)]
    assert b.client.get("/api/me").status_code == 200
    off = {"address": both.address, "kind": "files_waiting", "on": False}
    assert b.client.post(f"{DEVICE}/kind", json=off).status_code == 204
    asks[pid] = ["a", "b", "c"]
    morning()
    assert summaries(services, *phones) == [(asking.address, 3, pid), (both.address, 3, pid)]


@pytest.mark.parametrize("first", [["questions"], ["invitations"]])
def test_questions_open_before_the_switch_arent_news(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
    asks: Asks,
    first: list[str],
) -> None:
    phone = Phone(FCM)
    b.enter(MANAGER)
    pid = b.portfolio()
    asks[pid] = ["old"]
    turn_on(b, phone, as_=MANAGER, kinds=first)
    on = {"address": FCM, "kind": "questions", "on": True}
    assert b.client.post(f"{DEVICE}/kind", json=on).status_code == 204
    clock.at(8)
    morning()
    assert services.sent == []
    asks[pid] = ["old", "new"]
    assert (
        b.client.post(f"{DEVICE}/kind", json=on).status_code == 204
    )  # on already: changes nothing
    morning()
    assert summaries(services, phone) == [(FCM, 2, pid)]


def test_another_device_turned_on_takes_nothing_from_the_first(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
    asks: Asks,
) -> None:
    first, second = Phone(FCM), Phone(APPLE)
    b.enter(MANAGER)
    pid = b.portfolio()
    turn_on(b, first, as_=MANAGER, kinds=["questions"])
    asks[pid] = ["since then"]
    turn_on(b, second, as_=MANAGER, kinds=["questions"])
    clock.at(8)
    morning()
    assert summaries(services, first, second) == [(FCM, 1, pid)]


@pytest.mark.parametrize("how", ["invited", "role", "cli"])
def test_a_portfolio_just_joined_isnt_news(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
    asks: Asks,
    how: str,
) -> None:
    phone = Phone(FCM)
    turn_on(b, phone, as_=OTHER, kinds=["questions"])
    b.enter(MANAGER)
    pid = b.portfolio()
    asks[pid] = ["old"]
    if how == "cli":
        add = ["members", "add", OTHER, "--portfolio", "Family", "--role", "manage"]
        # The command looks for the portfolio among the local user's.
        join(b, LOCAL_USER_EMAIL, pid, Role.MANAGE)
        assert main(add) == 0
    else:
        b.invite(pid, OTHER, "manage" if how == "invited" else "view")
        accept(b, OTHER)
    if how == "role":
        b.enter(MANAGER)
        members = b.client.get(f"/api/portfolios/{pid}/members").json()
        other = next(m["user_id"] for m in members if m["email"] == OTHER)
        url = f"/api/portfolios/{pid}/members/{other}"
        assert b.client.patch(url, json={"role": "manage"}).status_code == 204
        asks[pid] = ["old", "new"]
        # They manage it already: what is open now stays news.
        assert b.client.patch(url, json={"role": "manage"}).status_code == 204
    clock.at(8)
    morning()
    if how != "role":
        assert services.sent == []
        asks[pid] = ["old", "new"]
        morning()
    assert summaries(services, phone) == [(FCM, 2, pid)]


def test_a_bug_in_the_questions_fails_neither_a_switch_nor_an_acceptance(
    b: Browser,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_: Any, **__: Any) -> Any:
        raise RuntimeError("invented")

    b.enter(MANAGER)
    pid = b.portfolio()
    monkeypatch.setattr(waiting, "questions", fail)
    turn_on(b, Phone(APPLE), as_=MANAGER, kinds=["questions"])
    turn_on(b, Phone(FCM), as_=OTHER, kinds=["questions"])
    b.enter(MANAGER)
    b.invite(pid, OTHER)
    accept(b, OTHER)
    assert len(b.client.get("/api/portfolios").json()) == 1


def test_a_portfolio_that_breaks_doesnt_make_the_others_questions_news(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
    asks: Asks,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b.enter(MANAGER)
    bad, good = b.portfolio("Bad"), b.portfolio("Good")
    asks[good] = ["old"]
    real = waiting.questions

    def questions(session: Any, settings: Any, portfolio_id: int) -> list[Waiting]:
        if portfolio_id == bad:
            raise RuntimeError("invented")
        return real(session, settings, portfolio_id)

    with monkeypatch.context() as m:
        m.setattr(waiting, "questions", questions)
        turn_on(b, Phone(FCM), as_=MANAGER, kinds=["questions"])
    clock.at(8)
    morning()
    assert services.sent == []


def test_a_check_that_breaks_leaves_the_rest_of_the_summary(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_: Any, **__: Any) -> Any:
        raise RuntimeError("invented")

    phone = Phone(FCM)
    turn_on(b, phone, as_=MANAGER, kinds=ALL)
    always_on(b)
    pid = b.portfolio()
    file(b, pid, at(TOMORROW, 7), ImportStatus.FAILED)
    monkeypatch.setattr(waiting, "questions", fail)
    clock.at(8)
    assert notify.morning(db_of(b.client), get_settings()) == (1, False)
    assert summaries(services, phone) == [(FCM, 1, pid)]


# ---------------------------------------------------------------------------------------------
# Hours, and what no push service took


def test_only_in_the_day(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
    asks: Asks,
) -> None:
    phone = Phone(FCM)
    turn_on(b, phone, as_=MANAGER, kinds=["questions"])
    pid = b.portfolio()
    asks[pid] = ["a"]
    for hour in (7, 21, 23):
        clock.at(hour)
        morning()
    assert services.sent == []
    clock.at(8, day=NEXT)
    morning()
    assert summaries(services, phone) == [(FCM, 1, pid)]


def test_what_no_device_got_is_told_again(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
    asks: Asks,
) -> None:
    asking, filing = Phone(FCM), Phone(APPLE)
    turn_on(b, asking, as_=MANAGER, kinds=["questions"])
    turn_on(b, filing, as_=MANAGER, kinds=["files_waiting"])
    always_on(b)
    pid = b.portfolio()
    asks[pid] = ["a"]
    file(b, pid, at(TOMORROW, 7), ImportStatus.FAILED)
    services.answers = {APPLE: 503}
    clock.at(8)
    morning()
    assert summaries(services, asking, filing) == [(FCM, 1, pid), (APPLE, 1, pid)]
    services.answers = {}
    clock.at(8, day=NEXT)
    morning()  # only what the one that failed was for
    assert summaries(services, asking, filing) == [(APPLE, 1, pid)]
    asks[pid] = ["a", "b"]
    services.answers = {FCM: OSError("down")}
    for day in range(1, 9):  # it stays as old as when it was first seen
        clock.at(8, day=NEXT + timedelta(days=day))
        morning()
    assert len(services.sent) == 7


# ---------------------------------------------------------------------------------------------
# Files


def test_a_staged_file_counts_after_about_a_day_and_once(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
) -> None:
    phone = Phone(FCM)
    turn_on(b, phone, as_=MANAGER, kinds=["files_waiting"])
    always_on(b)
    pid = b.portfolio()
    saved = file(b, pid, at(TOMORROW, 7))
    file(b, pid, at(TOMORROW, 11))
    file(b, pid, at(TOMORROW, 19))  # last evening
    file(b, pid, at(TOMORROW, 7), commit_run_id=1)  # approved, and being saved
    for status in (ImportStatus.QUEUED, ImportStatus.PROCESSING, ImportStatus.DISCARDED):
        file(b, pid, at(TOMORROW, 7), status)
    clock.at(8)
    morning()
    assert services.sent == []
    change(b, saved, status=ImportStatus.COMMITTED)
    clock.at(8, day=NEXT)
    morning()
    assert summaries(services, phone) == [(FCM, 1, pid)]
    clock.at(8, day=NEXT + timedelta(days=1))
    morning()
    assert summaries(services, phone) == [(FCM, 2, pid)]
    morning()
    assert services.sent == []


def test_a_file_that_waits_for_an_actions_type_is_a_question_and_then_a_file(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
) -> None:
    asking, filing = Phone(FCM), Phone(APPLE)
    turn_on(b, asking, as_=MANAGER, kinds=["questions"])
    turn_on(b, filing, as_=MANAGER, kinds=["files_waiting"])
    always_on(b)
    pid = b.portfolio()
    # One with no account yet, by its preview; one in an account, by its rows.
    unassigned = file(
        b, pid, at(TOMORROW, 9), preview_json={"unknown_actions": [{"raw_action": "מומצא"}]}
    )
    assigned = file(b, pid, at(TOMORROW, 9), account_id=account(b, pid, "1", through=None))
    with db_of(b.client).sessions() as s:
        s.add(
            StagedTransaction(
                import_id=assigned,
                raw_action="פעולה מומצאת",
                type=TransactionType.UNKNOWN,
                fingerprint="invented",
                value_date=date(2026, 10, 5),
                currency="ILS",
                amount_ccy=Decimal(0),
                raw_json={},
            )
        )
        s.commit()
    clock.at(8, day=NEXT)
    morning()
    assert summaries(services, asking, filing) == [(FCM, 2, pid)]
    change(
        b,
        unassigned,
        preview_json={"unknown_actions": []},
        summary_json={"answered_at": at(NEXT, 9).isoformat()},
    )
    morning()
    assert services.sent == []  # answered: its day starts again
    clock.at(8, day=NEXT + timedelta(days=1))
    morning()
    assert summaries(services, asking, filing) == [(APPLE, 1, pid)]


def test_files_from_before_the_switch_arent_news(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
) -> None:
    phone = Phone(FCM)
    turn_on(b, phone, as_=MANAGER, kinds=["files_waiting"])
    pid = b.portfolio()
    now = datetime.now(UTC)
    file(b, pid, now - timedelta(days=3))  # it waited already
    clock.at(8)
    morning()
    assert services.sent == []
    file(b, pid, now - timedelta(hours=1))  # it still may have been saved then
    clock.at(8, day=NEXT)
    morning()
    assert summaries(services, phone) == [(FCM, 2, pid)]


def test_a_file_waiting_for_approval_doesnt_hide_that_a_report_is_due(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,  # noqa: F811
) -> None:
    due, both = Phone(FCM), Phone(APPLE)
    turn_on(b, due, as_=MANAGER, kinds=["report_due"])
    turn_on(b, both, as_=MANAGER, kinds=["report_due", "files_waiting"])
    always_on(b)
    pid = b.portfolio()
    late = account(b, pid, "1")
    change(b, report(b, late, date(2026, 10, 31), ImportStatus.STAGED), ready_at=at(LATE, 0))
    clock.at(8, day=LATE)
    morning()
    assert summaries(services, due, both) == [(FCM, 1, pid), (APPLE, 1, pid)]
    clock.at(8, day=LATE + timedelta(days=1))
    morning()
    assert summaries(services, due, both) == [(APPLE, 2, pid)]


# ---------------------------------------------------------------------------------------------
# Which questions


@pytest.mark.postgres  # where the checks are stored
def test_the_questions_are_those_datas_badge_counts() -> None:
    with TestClient(create_app()) as client:
        build(client, "10/07/2025")  # a quiet period to ask about
        pid = client.get("/api/portfolios").json()[0]["id"]
        kinds = {f"kind:{k['security_id']}" for k in client.get("/api/health/kinds").json()}
        assert kinds  # the books' numbers are invented: no list has them

        def keys() -> list[str]:
            counted = client.get("/api/health/open-counts").json()["questions"]
            with database(client).sessions() as s:
                found = waiting.questions(s, get_settings(), pid)
            assert len(found) == counted == 1 + len(kinds)
            assert {w.portfolio_id for w in found} == {pid}
            assert kinds <= {w.key for w in found}
            found = [w for w in found if w.key not in kinds]
            assert found[0].account_id is not None
            return [w.key for w in found]

        (quiet,) = client.get("/api/health/quiet").json()
        assert keys() == [f"quiet:{quiet['account_id']}:{quiet['start']}"]
        body = {k: quiet[k] for k in ("account_id", "start", "end")}
        assert client.post("/api/health/quiet", json=body).status_code == 204
        (arrival,) = client.get("/api/health/transfers").json()["arrivals"]  # asked instead
        what = f"{arrival['sender_id']}:{arrival['security_id']}:{arrival['value_date']}"
        assert keys() == [f"transfer:{what}"]


def test_each_kind_of_question_has_a_key_of_what_it_is_about(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The kinds that the books of the other tests don't ask: as Data's checks answer them."""
    with TestClient(create_app()) as client:
        build(client, "10/07/2025")
        pid = client.get("/api/portfolios").json()[0]["id"]
        with database(client).sessions() as s:
            rows = s.scalars(select(Transaction).order_by(Transaction.id).limit(2)).all()
            for row in rows:  # two of one security on one day
                row.security_id, row.value_date = rows[0].security_id, rows[0].value_date
                row.account_id = rows[0].account_id
            s.commit()
            a, security, day = rows[0].account_id, rows[0].security_id, rows[0].value_date
            ids = [r.id for r in rows]
        start, end = date(2025, 1, 1), date(2025, 2, 1)
        track: dict[str, Any] = {"account_id": 7, "report_year": 2024}
        checks: dict[str, Any] = {
            "quiet_check": [QuietOut.model_construct(account_id=7, start=start, end=end)],
            "splits_check": SplitsOut.model_construct(
                questions=[
                    SplitQuestionOut.model_construct(
                        account_id=7, security_id=3, start=start, end=end
                    )
                ]
            ),
            "tracks_check": [
                TrackLinkOut.model_construct(**track, open=True),
                TrackLinkOut.model_construct(account_id=8, report_year=2024, open=False),
            ],
            "closed_check": [
                ClosedOut.model_construct(account_id=7, data_as_of=end, open=True),
                ClosedOut.model_construct(account_id=8, data_as_of=end, open=False),
            ],
            "transfers_check": TransfersOut.model_construct(
                pairs=[
                    PairOut.model_construct(out_id=ids[0], in_id=n) for n in (98, 99)
                ],  # two candidates, one question
                cash_pairs=[],
                arrivals=[],
                unmatched=[UnmatchedOut.model_construct(out_id=ids[1])],
                answered=[],
            ),
            "same_funds_check": [
                SameFundOut.model_construct(survivor_id=9, duplicate_id=4, shared=False),
            ],
            "kinds_check": [
                KindQuestionOut.model_construct(security_id=5, answer=None),
                KindQuestionOut.model_construct(security_id=6, answer=SecurityKind.BOND),
            ],
        }
        for name, answer in checks.items():
            monkeypatch.setattr(datahealth, name, lambda *_, answer=answer: answer)
        with database(client).sessions() as s:
            found = waiting.questions(s, get_settings(), pid)
        assert [(w.key, w.portfolio_id, w.account_id) for w in found] == [
            ("quiet:7:2025-01-01", pid, 7),
            ("split:7:3:2025-01-01:2025-02-01", pid, 7),
            ("track:7:2024", pid, 7),
            ("closed:7:2025-02-01", pid, 7),
            (f"transfer:{a}:{security}:{day}", pid, a),
            (f"transfer:{a}:{security}:{day}#2", pid, a),
            ("fund:4:9", pid, None),
            ("kind:5", pid, None),
        ]


def test_the_admins_questions_are_those_of_the_admin_pages() -> None:
    with TestClient(create_app()) as client:
        build(client, "10/07/2025")
        with database(client).sessions() as s:
            security = s.scalars(select(Security).where(Security.kind != SecurityKind.CASH)).first()
            assert security is not None
            security.currency = None
            s.commit()
            [asked] = client.get("/api/admin/currency-questions").json()
            found = waiting.admin_questions(s)
        assert found == [Waiting(QUESTION, f"currency:{asked['security_id']}")]


def test_switches_hold_what_they_are_called(b: Browser) -> None:  # noqa: F811
    turn_on(b, Phone(FCM), kinds=["files_waiting"])
    with db_of(b.client).sessions() as s:
        device = s.scalars(select(PushDevice)).one()
        assert device.files_waiting_since is not None
        assert device.questions_since is None and device.report_due_since is None
        assert s.scalars(select(Notification)).all() == []
    assert NotificationKind.QUESTIONS in notify.SUMMARY_KIND.values()
