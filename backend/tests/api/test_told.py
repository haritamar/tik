"""What people are told on their devices besides approvals (old#360): invitations, a report that is
due, updates that keep failing. Who gets one and who doesn't, once, at which hours, and what it
says. The hosted app and the stand-ins of test_notifications; invented accounts, its own clock."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from tik import notify, push
from tik.cli import main
from tik.config import get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    JobKind,
    JobStatus,
    ReportKind,
    Role,
    TransactionType,
)
from tik.db.models import (
    Account,
    AllowedPerson,
    Import,
    Job,
    Membership,
    Notification,
    Portfolio,
    PushDevice,
    StagedTransaction,
    User,
)
from tik.db.session import Database

from .test_auth import db as db_of
from .test_auth import fake, hosted  # noqa: F401 (fixtures)
from .test_notifications import APPLE, FCM, Phone, Services, b, services, turn_on  # noqa: F401
from .test_people import MANAGER, Browser

OTHER = "dan@example.com"  # may sign in, by the settings
VIEWER = "viewer@example.com"
LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)
TOMORROW = datetime.now(notify.LOCAL_TZ).date() + timedelta(days=1)


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)
        self.at(12)

    def at(self, hour: int, minute: int = 0, day: date = TOMORROW) -> None:
        self.now = datetime.combine(day, time(hour, minute), notify.LOCAL_TZ).astimezone(UTC)


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Noon tomorrow, so what a test just turned on was on before."""
    c = Clock()
    monkeypatch.setattr(notify, "_now", lambda: c.now)
    return c


def codes(services: Services, *phones: Phone) -> list[tuple[str, str]]:  # noqa: F811
    """What each phone was told since the last look."""
    return [(address, code) for address, code, _ in told(services, *phones)]


def told(services: Services, *phones: Phone) -> list[tuple[str, str, int | None]]:  # noqa: F811
    """The same, with the portfolio a tap opens."""
    by = {p.address: p for p in phones}
    found = []
    for address, body, _ in services.sent:
        message = by[address].read(body)
        # Nothing but a code, a language and maybe a portfolio's id and a count: no name or amount.
        assert set(message) - {"portfolio", "count"} == {"code", "lang"}
        assert ("count" in message) == (message["code"] == "summary")
        found.append((address, message["code"], message.get("portfolio")))
    services.sent.clear()
    return sorted(found, key=lambda f: f[:2])


def morning() -> None:
    assert main(["job", "scheduled-notifications"]) == 0


def accept(b: Browser, as_: str) -> None:  # noqa: F811
    b.enter(as_)
    [mine] = b.client.get("/api/me/invitations").json()
    assert b.client.post(f"/api/me/invitations/{mine['id']}/accept").status_code == 200


def always_on(b: Browser) -> None:  # noqa: F811
    """As if every switch that is on was turned on long ago."""
    with db_of(b.client).sessions() as s:
        for device in s.scalars(select(PushDevice)):
            for column in push.SINCE.values():
                if getattr(device, column.key) is not None:
                    setattr(device, column.key, LONG_AGO)
        s.commit()


# ---------------------------------------------------------------------------------------------
# Invitations


def test_an_invitation_and_its_acceptance(b: Browser, services: Services) -> None:  # noqa: F811
    theirs, mine, someone = Phone(FCM), Phone(APPLE), Phone(APPLE + "-admin")
    turn_on(b, theirs, as_=OTHER, kinds=["invitations"])
    turn_on(b, someone, kinds=["invitations"])  # neither invited nor inviting
    turn_on(b, mine, as_=MANAGER, kinds=["invitations"])
    pid = b.portfolio("Secret name")
    b.invite(pid, OTHER)
    assert told(services, theirs) == [(FCM, "invited", None)]  # they can't open it yet
    b.invite(pid, OTHER, "view")  # the same invitation
    morning()
    assert services.sent == []
    accept(b, OTHER)
    assert told(services, mine) == [(APPLE, "invitation_accepted", pid)]
    morning()
    assert services.sent == []


def test_declining_tells_nobody_and_a_new_invitation_is_told(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
) -> None:
    theirs, mine = Phone(FCM), Phone(APPLE)
    turn_on(b, theirs, as_=OTHER, kinds=["invitations"])
    turn_on(b, mine, as_=MANAGER, kinds=["invitations"])
    pid = b.portfolio()
    b.invite(pid, OTHER)
    assert codes(services, theirs) == [(FCM, "invited")]
    b.enter(OTHER)
    [found] = b.client.get("/api/me/invitations").json()
    assert b.client.delete(f"/api/me/invitations/{found['id']}").status_code == 204
    morning()
    assert services.sent == []
    b.enter(MANAGER)
    b.invite(pid, OTHER)
    assert codes(services, theirs) == [(FCM, "invited")]


@pytest.mark.parametrize(("hour", "minute"), [(21, 0), (23, 30), (3, 0), (7, 59)])
def test_at_night_they_wait_for_the_morning(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
    hour: int,
    minute: int,
) -> None:
    theirs, mine = Phone(FCM), Phone(APPLE)
    turn_on(b, theirs, as_=OTHER, kinds=["invitations"])
    turn_on(b, mine, as_=MANAGER, kinds=["invitations"])
    clock.at(hour, minute)
    one, two = b.portfolio("One"), b.portfolio("Two")
    b.invite(one, OTHER)
    accept(b, OTHER)
    b.enter(MANAGER)
    b.invite(two, OTHER)
    morning()  # not yet
    assert services.sent == []
    clock.at(8, day=TOMORROW + timedelta(days=1))
    morning()
    assert codes(services, theirs, mine) == [(FCM, "invited"), (APPLE, "invitation_accepted")]
    morning()
    assert services.sent == []


def test_at_the_days_edges_they_are_sent_at_once(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    turn_on(b, Phone(FCM), as_=OTHER, kinds=["invitations"])
    b.enter(MANAGER)
    for hour, minute in ((8, 0), (20, 59)):
        clock.at(hour, minute)
        b.invite(b.portfolio(f"At {hour}"), OTHER)
        assert len(services.sent) == 1
        services.sent.clear()


def test_an_invitation_answered_or_cancelled_by_the_morning_isnt_told(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    turn_on(b, Phone(FCM), as_=OTHER, kinds=["invitations"])
    clock.at(23)
    b.enter(MANAGER)
    b.invite(b.portfolio("One"), OTHER)
    accept(b, OTHER)
    b.enter(MANAGER)
    pid = b.portfolio("Two")
    b.invite(pid, OTHER)
    [pending] = b.client.get(f"/api/portfolios/{pid}/invitations").json()
    url = f"/api/portfolios/{pid}/invitations/{pending['id']}"
    assert b.client.delete(url).status_code == 204
    clock.at(8, day=TOMORROW + timedelta(days=1))
    morning()
    assert services.sent == []


def test_a_switch_turned_on_later_doesnt_tell_what_is_past(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
) -> None:
    b.enter(OTHER)
    b.enter(MANAGER)
    b.invite(b.portfolio(), OTHER)
    turn_on(b, Phone(FCM), as_=OTHER, kinds=["invitations"])
    morning()
    assert services.sent == []


def test_other_kinds_arent_told_of_invitations(b: Browser, services: Services) -> None:  # noqa: F811
    turn_on(b, Phone(FCM), as_=OTHER, kinds=["report_due"])
    turn_on(b, Phone(APPLE), as_=MANAGER, kinds=["report_due"])
    b.invite(b.portfolio(), OTHER)
    accept(b, OTHER)
    morning()
    assert services.sent == []


def test_a_sender_who_no_longer_manages_the_portfolio_isnt_told(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    turn_on(b, Phone(APPLE), as_=MANAGER, kinds=["invitations"])
    pid = b.portfolio()
    b.invite(pid, OTHER)
    clock.at(23)
    accept(b, OTHER)
    members = b.client.get(f"/api/portfolios/{pid}/members").json()
    sender = next(m["user_id"] for m in members if m["email"] == MANAGER)
    url = f"/api/portfolios/{pid}/members/{sender}"
    assert b.client.patch(url, json={"role": "view"}).status_code == 204
    clock.at(8, day=TOMORROW + timedelta(days=1))
    morning()
    assert services.sent == []


def test_one_that_no_service_took_is_tried_again_in_the_morning(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    theirs, mine = Phone(FCM), Phone(APPLE)
    turn_on(b, theirs, as_=OTHER, kinds=["invitations"])
    turn_on(b, mine, as_=MANAGER, kinds=["invitations"])
    services.answers = {FCM: 500, APPLE: OSError("down")}
    b.invite(b.portfolio("One"), OTHER)
    accept(b, OTHER)
    b.enter(MANAGER)
    b.invite(b.portfolio("Two"), OTHER)
    assert len(services.sent) == 3
    services.sent.clear()
    services.answers = {}
    clock.at(8, day=TOMORROW + timedelta(days=1))
    morning()
    assert codes(services, theirs, mine) == [(FCM, "invited"), (APPLE, "invitation_accepted")]


def test_the_inviter_cant_tell_from_the_time(b: Browser, services: Services) -> None:  # noqa: F811
    turn_on(b, Phone(FCM), as_=OTHER, kinds=["invitations"])
    b.enter(MANAGER)
    pid = b.portfolio()
    for email in (OTHER, "nobody@example.com"):
        b.invite(pid, email)
    assert services.addresses() == [FCM] and len(services.pauses) == 2
    assert all(0 < p <= notify.HOLD_SECONDS for p in services.pauses)


@pytest.mark.parametrize("broken", ["_record", "_accepted", "_in_background"])
def test_a_bug_never_fails_the_acceptance(
    b: Browser,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
) -> None:
    turn_on(b, Phone(APPLE), as_=MANAGER, kinds=["invitations"])
    b.invite(b.portfolio(), OTHER)

    def fail(*_: Any, **__: Any) -> Any:
        raise RuntimeError("invented")

    monkeypatch.setattr(notify, broken, fail)
    accept(b, OTHER)
    assert len(b.client.get("/api/portfolios").json()) == 1


# ---------------------------------------------------------------------------------------------
# A report is due

DUE = date(2026, 11, 10)  # October's
LATE = DUE + timedelta(days=1)


def account(
    b: Browser,  # noqa: F811
    portfolio_id: int,
    number: str,
    through: date | None = date(2026, 9, 30),
) -> int:
    """A monthly account with a report through this day."""
    with db_of(b.client).sessions() as s:
        a = Account(
            portfolio_id=portfolio_id,
            institution=Institution.OTSAR,
            external_account_no=number,
            display_name="Invented bank",
            account_kind=AccountKind.BANK_SECURITIES,
            cash_model=CashModel.OUTSIDE,
            base_currency="ILS",
        )
        s.add(a)
        s.flush()
        account_id = a.id
        s.commit()
    if through is not None:
        report(b, account_id, through)
    return account_id


def report(
    b: Browser,  # noqa: F811
    account_id: int,
    through: date,
    status: ImportStatus = ImportStatus.COMMITTED,
) -> int:
    with db_of(b.client).sessions() as s:
        imp = Import(
            portfolio_id=s.get_one(Account, account_id).portfolio_id,
            account_id=account_id,
            institution=Institution.OTSAR,
            report_kind=ReportKind.TRANSACTIONS,
            file_name="invented.xls",
            file_sha256=f"{account_id}-{through}",
            raw_path="invented",
            period_from=date(2026, 1, 1),
            period_to=through,
            imported_at=datetime(2026, 10, 1, tzinfo=UTC),
            status=status,
        )
        s.add(imp)
        s.commit()
        return imp.id


def join(b: Browser, email: str, portfolio_id: int, role: Role) -> None:  # noqa: F811
    with db_of(b.client).sessions() as s:
        user = s.scalars(select(User).where(User.email == email)).one()
        s.add(Membership(user_id=user.id, portfolio_id=portfolio_id, role=role))
        s.commit()


def test_a_due_report_is_told_to_the_managers_once(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    manager, second, viewer, stranger = (Phone(f"{FCM}-{n}") for n in range(4))
    with db_of(b.client).sessions() as s:
        s.add(AllowedPerson(email=VIEWER, created_at=LONG_AGO))
        s.commit()
    turn_on(b, stranger, kinds=["report_due"])  # an admin, with no part in the portfolio
    turn_on(b, viewer, as_=VIEWER, kinds=["report_due"])
    turn_on(b, second, as_=OTHER, kinds=["report_due"])
    turn_on(b, manager, as_=MANAGER, kinds=["report_due"])
    one, two = b.portfolio("One"), b.portfolio("Two")
    always_on(b)
    join(b, VIEWER, one, Role.VIEW)
    join(b, OTHER, one, Role.MANAGE)
    first = account(b, one, "1")
    account(b, one, "2")
    account(b, two, "3")

    clock.at(8, day=DUE)  # due today is not late
    morning()
    assert services.sent == []
    clock.at(7, 30, day=LATE)
    morning()
    assert services.sent == []
    clock.at(8, day=LATE)
    morning()
    # One each, for all of their accounts in all of their portfolios.
    expected = [(manager.address, "summary"), (second.address, "summary")]
    assert codes(services, manager, second) == expected
    morning()
    clock.at(8, day=LATE + timedelta(days=1))
    report(b, first, date(2026, 10, 12))  # part of the month: the same one is missing
    morning()
    assert services.sent == []

    report(b, first, date(2026, 10, 31))  # it came; the next is due in December
    clock.at(8, day=date(2026, 12, 11))
    morning()
    assert codes(services, manager, second) == expected


def test_a_tap_opens_the_portfolio_when_it_is_all_in_one(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    both, one_only = Phone(FCM), Phone(APPLE)
    turn_on(b, one_only, as_=OTHER, kinds=["report_due"])
    turn_on(b, both, as_=MANAGER, kinds=["report_due"])
    one, two = b.portfolio("One"), b.portfolio("Two")
    always_on(b)
    join(b, OTHER, one, Role.MANAGE)
    account(b, one, "1")
    account(b, one, "2")
    account(b, two, "3", through=date(2026, 10, 31))
    clock.at(8, day=LATE)
    morning()
    assert told(services, both, one_only) == [(FCM, "summary", one), (APPLE, "summary", one)]
    account(b, one, "4", through=date(2026, 10, 31))
    clock.at(8, day=date(2026, 12, 11))  # November's, in both
    morning()
    assert told(services, both, one_only) == [(FCM, "summary", None), (APPLE, "summary", one)]


def test_each_device_opens_the_portfolio_of_what_it_is_told(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    old, new = Phone(FCM), Phone(APPLE)
    turn_on(b, old, new, as_=MANAGER, kinds=["report_due", "invitations"])
    always_on(b)
    one, two = b.portfolio("One"), b.portfolio("Two")
    clock.at(22)
    b.invite(one, OTHER)
    accept(b, OTHER)
    b.enter(MANAGER)
    clock.at(23)
    b.invite(two, OTHER)
    accept(b, OTHER)
    with db_of(b.client).sessions() as s:  # turned on between the two
        device = s.scalars(select(PushDevice).where(PushDevice.address == APPLE)).one()
        device.invitations_since = clock.now - timedelta(minutes=30)
        s.commit()
    clock.at(8, day=TOMORROW + timedelta(days=1))
    morning()
    assert told(services, old, new) == [
        (FCM, "invitation_accepted", None),
        (APPLE, "invitation_accepted", two),
    ]


def test_the_demo_is_never_told_about(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    """Nobody is a member of the demo, so its overdue report tells nobody, an admin included."""
    boss, other = Phone(FCM), Phone(APPLE)
    turn_on(b, boss, kinds=["report_due"])
    turn_on(b, other, as_=OTHER, kinds=["report_due"])
    always_on(b)
    with db_of(b.client).sessions() as s:
        demo = Portfolio(name="Demo", is_demo=True)
        s.add(demo)
        s.commit()
        demo_id = demo.id
    account(b, demo_id, "1")
    own = b.portfolio()  # of the person who turned it on last: told about, once
    clock.at(8, day=LATE)
    morning()
    assert services.sent == []
    account(b, own, "2")
    morning()
    assert codes(services, other) == [(APPLE, "summary")]


def test_what_isnt_told_as_due(b: Browser, services: Services, clock: Clock) -> None:  # noqa: F811
    phone = Phone(FCM)
    turn_on(b, phone, as_=MANAGER, kinds=["report_due"])
    always_on(b)
    pid = b.portfolio()
    account(b, pid, "no data", through=None)
    account(b, pid, "up to date", through=date(2026, 10, 31))
    account(b, pid, "old files just added", through=date(2025, 3, 31))
    held = account(b, pid, "held")
    waiting = report(b, held, date(2026, 10, 31), ImportStatus.STAGED)
    with db_of(b.client).sessions() as s:
        row = StagedTransaction(
            import_id=waiting,
            raw_action="פעולה מומצאת",
            type=TransactionType.UNKNOWN,
            fingerprint="invented",
            value_date=date(2026, 10, 5),
            currency="ILS",
            amount_ccy=Decimal(0),
            raw_json={},
        )
        s.add(row)
        s.commit()
    clock.at(8, day=LATE)
    morning()
    assert services.sent == []
    with db_of(b.client).sessions() as s:  # thrown away: now it is missing
        s.get_one(Import, waiting).status = ImportStatus.DISCARDED
        s.commit()
    morning()
    assert codes(services, phone) == [(FCM, "summary")]


@pytest.mark.parametrize(
    ("on", "told"),
    [
        (datetime.combine(DUE, time(23, 59), notify.LOCAL_TZ), True),
        (datetime.combine(LATE, time(0, 1), notify.LOCAL_TZ), False),
    ],
)
def test_only_what_became_late_after_the_switch(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
    on: datetime,
    told: bool,
) -> None:
    turn_on(b, Phone(FCM), as_=MANAGER, kinds=["report_due"])
    account(b, b.portfolio(), "1")
    with db_of(b.client).sessions() as s:
        s.scalars(select(PushDevice)).one().report_due_since = on.astimezone(UTC)
        s.commit()
    for day in (LATE, LATE + timedelta(days=1)):
        clock.at(8, day=day)
        morning()
    assert len(services.sent) == int(told)


def test_someone_no_longer_allowed_to_sign_in_gets_nothing(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turn_on(b, Phone(FCM), as_=MANAGER, kinds=["report_due"])
    always_on(b)
    account(b, b.portfolio(), "1")
    clock.at(8, day=LATE)
    monkeypatch.setenv("TIK_ALLOWED_EMAILS", OTHER)  # as after an apply
    morning()
    assert services.sent == []


def test_a_missed_morning_and_a_failed_one_are_made_up_for(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    phone = Phone(FCM)
    turn_on(b, phone, as_=MANAGER, kinds=["report_due"])
    always_on(b)
    account(b, b.portfolio(), "1")
    services.answers = {FCM: 503}
    clock.at(8, day=LATE + timedelta(days=1))
    morning()
    assert codes(services, phone) == [(FCM, "summary")]
    services.answers = {}
    clock.at(8, day=LATE + timedelta(days=2))
    morning()
    assert codes(services, phone) == [(FCM, "summary")]
    morning()
    assert services.sent == []


def test_a_portfolio_that_cant_be_checked_doesnt_stop_the_others(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turn_on(b, Phone(FCM), as_=MANAGER, kinds=["report_due"])
    always_on(b)
    bad, good = b.portfolio("Bad"), b.portfolio("Good")
    account(b, good, "1")
    real = notify.portfolio_health

    def health(session: Any, portfolio_id: int) -> Any:
        if portfolio_id == bad:
            raise RuntimeError("invented")
        return real(session, portfolio_id)

    monkeypatch.setattr(notify, "portfolio_health", health)
    clock.at(8, day=LATE)
    assert main(["job", "scheduled-notifications"]) == 1  # tik's own error: the alert says so
    assert services.addresses() == [FCM]


def test_one_persons_error_doesnt_stop_the_others(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = Phone(FCM), Phone(APPLE)
    turn_on(b, first, as_=OTHER, kinds=["report_due"])
    gone = account(b, b.portfolio("One"), "1")
    turn_on(b, second, as_=MANAGER, kinds=["report_due"])
    account(b, b.portfolio("Two"), "2")
    always_on(b)
    real = notify._waiting

    def deleted_meanwhile(*args: Any) -> Any:
        found = real(*args)
        with db_of(b.client).sessions() as s:
            s.delete(s.scalars(select(Import).where(Import.account_id == gone)).one())
            s.flush()
            s.delete(s.get_one(Account, gone))
            s.commit()
        return found

    monkeypatch.setattr(notify, "_waiting", deleted_meanwhile)
    clock.at(8, day=LATE)
    assert main(["job", "scheduled-notifications"]) == 1
    assert codes(services, first, second) == [(APPLE, "summary")]


def test_one_invitations_error_doesnt_stop_the_others(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    theirs, mine = Phone(FCM), Phone(APPLE)
    turn_on(b, theirs, as_=OTHER, kinds=["invitations"])
    turn_on(b, mine, as_=MANAGER, kinds=["invitations"])
    clock.at(23)
    b.invite(b.portfolio("One"), OTHER)
    accept(b, OTHER)
    b.enter(MANAGER)
    b.invite(b.portfolio("Two"), OTHER)
    clock.at(8, day=TOMORROW + timedelta(days=1))
    real = notify._tell_one

    def fail(*args: Any) -> bool:
        if args[4] == notify.INVITED:
            raise RuntimeError("invented")
        return real(*args)

    with monkeypatch.context() as m:
        m.setattr(notify, "_tell_one", fail)
        assert main(["job", "scheduled-notifications"]) == 1
    assert codes(services, mine) == [(APPLE, "invitation_accepted")]
    monkeypatch.setenv("TIK_ALLOWED_EMAILS", MANAGER)  # the other may no longer sign in
    morning()
    assert services.sent == []


def test_a_record_of_it_doesnt_keep_the_account(b: Browser, clock: Clock) -> None:  # noqa: F811
    turn_on(b, Phone(FCM), as_=MANAGER, kinds=["report_due"])
    always_on(b)
    account_id = account(b, b.portfolio(), "1")
    clock.at(8, day=LATE)
    morning()
    with db_of(b.client).sessions() as s:
        assert len(s.scalars(select(Notification)).all()) == 1
        s.delete(s.scalars(select(Import)).one())
        s.flush()
        s.delete(s.get_one(Account, account_id))
        s.commit()
        assert s.scalars(select(Notification)).all() == []


# ---------------------------------------------------------------------------------------------
# Automatic updates keep failing

PARTIAL = {"results": [{"code": "fx_new"}, {"code": "prices_failed"}]}
NOTHING = {"results": [{"code": "fx_failed"}, {"code": "prices_failed"}]}


def refreshed(
    d: Database,
    day: date,
    status: JobStatus = JobStatus.FAILED,
    result: dict[str, Any] | None = None,
) -> None:
    at = datetime.combine(day, time(7), notify.LOCAL_TZ).astimezone(UTC)
    with d.sessions() as s:
        s.add(
            Job(
                kind=JobKind.MARKETDATA_REFRESH,
                status=status,
                created_at=at,
                started_at=at,
                result_json=result,
            )
        )
        s.commit()


def test_three_failed_days_are_told_to_admins_once(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    admin, manager = Phone(FCM), Phone(APPLE)
    turn_on(b, manager, as_=MANAGER, kinds=["report_due", "invitations"])
    turn_on(b, admin, kinds=["updates_failing"])
    always_on(b)
    with db_of(b.client).sessions() as s:  # once an admin, with the switch still on
        theirs = s.scalars(select(PushDevice).where(PushDevice.address == APPLE)).one()
        theirs.updates_failing_since = LONG_AGO
        s.commit()
    d, first = db_of(b.client), date(2026, 11, 1)
    told = []
    days: list[tuple[JobStatus, dict[str, Any] | None]] = [
        (JobStatus.SUCCEEDED, {"results": []}),
        (JobStatus.FAILED, {"code": "refresh_broke"}),
        (JobStatus.FAILED, NOTHING),
        (JobStatus.FAILED, PARTIAL),  # some sources answered: it worked
        (JobStatus.FAILED, NOTHING),
        (JobStatus.FAILED, None),  # interrupted
        (JobStatus.RUNNING, None),  # died without a word: the third day
        (JobStatus.FAILED, NOTHING),
        (JobStatus.SUCCEEDED, {"results": []}),
        (JobStatus.FAILED, NOTHING),
        (JobStatus.FAILED, NOTHING),
        (JobStatus.FAILED, NOTHING),
    ]
    for n, (status, result) in enumerate(days):
        day = first + timedelta(days=n)
        refreshed(d, day, status, result)
        clock.at(8, day=day)
        morning()
        morning()
        if codes(services, admin, manager) == [(FCM, "updates_failing")]:
            told.append(n)
    assert told == [6, 11]


def test_failures_on_one_day_count_once_and_a_running_one_not_yet(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    phone = Phone(FCM)
    turn_on(b, phone, kinds=["updates_failing"])
    always_on(b)
    d, day = db_of(b.client), date(2026, 11, 1)
    for _ in range(4):
        refreshed(d, day)
    refreshed(d, day + timedelta(days=1))
    refreshed(d, day + timedelta(days=2), JobStatus.RUNNING)
    monkeypatch.setattr("tik.api.routes.marketdata.is_live", lambda _job: True)
    clock.at(8, day=day + timedelta(days=2))
    morning()
    assert services.sent == []
    monkeypatch.setattr("tik.api.routes.marketdata.is_live", lambda _job: False)
    morning()
    assert codes(services, phone) == [(FCM, "updates_failing")]


def test_failures_from_before_the_switch_arent_told(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    turn_on(b, Phone(FCM), kinds=["updates_failing"])  # today, long after these
    for n in range(1, 4):
        refreshed(db_of(b.client), date(2026, 11, n))
    clock.at(8)
    morning()
    assert services.sent == []


def test_a_failed_refresh_doesnt_stop_the_due_check(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    phone = Phone(FCM)
    turn_on(b, phone, as_=MANAGER, kinds=["report_due"])
    always_on(b)
    account(b, b.portfolio(), "1")
    refreshed(db_of(b.client), LATE)
    clock.at(8, day=LATE)
    morning()
    assert codes(services, phone) == [(FCM, "summary")]


# ---------------------------------------------------------------------------------------------
# Each once, and the job


@pytest.mark.postgres
def test_two_runs_at_once_send_one(
    b: Browser,  # noqa: F811
    services: Services,  # noqa: F811
    clock: Clock,
) -> None:
    turn_on(b, Phone(FCM), as_=MANAGER, kinds=["report_due"])
    always_on(b)
    pid = b.portfolio()
    for number in "123":
        account(b, pid, number)
    clock.at(8, day=LATE)
    with ThreadPoolExecutor(4) as pool:
        runs = [pool.submit(notify.morning, db_of(b.client), get_settings()) for _ in range(4)]
        assert sorted(r.result() for r in runs) == [(0, True)] * 3 + [(1, True)]
    assert services.addresses() == [FCM]


@pytest.mark.postgres
def test_an_event_is_recorded_as_sent_once(b: Browser) -> None:  # noqa: F811
    b.enter(MANAGER)
    with db_of(b.client).sessions() as s:
        user = s.scalars(select(User).where(User.email == MANAGER)).one()
        event = notify.Event(user.id, notify.INVITED, "1", LONG_AGO)
        assert notify._record(s, event, None)  # waits for the morning
        assert notify._record(s, event, datetime.now(UTC))
        assert not notify._record(s, event, datetime.now(UTC))
        assert not notify._record(s, event, None)  # and is never taken back


def test_without_a_key_the_job_does_nothing(
    b: Browser,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TIK_PUSH_KEY", "")
    morning()
    assert "sends no notifications" in capsys.readouterr().out
    assert notify.morning(db_of(b.client), get_settings()) == (0, True)


def test_every_code_has_a_kind() -> None:
    assert {*notify.KIND.values(), *notify.SUMMARY_KIND.values()} == set(push.SINCE)
