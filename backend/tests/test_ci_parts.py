"""The parts CI splits the backend's tests into (#474): ci.yml's own commands, run on a small suite
with the real plugin (`tests/parts.py`)."""

import os
import re
import shlex
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from .parts import ids_of_part, parse
from .test_ci_filters import JOBS, WORKFLOW

BACKEND = Path(__file__).parents[1]
# Options of the jobs' commands that change how tests run or are reported, never which ones run.
HOW = re.compile(r"--(cov|cov-report|cov-fail-under|durations|junitxml)(=.*)?")
# `inputs.postgres == 'x' && 'this' || 'that'`, as GitHub's expressions choose between two values.
CHOICE = re.compile(r"\$\{\{ inputs\.postgres == '(\w+)' && '([^']+)' \|\| '([^']+)' \}\}")
HOW_WITH_VALUE = {"-n", "--dist"}

SUITE = """
import pytest

@pytest.mark.parametrize("n", {numbers})
def test_many(n): pass

@pytest.mark.postgres
@pytest.mark.parametrize("n", {numbers})
def test_on_postgres(n): pass

def test_one(): pass

@pytest.mark.live
@pytest.mark.postgres
def test_live(): pass
"""


def commands(job: str, asked: str | None = None) -> list[list[str]]:
    """The arguments each part of a job gives pytest, as GitHub fills them in; `asked`: the
    `postgres` input of a run by hand."""
    strategy = JOBS[job]["strategy"]
    assert set(strategy["matrix"]) == {"part"}
    parts = strategy["matrix"]["part"]
    assert len(parts) > 1
    (step,) = [s for s in JOBS[job]["steps"] if "pytest -" in s.get("run", "")]
    assert "if" not in step
    filled = []
    for part in parts:
        run = step["run"].replace("${{ matrix.part }}", str(part))
        run = run.replace("${{ strategy.job-total }}", str(len(parts)))
        run = CHOICE.sub(lambda m: m[2] if asked == m[1] else m[3], run)
        assert "${{" not in run
        words = shlex.split(run)
        assert words[:3] == ["uv", "run", "pytest"]
        filled.append(words[3:])
    return filled


def which(args: list[str]) -> list[str]:
    """The arguments that may choose the tests."""
    kept, rest = [], iter(args)
    for arg in rest:
        if arg in HOW_WITH_VALUE:
            next(rest)
        elif not HOW.fullmatch(arg):
            kept.append(arg)
    return kept


def collected(suite: Path, args: list[str]) -> list[str]:
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args],
        cwd=suite,
        env={**os.environ, "PYTHONPATH": str(BACKEND)},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return [line for line in done.stdout.splitlines() if "::" in line]


@pytest.fixture
def suite(tmp_path: Path) -> Path:
    options: dict[str, Any] = tomllib.loads((BACKEND / "pyproject.toml").read_text())
    root = tmp_path / "suite"
    tests = root / "checks"
    tests.mkdir(parents=True)
    addopts = options["tool"]["pytest"]["ini_options"]["addopts"]
    (root / "pytest.ini").write_text(
        f"[pytest]\naddopts = {addopts}\ntestpaths = checks\nmarkers =\n  live\n  postgres\n"
    )
    (tests / "conftest.py").write_text('pytest_plugins = ["tests.parts"]\n')
    for name in ("b", "a"):
        (tests / f"test_{name}.py").write_text(SUITE.format(numbers=list(range(7))))
    return root


@pytest.mark.parametrize(("job", "in_a_file"), [("backend", 15), ("postgres", 7)])
def test_the_parts_hold_every_test_once(suite: Path, job: str, in_a_file: int) -> None:
    def check(files: int) -> None:
        parts = [collected(suite, which(args)) for args in commands(job)]
        ran = Counter(test for part in parts for test in part)
        # Every test the job selects (the live ones never run in CI), each once.
        assert len(ran) == files * in_a_file
        assert set(ran.values()) == {1}
        assert max(map(len, parts)) - min(map(len, parts)) <= 1

    check(files=2)
    (suite / "checks" / "test_added.py").write_text(SUITE.format(numbers=list(range(7))))
    check(files=3)


def test_no_job_may_fail_unseen() -> None:
    """GitHub gives a job in parts one result, which `ci-ok` reads: `success` only when each part
    passed. A job or a step allowed to fail counts as passed."""
    for name, job in JOBS.items():
        for each in [job, *job["steps"]]:
            assert "continue-on-error" not in each, name


@pytest.mark.parametrize(
    ("job", "selection"), [("backend", []), ("postgres", ["-m", "postgres and not live"])]
)
def test_nothing_else_picks_the_tests(job: str, selection: list[str]) -> None:
    """An `--ignore` or a path of the real suite would do nothing on the small one above."""
    args = [which(part) for part in commands(job)]
    total = len(args)
    assert args == [[f"--part={n}/{total}", *selection] for n in range(1, total + 1)]


def test_a_run_by_hand_can_take_every_test_on_postgres(suite: Path) -> None:
    given = WORKFLOW["on"]["workflow_dispatch"]["inputs"]["postgres"]
    assert (given["options"], given["default"]) == (["marked", "all"], "marked")
    assert commands("postgres", "marked") == commands("postgres")
    ran = [t for args in commands("postgres", "all") for t in collected(suite, which(args))]
    assert len(ran) == len(set(ran)) == 2 * 15


@pytest.mark.parametrize("job", ["backend", "postgres"])
def test_only_the_migrations_run_in_one_part(job: str) -> None:
    """Every step but the migrations runs in every part."""
    only_in_one = [s["name"] for s in JOBS[job]["steps"] if "matrix" in s.get("if", "")]
    expected = ["Migrations on an empty Postgres database"] if job == "postgres" else []
    assert only_in_one == expected


def test_the_end_to_end_tests_run_in_parts() -> None:
    """Playwright splits them (#546). That the parts hold every test once is checked with the real
    Playwright, in frontend/src/e2eParts.test.ts: this suite has no Node."""
    job = JOBS["e2e"]
    parts = job["strategy"]["matrix"]["part"]
    assert parts == [str(n) for n in range(1, len(parts) + 1)]
    assert len(parts) > 1
    (step,) = [s for s in job["steps"] if "playwright test" in s.get("run", "")]
    shard = "--shard=${{ matrix.part }}/${{ strategy.job-total }}"
    assert step == {"run": f"cd frontend && npx playwright test {shard}"}
    # Every other step runs in every part, and each part's traces have a name of their own.
    assert [s["if"] for s in job["steps"] if "if" in s] == ["failure()"]
    (traces,) = [s["with"] for s in job["steps"] if "upload-artifact" in s.get("uses", "")]
    assert traces["name"] == "playwright-traces-${{ matrix.part }}"


def test_the_coverage_gates_read_every_part() -> None:
    """The gates are checked in `coverage`, on what every part uploaded, and nowhere else."""
    uploads = [
        s["with"] for s in JOBS["backend"]["steps"] if "upload-artifact" in s.get("uses", "")
    ]
    (upload,) = [w for w in uploads if w["name"] == "backend-coverage-${{ matrix.part }}"]
    data = JOBS["backend"]["env"]["COVERAGE_FILE"]
    assert upload["path"] == f"backend/{data}"
    assert upload["if-no-files-found"] == "error"

    job = JOBS["coverage"]
    assert "backend" in job["needs"]
    (download,) = [s["with"] for s in job["steps"] if "download-artifact" in s.get("uses", "")]
    assert download["pattern"] == "backend-coverage-*"
    runs = [s["run"] for s in job["steps"] if "run" in s]
    assert runs[-4:] == [
        "uv run coverage combine coverage-parts/*.data",
        "uv run coverage report",
        "uv run coverage json",
        "python3 ../scripts/check_coverage.py coverage.json",
    ]


def test_the_parts_dont_depend_on_the_order_of_collection() -> None:
    ids = [f"tests/test_x.py::test_{n}" for n in range(10)]
    for number in (1, 2, 3):
        assert ids_of_part(ids, number, 3) == ids_of_part(ids[::-1], number, 3)


@pytest.mark.parametrize("value", ["0/3", "4/3", "1", "1/0", "a/b", "-1/2", ""])
def test_a_part_that_isnt_one_is_refused(value: str) -> None:
    with pytest.raises(pytest.UsageError):
        parse(value)
