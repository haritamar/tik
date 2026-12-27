"""A headless worker's worktree leaves the whole suite to CI (scripts/whole_suite.py, #548)."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from .test_orchestrate import orc
from .whole_suite import rule

ROOT = Path(__file__).resolve().parents[2]
FILES = [f"tests/test_{name}.py" for name in "abcd"]


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A worker's worktree with four small test files, the real rule and the real plugin."""
    root = tmp_path / "tik-issue-7"
    tests = root / "backend" / "tests"
    tests.mkdir(parents=True)
    (root / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "whole_suite.py", root / "scripts")
    shutil.copy(ROOT / "backend" / "tests" / "whole_suite.py", tests)
    (tests / "__init__.py").touch()
    (tests / "conftest.py").write_text('pytest_plugins = ["tests.whole_suite"]\n')
    (root / "backend" / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    for name in FILES:
        (root / "backend" / name).write_text("def test_one(): pass\n")
    specs = root / "frontend" / "e2e"
    specs.mkdir(parents=True)
    for name in ("a", "b", "c"):
        (specs / f"{name}.spec.ts").touch()
    return root


def run(root: Path, *argv: str, cwd: str = "", **env: str) -> subprocess.CompletedProcess[str]:
    kept = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "TIK_"))}
    return subprocess.run(
        [sys.executable, *argv],
        cwd=root / cwd,
        env=kept | {"PYTHONPATH": str(root / "backend")} | env,
        capture_output=True,
        text=True,
    )


def run_pytest(root: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return run(root, "-m", "pytest", "-p", "no:cacheprovider", *args, cwd="backend", **env)


def test_the_orchestrators_worktrees_are_the_workers() -> None:
    assert rule.in_worker(orc.worktree_of(548), {})
    for other in ("tik", "tik-real-estate", "tik-issue-548-notes", "my-tik-issue-548"):
        assert not rule.in_worker(Path("/work") / other, {})


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["tests"],
        ["."],
        ["-n", "2"],
        ["-k", "one"],
        FILES[:3],  # most of them, named one by one
    ],
)
def test_a_whole_run_is_refused(checkout: Path, args: list[str]) -> None:
    done = run_pytest(checkout, *args)
    assert done.returncode == pytest.ExitCode.USAGE_ERROR
    assert "push, and CI runs the whole suite" in done.stderr and "passed" not in done.stdout


@pytest.mark.parametrize(
    ("args", "passed"), [(FILES[:1], 1), (FILES[:2], 2), ([FILES[0] + "::test_one"], 1)]
)
def test_the_files_named_run(checkout: Path, args: list[str], passed: int) -> None:
    done = run_pytest(checkout, *args)
    assert done.returncode == 0 and f"{passed} passed" in done.stdout


def test_the_override_and_other_checkouts_run_everything(checkout: Path) -> None:
    assert "4 passed" in run_pytest(checkout, TIK_WHOLE_SUITE="1").stdout
    assert "4 passed" in run_pytest(checkout.rename(checkout.with_name("tik"))).stdout


@pytest.mark.parametrize(
    "option",
    ["--collect-only", "--help", "--markers", "--fixtures", "--fixtures-per-test", "--setup-plan"],
)
def test_what_runs_no_test_is_allowed(checkout: Path, option: str) -> None:
    assert run_pytest(checkout, option).returncode == 0


def test_a_mistyped_file_is_named(checkout: Path) -> None:
    done = run_pytest(checkout, "tests/test_nope.py")
    assert "file or directory not found: tests/test_nope.py" in done.stderr
    assert "CI runs" not in done.stderr


@pytest.mark.parametrize(("asked", "used"), [("auto", 4), ("9", 4), ("2", 2)])
def test_few_processes(checkout: Path, asked: str, used: int) -> None:
    (checkout / "backend" / FILES[0]).write_text(
        f"import os\ndef test_one(): assert os.environ['PYTEST_XDIST_WORKER_COUNT'] == '{used}'\n"
    )
    done = run_pytest(checkout, "-n", asked, FILES[0])
    assert done.returncode == 0, done.stdout


@pytest.mark.parametrize(
    ("args", "refused"),
    [
        (["test"], True),
        (["test-pg"], True),
        (["test-pg", "-m", "postgres"], True),
        (["test-pg", FILES[0], "-k", "one"], False),
        (["e2e"], True),
        (["e2e", "--project", "he-light"], True),
        (["e2e", "e2e/a.spec.ts:12"], False),
    ],
)
def test_the_recipes(checkout: Path, args: list[str], refused: bool) -> None:
    script = "scripts/whole_suite.py"
    done = run(checkout, script, *args)
    assert (done.returncode, bool(done.stderr)) == ((1, True) if refused else (0, False))
    assert run(checkout, script, *args, TIK_WHOLE_SUITE="1").returncode == 0
    other = checkout.rename(checkout.with_name("tik"))
    assert run(other, script, *args).returncode == 0


def test_just_asks_before_anything_else() -> None:
    justfile = (ROOT / "justfile").read_text()
    ask = "python3 scripts/whole_suite.py"
    assert f"\ntest:\n    @{ask} test\n" in justfile
    assert f"\n_not-whole recipe *args:\n    @{ask} {{{{ recipe }}}} {{{{ args }}}}\n" in justfile
    assert '\ne2e *args: (_not-whole "e2e" args) build\n' in justfile
    recipe = re.search(r"\ntest-pg \*args:\n((?: {4}.*\n)+)", justfile)
    assert recipe is not None
    assert recipe[1].index(f"{ask} test-pg {{{{ args }}}}\n") < recipe[1].index("docker")
