"""Suggested changes to a security's shared facts (#308; docs/plan/21, "Suggestions for shared
security data"): anyone who manages a portfolio that holds the security sends a value with a link
to where it is stated, and an admin accepts or declines it. No number changes before that.

Two sides are kept apart. An admin's question is about the value: it never says who sent it, how
many did, from which portfolio or why. A sender is shown only what they sent, and nothing in it may
tell them that somebody else suggested the same: a decline shows at a random time, the count of
their open ones includes it until then, and what happens to others' later links doesn't reach
them. They may take back what they are shown as waiting (#510), with the same answer whatever the
admin did and whoever else sent it: their part goes, and the question stays while somebody else's
is there.

A suggestion is open while it waits, a portfolio it was sent from holds the security, and accepting
it would still change something. The last two are read when asked, so learning the fact another
way ends it with nothing to clean up."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from urllib.parse import urlsplit

from sqlalchemy import ColumnElement, exists, or_, select
from sqlalchemy.orm import Session

from tik import shared_facts
from tik.access import is_invented
from tik.connector.clients import DocumentError, check_link
from tik.db.enums import ClaimField, PriceUnit, SecurityKind, SuggestionField, SuggestionStatus
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Portfolio,
    Price,
    Security,
    SecurityClaim,
    SecuritySuggestion,
    SecuritySuggestionLink,
    SecuritySuggestionSender,
    Transaction,
)
from tik.ingest import claims
from tik.marketdata.refresh import first_needed_days
from tik.shared_facts import Fact, FactError, Today
from tik.text import normalize_text

MOST_OPEN = 20  # for each person, in all their portfolios
REASON = 500  # characters: the column's
SHOWN_AFTER = timedelta(hours=24)  # a decline, at a random time in the day after these

Suggestion, Link, Sender = (
    SecuritySuggestion,
    SecuritySuggestionLink,
    SecuritySuggestionSender,
)


class Seen(StrEnum):
    """Where it stands for the one who sent it."""

    WAITING = "waiting"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    ENDED = "ended"  # tik has the value from elsewhere, or their portfolio doesn't hold it now
    WITHDRAWN = "withdrawn"  # by them


class SuggestionClosedError(RuntimeError):
    """It isn't asked any more, or the answer can't be changed."""


class SuggestionChangedError(RuntimeError):
    """It isn't what the admin was shown."""


class NotTheirsError(RuntimeError):
    """The person (or this connection of theirs) sent no such suggestion from this portfolio."""


class NotWaitingError(RuntimeError):
    """Its sender was shown an answer, or that it ended, so it can't be taken back."""


def _held() -> ColumnElement[bool]:
    """That the portfolio a suggestion was sent from has rows of its security (and isn't the
    demo)."""
    return or_(
        *(
            exists()
            .where(
                model.security_id == Suggestion.security_id,
                model.account_id == Account.id,
                Account.portfolio_id == Sender.portfolio_id,
                Portfolio.id == Account.portfolio_id,
                ~is_invented(),
            )
            .correlate(Suggestion, Sender)
            for model in (Transaction, HoldingsSnapshot)
        )
    )


def _fact(s: SecuritySuggestion) -> Fact:
    return shared_facts.read(s.field, s.value)


# --- the one who sends --------------------------------------------------------------------------


@dataclass(frozen=True)
class Sent:
    """What a person sent, as they are shown it."""

    id: int  # the sender's own row: the suggestion's would say that it was there before
    security: Security
    field: SuggestionField
    fact: Fact
    url: str
    reason: str
    sent_at: datetime
    seen: Seen
    connection_id: int | None  # the assistant's that sent it


def sent_by(
    session: Session,
    user_id: int,
    now: datetime,
    *,
    portfolio_id: int | None = None,
    security_id: int | None = None,
    today: Today | None = None,
) -> list[Sent]:
    """A person's own suggestions, the latest first: all, or a portfolio's, or a security's."""
    today = today or Today(session)
    query = (
        select(Sender, Suggestion, Link, Security, _held())
        .join(Suggestion, Suggestion.id == Sender.suggestion_id)
        .join(Link, Link.id == Sender.link_id)
        .join(Security, Security.id == Suggestion.security_id)
        .where(Sender.user_id == user_id)
        .order_by(Sender.sent_at.desc(), Sender.id.desc())
    )
    if portfolio_id is not None:
        query = query.where(Sender.portfolio_id == portfolio_id)
    if security_id is not None:
        query = query.where(Suggestion.security_id == security_id)
    out = []
    for mine, s, link, security, held in session.execute(query):
        fact = _fact(s)
        if mine.withdrawn_at is not None:
            seen = Seen.WITHDRAWN
        elif mine.accepted_at is not None:
            seen = Seen.ACCEPTED
        elif link.declined_at is not None and mine.decline_shows_at <= now:
            seen = Seen.DECLINED
        elif not held or not today.changes(security, s.field, fact):
            seen = Seen.ENDED
        else:
            seen = Seen.WAITING
        out.append(Sent(
            mine.id, security, s.field, fact, link.url, mine.reason, mine.sent_at, seen,
            mine.connection_id,
        ))  # fmt: skip
    return out


def _shows_at(now: datetime) -> datetime:
    return now + SHOWN_AFTER + timedelta(seconds=secrets.randbelow(24 * 3600 + 1))


def send(
    session: Session,
    user_id: int,
    portfolio_id: int,
    security: Security,
    field: SuggestionField,
    value: str,
    url: str,
    reason: str,
    now: datetime,
    *,
    day: date | None = None,
    unit: PriceUnit | None = None,
    today: Today | None = None,
    connection_id: int | None = None,
    replaces: int | None = None,
) -> int:
    """Keep the suggestion; the id of the person's own row. FactError says why it can't be taken,
    in words that tell nothing of anybody else. `connection_id`: the assistant's that sends it.
    `replaces`: one to take back with it (as `withdraw`, with its errors), which stays when this
    one can't be taken. The caller holds the person (`lock_user`) and the securities
    (`claims.lock_securities`), read that the portfolio holds it, and commits."""
    if replaces is not None:
        old = _to_withdraw(session, user_id, portfolio_id, replaces, now, connection_id)
        was, old.withdrawn_at = old.withdrawn_at, old.withdrawn_at or now
        try:
            kept = send(
                session, user_id, portfolio_id, security, field, value, url, reason, now,
                day=day, unit=unit, today=today, connection_id=connection_id,
            )  # fmt: skip
        except FactError:  # raised before anything else is written
            old.withdrawn_at = was
            session.flush()
            raise
        _let_go(session, old.link_id, now)
        return kept
    today = today or Today(session)
    if security.kind is SecurityKind.CASH:
        raise FactError("not_found", "no such security")
    fact = shared_facts.check(session, security, field, value, day, unit)
    url, reason = url.strip(), normalize_text(reason)
    try:
        check_link(url)
    except DocumentError:
        raise FactError(
            "bad_link", "the link must start with https:// and lead to a public website"
        ) from None
    if len(reason) > REASON:
        raise FactError("bad_reason", f"the reason is up to {REASON} characters")
    if field is SuggestionField.PRICE:
        # Prices are shared: what tik has on an earlier day would say how far back others go.
        assert fact.day is not None
        first = first_needed_days(session, [security.id], portfolio_id).get(security.id)
        if first is None or fact.day < first:
            raise FactError("day_not_needed", "the portfolio needs no price on that day")
    if not today.changes(security, field, fact):
        raise FactError("already_known", "tik has this value already")

    before = sent_by(session, user_id, now, today=today)
    s = session.scalar(
        select(Suggestion).where(
            Suggestion.security_id == security.id,
            Suggestion.field == field,
            Suggestion.value == fact.text(),
        )
    )
    mine = None
    if s is not None:
        mine = session.scalar(
            select(Sender).where(
                Sender.suggestion_id == s.id,
                Sender.user_id == user_id,
                Sender.portfolio_id == portfolio_id,
            )
        )
    shown = next((b for b in before if mine is not None and b.id == mine.id), None)
    if shown is not None and shown.url == url:
        if shown.seen is Seen.DECLINED:
            raise FactError("declined", "it was declined: send it again only with another source")
        if shown.seen is Seen.WAITING:  # sent twice
            assert mine is not None
            mine.reason = reason
            _sent_through(mine, connection_id)
            session.flush()
            return mine.id
    if (shown is None or shown.seen is not Seen.WAITING) and (
        sum(b.seen is Seen.WAITING for b in before) >= MOST_OPEN
    ):
        raise FactError("too_many_open", f"{MOST_OPEN} wait already, the most there can be")

    if s is None:
        s = Suggestion(security_id=security.id, field=field, value=fact.text(),
                       status=SuggestionStatus.WAITING, created_at=now)  # fmt: skip
        session.add(s)
        session.flush()
    link = session.scalar(select(Link).where(Link.suggestion_id == s.id, Link.url == url))
    if link is None:
        link = Link(suggestion_id=s.id, url=url, first_sent_at=now)
        session.add(link)
        session.flush()
    link.withdrawn_at = None
    if s.status is SuggestionStatus.DECLINED and link.declined_at is None:
        _wait_again(s)  # a source that wasn't there, or that the admin wasn't shown
    if s.status is SuggestionStatus.ACCEPTED:  # and replaced since: `changes` said so
        _wait_again(s)
    if mine is None:
        mine = Sender(suggestion_id=s.id, user_id=user_id, portfolio_id=portfolio_id,
                      link_id=link.id, reason=reason, sent_at=now, connection_id=connection_id,
                      decline_shows_at=_shows_at(now))  # fmt: skip
        session.add(mine)
    else:
        if shown is not None and shown.seen is Seen.WAITING:
            _sent_through(mine, connection_id)
        else:
            mine.connection_id = connection_id
        before_link = mine.link_id
        mine.link_id, mine.reason, mine.sent_at = link.id, reason, now
        mine.decline_shows_at = _shows_at(now)
        mine.accepted_at = mine.withdrawn_at = None
        session.flush()
        if before_link != link.id:
            _let_go(session, before_link, now)
    session.flush()
    return mine.id


def _wait_again(s: SecuritySuggestion) -> None:
    s.status, s.answered_at = SuggestionStatus.WAITING, None
    s.replaced = s.settled_by = None


def _sent_through(mine: SecuritySuggestionSender, connection_id: int | None) -> None:
    """One that waits was sent again. In two ways (two assistants, or one and the person), neither
    assistant may take back what the other sent: only the person."""
    if mine.connection_id != connection_id:
        mine.connection_id = None


def _let_go(session: Session, link_id: int, now: datetime) -> None:
    """A link whose sender replaced it or took it back leaves the card, unless another sender gives
    it too: one person can't fill a card with links. It is kept where an admin decided with it, or
    for who took it back to see."""
    session.flush()
    link = session.get_one(Link, link_id)
    left = session.scalars(select(Sender.withdrawn_at).where(Sender.link_id == link_id)).all()
    if None in left:
        return
    if left:
        link.withdrawn_at = now
    elif link.declined_at is None:
        session.delete(link)
    session.flush()


def _to_withdraw(
    session: Session, user_id: int, portfolio_id: int, sent_id: int, now: datetime,
    connection_id: int | None,
) -> SecuritySuggestionSender:  # fmt: skip
    """The person's own row, which they are shown as waiting (or took back already)."""
    mine = next(
        (s for s in sent_by(session, user_id, now, portfolio_id=portfolio_id) if s.id == sent_id),
        None,
    )
    if mine is None or connection_id not in (None, mine.connection_id):
        raise NotTheirsError
    if mine.seen not in (Seen.WAITING, Seen.WITHDRAWN):
        raise NotWaitingError
    return session.get_one(Sender, sent_id)


def withdraw(
    session: Session, user_id: int, portfolio_id: int, sent_id: int, now: datetime,
    *, connection_id: int | None = None,
) -> Sent:  # fmt: skip
    """Take back what the person sent (its id is `Sent`'s) while they are shown that it waits, also
    where an admin declined it already; twice is the same as once. `connection_id`: the assistant's
    that asks, for one that it sent. NotTheirsError, NotWaitingError. The caller holds the person
    and the security, and commits."""
    mine = _to_withdraw(session, user_id, portfolio_id, sent_id, now, connection_id)
    if mine.withdrawn_at is None:
        mine.withdrawn_at = now
        _let_go(session, mine.link_id, now)
    return next(
        s for s in sent_by(session, user_id, now, portfolio_id=portfolio_id) if s.id == sent_id
    )


def securities_of(
    session: Session, user_id: int, portfolio_id: int, sent_ids: Iterable[int]
) -> set[int]:
    """The securities that these of the person's own are about, to hold before `withdraw`."""
    return set(
        session.scalars(
            select(Suggestion.security_id)
            .join(Sender, Sender.suggestion_id == Suggestion.id)
            .where(
                Sender.id.in_(list(sent_ids)),
                Sender.user_id == user_id,
                Sender.portfolio_id == portfolio_id,
            )
        )
    )


# --- the admin ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Asked:
    """A suggestion as an admin is shown it. Nothing here comes from a sender but the value and the
    links."""

    id: int
    security: Security
    field: SuggestionField
    fact: Fact
    now: Fact | None  # what tik has
    links: list[SecuritySuggestionLink]  # those not declined yet, nor taken back
    far: Price | None  # the nearest stored price, when a suggested one is far off it

    @property
    def token(self) -> str:
        """Names what is shown, so that an answer is to that."""
        far = self.far and [self.far.date.isoformat(), str(self.far.close)]
        shown = [self.id, self.now and self.now.json(), sorted(k.url for k in self.links), far]
        return hashlib.sha256(json.dumps(shown).encode()).hexdigest()


# The links of an open suggestion that its card has: an answer is about these.
_SHOWN = (Link.declined_at.is_(None), Link.withdrawn_at.is_(None))


def _open(session: Session, security_id: int | None = None) -> list[Asked]:
    query = (
        select(Suggestion)
        .where(
            Suggestion.status == SuggestionStatus.WAITING,
            exists()
            .where(Sender.suggestion_id == Suggestion.id, Sender.withdrawn_at.is_(None), _held())
            .correlate(Suggestion),
        )
        .order_by(Suggestion.id)
    )
    if security_id is not None:
        query = query.where(Suggestion.security_id == security_id)
    today, out = Today(session), []
    for s in session.scalars(query).all():
        security, fact = session.get_one(Security, s.security_id), _fact(s)
        if not today.changes(security, s.field, fact):
            continue
        links = session.scalars(
            select(Link).where(Link.suggestion_id == s.id, *_SHOWN).order_by(Link.id)
        ).all()
        if not links:  # the one that asked again was replaced by one already declined
            continue
        out.append(Asked(
            s.id, security, s.field, fact, today.fact(security, s.field, fact.day), list(links),
            today.far(security, s.field, fact),
        ))  # fmt: skip
    return out


# What a report may say too, and a person suggest.
BOTH = {
    ClaimField.CURRENCY: SuggestionField.CURRENCY,
    ClaimField.KIND: SuggestionField.KIND,
}


def _same(claim: SecurityClaim, asked: Asked) -> bool:
    """Whether a report says the same: one question, asked as the report's."""
    return BOTH.get(claim.field) is asked.field and (claim.security_id, claim.value) == (
        asked.security.id, asked.fact.value)  # fmt: skip


def open_suggestions(session: Session) -> list[Asked]:
    """Those waiting for an admin, in every portfolio, but for what a report says too."""
    found = _open(session)
    if not found:
        return []
    said = claims.open_claims(session)
    return [a for a in found if not any(_same(c, a) for c in said)]


def beside_claims(session: Session, said: Iterable[SecurityClaim]) -> dict[int, Asked]:
    """By claim, the open suggestion of the same value: its links show on the claim's card, and the
    answer settles both."""
    either = [c for c in said if c.field in BOTH]
    if not either:
        return {}
    found = _open(session)
    return {c.id: a for c in either for a in found if _same(c, a)}


def _hold(session: Session, suggestion_id: int) -> SecuritySuggestion:
    """The suggestion, with its security held and read again."""
    s = session.get(Suggestion, suggestion_id)
    if s is None:
        raise SuggestionClosedError
    claims.lock_securities(session, s.security_id)
    session.expire_all()
    s = session.get(Suggestion, suggestion_id)
    if s is None:
        raise SuggestionClosedError
    return s


def answer(session: Session, suggestion_id: int, token: str, accept: bool, now: datetime) -> None:
    """Enter the value for everyone who holds the security, or leave what tik has: it isn't asked
    again without another link. Doesn't commit."""
    s = _hold(session, suggestion_id)
    asked = next((a for a in open_suggestions(session) if a.id == suggestion_id), None)
    if asked is None:
        raise SuggestionClosedError
    if asked.token != token:
        raise SuggestionChangedError
    if accept:
        undo = shared_facts.enter(session, asked.security, s.field, asked.fact)
        s.replaced = {"was": asked.now and asked.now.json(), "undo": undo}
    _settle(session, s, accept, now)


def _settle(session: Session, s: SecuritySuggestion, accept: bool, now: datetime) -> None:
    s.status = SuggestionStatus.ACCEPTED if accept else SuggestionStatus.DECLINED
    s.answered_at = now
    if accept:
        for mine in session.scalars(
            select(Sender).where(
                Sender.suggestion_id == s.id,
                Sender.accepted_at.is_(None),
                Sender.withdrawn_at.is_(None),
            )
        ):
            mine.accepted_at = now
    else:
        for link in session.scalars(select(Link).where(Link.suggestion_id == s.id, *_SHOWN)):
            link.declined_at = now
    session.flush()


def settle_with_claim(
    session: Session, suggestion_id: int, claim: SecurityClaim, accept: bool, now: datetime
) -> None:
    """After the answer to what a report says: the same one, to the same value. `suggestion_id`
    was beside the claim (`beside_claims`) before it was answered."""
    s = session.get(Suggestion, suggestion_id)
    if s is not None and s.status is SuggestionStatus.WAITING:
        _settle(session, s, accept, now)
        s.settled_by = claim.id
        session.flush()


def unsettle_with_claim(session: Session, claim: SecurityClaim) -> None:
    """The answer to what a report says was taken back, and so this one. (By its value too: an id
    may be given again.)"""
    if claim.field not in BOTH:
        return
    s = session.scalar(
        select(Suggestion).where(
            Suggestion.settled_by == claim.id,
            Suggestion.security_id == claim.security_id,
            Suggestion.field == BOTH[claim.field],
            Suggestion.value == claim.value,
        )
    )
    if s is not None:
        _unanswer(session, s)


def _unanswer(session: Session, s: SecuritySuggestion) -> None:
    """Back to waiting, with what the answer marked."""
    for mine in session.scalars(
        select(Sender).where(Sender.suggestion_id == s.id, Sender.accepted_at == s.answered_at)
    ):
        mine.accepted_at = None
    for link in session.scalars(
        select(Link).where(Link.suggestion_id == s.id, Link.declined_at == s.answered_at)
    ):
        link.declined_at = None
    _wait_again(s)
    session.flush()


def can_undo(session: Session, s: SecuritySuggestion) -> bool:
    """A decline always, an accepted value while it is still the one entered by hand."""
    if s.settled_by is not None or s.status is SuggestionStatus.WAITING:
        return False
    if s.status is SuggestionStatus.DECLINED:
        return True
    security = session.get_one(Security, s.security_id)
    return s.replaced is not None and shared_facts.entered(session, security, s.field, _fact(s))


def answered(session: Session) -> list[SecuritySuggestion]:
    """The admin's answers that can be changed back, the newest first."""
    found = session.scalars(
        select(Suggestion)
        .where(Suggestion.status != SuggestionStatus.WAITING)
        .order_by(Suggestion.answered_at.desc(), Suggestion.id.desc())
    ).all()
    return [s for s in found if can_undo(session, s)]


def undo(session: Session, suggestion_id: int) -> None:
    """Take an answer back: the security gets what it had, and the question returns."""
    s = _hold(session, suggestion_id)
    if not can_undo(session, s):
        raise SuggestionClosedError
    if s.status is SuggestionStatus.ACCEPTED:
        assert s.replaced is not None
        security = session.get_one(Security, s.security_id)
        shared_facts.take_back(session, security, s.field, _fact(s), s.replaced["undo"])
    _unanswer(session, s)


# --- what a security's details show -------------------------------------------------------------


@dataclass(frozen=True)
class Approved:
    """A value in use that an admin approved, with the links that this reader may see."""

    field: SuggestionField
    fact: Fact
    urls: list[str]


def approved(
    session: Session, security: Security, portfolio_id: int, user_id: int, is_admin: bool
) -> list[Approved]:
    """The security's values that came from a suggestion and are still the ones entered. An admin
    sees every link, a sender their own, and anyone else none, nor a price of a day before this
    portfolio held the security: it would say that somebody else did."""
    out = []
    first = first_needed_days(session, [security.id], portfolio_id).get(security.id)
    for s in session.scalars(
        select(Suggestion)
        .where(Suggestion.security_id == security.id,
               Suggestion.status == SuggestionStatus.ACCEPTED)
        .order_by(Suggestion.id)
    ).all():  # fmt: skip
        fact = _fact(s)
        if not shared_facts.entered(session, security, s.field, fact):
            continue
        urls = (
            select(Link.url)
            .where(Link.suggestion_id == s.id, Link.withdrawn_at.is_(None))
            .order_by(Link.id)
        )
        if not is_admin:
            mine = select(Sender.link_id).where(
                Sender.suggestion_id == s.id,
                Sender.user_id == user_id,
                Sender.withdrawn_at.is_(None),
            )
            urls = urls.where(Link.id.in_(mine))
        found = list(session.scalars(urls))
        early = fact.day is not None and (first is None or fact.day < first)
        if s.field is SuggestionField.PRICE and early and not (is_admin or found):
            continue
        out.append(Approved(s.field, fact, found))
    return out


def domain(url: str) -> str:
    return urlsplit(url).hostname or ""


def _declined(session: Session, mine: SecuritySuggestionSender) -> bool:
    return session.get_one(Link, mine.link_id).declined_at is not None


def merge(session: Session, old: int, new: int) -> None:
    """Two securities became one (`merge_security`): what was suggested for the duplicate is
    suggested for the survivor. Where both have the same suggestion, the survivor's answer stands,
    with the links and the senders of both, and a source that wasn't there at a decline asks again.
    One that its sender took back asks nothing, and gives way to one they still stand behind.
    What accepting one replaced was the duplicate's own, so that answer can't be changed back.

    A value accepted for the duplicate alone, where the survivor's still waits or asks again: it
    stays accepted if tik uses it for the survivor, else its senders wait for the new answer too
    (or see that it ended, where it can't be entered any more). So everything else has moved
    before this is called. A kind accepted for the duplicate isn't the survivor's, so it waits again
    where the survivor has another."""
    mine = {
        (s.field, s.value): s
        for s in session.scalars(select(Suggestion).where(Suggestion.security_id == new))
    }
    for s in session.scalars(select(Suggestion).where(Suggestion.security_id == old)).all():
        same = mine.get((s.field, s.value))
        if same is None:
            s.security_id, s.replaced = new, None
            if (
                s.field is SuggestionField.KIND
                and s.status is SuggestionStatus.ACCEPTED
                and session.get_one(Security, new).kind.value != s.value
            ):  # the survivor keeps its own kind, so this one is asked again
                for sender in session.scalars(select(Sender).where(Sender.suggestion_id == s.id)):
                    sender.accepted_at = None
                _wait_again(s)
            continue
        kept = {k.url: k for k in session.scalars(select(Link).where(
            Link.suggestion_id == same.id))}  # fmt: skip
        people = {
            (p.user_id, p.portfolio_id): p
            for p in session.scalars(select(Sender).where(Sender.suggestion_id == same.id))
        }
        moved: list[SecuritySuggestionSender] = []
        for link in session.scalars(select(Link).where(Link.suggestion_id == s.id)).all():
            senders = session.scalars(select(Sender).where(Sender.link_id == link.id)).all()
            own = kept.get(link.url)
            asks = (link.declined_at, link.withdrawn_at) == (None, None) and (
                own is None or (own.withdrawn_at is not None and own.declined_at is None)
            )
            if own is not None and own.withdrawn_at is not None and link.withdrawn_at is None:
                own.withdrawn_at = None  # given for the duplicate, with what was decided on it
                own.declined_at = own.declined_at or link.declined_at
            if asks and same.status is SuggestionStatus.DECLINED:
                _wait_again(same)
            for sender in senders:
                theirs = people.get((sender.user_id, sender.portfolio_id))
                # One row for each person: the one whose source still asks.
                if (
                    theirs is not None
                    and sender.withdrawn_at is None
                    and (theirs.withdrawn_at is not None or (asks and _declined(session, theirs)))
                ):
                    session.delete(theirs)
                    session.flush()
                    theirs = None
                if theirs is not None:
                    session.delete(sender)
                else:
                    sender.suggestion_id = same.id
                    sender.link_id = link.id if own is None else own.id
                    moved.append(sender)
            if own is None:
                link.suggestion_id = same.id
        session.flush()
        if s.status is SuggestionStatus.ACCEPTED and same.status is SuggestionStatus.WAITING:
            assert s.answered_at is not None
            security, fact, today = session.get_one(Security, new), _fact(same), Today(session)
            used = today.fact(security, same.field, fact.day) == fact
            if used and not today.changes(security, same.field, fact):
                same.settled_by = s.settled_by
                _settle(session, same, True, s.answered_at)
            else:
                for sender in moved:
                    if not _declined(session, sender):
                        sender.accepted_at = None
        session.delete(s)
    session.flush()
