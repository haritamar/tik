"""The connector keeps up with the app (docs/plan/21, "Tests that bind it"): every route that
changes something and every question Data asks has a connector tool, or an entry here that says why
not. An entry that is no longer true fails too: when the tool it names is built, move it."""

from __future__ import annotations

import inspect
import re
from typing import get_args

from tik import waiting
from tik.api.main import create_app
from tik.api.schemas import ImportPatch
from tik.connector import questions
from tik.connector.tools import TOOLS

# operationId -> the connector's tool that does it, or prepares it for a person to approve.
BUILT: dict[str, str] = {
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
    "updateImport": "propose_answers",  # an unknown action's type
    "setSecurityTags": "propose_answers",
    "createTag": "propose_answers",
    "suggestSecurityFact": "suggest_security_facts",
    "updateSecurity": "suggest_security_facts",
    "addSecurityPrice": "suggest_security_facts",
    "addSecuritySplit": "suggest_security_facts",
    "setFundDetails": "suggest_security_facts",
    "setClassification": "suggest_security_facts",
    "updateAccount": "update_account",  # its name and expected report only
}

# operationId -> the tool that will, and the issue that builds it.
PLANNED: dict[str, tuple[str, int]] = {
    "addPropertyValue": ("stage_property_values", 305),
    "saveComparableSales": ("stage_comparable_sales", 306),
}

UNDO = "takes back what a person decided: only they do, in tik"
DELETE = "deletes: never through the connector"
SIGN_IN = "the person's own sign-in, profile, keys or devices"
ACCESS = "members and access: never through the connector"
REPORT = "an official file: the person adds the institution's own, and an assistant never sends one"
ADMIN = "only an admin does it, and a token never sees what an admin alone sees"
CONNECTOR = "the connector's own pages: an assistant can't approve or change its own access"
PROPERTY = "a property's own details, which the person enters; an assistant sends values and rows"
EXEMPT: dict[str, str] = {
    "startRebuild": ADMIN,
    "answerCurrencyQuestion": ADMIN,
    "answerSecurityQuestion": ADMIN,
    "undoSecurityAnswer": ADMIN,
    "answerSuggestion": ADMIN,
    "undoSuggestionAnswer": ADMIN,
    "signOut": SIGN_IN,
    "signOutEverywhere": SIGN_IN,
    "updateMe": SIGN_IN,
    "saveKeys": SIGN_IN,
    "removeKeys": SIGN_IN,
    "addDevice": SIGN_IN,
    "setDeviceKind": SIGN_IN,
    "getDeviceStatus": SIGN_IN,
    "removeDevice": SIGN_IN,
    "createPortfolio": "a token belongs to one portfolio that exists",
    "updatePortfolio": "the portfolio's name and language, which the person sets",
    "createAccount": "an account is made by its first file, or by the person",
    "createFeedback": "feedback is the person's own words",
    "reportClientCrash": "the app reports its own errors",
    "deleteFeedback": DELETE,
    "declineKeptFile": DELETE,
    "commitPriceFile": REPORT,
    "commitTrackFile": REPORT,
    "uploadImports": REPORT,
    "createUploadUrl": REPORT,
    "stageFromBucket": REPORT,
    "fetchReport": "fetches with the person's own keys, when they ask for it",
    "discardImport": DELETE,
    "answerAddedRows": "what a person answers about rows an assistant sent: never the assistant",
    "removeAddedRows": DELETE,
    "removeSecuritySplit": UNDO,
    "clearFundDetails": UNDO,
    "undoQuiet": UNDO,
    "undoSplit": UNDO,
    "undoTransferAnswer": UNDO,
    "undoTrackLink": UNDO,
    "undoClosed": UNDO,
    "refreshMarketData": "market data is fetched by tik's own job, and no tool fetches any",
    "renameTag": "changes a tag on every security that has it: the person does, in tik",
    "deleteTag": DELETE,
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
    "previewComparableSales": "saves nothing: the form's preview before saveComparableSales",
    "readSalesFile": "saves nothing: reads a file into that form",
    "createProperty": PROPERTY,
    "updateProperty": PROPERTY,
    "checkPropertyAddress": PROPERTY,
    "answerPropertyAddress": PROPERTY,
    "dismissMortgageNotices": "only hides a suggestion on Data: the person's own choice",
    "updatePropertyValue": "changes a value a person entered or approved: they do, in tik",
    "deletePropertyValue": DELETE,
    "deleteProperty": DELETE,
    "agreeToConnect": CONNECTOR,
    "declineToConnect": CONNECTOR,
    "updateConnection": CONNECTOR,
    "disconnect": CONNECTOR,
    "approveProposals": CONNECTOR,
    "declineProposal": CONNECTOR,
    "undoAssistantChange": CONNECTOR,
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
NOT_ASKED = {
    "getHealth": "whether the server runs",
    "listRebuildNotes": "a rebuild is never through the connector",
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
    "labels": "unknown_action",
}

# What the person is asked about a file that waits: field of `ImportPatch` -> the tool, or why none.
OF_A_FILE = {"mappings": "list_open_questions"}
NOT_OF_A_FILE = dict.fromkeys(
    ("account_id", "new_account", "period", "as_of", "row_dates"),
    "asked beside the file's preview, with what the file says: the person who adds it answers",
)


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


def test_every_change_has_a_tool_or_a_reason() -> None:
    changing, _ = operations()
    entries = [*BUILT, *PLANNED, *EXEMPT]
    assert len(entries) == len(set(entries)), "an entry is in two lists"
    assert changing - set(entries) == set(), "a new route: give it a tool, or say why it has none"
    assert set(entries) - changing == set(), "these routes are gone"
    assert all(EXEMPT.values())


def test_the_planned_tools_arent_built_and_the_built_ones_are() -> None:
    names = {t.name for t in TOOLS}
    assert {tool for tool, _ in PLANNED.values()} & names == set(), "built: move it to BUILT"
    assert set(BUILT.values()) <= names
    assert set(ASKED.values()) | set(OF_A_FILE.values()) <= names


def test_every_question_data_asks_is_listed() -> None:
    _, reading = operations()
    of_data = {
        name for path, name in reading.items()
        if path.startswith(("/api/health", "/api/admin")) or path == "/api/properties"
    }  # fmt: skip
    assert ASKED.keys() & NOT_ASKED.keys() == set()
    assert of_data == ASKED.keys() | NOT_ASKED.keys()
    assert set(ImportPatch.model_fields) == OF_A_FILE.keys() | NOT_OF_A_FILE.keys()


def test_every_kind_of_question_is_listed() -> None:
    """`tests/api/test_connector_reading.py` asks one of every kind, and compares them to Data's."""
    assert set(KEYS.values()) == set(get_args(questions.Kind))
    keys = set(re.findall(r'f"([a-z_]+):\{', inspect.getsource(waiting)))
    # Three are an admin's, and a whole file that waits isn't a question.
    assert keys == KEYS.keys() | {"claim", "currency", "suggestion", "import"}
