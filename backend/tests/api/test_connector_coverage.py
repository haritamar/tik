"""The connector keeps up with the app (AGENTS.md, "Product principles"; docs/plan/21, "Tests that
bind it"): every route that changes something and every kind of document tik reads has a connector
tool, an issue that builds or decides one, or a reason for having none. A reason is one of
`ONLY_IN_TIK`, which is the plan's list: "the person does it" isn't one. Every question Data asks
has the tool that lists it, or why none does. An entry for what is gone fails too, and so does an
issue's once the tool it names is built. Most issues name none, so the PR that closes one moves its
entries, and its review checks that."""

from __future__ import annotations

import inspect
import re
from collections.abc import Iterable
from typing import NamedTuple, get_args

from tik import waiting
from tik.api.main import create_app
from tik.api.schemas import AccountPatch, ImportPatch
from tik.api.upload_schemas import StagedFileOut
from tik.connector import questions
from tik.connector.tools import TOOLS
from tik.importers.detect import all_parsers

# operationId -> the connector's tool that does it, or prepares it for a person to approve.
BUILT: dict[str, str] = {
    "uploadImports": "send_file",
    "createUploadUrl": "send_file",
    "stageFromBucket": "send_file",
    "commitPriceFile": "send_file",
    "fetchReport": "fetch_report",
    "approveImports": "stage_rows",
    "commitImport": "stage_rows",
    "confirmQuiet": "propose_answers",
    "answerSplit": "propose_answers",
    "confirmTransferPair": "propose_answers",
    "confirmTransferArrival": "propose_answers",
    "setTransferOutcome": "propose_answers",
    "answerTrackLink": "propose_answers",
    "answerClosed": "propose_answers",
    "answerSameFund": "propose_answers",
    "answerKindQuestion": "propose_answers",
    "answerAddedRows": "propose_answers",  # of a manual file's; a batch's own rows, only a person
    "updateImport": "propose_answers",  # all it takes: `OF_A_FILE`
    "setSecurityTags": "propose_answers",
    "createTag": "propose_answers",
    "renameTag": "propose_answers",
    "updatePortfolio": "propose_answers",
    "checkPropertyAddress": "propose_answers",
    "answerPropertyAddress": "propose_answers",
    "dismissMortgageNotices": "propose_answers",
    "suggestSecurityFact": "suggest_security_facts",
    "withdrawSuggestion": "withdraw_suggestion",
    "updateSecurity": "suggest_security_facts",
    "addSecurityPrice": "suggest_security_facts",
    "addSecuritySplit": "suggest_security_facts",
    "setFundDetails": "suggest_security_facts",
    "setClassification": "suggest_security_facts",
    "addPropertyValue": "stage_property_values",
    "updatePropertyValue": "propose_value_correction",
    "saveComparableSales": "stage_comparable_sales",
    "createProperty": "propose_property",
    "createAccount": "propose_account",
    "updateProperty": "propose_property_details",
    "updateAccount": "update_account",  # what it may set: `OF_AN_ACCOUNT`
    "undoAssistantChange": "update_account",  # its `undo`
}


class Issue(NamedTuple):
    """The open issue that builds the tool, and the tool's name where the issue gives it."""

    number: int
    tool: str | None = None


# operationId -> the issue that builds its tool.
PLANNED: dict[str, Issue] = {}

# The only reasons for having no tool: what is done only in the app (docs/plan/21, "The same as
# the app"). A new one is a decision of the maintainer's, written in the plan first.
APPROVING = "approving, declining or undoing: only a person does, in tik"
ACCESS = "members and access, an assistant's own too"
SIGN_IN = "the person's own sign-in: their profile, keys and devices"
DELETING = "deletes or discards"
ADMIN = "a rebuild, or other work that only an admin does"
GROUP = "an account's portfolio group"
AUTO_SAVE = "saves fetched reports without asking"
PORTFOLIO = "a new portfolio: a connection is to one that the person chose"
FEEDBACK = "feedback about tik: the person's own words, to whoever runs it"
# Not an exception to the rule, which is about what a person enters, adds or answers.
NOTHING_ENTERED = "enters nothing: a form's preview, or the app's own report of a crash"
ONLY_IN_TIK = {
    APPROVING, ACCESS, SIGN_IN, DELETING, ADMIN, GROUP, AUTO_SAVE, PORTFOLIO, FEEDBACK,
    NOTHING_ENTERED,
}  # fmt: skip

EXEMPT: dict[str, str] = {
    "createPortfolio": PORTFOLIO,
    "createFeedback": FEEDBACK,
    "startRebuild": ADMIN,
    "answerCurrencyQuestion": ADMIN,
    "answerSecurityQuestion": ADMIN,
    "undoSecurityAnswer": ADMIN,
    "answerSuggestion": ADMIN,
    "undoSuggestionAnswer": ADMIN,
    "commitTrackFile": ADMIN,
    "refreshMarketData": ADMIN,
    "signOut": SIGN_IN,
    "signOutEverywhere": SIGN_IN,
    "updateMe": SIGN_IN,
    "saveKeys": SIGN_IN,
    "removeKeys": SIGN_IN,
    "addDevice": SIGN_IN,
    "setDeviceKind": SIGN_IN,
    "getDeviceStatus": SIGN_IN,
    "removeDevice": SIGN_IN,
    "updateMember": ACCESS,
    "removeMember": ACCESS,
    "inviteMember": ACCESS,
    "cancelInvitation": ACCESS,
    "acceptInvitation": ACCESS,
    "declineInvitation": ACCESS,
    "addPerson": ACCESS,
    "removePerson": ACCESS,
    "approveRequest": ACCESS,
    "refuseRequest": ACCESS,
    "agreeToConnect": ACCESS,
    "declineToConnect": ACCESS,
    "updateConnection": ACCESS,
    "disconnect": ACCESS,
    "deleteFeedback": DELETING,
    "declineKeptFile": DELETING,
    "discardImport": DELETING,
    "discardSentFile": DELETING,
    "takeBackPriceFile": DELETING,
    "removeAddedRows": DELETING,
    "deleteTag": DELETING,
    "deletePropertyValue": DELETING,
    "deleteProperty": DELETING,
    "approveProposals": APPROVING,
    "declineProposal": APPROVING,
    "removeSecuritySplit": APPROVING,
    "clearFundDetails": APPROVING,
    "undoQuiet": APPROVING,
    "undoSplit": APPROVING,
    "undoTransferAnswer": APPROVING,
    "undoTrackLink": APPROVING,
    "undoClosed": APPROVING,
    "previewComparableSales": NOTHING_ENTERED,
    "tryPropertyValue": NOTHING_ENTERED,  # what a value would change, saved nowhere
    "readSalesFile": NOTHING_ENTERED,  # fills that form; the file itself is in `DOCUMENTS`
    "reportClientCrash": NOTHING_ENTERED,
}

# Every kind of document tik reads (a parser's class, or a `kind` of `StagedFileOut` that has no
# parser) -> the tool that takes what it says, the issue that builds one, or one of `ONLY_IN_TIK`.
# All files come through one route, so only this asks about a new kind. When one holds figures that
# no tool takes, ask whether sending the file is enough: people have the same document from
# institutions tik doesn't read, which is why a mortgage's gets a tool of its own. For holdings and
# pension balances tik takes only the institution's own file, from a person too.
DOCUMENTS: dict[str, str | Issue] = {
    "ManualHistory": "stage_rows",
    "AddedRows": "stage_rows",
    "OtsarTransactions": "send_file",
    "OtsarHoldings": "send_file",
    "OtsarStatement": "send_file",
    "ExcellenceTransactions": "send_file",
    "ExcellenceHoldings": "send_file",
    "ExcellenceEndOfDay": "send_file",
    "SparkTransactions": "send_file",
    "SparkHoldings": "send_file",
    "KrakenLedgers": "send_file",
    "IbkrFlex": "send_file",
    "PhoenixYearly": "send_file",
    "PhoenixCurrent": "send_file",
    "PhoenixQuarterly": "send_file",
    "PhoenixPolicyYearly": "send_file",
    "ClalYearly": "send_file",
    "ClalQuarterly": "send_file",
    "ClalPolicyYearly": "send_file",
    "ClalPolicyQuarterly": "send_file",
    "OtsarMortgageYearly": "stage_mortgage",
    "OtsarMortgageNotice": "stage_mortgage",
    "AddedMortgage": "stage_mortgage",
    "prices": "send_file",
    "sales": "send_file",
    "tracks": ADMIN,
}

# What Data asks or lists: its route -> the tool that says it, or why none does.
ASKED = {
    "listQuietSuggestions": "list_open_questions",
    "listSplitQuestions": "list_open_questions",
    "listTransferSuggestions": "list_open_questions",
    "listTrackLinks": "list_open_questions",
    "listClosedQuestions": "list_open_questions",
    "listSameFundQuestions": "list_open_questions",
    "listKindQuestions": "list_open_questions",
    "getAccountsHealth": "list_missing",
    "listMissingData": "list_missing",
    "listPriceGaps": "list_missing",
    "listFundFeeQuestions": "list_missing",
    "listTrackFileSuggestions": "list_missing",
    "listProperties": "list_missing",  # what their mortgages ask for
}
# Why no tool lists it, in words: these routes only read, so the rule isn't about them.
NOT_ASKED = {
    "getHealth": "whether the server runs",
    "listRebuildNotes": ADMIN,
    "listConfirmedQuiet": "answers already given, to change them in tik",
    "getOpenCounts": "only counts what list_open_questions lists",
    "listCurrencyQuestions": ADMIN,
    "listSecurityQuestions": ADMIN,
    "listSuggestionQuestions": ADMIN,
}

# What a question's key starts with (`tik.waiting`) -> its kind in list_open_questions.
KEYS = {
    "quiet": "quiet_days",
    "split": "split_or_trade",
    "transfer": "transfer",
    "track": "pension_track",
    "closed": "closed_account",
    "fund": "same_fund",
    "kind": "what_security",
    "file_account": "file_account",
    "file_period": "file_period",
    "file_date": "file_date",
    "file_row_dates": "file_row_dates",
    "file_row_same": "file_row_same",
    "labels": "unknown_action",
    "address": "property_address",
}

# What the person is asked about a file that waits: field of `ImportPatch` -> the tool or the issue.
OF_A_FILE = dict.fromkeys(
    ("account_id", "new_account", "period", "as_of", "row_dates", "mappings"),
    "list_open_questions",
)
PLANNED_OF_A_FILE: dict[str, Issue] = {}
# What the person sets of an account: field of `AccountPatch` -> the tool, or why none.
OF_AN_ACCOUNT = {"display_name": "update_account", "report_cadence": "update_account"}
NOT_OF_AN_ACCOUNT = {"portfolio_group": GROUP, "auto_save_fetches": AUTO_SAVE}


def operations() -> tuple[set[str], dict[str, str]]:
    """The routes that change something, and the GET routes by path."""
    changing, reading = set(), {}
    for path, methods in create_app().openapi()["paths"].items():
        for method, operation in methods.items():
            if method == "get":
                reading[path] = operation["operationId"]
            else:
                changing.add(operation["operationId"])
    return changing, reading


def documents(parsers: Iterable[object]) -> set[str]:
    """Every kind of document tik reads: the parsers', and the files that have a reader apart."""
    apart = set(get_args(StagedFileOut.model_fields["kind"].annotation)) - {"report"}
    return {type(p).__name__ for p in parsers} | apart


def test_every_change_has_a_tool_or_a_reason() -> None:
    changing, _ = operations()
    entries = [*BUILT, *PLANNED, *EXEMPT]
    assert len(entries) == len(set(entries)), "an entry is in two lists"
    assert changing - set(entries) == set(), "a new route: give it a tool, or say why it has none"
    assert set(entries) - changing == set(), "these routes are gone"


def test_every_kind_of_document_has_a_tool_or_a_reason() -> None:
    read = documents(all_parsers())
    assert read - DOCUMENTS.keys() == set(), (
        "a new kind of document: which tool takes what it says?"
    )
    assert DOCUMENTS.keys() - read == set(), "tik no longer reads these"


def test_a_new_kind_of_document_is_noticed() -> None:
    class InventedReport:
        pass

    assert documents([*all_parsers(), InventedReport()]) - DOCUMENTS.keys() == {"InventedReport"}


def test_a_reason_is_one_the_plan_lists() -> None:
    names = {t.name for t in TOOLS}
    of_documents = {v for v in DOCUMENTS.values() if isinstance(v, str)} - names
    given = {*EXEMPT.values(), *NOT_OF_AN_ACCOUNT.values(), *of_documents}
    assert given <= ONLY_IN_TIK, "not a reason: name a tool or an issue"


def test_the_planned_tools_arent_built_and_the_built_ones_are() -> None:
    names = {t.name for t in TOOLS}
    issues = {*PLANNED.values(), *PLANNED_OF_A_FILE.values()}
    issues |= {v for v in DOCUMENTS.values() if isinstance(v, Issue)}
    assert {i.tool for i in issues} & names == set(), "built: name the tool instead of its issue"
    assert set(BUILT.values()) <= names
    assert {*ASKED.values(), *OF_A_FILE.values(), *OF_AN_ACCOUNT.values()} <= names


def test_every_question_data_asks_is_listed() -> None:
    _, reading = operations()
    of_data = {
        name for path, name in reading.items()
        if path.startswith(("/api/health", "/api/admin")) or path == "/api/properties"
    }  # fmt: skip
    assert ASKED.keys() & NOT_ASKED.keys() == set()
    assert of_data == ASKED.keys() | NOT_ASKED.keys()
    assert set(ImportPatch.model_fields) == OF_A_FILE.keys() | PLANNED_OF_A_FILE.keys()
    assert set(AccountPatch.model_fields) == OF_AN_ACCOUNT.keys() | NOT_OF_AN_ACCOUNT.keys()


def test_every_kind_of_question_is_listed() -> None:
    """`tests/api/test_connector_reading.py` asks one of every kind, and compares them to Data's."""
    assert set(KEYS.values()) == set(get_args(questions.Kind))
    keys = set(re.findall(r'f"([a-z_]+):\{', inspect.getsource(waiting)))
    # Three are an admin's, and a whole file that waits isn't a question.
    assert keys == KEYS.keys() | {"claim", "currency", "suggestion", "import", "sent"}
