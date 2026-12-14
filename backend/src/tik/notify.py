"""Who is told what on their devices, and when (old#357, old#360;
docs/plan/13-storage-backup-and-hosting-readiness.md, "Notifications on a device"); `tik.push`
sends it.

- Someone waits for an admin's approval (`tik.people`): the admins, at once.
- Someone is invited to a portfolio: they, if they may sign in already. Someone accepted: whoever
  invited them, while they manage the portfolio. At once in the day, otherwise in the morning.
- Something new waits for them in a portfolio they manage: a report is due
  (`tik.reconcile.freshness`), a question or a file (`tik.waiting`). In the morning, one summary
  with how many things wait, not one for each.
- The daily refresh failed three days in a row: the admins, in the morning, once until it works.

Only those who turned the kind on before it happened, and may sign in now. Each event is told a
person once (`Notification`), except that one no push service took is tried again the next morning.
The pages in the app are the reliable way: nothing here raises to the request behind it."""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock
from functools import partial

from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from tik import people, push, waiting
from tik.config import AuthConfig, Settings
from tik.db.enums import JobKind, JobStatus, NotificationKind, Role
from tik.db.models import Invitation, Job, Membership, Notification, PushDevice, User
from tik.db.session import Database
from tik.importers.kraken import LOCAL_TZ
from tik.ingest.staging import waiting_imports
from tik.reconcile.freshness import account_freshness
from tik.reconcile.health import portfolio_health
from tik.waiting import Waiting

log = logging.getLogger(__name__)

# What is sent, each with its words in frontend/public/sw.js.
APPROVAL_WAITING = "approval_waiting"
SUMMARY = "summary"
UPDATES_FAILING = "updates_failing"
INVITED = "invited"
INVITATION_ACCEPTED = "invitation_accepted"
KIND = {
    UPDATES_FAILING: NotificationKind.UPDATES_FAILING,
    INVITED: NotificationKind.INVITATIONS,
    INVITATION_ACCEPTED: NotificationKind.INVITATIONS,
}
# What the summary counts, each recorded as told by its own code.
REPORT_DUE = "report_due"
SUMMARY_KIND = {
    REPORT_DUE: NotificationKind.REPORT_DUE,
    waiting.QUESTION: NotificationKind.QUESTIONS,
    waiting.FILE: NotificationKind.FILES_WAITING,
}

FIRST_HOUR, LAST_HOUR = 8, 21  # sent from 08:00 until 21:00, Israel time
FAILING_DAYS = 3
# How long after it happened something is still told: past it, it is no news (old files that were
# just added, a portfolio just joined, whose reports were due long ago).
STILL_NEWS = timedelta(days=7)
HOLD_SECONDS = 2.0  # see `after_invitation`
SEND_SECONDS = 1.0  # what sending gets at least, after an invitation that waited for a lock


@dataclass(frozen=True)
class Event:
    user_id: int
    code: str
    key: str  # what it is about, within the code: told once
    at: datetime  # when it happened: only a switch that was on by then counts
    portfolio_id: int | None = None
    account_id: int | None = None


# Runs one of the morning's checks: one that breaks finds nothing, and fails the job.
type Check = Callable[[Callable[[Session], list[Waiting]]], list[Waiting]]


def _now() -> datetime:
    return datetime.now(UTC)


def _daytime(now: datetime) -> bool:
    return FIRST_HOUR <= now.astimezone(LOCAL_TZ).hour < LAST_HOUR


# ---------------------------------------------------------------------------------------------
# Telling each once


def _record(session: Session, event: Event, sent_at: datetime | None) -> bool:
    """Record the event as sent (or as waiting, with no time); False when it was sent already. One
    statement, so of two runs at once only one sends it."""
    postgres = session.get_bind().dialect.name == "postgresql"
    row = (postgresql_insert if postgres else sqlite_insert)(Notification).values(
        user_id=event.user_id,
        code=event.code,
        key=event.key,
        portfolio_id=event.portfolio_id,
        account_id=event.account_id,
        created_at=event.at,
        sent_at=sent_at,
    )
    done = session.execute(
        row.on_conflict_do_update(
            index_elements=["user_id", "code", "key"],
            set_={"sent_at": sent_at},
            where=Notification.sent_at.is_(None),
        ).returning(Notification.id)
    )
    return done.scalar_one_or_none() is not None


def _tell(
    db: Database,
    key: ec.EllipticCurvePrivateKey,
    auth: AuthConfig,
    events: Iterable[Event],
    now: datetime,
) -> tuple[int, bool]:
    """Send the events that weren't sent yet, as one notification per person and code. How many
    notifications were taken, and whether none broke: one that does (its account was just deleted,
    say) doesn't stop the others."""
    groups: dict[tuple[int, str], list[Event]] = defaultdict(list)
    for event in events:
        groups[event.user_id, event.code].append(event)
    sent, ok = 0, True
    for (user_id, code), mine in sorted(groups.items()):
        try:
            sent += _tell_one(db, key, auth, user_id, code, mine, now)
        except Exception as e:  # never its message: it may carry a row's values
            log.error("couldn't send a notification (%s): %s", code, type(e).__name__)
            ok = False
    return sent, ok


def _portfolio(code: str, events: list[Event]) -> int | None:
    """The portfolio a tap opens: the one all the events are in (but for questions asked in any).
    None for an invitation, whose portfolio the person can't open yet."""
    if code == INVITED:
        return None
    ids = {e.portfolio_id for e in events} - {None}
    return ids.pop() if len(ids) == 1 else None


def _reader(session: Session, auth: AuthConfig, user_id: int) -> User | None:
    """The person, if they may sign in now."""
    user = session.get(User, user_id)
    if user is None or user.is_local or not people.is_allowed(session, auth, user.email):
        return None
    return user


def _untell(db: Database, events: list[Event]) -> None:
    """No push service took them: for the next morning."""
    if not events:
        return
    with db.sessions() as session:
        for e in events:
            session.execute(
                update(Notification)
                .where(
                    Notification.user_id == e.user_id,
                    Notification.code == e.code,
                    Notification.key == e.key,
                )
                .values(sent_at=None)
            )
        session.commit()


def _tell_one(
    db: Database,
    key: ec.EllipticCurvePrivateKey,
    auth: AuthConfig,
    user_id: int,
    code: str,
    events: list[Event],
    now: datetime,
) -> bool:
    """One notification, to the person's devices where the kind was on when the events happened.
    Whether it was sent and taken.

    It is recorded as sent before it is, and no longer when no push service took it. So one cut off
    in between (the instance stopped) isn't tried again: told at most once, never twice."""
    with db.sessions() as session:
        user = _reader(session, auth, user_id)
        if user is None:
            return False
        since = push.SINCE[KIND[code]]
        found = session.execute(
            select(PushDevice, since).where(PushDevice.user_id == user_id).order_by(PushDevice.id)
        )
        rows = [(d, on) for d, on in found if on is not None]
        # Always in the same order, so two runs never wait for each other.
        new = [
            e
            for e in sorted(events, key=lambda e: e.key)
            if any(on < e.at for _, on in rows) and _record(session, e, now)
        ]
        devices = []
        for d, on in rows:
            if mine := [e for e in new if on < e.at]:
                about = _portfolio(code, mine)
                devices.append(push.Device(d.address, d.p256dh, d.auth, user.locale, about))
        session.commit()
    if not new:
        return False
    if push.deliver(db, key, auth, devices, code):
        return True
    _untell(db, new)
    return False


# ---------------------------------------------------------------------------------------------
# Invitations, and who waits for approval


def _invitation_key(invitation: Invitation) -> str:
    """The invitation, not its id alone (SQLite gives a deleted one's to the next). A changed role
    is the same invitation; one sent again after it was cancelled or declined is another."""
    return f"{invitation.portfolio_id}:{invitation.created_at.isoformat()}"


def _invited(
    session: Session, now: datetime, *, only: tuple[int, str] | None = None
) -> list[Event]:
    """The invitations waiting for an answer, of people who have a user (`only`: the one to this
    portfolio, of this email)."""
    query = (
        select(Invitation, User.id)
        .join(User, User.email == Invitation.email)
        .where(Invitation.created_at > now - STILL_NEWS)
    )
    if only is not None:
        query = query.where(Invitation.portfolio_id == only[0], Invitation.email == only[1])
    return [
        Event(user_id, INVITED, _invitation_key(i), i.created_at, portfolio_id=i.portfolio_id)
        for i, user_id in session.execute(query)
    ]


def _admin_devices(session: Session, auth: AuthConfig) -> list[push.Device]:
    """The devices that are told of approvals, of whoever is an admin now by the operator's
    settings."""
    rows = session.execute(
        select(PushDevice.address, PushDevice.p256dh, PushDevice.auth, User.locale)
        .join(User, User.id == PushDevice.user_id)
        .where(
            User.email.in_(auth.admin_emails),
            User.is_local.is_(False),
            PushDevice.approvals.is_(True),
        )
        .order_by(PushDevice.id)
    )
    return [push.Device(*row) for row in rows]


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _in_background(send: Callable[[], object], until: float) -> None:
    """Run it in a thread, waiting for it at most until then. It is sent during the request because
    Cloud Run all but stops the CPU once the answer is out."""

    def run() -> None:
        try:
            send()
        except Exception as e:
            log.warning("couldn't send notifications: %s", type(e).__name__)

    sending = threading.Thread(target=run, name="push", daemon=True)
    sending.start()
    sending.join(max(0.0, until - time.monotonic()))


def after_invitation(
    db: Database,
    settings: Settings,
    *,
    portfolio_id: int,
    email: str,
    waiting: bool,
    started: float,
) -> None:
    """After an email was invited: tell the admins when it now waits for approval (`waiting`), or
    the person, if they may sign in. At night the person is told in the morning. Never raises.

    The request, which began at `started` (`time.monotonic`), takes the same time in every case
    (only while anyone's device is on), so how long inviting takes tells the inviter nothing about
    the email."""
    try:
        key = push.private_key(settings)
        if key is None or db.read_only:
            return
        with db.sessions() as session:
            if session.scalar(select(PushDevice.id).limit(1)) is None:
                return
        until = max(started + HOLD_SECONDS, time.monotonic() + SEND_SECONDS)

        def send() -> None:
            now = _now()
            with db.sessions() as session:
                admins = _admin_devices(session, settings.auth) if waiting else []
                invited = _invited(session, now, only=(portfolio_id, email.strip().lower()))
            if admins:
                push.deliver(db, key, settings.auth, admins, APPROVAL_WAITING)
            if _daytime(now):
                _tell(db, key, settings.auth, invited, now)

        _in_background(send, until)
        _pause(max(0.0, until - time.monotonic()))
    except Exception as e:
        log.warning("couldn't send notifications: %s", type(e).__name__)


def accepted(invitation: Invitation) -> Event | None:
    """What to tell about an invitation that is about to be accepted, and so deleted."""
    if invitation.invited_by is None:
        return None
    return Event(
        invitation.invited_by,
        INVITATION_ACCEPTED,
        _invitation_key(invitation),
        _now(),
        portfolio_id=invitation.portfolio_id,
    )


def after_acceptance(db: Database, settings: Settings, event: Event) -> None:
    """After an invitation was accepted: tell whoever sent it, or keep it for the morning. Never
    raises."""
    try:
        key = push.private_key(settings)
        if key is None or db.read_only:
            return
        with db.sessions() as session:
            on = select(PushDevice.id).where(
                PushDevice.user_id == event.user_id, PushDevice.invitations_since.is_not(None)
            )
            if session.scalar(on.limit(1)) is None:
                return
            _record(session, event, None)
            session.commit()

        def send() -> None:
            now = _now()
            if _daytime(now):
                with db.sessions() as session:
                    events = _accepted(session, now, only=event)
                _tell(db, key, settings.auth, events, now)

        _in_background(send, time.monotonic() + HOLD_SECONDS)
    except Exception as e:
        log.warning("couldn't send notifications: %s", type(e).__name__)


def _accepted(session: Session, now: datetime, *, only: Event | None = None) -> list[Event]:
    """The accepted invitations not told yet, whose sender still manages the portfolio."""
    query = (
        select(Notification)
        .join(
            Membership,
            (Membership.user_id == Notification.user_id)
            & (Membership.portfolio_id == Notification.portfolio_id),
        )
        .where(
            Membership.role == Role.MANAGE,
            Notification.code == INVITATION_ACCEPTED,
            Notification.sent_at.is_(None),
            Notification.created_at > now - STILL_NEWS,
        )
    )
    if only is not None:
        query = query.where(Notification.user_id == only.user_id, Notification.key == only.key)
    return [
        Event(n.user_id, n.code, n.key, n.created_at, portfolio_id=n.portfolio_id)
        for n in session.scalars(query)
    ]


# ---------------------------------------------------------------------------------------------
# The morning's summary: what waits for a person


def _due(session: Session, portfolio_id: int, now: datetime) -> list[Waiting]:
    """The portfolio's accounts whose next report is past its due day: once per missing period. Not
    one with a file that waits for an answer, which is counted as that, nor one with no data at all,
    which has no due day. It happened when the due day ended."""
    today = now.astimezone(LOCAL_TZ).date()
    held = waiting_imports(session, portfolio_id)
    found = []
    for health in portfolio_health(session, portfolio_id):
        f = account_freshness(health, today)
        account_id = health.account.id
        if not f.stale or f.due_by is None or held.get(account_id):
            continue
        late = datetime.combine(f.due_by + timedelta(days=1), clock(), LOCAL_TZ).astimezone(UTC)
        key = f"{account_id}:{f.due_through}"
        found.append(Waiting(REPORT_DUE, key, late, portfolio_id, account_id))
    return found


def _admins(session: Session, auth: AuthConfig) -> set[int]:
    """Who is an admin now by the operator's settings."""
    return set(session.scalars(select(User.id).where(User.email.in_(auth.admin_emails))))


def _managed(session: Session, user_ids: Iterable[int]) -> dict[int, list[int]]:
    """The portfolios these people manage, each with which of them do."""
    out: dict[int, list[int]] = defaultdict(list)
    for portfolio_id, user_id in session.execute(
        select(Membership.portfolio_id, Membership.user_id)
        .where(Membership.role == Role.MANAGE, Membership.user_id.in_(user_ids))
        .order_by(Membership.portfolio_id, Membership.user_id)
    ):
        out[portfolio_id].append(user_id)
    return out


def _admin_anywhere(session: Session, user_ids: Iterable[int]) -> set[int]:
    """Of these admins, those with a portfolio to open: the questions only an admin answers are on
    its Data, whatever their role there."""
    return set(session.scalars(select(Membership.user_id).where(Membership.user_id.in_(user_ids))))


def _waiting(
    db: Database, settings: Settings, now: datetime, check: Check
) -> dict[int, list[Waiting]]:
    """What waits for each person with a switch of the summary on, of the kinds they have on
    anywhere. A check that breaks leaves out only what it looks for."""
    wants: dict[int, set[NotificationKind]] = defaultdict(set)
    with db.sessions() as session:
        for device in session.scalars(select(PushDevice)):
            on = {k for k in SUMMARY_KIND.values() if getattr(device, push.SINCE[k].key)}
            if on:
                wants[device.user_id] |= on
        managed = _managed(session, wants)
        admins = _admins(session, settings.auth)
        asked = {u for u in admins if NotificationKind.QUESTIONS in wants.get(u, ())}
        asked = _admin_anywhere(session, asked)
    found: dict[int, list[Waiting]] = defaultdict(list)

    def add(user_ids: Iterable[int], items: list[Waiting]) -> None:
        for user_id in user_ids:
            found[user_id] += items

    for portfolio_id, managers in managed.items():
        kinds = set().union(*(wants[u] for u in managers))
        if NotificationKind.REPORT_DUE in kinds:
            add(managers, check(partial(_due, portfolio_id=portfolio_id, now=now)))
        if kinds - {NotificationKind.REPORT_DUE}:
            add(managers, check(partial(waiting.files, portfolio_id=portfolio_id, now=now)))
        if NotificationKind.QUESTIONS in kinds:
            look = partial(waiting.questions, settings=settings, portfolio_id=portfolio_id)
            add(managers, check(look))
    if asked:
        add(asked, check(waiting.admin_questions))
    for user_id in sorted(asked):
        theirs = [p for p, managers in managed.items() if user_id in managers]
        add([user_id], check(partial(waiting.admin_kinds, portfolio_ids=theirs)))
    return found


def _summarise(
    db: Database,
    key: ec.EllipticCurvePrivateKey,
    auth: AuthConfig,
    user_id: int,
    items: list[Waiting],
    now: datetime,
) -> bool:
    """One notification with how many things wait, to each of the person's devices with something
    new for its switches: it happened after the switch was turned on, in the last days, and wasn't
    told yet. It counts everything that waits for that device's switches, as Data does, not only
    what is new. Whether it was sent and taken."""
    with db.sessions() as session:
        user = _reader(session, auth, user_id)
        if user is None:
            return False
        # A question has no time of its own: it is as old as when it was first seen.
        seen = {
            n.key: n.created_at
            for n in session.scalars(
                select(Notification).where(
                    Notification.user_id == user_id, Notification.code == waiting.QUESTION
                )
            )
        }
        events = [_event(user_id, w, w.at or seen.get(w.key, now)) for w in items]
        events.sort(key=lambda e: (e.code, e.key))  # so two runs never wait for each other
        told: list[tuple[push.Device, list[Event]]] = []
        recorded: dict[Event, bool] = {}
        rows = select(PushDevice).where(PushDevice.user_id == user_id).order_by(PushDevice.id)
        devices = [
            (d, {c: getattr(d, push.SINCE[k].key) for c, k in SUMMARY_KIND.items()})
            for d in session.scalars(rows)
        ]
        for e in events:
            if e.at > now - STILL_NEWS and any(
                on[e.code] and on[e.code] < e.at for _, on in devices
            ):
                recorded[e] = _record(session, e, now)
        for d, on in devices:
            mine = [e for e in events if on[e.code]]
            if new := [e for e in mine if recorded.get(e) and on[e.code] < e.at]:
                about = _portfolio(SUMMARY, mine)
                device = push.Device(
                    d.address, d.p256dh, d.auth, user.locale, about, count=len(mine)
                )
                told.append((device, new))
        session.commit()
    if not told:
        return False
    taken = push.deliver(db, key, auth, [device for device, _ in told], SUMMARY)
    # What reached none of the devices it was for is told again the next morning.
    reached = {e for device, new in told if device.address in taken for e in new}
    _untell(db, [e for e, sent in recorded.items() if sent and e not in reached])
    return bool(taken)


def _event(user_id: int, w: Waiting, at: datetime) -> Event:
    return Event(user_id, w.code, w.key, at, portfolio_id=w.portfolio_id, account_id=w.account_id)


def _known(
    db: Database, settings: Settings, user_id: int, at: datetime, sent_at: datetime | None,
    portfolio_id: int | None = None,
) -> None:  # fmt: skip
    """Record the questions that are open now (in one portfolio: its own) as first seen then. A
    check that breaks leaves out only what it looks for."""
    with db.sessions() as session:
        portfolios = _managed(session, [user_id]) if portfolio_id is None else [portfolio_id]
        is_admin = user_id in _admins(session, settings.auth)
    checks: list[Callable[[Session], list[Waiting]]] = [
        partial(waiting.questions, settings=settings, portfolio_id=p) for p in portfolios
    ]
    if is_admin and portfolio_id is None:
        checks.append(waiting.admin_questions)
    if is_admin:  # asked only in the portfolios that hold the security
        checks.append(partial(waiting.admin_kinds, portfolio_ids=list(portfolios)))
    found: list[Waiting] = []
    for check in checks:
        try:
            with db.sessions() as session:
                found += check(session)
        except Exception as e:
            log.warning("couldn't note a portfolio's open questions: %s", type(e).__name__)
    with db.sessions() as session:
        for w in sorted(found, key=lambda w: w.key):
            _record(session, _event(user_id, w, at), sent_at)
        session.commit()


def questions_turned_on(db: Database, settings: Settings, user_id: int, address: str) -> None:
    """After "Questions for you" was turned on on a device: the questions open by then aren't news
    to it, though they may be to another of the person's devices. Never raises."""
    try:
        with db.sessions() as session:
            since = session.scalar(
                select(PushDevice.questions_since).where(
                    PushDevice.user_id == user_id, PushDevice.address == address
                )
            )
        if since is not None:
            _known(db, settings, user_id, since, None)
    except Exception as e:
        log.warning("couldn't note the open questions: %s", type(e).__name__)


def became_manager(db: Database, settings: Settings, user_id: int, portfolio_id: int) -> None:
    """After someone began to manage a portfolio that was there before: its open questions aren't
    news. Never raises."""
    try:
        with db.sessions() as session:
            on = select(PushDevice.id).where(
                PushDevice.user_id == user_id, PushDevice.questions_since.is_not(None)
            )
            if session.scalar(on.limit(1)) is None:
                return
        now = _now()
        _known(db, settings, user_id, now, now, portfolio_id)
    except Exception as e:
        log.warning("couldn't note the open questions: %s", type(e).__name__)


# ---------------------------------------------------------------------------------------------
# The morning's checks


def _refresh_worked(job: Job) -> bool:
    """Whether a finished refresh updated anything: one where only some sources failed did (it is on
    Data, and a security no source knows any more would otherwise count as failing for ever)."""
    from tik.api.routes import marketdata  # it imports the API, which imports this module

    return job.status is JobStatus.SUCCEEDED or (
        marketdata.reported(job) and marketdata.refresh_code(job) == marketdata.REFRESH_PARTIAL
    )


def _failing(session: Session, auth: AuthConfig) -> list[Event]:
    """For each admin, the refreshes since the last that worked, once they failed on three days. A
    day with several counts once; one still running isn't judged yet."""
    from tik.api.routes.marketdata import is_live

    failed: list[Job] = []
    jobs = select(Job).where(Job.kind == JobKind.MARKETDATA_REFRESH).order_by(Job.id.desc())
    with session.scalars(jobs.execution_options(yield_per=10)) as latest:
        for job in latest:
            if job.status in (JobStatus.PENDING, JobStatus.RUNNING):
                if is_live(job):
                    continue
            elif _refresh_worked(job):
                break
            failed.append(job)
    failed.reverse()
    days: dict[date, datetime] = {}  # each day's first
    for job in failed:
        days.setdefault(job.created_at.astimezone(LOCAL_TZ).date(), job.created_at)
    if len(days) < FAILING_DAYS:
        return []
    since = list(days.values())[FAILING_DAYS - 1]
    admins = _admins(session, auth)
    return [Event(user_id, UPDATES_FAILING, str(failed[0].id), since) for user_id in admins]


def morning(db: Database, settings: Settings) -> tuple[int, bool]:
    """Everything that is told in the morning (`tik job scheduled-notifications`, 08:00): how many
    notifications were sent, and whether nothing broke. A check that does doesn't stop the others.
    Outside the day's hours it does nothing."""
    key, now = push.private_key(settings), _now()
    if key is None or db.read_only or not _daytime(now):
        return 0, True
    ok = True

    def run[T](check: Callable[[Session], list[T]]) -> list[T]:
        nonlocal ok
        try:
            with db.sessions() as session:
                return check(session)
        except Exception:
            log.exception("a check for notifications failed")
            ok = False
            return []

    waits = _waiting(db, settings, now, run)
    found = run(lambda s: _failing(s, settings.auth))
    found += run(lambda s: _invited(s, now))
    found += run(lambda s: _accepted(s, now))
    sent, told = _tell(db, key, settings.auth, found, now)
    for user_id, items in sorted(waits.items()):
        try:
            sent += _summarise(db, key, settings.auth, user_id, items, now)
        except Exception as e:  # as in `_tell`
            log.error("couldn't send a notification (%s): %s", SUMMARY, type(e).__name__)
            ok = False
    return sent, ok and told
