"""In a headless worker's worktree, a run of most test files refuses to start and the others use a
few processes only (#548). The rule is in scripts/whole_suite.py, which `just` uses too.

A pytest plugin (tests/conftest.py loads it).
"""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

TESTS = Path(__file__).resolve().parent
# Options that only print something: no test runs.
PRINTS = ("help", "markers", "showfixtures", "show_fixtures_per_test", "collectonly", "setupplan")


def load_rule() -> ModuleType:
    script = TESTS.parents[1] / "scripts" / "whole_suite.py"
    spec = importlib.util.spec_from_file_location("whole_suite", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rule = load_rule()


@pytest.hookimpl(tryfirst=True)  # before xdist reads `-n`
def pytest_cmdline_main(config: pytest.Config) -> None:
    if not rule.in_worker() or any(getattr(config.option, name, False) for name in PRINTS):
        return
    here = config.invocation_params.dir
    if not all((here / arg.split("::")[0]).exists() for arg in config.args):
        return  # a mistyped name: pytest says so, and runs nothing
    if rule.is_whole(config.args, here, TESTS, "test_*.py"):
        example = " Name the test files to run here (`uv run pytest tests/test_x.py`)."
        raise pytest.UsageError(rule.refusal("The whole backend suite", example))
    asked = getattr(config.option, "numprocesses", None)  # a number, "auto" or "logical"
    if asked:
        most: int = rule.MAX_PROCESSES
        config.option.numprocesses = min(asked, most) if isinstance(asked, int) else most
