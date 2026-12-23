"""`get_instructions`: what an assistant has to know before it prepares a kind of data. The issues
that let an assistant send a kind write its tool into the text here, and add the kinds they need
(docs/plan/21-connector-for-ai-assistants.md, "Tools"). Nothing here may tell an assistant to
collect data from a website whose terms forbid it."""

from __future__ import annotations

from typing import Annotated, Literal

from mcp_types import CallToolResult
from pydantic import Field

from tik.connector.calling import ToolAnswer, answer
from tik.importers.manual import CURRENCIES

About = Literal["reports", "rows", "answers", "security_facts"]

# A row's action, and what it is. A test holds it equal to what tik reads.
ROW_ACTIONS = {
    "buy": "a purchase of a security",
    "sell": "a sale of a security",
    "deposit": "money put into the account",
    "withdrawal": "money taken out of the account",
    "transfer_in": "units that arrived from another account",
    "transfer_out": "units that left to another account",
    "dividend": "a dividend received",
    "interest": "interest received",
    "fee": "a fee paid, as a movement of its own",
    "tax": "a tax paid, as a movement of its own",
    "conversion_out": "the currency paid in a conversion",
    "conversion_in": "the currency received in a conversion, as a second row on the same day",
}


class Instructions(ToolAnswer):
    about: About
    send: list[str] = Field(description="what tik needs")
    ask: list[str] = Field(description="what to ask the person when it is missing")
    checks: list[str] = Field(description="what tik checks, or refuses")
    how: str = Field(description="how it gets into tik")


TEXTS: dict[About, Instructions] = {
    "reports": Instructions(
        about="reports",
        send=[
            "Nothing: tik reads the institution's own file, exactly as it was downloaded. Never "
            "retype a report or make a file that looks like one.",
            "list_missing says which reports are overdue and which days no report covers.",
        ],
        ask=[
            "To download the transactions report from the day after the account's data ends to "
            "today, and a holdings report of today where the institution gives one.",
        ],
        checks=[
            "Which institution and account the file is of, and the period it covers.",
            "That the movements lead to the holdings the institution reports.",
        ],
        how="The person adds the file on Data in tik, sees what it changes, and approves it.",
    ),
    "rows": Instructions(
        about="rows",
        send=[
            "Movements that no official report holds, for one account, as a document states them.",
            "For each: its date, its action, its currency and its amount.",
            "Actions: " + "; ".join(f"{k}: {v}" for k, v in ROW_ACTIONS.items()) + ".",
            "For buy, sell, transfer_in and transfer_out also the security (its number at the "
            "bank, or its symbol) and the number of units; for a trade the price of one unit too.",
            "Amounts and prices are positive, in whole shekels or dollars and never in agorot or "
            f"cents. Currencies: {', '.join(sorted(CURRENCIES))}.",
            "The fee and the tax of a trade go with the trade, and not as rows of their own.",
            "Where each was read: the words or the line of the document, in `source_text`.",
            "What the document is, in `source`, such as: statement of March, email of 03/05.",
            "The totals the document states, its period, and for a picture or a scan how many "
            "rows you see in it (`rows_seen`). tik compares them with the rows.",
            "`covers` only for days before the account's first official report, and only when the "
            "document lists everything that happened in the account on those days.",
        ],
        ask=[
            "Which account it is, when the document doesn't say.",
            "Any figure that is unclear, before you send it. If it stays unclear, leave it empty "
            "and name the field in `unclear`. Never guess it: such a row can't be saved.",
            "Whether the document lists everything that happened in its period.",
        ],
        checks=[
            "The day: list_accounts says on which days a row may be added to each account. On "
            "other days the official report of those days is needed.",
            "That a trade's amount is the units times the price, within 0.5%.",
            "That an account whose cash is outside it gets no deposit or withdrawal.",
            "Whether a row looks like a movement tik already has: the same direction, currency "
            "and amount, at most 10 days apart. The person says whether it is the same one.",
            "That a total the document states is what its rows come to.",
            "A property's rows can't be sent yet.",
        ],
        how="Send them with stage_rows. They wait on Data in tik, where the person sees each row "
        "beside its source, answers what tik asks, can leave rows out, and saves them. They can't "
        "change a row there: to correct one, send the whole batch again with `replaces`, before "
        "the person has answered anything about it.",
    ),
    "answers": Instructions(
        about="answers",
        send=[
            "For a question of list_open_questions: which of its answers is right, why, and where "
            "that is written (such as an email of the bank, with its date).",
            "Tags for a security the portfolio holds, when the person asks for them: each is a "
            "short label of their own, such as a theme or a goal. They are added to those it has.",
        ],
        ask=["What happened, when no document says. An answer changes the person's figures."],
        checks=[
            "That the question is still open and takes that answer.",
            "That the security of a tag is one the portfolio holds.",
            "When a person approves it: that the question still reads as it was shown to them.",
        ],
        how="Send it with propose_answers. It then waits on Data in tik, beside its question, "
        "until someone who manages the portfolio approves or declines it there; until then it "
        "counts nowhere. One answer waits per question: another of yours replaces it. One that was "
        "declined isn't sent again unless the person asks. list_prepared says what became of it.",
    ),
    "security_facts": Instructions(
        about="security_facts",
        send=[
            "For a security that list_missing names, or whose data in tik is wrong: its ticker on "
            "Yahoo Finance, its currency, its price on a day, a split, a fund's whole yearly fee "
            "in percent, what a fund invests in, or its class, region, style and manager.",
            "A price with its day and its unit: whole shekels or dollars, or hundredths (agorot, "
            "pence), as the page states it.",
            "A link to the page that states it: the fund's or the exchange's own page, or a "
            "prospectus. It starts with https:// and opens for anyone, without signing in. Read "
            "only pages whose terms allow it; otherwise the person opens them.",
        ],
        ask=["For the document or the page, when you can't read one that states it."],
        checks=[
            "That the portfolio holds the security, and that tik doesn't have this value already.",
            "That the value is one tik can keep: a ticker's form, a figure in its range, a class "
            "from its list.",
        ],
        how="Send it with suggest_security_facts. A security is shared by everyone who uses this "
        "tik, so its admin accepts or declines it, and until then it counts nowhere. The admin "
        "sees the value and the link, and not who sent it or why, so never put anything about the "
        "person in a link. list_prepared says what became of it, which can take a day or two. One "
        "that was declined isn't sent again without another source.",
    ),
}


def _text(i: Instructions) -> str:
    parts = [
        ("What to send", i.send),
        ("What to ask the person", i.ask),
        ("What tik checks", i.checks),
    ]
    lists = [f"{title}:\n" + "\n".join(f"- {line}" for line in lines) for title, lines in parts]
    return "\n\n".join([*lists, f"How it gets into tik: {i.how}"])


def get_instructions(
    about: Annotated[
        About,
        Field(
            description="reports: an institution's own files. rows: movements read from another "
            "document. answers: tik's open questions. security_facts: a security's ticker, price, "
            "fee or class"
        ),
    ],
) -> Annotated[CallToolResult, Instructions]:
    found = TEXTS[about]
    return answer(found, _text(found))
