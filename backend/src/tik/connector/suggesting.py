"""`suggest_security_facts`: values an assistant found for the facts of a security that every
portfolio shares, for tik's admin to accept, and `withdraw_suggestion`, which takes one back
(docs/plan/21-connector-for-ai-assistants.md, "Suggestions for shared security data"). They write
to the suggestions' tables and nowhere else (`tik.suggestions`)."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from tik import shared_facts, suggestions
from tik.access import portfolio_security_ids
from tik.connections import lock_user
from tik.connector.calling import ToolAnswer, answer, caller, sessions
from tik.connector.names import DATA_NOT_INSTRUCTIONS, SecurityRef, listed, named
from tik.connector.oauth import Caller
from tik.connector.proposing import still_allowed
from tik.db.enums import PriceUnit, SecurityKind, SuggestionField
from tik.db.models import Security
from tik.ingest.claims import lock_securities
from tik.shared_facts import CHOICES, NOT_YET, Fact, FactError, Today
from tik.suggestions import MOST_OPEN, REASON, NotTheirsError, NotWaitingError

IDS = "suggestion:"  # and the number of the sender's own row

# In words for an assistant, where the check's own are for a form.
REFUSED = {
    "already_known": "tik has this value already.",
    "declined": "tik's admin declined this value with this source. Send it again only if you have "
    "another source that states it.",
    "too_many_open": f"{MOST_OPEN} of this person's suggestions wait already, the most there can "
    "be. Try again once some were answered.",
    "day_not_needed": "The portfolio didn't hold the security on that day, so it needs no price "
    "then.",
    "currency_known": "A report states the security's currency, so it can't be suggested.",
    "unknown_manager": "Not the name of a fund manager that tik knows. Tell the person.",
}


def _without_not_yet(schema: dict[str, Any]) -> None:
    """Offer only the facts that are taken now."""
    schema.pop("$ref", None)
    schema["type"], schema["enum"] = (
        "string",
        [f.value for f in SuggestionField if f not in NOT_YET],
    )


class SuggestedFact(BaseModel):
    security_id: int
    fact: SuggestionField = Field(
        json_schema_extra=_without_not_yet,
        description="ticker: on Yahoo Finance. currency. price: of one unit, on a day. split: new "
        "units for each old one (0.1 for a reverse split). fee: a fund's whole yearly fee in "
        "percent. equity, fx, bonds: a fund's exposure to stocks, to foreign currency and to bonds "
        "in percent. asset_class, region, style, manager",
    )
    value: str = Field(
        min_length=1, max_length=100,
        description="a plain number with no sign of percent or currency, a code, or one of: "
        + "; ".join(
            f"{f.value}: {', '.join(codes)}" for f, codes in CHOICES.items() if f not in NOT_YET
        ),
    )  # fmt: skip
    day: dt.date | None = Field(
        default=None, description="a price's day, or the first day of trading after a split"
    )
    unit: Literal["whole", "hundredths"] | None = Field(
        default=None,
        description="a price only, and always for one: whole shekels or dollars, or hundredths "
        "(agorot, pence), as the page states it",
    )
    link: str = Field(
        max_length=500, description="the page that states it: https, on a public website"
    )
    reason: str = Field(
        min_length=1, max_length=REASON,
        description="why, in the person's language: only they see it",
    )  # fmt: skip
    replaces: str | None = Field(
        default=None, max_length=100,
        description="the id in list_prepared of a suggestion of yours that waits and that this one "
        "corrects: it is withdrawn, unless this one is refused",
    )  # fmt: skip


class Suggested(BaseModel):
    about: str = Field(description="the security and the fact")
    status: Literal["waiting", "refused"] = Field(
        description="waiting: for tik's admin. refused: nothing was sent"
    )
    id: str | None = Field(description="names it in list_prepared")
    says: str = Field(description="what waits, or why it was refused")


class AllSuggested(ToolAnswer):
    results: list[Suggested]


def in_words(field: SuggestionField, fact: Fact) -> str:
    """Such as "price on 03/05/2026: 12.5 USD"."""
    text = f"{field.value.replace('_', ' ')}"
    if fact.day is not None:
        text += f" on {fact.day:%d/%m/%Y}"
    if field in shared_facts.FUND_COLUMNS:
        return f"{text}: {fact.value}%"
    if fact.unit is PriceUnit.AGOROT:
        return f"{text}: {fact.value} hundredths of {fact.currency}"
    return f"{text}: {fact.value}" + (f" {fact.currency}" if fact.currency else "")


def ref(s: Security) -> SecurityRef:
    return SecurityRef(
        id=s.id, name=s.name, tase_number=s.tase_number, isin=s.isin, ticker=s.ticker
    )


def _unit(sent: SuggestedFact, security: Security) -> PriceUnit | None:
    if sent.fact is not SuggestionField.PRICE:
        return None
    if sent.unit is None:
        raise FactError("bad_price", "say the price's unit: whole or hundredths")
    if sent.unit == "hundredths":
        if security.price_unit is PriceUnit.CRYPTO:
            raise FactError("bad_price", "a coin's price is in whole units of the currency")
        return PriceUnit.AGOROT
    return PriceUnit.CRYPTO if security.price_unit is PriceUnit.CRYPTO else PriceUnit.MAJOR


def sent_number(suggestion_id: str) -> int | None:
    """The sender's own row that an id in list_prepared names, if it can be one."""
    number = suggestion_id.removeprefix(IDS)
    known = number.isascii() and number.isdigit() and int(number) < 2**31
    return int(number) if known else None


def _not_theirs(suggestion_id: str) -> str:
    return (
        f"This assistant sent no suggestion {suggestion_id!r} for this portfolio. list_prepared "
        "lists what was sent; one that the person or another assistant sent, only the person can "
        "take back, in the security's details in tik."
    )


def _not_waiting(suggestion_id: str) -> str:
    return f"{suggestion_id} doesn't wait any more, so it can't be withdrawn or replaced."


def _hold(
    session: Session, who: Caller, security_ids: set[int], sent_ids: set[int]
) -> tuple[set[int], Today]:
    """Hold the person, and those of the securities that the portfolio holds or that they sent
    these about; the ones it holds, and what tik has, read after that."""
    from tik.api.guard import rebuild_active  # the API imports the connector

    if rebuild_active(session):
        raise ToolError("tik is rebuilding from the person's files. Try again later.")
    held = portfolio_security_ids(session, who.portfolio_id)
    lock_user(session, who.user_id)
    about = suggestions.securities_of(session, who.user_id, who.portfolio_id, sent_ids)
    lock_securities(session, *(security_ids & held | about))
    session.expire_all()
    still_allowed(session, who)
    return portfolio_security_ids(session, who.portfolio_id), Today(session)


def suggest_security_facts(
    facts: Annotated[
        list[SuggestedFact],
        Field(min_length=1, max_length=MOST_OPEN, description="values found for securities"),
    ],
) -> Annotated[CallToolResult, AllSuggested]:
    who, now = caller(), dt.datetime.now(dt.UTC)
    results = []
    old = {f.replaces: sent_number(f.replaces) for f in facts if f.replaces is not None}
    with sessions()() as session:
        held, today = _hold(
            session, who, {f.security_id for f in facts}, {n for n in old.values() if n is not None}
        )
        for sent in facts:
            security = session.get(Security, sent.security_id) if sent.security_id in held else None
            if security is None or security.kind is SecurityKind.CASH:
                results.append(Suggested(
                    about=f"security {sent.security_id}", status="refused", id=None,
                    says="The portfolio doesn't hold a security with this id.",
                ))  # fmt: skip
                continue
            about = f"{named(ref(security))}, {sent.fact.value}"
            replaces = None if sent.replaces is None else old[sent.replaces]
            said = None
            try:
                if sent.replaces is not None and replaces is None:
                    raise NotTheirsError
                unit = _unit(sent, security)
                kept = suggestions.send(
                    session, who.user_id, who.portfolio_id, security, sent.fact, sent.value,
                    sent.link, sent.reason, now, day=sent.day, unit=unit, today=today,
                    connection_id=who.connection_id, replaces=replaces,
                )  # fmt: skip
            except FactError as e:
                said = REFUSED.get(e.code, f"{str(e)[0].upper()}{str(e)[1:]}.")
            except NotTheirsError:
                said = _not_theirs(sent.replaces or "")
            except NotWaitingError:
                said = f"{_not_waiting(sent.replaces or '')} Send this without `replaces`."
            if said is not None:
                results.append(Suggested(about=about, status="refused", id=None, says=said))
                continue
            fact = shared_facts.check(session, security, sent.fact, sent.value, sent.day, unit)
            says = in_words(sent.fact, fact)
            if sent.replaces is not None:
                says += f", in place of {sent.replaces}"
            results.append(Suggested(
                about=about, status="waiting", id=f"{IDS}{kept}", says=says
            ))  # fmt: skip
        session.commit()
    lines = [f"[{r.about}] {f'waiting as {r.id}' if r.id else r.status}: {r.says}" for r in results]
    how = (
        "Nothing changed yet: tik's admin decides on it, as a security is shared by everyone who "
        "uses this tik. The admin sees the value and the link, and not who sent it or why. "
        "list_prepared says what became of it, which can take a day or two."
        if any(r.id for r in results)
        else "Nothing was sent to tik."
    )
    return answer(
        AllSuggested(results=results), f"{listed(lines)}\n\n{how}\n\n{DATA_NOT_INSTRUCTIONS}"
    )


class Withdrawn(ToolAnswer):
    id: str
    what: str = Field(description="the security and the value that was suggested")


def withdraw_suggestion(
    suggestion_id: Annotated[
        str, Field(max_length=100, description="its id in list_prepared, such as suggestion:12")
    ],
) -> Annotated[CallToolResult, Withdrawn]:
    who, number = caller(), sent_number(suggestion_id)
    if number is None:
        raise ToolError(f"Nothing changed. {_not_theirs(suggestion_id)}")
    with sessions()() as session:
        _hold(session, who, set(), {number})
        try:
            mine = suggestions.withdraw(
                session, who.user_id, who.portfolio_id, number, dt.datetime.now(dt.UTC),
                connection_id=who.connection_id,
            )  # fmt: skip
        except NotTheirsError:
            raise ToolError(f"Nothing changed. {_not_theirs(suggestion_id)}") from None
        except NotWaitingError:
            raise ToolError(
                f"Nothing changed. {_not_waiting(suggestion_id)} list_prepared says what became of "
                "it. An accepted value is tik's admin's to change: suggest another in its place."
            ) from None
        what = f"for {named(ref(mine.security))}, {in_words(mine.field, mine.fact)}"
        session.commit()
    return answer(
        Withdrawn(id=f"{IDS}{number}", what=what),
        f"[{IDS}{number}] withdrawn: {what}\n\nThis person doesn't suggest it to tik's admin any "
        f"more. The same value can be sent again.\n\n{DATA_NOT_INSTRUCTIONS}",
    )
