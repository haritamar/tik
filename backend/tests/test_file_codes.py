"""The codes a file's failure can carry (old#635, `tik/file_codes.py`) are worded where the UI looks
them up, `data.upload.<code>`, in both languages; none is built from a bare string."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tik.api.errors import ErrorOut
from tik.file_codes import FileCode

SRC = Path(__file__).parents[1] / "src" / "tik"
LOCALES = Path(__file__).parents[2] / "frontend" / "src" / "i18n"
# Where the answers for a file are made.
MAKERS = [
    SRC / "api" / "previews.py",
    SRC / "api" / "import_queue.py",
    SRC / "api" / "routes" / "imports.py",
    SRC / "importers" / "clal_policy.py",
]


@pytest.mark.parametrize("language", ["en", "he"])
def test_every_file_code_is_worded_for_the_upload(language: str) -> None:
    upload = json.loads((LOCALES / f"{language}.json").read_text())["data"]["upload"]
    assert [c.value for c in FileCode if c.value not in upload] == []


def test_the_maker_files_use_the_list_not_bare_strings() -> None:
    bare = re.compile(r'\bcode\s*=\s*"|UnreadReportError\(\s*"')
    found = {p.name for p in MAKERS if bare.search(p.read_text())}
    assert found == set()
    assert all(FileCode.__name__ in p.read_text() for p in MAKERS)


def test_a_member_is_sent_as_its_value() -> None:
    assert ErrorOut(code=FileCode.PARSE_ERROR, message="x").model_dump()["code"] == "parse_error"
    assert (
        json.loads(ErrorOut(code=FileCode.PARSE_ERROR, message="x").model_dump_json())["code"]
        == "parse_error"
    )
