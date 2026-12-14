"""Two entries of one fund bought abroad (old#495): one broker's report gives only its own number
and a short name (its ticker is derived from that), Interactive Brokers gives the ISIN and the
symbol, and tik joins securities only by ISIN, so the fund is stored twice. Data asks whether they
are one; on yes the two become one, exactly as accepting an ISIN claim on the entry without an ISIN
would (`merge_security`, then the survivor takes the duplicate's ISIN). tik never merges on its own:
the ticker of the entry without an ISIN is only derived from report text.

A question is per portfolio (among the securities it has rows of). Securities are shared, so when
another portfolio has rows of either, the portfolio's own users are not asked: an admin decides, as
with claims (docs/plan/13-storage-backup-and-hosting-readiness.md, "Reports and shared
securities"). `security_claims` doesn't fit this: a claim is open only while an import that says it
still has rows of the security, and this answer comes from no import.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import Institution, SecurityKind
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Portfolio,
    Security,
    SecurityPairAnswer,
    Transaction,
)
from tik.ingest.claims import holders, lock_securities
from tik.ingest.merge_securities import can_merge, held_together, merge_security
from tik.marketdata.yahoo_ter import foreign_etf_ticker
from tik.notes import Note


class QuestionClosedError(RuntimeError):
    """The question isn't asked (to this user) any more: answered, or no longer true."""


class NotAManagerError(RuntimeError):
    """An unshared pair is the portfolio's own: only its managers answer it."""


@dataclass(frozen=True)
class SameFund:
    """`survivor` is the entry with no ISIN (it keeps its rows' ids), `duplicate` the one with the
    ISIN that is merged into it."""

    survivor_id: int
    duplicate_id: int
    portfolio_id: int  # the portfolio whose rows show both
    shared: bool  # another portfolio has rows of either
    portfolio_no: bool  # that portfolio said no (only silences it while not shared)
    global_no: bool  # an admin said no for everyone


def pair_key(a: int, b: int) -> tuple[int, int]:
    return (a, b) if a < b else (b, a)


Tickers = dict[int, str | None]


def _ticker(session: Session, security: Security, memo: Tickers) -> str | None:
    if security.id not in memo:
        memo[security.id] = foreign_etf_ticker(session, security)
    return memo[security.id]


def same_fund(
    session: Session, first: Security, second: Security, memo: Tickers | None = None
) -> tuple[Security, Security] | None:
    """(survivor, duplicate) when the two look like one fund bought abroad, else None. Read-only
    and not about who holds them: the ticker both give, ETFs in the same foreign currency, and
    exactly one with an ISIN and no TASE number."""
    for s, d in ((first, second), (second, first)):
        if d.isin is None or s.isin is not None or d.tase_number is not None:
            continue
        if any(x.kind is not SecurityKind.ETF or x.currency in (None, "ILS") for x in (s, d)):
            return None
        if not can_merge(d, s):
            return None
        memo = {} if memo is None else memo
        ticker = _ticker(session, d, memo)
        if ticker is None or ticker != _ticker(session, s, memo):
            return None
        return s, d
    return None


def _answers(session: Session) -> dict[tuple[int, int], list[int | None]]:
    found: dict[tuple[int, int], list[int | None]] = {}
    for row in session.scalars(select(SecurityPairAnswer)):
        found.setdefault((row.security_a_id, row.security_b_id), []).append(row.portfolio_id)
    return found


def candidates(
    session: Session,
    portfolio_id: int,
    held: dict[int, set[int]] | None = None,
    answers: dict[tuple[int, int], list[int | None]] | None = None,
    memo: Tickers | None = None,
) -> list[SameFund]:
    """The pairs the portfolio's own rows show (read-only), with who else holds them and what was
    answered; the caller decides who is asked. `held`, `answers` and `memo` are read once by a
    caller that asks about several portfolios."""
    held = holders(session) if held is None else held
    memo = {} if memo is None else memo
    mine = sorted(s for s, ps in held.items() if portfolio_id in ps)
    securities = {i: session.get_one(Security, i) for i in mine}
    answers = _answers(session) if answers is None else answers
    found: list[SameFund] = []
    for n, a in enumerate(mine):
        for b in mine[n + 1 :]:
            pair = same_fund(session, securities[a], securities[b], memo)
            if pair is None:
                continue
            survivor, duplicate = pair
            if held_together(session, duplicate.id, survivor.id):
                continue
            said = answers.get(pair_key(a, b), [])
            found.append(
                SameFund(
                    survivor_id=survivor.id,
                    duplicate_id=duplicate.id,
                    portfolio_id=portfolio_id,
                    shared=(held[a] | held[b]) != {portfolio_id},
                    portfolio_no=portfolio_id in said,
                    global_no=None in said,
                )
            )
    return found


def asked(session: Session, portfolio_id: int | None, is_admin: bool) -> list[SameFund]:
    """What the user is asked: the portfolio's own pairs that nobody else holds (unless it
    answered no), and, for an admin, the pairs others hold too, in any portfolio (unless an admin
    answered no). A pair is listed once. With no portfolio: only the pairs others hold too."""
    ids = [] if portfolio_id is None else [portfolio_id]
    if is_admin:
        ids += [i for i in session.scalars(select(Portfolio.id).order_by(Portfolio.id))
                if i != portfolio_id]  # fmt: skip
    out: dict[tuple[int, int], SameFund] = {}
    held, answers = holders(session), _answers(session)
    memo: Tickers = {}
    for pid in ids:
        for c in candidates(session, pid, held, answers, memo):
            if c.global_no or (c.shared and not is_admin):
                continue
            if not c.shared and (pid != portfolio_id or c.portfolio_no):
                continue
            out.setdefault(pair_key(c.survivor_id, c.duplicate_id), c)
    return list(out.values())


def brokers(session: Session, portfolio_id: int, security_id: int) -> list[Institution]:
    """The institutions whose accounts, in the portfolio, have rows of the security."""
    found: set[Institution] = set()
    for model in (Transaction, HoldingsSnapshot):
        found |= set(
            session.scalars(
                select(Account.institution)
                .join(model, model.account_id == Account.id)
                .where(Account.portfolio_id == portfolio_id, model.security_id == security_id)
            )
        )
    return sorted(found, key=lambda i: i.value)


def note(session: Session, c: SameFund, portfolio_id: int) -> Note:
    """The question for someone looking at `portfolio_id`: brokers and links to the drawers only
    for the securities that portfolio has rows of (an admin asked about a pair others hold sees
    the names alone, never whose or where)."""
    survivor = session.get_one(Security, c.survivor_id)
    duplicate = session.get_one(Security, c.duplicate_id)
    first = brokers(session, portfolio_id, survivor.id)
    second = brokers(session, portfolio_id, duplicate.id)
    one = ", ".join(i.value for i in first)
    two = ", ".join(i.value for i in second)
    text = (
        f"Are {survivor.name}{f' ({one})' if one else ''} and "
        f"{duplicate.name}{f' ({two})' if two else ''} the same fund?"
    )
    return Note(
        "same_fund",
        text,
        security_id=survivor.id if first else None,  # no rows here: no drawer to open
        security_name=survivor.name,
        broker=one,
        other_id=duplicate.id if second else None,
        other_name=duplicate.name,
        other_broker=two,
    )


def answer(
    session: Session,
    portfolio_id: int,
    is_admin: bool,
    can_manage: bool,
    survivor_id: int,
    duplicate_id: int,
    yes: bool,
    before_merge: Callable[[], None] = lambda: None,
) -> None:
    """Record the answer. Yes merges the duplicate into the survivor, which takes its ISIN. The
    pair is read again under a lock on both securities, so what is answered is what the user is
    allowed to be asked now (QuestionClosedError otherwise, also when an account now holds both
    on one day: such a pair is no longer asked, so the merge never meets that conflict). A pair
    others hold too is an admin's whatever their role in this portfolio; the portfolio's own is
    its managers' (NotAManagerError). `before_merge` runs after those checks, just before the
    merge (the backup)."""
    lock_securities(session, survivor_id, duplicate_id)
    session.expire_all()
    wanted = pair_key(survivor_id, duplicate_id)
    found = next(
        (
            c
            for c in asked(session, portfolio_id, is_admin)
            if (c.survivor_id, c.duplicate_id) == (survivor_id, duplicate_id)
        ),
        None,
    )
    if found is None:
        raise QuestionClosedError
    if not found.shared and not can_manage:
        raise NotAManagerError
    if yes:
        before_merge()
        survivor = session.get_one(Security, survivor_id)
        duplicate = session.get_one(Security, duplicate_id)
        isin = duplicate.isin
        merge_security(session, duplicate, survivor)  # the duplicate's ISIN goes with it
        survivor.isin = isin
    else:
        session.add(
            SecurityPairAnswer(
                security_a_id=wanted[0],
                security_b_id=wanted[1],
                portfolio_id=None if found.shared else found.portfolio_id,
                answered_at=datetime.now(UTC),
            )
        )
    session.flush()
