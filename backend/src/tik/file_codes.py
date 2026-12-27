"""The codes a file's failure (or a result that isn't an import) can carry to the UI (old#635).

The frontend words each as `data.upload.<code>` in both languages; a code with no wording there
shows as "tik hit an unexpected error". Every place that builds such an answer uses a member of
this list: `FileErrorOut` and `FileApiError` (`tik/api/errors.py`) and `UnreadReportError` take
nothing else, so mypy refuses a bare string. `tests/test_file_codes.py` fails when a member isn't
worded, when a plain `ErrorOut` is built outside `errors.py`, or when a plain `ApiError` is given a
member's value as a string (a code that isn't listed here can't be told from a request's own). A
new code is added here first."""

from __future__ import annotations

from enum import StrEnum


class FileCode(StrEnum):
    UNRECOGNIZED_FILE = "unrecognized_file"
    SPREADSHEET_TOO_LARGE = "spreadsheet_too_large"
    PARSE_ERROR = "parse_error"
    IMPORT_ERROR = "import_error"
    VALUE_TOO_LONG = "value_too_long"
    INTERNAL_ERROR = "internal_error"
    ALREADY_IMPORTED = "already_imported"
    ALREADY_IMPORTED_RESTORED = "already_imported_restored"
    ALREADY_WAITING = "already_waiting"
    UPLOADER_LEFT = "uploader_left"  # the file's uploader no longer manages its portfolio
    FILE_TOO_LARGE = "file_too_large"
    TRACK_FILE_TOO_LARGE = "track_file_too_large"
    DIRECT_UPLOAD_TOO_LARGE = "direct_upload_too_large"
    UPLOAD_FAILED = "upload_failed"  # the browser's own: the PUT to the bucket failed
    UPLOAD_NOT_FOUND = "upload_not_found"
    UPLOADS_DIRECT = "uploads_direct"
    MAYA_UNKNOWN_FUND = "maya_unknown_fund"
    MAYA_ASSUMED_CURRENCY = "maya_assumed_currency"
    MAYA_INVALID = "maya_invalid"
    TASE_NO_BOND = (
        "tase_no_bond"  # a bond's price file from TASE's site, with no bond it could be for
    )
    TASE_INVALID = "tase_invalid"
    TRACK_INVALID = "track_invalid"
    POLICY_QUARTERLY_NOT_READ = "policy_quarterly_not_read"
    NOTICE_WITHOUT_MORTGAGE = "notice_without_mortgage"  # of a bank account that pays no mortgage
    SALES_INVALID = "sales_invalid"  # the Tax Authority's deals export, in a form tik can't read
    SALES_NO_PROPERTY = "sales_no_property"  # the same, with no property in Israel it could be for
    PROPERTY_NOT_ADDED = "property_not_added"  # a property's file, with no property to take it
