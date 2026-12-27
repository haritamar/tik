"""`get_instructions`: what an assistant has to know before it prepares a kind of data. The issues
that let an assistant send a kind write its tool into the text here, and add the kinds they need
(docs/plan/21-connector-for-ai-assistants.md, "Tools"). Nothing here may tell an assistant to
collect data from a website whose terms forbid it."""

from __future__ import annotations

from typing import Annotated, Literal

from mcp_types import CallToolResult
from pydantic import Field

from tik.analytics.comparable_sales import ENOUGH
from tik.connector.calling import ToolAnswer, answer
from tik.db.enums import PropertyItem, PropertyValueKind
from tik.importers.manual import CURRENCIES

About = Literal[
    "reports",
    "rows",
    "accounts",
    "properties",
    "property_rows",
    "property_values",
    "comparable_sales",
    "mortgage",
    "answers",
    "security_facts",
]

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
# The same of a property's.
PROPERTY_ROW_ACTIONS = {
    PropertyItem.RENT: "rent a tenant paid, before any deduction, on the day it was collected",
    PropertyItem.MANAGEMENT_FEE: "a property manager's fee",
    PropertyItem.REPAIR: "a repair or upkeep, which keeps the property as it was: a running cost",
    PropertyItem.INSURANCE: "its insurance",
    PropertyItem.PROPERTY_TAX: "municipal (arnona) or county tax on the property itself, never "
    "tax on income: a running cost",
    PropertyItem.INCOME_TAX: "income tax on its rent, on the day it was paid: a tax, and no "
    "running cost",
    PropertyItem.INCOME_TAX_REFUND: "income tax on its rent that was given back, on the day it was "
    "received",
    PropertyItem.ACCOUNTING: "bookkeeping, or the fee for preparing a tax return about it",
    PropertyItem.OTHER_COST: "any other running cost, such as a building committee's",
    PropertyItem.IMPROVEMENT: "a renovation or an addition: money put into the property, which "
    "raises its value by the same amount",
    PropertyItem.PURCHASE_COSTS: "a cost of buying it beside the price: a lawyer, an agent, "
    "purchase tax",
    PropertyItem.PURCHASE_PAYMENT: "a payment of its price",
    PropertyItem.WITHDRAWAL: "what a manager paid out to the owner",
    PropertyItem.DEPOSIT: "what the owner sent a manager",
}
# A property's dated values, by kind.
PROPERTY_VALUE_KINDS = {
    PropertyValueKind.APPRAISAL: "an appraiser's valuation",
    PropertyValueKind.TAX_ASSESSMENT: "what a tax authority valued it at",
    PropertyValueKind.PURCHASE: "the price it was bought for, without the costs of buying",
    PropertyValueKind.KNOWN_VALUE: "another value that a document states",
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
            "The institution's own file, exactly as it was downloaded or came by email, with "
            "send_file: every report of a broker, a pension fund or a bank that tik reads, "
            "and the Tax Authority's file of homes sold. A fund's or a bond's old prices are taken "
            "only from tik's admin, as they are shared.",
            "Never retype a report, change its file or make one that looks like it. A property's "
            "mortgage at a bank whose files tik doesn't read is the one exception: read mortgage "
            "for it.",
            "list_missing says which reports are overdue and which days no report covers.",
            "Where list_accounts says that tik can fetch an account's report itself, no file: ask "
            "tik to, with fetch_report.",
        ],
        ask=[
            "For the file, when you can't find it: the transactions report from the day after the "
            "account's data ends to today, and a holdings report of today where the institution "
            "gives one. They download it themselves, or give it to you.",
            "Never for the keys or the password of an institution. The person saves their keys in "
            "Settings in tik, and starts the first fetch of an account there.",
            "To open a file that has a password themselves, and to save a copy without it: tik "
            "can't open it.",
        ],
        checks=[
            "Which institution and account the file is of, and the period it covers. What the file "
            "doesn't say, tik asks: list_open_questions has it, and propose_answers answers it "
            "for the person to approve.",
            "Whether it has the same file already.",
            "That the movements lead to the holdings the institution reports.",
        ],
        how="Call send_file for an address, and send the file there with your own tools, "
        "unchanged. It then waits on Data in tik, where the person sees what it changes and "
        "approves it. So does a report that fetch_report had tik fetch. list_prepared says what "
        "tik made of either. Where you can't send a file "
        "(ChatGPT can't, for one), the person adds it on Data in tik themselves.",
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
            "Which account it is, when the document doesn't say. For one that tik doesn't have, "
            "read accounts first.",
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
            "A property's rent, its costs and the income tax on its rent have actions of their "
            "own: read property_rows for them.",
        ],
        how="Send them with stage_rows. They wait on Data in tik, where the person sees each row "
        "beside its source, answers what tik asks, can leave rows out, and saves them. They can't "
        "change a row there: to correct one, send the whole batch again with `replaces`, before "
        "the person has answered anything about it.",
    ),
    "accounts": Instructions(
        about="accounts",
        send=[
            "An account that list_accounts doesn't list and that no official report can make, with "
            "propose_account: its institution, and a short name the person will know it by. Give "
            "two accounts at one institution different names.",
            "At Spark also its kind: gemel, gemel_lehashkaa, hishtalmut or brokerage. Every other "
            "institution has one kind, so leave it out there.",
            "Its number, where the document states one, exactly as the institution's own report "
            "writes it. At Otsar Ha-Hayal that is the branch, a dash and the account, such as "
            "123-456789. tik finds the account of a report added later by it. Leave it "
            "out when it is unclear: tik then asks the person which account such a report is of.",
            "Why, in the person's language, and which document says it, in `source`.",
        ],
        ask=[
            "Whether they can download the institution's own report. If so, send that file with "
            "send_file, or they add it in tik: it makes the account, and nothing has to be "
            "proposed.",
            "Which kind it is, at Spark, when the document doesn't say. It decides which total the "
            "account counts in, so never guess it.",
            "Whether it is an account tik already has, when the name or the number is alike.",
            "The number, when the document shows only a part of it.",
        ],
        checks=[
            "That the institution is one tik knows, and that the kind fits it.",
            "Whether the portfolio has an account at the institution with the same name, or with "
            "what may be the same number: the person then says that it is another one, or declines "
            "yours. Two can't have exactly the same number.",
            "An account at Kraken takes no rows, as its API gives every movement: the person "
            "connects it in tik.",
        ],
        how="It waits on Data in tik until someone who manages the portfolio approves or declines "
        "it. After it is approved, list_prepared gives its id: then send its movements with "
        "stage_rows. To correct one that waits, send it again with the same institution and name; "
        "when one of those was wrong, the person declines the first. Its portfolio "
        "group is the person's own to set in tik. tik has no way to remove an account, so check "
        "the details with the person first.",
    ),
    "properties": Instructions(
        about="properties",
        send=[
            "A property that list_accounts doesn't list, with propose_property: a short name, the "
            "country, whether it is rented or lived in, and what it starts from.",
            "What it starts from: the purchase, with its day and price as the contract states "
            "them, without the costs of buying. When the purchase isn't known, a value of a day.",
            "Where known, also the city, the street with the house number, the size in square "
            "metres, and whether it has a mortgage. In Israel the city chooses the house-price "
            "index that carries its value.",
            "In the United States also the metropolitan area, as `house_price_index`: its "
            "house-price index carries the value, which otherwise stays flat. Give the city and "
            "the state, such as `Austin, TX`, and tik answers with the names it lists. In Israel "
            "send `national` there, only for a town that tik says it doesn't know.",
            "In Israel, where the purchase contract or a land-registry extract states them, also "
            "the block, the parcel and the sub-parcel, as `land_parcel`: tik then knows which "
            "sales are in the same building.",
            "What a document says of a property that is in tik, with propose_property_details: "
            "only the details that differ, all of them in one call.",
            "Why, in the person's language, and which document says it, in `source`.",
        ],
        ask=[
            "Whether it is rented out or lived in, when they didn't say. It decides whether the "
            "property has a return, so never guess it.",
            "Whether it has a mortgage, when no document says it. If they don't answer, leave it "
            "out.",
            "Whether it is a property tik already has, when the name or the address is alike.",
            "Which metropolitan area it is in, when the address doesn't tell you which of those "
            "tik lists it is.",
            "For a property in Israel, if they want tik to keep it: the link to the page of its "
            "address on nadlan.gov.il, or of its street or neighbourhood where the address has few "
            "sales, for `sales_link`. They open the site, find the page and copy the link "
            "themselves. Never open, read or search that website yourself, not in a "
            "browser either, and never make up a link.",
            "The price in shekels in Israel, or in dollars in the United States, when the document "
            "states another currency. Never convert one yourself.",
            "Any day or figure that is unclear, before you send it.",
        ],
        checks=[
            "That tik knows the town, for a property in Israel, or the metropolitan area.",
            "That a link is to the page of an address, a street or a neighbourhood on "
            "nadlan.gov.il. tik keeps only which of them it is and its number, and never opens it.",
            "That the day has come, and that the price and the size are possible.",
            "Whether the portfolio has a property with the same name or address: the person then "
            "says that it is another one, or declines yours.",
            "When a person approves details: that the property still reads as it was shown to "
            "them.",
        ],
        how="It waits on Data in tik until someone who manages the portfolio approves or declines "
        "it. After a new property is approved, list_prepared gives its id: then send its rent, its "
        "costs of buying and the payments of its price (property_rows), other values "
        "(property_values) and its mortgage's documents (mortgage). To correct one that waits, "
        "send it again: a new property under the same name. Removing a property or a detail is "
        "done only in tik.",
    ),
    "property_rows": Instructions(
        about="property_rows",
        send=[
            "A property's rent and costs, as a document states them, with the property's id from "
            "list_accounts as `account_id`.",
            "For each: its date, its action, `through`, its currency and its amount, always "
            "positive.",
            "The currency is the property's own. For a property in dollars, these can also be in "
            "shekels, when the document states shekels and the owner paid or received them "
            "directly: management_fee, repair, insurance, property_tax, accounting, other_cost, "
            "income_tax, income_tax_refund and purchase_costs. Send the shekels as they are, and "
            "tik converts them at the rate of their day.",
            "Actions: " + "; ".join(f"{k}: {v}" for k, v in PROPERTY_ROW_ACTIONS.items()) + ".",
            "`through` says whose hands the money went through: owner when the owner paid or "
            "received it directly, manager when a property manager did for them. deposit, "
            "withdrawal and purchase_costs go one way only and need none. A purchase_payment is "
            "the owner's, or the mortgage's (mortgage) when the loan paid it.",
            "Rent: the whole rent, and what was taken off it as rows of their own. One row for "
            "each payment, never a year's rent divided by months.",
            "A manager's statement: every line of it through manager: the rent, the fee, each "
            "repair or bill they paid, and the payout as withdrawal, on the day it was paid. Send "
            "the period, the totals it states (all money in, all money out, the payout, the cash "
            "at the start and at the end) and how many rows you see. A bill the owner paid isn't "
            "in it.",
            "Money a manager sent the owner, seen in a bank's line or an email, is a withdrawal "
            "and never rent: the rent itself is in the manager's statement, and would count twice.",
            "Insurance: the premium that was paid, on the day it was paid, not the sum insured. "
            "One paid in instalments is a row for each payment.",
            "Accounting: the bill for this property's books or tax return.",
            "Income tax on the rent: one row for each payment, with the tax year and the country "
            "in `note`, such as: 2025, Israel. Tax that a manager withheld goes through manager, "
            "beside the whole rent.",
            "Repairs: what was paid, on the day of the payment (the bill's day when that isn't "
            "known, and say so in `note`), with VAT.",
            "All of the costs of buying in one batch, and all payments of the price in one: they "
            "count instead of those the person typed in tik, not beside them.",
            "Where each was read, in `source_text`, and what the document is, in `source`, such "
            "as: insurance bill, email of 03/05.",
            "No `covers`: a bill says nothing of the days around it.",
            "Never a mortgage's payment: it is no cost of the property, and tik counts it from the "
            "bank's documents. Read mortgage for them.",
        ],
        ask=[
            "Which property it is, when the document doesn't say.",
            "Who paid or collected it, the owner or a manager, when the document doesn't say. "
            "The two count differently, so never guess it.",
            "Whether a work on the property kept it as it was (repair) or put money into it "
            "(improvement), when it isn't plain. The two have opposite effects on the return. If "
            "it stays unclear, name `action` in `unclear`: the row then can't be saved.",
            "How much of an income tax payment or refund is for this property's rent, when it also "
            "covers other income or another property. Never split it yourself.",
            "Any figure or day that is unclear, before you send it.",
        ],
        checks=[
            "That the property has a value, and that no row is from before its first one, or "
            "before its purchase. Only a cost of buying and a payment of the price may be: "
            "send the day they were paid, and tik counts them on the purchase day "
            "(in the return since the start, on the day they were paid).",
            "That every amount is in the property's own currency, but for those that can be in "
            "shekels. Never convert one yourself: when the document states another currency, tell "
            "the person that tik can't take that row.",
            "Whether a row looks like a movement tik already has: money the same way, in the same "
            "amount, at most 10 days apart, or 45 for what seldom comes every month (a repair, an "
            "improvement, property tax, income tax or its refund, accounting, a deposit, the costs "
            "and payments of buying), as a bill and a manager's statement can both have it. The "
            "person says whether it is the same one. Rent, a manager's fee and payout, insurance "
            "and other costs keep the 10 days, so don't send a statement's rows twice.",
            "That a total the document states is what its rows come to. Money in, money out and "
            "cash are of what a manager holds, so for a bill send no total or its action's.",
            "That more doesn't leave a manager's cash than came in, and that the payments of the "
            "price don't come to more than the price.",
        ],
        how="Send them with stage_rows. They wait on Data in tik until the person checks and "
        "saves them, and nothing saved before is replaced. For what it was worth on a "
        "day, read property_values, and for what similar homes sold for, comparable_sales.",
    ),
    "property_values": Instructions(
        about="property_values",
        send=[
            "What a property was worth on a day, as a document states it, with the property's id "
            "from list_accounts as `account_id`.",
            "For each: its date, its kind, the property's own currency and its amount, for the "
            "whole property.",
            "Kinds: " + "; ".join(f"{k}: {v}" for k, v in PROPERTY_VALUE_KINDS.items()) + ".",
            "The date is the day the value is of (an appraisal states it, often some days before "
            "it was signed). When only the month is stated, give its first day with `month_only`.",
            "An appraisal can state several figures, such as the value of the land, or a value "
            "for a quick sale: send only the market value as it is.",
            "Where it was read, in `source_text`, and what the document is, in `source`.",
            "For a value that is saved with a wrong day, kind or amount: only what is wrong, with "
            "the value's id from list_accounts, why, and which document shows it. A purchase or "
            "another value that tik doesn't have is a new value, never a correction to another.",
        ],
        ask=[
            "Which property it is, when the document doesn't say.",
            "Which day the value is of, when the document gives only the day it was written.",
            "Any figure that is unclear, before you send it. If it stays unclear, leave it empty "
            "and name the field in `unclear`: it then can't be saved.",
        ],
        checks=[
            "That the amount is in the property's own currency. Never convert one yourself.",
            "That no value is on a day that hasn't come, or before the purchase.",
            "That the property has one purchase: a second one is refused.",
            "Whether the property has a value of the same kind and day. It is never replaced: the "
            "person leaves yours out. When theirs is wrong, suggest a correction to it.",
            "A correction is checked as the property's own form checks it. When a purchase becomes "
            "another kind, the costs of buying and the payments of the price that were typed in "
            "that form go with it.",
        ],
        how="Send new ones with stage_property_values. They wait on Data in tik until the person "
        "checks and saves them. To correct a saved one, send propose_value_correction: Data shows "
        "it beside the value as it is, until someone who manages the portfolio approves or "
        "declines it. If the value changes or is deleted meanwhile, the suggestion ends. The "
        "person can also change a value in the property's own form, and only they delete one. "
        "What similar homes sold for is sent as comparable_sales: an average of it isn't "
        "an appraisal.",
    ),
    "comparable_sales": Instructions(
        about="comparable_sales",
        send=[
            "Sales of homes similar to one property, near it, with the property's id from "
            "list_accounts as `account_id`. tik computes the estimate from them: send only what "
            "the source says, never an estimate or an average of your own.",
            "For each: its date, its price and its size in square metres.",
            "Where the source states them, also the rooms, the floor, the building year, the type "
            "of home and the share that was sold.",
            "In Israel, where the source states them, also the block, the parcel and the "
            "sub-parcel of each home sold, as `land_parcel` (10001-20-3): tik marks the sales in "
            "the property's own building, and asks about one of the same home, which may be the "
            "person's own purchase. Never look them up from an address.",
            f"At least {ENOUGH} sales, better 5 to 10.",
            "Prefer sales in the same building or street, then nearby; of a similar size, number "
            "of rooms and type; and recent ones. Don't choose them by their price.",
            "The price is the full price that was paid, in the property's own currency, and never "
            "an asking price or a price per square metre.",
            "A share: when only a part of the ownership was sold, send the price of that part, its "
            "`share` (0.5 for a half), and the size of the whole home. A home that several owners "
            "sold on one day can be listed as several sales: send it as one, with the prices and "
            "the shares added up.",
            "The line each was read from, in `source_text`, and where the person got them, in "
            "`source`.",
        ],
        ask=[
            "For the sales themselves: the person looks them up and gives them to you, such as a "
            "copy or a picture of the list.",
            "For a property in Israel, such sales are published on nadlan.gov.il. Give the person "
            "the property's link from list_accounts (`sales_link`), for them to open and look at "
            "themselves; without one they can search for the address there. Never open, read or "
            "search that website yourself, not in a browser either: its terms of use forbid "
            "automated access.",
            "The same goes for any other website whose terms forbid collecting data from it: the "
            "person opens it.",
            "For the property's own size, when list_accounts has none: send it with "
            "propose_property_details.",
            "Any date, size, price or share that is unclear, before you send it. If it stays "
            "unclear, leave it empty and name it in `unclear`: that sale then can't count.",
        ],
        checks=[
            "That there are enough sales, in the property's own currency. Never convert one.",
            "What a person is asked about: a price that looks like a price per square metre, a "
            "price per square metre far from the others', a size far from the property's, the same "
            "sale twice, two parts of one home sent apart, and a sale of the property itself. When "
            "that is the person's own purchase, leave it out.",
            "That the property has no estimate from sales of the same day.",
        ],
        how="Send them with stage_comparable_sales. They wait on Data in tik with tik's estimate, "
        "where the person answers what tik asks, can leave sales out, and saves the estimate as "
        "the property's value of that day. The Tax Authority's own file of deals is different: tik "
        "reads it itself, so send the file with send_file, or the person adds it on Data, and "
        "never retype it.",
    ),
    "mortgage": Instructions(
        about="mortgage",
        send=[
            "What a bank's document says of the mortgage of one property, with the property's id "
            "from list_accounts as `account_id`. One document at a time, of any bank, in shekels.",
            "First, the bank: tik reads the yearly statements and the monthly notices of Otsar "
            "Ha-Hayal itself. Send that PDF with send_file, or the person adds it on Data: it is "
            "better than its figures, and replaces what you sent of the same loan and year, or "
            "month.",
            "A yearly statement (`statement`): the year, the day the balance is of, and for each "
            "loan its whole number, what was paid in each month and in all, what the payments were "
            "made of (principal, interest, the indexation of each, other payments, early repayment "
            "fees, late interest) and their total, and what is owed at the year's end (principal, "
            "indexation, arrears, late interest) and its total.",
            "A monthly notice (`notice`): the bank account's number, the month, and the housing "
            "loans' interest and fees. The account's own fees and interest aren't the mortgage's.",
            "Every figure as it is printed, each with the words it was read from in "
            "`source_text`. 0 only when the document prints 0, leaves it blank, or has no such "
            "line while its total is the sum of the others.",
            "What the document is, in `source`, without a loan's or an account's number.",
        ],
        ask=[
            "Which property it is, when the document doesn't say.",
            "For the bank's yearly statement of the mortgage, when all they have is a loan "
            "contract, a repayment schedule or a balance on another day: none of those can be "
            "sent, and never work out a figure from them.",
            "For a figure that the document lacks, or a loan's number that is partly hidden: "
            "another document of the bank may have it. Never fill it in.",
            "Any figure that is unclear, before you send it. If it stays unclear, leave it empty "
            "with `unclear`: the document is then shown to the person, and can't be saved.",
        ],
        checks=[
            "That each loan's months add up to their total, the parts to theirs, that the two "
            "totals agree, and that the balance is the sum of its parts. If they don't, a figure "
            "was misread, or the document splits them otherwise: never change one to make it fit.",
            "That the balance is of the last day of the payments' year, and that the year, or the "
            "month, has ended.",
            "That a notice's interest is the total of its own table.",
            "Whether tik has the bank's own file of the same loan and year, or of the same bank "
            "account and month: that one stays, and yours can't be saved.",
            "Whether another property has the same loan: the person is warned.",
        ],
        how="Send it with stage_mortgage. It waits on Data in tik until the person has compared it "
        "with the document and saves it; they can't change a figure there, so to correct one send "
        "the document again with `replaces`. What it gives is marked in tik as read by an "
        "assistant. list_missing says which years and months are missing.",
    ),
    "answers": Instructions(
        about="answers",
        send=[
            "For a question of list_open_questions: which of its answers is right, why, and where "
            "that is written (such as an email of the bank, with its date).",
            "For a file that waits, what the document or email it came with says: which account it "
            "is of, the days it was exported for, the day its holdings are of, or the day of a row "
            "it gives only a period for. Several can be answered in one call.",
            "For a file's row that looks like one an assistant added before: whether the two are "
            "the same movement, when you can read the document that each is from. A movement that "
            "happened twice is two. Give both rows of a conversion the same answer.",
            "Tags for a security the portfolio holds, when the person asks for them: each is a "
            "short label of their own, such as a theme or a goal. They are added to those it has.",
            "A new name for one of those tags (`tag_names`), or a new name or language for the "
            "portfolio itself (`portfolio`), when the person asks for it.",
            "Whether the address that tik found is the property's, when a document or the person "
            "says it, and an address to look up again: list_open_questions asks both.",
            "Missing mortgage notices to stop suggesting (`stop_suggesting_notices`), when the "
            "bank or the person says that they can't be had. All that list_missing names for the "
            "property are meant, and a later one is suggested again.",
        ],
        ask=[
            "What happened, when no document says. An answer changes the person's figures.",
            "Which days they exported a file for, when nothing says it: its first and last "
            "transaction don't, and a file counts as complete for its whole period.",
            "Which kind a new account for a file is, when the question asks for it.",
        ],
        checks=[
            "That the question is still open and takes that answer.",
            "That a file's period holds all its rows, and that no day is still to come.",
            "That the security of a tag is one the portfolio holds.",
            "When a person approves it: that the question still reads as it was shown to them.",
        ],
        how="Send it with propose_answers. It then waits on Data in tik, beside its question, "
        "until someone who manages the portfolio approves or declines it there; until then it "
        "counts nowhere. One answer waits per question: another of yours replaces it. One that was "
        "declined isn't sent again unless the person asks. list_prepared says what became of it. "
        "An answer about a file only settles that question: the person then checks what the file "
        "changes and saves it in tik.",
    ),
    "security_facts": Instructions(
        about="security_facts",
        send=[
            "For a security that list_missing names, or whose data in tik is wrong: its ticker on "
            "Yahoo Finance, its currency, its price on a day, a split, a fund's whole yearly fee "
            "in percent, what a fund invests in, or its class, region, style and manager.",
            "For a security whose ticker list_missing says isn't known, instead of a ticker: that "
            "it is a bond (`kind`), or that Yahoo Finance has no ticker for it (`no_ticker`), and "
            "only after you looked it up by its name and its ISIN or number. A bond is a `kind`, "
            "not a `no_ticker`. The link is to a page that shows what the security is.",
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
            "When you say that a security is a bond or has no ticker: that tik asks for its "
            "ticker now.",
        ],
        how="Send it with suggest_security_facts. A security is shared by everyone who uses this "
        "tik, so its admin accepts or declines it, and until then it counts nowhere. The admin "
        "sees the value and the link, and not who sent it or why, so never put anything about the "
        "person in a link. list_prepared says what became of it, which can take a day or two. One "
        "that was declined isn't sent again without another source. When you find that one "
        "you sent was wrong while it waits, or a better source, send the right one with "
        "`replaces`, or take it back with withdraw_suggestion.",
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
            description="reports: an institution's own files, which you send as they are. "
            "rows: movements read from another document. "
            "accounts: an account that no report makes. "
            "properties: a new property, or its address, size, use, mortgage and house-price "
            "index. "
            "property_rows: a property's rent, the income tax on it, costs and managers' "
            "statements. "
            "property_values: what a property was worth on a day, or a saved value that is wrong. "
            "comparable_sales: what "
            "similar homes near it sold for. mortgage: a bank's yearly statement or monthly "
            "notice of a property's mortgage. answers: tik's open questions. "
            "security_facts: a security's ticker, price, fee or class"
        ),
    ],
) -> Annotated[CallToolResult, Instructions]:
    found = TEXTS[about]
    return answer(found, _text(found))
