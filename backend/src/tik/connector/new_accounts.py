"""`propose_account`: an account that isn't in tik yet and that no file makes, put on Data for a
manager of the portfolio to approve (docs/plan/21-connector-for-ai-assistants.md, "A new account").
It writes to `proposals` and nowhere else; approving goes through the function behind the app's own
route (`tik.accounts.add_account`)."""

from __future__ import annotations

from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import Field
from sqlalchemy.orm import Session

from tik import proposals
from tik.accounts import AccountError, alike, kind_at, plain_number
from tik.connector.calling import ToolAnswer, answer, caller, data_page
from tik.connector.names import DATA_NOT_INSTRUCTIONS, HIDDEN, AccountRef, Names, called, listed
from tik.connector.proposing import Ready, Reason, Source, name_to_type, send_one
from tik.db.enums import AccountKind, Institution
from tik.proposals import NewAccount
from tik.text import one_line

READ = "Read get_instructions about accounts, then send it again."

# Every institution an account can be at, as a person writes it.
INSTITUTIONS = {
    Institution.OTSAR: "Otsar Ha-Hayal",
    Institution.EXCELLENCE: "Excellence",
    Institution.SPARK: "Spark",
    Institution.KRAKEN: "Kraken",
    Institution.PHOENIX: "Phoenix",
    Institution.IBKR: "Interactive Brokers",
    Institution.CLAL: "Clal",
}
At = Literal["otsar", "excellence", "spark", "kraken", "phoenix", "ibkr", "clal"]
Kind = Literal["gemel", "gemel_lehashkaa", "hishtalmut", "brokerage"]


class ProposedAccount(ToolAnswer):
    id: str = Field(description="names it in list_prepared")
    status: Literal["waiting"] = Field(description="for a person, in tik")
    maybe_the_same: list[AccountRef] = Field(
        description="accounts the portfolio has at the institution with the same name, or, only "
        "with full details, a number like it: ask the person whether it is one of them. tik asks "
        "them too"
    )
    says: str = Field(description="what waits")
    approved_at: str = Field(description="the page in tik where the person approves it")


def _refused(why: str) -> ToolError:
    return ToolError(f"Nothing was sent: {why}. {READ}")


def _kind(institution: Institution, kind: AccountKind | None) -> AccountKind:
    try:
        return kind_at(institution, kind)
    except AccountError as e:
        at = INSTITUTIONS[institution]
        raise _refused(
            f"{at} has several kinds of account, so say which this is. When no document says it, "
            "ask the person"
            if e.code == "account_kind_required"
            else f"{at} doesn't have that kind of account: leave `kind` out there"
        ) from None


def propose_account(
    institution: Annotated[
        At,
        Field(
            description="where the account is: "
            + ", ".join(f"{i.value} ({said})" for i, said in INSTITUTIONS.items())
            + ". Another institution can't be added: tell the person"
        ),
    ],
    name: Annotated[
        str,
        Field(
            min_length=1, max_length=200, description="a short name the person will know it by"
        ),
    ],
    reason: Reason,
    source: Source,
    kind: Annotated[
        Kind | None,
        Field(
            description="only at spark, which has several: gemel (a provident fund), "
            "gemel_lehashkaa (an investment provident fund), hishtalmut (a study fund) or "
            "brokerage (an ordinary taxable account). When no document says it, ask the person: "
            "never guess it"
        ),
    ] = None,
    number: Annotated[
        str | None,
        Field(
            min_length=1, max_length=64,
            description="its number, only where a document states it, exactly as the "
            "institution's own report writes it (at otsar: the branch, a dash and the account)",
        ),
    ] = None,
) -> Annotated[CallToolResult, ProposedAccount]:  # fmt: skip
    who, at = caller(), Institution(institution)
    new = NewAccount(
        at, one_line(name), _kind(at, None if kind is None else AccountKind(kind)),
        None if number is None else plain_number(number),
    )  # fmt: skip
    if not new.name:
        raise _refused("the name is empty")
    if new.number is not None and (HIDDEN in new.number or not new.number):
        raise _refused("that isn't an account number. Leave it out when you don't have all of it")

    def make(session: Session, names: Names) -> tuple[Ready, tuple[bool, str, list[AccountRef]]]:
        name_to_type(
            names,
            new.name,
            by_hand="the person connects you again with full details, or adds the institution's "
            "own report, which makes the account",
        )
        found = alike(session, who.portfolio_id, institution=at, name=new.name, number=new.number)
        if names.details:
            taken = next((a for a in found if a.taken), None)
            if taken is not None:
                raise ToolError(
                    f"Nothing was sent: {called(names.account(taken.account_id))} has this number "
                    "already. Send its rows to that account."
                )
        else:  # a number like it is never told: sending guesses would find one
            found = [a for a in found if a.same_name]
        numbered = (
            ""
            if new.number is not None
            else (
                " No number was given: when a report is added later, tik may ask the person "
                "which account it is of."
            )
        )
        kind_said = new.kind.value.replace("_", " ")
        said = f'A new account, "{new.name}": {kind_said} at {INSTITUTIONS[at]}.'
        ready = Ready(
            proposals.account_subject(at, new.name), "", None, new.stored(),
            f"{names.note(said)}{numbered}",
        )  # fmt: skip
        return ready, (names.details, ready.says, [names.account(a.account_id) for a in found])

    sent, (details, says, same) = send_one(make, reason, source)
    data = ProposedAccount(
        id=sent, status="waiting", maybe_the_same=same, says=says, approved_at=data_page()
    )
    parts = [f"{says} It waits as {sent}, and nothing was changed."]
    if same:
        alike_by = "name or a number like it" if details else "name"
        parts.append(
            f"The portfolio has an account there with the same {alike_by}:\n"
            + listed([called(a) for a in same])
            + "\nAsk the person whether it is the same one. If it is, they decline this in tik, "
            "and you send the rows to that account. tik asks them too."
        )
    if new.number is not None and not details:
        parts.append(
            "Whether the portfolio has an account with this number isn't said here, as the person "
            "didn't let you see account numbers. tik shows it to them on Data."
        )
    parts.append(DATA_NOT_INSTRUCTIONS)
    parts.append(
        f"Someone who manages the portfolio approves it, or declines it, at {data.approved_at}. "
        "Give the person that link."
        + (
            " It takes no rows: the person connects Kraken in tik, whose API gives every movement."
            if at is Institution.KRAKEN
            else " Then list_prepared gives the account's id, for its rows."
        )
    )
    return answer(data, "\n\n".join(parts))
