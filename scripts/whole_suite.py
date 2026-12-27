"""Leaves the whole test suite to CI in a headless worker's worktree (#548).

Several workers share one computer: whole runs side by side overload it, while CI runs the same
tests in minutes, on drafts too. So in a worker's worktree (`tik-issue-N`, made by
scripts/orchestrate.py) `just test`, `just test-pg`, `just e2e` and a pytest run over most of the
backend's test files (backend/tests/whole_suite.py) refuse to start. Anywhere else, and for a run
that names a few test files, nothing changes. TIK_WHOLE_SUITE=1 allows a whole run there too, for
when GitHub Actions can't run.

  whole_suite.py test              refuses in a worker's worktree
  whole_suite.py test-pg [ARGS]    the same, unless ARGS (pytest's) name a few test files
  whole_suite.py e2e [ARGS]        the same, unless ARGS (Playwright's) do
"""

import os
import re
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OVERRIDE = "TIK_WHOLE_SUITE"
# A worker's pytest runs at most this many processes, as others run beside it.
MAX_PROCESSES = 4


def in_worker(root: Path = REPO, env: Mapping[str, str] = os.environ) -> bool:
    """Whether this checkout is a headless worker's and the override is off."""
    return re.fullmatch(r"tik-issue-\d+", root.name) is not None and env.get(OVERRIDE) != "1"


def is_whole(args: Iterable[str], base: Path, tests: Path, pattern: str) -> bool:
    """Whether a run with these arguments covers over half of the test files in `tests`: it names
    none, the folder itself, or so many. Arguments that are no path (options, their values) don't
    count, so `-k` and `-m` alone still go through every file."""
    every = set(tests.rglob(pattern))
    chosen: set[Path] = set()
    for arg in args:
        path = (base / arg.split(":")[0]).resolve() if arg and arg[0] != "-" else None
        if path is not None and path.is_dir():
            chosen |= {file for file in every if file.is_relative_to(path)}
        elif path in every:
            chosen.add(path)
    return not chosen or 2 * len(chosen) > len(every)


def refusal(what: str, example: str = "") -> str:
    return (
        f"{what} doesn't run in a headless worker's worktree: push, and CI runs the whole suite,"
        f" on a draft PR too (ship-pr, step 3).{example} When GitHub Actions can't run:"
        f" {OVERRIDE}=1."
    )


def main(argv: list[str]) -> int:
    recipe, args = argv[0], argv[1:]
    if not in_worker():
        return 0
    example = ""
    if recipe == "test-pg":
        backend = REPO / "backend"
        if not is_whole(args, backend, backend / "tests", "test_*.py"):
            return 0
        example = (
            " Name the test files to run here (`just test-pg tests/test_x.py`); all of them on"
            " Postgres: `gh workflow run ci.yml --ref BRANCH -f postgres=all`."
        )
    elif recipe == "e2e":
        frontend = REPO / "frontend"
        if not is_whole(args, frontend, frontend / "e2e", "*.spec.ts"):
            return 0
        example = " Name the spec to run here (`just e2e e2e/x.spec.ts`)."
    print(refusal(f"`just {recipe}`", example), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
