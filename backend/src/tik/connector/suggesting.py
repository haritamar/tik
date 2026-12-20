"""`suggest_security_facts`: values an assistant found for the facts of a security that every
portfolio shares, for tik's admin to accept (docs/plan/21-connector-for-ai-assistants.md,
"Suggestions for shared security data"). It writes to the suggestions' tables and nowhere else
(`tik.suggestions`)."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import BaseModel, Field

from tik import shared_facts, suggestions
from tik.access import portfolio_security_ids
from tik.connections import lock_user
from tik.connector.calling import ToolAnswer, answer, caller, sessions
from tik.connector.names import DATA_NOT_INSTRUCTIONS, SecurityRef, listed, named
from tik.connector.proposing import still_allowed
from tik.db.enums import PriceUnit, SecurityKind, SuggestionField
from tik.db.models import Security
from tik.ingest.claims import lock_securities
from tik.shared_facts import CHOICES, Fact, FactError, Today
from tik.suggestions import MOST_OPEN, REASON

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


class SuggestedFact(BaseModel):
    security_id: int
    fact: SuggestionField = Field(
        description="ticker: on Yahoo Finance. currency. price: of one unit, on a day. split: new "
        "units for each old one (0.1 for a reverse split). fee: a fund's whole yearly fee in "
        "percent. equity, fx, bonds: a fund's exposure to stocks, to foreign currency and to bonds "
        "in percent. asset_class, region, style, manager"
    )
    value: str = Field(
        min_length=1, max_length=100,
        description="a plain number with no sign of percent or currency, a code, or one of: "
        + "; ".join(f"{f.value}: {', '.join(codes)}" for f, codes in CHOICES.items()),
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


def suggest_security_facts(
    facts: Annotated[
        list[SuggestedFact],
        Field(min_length=1, max_length=MOST_OPEN, description="values found for securities"),
    ],
) -> Annotated[CallToolResult, AllSuggested]:
    from tik.api.guard import rebuild_active  # the API imports the connector

    who, now = caller(), dt.datetime.now(dt.UTC)
    results = []
    with sessions()() as session:
        if rebuild_active(session):
            raise ToolError("tik is rebuilding from the person's files. Try again later.")
        held = portfolio_security_ids(session, who.portfolio_id)
        lock_user(session, who.user_id)
        lock_securities(session, *({f.security_id for f in facts} & held))
        session.expire_all()
        still_allowed(session, who)
        held = portfolio_security_ids(session, who.portfolio_id)
        today = Today(session)
        for sent in facts:
            security = session.get(Security, sent.security_id) if sent.security_id in held else None
            if security is None or security.kind is SecurityKind.CASH:
                results.append(Suggested(
                    about=f"security {sent.security_id}", status="refused", id=None,
                    says="The portfolio doesn't hold a security with this id.",
                ))  # fmt: skip
                continue
            about = f"{named(ref(security))}, {sent.fact.value}"
            try:
                unit = _unit(sent, security)
                kept = suggestions.send(
                    session, who.user_id, who.portfolio_id, security, sent.fact, sent.value,
                    sent.link, sent.reason, now, day=sent.day, unit=unit, today=today,
                )  # fmt: skip
            except FactError as e:
                said = REFUSED.get(e.code, f"{str(e)[0].upper()}{str(e)[1:]}.")
                results.append(Suggested(about=about, status="refused", id=None, says=said))
                continue
            fact = shared_facts.check(session, security, sent.fact, sent.value, sent.day, unit)
            results.append(Suggested(
                about=about, status="waiting", id=f"suggestion:{kept}",
                says=in_words(sent.fact, fact),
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
