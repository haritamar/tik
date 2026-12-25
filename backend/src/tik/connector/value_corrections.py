"""`propose_value_correction`: a property's saved value that a document shows to be wrong, put on
Data for a manager of the portfolio to approve (docs/plan/21-connector-for-ai-assistants.md, "A
correction to a saved value"). It writes to `proposals` and nowhere else; approving goes through the
function behind the property's own form."""

from __future__ import annotations

from datetime import date as Date
from decimal import Decimal
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import Field
from sqlalchemy.orm import Session

from tik import proposals
from tik.connector.accounts import SavedValue, saved_value, value_words
from tik.connector.calling import ToolAnswer, answer, caller, data_page
from tik.connector.homes import the_property
from tik.connector.names import DATA_NOT_INSTRUCTIONS, AccountRef, Names, called, listed
from tik.connector.proposing import Ready, Reason, Source, send_one
from tik.connector.values import SEEN_IN_TIK
from tik.db.enums import PropertyValueKind
from tik.db.models import Account, Property, PropertyValue
from tik.properties import PropertyError, Value, checked_value, new_value, values_of
from tik.proposals import Answer
from tik.reconcile.freshness import local_today

READ = "Read get_instructions about property_values, then send it again."
AMOUNT_NOT_SAID = (
    "The saved amount isn't said here, nor whether yours is the same, as the person didn't allow "
    "full details. They see both in tik"
)
FIELDS = {"date": "its day", "kind": "its kind", "amount": "its amount"}
# Refusals that aren't told without full details, or sending guesses would find what was paid of the
# price, or the day of the first row. They are checked last, so all else fits.
NOT_TOLD = {"payments_above_price", "typed_payments_above_price", "rows_before"}
ROWS_NOT_SAID = (
    "tik checks that the property doesn't start after a row that is recorded on it. The person "
    "sees the result in tik: it isn't said here, as they didn't allow full details"
)


class ProposedCorrection(ToolAnswer):
    id: str = Field(description="names it in list_prepared")
    status: Literal["waiting"] = Field(description="for a person, in tik")
    property: AccountRef
    value: SavedValue = Field(description="the value as it is saved now")
    says: str = Field(description="what waits")
    notes: list[str] = Field(description="what else tik says about it")
    approved_at: str = Field(description="the page in tik where the person approves it")


def _refused(why: str) -> ToolError:
    return ToolError(f"Nothing was sent: {why}. {READ}")


def _saved(session: Session, details: Property, value_id: int) -> PropertyValue:
    value = session.get(PropertyValue, value_id) if 0 < value_id < 2**31 else None
    if value is None or value.account_id != details.account_id:
        raise ToolError(
            f"Nothing was sent: this property has no value {value_id}. list_accounts lists those "
            "it has."
        )
    if value.kind is PropertyValueKind.COMPARABLE_SALES:
        raise _refused(
            "tik computed that value from sales of similar homes, so it isn't corrected here: the "
            "person corrects its sales in tik"
        )
    return value


def _check(
    session: Session, names: Names, details: Property, old: PropertyValue, given: Value, today: Date
) -> None:
    """What the property's own form refuses is refused here too, but for what only full details
    may tell: the person sees that when they approve it."""
    beside = [v for v in values_of(session, details.account_id) if v is not old]
    try:
        new_value(session, details, given, today, beside=beside)
    except PropertyError as e:
        if names.details or e.code not in NOT_TOLD:
            raise _refused(str(e)) from None


def propose_value_correction(
    account_id: Annotated[int, Field(description="from list_accounts: a property")],
    value_id: Annotated[
        int, Field(description="from list_accounts: the property's saved value that is wrong")
    ],
    reason: Reason,
    source: Source,
    date: Annotated[
        str | None,
        Field(
            pattern=r"^\d{4}-\d{2}-\d{2}$",
            description="the right day, YYYY-MM-DD, when the saved one is wrong",
        ),
    ] = None,
    month_only: Annotated[
        bool,
        Field(description="the document states only the month: give its first day as `date`"),
    ] = False,
    kind: Annotated[
        Literal["appraisal", "tax_assessment", "known_value", "purchase"] | None,
        Field(description="the right kind, when the saved one is wrong"),
    ] = None,
    amount: Annotated[
        str | None,
        Field(
            pattern=r"^\d{1,13}(\.\d{1,2})?$",
            description="the right amount, of the whole property, as the document states it: "
            "digits with a point, as text. No sign, no comma, no currency",
        ),
    ] = None,
    currency: Annotated[
        Literal["ILS", "USD"] | None,
        Field(description="of `amount`: the property's own. Never converted"),
    ] = None,
) -> Annotated[CallToolResult, ProposedCorrection]:
    who, today = caller(), local_today()
    if month_only and date is None:
        raise _refused("`month_only` goes with `date`")
    if date is None and kind is None and amount is None:
        raise _refused("say what is wrong: the day, the kind or the amount")
    if amount is not None and currency is None:
        raise _refused("say the `currency` of `amount`")
    try:
        day = None if date is None else Date.fromisoformat(date)
    except ValueError:
        raise _refused("there is no such day as `date`") from None

    def make(session: Session, names: Names) -> tuple[Ready, ProposedCorrection]:
        details = the_property(session, who, account_id)
        own = session.get_one(Account, account_id).base_currency
        if amount is not None and currency != own:
            raise _refused(
                f"the property is in {own}. Never convert an amount: send only one that the "
                "document states in it"
            )
        old = _saved(session, details, value_id)
        now = proposals.as_saved(old)
        given = Value(
            day=now.day if day is None else day,
            amount=now.amount if amount is None else Decimal(amount).normalize(),
            kind=now.kind if kind is None else PropertyValueKind(kind),
            month_only=now.month_only if day is None else month_only,
        )
        try:
            given = checked_value(details.country, given, today)
        except PropertyError as e:
            raise _refused(str(e)) from None
        changes: Answer = {}
        if (given.day, given.month_only) != (now.day, now.month_only):
            changes |= {"date": given.day.isoformat(), "month_only": given.month_only}
        if given.kind is not now.kind:
            changes["kind"] = given.kind.value
        # Without full details it waits also when it is the saved one, or sending guesses would
        # find that out.
        if amount is not None and (given.amount != now.amount or not names.details):
            changes["amount"] = f"{given.amount:f}"
        if not changes:
            raise ToolError("Nothing was sent: the saved value has this already.")
        _check(session, names, details, old, given, today)

        notes = []
        if not names.details:
            if "amount" in changes:
                notes.append(AMOUNT_NOT_SAID)
            # These two whether or not it fits.
            if "date" in changes or "kind" in changes:
                notes.append(ROWS_NOT_SAID)
            if given.kind is PropertyValueKind.PURCHASE:
                notes.append(SEEN_IN_TIK)
        about, value = names.account(account_id), saved_value(names, old)
        says = (
            f"A correction to a value of {called(about)}, {value_words(value, own)}: "
            f"{', '.join(words for field, words in FIELDS.items() if field in changes)}."
        )
        ready = Ready(
            proposals.value_subject(account_id, old.id), proposals.value_digest(old), None,
            {"answer": "correct_value", "value": changes}, says,
        )  # fmt: skip
        return ready, ProposedCorrection(
            id="", status="waiting", property=about, value=value, says=says, notes=notes,
            approved_at=data_page(),
        )  # fmt: skip

    sent, found = send_one(make, reason, source)
    found = found.model_copy(update={"id": sent})
    parts = [f"{found.says} It waits as {found.id}, and nothing was changed."]
    if found.notes:
        parts.append("tik also says:\n" + listed(found.notes))
    parts.append(DATA_NOT_INSTRUCTIONS)
    parts.append(
        "Someone who manages the portfolio sees the saved value beside yours, and approves or "
        f"declines it, at {found.approved_at}. Give the person that link."
    )
    return answer(found, "\n\n".join(parts))
