"""The codes a file's failure can carry (old#635, `tik/file_codes.py`) are worded where the UI looks
them up, `data.upload.<code>`, in both languages, and none is given as a bare string where mypy
can't see it."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from tik.api.errors import FileErrorOut
from tik.file_codes import FileCode

SRC = Path(__file__).parents[1] / "src" / "tik"
LOCALES = Path(__file__).parents[2] / "frontend" / "src" / "i18n"


@pytest.mark.parametrize("language", ["en", "he"])
def test_every_file_code_is_worded_for_the_upload(language: str) -> None:
    upload = json.loads((LOCALES / f"{language}.json").read_text())["data"]["upload"]
    assert [c.value for c in FileCode if c.value not in upload] == []


def _calls(source: str, name: str) -> list[ast.Call]:
    return [
        n
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name
    ]


def _bare_codes(source: str) -> list[str]:
    """The file codes written as strings in the arguments of a plain `ApiError`."""
    values = {c.value for c in FileCode}
    return [
        n.value
        for call in _calls(source, "ApiError")
        for n in ast.walk(call)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in values
    ]


def test_a_file_answer_is_never_built_as_a_general_error() -> None:
    """`ErrorOut` takes any code, so mypy can't tell: outside the error handlers it is only read."""
    assert _calls('ErrorOut(code="new_code", message=m)', "ErrorOut")
    makers = {str(p.relative_to(SRC)) for p in SRC.rglob("*.py")
              if _calls(p.read_text(), "ErrorOut")}  # fmt: skip
    assert makers == {"api/errors.py"}


def test_a_general_refusal_never_carries_a_file_code_as_a_string() -> None:
    """`ApiError` takes any code too: one of the list's goes through `FileApiError`."""
    assert _bare_codes('ApiError(409, FileCode.PARSE_ERROR if a else "import_error", m)') == [
        "import_error"
    ]
    assert {p.name for p in SRC.rglob("*.py") if _bare_codes(p.read_text())} == set()


def test_a_file_error_takes_only_a_member() -> None:
    """Strict, which is also what makes mypy check the argument."""
    with pytest.raises(ValidationError):
        FileErrorOut.model_validate({"code": "parse_error", "message": "x"})


def test_a_member_is_sent_as_its_value() -> None:
    assert (
        FileErrorOut(code=FileCode.PARSE_ERROR, message="x").model_dump()["code"] == "parse_error"
    )
    assert (
        json.loads(FileErrorOut(code=FileCode.PARSE_ERROR, message="x").model_dump_json())["code"]
        == "parse_error"
    )
