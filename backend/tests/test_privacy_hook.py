"""The privacy pre-commit hook must block real reports and local data."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

HOOK = Path(__file__).resolve().parents[2] / "scripts" / "check_privacy.py"


def load_hook() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_privacy", HOOK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = load_hook()


@pytest.mark.parametrize(
    "path",
    [
        "data/tik.db",
        "data/raw/abc.xlsx",
        "backend/tests/fixtures/expected.yaml",
        "backend/tests/fixtures/README.md",
        "./backend/tests/fixtures/report.xls",
        "report.xlsx",
        "docs/export.csv",
        "frontend/ledgers.zip",
        "statement.PDF",
        "ibkr-flex-20261101-20261106.xml",
        "backend/tests/synthetic/tik.sqlite",
    ],
)
def test_blocked(path: str) -> None:
    assert hook.violation(path) is not None


@pytest.mark.parametrize(
    "path",
    [
        "backend/tests/synthetic/otsar_transactions.xls",
        "backend/tests/synthetic/kraken_ledgers.zip",
        "backend/tests/synthetic/ibkr_flex.xml",
        "backend/tests/synthetic/expected.yaml",
        ".github/workflows/ci.yml",
        "docs/PLAN.md",
    ],
)
def test_allowed(path: str) -> None:
    assert hook.violation(path) is None


def test_main_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    assert hook.main(["docs/PLAN.md"]) == 0
    assert hook.main(["docs/PLAN.md", "data/tik.db"]) == 1
    assert "blocked data/tik.db" in capsys.readouterr().err
